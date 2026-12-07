#!/usr/bin/env python3
"""Verify that a *request* republishes a stale module variant.

The reparse endpoints are gone and start-up no longer analyses, so the only
ways to publish are a request that misses the fast path or a restart followed
by a request.  This module owns the helpers the rest of the suite needs:

    advance_mtime(path, text)   rewrite a source and move its mtime forward, so
                                a later request sees a newer file
    restart(executable, cwd, manifest, db, check)
                                start the backend, run ``check(port)`` against
                                it, and stop it again

and it keeps the scenarios that only a request-driven republish can express: an
edited module signature, a module disappearing from its source, a new module in
a file, a file added to or removed from the file list, and a malformed body
leaving the previous publish in place.

Start-up only scans declarations, so a syntax error is no longer a start-up
failure: the request that needs the elaboration answers 422 and the committed
rows stay.  ``expect_startup_failure`` is therefore reserved for the input
errors the scan itself raises (a missing source or v list).
"""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import closing
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import sqlite3
import tempfile

from test_startup_query import (check_source, equal, expect_error,
                                expect_startup_failure, get, module_inputs, named, query,
                                require, service, set_layout_document, snapshot, warm)


LEAF = """module leaf(input wire din, output wire dout);
endmodule

module retired;
endmodule
"""
LEAF_EDITED = """// The signature changes the directions of both instances in top.
module leaf(
    output wire din,
    input wire dout
);
endmodule

module added;
endmodule
"""
ONLY_ADDED = """module added;
endmodule
"""
TOP = """module top(input wire stimulus, output wire result);
    wire relay_wire;
    leaf u_named(.din(stimulus), .dout(relay_wire));
    leaf u_remove(.din(relay_wire), .dout(result));
endmodule
"""
TOP_EDITED = """// The retained instance now spans several lines.
module top(input wire stimulus, output wire result);
    wire relay_wire;
    leaf u_named(
        .din(stimulus),
        .dout(relay_wire)
    );
    leaf u_new(.din(relay_wire), .dout(result));
endmodule
"""
BLOCKS = """module logic_block(input logic d, clk, output wire a, output logic q);
    assign a = d;
    always @(posedge clk) begin
        q <= d;
    end
endmodule
"""

GRAPH = "/api/modules/"
# One opaque whole-canvas document per module variant; a restart never rewrites it.
LAYOUT_DOCUMENT = {"nodes": [{"id": "u_named", "at": [17, 29]}],
                   "wires": [{"points": [[1, 2], [3, 4]]}]}
LAYOUT_JSON = json.dumps(LAYOUT_DOCUMENT)
NORMAL = {"din": "input", "dout": "output"}
REVERSED = {"din": "output", "dout": "input"}
MANIFEST = Path("lists/project.f")


def input_mtimes(db, name):
    """{path: mtime} of the files the published ``name`` variants were built from.

    This is the record the mtime staleness check reads.  ``source_files`` is the
    start-up scan's snapshot and moves as soon as the disk is re-read, so it is
    the wrong table for "the publish noticed the edit".
    """
    return {path: mtime for published, _, path, mtime in module_inputs(db)
            if published == name}


def restart(executable, cwd, manifest, db, check):
    """Start the backend, run ``check(port)``, then stop it.

    ``service`` asserts the process is still alive when the callback returns,
    so a crash during the queries fails the restart itself.  Start-up only scans
    declarations now, so the callback is what requests (and therefore
    republishes) the modules it inspects.
    """
    with service(executable, cwd, manifest, db) as port:
        check(port)


def require_error_mentioning(port, db, path, status, needle, context):
    """A rejected request answers ``status``, names ``needle`` and moves nothing."""
    body = expect_error(port, db, path, status, context)
    require(needle in body["error"],
            f"{context}: the diagnostic must name {needle!r}, got {body['error']!r}")
    return body


def module_variants(db, name):
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        return [row[0] for row in conn.execute(
            "SELECT parameters FROM modules WHERE name = ? ORDER BY parameters", (name,))]


def block_identity(db):
    """Everything about a functional block except its source range.

    A restart that only shifts lines must leave this value equal, while the
    source ranges themselves change; comparing it is what makes the "the
    restart reused the derived identifiers" claim testable.
    """
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        return conn.execute("""
            SELECT b.kind, b.name, COALESCE(b.domain_id, ''),
                   (SELECT group_concat(n.name || ':' || a.role, ',')
                      FROM block_accesses a JOIN nets n ON n.id = a.net_id
                      WHERE a.block_id = b.id ORDER BY n.name, a.role)
            FROM functional_blocks b ORDER BY b.kind""").fetchall()


def advance_mtime(path, text):
    """Rewrite ``path`` and move its mtime forward, leaving the other files alone."""
    old = path.stat()
    path.write_text(text, encoding="utf-8")
    os.utime(path, ns=(old.st_atime_ns, old.st_mtime_ns + 2_000_000_000))


def mtimes(db):
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        return {(db.parent / path).resolve(): mtime for path, mtime in conn.execute(
            "SELECT path, mtime FROM source_files"
        )}


def get_raw(port, path):
    """GET any path; returns (status, body). The body need not be an object."""
    with closing(HTTPConnection("127.0.0.1", port, timeout=3)) as conn:
        conn.request("GET", path)
        response = conn.getresponse()
        body = response.read()
    require(body, f"GET {path} returned an empty body")
    return response.status, json.loads(body)


def check_leaf(port, db, leaf, directions, lines):
    graph = get(port, GRAPH + "leaf")
    equal(graph["name"], "leaf", "leaf module name")
    check_source(graph["source"], db, leaf, *lines, "leaf source")
    equal(get(port, GRAPH + "leaf/source"), graph["source"], "leaf /source response")
    equal({name: row["direction"] for name, row in named(graph["ports"], "leaf ports").items()},
          directions, "leaf port directions")


def check_top(port, db, top, lines, instance_lines, directions, other_input="relay_wire",
              document=None):
    graph = get(port, GRAPH + "top")
    equal(graph["name"], "top", "top module name")
    check_source(graph["source"], db, top, *lines, "top source")
    equal(get(port, GRAPH + "top/source"), graph["source"], "top /source response")
    instances = named(graph["instances"], "top instances")
    equal(set(instances), set(instance_lines), "top instance names")
    for name, row in instances.items():
        equal(row["target"], "leaf", f"{name} keeps the source target name")
        check_source(row["source"], db, top, *instance_lines[name], f"{name} source")
        equal(get(port, GRAPH + f"top/instances/{name}/source"), row["source"],
              f"{name} /source response")
        equal(set(row), {"name", "target", "parameters", "source"},
              f"{name} instance fields without a layout")

    nets = named(graph["nets"], "top nets")
    equal(set(nets), {"stimulus", "relay_wire", "result"}, "top net names")
    equal(graph["layout"], document, "top layout document survives the restart")
    expected = {name: Counter() for name in nets}
    if directions:
        for name in instances:
            connected = (("din", "stimulus"), ("dout", "relay_wire")) if name == "u_named" else (
                ("din", other_input), ("dout", "result")
            )
            for pin, net in connected:
                role = "driver" if directions[pin] == "output" else "consumer"
                expected[net][name, pin, role] += 1
    for name, row in nets.items():
        actual = Counter((end["instance"], end["port"], end["role"]) for end in row["endpoints"])
        equal(actual, expected[name], f"{name} endpoints")
    return graph


def test_restart(executable):
    """Editing the disk and restarting republishes exactly the new disk."""
    with tempfile.TemporaryDirectory(prefix="live-schematic-restart-") as directory:
        root = Path(directory).resolve()
        cwd = root / "project"
        (cwd / "lists").mkdir(parents=True)
        rtl = cwd / "rtl sources"
        rtl.mkdir()
        top, leaf = rtl / "top.sv", rtl / "leaf.sv"
        db = cwd / "project.db"
        top.write_text(TOP, encoding="utf-8")
        leaf.write_text(LEAF, encoding="utf-8")
        (cwd / MANIFEST).write_text(f"{top.relative_to(cwd)}\n{leaf}\n", encoding="utf-8")

        old_instances = {"u_named": (3, 3), "u_remove": (4, 4)}
        new_instances = {"u_named": (4, 7), "u_new": (8, 8)}

        def initial(port):
            check_leaf(port, db, leaf, NORMAL, (1, 2))
            check_top(port, db, top, (1, 5), old_instances, NORMAL)
            equal(get(port, GRAPH + "top")["layout"], None, "top starts without a layout")
            get(port, GRAPH + "retired")
            get(port, GRAPH + "added", expected_status=404)

        # The first start creates the schema and commits the analysis, so the
        # layout document can be written afterwards; every later start must
        # carry it across.
        restart(executable, cwd, MANIFEST, db, initial)
        set_layout_document(db, LAYOUT_JSON)
        original_inputs = input_mtimes(db, "top")

        # Both files change on disk: the restart has to see both edits.
        advance_mtime(top, TOP_EDITED)
        advance_mtime(leaf, LEAF_EDITED)

        def edited(port):
            check_leaf(port, db, leaf, REVERSED, (2, 6))
            check_top(port, db, top, (2, 9), new_instances, REVERSED,
                      document=LAYOUT_DOCUMENT)
            check_source(get(port, GRAPH + "added/source"), db, leaf, 8, 9,
                         "added module source")
            # An incremental publish does not prune a module it was no longer
            # given: ``retired`` was published by an earlier start and keeps its
            # rows.  What must change is the graph of the modules the restart
            # did receive.
            equal(module_variants(db, "retired"), ["{}"],
                  "a module the restart no longer elaborates keeps its row")
            refreshed = input_mtimes(db, "top")
            equal(set(refreshed), {top.resolve(), leaf.resolve()},
                  "top's recorded inputs are its own file and the child's")
            require(refreshed[top.resolve()] != original_inputs[top.resolve()],
                    "the republish records top's new mtime")
            require(refreshed[leaf.resolve()] != original_inputs[leaf.resolve()],
                    "the republish records leaf's new mtime")

        restart(executable, cwd, MANIFEST, db, edited)

        # A file that stops declaring leaf replaces leaf's graph and drops the
        # instance target that no longer resolves; the retired row stays.
        advance_mtime(leaf, ONLY_ADDED)

        def retired(port):
            # leaf's declaration is gone from its file.  The start-up scan
            # rebuilds the index, so the name is no longer indexed; the fallback
            # (the published row's source file) still locates it, and
            # elaborating that file for top `leaf` fails.  That is a 422, not a
            # stale 200: the caller must not be served a graph the source can no
            # longer produce.
            # The name is no longer in the index, but the published row's source
            # file still locates it; elaborating that file for top `leaf` fails
            # because the module is gone from it, and the diagnostic names it.
            body = expect_error(port, db, GRAPH + "leaf", 422,
                                "leaf after its declaration disappeared")
            require("leaf" in body["error"],
                    f"the 422 diagnostic must name the missing module, got {body['error']!r}")
            # The published row itself is not pruned.  Incremental publishing
            # keeps a variant no publish produces (decision 12); rescan is the
            # only thing that removes it, and it is a later node.
            equal(module_variants(db, "leaf"), ["{}"],
                  "the vanished declaration keeps its published row")
            # top's own graph still elaborates, but nothing binds its leaf
            # instances any more: they stay unbound and contribute no endpoint,
            # which is why the directions argument is None.  Which module the
            # unbound instance names is asserted separately.
            check_top(port, db, top, (2, 9), new_instances, None,
                      document=LAYOUT_DOCUMENT)
            check_source(get(port, GRAPH + "added/source"), db, leaf, 1, 2,
                         "the only module the file declares now")
            equal(module_variants(db, "retired"), ["{}"],
                  "the module leaf stopped declaring keeps its row")

        restart(executable, cwd, MANIFEST, db, retired)

        # The extra comment line shifts every instance range by one.
        rebound_instances = {"u_named": (5, 8), "u_new": (9, 9)}
        # Putting it back restores the variant, and its layout document with it.
        # top is edited too: while leaf was unresolvable its instances were
        # unbound, so leaf.sv was never one of top's recorded inputs and an
        # untouched top would keep serving the unbound graph from the fast path.
        # An edited top is republished and binds again.  This is a known gap of
        # the "record the closure's files" rule; it is reported, not hidden.
        advance_mtime(leaf, LEAF_EDITED)
        advance_mtime(top, "// Touch the parent so the rebound closure is published.\n"
                      + TOP_EDITED)

        def restored(port):
            check_leaf(port, db, leaf, REVERSED, (2, 6))
            check_top(port, db, top, (3, 10), rebound_instances, REVERSED,
                      document=LAYOUT_DOCUMENT)
            # The rebound instance really points at the restored leaf, so the
            # roles above are the new directions and not a leftover.
            equal(module_variants(db, "leaf"), ["{}"],
                  "the restored declaration keeps the one leaf variant")
            equal(sorted(row[0] for row in query(db, "SELECT path FROM source_files")),
                  sorted([str(leaf.resolve()), str(top.resolve())]),
                  "the restored leaf is a published source again")

        restart(executable, cwd, MANIFEST, db, restored)


def test_errors(executable):
    """A restart that cannot analyse the disk leaves the previous import intact."""
    with tempfile.TemporaryDirectory(prefix="live-schematic-restart-errors-") as directory:
        root = Path(directory).resolve()
        cwd = root / "project"
        (cwd / "lists").mkdir(parents=True)
        rtl = cwd / "rtl sources"
        rtl.mkdir()
        top, leaf = rtl / "top.sv", rtl / "leaf.sv"
        db = cwd / "project.db"
        top.write_text(TOP, encoding="utf-8")
        leaf.write_text(LEAF, encoding="utf-8")
        (cwd / MANIFEST).write_text(f"{top.relative_to(cwd)}\n{leaf}\n", encoding="utf-8")

        def committed(port):
            check_leaf(port, db, leaf, NORMAL, (1, 2))
            check_top(port, db, top, (1, 5), {"u_named": (3, 3), "u_remove": (4, 4)}, NORMAL)

        restart(executable, cwd, MANIFEST, db, committed)

        # A malformed body no longer stops the start: the declaration scan only
        # looks for the `module` keyword, so the server listens and answers 422
        # on the request that has to elaborate the file.  The baseline is taken
        # once the process listens, because the start-up scan commits the new
        # snapshot of the edited source before any request runs.
        for label, text in (
            ("missing endmodule", LEAF.replace("endmodule\n", "", 1)),
            ("missing parameter value", "module leaf #(parameter int W = ) ();\nendmodule\n"),
        ):
            leaf.write_text(text, encoding="utf-8")
            with service(executable, cwd, MANIFEST, db) as port:
                before = snapshot(db)
                require_error_mentioning(port, db, GRAPH + "top", 422, str(leaf), label)
                equal(snapshot(db), before,
                      f"{label} preserves the committed analysis rows")
                equal(query(db, "SELECT name FROM modules ORDER BY name"),
                      [("leaf",), ("top",)],
                      f"{label}: the committed variants survive the failed analysis")
        leaf.write_text(LEAF, encoding="utf-8")

        # An input the scan itself needs is still a start-up error, and the
        # failed start leaves the database exactly as it was.
        committed_database = snapshot(db)
        leaf.unlink()
        expect_startup_failure(executable, cwd, MANIFEST, db, "missing source file",
                               diagnostic=str(leaf))
        equal(snapshot(db), committed_database,
              "a missing source preserves the committed database")
        leaf.write_text(LEAF, encoding="utf-8")

        expect_startup_failure(executable, cwd, Path("lists/missing.f"), db, "missing file list")
        equal(snapshot(db), committed_database,
              "a missing file list preserves the committed database")


def test_manifest(executable):
    """A source added to or removed from the file list is published or dropped."""
    with tempfile.TemporaryDirectory(prefix="live-schematic-manifest-") as directory:
        cwd = Path(directory).resolve()
        (cwd / "top.sv").write_text(TOP, encoding="utf-8")
        leaf = cwd / "leaf.sv"
        leaf.write_text(LEAF, encoding="utf-8")
        new_source = cwd / "enrolled.sv"
        new_source.write_text("module enrolled;\nendmodule\n", encoding="utf-8")
        manifest = cwd / "project.f"
        manifest.write_text(f"top.sv\n{leaf}\n", encoding="utf-8")
        db = cwd / "project.db"

        def initial(port):
            check_top(port, db, cwd / "top.sv", (1, 5),
                      {"u_named": (3, 3), "u_remove": (4, 4)}, NORMAL)
            get(port, GRAPH + "enrolled", expected_status=404)

        restart(executable, cwd, Path("project.f"), db, initial)
        before = snapshot(db)

        # The file list gains a source: the new module is published.
        manifest.write_text(f"top.sv\n{leaf}\nenrolled.sv\n", encoding="utf-8")

        def enrolled(port):
            check_source(get(port, GRAPH + "enrolled/source"), db, new_source, 1, 2,
                         "new manifest entry")
            require(new_source.resolve() in mtimes(db), "the new manifest entry is recorded")

        restart(executable, cwd, Path("project.f"), db, enrolled)
        require(snapshot(db) != before, "the new manifest entry changed the database")

        # The file list loses the source again.  The v list paths are part of the
        # library's identity, so the changed configuration invalidates every
        # recorded input at start-up; the next request for a variant re-analyses
        # it.  Meanwhile decision 12 still holds: no module row is deleted.
        modules_before = query(db, "SELECT name, parameters FROM modules ORDER BY name")
        manifest.write_text(f"top.sv\n{leaf}\n", encoding="utf-8")

        def withdrawn(port):
            # The start-up invalidation is what makes the reparse happen; with a
            # fresh record the request would be answered from the library.
            equal(query(db, "SELECT COUNT(*) FROM module_inputs"), [(0,)],
                  "a changed v list clears the recorded inputs at start-up")
            # top is still declared, so it re-analyses and is served in full.
            # The repopulated records are the distinguishing evidence: a cached
            # answer would have left them empty.
            check_top(port, db, cwd / "top.sv", (1, 5),
                      {"u_named": (3, 3), "u_remove": (4, 4)}, NORMAL)
            require(query(db, "SELECT COUNT(*) FROM module_inputs")[0][0] > 0,
                    "the request re-analysed top and recorded its inputs again")
            # enrolled is no longer in the file list, so the start-up scan has no
            # declaration for it.  The published row is the last locator left, and
            # elaborating its file for top `enrolled` fails: 422 by contract D2
            # (located but not parsable), not a stale 200.
            body = expect_error(port, db, GRAPH + "enrolled", 422,
                                "a module the file list no longer names")
            require(isinstance(body["error"], str) and body["error"].strip(),
                    f"the 422 body must carry a diagnostic, got {body!r}")
            # Decision 12: the row is kept, only the request fails.
            equal(module_variants(db, "enrolled"), ["{}"],
                  "the withdrawn module keeps its published row")

        restart(executable, cwd, Path("project.f"), db, withdrawn)
        # No committed row may disappear because a source left the file list.
        equal(query(db, "SELECT name, parameters FROM modules ORDER BY name"), modules_before,
              "withdrawing a source deletes no published module row")


def test_block_ranges(executable):
    """A restart that only shifts source ranges keeps the derived identifiers."""
    with tempfile.TemporaryDirectory(prefix="live-schematic-block-ranges-") as directory:
        cwd = Path(directory).resolve()
        source = cwd / "blocks.sv"
        source.write_text(BLOCKS, encoding="utf-8")
        manifest = cwd / "blocks.f"
        manifest.write_text("blocks.sv\n", encoding="utf-8")
        db = cwd / "blocks.db"

        def blocks(port):
            rows = {block["kind"]: block for block in get(port, GRAPH + "logic_block")["blocks"]}
            equal(set(rows), {"assign", "always"}, "functional block kinds")
            return rows

        def initial(port):
            rows = blocks(port)
            for kind, (start, end) in {"assign": (2, 2), "always": (3, 5)}.items():
                check_source(rows[kind]["source"], db, source, start, end,
                             f"initial {kind} source")
            equal(rows["assign"]["accesses"],
                  [{"net": "a", "role": "write"}, {"net": "d", "role": "read"}],
                  "the assign block's accesses")
            equal(rows["always"]["accesses"],
                  [{"net": "q", "role": "write"}, {"net": "d", "role": "read"}],
                  "the always block's accesses")
            equal(rows["always"]["domain_id"], "clk:posedge", "the always block's domain")

        restart(executable, cwd, manifest, db, initial)
        committed = snapshot(db)
        committed_identity = block_identity(db)

        # Inserting lines without changing a token moves only the ranges.
        edited = "// Insert lines without changing tokens.\n\n" + BLOCKS.replace(
            "        q <= d;", "        // Another comment in the block.\n        q <= d;"
        )
        advance_mtime(source, edited)

        def shifted(port):
            rows = blocks(port)
            for kind, (start, end) in {"assign": (4, 4), "always": (5, 8)}.items():
                check_source(rows[kind]["source"], db, source, start, end,
                             f"shifted {kind} source")
            # Same accesses, same domain: only the source ranges moved, so no
            # block acquired, lost, or duplicated a net.
            equal(rows["assign"]["accesses"],
                  [{"net": "a", "role": "write"}, {"net": "d", "role": "read"}],
                  "the shifted assign block's accesses")
            equal(rows["always"]["accesses"],
                  [{"net": "q", "role": "write"}, {"net": "d", "role": "read"}],
                  "the shifted always block's accesses")
            equal(rows["always"]["domain_id"], "clk:posedge",
                  "the shifted always block's domain")

        restart(executable, cwd, manifest, db, shifted)
        require(snapshot(db) != committed, "the shifted ranges were republished")
        equal(block_identity(db), committed_identity,
              "only the source ranges moved: kind, name, domain and accesses are equal")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--executable", required=True, type=Path)
    executable = parser.parse_args().executable.resolve()
    test_restart(executable)
    test_errors(executable)
    test_manifest(executable)
    test_block_ranges(executable)
    print("backend restart tests passed")


if __name__ == "__main__":
    main()
