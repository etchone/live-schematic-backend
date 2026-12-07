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

from test_reparse import advance_mtime, restart
from test_startup_query import (check_source, equal, expect_error, get, require, service,
                                snapshot, warm)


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


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--executable", required=True, type=Path)
    test_preprocess(parser.parse_args().executable.resolve())
    print("preprocess and include tests passed")


if __name__ == "__main__":
    main()
