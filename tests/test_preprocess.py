#!/usr/bin/env python3
"""Verify vlist preprocessing, include snapshots, and reparse behavior."""
from __future__ import annotations

import argparse
from contextlib import closing
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile

from test_reparse import file_body, post
from test_startup_query import check_source, equal, get, require, service, snapshot


MAIN = """`include "nested.svh"
module top(input logic [`WIDTH-1:0] din, output logic [`WIDTH-1:0] dout);
    included_module u_inc(.x(din), .y(dout));
endmodule
"""
NESTED = """`include "shared.svh"
`include "shared.svh"
"""
SHARED = """`ifndef SHARED_SVH
`define SHARED_SVH
`ifdef USE_WIDE
`define WIDTH 8
`else
`define WIDTH 4
`endif
module included_module(input logic [`WIDTH-1:0] x, output logic [`WIDTH-1:0] y);
    assign y = x;
endmodule
`endif
"""
# The newly included header only declares a module. Its snapshot is observed
# through the source_files row and the module defined inside the header.
NEW_HEADER = """`define NEW_WIDTH 3
module from_new_header(input logic [`NEW_WIDTH-1:0] p);
endmodule
"""
NEW_HEADER_EDITED = """`define NEW_WIDTH 6
module from_new_header(input logic [`NEW_WIDTH-1:0] p);
endmodule
"""
MAIN_WITH_NEW = """`include "nested.svh"
`include "new.svh"
module top(input logic [`WIDTH-1:0] din, output logic [`WIDTH-1:0] dout);
    included_module u_inc(.x(din), .y(dout));
endmodule
"""
# This header only defines a macro used by a module in another file; it
# declares no module of its own.
SHARED_WIDTH = """`ifndef SHARED_WIDTH_SVH
`define SHARED_WIDTH_SVH
`ifdef WIDE_SHARED
`define SHARED_BITS 7
`else
`define SHARED_BITS 2
`endif
`endif
"""
SHARED_WIDTH_EDITED = SHARED_WIDTH.replace("`define SHARED_BITS 7", "`define SHARED_BITS 9")
SHARED_WIDTH_SOURCE = """module shared_width(input logic [`SHARED_BITS-1:0] s);
endmodule
"""
# The root includes b.svh before a.svh, so b effectively redefines a's WIDTH.
# Changing either header is observable through top.din.
ISOLATION_A = """`ifdef B_MARKER
`define WIDTH 21
`else
`define WIDTH 25
`endif
`define A_MARKER 1
"""
ISOLATION_B = """`ifdef A_MARKER
`define WIDTH 33
`else
`define WIDTH 6
`endif
`define B_MARKER 1
"""
ISOLATION_MAIN_FIRST = """`include "a.svh"
module top(input logic [`WIDTH-1:0] din, output logic [`WIDTH-1:0] dout);
endmodule
"""
# b.svh is reachable only through the nested include so both headers are in
# the published project, while the root still names only a.svh directly.
ISOLATION_NESTED_FIRST = """`include "a.svh"
`include "mega.svh"
module top(input logic [`WIDTH-1:0] din, output logic [`WIDTH-1:0] dout);
endmodule
"""
MEGA_FIRST = """`include "pre.svh"
"""
PRE_FIRST = """`define MEGA_MARKER 1
"""
NESTED_MAIN = """`include "outer.svh"
module top(input logic [`WIDTH-1:0] din, output logic [`WIDTH-1:0] dout);
    included_module u_inc(.x(din), .y(dout));
endmodule
"""
OUTER = """`include "inner.svh"
`ifdef NESTED
module included_module(input logic [`WIDTH-1:0] x, output logic [`WIDTH-1:0] y);
    assign y = x;
endmodule
`endif
"""
INNER = """`ifdef GUARD
`define WIDTH {width}
`endif
"""
FILE_REPARSE = "/api/reparse/file"
FULL_REPARSE = "/api/reparse"

RUN_SEQUENCE = 0


def open_db(db):
    return sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)


def source_rows(db):
    with closing(open_db(db)) as conn:
        paths = {Path(path).resolve(): mtime for path, mtime in conn.execute("SELECT path, mtime FROM source_files")}
        files = {name: Path(path).resolve() for name, path in conn.execute(
            "SELECT m.name, f.path FROM modules m JOIN source_files f ON f.id = m.file_id")}
    return paths, files


def width(port, module, name):
    graph = get(port, f"/api/modules/{module}")
    ports = {row["name"]: row for row in graph["ports"]}
    require(name in ports, f"missing port {module}.{name}")
    return ports[name]["bit_width"]


def write_manifest(path, text):
    path.write_bytes(b"\xef\xbb\xbf" + text)


def write_source(path, text):
    """Rewrite a file and force a distinct mtime so snapshots cannot alias."""
    global RUN_SEQUENCE
    path.write_text(text, encoding="utf-8")
    RUN_SEQUENCE += 1
    stamp = path.stat().st_mtime_ns + RUN_SEQUENCE * 2_000_000_000
    os.utime(path, ns=(stamp, stamp))


def run_server(executable, cwd, manifest, db, timeout=5):
    return subprocess.run(
        [str(executable), "-f", str(manifest), str(db), "--port", "0"], cwd=cwd,
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)


def clean_width(executable, directory, width):
    """Start a fresh service on a clean layout and return top's `din` width."""
    project = Path(directory) / "clean"
    (project / "inc").mkdir(parents=True)
    (project / "src").mkdir()
    (project / "lists").mkdir()
    (project / "src" / "main.sv").write_text(NESTED_MAIN, encoding="utf-8")
    (project / "inc" / "outer.svh").write_text(OUTER, encoding="utf-8")
    (project / "inc" / "inner.svh").write_text(INNER.format(width=width), encoding="utf-8")
    manifest = project / "lists" / "project.f"
    manifest.write_text("+incdir+inc\n+define+NESTED+GUARD\nsrc/main.sv\n", encoding="utf-8")
    with service(executable, project, manifest.relative_to(project), project / "clean.db") as port:
        return width(port, "top", "din")


def test_preprocess(executable):
    with tempfile.TemporaryDirectory(prefix="live-schematic-preprocess-") as directory:
        root = Path(directory).resolve()
        project = root / "project"
        (project / "lists").mkdir(parents=True)
        (project / "src").mkdir()
        inc = project / "inc"
        inc.mkdir()
        main = project / "src" / "main.sv"
        nested = inc / "nested.svh"
        shared = inc / "shared.svh"
        new_header = inc / "new.svh"
        unused = inc / "unused.svh"
        outside = inc / "outside.svh"
        write_source(main, MAIN)
        write_source(nested, NESTED)
        write_source(shared, SHARED)
        write_source(unused, NEW_HEADER)
        manifest = project / "lists" / "project.f"
        write_manifest(manifest, b"+incdir+inc\r\n+define+USE_WIDE+WIDTH_VALUE=8\r\nsrc/main.sv\r\n")
        db = project / "project.db"
        with service(executable, project, manifest.relative_to(project), db) as port:
            equal(width(port, "top", "din"), 8, "+define+ selects the wide branch")
            equal(width(port, "included_module", "x"), 8, "nested include width")
            graph = get(port, "/api/modules/included_module")
            check_source(graph["source"], db, shared, 8, 10, "physical included module source")
            equal(graph["instances"], [], "included module has no instances")
            equal(named(get(port, "/api/modules/top")["instances"], "top instances")["u_inc"]["target"],
                  "included_module", "included module binding")
            # Endpoints are recorded on the module that owns the instance, so the
            # include-derived module itself stays instance-free while top records
            # both of its port directions through the cross-file binding.
            top_nets = named(get(port, "/api/modules/top")["nets"], "top nets")
            equal([(row["instance"], row["port"], row["role"]) for row in top_nets["din"]["endpoints"]],
                  [("u_inc", "x", "consumer")], "top din feeds the included module input")
            equal([(row["instance"], row["port"], row["role"]) for row in top_nets["dout"]["endpoints"]],
                  [("u_inc", "y", "driver")], "included module output drives top dout")

            paths, files = source_rows(db)
            equal(set(paths), {main.resolve(), nested.resolve(), shared.resolve()},
                  "only the reachable include chain is published")
            require(unused.resolve() not in paths and outside.resolve() not in paths,
                    f"unreferenced headers were published: {sorted(paths)}")
            equal(files["included_module"], shared.resolve(), "included module header row")
            require(paths[shared.resolve()] != 0, "header mtime snapshot was not captured")

            changed_shared = SHARED.replace("`define WIDTH 8", "`define WIDTH 12")
            write_source(shared, changed_shared)
            write_manifest(manifest, b"+incdir+inc\n+define+USE_WIDE+WIDTH_VALUE=12\nsrc/main.sv\n")
            write_source(main, "// Slightly edited root file.\n" + MAIN)
            # A partial reparse re-reads registered headers too, so the result
            # matches a clean startup on the same disk contents.
            post(port, FILE_REPARSE, file_body(main.relative_to(project)))
            equal(width(port, "top", "din"), 12,
                  "partial reparse refreshes the registered header from disk")
            post(port, FILE_REPARSE, file_body(shared.relative_to(project)))
            equal(width(port, "top", "din"), 12, "header reparse keeps the header effect")
            post(port, FILE_REPARSE, file_body(nested.relative_to(project)))
            equal(width(port, "top", "din"), 12, "nested reparse does not regress the header")

            # A newly referenced header is admitted by a reparse. Before the root
            # references it, its module must be absent from both the graph and the
            # published snapshots. A clean startup without the include is checked
            # against the same basis so this assertion cannot pass vacuously.
            write_source(new_header, NEW_HEADER)
            paths, _ = source_rows(db)
            require(new_header.resolve() not in paths, "new header was published before referencing it")
            get(port, "/api/modules/from_new_header", expected_status=404)
            reference = root / "reference-without-new"
            (reference / "lists").mkdir(parents=True)
            (reference / "inc").mkdir()
            (reference / "src").mkdir()
            shutil.copyfile(main, reference / "src" / "main.sv")
            for header in (nested, shared):
                shutil.copyfile(header, reference / "inc" / header.name)
            (reference / "lists" / "project.f").write_bytes(b"+incdir+inc\n+define+USE_WIDE\nsrc/main.sv\n")
            with service(executable, reference, Path("lists/project.f"), reference / "ref.db") as ref_port:
                clean_paths, _ = source_rows(reference / "ref.db")
                get(ref_port, "/api/modules/from_new_header", expected_status=404)
            equal({path for path in clean_paths if path.parent == (reference / "inc").resolve()},
                  {(reference / "inc" / nested.name).resolve(), (reference / "inc" / shared.name).resolve()},
                  "a clean startup admits only the headers it actually includes")

            # The product semantic is that a single-file reparse admits and
            # publishes newly reachable headers, like a clean startup.
            write_source(main, MAIN_WITH_NEW)
            write_manifest(manifest, b"+incdir+inc\n+define+USE_WIDE\nsrc/main.sv\n")
            paths, _ = source_rows(db)
            require(new_header.resolve() not in paths, "new header was published before referencing it")
            get(port, "/api/modules/from_new_header", expected_status=404)
            post(port, FILE_REPARSE, file_body(main.relative_to(project)))
            paths, files = source_rows(db)
            require(new_header.resolve() in paths, f"partial reparse did not publish the new header: {sorted(paths)}")
            equal(width(port, "top", "din"), 12, "partial reparse keeps the root width")
            equal(files["from_new_header"], new_header.resolve(), "module defined in new.svh is published")
            equal(width(port, "from_new_header", "p"), 3, "new.svh NEW_WIDTH drives its own module")
            check_source(get(port, "/api/modules/from_new_header/source"), db, new_header, 2, 3,
                         "module defined in the new header")
            # Editing the header and reparsing only that file changes its port
            # without touching main.sv.
            write_source(new_header, NEW_HEADER_EDITED)
            post(port, FILE_REPARSE, file_body(new_header.relative_to(project)))
            equal(width(port, "from_new_header", "p"), 6, "single-file header reparse rereads new.svh")
            equal(width(port, "top", "din"), 12, "header reparse leaves the root graph untouched")
            equal(post(port, FULL_REPARSE, None), {"status": "ok"}, "full reparse after admitting new.svh")

            # A newly reachable dependency is admitted by a partial reparse just
            # as by a clean startup, so the published project stays equivalent.
            write_source(outside, "module outside; endmodule\n")
            write_source(nested, "`include \"shared.svh\"\n`include \"outside.svh\"\n")
            post(port, FILE_REPARSE, file_body(nested.relative_to(project)))
            paths, _ = source_rows(db)
            require(outside.resolve() in paths, "partial reparse did not admit the new dependency")
            equal(width(port, "top", "din"), 12, "new dependency keeps the existing graph")

        # A header that declares a type (via a macro) used by a module in
        # another file is admitted and published, and editing it changes that
        # module's port even when the user file itself is not reselected.
        macro_project = root / "macro-header"
        (macro_project / "src").mkdir(parents=True)
        (macro_project / "inc").mkdir()
        macro_root = macro_project / "src" / "main.sv"
        macro_user = macro_project / "src" / "user.sv"
        macro_header = macro_project / "inc" / "shared_width.svh"
        write_source(macro_header, SHARED_WIDTH)
        write_source(macro_user, "`include \"shared_width.svh\"\n" + SHARED_WIDTH_SOURCE)
        write_source(macro_root, "`include \"shared_width.svh\"\nmodule holder(output logic [`SHARED_BITS-1:0] z);\nendmodule\n")
        macro_manifest = macro_project / "macro.f"
        macro_manifest.write_text("+incdir+inc\n+define+WIDE_SHARED\nsrc/main.sv\nsrc/user.sv\n", encoding="utf-8")
        with service(executable, macro_project, Path("macro.f"), macro_project / "macro.db") as port:
            equal(width(port, "shared_width", "s"), 7, "type from a header defines another file's port")
            paths, _ = source_rows(macro_project / "macro.db")
            require(macro_header.resolve() in paths, "macro-only header was not admitted")
            post(port, FILE_REPARSE, file_body(macro_root.relative_to(macro_project)))
            equal(width(port, "shared_width", "s"), 7, "header reparse keeps the cross-file type")
            write_source(macro_header, SHARED_WIDTH_EDITED)
            post(port, FILE_REPARSE, file_body(macro_header.relative_to(macro_project)))
            equal(width(port, "shared_width", "s"), 9, "header reparse updates the other module's port")

        # The included-but-uninstantiated header is admitted and queryable.
        # Current semantics: a header that only declares an uninstantiated module
        # still publishes that module, with its source resolving into the header.
        header_project = root / "header-only"
        (header_project / "src").mkdir(parents=True)
        (header_project / "inc").mkdir()
        header_only = header_project / "inc" / "unused.svh"
        header_root = header_project / "src" / "main.sv"
        write_source(header_only, "module unused_definition(input logic a);\nendmodule\n")
        write_source(header_root, "`include \"unused.svh\"\nmodule holder(output logic z);\nendmodule\n")
        (header_project / "header.f").write_text("+incdir+inc\nsrc/main.sv\n", encoding="utf-8")
        header_db = header_project / "header.db"
        with service(executable, header_project, Path("header.f"), header_db) as port:
            paths, files = source_rows(header_db)
            require(header_only.resolve() in paths,
                    f"included header was not admitted: {sorted(paths)}")
            equal(files["unused_definition"], header_only.resolve(),
                  "header-only module row points at the include file")
            check_source(get(port, "/api/modules/unused_definition/source"), header_db, header_only, 1, 2,
                         "uninstantiated module source lookup")

        # Frozen invariant for the stale-header defect (lead confirmed it for the
        # design fix): a full reparse after both headers change on disk must see
        # the disk state, i.e. top=23. It currently reports 22 and turns green
        # when the defect is fixed.
        iso = root / "isolation"
        (iso / "src").mkdir(parents=True)
        (iso / "inc").mkdir()
        iso_main, iso_a, iso_b = iso / "src" / "main.sv", iso / "inc" / "a.svh", iso / "inc" / "b.svh"
        iso_mega, iso_pre = iso / "inc" / "mega.svh", iso / "inc" / "pre.svh"
        write_source(iso_mega, MEGA_FIRST)
        write_source(iso_pre, PRE_FIRST)
        write_source(iso_main, ISOLATION_MAIN_FIRST)
        write_source(iso_a, ISOLATION_A)
        write_source(iso_b, ISOLATION_B)
        (iso / "isolation.f").write_text("+incdir+inc\nsrc/main.sv\n", encoding="utf-8")
        iso_db = iso / "isolation.db"
        with service(executable, iso, Path("isolation.f"), iso_db) as port:
            equal(width(port, "top", "din"), 25, "isolation fixture baseline")
            write_source(iso_a, ISOLATION_A.replace("`define WIDTH 25", "`define WIDTH 22"))
            write_source(iso_b, ISOLATION_B.replace("`define WIDTH 33", "`define WIDTH 23"))
            write_source(iso_main, ISOLATION_NESTED_FIRST)
            equal(post(port, FULL_REPARSE, None), {"status": "ok"}, "full reparse after the root edit")
            # b.svh is reachable only through mega.svh, so the last define wins.
            # The invariant is equivalence with a clean startup, not a literal.
            expected = 23 if "`define WIDTH 33" in ISOLATION_B else 22
            with service(executable, iso, Path("isolation.f"), iso / "reference.db") as reference:
                clean = width(reference, "top", "din")
            equal(width(port, "top", "din"), clean,
                  f"full reparse must match clean startup (expected {expected}, clean {clean})")
        # Malformed options fail with the file list location and create no database.
        cases = (("+define+", 2), ("+incdir+missing", 2), ("+unknown+value", 2), ("+incdir+inc+", 2),
                 ("-y", 2))
        for index, (option, line) in enumerate(cases):
            bad = project / "lists" / f"bad-{index}.f"
            bad.write_text(f"src/main.sv\n{option}\n", encoding="utf-8")
            fresh = project / f"bad-{index}.db"
            result = run_server(executable, project, bad.relative_to(project), fresh)
            require(result.returncode > 0, f"malformed option accepted: {option}")
            require(not fresh.exists(), f"malformed option created a database: {option}")
            require(f"bad-{index}.f:{line}:" in result.stderr,
                    f"missing location for {option}: {result.stderr!r}")

        # Without +incdir+, the include cannot be resolved: the import fails
        # before publishing, so no database is created.
        no_options = project / "lists" / "no-options.f"
        no_options.write_text("src/main.sv\n", encoding="utf-8")
        db_without_options = project / "no-options.db"
        result = run_server(executable, project, no_options.relative_to(project), db_without_options)
        require(result.returncode > 0 and not db_without_options.exists(),
                "missing include path must fail without creating a database")
        require("main.sv:1:" in result.stderr, f"missing include diagnostics: {result.stderr!r}")

        # +define+ accepts multiple names and NAME=VALUE forms, both of which
        # select the same guarded module port in separate runs.
        for index, (options, message) in enumerate((
                ("+define+LOUD_SOURCE", "LOUD_SOURCE"),
                ("+define+A=1+LOUD_SOURCE=VALUE", "A=... + LOUD_SOURCE=VALUE"),
                ("+define+LOUD_SOURCE=VALUE+A=1+B=two", "LOUD_SOURCE followed by more defines"))):
            defines = iso / f"defines-{index}"
            defines.mkdir()
            (defines / "src").mkdir()
            defines_main = defines / "src" / "main.sv"
            defines_main.write_text(
                "`ifdef LOUD_SOURCE\n`define PORT_W 9\n`else\n`define PORT_W 2\n`endif\n"
                "module defined_port(output logic [`PORT_W-1:0] q);\n"
                "endmodule\n", encoding="utf-8")
            defines_manifest = defines / f"defines-{index}.f"
            defines_manifest.write_text(f"{options}\nsrc/main.sv\n", encoding="utf-8")
            defines_db = defines / f"defines-{index}.db"
            with service(executable, defines, defines_manifest.relative_to(defines), defines_db) as port:
                equal(width(port, "defined_port", "q"), 9, f"+define+ multiple values: {message}")

        # No define at all must take the other branch, so the assertion cannot
        # pass because a port is always 9.
        baseline_dir = iso / "defines-none"
        baseline_dir.mkdir()
        (baseline_dir / "src").mkdir()
        (baseline_dir / "src" / "main.sv").write_text(
            "`ifdef LOUD_SOURCE\n`define PORT_W 9\n`else\n`define PORT_W 2\n`endif\n"
            "module defined_port(output logic [`PORT_W-1:0] q);\n"
            "endmodule\n", encoding="utf-8")
        (baseline_dir / "none.f").write_text("src/main.sv\n", encoding="utf-8")
        none_db = baseline_dir / "none.db"
        with service(executable, baseline_dir, Path("none.f"), none_db) as port:
            equal(width(port, "defined_port", "q"), 2, "undefined macro selects the narrow branch")


def named(items, context):
    require(isinstance(items, list), f"{context} must be an array")
    result = {item["name"]: item for item in items}
    equal(len(result), len(items), f"{context} unique names")
    return result

def test_partial_matches_clean(executable):
    """A partial reparse re-reads registered headers, so its result matches a
    clean startup of the same disk. Editing an unselected source still waits
    for that source to be selected."""
    with tempfile.TemporaryDirectory(prefix="live-schematic-partial-") as directory:
        base = Path(directory).resolve()
        project = base / "project"
        (project / "inc").mkdir(parents=True)
        (project / "src").mkdir()
        (project / "lists").mkdir()
        main = project / "src" / "main.sv"
        outer = project / "inc" / "outer.svh"
        inner = project / "inc" / "inner.svh"
        main.write_text(NESTED_MAIN, encoding="utf-8")
        outer.write_text(OUTER, encoding="utf-8")
        inner.write_text(INNER.format(width=8), encoding="utf-8")
        manifest = project / "lists" / "project.f"
        manifest.write_text("+incdir+inc\n+define+NESTED+GUARD\nsrc/main.sv\n", encoding="utf-8")
        with service(executable, project, manifest.relative_to(project), project / "p.db") as port:
            equal(width(port, "top", "din"), 8, "initial nested width")
            for width, target in ((22, "inc/inner.svh"), (25, "inc/outer.svh"),
                                  (31, "src/main.sv"), (40, "inc/inner.svh")):
                inner.write_text(INNER.format(width=width), encoding="utf-8")
                if width == 40:
                    outer.write_text("// Also edit the depending header.\n" + OUTER, encoding="utf-8")
                post(port, FILE_REPARSE, file_body(target))
                equal(width(port, "top", "din"), clean_width(executable, base, width),
                      f"partial reparse via {target} at width {width} matches a clean startup")

            main.write_text("// Unselected source edit.\n" + NESTED_MAIN, encoding="utf-8")
            post(port, FILE_REPARSE, file_body(outer.relative_to(project)))
            equal(width(port, "top", "din"), clean_width(executable, base, 40),
                  "unselected source edit is not applied")


def test_duplicate_defines(executable):
    """Repeated +define+ of one macro resolves to the last definition."""
    with tempfile.TemporaryDirectory(prefix="live-schematic-defines-") as directory:
        project = Path(directory).resolve()
        (project / "src").mkdir()
        (project / "src" / "main.sv").write_text(
            "module top(input logic [`WIDTH-1:0] din); endmodule\n", encoding="utf-8")
        manifest = project / "defines.f"
        manifest.write_text("+define+WIDTH=4+WIDTH=12\nsrc/main.sv\n", encoding="utf-8")
        with service(executable, project, manifest.relative_to(project), project / "d.db") as port:
            equal(width(port, "top", "din"), 12, "last repeated define wins")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--executable", required=True, type=Path)
    test_preprocess(parser.parse_args().executable.resolve())
    print("preprocess and include tests passed")


if __name__ == "__main__":
    main()
