#!/usr/bin/env python3
"""Verify vlist preprocessing, include snapshots, and reparse behavior."""
from __future__ import annotations

import argparse
from contextlib import closing
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile

from test_logic_blocks import request
from test_reparse import advance_mtime, restart
from test_startup_query import (check_source, declaration_rows, equal, expect_error, get,
                                module_inputs, module_url, published_modules, query, require,
                                service, snapshot, warm)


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
    from_new_header u_new(.p());
endmodule
"""
# Declaring a module in a header is not enough: only the closure's modules are
# published, so a header that nothing instantiates contributes a snapshot and no
# graph.  This variant proves exactly that, without an instantiation.
MAIN_DECLARES_ONLY = """`include "nested.svh"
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
SHARED_WIDTH_HOLDER = """`include "shared_width.svh"
module holder(input logic [`SHARED_BITS-1:0] h);
    shared_width u_width(.s(h));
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
    if project.exists():
        shutil.rmtree(project)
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
            # Start-up only scans declarations; the first request of `top` is
            # what opens the include chain and publishes the headers.
            warm(port, "top")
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

        # Changing a header and the root together, then restarting, publishes
        # exactly the disk: the asserted width can only come from the new header.
        changed_shared = SHARED.replace("`define WIDTH 8", "`define WIDTH 12")
        write_source(shared, changed_shared)
        write_manifest(manifest, b"+incdir+inc\n+define+USE_WIDE+WIDTH_VALUE=12\nsrc/main.sv\n")
        advance_mtime(main, "// Slightly edited root file.\n" + MAIN)

        def header_edit(port):
            warm(port, "top")
            equal(width(port, "top", "din"), 12,
                  "a restart republishes the edited header's width")
            equal(width(port, "included_module", "x"), 12,
                  "the include-derived module takes the edited header too")

        restart(executable, project, manifest.relative_to(project), db, header_edit)

        # A header that the root does not include yet must be absent from both
        # the graph and the published snapshots.  A clean startup without the
        # include is checked against the same basis, so this cannot pass
        # vacuously.
        write_source(new_header, NEW_HEADER)
        paths, _ = source_rows(db)
        require(new_header.resolve() not in paths, "new header was published before referencing it")

        def before_reference(port):
            # Nothing includes new.svh yet, so no request can reach it and the
            # name stays unknown.
            warm(port, "top")
            get(port, "/api/modules/from_new_header", expected_status=404)

        restart(executable, project, manifest.relative_to(project), db, before_reference)
        reference = root / "reference-without-new"
        (reference / "lists").mkdir(parents=True)
        (reference / "inc").mkdir()
        (reference / "src").mkdir()
        shutil.copyfile(main, reference / "src" / "main.sv")
        for header in (nested, shared):
            shutil.copyfile(header, reference / "inc" / header.name)
        (reference / "lists" / "project.f").write_bytes(b"+incdir+inc\n+define+USE_WIDE\nsrc/main.sv\n")
        with service(executable, reference, Path("lists/project.f"), reference / "ref.db") as ref_port:
            warm(ref_port, "top")
            clean_paths, _ = source_rows(reference / "ref.db")
            get(ref_port, "/api/modules/from_new_header", expected_status=404)
        equal({path for path in clean_paths if path.parent == (reference / "inc").resolve()},
              {(reference / "inc" / nested.name).resolve(),
               (reference / "inc" / shared.name).resolve()},
              "a clean startup admits only the headers it actually includes")

        # Referencing the header and restarting admits it, exactly as a clean
        # startup on the same disk would.
        write_source(main, MAIN_WITH_NEW)
        write_manifest(manifest, b"+incdir+inc\n+define+USE_WIDE\nsrc/main.sv\n")

        def admits_new(port):
            warm(port, "top")
            paths, files = source_rows(db)
            require(new_header.resolve() in paths,
                    f"the restart did not publish the new header: {sorted(paths)}")
            equal(width(port, "top", "din"), 12, "the restart keeps the root width")
            equal(files["from_new_header"], new_header.resolve(),
                  "the module defined in new.svh is published")
            # A module declared in a header is not in the declaration index, but
            # the closure published it, so a direct request answers from the
            # database (contract D1: library row's source file locates it).
            equal(width(port, "from_new_header", "p"), 3,
                  "new.svh NEW_WIDTH drives its own module")
            check_source(get(port, "/api/modules/from_new_header/source"), db, new_header, 2, 3,
                         "module defined in the new header")

        restart(executable, project, manifest.relative_to(project), db, admits_new)

        # Editing the header and restarting changes its port while the root
        # graph, whose source did not change, stays the same.
        write_source(new_header, NEW_HEADER_EDITED)

        def header_only_edit(port):
            warm(port, "from_new_header")
            equal(width(port, "from_new_header", "p"), 6,
                  "the restart rereads the edited new.svh")
            equal(width(port, "top", "din"), 12,
                  "the edited header leaves the root graph alone")

        restart(executable, project, manifest.relative_to(project), db, header_only_edit)

        # A newly reachable dependency is admitted by a restart, so the
        # published project stays equivalent to a clean startup.
        write_source(outside, "module outside; endmodule\n")
        write_source(nested, "`include \"shared.svh\"\n`include \"outside.svh\"\n")

        def new_dependency(port):
            warm(port, "top")
            paths, _ = source_rows(db)
            require(outside.resolve() in paths,
                    "the restart did not admit the new dependency")
            equal(width(port, "top", "din"), 12, "the new dependency keeps the existing graph")

        restart(executable, project, manifest.relative_to(project), db, new_dependency)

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
        write_source(macro_root, SHARED_WIDTH_HOLDER)
        macro_manifest = macro_project / "macro.f"
        macro_manifest.write_text("+incdir+inc\n+define+WIDE_SHARED\nsrc/main.sv\nsrc/user.sv\n", encoding="utf-8")
        macro_db = macro_project / "macro.db"
        with service(executable, macro_project, Path("macro.f"), macro_db) as port:
            warm(port, "shared_width", "holder")
            equal(width(port, "shared_width", "s"), 7,
                  "a type from a header defines another file's port")
            paths, _ = source_rows(macro_db)
            require(macro_header.resolve() in paths, "macro-only header was not admitted")
        # Editing the header and restarting updates the other module's port,
        # although that module's own source did not change.
        write_source(macro_header, SHARED_WIDTH_EDITED)
        restart(executable, macro_project, Path("macro.f"), macro_db,
                lambda port: (warm(port, "shared_width"),
                              equal(width(port, "shared_width", "s"), 9,
                                    "the request updates the other module's port from the header")))

        # The included-but-uninstantiated header is admitted and queryable.
        # Current semantics: a header that only declares an uninstantiated module
        # still publishes that module, with its source resolving into the header.
        header_project = root / "header-only"
        (header_project / "src").mkdir(parents=True)
        (header_project / "inc").mkdir()
        header_only = header_project / "inc" / "unused.svh"
        header_root = header_project / "src" / "main.sv"
        write_source(header_only, "module unused_definition(input logic a);\nendmodule\n")
        write_source(header_root, "`include \"unused.svh\"\n"
                                 "module holder(input logic a);\n"
                                 "    unused_definition u_unused(.a(a));\n"
                                 "endmodule\n")
        (header_project / "header.f").write_text("+incdir+inc\nsrc/main.sv\n", encoding="utf-8")
        header_db = header_project / "header.db"
        with service(executable, header_project, Path("header.f"), header_db) as port:
            warm(port, "holder")
            paths, files = source_rows(header_db)
            require(header_only.resolve() in paths,
                    f"included header was not admitted: {sorted(paths)}")
            equal(files["unused_definition"], header_only.resolve(),
                  "header-only module row points at the include file")
            check_source(get(port, "/api/modules/unused_definition/source"), header_db,
                         header_only, 1, 2, "header-declared module source lookup")
        # An included header whose module the closure never instantiates is
        # still published as a snapshot (a graph may point into it), but it
        # produces no graph of its own: only the closure's modules are published.
        # The header is not in the declaration index either, so a direct request
        # has no published row to locate it and answers 404.
        declared_only = header_project / "declared-only"
        (declared_only / "src").mkdir(parents=True)
        (declared_only / "inc").mkdir()
        declared_header = declared_only / "inc" / "declared.svh"
        declared_root = declared_only / "src" / "main.sv"
        write_source(declared_header, "module declared_only(input logic a);\nendmodule\n")
        write_source(declared_root, "`include \"declared.svh\"\n"
                                    "module holder(input logic a);\nendmodule\n")
        (declared_only / "declared.f").write_text("+incdir+inc\nsrc/main.sv\n", encoding="utf-8")
        declared_db = declared_only / "declared.db"
        with service(executable, declared_only, Path("declared.f"), declared_db) as port:
            warm(port, "holder")
            paths, files = source_rows(declared_db)
            require(declared_header.resolve() in paths,
                    f"the included header keeps its snapshot: {sorted(paths)}")
            equal(files, {"holder": declared_root.resolve()},
                  "only the closure's module has a published row")
            get(port, "/api/modules/declared_only", expected_status=404)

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
            warm(port, "top")
            equal(width(port, "top", "din"), 25, "isolation fixture baseline")
        write_source(iso_a, ISOLATION_A.replace("`define WIDTH 25", "`define WIDTH 22"))
        write_source(iso_b, ISOLATION_B.replace("`define WIDTH 33", "`define WIDTH 23"))
        write_source(iso_main, ISOLATION_NESTED_FIRST)
        # b.svh is reachable only through mega.svh, so the last define wins.
        # The invariant is equivalence with a clean startup, not a literal.
        expected = 23 if "`define WIDTH 33" in ISOLATION_B else 22
        with service(executable, iso, Path("isolation.f"), iso / "reference.db") as reference:
            warm(reference, "top")
            clean = width(reference, "top", "din")
        note = []

        def isolated(port):
            warm(port, "top")
            note.append(width(port, "top", "din"))

        restart(executable, iso, Path("isolation.f"), iso_db, isolated)
        equal(note, [clean],
              f"the restart must match a clean startup (expected {expected}, clean {clean})")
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

        # Without +incdir+, the include cannot be resolved.  The start-up scan
        # only reads the text, so the start succeeds and the failure appears on
        # the request that has to elaborate the file: 422, naming the include.
        no_options = project / "lists" / "no-options.f"
        no_options.write_text("src/main.sv\n", encoding="utf-8")
        db_without_options = project / "no-options.db"
        with service(executable, project, no_options.relative_to(project),
                     db_without_options) as port:
            body = expect_error(port, db_without_options, "/api/modules/top", 422,
                                "an unresolvable include fails the elaboration")
            require("main.sv:1:" in body["error"],
                    f"missing include diagnostics must name the include: {body['error']!r}")
            # The failed analysis published no module row and no header snapshot.
            equal(source_rows(db_without_options)[1], {},
                  "the failed analysis publishes no module")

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
                warm(port, "defined_port")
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
            warm(port, "defined_port")
            equal(width(port, "defined_port", "q"), 2, "undefined macro selects the narrow branch")


CARRY_A = "`define W 8\nmodule a; endmodule\n"
CARRY_B = "module b(input logic [`W-1:0] x); endmodule\n"
UNDEF_A = "`define W 8\n`undef W\nmodule a; endmodule\n"
HEADER_USER = "`define W 8\n`include \"p.svh\"\nmodule a(input logic [`W-1:0] x);\n    p u(.y(x));\nendmodule\n"
HEADER_P = "module p(input logic [`W-1:0] y); endmodule\n"
LIB_USER = "`define W 8\nmodule a(input logic [`W-1:0] x);\n    lib_m u(.z(x));\nendmodule\n"
LIB_M = "module lib_m(input logic [`W-1:0] z); endmodule\n"
UNIT_TYPEDEF_A = "typedef logic [7:0] t;\nmodule a; endmodule\n"
UNIT_TYPEDEF_B = "module b(input t x); endmodule\n"
INC_ORDER_MAIN = "`include \"cfg.svh\"\nmodule top(input logic [`W-1:0] din); endmodule\n"
UNDEF_PLAIN_A = "module a; endmodule\n"
FRAGMENT = "localparam HALF = W / 2;\nlogic [HALF-1:0] half;\n"


def fragment_module(name, width):
    return (f"module {name} #(parameter W = {width})(input logic [W-1:0] x);\n"
            "    `include \"frag.svh\"\n"
            "    assign half = x[HALF-1:0];\n"
            "endmodule\n")


def write_unit(root, name, files):
    """One case project: {relative path: text}, every file written with its own mtime."""
    project = root / name
    for relative, text in files.items():
        path = project / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        write_source(path, text)
    return project


def test_macro_units(executable):
    """The listed sources are one compilation unit in file-list order: a `define
    in file N reaches every later file (`undef too), `$unit` declarations and
    the unit's final macros reach headers and `-v` files, and order decides.
    """
    with tempfile.TemporaryDirectory(prefix="live-schematic-macro-units-") as directory:
        root = Path(directory).resolve()
        carry = write_unit(root, "carry", {"src/a.sv": CARRY_A, "src/b.sv": CARRY_B})
        undef_project = write_unit(root, "undef", {"src/a.sv": UNDEF_A, "src/b.sv": CARRY_B})
        header_project = write_unit(root, "header", {"src/a.sv": HEADER_USER, "inc/p.svh": HEADER_P})
        library_project = write_unit(root, "library", {"src/a.sv": LIB_USER, "lib/lib.sv": LIB_M})
        typedef_project = write_unit(root, "typedef", {"src/a.sv": UNIT_TYPEDEF_A, "src/b.sv": UNIT_TYPEDEF_B})

        # Carry-over: b.sv uses the macro a.sv defines, without including it.
        write_lines(carry / "carry.f", ["src/a.sv", "src/b.sv"])
        carry_db = carry / "carry.db"
        b_mtime = (carry / "src" / "b.sv").stat().st_mtime_ns
        with service(executable, carry, Path("carry.f"), carry_db) as port:
            equal(width(port, "b", "x"), 8, "carry-over: b sees the `define a.sv makes before it")
            equal(get(port, module_url("a"))["name"], "a", "carry-over: module a is published")

        # Reversed order fails b, which is what keeps carry-over from passing vacuously.
        write_lines(carry / "reversed.f", ["src/b.sv", "src/a.sv"])
        with service(executable, carry, Path("reversed.f"), carry / "reversed.db") as port:
            body = expect_error(port, carry / "reversed.db", module_url("b"), 422,
                                "order matters: b listed before a.sv")
            require("b.sv:1:" in body["error"],
                    f"order matters: the diagnostic must name b.sv:1:, got {body['error']!r}")
            require("unknown macro" in body["error"],
                    f"order matters: the diagnostic must say unknown macro, got {body['error']!r}")

        # A command-line define wins: slang silently ignores a's in-file `define.
        write_lines(carry / "predefined.f", ["+define+W=4", "src/a.sv", "src/b.sv"])
        with service(executable, carry, Path("predefined.f"), carry / "predefined.db") as port:
            equal(width(port, "b", "x"), 4, "+define+W=4 wins over a.sv's in-file `define")
        write_lines(carry / "predefine-only.f", ["+define+W=4", "src/b.sv"])
        with service(executable, carry, Path("predefine-only.f"), carry / "predefine-only.db") as port:
            equal(width(port, "b", "x"), 4, "baseline: +define+W=4 alone gives b width 4")

        # An `undef carries the same way: the later file no longer sees the macro.
        write_lines(undef_project / "undef.f", ["src/a.sv", "src/b.sv"])
        with service(executable, undef_project, Path("undef.f"), undef_project / "undef.db") as port:
            body = expect_error(port, undef_project / "undef.db", module_url("b"), 422,
                                "`undef in a.sv removes W for the later b")
            require("unknown macro" in body["error"],
                    f"`undef: the diagnostic must say unknown macro, got {body['error']!r}")

        # The header inherits the unit's macros and keeps its module as a source row.
        write_lines(header_project / "header.f", ["+incdir+inc", "src/a.sv"])
        header_db = header_project / "header.db"
        with service(executable, header_project, Path("header.f"), header_db) as port:
            # Warm the includer first: p is only locatable once a's closure published it.
            equal(get(port, module_url("a"))["name"], "a", "the includer publishes its graph")
            equal(width(port, "p", "y"), 8, "the header takes its includer's `define")
            _, files = source_rows(header_db)
            equal(files["p"], (header_project / "inc" / "p.svh").resolve(),
                  "the header's module row points at p.svh")

        # A `-v` file is appended after the ordinary sources and sees the final macros.
        write_lines(library_project / "library.f", ["src/a.sv", "-vlib/lib.sv"])
        with service(executable, library_project, Path("library.f"),
                     library_project / "library.db") as port:
            equal(width(port, "lib_m", "z"), 8, "the -v file sees the unit's final macros")

        # A `$unit` typedef in a.sv is visible to the later b.sv.
        write_lines(typedef_project / "typedef.f", ["src/a.sv", "src/b.sv"])
        with service(executable, typedef_project, Path("typedef.f"),
                     typedef_project / "typedef.db") as port:
            equal(width(port, "b", "x"), 8, "b uses the $unit typedef a.sv declares")

        # Editing a.sv alone expires b: the restart publishes the new width.
        write_source(carry / "src" / "a.sv", CARRY_A.replace("`define W 8", "`define W 9"))

        def expired(port):
            equal((carry / "src" / "b.sv").stat().st_mtime_ns, b_mtime,
                  "the restart left b.sv untouched, so a.sv is the only expiry cause")
            equal(width(port, "b", "x"), 9, "editing a.sv expires b's published width")

        restart(executable, carry, Path("carry.f"), carry_db, expired)


def test_include_order(executable):
    """`include resolves `+incdir+` before the including file's own directory,
    with the local directory as the fallback when no incdir has the file.
    """
    with tempfile.TemporaryDirectory(prefix="live-schematic-include-order-") as directory:
        root = Path(directory).resolve()
        incdir = write_unit(root, "incdir-first", {"src/main.sv": INC_ORDER_MAIN,
                                                   "src/cfg.svh": "`define W 4\n",
                                                   "inc/cfg.svh": "`define W 9\n"})
        write_lines(incdir / "order.f", ["+incdir+inc", "src/main.sv"])
        db = incdir / "order.db"
        with service(executable, incdir, Path("order.f"), db) as port:
            equal(width(port, "top", "din"), 9, "the incdir copy of cfg.svh wins")
            paths, _ = source_rows(db)
            require((incdir / "inc" / "cfg.svh").resolve() in paths,
                    f"the published cfg.svh snapshot must be the incdir copy: {sorted(paths)}")
            require((incdir / "src" / "cfg.svh").resolve() not in paths,
                    f"the local copy must not be published: {sorted(paths)}")

        # Without the incdir copy, the including file's own directory still resolves.
        fallback = write_unit(root, "local-fallback", {"src/main.sv": INC_ORDER_MAIN,
                                                       "src/cfg.svh": "`define W 4\n"})
        (fallback / "inc").mkdir()
        write_lines(fallback / "order.f", ["+incdir+inc", "src/main.sv"])
        with service(executable, fallback, Path("order.f"), fallback / "order.db") as port:
            equal(width(port, "top", "din"), 4, "the local copy resolves when no incdir has the file")


def test_undefine(executable):
    """`+undefine+` removes a macro from the configuration, in list order."""
    with tempfile.TemporaryDirectory(prefix="live-schematic-undefine-") as directory:
        root = Path(directory).resolve()
        plain = write_unit(root, "plain", {"src/a.sv": UNDEF_PLAIN_A, "src/b.sv": CARRY_B})
        carry = write_unit(root, "carry", {"src/a.sv": CARRY_A, "src/b.sv": CARRY_B})

        # `+undefine+` removes the earlier predefine, so b no longer sees W.
        write_lines(plain / "undefine.f", ["+define+W=4", "+undefine+W", "src/a.sv", "src/b.sv"])
        with service(executable, plain, Path("undefine.f"), plain / "undefine.db") as port:
            body = expect_error(port, plain / "undefine.db", module_url("b"), 422,
                                "`+undefine+ removes the predefine for later files")
            require("unknown macro" in body["error"],
                    f"`+undefine+: the diagnostic must say unknown macro, got {body['error']!r}")

        # The later `+define+` wins over the earlier `+undefine+`.
        write_lines(plain / "redefine.f", ["+undefine+W", "+define+W=8", "src/a.sv", "src/b.sv"])
        with service(executable, plain, Path("redefine.f"), plain / "redefine.db") as port:
            equal(width(port, "b", "x"), 8, "a `+define+ after `+undefine+ leaves W at 8")

        # Undefining names nobody defined is a harmless no-op.
        write_lines(carry / "noop.f", ["+undefine+VCS+NOT_THERE", "src/a.sv", "src/b.sv"])
        with service(executable, carry, Path("noop.f"), carry / "noop.db") as port:
            equal(width(port, "b", "x"), 8, "an `+undefine+ of unknown names keeps a's `define")

        # `+undefine+` precedes a.sv, whose in-file `define therefore stands.
        write_lines(carry / "in-file.f", ["+undefine+W", "src/a.sv", "src/b.sv"])
        with service(executable, carry, Path("in-file.f"), carry / "in-file.db") as port:
            equal(width(port, "b", "x"), 8, "`+undefine+ before a.sv leaves its in-file `define")


def test_header_fragments(executable):
    """Include text stays in its includer's unit: an unguarded fragment that only
    makes sense inside a module parses, and header-declared modules keep working.
    """
    with tempfile.TemporaryDirectory(prefix="live-schematic-fragments-") as directory:
        root = Path(directory).resolve()
        first = write_unit(root, "fragment", {"inc/frag.svh": FRAGMENT,
                                              "src/top.sv": fragment_module("top", 8)})
        write_lines(first / "fragments.f", ["+incdir+inc", "src/top.sv"])
        db = first / "fragments.db"
        with service(executable, first, Path("fragments.f"), db) as port:
            graph = get(port, module_url("top"))
            equal(named(graph["nets"], "top nets")["half"]["bit_width"], 4,
                  "the fragment elaborates in module scope")
            paths, _ = source_rows(db)
            require((first / "inc" / "frag.svh").resolve() in paths,
                    f"the fragment keeps its snapshot: {sorted(paths)}")
            require(("top", (first / "inc" / "frag.svh").resolve()) in
                    {(name, path) for name, _, path, _ in module_inputs(db)},
                    "the fragment is recorded among top's inputs")

        # The same unguarded text serves two modules with different parameters.
        twice = write_unit(root, "twice", {"inc/frag.svh": FRAGMENT,
                                           "src/a.sv": fragment_module("a", 8),
                                           "src/b.sv": fragment_module("b", 12)})
        write_lines(twice / "twice.f", ["+incdir+inc", "src/a.sv", "src/b.sv"])
        with service(executable, twice, Path("twice.f"), twice / "twice.db") as port:
            equal(width(port, "a", "x"), 8, "module a publishes")
            equal(width(port, "b", "x"), 12, "module b publishes")
            equal(named(get(port, module_url("a"))["nets"], "a nets")["half"]["bit_width"], 4,
                  "a's half takes a's W")
            equal(named(get(port, module_url("b"))["nets"], "b nets")["half"]["bit_width"], 6,
                  "b's half takes b's W")

        # A header that declares a module keeps publishing it without the re-parse.
        header = write_unit(root, "header", {"src/a.sv": HEADER_USER, "inc/p.svh": HEADER_P})
        write_lines(header / "header.f", ["+incdir+inc", "src/a.sv"])
        with service(executable, header, Path("header.f"), header / "header.db") as port:
            equal(get(port, module_url("a"))["name"], "a", "the includer publishes")
            equal(width(port, "p", "y"), 8, "the header-declared module still answers")


def named(items, context):
    require(isinstance(items, list), f"{context} must be an array")
    result = {item["name"]: item for item in items}
    equal(len(result), len(items), f"{context} unique names")
    return result

def test_restart_matches_clean(executable):
    """After every edit, a restart matches a clean startup of the same disk.

    The deleted partial reparse existed to make one file's edit match a clean
    startup.  A restart is a clean startup by construction, so what is still
    worth proving is that the *committed database* a restart leaves behind is
    the one a clean startup produces, edit of any file included.
    """
    with tempfile.TemporaryDirectory(prefix="live-schematic-restart-clean-") as directory:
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
        db = project / "p.db"

        with service(executable, project, manifest.relative_to(project), db) as port:
            equal(width(port, "top", "din"), 8, "initial nested width")

        inner.write_text(INNER.format(width=22), encoding="utf-8")
        restart(executable, project, manifest.relative_to(project), db,
                lambda port: equal(width(port, "top", "din"), clean_width(executable, base, 22),
                                   "editing inner.svh matches a clean startup"))
        outer.write_text(OUTER)
        inner.write_text(INNER.format(width=25), encoding="utf-8")
        restart(executable, project, manifest.relative_to(project), db,
                lambda port: equal(width(port, "top", "din"), clean_width(executable, base, 25),
                                   "editing inner.svh through outer.svh matches a clean startup"))
        main.write_text(NESTED_MAIN + "// A root comment shifts nothing in the graph.\n")
        inner.write_text(INNER.format(width=31), encoding="utf-8")
        # Both files change: a restart sees both, exactly as a clean startup does.
        clean = clean_width(executable, base, 31)
        restart(executable, project, manifest.relative_to(project), db,
                lambda port: equal(width(port, "top", "din"), clean,
                                   "the root and the header change together"))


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


RELOAD = "/api/reload"
RELOAD_TOP = """`include "width.svh"
module top(input logic [`TOP_W-1:0] din);
endmodule
"""
RELOAD_WIDTH = """`ifdef WIDE
`define TOP_W 8
`else
`define TOP_W 4
`endif
"""
RELOAD_SIZED = """module sized(input logic [`WIDTH-1:0] s);
endmodule
"""
RELOAD_GONE = """module gone_mod(input logic d, output logic q);
    assign q = d;
endmodule
"""
RELOAD_LIB = """module lib_mod(input logic d, output logic q);
    assign q = d;
endmodule
"""
RELOAD_LEAF = """module leaf(input logic d, output logic q);
    assign q = d;
endmodule
"""
RELOAD_EXTRA = """module extra_mod(input logic d, output logic q);
    assign q = d;
endmodule
"""
RELOAD_ADDED = """module added_mod(input logic d, output logic q);
    assign q = d;
endmodule
"""
TOP_LAYOUT = {"kind": "reload-top", "nodes": [{"id": "u_top", "at": [3, 4]}]}
GONE_LAYOUT_DOC = {"kind": "reload-gone", "nodes": [{"id": "u_gone", "at": [-2, 5]}]}
LIB_LAYOUT = {"kind": "reload-lib", "nodes": [{"id": "u_lib", "at": [0, 0]}]}


def write_lines(path, lines):
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def reload_raw(port, method="POST", path=RELOAD, body=None):
    payload = None
    headers = {}
    if body is not None:
        payload = body if isinstance(body, str) else json.dumps(body)
        headers["Content-Type"] = "application/json"
    with closing(HTTPConnection("127.0.0.1", port, timeout=120)) as conn:
        conn.request(method, path, body=payload, headers=headers)
        response = conn.getresponse()
        return response.status, response.read()


def reload(port, label, changed):
    status, raw = reload_raw(port)
    equal(status, 200, f"{label}: reload status ({raw!r})")
    equal(raw, b'{"changed":true}' if changed else b'{"changed":false}',
          f"{label}: reload body")
    return json.loads(raw)


def reload_error(port, db, label, diagnostic=None):
    before = snapshot(db)
    status, raw = reload_raw(port)
    equal(status, 422, f"{label}: reload status ({raw!r})")
    body = json.loads(raw)
    require(isinstance(body, dict), f"{label}: error body must be an object, got {body!r}")
    equal(set(body), {"error"}, f"{label}: error body shape")
    require(isinstance(body["error"], str) and body["error"].strip(),
            f"{label}: missing error diagnostic in {body!r}")
    if diagnostic is not None:
        require(diagnostic in body["error"],
                f"{label}: diagnostic must contain {diagnostic!r}, got {body['error']!r}")
    equal(snapshot(db), before, f"{label}: failed reload preserves the database")
    return body


def put_layout(port, name, document, label):
    status, body = request(port, "PUT", module_url(name) + "/layout", document)
    equal((status, body), (200, {"status": "ok"}), f"{label}: PUT layout {name}")


def layout_rows(db):
    return query(db, "SELECT module_name, parameters, layout_json FROM module_layouts "
                     "ORDER BY module_name, parameters")


def module_count(db, name):
    return query(db, "SELECT COUNT(*) FROM modules WHERE name = ?", (name,))[0][0]


def stored_width(db, module, net):
    rows = query(db, "SELECT n.bit_width FROM nets n JOIN modules m ON m.id = n.module_id "
                     "WHERE m.name = ? AND n.name = ?", (module, net))
    require(len(rows) == 1, f"{module}.{net} must have one stored net, got {rows!r}")
    return rows[0][0]


def test_reload(executable):
    """POST /api/reload: manifest options, invalidation, cleanup and rollback."""
    with tempfile.TemporaryDirectory(prefix="live-schematic-reload-") as directory:
        root = Path(directory).resolve()
        (root / "src").mkdir()
        (root / "inc").mkdir()
        (root / "lib").mkdir()
        (root / "lists").mkdir()
        sources = {
            "top": (root / "src" / "top.sv", RELOAD_TOP),
            "sized": (root / "src" / "sized.sv", RELOAD_SIZED),
            "gone": (root / "src" / "gone.sv", RELOAD_GONE),
            "leaf": (root / "src" / "leaf.sv", RELOAD_LEAF),
            "extra": (root / "src" / "extra.sv", RELOAD_EXTRA),
            "added": (root / "src" / "added.sv", RELOAD_ADDED),
            "header": (root / "inc" / "width.svh", RELOAD_WIDTH),
            "lib": (root / "lib" / "lib.sv", RELOAD_LIB),
        }
        for path, text in sources.values():
            path.write_text(text, encoding="utf-8")
        manifest = root / "project.f"
        nested = root / "lists" / "env.f"
        root_lines = ["-Iinc", "-DWIDE", "-DWIDTH=7", "-flists/env.f",
                      "src/top.sv", "src/sized.sv", "src/gone.sv", "-vlib/lib.sv"]
        env_lines = ["src/leaf.sv"]
        write_lines(manifest, root_lines)
        write_lines(nested, env_lines)
        db = root / "project.db"
        with service(executable, root, manifest.relative_to(root), db) as port:
            warm(port, "top", "sized", "gone_mod")
            equal(width(port, "top", "din"), 8, "start-up -DWIDE selects the wide top")
            equal(width(port, "sized", "s"), 7, "start-up -DWIDTH supplies the width")
            put_layout(port, "top", TOP_LAYOUT, "initial")
            put_layout(port, "gone_mod", GONE_LAYOUT_DOC, "initial")
            baseline = snapshot(db)
            documents = layout_rows(db)
            inputs = module_inputs(db)
            require(inputs, "the warmed modules must have dependency records")

            # The route is POST only, and a body is ignored.  With no change it
            # is a pure read: no row, not even module_inputs, moves.
            equal(reload_raw(port, method="GET")[0], 405, "GET is not a reload")
            equal(reload_raw(port, method="PUT")[0], 405, "PUT is not a reload")
            equal(reload_raw(port, path=RELOAD + "/x")[0], 404, "the route has no subpaths")
            status, raw = reload_raw(port, body={"ignored": True})
            equal((status, raw), (200, b'{"changed":false}'), "a body does not change reload")
            equal(snapshot(db), baseline, "the unchanged reload writes nothing")

            # Every spelling of the same ordered configuration is the same
            # effective configuration, however it is split over the manifests.
            equivalents = [
                ("old syntax", ["+incdir+inc", "+define+WIDE", "+define+WIDTH=7",
                                "-flists/env.f", "src/top.sv", "src/sized.sv",
                                "src/gone.sv", "-vlib/lib.sv"], env_lines),
                ("spaced -I/-D", ["-I inc", "-D WIDE", "-D WIDTH=7", "-flists/env.f",
                                  "src/top.sv", "src/sized.sv", "src/gone.sv",
                                  "-vlib/lib.sv"], env_lines),
                ("nested manifest", ["-flists/env.f", "src/top.sv", "src/sized.sv",
                                     "src/gone.sv", "-vlib/lib.sv"],
                 ["-Iinc", "-DWIDE", "-DWIDTH=7", "src/leaf.sv"]),
                ("comment lines", ["// comment", "+incdir+inc", "+define+WIDE",
                                   "+define+WIDTH=7", "-flists/env.f", "  // another",
                                   "src/top.sv", "src/sized.sv", "src/gone.sv",
                                   "-vlib/lib.sv", "// end"], env_lines),
                ("undefine round trip", ["+incdir+inc", "+define+WIDE", "+undefine+WIDE",
                                         "+define+WIDE", "+define+WIDTH=7", "-flists/env.f",
                                         "src/top.sv", "src/sized.sv", "src/gone.sv",
                                         "-vlib/lib.sv"], env_lines),
            ]
            for label, root_text, nested_text in equivalents:
                write_lines(manifest, root_text)
                write_lines(nested, nested_text)
                reload(port, label, False)
                equal(snapshot(db), baseline, f"{label}: an equivalent manifest writes nothing")
                equal(module_inputs(db), inputs,
                      f"{label}: an equivalent manifest keeps module_inputs")
            root_lines = ["-flists/env.f", "src/top.sv", "src/sized.sv",
                          "src/gone.sv", "-vlib/lib.sv"]
            env_lines = ["-Iinc", "-DWIDE", "-DWIDTH=7", "src/leaf.sv"]

            # A malformed manifest changes nothing, in memory or in SQLite.
            for option in ("-I", "-D", "-D =1", "-D BAD-NAME=1", "-Xfoo", "-Imissing",
                           "-f lists/missing.f"):
                write_lines(manifest, [root_lines[0], option] + root_lines[1:])
                reload_error(port, db, f"illegal option {option!r}",
                             diagnostic="project.f:2:")
            write_lines(manifest, root_lines)
            write_lines(nested, env_lines)
            manifest.rename(root / "project.f.bak")
            reload_error(port, db, "missing root manifest", diagnostic="project.f")
            (root / "project.f.bak").rename(manifest)
            nested.rename(root / "lists" / "env.f.bak")
            reload_error(port, db, "missing nested manifest", diagnostic="lists/env.f")
            (root / "lists" / "env.f.bak").rename(nested)
            reload(port, "restored after manifest errors", False)
            equal(snapshot(db), baseline, "the restored manifest restores the baseline")

            # Order is part of the configuration: swapping two definitions is a
            # change even though both are still present.
            write_lines(nested, ["-Iinc", "-DWIDTH=7", "-DWIDE", "src/leaf.sv"])
            reload(port, "reordered defines", True)
            equal(module_inputs(db), [], "a changed configuration clears module_inputs")
            equal(width(port, "top", "din"), 8, "reordering keeps both definitions effective")

            # A later -D of the same name wins, and a reload never elaborates:
            # the stored graph keeps the old width until the next request.
            write_lines(nested, ["-Iinc", "-DWIDE", "-DWIDTH=7", "-DWIDTH=9", "src/leaf.sv"])
            reload(port, "repeated define", True)
            equal(module_inputs(db), [], "a changed configuration clears module_inputs again")
            equal(stored_width(db, "sized", "s"), 7, "reload leaves the stored graph alone")
            equal(width(port, "sized", "s"), 9, "the later -D value wins on the next request")

            # Removing a define changes the next analysis, not the reload.
            write_lines(nested, ["-Iinc", "-DWIDTH=9", "src/leaf.sv"])
            reload(port, "removed WIDE", True)
            equal(stored_width(db, "top", "din"), 8, "top's stored graph is still the old one")
            equal(width(port, "top", "din"), 4, "top takes the narrow branch on demand")

            # This catches a reload that forgets to swap the in-memory undefines list.
            write_lines(nested, ["-Iinc", "-DWIDTH=9", "+undefine+WIDTH", "src/leaf.sv"])
            reload(port, "undefined WIDTH", True)
            equal(module_inputs(db), [], "the undefined macro clears module_inputs")
            body = expect_error(port, db, module_url("sized"), 422,
                                "the undefined macro fails the next analysis")
            require("unknown macro" in body["error"] and "WIDTH" in body["error"],
                    f"the diagnostic must name the undefined WIDTH, got {body['error']!r}")

            # A new source in the nested manifest is indexed but not analysed.
            write_lines(nested, ["-Iinc", "-DWIDTH=9", "src/leaf.sv", "src/extra.sv"])
            reload(port, "added nested source", True)
            equal([(row[0], row[1]) for row in declaration_rows(db) if row[1] == "extra_mod"],
                  [(sources["extra"][0].resolve(), "extra_mod")],
                  "the new source enters the declaration index")
            require("extra_mod" not in published_modules(db),
                    "a reload must not publish a newly declared module")
            equal(get(port, module_url("extra_mod"))["name"], "extra_mod",
                  "the new source is analysed on demand")

            # Removing an ordinary source prunes its module and cascade; its
            # layout document survives and is no longer reachable.
            root_lines.remove("src/gone.sv")
            write_lines(manifest, root_lines)
            reload(port, "removed ordinary source", True)
            equal(module_count(db, "gone_mod"), 0, "the removed ordinary declaration is pruned")
            equal([row for row in declaration_rows(db) if row[1] == "gone_mod"], [],
                  "the removed module leaves the declaration index")
            equal(layout_rows(db), documents, "removing a module keeps its layout")
            expect_error(port, db, module_url("gone_mod"), 404,
                         "a pruned module is 404")
            expect_error(port, db, module_url("gone_mod") + "/layout", 404,
                         "a pruned module's document is unreachable")

            # A -v module is still published on demand; removing its source
            # prunes it while its layout document survives.
            equal(get(port, module_url("lib_mod"))["name"], "lib_mod",
                  "a -v module is published on demand")
            put_layout(port, "lib_mod", LIB_LAYOUT, "before -v removal")
            documents = layout_rows(db)
            equal([row[0] for row in documents], ["gone_mod", "lib_mod", "top"],
                  "every layout document is still stored")
            root_lines.remove("-vlib/lib.sv")
            write_lines(manifest, root_lines)
            reload(port, "removed -v source", True)
            equal(module_count(db, "lib_mod"), 0, "the removed -v module is pruned")
            equal([row for row in declaration_rows(db) if row[1] == "lib_mod"], [],
                  "the removed -v declaration row is gone")
            equal(layout_rows(db), documents, "removing a -v module keeps every layout")
            expect_error(port, db, module_url("lib_mod"), 404,
                         "the removed -v module is 404")
            status, body = request(port, "GET", module_url("top") + "/layout")
            equal((status, body), (200, TOP_LAYOUT), "the top document reads back unchanged")

            # A write failure rolls the whole reload back, including the new
            # manifest in memory; dropping the trigger and retrying completes it.
            added_root = root_lines + ["src/added.sv"]
            write_lines(manifest, added_root)
            with closing(sqlite3.connect(db)) as conn, conn:
                conn.executescript("""
                    CREATE TRIGGER fail_reload BEFORE INSERT ON module_declarations
                    BEGIN SELECT RAISE(ABORT, 'fixture write failure'); END;
                """)
            injected = snapshot(db)
            status, raw = reload_raw(port)
            equal(status, 500, f"write failure status ({raw!r})")
            body = json.loads(raw)
            equal(set(body), {"error"}, "write failure body shape")
            require(isinstance(body["error"], str) and body["error"].strip(),
                    f"write failure diagnostic: {body!r}")
            equal(snapshot(db), injected, "the failed reload rolls every change back")
            with closing(sqlite3.connect(db)) as conn, conn:
                conn.execute("DROP TRIGGER fail_reload")
            reload(port, "retry after the write failure", True)
            equal([(row[0], row[1]) for row in declaration_rows(db)
                   if row[1] == "added_mod"],
                  [(sources["added"][0].resolve(), "added_mod")],
                  "the retry applies the manifest the failed reload could not")
            require("added_mod" not in published_modules(db),
                    "the recovered reload still does not elaborate")
            equal(layout_rows(db), documents, "the retry keeps every layout")


def test_reload_library_takeover(executable):
    """An ordinary module kept by `-v` evidence is pruned when the `-v` goes.

    The modules were published from ordinary sources, so their rows keep those
    sources as their publishers.  A reload then removes both ordinary sources
    while two `-v` files still declare the same names, which keeps the modules.
    One `-v` file is admitted through another of its modules, the other is
    never admitted; after the `-v` sources go, both modules and their
    declaration rows must be cleaned while their layouts stay.  This proves the
    reload's temporary table evidence works for admitted and unadmitted `-v`
    text alike.
    """
    with tempfile.TemporaryDirectory(prefix="live-schematic-reload-takeover-") as directory:
        root = Path(directory).resolve()
        (root / "src").mkdir()
        (root / "lib").mkdir()
        top = root / "src" / "top.sv"
        top2 = root / "src" / "top2.sv"
        keep = root / "src" / "keep.sv"
        unadmitted = root / "lib" / "unadmitted.sv"
        admitted = root / "lib" / "admitted.sv"
        top.write_text("module top(input logic d, output logic q);\n"
                       "    assign q = d;\nendmodule\n", encoding="utf-8")
        top2.write_text("module top2(input logic d, output logic q);\n"
                        "    assign q = d;\nendmodule\n", encoding="utf-8")
        keep.write_text("module keep(input logic d, output logic q);\n"
                        "    assign q = d;\nendmodule\n", encoding="utf-8")
        unadmitted.write_text("module top(input logic d, output logic q);\n"
                              "    assign q = ~d;\nendmodule\n", encoding="utf-8")
        admitted.write_text("module lib_mod(input logic d, output logic q);\n"
                            "    assign q = d;\nendmodule\n"
                            "module top2(input logic d, output logic q);\n"
                            "    assign q = ~d;\nendmodule\n", encoding="utf-8")
        manifest = root / "project.f"
        write_lines(manifest, ["src/top.sv", "src/top2.sv", "src/keep.sv"])
        db = root / "project.db"
        with service(executable, root, manifest.relative_to(root), db) as port:
            warm(port, "top", "top2")
            put_layout(port, "top", TOP_LAYOUT, "takeover")
            put_layout(port, "top2", TOP_LAYOUT, "takeover")
            documents = layout_rows(db)
            # Both ordinary sources leave the list; the -v files that still
            # declare the same names arrive in the same reload.
            write_lines(manifest, ["src/keep.sv", "-vlib/unadmitted.sv",
                                   "-vlib/admitted.sv"])
            reload(port, "ordinary tops replaced by -v declarations", True)
            equal(module_count(db, "top"), 1,
                  "the unadmitted -v text still declares top, so it stays")
            equal(module_count(db, "top2"), 1,
                  "the second -v text still declares top2, so it stays")
            equal([row for row in declaration_rows(db) if row[1] == "top"], [],
                  "an unadmitted -v file contributes no declaration row")
            # Admit only admitted.sv through another of its modules.
            equal(get(port, module_url("lib_mod"))["name"], "lib_mod",
                  "the -v helper module is published on demand")
            equal([row for row in declaration_rows(db) if row[1] == "top"], [],
                  "top's -v file is still unadmitted")
            equal([row for row in declaration_rows(db) if row[1] == "top2"],
                  [(admitted.resolve(), "top2", 1)],
                  "the admitted -v file backfills top2's library declaration")
            # Removing the unadmitted file alone cleans top and leaves top2.
            write_lines(manifest, ["src/keep.sv", "-vlib/admitted.sv"])
            reload(port, "removed the unadmitted -v declaration", True)
            equal([row for row in declaration_rows(db) if row[1] == "top"], [],
                  "the unadmitted -v declaration row is absent")
            equal(module_count(db, "top"), 0,
                  "top has no remaining declaration and its module is cleaned")
            equal(module_count(db, "top2"), 1,
                  "the admitted -v declaration still holds top2")
            # Removing the admitted file cleans the other held module too.
            write_lines(manifest, ["src/keep.sv"])
            reload(port, "removed the admitted -v declaration", True)
            equal([row for row in declaration_rows(db) if row[1] == "top2"], [],
                  "the admitted -v declaration row is gone")
            equal(module_count(db, "top2"), 0, "top2 is cleaned once its -v text is gone")
            equal(module_count(db, "lib_mod"), 0, "the removed -v helper is cleaned")
            equal(layout_rows(db), documents, "the cleaned modules keep their layouts")


SOURCE_CONFLICT_TOP = """`include "macros.svh"
`include "defs.svh"
module top(input logic [`TOP_WIDTH-1:0] d, output logic [`TOP_WIDTH-1:0] q);
    hdr_mod u_h(.d(d[0]), .q(q[0]));
endmodule
"""
SOURCE_CONFLICT_AUX = """`include "defs.svh"
module aux(input logic d, output logic q);
    hdr_mod u_a(.d(d), .q(q));
endmodule
"""
SOURCE_CONFLICT_DEFS = """module hdr_mod(input logic d, output logic q);
    assign q = d;
endmodule
"""
SOURCE_CONFLICT_MACROS = "`define TOP_WIDTH 5\n"
SOURCE_CONFLICT_LAYOUT = {"kind": "source-conflict", "nodes": [{"id": "u_h", "at": [1, 2]}]}


def check_source_conflict(body, conflict, detail, label):
    """A duplicate-buffer rejection names the path and says how to repair it."""
    error = body["error"]
    require(str(conflict.resolve()) in error,
            f"{label}: the diagnostic must name the conflicting path, got {error!r}")
    for needle in ("duplicate RTL source buffer", "file list", "source", "remove", detail):
        require(needle in error,
                f"{label}: the diagnostic must contain {needle!r}, got {error!r}")


def test_source_conflicts(executable):
    """Duplicate source buffers answer 422 and leave the service usable.

    A header reached through ``include`` is an implicit design input.  Listing
    the same header again as a source, or listing one source twice, used to make
    Slang throw out of the query, which answered 500.  The query must answer
    422, name the conflicting file and how to fix the list, and leave every
    committed row untouched.  Repairing the list with POST /api/reload in the
    same process must serve the baseline graph again.  The two healthy shapes
    keep the detector from overreaching: one header included by two sources is
    not a conflict, and the two listings of the header are checked in both
    orders.
    """
    with tempfile.TemporaryDirectory(prefix="live-schematic-source-conflict-") as directory:
        root = Path(directory).resolve()
        (root / "src").mkdir()
        (root / "inc").mkdir()
        main = root / "src" / "main.sv"
        aux = root / "src" / "aux.sv"
        defs = root / "inc" / "defs.svh"
        macros = root / "inc" / "macros.svh"
        write_source(main, SOURCE_CONFLICT_TOP)
        write_source(aux, SOURCE_CONFLICT_AUX)
        write_source(defs, SOURCE_CONFLICT_DEFS)
        write_source(macros, SOURCE_CONFLICT_MACROS)
        manifest = root / "project.f"
        valid = ["+incdir+inc", "src/main.sv", "src/aux.sv"]
        write_lines(manifest, valid)
        db = root / "project.db"
        with service(executable, root, manifest.relative_to(root), db) as port:
            warm(port, "top", "aux")
            equal(width(port, "top", "d"), 5, "baseline top width")
            put_layout(port, "top", SOURCE_CONFLICT_LAYOUT, "conflict baseline")
            baseline = get(port, module_url("top"))
            equal(baseline["layout"], SOURCE_CONFLICT_LAYOUT, "baseline top layout")
            # Two sources including the same header, without listing it, is
            # ordinary reuse of an include buffer and must stay healthy.
            equal(named(get(port, module_url("aux"))["instances"],
                        "aux instances")["u_a"]["target"],
                  "hdr_mod", "a shared include keeps both source graphs")

            cases = (
                ("include then list the header source",
                 valid + ["inc/defs.svh"], defs, "included by another source"),
                ("include then list the macro-only header source",
                 valid + ["inc/macros.svh"], macros, "included by another source"),
                ("list the source twice",
                 ["+incdir+inc", "src/main.sv", "src/main.sv"],
                 main, "listed more than once"),
                ("list the header source before the including source",
                 ["+incdir+inc", "inc/defs.svh", "src/main.sv"],
                 defs, "included by another source"),
                ("list the macro-only header source before the including source",
                 ["+incdir+inc", "inc/macros.svh", "src/main.sv"],
                 macros, "included by another source"),
            )
            for label, lines, conflict, detail in cases:
                write_lines(manifest, lines)
                reload(port, label, True)
                after_reload = snapshot(db)
                body = expect_error(port, db, module_url("top"), 422, label)
                check_source_conflict(body, conflict, detail, label)
                equal(snapshot(db), after_reload,
                      f"{label}: the rejected query preserves the database")
                require("top" in published_modules(db),
                        f"{label}: the rejected query keeps the last published module")
                # Repairing the list in the same process must serve the old
                # graph again: the failure neither poisons the service nor
                # discards what was committed before it.
                write_lines(manifest, valid)
                reload(port, label + ": repaired", True)
                equal(get(port, module_url("top")), baseline,
                      f"{label}: the repaired project serves the baseline graph")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--executable", required=True, type=Path)
    executable = parser.parse_args().executable.resolve()
    test_preprocess(executable)
    test_macro_units(executable)
    test_undefine(executable)
    test_header_fragments(executable)
    test_include_order(executable)
    test_reload(executable)
    test_reload_library_takeover(executable)
    test_source_conflicts(executable)
    print("preprocess and include tests passed")


if __name__ == "__main__":
    main()
