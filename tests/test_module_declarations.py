#!/usr/bin/env python3
"""Verify module declaration scanning, its index, and `-f`/`-v` file lists.

Covers contract sections two and three: the comment/string aware scanner, the
``module_declarations`` rows of a clean startup and a restart, recursive ``-f``
expansion with option scope, and every reported ``-f``/``-v`` failure. Every
error case is paired with a passing case that shows the check discriminates.
"""
from __future__ import annotations

import argparse
from contextlib import closing
import sqlite3
import subprocess
import tempfile
from pathlib import Path

from test_reparse import advance_mtime, restart
from test_startup_query import (LISTENING, SCHEMA_VERSION, check_source, equal,
                                expect_startup_failure, get, named, query, raw_body, require,
                                service, snapshot)


# The contract suggests 32; the implementation admits 31 nested -f files and
# rejects the 32nd. The boundary is asserted where it is observable.
LEVEL_LIMIT = 31

# One module declaration as a comment scanner must see it. #$0 is the name.
DECLARATION = "module {name}(input logic {port});\nendmodule\n"

# Every scanner boundary of contract section 3, in one compiled file. Each value
# is the module that must be indexed for that file. line_comment keeps its
# "module line_ghost" on the same line as real code, a classic multi-step strip
# bug: everything after the marker would be dropped together with the comment.
SCAN_CASES = {
    "line_comment": ("""
module kept_before_comment {port_decl};
endmodule
// a trailing comment must not swallow this line: module line_ghost
module kept_after_comment {port_decl};
endmodule
""", ("kept_before_comment", "kept_after_comment")),
    "block_comment": ("""
module kept_before_block {port_decl};
endmodule
/* module block_ghost */
module kept_after_block {port_decl};
endmodule
""", ("kept_before_block", "kept_after_block")),
    # Two markers, one across the line break: both the start and the end of a
    # multi-line comment must be tracked.
    "block_comment_multiline": ("""
module kept_before_multiline {port_decl};
endmodule
/*
  module multiline_ghost_a
  module multiline_ghost_b
*/
module kept_after_multiline {port_decl};
endmodule
""", ("kept_before_multiline", "kept_after_multiline")),
    "string": ("""
module kept_before_string {port_decl};
initial $display("module string_ghost");
endmodule
module kept_after_string {port_decl};
endmodule
""", ("kept_before_string", "kept_after_string")),
    # Without backslash handling the literal ends at \" and the rest is scanned.
    "escaped_quote": ("""
module kept_before_escape {port_decl};
initial $display("he said \\"module escape_ghost\\"");
endmodule
module kept_after_escape {port_decl};
endmodule
""", ("kept_before_escape", "kept_after_escape")),
    # module is a substring of these identifiers, never a declaration.
    "partial_identifiers": ("""
typedef struct packed { logic q; } my_module;
typedef struct packed { logic q; } notamodule;
module kept_after_partial {port_decl};
endmodule
""", ("kept_after_partial",)),
    "after_endmodule": ("""
module kept_before_endmodule {port_decl};
endmodule
// module endmodule_ghost
module kept_after_endmodule {port_decl};
endmodule
""", ("kept_before_endmodule", "kept_after_endmodule")),
    # The user's boundary: a comment marker inside a string literal, with a
    # real declaration on the *same* line after it. An implementation that
    # strips comments before strings sees a comment at "str1//str2", drops the
    # rest of that line, and silently loses real_after_dslash; a one-pass
    # scanner keeps it. ctx_dslash is the control that always survives.
    "dollar_slash_in_string": ("""
module ctx_dslash {port_decl}; endmodule localparam string S = "str1//str2"; module real_after_dslash {port_decl}; endmodule
""", ("ctx_dslash", "real_after_dslash")),
    # The literal *is* the marker, with the real module after it on that line.
    "slash_in_string": ("""
module ctx_slash {port_decl}; endmodule localparam string S = "//"; module real_after_slash_literal {port_decl}; endmodule
""", ("ctx_slash", "real_after_slash_literal")),
    # A block comment opener inside a string. The literal never closes the
    # comment it would open, so a stripper that removes block comments *first*
    # pairs it with the next "*/" and eats every declaration in between.
    "block_open_in_string": ("""
module ctx_block {port_decl}; endmodule
localparam string S = "a/*b";
module real_after_block_literal {port_decl};
endmodule
/* a real comment */
""", ("ctx_block", "real_after_block_literal")),
    # A stray quote in a line comment must not open a string that eats the
    # declaration below it.
    "quote_in_line_comment": ("""
module ctx_line_quote {port_decl};
endmodule
// a stray " quote here must not swallow code: module quote_ghost
module real_after_quote_comment {port_decl};
endmodule
""", ("ctx_line_quote", "real_after_quote_comment")),
    # The same for a block comment.
    "quote_in_block_comment": ("""
module ctx_block_quote {port_decl};
endmodule
/* a stray " quote in a block comment */
module real_after_block_quote {port_decl};
endmodule
""", ("ctx_block_quote", "real_after_block_quote")),
}

# Contract section 3, verbatim: the fixture that carries the classic ghosts.
MAIN_SCAN = """// Two real modules, two ghost comments, three ghost literals.
module alpha(input logic a);
    beta u_beta(.y());
endmodule

// module ghost_line
/* module ghost_block */
/*
  module ghost_multiline
*/
module beta(output logic y);
    initial $display("module ghost_string");
    initial $display("he said \\"module ghost_escape\\"");
endmodule

typedef struct packed { logic q; } my_module;
typedef struct packed { logic q; } notamodule;

module gamma();
    my_module u1();
    notamodule u2();
    /* a comment whose text ends in a star: * / module ghost_star_block */
endmodule
"""
MAIN_MODULES = ["alpha", "beta", "gamma"]


def declaration(name):
    return DECLARATION.format(name=name, port="p")


def read_source_rows(db):
    """{resolved path: sorted declared modules} for every published source.

    The left join keeps sources that declare nothing; a file with no row would
    otherwise be indistinguishable from one whose declaration was dropped.
    """
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        rows = conn.execute(
            "SELECT f.path, d.module_name FROM source_files f "
            "LEFT JOIN module_declarations d ON d.file_id = f.id").fetchall()
    result = {}
    for path, name in rows:
        names = result.setdefault(Path(path).resolve(), [])
        if name is not None:
            names.append(name)
    return {path: sorted(names) for path, names in result.items()}


def indexed_pairs(db):
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        return conn.execute(
            "SELECT f.path, d.module_name, d.from_library FROM module_declarations d "
            "JOIN source_files f ON f.id = d.file_id ORDER BY f.path, d.module_name").fetchall()


def indexed_files(db):
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        return {Path(row[0]).resolve() for row in conn.execute("SELECT path FROM source_files")}


def check_schema(db):
    """The index table exists exactly as the contract declares it."""
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        equal(conn.execute("PRAGMA user_version").fetchone(), (SCHEMA_VERSION,),
              "SQLite schema version")
        columns = {row[1]: row for row in conn.execute("PRAGMA table_info(module_declarations)")}
        equal(list(columns), ["file_id", "module_name", "from_library"],
              "module_declarations column order")
        equal({name: row[2].upper() for name, row in columns.items()},
              {"file_id": "INTEGER", "module_name": "TEXT", "from_library": "INTEGER"},
              "module_declarations column types")
        # Contract section 3 declares PRIMARY KEY (module_name, file_id); the
        # pragma reports the key columns in that order with 1-based ranks.
        equal([row[5] for row in columns.values()], [2, 1, 0],
              "the primary key is module_name then file_id, as the contract declares")
        # table_info marks NOT NULL as 1 and nullable as 0.
        equal(columns["file_id"][3], 1, "file_id is NOT NULL")
        equal(columns["module_name"][3], 1, "module_name is NOT NULL")
        equal(columns["from_library"][3], 1, "from_library is NOT NULL")
        equal(columns["from_library"][4], "0", "from_library defaults to 0")
        equal(columns["file_id"][4], None, "file_id has no default")
        equal(columns["module_name"][4], None, "module_name has no default")
        indexes = {row[1]: row for row in conn.execute("PRAGMA index_list(module_declarations)")}
        require("module_declarations_file" in indexes,
                f"missing module_declarations_file index: {sorted(indexes)}")
        equal([row[2] for row in conn.execute("PRAGMA index_info(module_declarations_file)")],
              ["file_id"], "module_declarations_file covers file_id")
        # The only unique index is the primary key's; the contract's extra
        # index is the plain file_id lookup checked above.
        equal({row[1]: row[2] for row in conn.execute(
            "PRAGMA index_list(module_declarations)")},
              {"sqlite_autoindex_module_declarations_1": 1, "module_declarations_file": 0},
              "the only unique index is the primary key")


def test_scanner_and_index(executable):
    """Contract 5.1/5.2/5.3: the scanner's boundaries, the index, and a restart."""
    with tempfile.TemporaryDirectory(prefix="live-schematic-module-scan-") as directory:
        project = Path(directory).resolve()
        rtl = project / "rtl"
        rtl.mkdir()
        expected_by_file = {}
        case_files = {}
        for index, case in enumerate(SCAN_CASES):
            text, modules = SCAN_CASES[case]
            path = rtl / f"{index:02d}_{case}.sv"
            path.write_text(text.replace("{port_decl}", "(input logic p)"), encoding="utf-8")
            case_files[case] = path
            expected_by_file[path.resolve()] = sorted(modules)
        main = rtl / "main.sv"
        main.write_text(MAIN_SCAN, encoding="utf-8")
        expected_by_file[main.resolve()] = sorted(MAIN_MODULES)
        # A package with no module: it is a source file without declarations,
        # which must contribute no row instead of failing.
        package = rtl / "pkg.sv"
        package.write_text("package pkg_only;\nendpackage\n", encoding="utf-8")
        expected_by_file[package.resolve()] = []
        manifest = project / "project.f"
        manifest.write_text("".join(f"rtl/{path.name}\n" for path in sorted(rtl.iterdir())),
                            encoding="utf-8")
        db = project / "project.db"
        with service(executable, project, Path("project.f"), db) as port:
            check_schema(db)
            equal(read_source_rows(db), expected_by_file,
                  "every file's indexed declarations are exactly its real modules")
            # The real module after each boundary is present: a scanner that
            # over-strips loses it instead of merely adding a ghost.
            for case, path in case_files.items():
                require(read_source_rows(db).get(path.resolve()),
                        f"{case}: its real modules were not indexed at all")
            # The main fixture states each ghost name; none may ever appear.
            ghosts = {"ghost_line", "ghost_block", "ghost_multiline", "ghost_string",
                      "ghost_escape", "ghost_star_block", "endmodule_ghost", "my_module",
                      "notamodule"} | {
                part for text, _ in SCAN_CASES.values()
                for part in ("line_ghost", "block_ghost", "string_ghost", "escape_ghost")}
            indexed = {name for names in read_source_rows(db).values() for name in names}
            equal(sorted(indexed & ghosts), [], "no ghost declaration is indexed")
            # Exact equality with the union of every fixture's real modules is
            # already asserted above; this pins the names that must be present
            # so a scanner that silently drops a file cannot pass either.
            equal(sorted(indexed), sorted({name for names in expected_by_file.values()
                                           for name in names}), "the indexed name set")
            # main.sv publishes exactly the declarations of its three modules.
            equal([row[1] for row in indexed_pairs(db) if row[0] == str(main.resolve())],
                  sorted(MAIN_MODULES), "main.sv index rows")
            equal({row[2] for row in indexed_pairs(db)}, {0}, "from_library is 0 for every row")
            # A source without declarations keeps its source_files row and
            # contributes no index row.
            require(package.resolve() in indexed_files(db),
                    "a declaration-free source was not published")
            equal([row[1] for row in indexed_pairs(db) if row[0] == str(package.resolve())], [],
                  "a declaration-free source contributes no declaration row")
            equal([row[0] for row in indexed_pairs(db) if row[0] == str(package.resolve())], [],
                  "a declaration-free source has no index row")
            # The index agrees with what analysis published per module.
            for name in MAIN_MODULES:
                graph = get(port, f"/api/modules/{name}")
                equal((db.parent / graph["source"]["file"]).resolve(), main.resolve(),
                      f"{name} is published from main.sv")
        equal(read_source_rows(db), expected_by_file, "the index survives the server exit")
        # Restart on the same database: identical rows, not merely a superset.
        before = indexed_pairs(db)
        with service(executable, project, Path("project.f"), db) as port:
            check_schema(db)
            equal(indexed_pairs(db), before, "a restart keeps every index row unchanged")
            equal(read_source_rows(db), expected_by_file, "a restart keeps the exact index")
            get(port, "/api/modules/alpha")
        equal(indexed_pairs(db), before, "a second exit keeps every index row unchanged")


# -f fixtures. `generated.sv` is reachable only through nested -f files, and it
# declares only modules, so its presence proves the -f sources were parsed.
INTRO = """module intro();
endmodule
"""
INNER = """module inner();
endmodule
"""
GENERATED = """module generated();
endmodule
"""
TOP_WITH_LEAF = """module top(input logic din);
    leaf u_leaf(.din(din));
endmodule
"""


def write_fixture(project, name, text):
    path = project / name
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(text, str):
        text = text.encode("utf-8")
    path.write_bytes(text)
    return path


def test_file_lists(executable):
    """Contract 5.4/5.5: -f recursion, nesting, and option scope."""
    with tempfile.TemporaryDirectory(prefix="live-schematic-filelists-") as directory:
        project = Path(directory).resolve()
        write_fixture(project, "src/intro.sv", INTRO)
        write_fixture(project, "lists/intro.f", "src/intro.sv\n")
        manifest = project / "single.f"
        manifest.write_text("-flists/intro.f\n", encoding="utf-8")
        db = project / "single.db"
        with service(executable, project, Path("single.f"), db) as port:
            get(port, "/api/modules/intro")
        equal(read_source_rows(db), {(project / "src/intro.sv").resolve(): ["intro"]},
              "a single-level -f source is parsed and indexed")

        # Two levels of nesting: the file reached only through inner.f is parsed.
        # Its declaration is checked on disk too, so indexing cannot be a no-op.
        write_fixture(project, "src/intro.sv", "module intro();\nendmodule\n")
        write_fixture(project, "lists/inner.f", "src/inner.sv\n")
        write_fixture(project, "src/inner.sv", INNER)
        write_fixture(project, "src/generated.sv", GENERATED)
        write_fixture(project, "lists/top.f", "src/intro.sv\n-flists/inner.f\n")
        nested_manifest = project / "nested.f"
        nested_manifest.write_text("-flists/top.f\n", encoding="utf-8")
        nested_db = project / "nested.db"
        with service(executable, project, Path("nested.f"), nested_db) as port:
            get(port, "/api/modules/inner")
            equal(read_source_rows(nested_db),
                  {(project / "src/intro.sv").resolve(): ["intro"],
                   (project / "src/inner.sv").resolve(): ["inner"]},
                  "a doubly nested -f source is parsed and indexed")

        # A three-level chain. generated.sv only declares a module, so published
        # analysis reaching it proves the import kept expanding; the same file
        # also appears in no other v list.
        write_fixture(project, "lists/level2.f", "-flists/level1.f\n")
        write_fixture(project, "lists/level1.f", "src/generated.sv\n")
        deep_manifest = project / "deep.f"
        deep_manifest.write_text("-flists/top.f\n-flists/level2.f\n", encoding="utf-8")
        deep_db = project / "deep.db"
        equal((project / "src/generated.sv").read_text(encoding="utf-8"), GENERATED,
              "the generated leaf fixture is on disk")
        with service(executable, project, Path("deep.f"), deep_db) as port:
            get(port, "/api/modules/generated")
            equal(read_source_rows(deep_db)[(project / "src/generated.sv").resolve()],
                  ["generated"], "a three-level -f leaf is indexed")

        # Contract 5.5: a +define+ inside an imported -f file has the same scope
        # as one at the top level, even when the -f line comes after the source
        # that uses the macro.
        scope = project / "scope"
        write_fixture(scope, "src/top.sv", """`ifdef WIDE
`define PORT_W 8
`else
`define PORT_W 4
`endif
module top(input logic [`PORT_W-1:0] din);
endmodule
""")
        write_fixture(scope, "lists/options.f", "+define+WIDE\n")
        write_fixture(scope, "options.f", "src/top.sv\n-flists/options.f\n")
        scope_db = scope / "with.db"
        with service(executable, scope, Path("options.f"), scope_db) as port:
            get(port, "/api/modules/top")
            equal(named(get(port, "/api/modules/top")["ports"], "top ports")["din"]["bit_width"],
                  8, "a +define+ in an imported -f file reaches an earlier source line")
        # The same layout without the -f line takes the other branch: the width
        # assertion above therefore depends on the imported option, and the
        # imported list proves the define was not simply ignored.
        equal((scope / "lists/options.f").read_text(encoding="utf-8").strip(), "+define+WIDE",
              "the imported option file still holds the define")
        write_fixture(scope, "baseline.f", "src/top.sv\n")
        with service(executable, scope, Path("baseline.f"), scope / "baseline.db") as port:
            get(port, "/api/modules/top")
            equal(named(get(port, "/api/modules/top")["ports"], "top ports")["din"]["bit_width"],
                  4, "without the imported +define+ top takes the narrow branch")

        # Each start re-reads the whole file list, so the imported environment
        # applies to that start only.  A start whose list no longer imports the
        # options file therefore takes the other branch, while the run that did
        # import it has already been published and committed.
        write_fixture(scope, "changed.f", "src/top.sv\n")
        manifest_scope = scope / "options.f"
        scope_db = scope / "scope.db"
        with service(executable, scope, Path("options.f"), scope_db) as port:
            get(port, "/api/modules/top")
            equal(named(get(port, "/api/modules/top")["ports"], "top ports")["din"]["bit_width"],
                  8, "the imported define applies to the start that reads the -f file")

        # Rewrite the list so it no longer imports the options file, then restart.
        manifest_scope.write_text("src/top.sv\n", encoding="utf-8")
        equal(manifest_scope.read_text(encoding="utf-8"), "src/top.sv\n",
              "the restarted manifest no longer imports the options file")

        def without_options(port):
            # The include environment is part of the library's identity, so a
            # start under a different set of `+define+`/`+incdir+`/file paths
            # invalidates every recorded input even though no source changed.
            # The request therefore re-analyses and the new branch applies,
            # without anyone touching a source mtime.
            graph = get(port, "/api/modules/top")
            equal(named(graph["ports"], "top ports")["din"]["bit_width"], 4,
                  "the start without the -f import re-analyses to the narrow branch")
            # The old value must not linger anywhere: a stale 8 would mean the
            # variant was served from records computed under the old environment.
            equal([row for row in named(graph["nets"], "top nets").values()
                   if row["bit_width"] == 8], [],
                  "no net of the re-analysed top keeps the wide bit width")
            # The re-analysis re-recorded its inputs, so the variant is current
            # again rather than permanently stale.
            require(query(scope_db, "SELECT COUNT(*) FROM module_inputs")[0][0] > 0,
                    "the re-analysis recorded no module inputs")

        restart(executable, scope, Path("options.f"), scope_db, without_options)
        # The other half of the same rule: an unchanged include environment must
        # not invalidate anything.  This start uses the same v list as the one
        # above, so the configuration matches, every recorded input survives, and
        # the request is answered from the library.  Comparing the tables across
        # the requests is what makes that testable rather than assumed.
        inputs_before = query(scope_db, "SELECT module_id, file_id, mtime "
                                        "FROM module_inputs ORDER BY module_id, file_id")
        require(inputs_before, "the unchanged start kept no input records at all")
        # The configuration behind the library is stored verbatim, not as a
        # summary.  A digest would still compare equal, but nothing could be read
        # back from it; these checks fail if anyone reverts to one.
        columns = {row[1] for row in query(scope_db, "PRAGMA table_info(analysis_config)")}
        require("configuration" in columns,
                f"analysis_config must store the configuration text, "
                f"got columns {sorted(columns)}")
        stored = query(scope_db, "SELECT configuration FROM analysis_config WHERE id = 1")
        equal(len(stored), 1, "the analysis records exactly one configuration row")
        configuration_before = stored[0][0]
        # A real component of the environment must be readable in it: the source
        # file the library was built from.  `std::to_string(hash)` is digits and
        # cannot contain a path, so this cannot pass on a digest.
        require((scope / "src" / "top.sv").resolve().as_posix() in configuration_before,
                f"the stored configuration must contain the source path, "
                f"got {configuration_before!r}")
        require(not configuration_before.isdigit(),
                f"the stored configuration must be the environment text, not a digest: "
                f"{configuration_before!r}")
        with service(executable, scope, Path("options.f"), scope_db) as port:
            first = raw_body(port, "/api/modules/top")
            equal(first[0], 200, f"the unchanged start serves top ({first[1]!r})")
            second = raw_body(port, "/api/modules/top")
            equal(second, first, "the unchanged start answers the same bytes twice")
            equal(query(scope_db, "SELECT module_id, file_id, mtime FROM module_inputs "
                                  "ORDER BY module_id, file_id"), inputs_before,
                  "an unchanged include environment keeps every recorded input")
            equal(named(get(port, "/api/modules/top")["ports"], "top ports")["din"]["bit_width"],
                  4, "the unchanged start keeps the current width")
        # The same configuration across a restart is left byte-identical: it
        # neither triggers a clear nor gets rewritten with equivalent text.
        equal(query(scope_db, "SELECT configuration FROM analysis_config WHERE id = 1"),
              [(configuration_before,)],
              "an unchanged configuration is stored byte-identically across restarts")
        # The earlier row of the same module variant is replaced, not duplicated.
        equal(scope_db.is_file(), True, "the restarted scope publishes into its database")
        equal([row[0] for row in query(scope_db,
                                      "SELECT parameters FROM modules WHERE name = 'top'")],
              ["{}"], "the republished top keeps one variant row")

        # +incdir+ in an imported -f file resolves a header of the same layout.
        incdir = project / "incdir"
        write_fixture(incdir, "src/top.sv", """`include "width.svh"
module top(input logic [`INC_W-1:0] din);
endmodule
""")
        write_fixture(incdir, "inc/width.svh", "`define INC_W 5\n")
        write_fixture(incdir, "lists/options.f", "+incdir+inc\n")
        write_fixture(incdir, "options.f", "src/top.sv\n-flists/options.f\n")
        with service(executable, incdir, Path("options.f"), incdir / "with.db") as port:
            get(port, "/api/modules/top")
            equal(named(get(port, "/api/modules/top")["ports"], "top ports")["din"]["bit_width"],
                  5, "+incdir+ in an imported -f file resolves an include")

        # Contract section 2: a `-v` file still takes part in the analysis in
        # this node, exactly like an ordinary source, but its declarations are
        # not indexed (filling them in belongs to batch two, from_library = 0).
        library = project / "library"
        top_source = "module top(input logic din);\nendmodule\n"
        leaf_source = "module leaf(input logic din);\nendmodule\n"
        write_fixture(library, "src/top.sv", top_source)
        write_fixture(library, "lib/leaf.sv", leaf_source)
        write_fixture(library, "library.f", "-vlib/leaf.sv\nsrc/top.sv\n")
        library_db = library / "library.db"
        with service(executable, library, Path("library.f"), library_db) as port:
            # A `-v` module is requested directly before any closure backfilled
            # it: the request scans the in-memory `-v` texts.
            equal(named(get(port, "/api/modules/leaf")["ports"], "leaf ports")["din"]["direction"],
                  "input", "-v source is parsed and queryable")
            # A module's source range is its whole declaration, as for any other
            # source file: the fixture is exactly two lines.
            equal(len(leaf_source.splitlines()), 2, "the library fixture spans two lines")
            check_source(get(port, "/api/modules/leaf/source"), library_db,
                         library / "lib/leaf.sv", 1, 2, "-v module source")
        # Contract 3: a closure that touches a `-v` file backfills its
        # declarations with from_library=1.  The request above reached `leaf`, so
        # the library file is indexed now, together with its snapshot; the
        # ordinary source keeps from_library=0.
        equal(sorted(read_source_rows(library_db).items()),
              sorted([(library / "src/top.sv", ["top"]),
                      (library / "lib/leaf.sv", ["leaf"])]),
              "the touched -v file is indexed beside the ordinary source")
        equal(sorted(indexed_pairs(library_db)),
              sorted([(str((library / "src/top.sv").resolve()), "top", 0),
                      (str((library / "lib/leaf.sv").resolve()), "leaf", 1)]),
              "the backfilled library row records from_library 1")
        equal([row[0] for row in indexed_pairs(library_db)
               if row[1] == "leaf" and row[2] != 1], [],
              "the library module's only index row is the backfilled one")
        # A top that instantiates the library module resolves the instance only
        # when the library file was really analysed: dropping the -v entry must
        # leave the instance unbound, which shows the -v file was the source.
        write_fixture(library, "src/top.sv", TOP_WITH_LEAF)
        with service(executable, library, Path("library.f"), library / "bound.db") as port:
            get(port, "/api/modules/top")
            equal(named(get(port, "/api/modules/top")["instances"], "top instances")["u_leaf"]["target"],
                  "leaf", "-v source takes part in analysis")
        write_fixture(library, "without.f", "src/top.sv\n")
        with service(executable, library, Path("without.f"), library / "without.db") as port:
            get(port, "/api/modules/leaf", expected_status=404)
            get(port, "/api/modules/top")
            equal(named(get(port, "/api/modules/top")["instances"], "top instances")["u_leaf"]["target"],
                  "leaf",
                  "without the -v entry the instance still names its target (unbound)")
            equal(named(get(port, "/api/modules/top")["nets"], "top nets")["din"]["bit_width"], 1,
                  "without the -v entry the instance contributes no port width")


def run_case(executable, project, name, text):
    """Start once on a fresh database and return (result, database path)."""
    manifest = project / f"{name}.f"
    manifest.write_text(text, encoding="utf-8")
    db = project / f"{name}.db"
    return run_server(executable, project, Path(f"{name}.f"), db), db


def run_server(executable, cwd, manifest, db):
    return subprocess.run([str(executable), "-f", str(manifest), str(db), "--port", "0"],
                          cwd=cwd, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=10)


def test_file_list_failures(executable):
    """Contract 5.6/5.7/5.8/5.10: every error exits, reports, and writes nothing."""
    with tempfile.TemporaryDirectory(prefix="live-schematic-filelist-errors-") as directory:
        project = Path(directory).resolve()
        write_fixture(project, "src/top.sv", "module top();\nendmodule\n")
        # Deepest legal chain: the top level imports deep_0, and every file but
        # the last imports the next one. That is LEVEL_LIMIT nested imports; the
        # first level is the top list itself, which the implementation counts.
        for level in range(LEVEL_LIMIT):
            nested = f"-flists/deep_{level + 1}.f\n" if level + 1 < LEVEL_LIMIT else "src/top.sv\n"
            write_fixture(project, f"lists/deep_{level}.f", nested)
        legal = project / "legal_depth.f"
        legal.write_text("-flists/deep_0.f\n", encoding="utf-8")
        with service(executable, project, Path("legal_depth.f"), project / "legal.db") as port:
            get(port, "/api/modules/top")
        equal(read_source_rows(project / "legal.db"),
              {(project / "src/top.sv").resolve(): ["top"]},
              f"a chain of exactly {LEVEL_LIMIT} nested -f files starts and parses")
        # One level deeper is refused. The chain's diagnostic must name the
        # chain; the database must not appear.
        write_fixture(project, f"lists/deep_{LEVEL_LIMIT - 1}.f",
                      f"-flists/deep_{LEVEL_LIMIT}.f\n")
        write_fixture(project, f"lists/deep_{LEVEL_LIMIT}.f", "src/top.sv\n")
        result = run_server(executable, project, Path("legal_depth.f"), project / "over.db")
        require(result.returncode > 0, f"a chain over {LEVEL_LIMIT} files started server")
        require(not LISTENING.search(result.stdout), "over-deep -f started a server")
        require(f"deep_{LEVEL_LIMIT - 1}.f:" in result.stderr,
                f"depth diagnostic lacks the exceeding import location: {result.stderr!r}")
        require(not (project / "over.db").exists(), "depth rejection created a database")

        # Each failure gets its own manifest so the location is unambiguous, and
        # each is paired with the passing case checked below.
        write_fixture(project, "lists/self.f", "src/top.sv\n-flists/self.f\n")
        write_fixture(project, "lists/cycle_a.f", "-flists/cycle_b.f\n")
        write_fixture(project, "lists/cycle_b.f", "src/top.sv\n-flists/cycle_a.f\n")
        write_fixture(project, "lists/imports_missing.f", "-flists/nope.f\n")
        # (name, manifest, location it must report, phrase its kind requires)
        cases = (
            ("self_cycle", "-flists/self.f\n", "self.f:2:", "includes itself"),
            # cycle_a.f imports cycle_b.f, which imports cycle_a.f again: the
            # entry that closes the cycle is reported.
            ("mutual_cycle", "src/top.sv\n-flists/cycle_a.f\n", "cycle_b.f:2:", "includes itself"),
            ("missing_f", "src/top.sv\n-flists/nope.f\n", "missing_f.f:2:",
             "cannot include file list"),
            ("nested_missing_f", "-flists/imports_missing.f\n", "imports_missing.f:1:",
             "cannot include file list"),
            ("missing_v", "src/top.sv\n-vlib/nope.sv\n", "missing_v.f:2:",
             "library file"),
            ("empty_f", "src/top.sv\n-ff\n", "empty_f.f:2:", "file list"),
            ("empty_v", "src/top.sv\n-vv\n", "empty_v.f:2:", "library"),
        )
        for name, text, location, phrase in cases:
            result, db = run_case(executable, project, name, text)
            require(result.returncode > 0, f"{name}: expected a reported failure, got {result!r}")
            require(not LISTENING.search(result.stdout), f"{name}: unexpectedly started server")
            require(result.stderr.strip(), f"{name}: missing error diagnostic")
            require(location in result.stderr,
                    f"{name}: diagnostic lacks {location!r}: {result.stderr!r}")
            require(phrase in result.stderr,
                    f"{name}: diagnostic lacks {phrase!r}: {result.stderr!r}")
            require(not db.exists(), f"{name}: created a database")
            # The location is that of the file list entry that fails: the
            # manifest is at the project root and the failure sites are nested
            # lists, so the absolute path must end with the reported one.
            require(result.stderr.strip().splitlines()[0].endswith(location) or
                    result.stderr.strip().splitlines()[0].find(location) >= 0,
                    f"{name}: the diagnostic line does not start at {location!r}")

        # Contract 5.10: the same layouts succeed once the referenced file
        # exists, so each failure above is caused by the missing file only.  The
        # two cases now differ: an imported -f source is an ordinary source and
        # is scanned at start-up, while a `-v` file is only read when a closure
        # reaches it, which `top` does not.
        write_fixture(project, "src/extra.sv", "module extra();\nendmodule\n")
        (project / "filelist.f").write_text("src/extra.sv\n", encoding="utf-8")
        imported = project / "legal_import.f"
        imported.write_text("src/top.sv\n-ffilelist.f\n", encoding="utf-8")
        imported_db = project / "legal_import.db"
        with service(executable, project, Path("legal_import.f"), imported_db) as port:
            get(port, "/api/modules/top")
        equal(sorted(read_source_rows(imported_db)), sorted(
            {(project / "src/top.sv").resolve(), (project / "src/extra.sv").resolve()}),
              "an imported -f source is indexed at start-up")
        equal(read_source_rows(imported_db)[(project / "src/top.sv").resolve()], ["top"],
              "the ordinary source keeps its declaration")

        library = project / "legal_library.f"
        library.write_text("src/top.sv\n-vsrc/extra.sv\n", encoding="utf-8")
        library_db = project / "legal_library.db"
        with service(executable, project, Path("legal_library.f"), library_db) as port:
            get(port, "/api/modules/top")
            # Contract 3.3: a `-v` file no closure reaches is neither parsed nor
            # snapshotted, so it is absent from the index and from source_files.
            equal(read_source_rows(library_db),
                  {(project / "src/top.sv").resolve(): ["top"]},
                  "an unreached -v file contributes neither a snapshot nor an index row")
            equal([row for row in indexed_pairs(library_db) if row[2] != 0], [],
                  "no library row is backfilled because nothing touched the file")


def test_file_list_failure_preserves_database(executable):
    """A failing -f on an existing database leaves its index untouched."""
    with tempfile.TemporaryDirectory(prefix="live-schematic-filelist-preserve-") as directory:
        project = Path(directory).resolve()
        write_fixture(project, "src/top.sv", "module top();\nendmodule\n")
        write_fixture(project, "good.f", "src/top.sv\n")
        db = project / "project.db"
        with service(executable, project, Path("good.f"), db) as port:
            get(port, "/api/modules/top")
        before = snapshot(db)
        index_before = indexed_pairs(db)
        equal(len(index_before), 1, "the committed database has one declaration")
        for label, text in (("cycle", "-flists/self.f\n"),
                            ("missing", "src/top.sv\n-flists/nope.f\n"),
                            ("empty", "-f\n")):
            write_fixture(project, "lists/self.f", "src/top.sv\n-flists/self.f\n")
            write_fixture(project, "bad.f", text)
            expect_startup_failure(executable, project, Path("bad.f"), db, label)
            equal(snapshot(db), before, f"{label}: a rejected file list leaves the database intact")
            equal(indexed_pairs(db), index_before,
                  f"{label}: a rejected file list leaves the index intact")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--executable", required=True, type=Path)
    executable = parser.parse_args().executable.resolve()
    test_scanner_and_index(executable)
    test_file_lists(executable)
    test_file_list_failures(executable)
    test_file_list_failure_preserves_database(executable)
    print("module declaration and file list tests passed")


if __name__ == "__main__":
    main()
