#!/usr/bin/env python3
"""Verify the on-demand analysis path: request-driven publishing and staleness.

The node changes what a request means.  Start-up reads the v list, scans the
ordinary sources for `module` declarations and listens; nothing is elaborated
and `modules` stays empty.  `GET /api/modules/<name>` makes its argument the
top: the first request of an unpublished variant locates the declaring file,
elaborates that closure incrementally and returns the graph; later requests are
served from the database as long as every file recorded in `module_inputs`
still has the recorded mtime.

The checks map onto the node contract as:

    A  start-up indexes declarations, analyses nothing        test_startup_state
    B  first request analyses, repeats are byte-identical     test_first_request
    C  two tops accumulate                                    test_cumulative
    D  publishing B leaves A's graph/layout/blocks alone      test_cumulative
    E  -v fallback, backfill, index miss is 404               test_library_sources
    F  mtime staleness of the top and of a dependency         test_staleness
    G  only mtime is trusted                                  test_only_mtime
    H  a deleted dependency is stale and surfaces the error   test_missing_dependency
    I  a top without default parameters is 422                test_required_parameters
    (J, a broken source no longer stopping start-up, is exercised by
      test_startup_query.test_startup_does_not_analyse)

test_stale_non_default_variant is the regression for a stale non-default
variant being served from its old records instead of being re-analysed.

Everything is compared exactly: the returned bytes, the rows of every analysis
table, the recorded inputs, and the source snapshots.
"""
from __future__ import annotations

import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import tempfile

from test_logic_blocks import request
from test_startup_query import (SCHEMA_VERSION, declaration_rows, equal, expect_error,
                                get, indexed_modules, module_inputs, module_url,
                                published_modules, published_variants, query, raw_body,
                                raw_get, require, service, snapshot, source_paths, warm)


GRAPH = "/api/modules/"
BLOCKS = "/logic-blocks"
LAYOUT = "/layout"

# The fixture is a three-level tree so that a dependency two levels below the
# requested top can be shown to invalidate it:
#
#   top_a.sv  top_a  -> leaf (direct child), needs #(.R(3))
#   top_b.sv  top_b  -> leaf, under a different instance name
#   top_c.sv  top_c  -> mid -> leaf
#   mid.sv    mid    -> leaf
#   leaf.sv   leaf   -> `include "hdr.svh" (the macro decides an internal width)
#   needs.sv  needs  #(parameter int R) with no default
#   v_top.sv  v_top  -> lib_b, which lives in a `-v` file
#
# lib_a is a `-v` module nothing instantiates; lib_b is reached only through
# v_top, which is how a `-v` file gets backfilled mid-run.
HEADER = "`define LEAF_W 4\n"
HEADER_WIDE = "`define LEAF_W 6\n"
LEAF = """`include "hdr.svh"
module leaf #(
    parameter int W = 8
) (
    input wire din,
    output logic dout
);
    logic [`LEAF_W-1:0] tmp;
    assign tmp = {`LEAF_W{din}};
    assign dout = tmp[0];
endmodule
"""
# Swapping the port directions changes the endpoint roles recorded on every
# module that instantiates leaf, while leaf's own source text keeps its shape.
LEAF_FLIPPED = """`include "hdr.svh"
module leaf #(
    parameter int W = 8
) (
    output wire din,
    input logic dout
);
    logic [`LEAF_W-1:0] tmp;
    assign tmp = {`LEAF_W{dout}};
    assign din = tmp[0];
endmodule
"""
MID = """module mid(input logic din, output logic dout);
    leaf u_leaf(.din(din), .dout(dout));
endmodule
"""
TOP_A = """module top_a(input logic din, output logic dout);
    leaf u_leaf(.din(din), .dout(dout));
    leaf #(.W(4)) u_narrow(.din(din), .dout(dout));
    needs #(.R(3)) u_needs();
endmodule
"""
# The second instance only exists in this variant, so it proves the graph was
# reparsed rather than served from the cache.
TOP_A_WIDE = """module top_a(input logic din, output logic dout);
    leaf u_leaf(.din(din), .dout(dout));
    leaf #(.W(4)) u_narrow(.din(din), .dout(dout));
    leaf u_leaf_second(.din(din), .dout());
    needs #(.R(3)) u_needs();
endmodule
"""
TOP_B = """module top_b(input logic din, output logic dout);
    leaf u_leaf_b(.din(din), .dout(dout));
endmodule
"""
TOP_C = """module top_c(input logic din, output logic dout);
    mid u_mid(.din(din), .dout(dout));
endmodule
"""
NEEDS = """module needs #(
    parameter int R
) (
    input logic [R-1:0] rin,
    output logic [R-1:0] rout
);
    assign rout = rin;
endmodule
"""
V_TOP = """module v_top(input logic din, output logic dout);
    lib_b u_lib(.d(din), .q(dout));
endmodule
"""
LIB_A = """module lib_a(input logic d, output logic q);
    logic mid;
    assign mid = ~d;
    assign q = mid;
endmodule
"""
LIB_B = """module lib_b(input logic d, output logic q);
    assign q = d;
endmodule
"""
ORDINARY = ("leaf", "mid", "needs", "top", "v_top")
LIBRARY = ("lib_a", "lib_b")
# leaf.sv holds leaf only; top.sv holds the three tops.
TOP_SOURCE = TOP_A + TOP_B + TOP_C
LAYOUT_DOCUMENT = {"nodes": [{"id": "u_leaf", "at": [17, 29]}],
                   "wires": [{"points": [[1, 2], [3, 4]]}]}


def write_project(cwd):
    """Write the whole fixture and return a dict of the paths it created."""
    (cwd / "inc").mkdir(parents=True, exist_ok=True)
    (cwd / "lib").mkdir(parents=True, exist_ok=True)
    paths = {
        "header": cwd / "inc" / "hdr.svh",
        "leaf": cwd / "leaf.sv",
        "mid": cwd / "mid.sv",
        "top": cwd / "top.sv",
        "needs": cwd / "needs.sv",
        "v_top": cwd / "v_top.sv",
        "lib_a": cwd / "lib" / "lib_a.sv",
        "lib_b": cwd / "lib" / "lib_b.sv",
        "manifest": cwd / "project.f",
    }
    paths["header"].write_text(HEADER, encoding="utf-8")
    paths["leaf"].write_text(LEAF, encoding="utf-8")
    paths["mid"].write_text(MID, encoding="utf-8")
    paths["top"].write_text(TOP_SOURCE, encoding="utf-8")
    paths["needs"].write_text(NEEDS, encoding="utf-8")
    paths["v_top"].write_text(V_TOP, encoding="utf-8")
    paths["lib_a"].write_text(LIB_A, encoding="utf-8")
    paths["lib_b"].write_text(LIB_B, encoding="utf-8")
    paths["manifest"].write_text(
        "+incdir+inc\n" + "".join(f"{name}.sv\n" for name in ORDINARY)
        + "".join(f"-vlib/{name}.sv\n" for name in LIBRARY), encoding="utf-8")
    return paths


def advance_mtime(path, text):
    """Rewrite ``path`` and move its mtime forward, leaving the content's peers alone."""
    old = path.stat()
    path.write_text(text, encoding="utf-8")
    os.utime(path, ns=(old.st_atime_ns, old.st_mtime_ns + 2_000_000_000))


def endpoint_roles(graph):
    """{net: {(instance, port, role)}} of one module graph."""
    return {net["name"]: {(row["instance"], row["port"], row["role"])
                          for row in net["endpoints"]}
            for net in graph["nets"]}


def leaf_roles(graph, instance):
    """{net: {(port, role)}} of the endpoints ``instance`` contributes.

    The fixture's leaf drives an input port and consumes an output port under the
    original direction, so the whole mapping flips when leaf's directions do.
    """
    roles = endpoint_roles(graph)
    return {name: {(port, role) for owner, port, role in entries if owner == instance}
            for name, entries in roles.items()
            if any(owner == instance for owner, _, _ in entries)}


def source_row(db, path):
    rows = query(db, "SELECT mtime FROM source_files WHERE path = ?", (str(path.resolve()),))
    require(rows, f"{path} has no source_files row")
    return rows[0][0]


def test_startup_state(executable):
    """A: a clean start indexes the declarations and elaborates nothing."""
    with tempfile.TemporaryDirectory(prefix="live-schematic-on-demand-start-") as directory:
        cwd = Path(directory).resolve()
        paths = write_project(cwd)
        db = cwd / "project.db"
        with service(executable, cwd, paths["manifest"], db) as port:
            equal(query(db, "SELECT COUNT(*) FROM modules"), [(0,)],
                  "A: a clean start publishes no module graph")
            equal(query(db, "SELECT COUNT(*) FROM module_inputs"), [(0,)],
                  "A: nothing was analysed, so no input is recorded")
            equal(query(db, "PRAGMA user_version"), [(SCHEMA_VERSION,)],
                  "A: the start creates the on-demand schema version")
            # Both the leaf/top source and every other ordinary source are
            # indexed, including the ones that only declare a module.
            equal(sorted(declaration_rows(db)), sorted(
                [(paths["leaf"].resolve(), "leaf", 0),
                 (paths["mid"].resolve(), "mid", 0),
                 (paths["top"].resolve(), "top_a", 0),
                 (paths["top"].resolve(), "top_b", 0),
                 (paths["top"].resolve(), "top_c", 0),
                 (paths["needs"].resolve(), "needs", 0),
                 (paths["v_top"].resolve(), "v_top", 0)]),
                  "A: the start-up scan indexes exactly the ordinary declarations")
            equal(source_paths(db), {paths[stem].resolve() for stem in ORDINARY},
                  "A: every ordinary source has a snapshot")
            # D3: a `-v` file is neither indexed nor snapshotted at start-up.
            equal([row for row in declaration_rows(db) if row[2] != 0], [],
                  "A: no `-v` declaration reaches the start-up index")
            for key in LIBRARY:
                require(paths[key].resolve() not in source_paths(db),
                        f"A: the `-v` file {key} must not have a snapshot at start-up")
            equal(query(db, "PRAGMA foreign_key_check"), [], "A: valid foreign keys")
            # The server is alive and answering: the scan did not need to analyse.
            require(db.is_file(), "A: the start did not create the database")


def test_first_request(executable):
    """B: the first request of a top analyses it, and repeats are identical."""
    with tempfile.TemporaryDirectory(prefix="live-schematic-on-demand-first-") as directory:
        cwd = Path(directory).resolve()
        paths = write_project(cwd)
        db = cwd / "project.db"
        with service(executable, cwd, paths["manifest"], db) as port:
            status, first = raw_body(port, module_url("top_a"))
            equal(status, 200, f"B: GET an unanalysed top ({first!r})")
            graph = get(port, module_url("top_a"))
            equal(graph["name"], "top_a", "B: the requested top is the analysed top")
            # The graph itself is complete: the passed leaf direction makes
            # u_leaf consume din and drive dout.
            equal(named_instances(graph), ["u_leaf", "u_narrow", "u_needs"],
                  "B: the top's instances")
            equal(leaf_roles(graph, "u_leaf"),
                  {"din": {("din", "consumer")}, "dout": {("dout", "driver")}},
                  "B: the instance endpoint roles")
            # The publish happened on the request, and it recorded the files the
            # variant was computed from, the reachable header included.
            equal(published_modules(db), ["leaf", "needs", "top_a"],
                  "B: requesting top_a publishes exactly its closure")
            equal(published_variants(db, "leaf"), ['{"W":"4"}', '{"W":"8"}'],
                  "B: the closure publishes the leaf variants it reaches")
            # Each variant records its own file, closure, children's inputs and
            # the sources ahead of it; mid/needs precede top, leaf/mid precede needs.
            inputs = {(name, path) for name, _, path, _ in module_inputs(db)}
            equal(sorted(inputs), sorted(
                [("top_a", paths["top"].resolve()),
                 ("top_a", paths["leaf"].resolve()),
                 ("top_a", paths["mid"].resolve()),
                 ("top_a", paths["header"].resolve()),
                 ("top_a", paths["needs"].resolve()),
                 ("leaf", paths["leaf"].resolve()),
                 ("leaf", paths["header"].resolve()),
                 ("needs", paths["needs"].resolve()),
                 ("needs", paths["leaf"].resolve()),
                 ("needs", paths["mid"].resolve())]),
                  "B: module_inputs records every file each variant was computed from")
            # The header is a dependency held as a source snapshot, not a
            # declared source: it has no declaration row.
            require(paths["header"].resolve() in source_paths(db),
                    "B: the analysed header has a snapshot")
            equal([row for row in declaration_rows(db)
                   if row[0] == paths["header"].resolve()], [],
                  "B: a header contributes no declaration row")
            # B: the repeated request is byte-identical and writes nothing.
            before = snapshot(db)
            equal(raw_body(port, module_url("top_a")), (status, first),
                  "B: the second request answers the identical bytes")
            equal(snapshot(db), before,
                  "B: the fast path must not write the database at all")
            # A name declared nowhere is a 404 and leaves the database alone.
            expect_error(port, db, module_url("ghost"), 404,
                         "B: a module declared nowhere is not found")


def named_instances(graph):
    return sorted(row["name"] for row in graph["instances"])


def test_cumulative(executable):
    """C/D: two tops accumulate, and publishing the second leaves the first alone."""
    with tempfile.TemporaryDirectory(prefix="live-schematic-on-demand-cumulative-") as directory:
        cwd = Path(directory).resolve()
        paths = write_project(cwd)
        db = cwd / "project.db"
        with service(executable, cwd, paths["manifest"], db) as port:
            warm(port, "top_a")
            # D: give top_a a layout document and a logic block with a member so
            # the incremental publish has state it could damage.
            status, body = request(port, "PUT", module_url("top_a") + LAYOUT,
                                   json.dumps(LAYOUT_DOCUMENT))
            equal((status, body), (200, {"status": "ok"}), "D: the top_a layout write")
            status, block = request(port, "POST", module_url("top_a") + BLOCKS,
                                    {"name": "region"}, expected_status=201)
            equal(block["name"], "region", "D: the created logic block")
            status, body = request(port, "PUT",
                                   f"{module_url('top_a')}{BLOCKS}/{block['id']}/members",
                                   {"members": [{"kind": "instance", "name": "u_leaf"}]})
            equal((status, body), (200, {"status": "ok"}), "D: the logic block members")
            first_graph = raw_body(port, module_url("top_a"))
            first_blocks = raw_body(port, module_url("top_a") + BLOCKS)
            first_layout = query(db, "SELECT module_name, parameters, layout_json, updated_at "
                                     "FROM module_layouts ORDER BY module_name, parameters")
            first_inputs = [row for row in module_inputs(db) if row[0] == "top_a"]
            first_rows = query(db, """
                SELECT i.name, i.target_module_name FROM instances i
                JOIN modules m ON m.id = i.module_id WHERE m.name = 'top_a'
                ORDER BY i.name""")

            # C/D: the second top shares leaf with the first, so its publish
            # replaces the very rows top_a's graph was built from.
            warm(port, "top_b")
            equal(raw_body(port, module_url("top_a")), first_graph,
                  "D: top_a's graph is byte-identical after publishing top_b")
            equal(raw_body(port, module_url("top_a") + BLOCKS), first_blocks,
                  "D: top_a's logic blocks are byte-identical after publishing top_b")
            equal(query(db, "SELECT module_name, parameters, layout_json, updated_at "
                            "FROM module_layouts ORDER BY module_name, parameters"), first_layout,
                  "D: the layout document row is untouched, updated_at included")
            equal([row for row in module_inputs(db) if row[0] == "top_a"], first_inputs,
                  "D: top_a's recorded inputs are not refreshed by an unrelated publish")
            equal(query(db, """
                SELECT i.name, i.target_module_name FROM instances i
                JOIN modules m ON m.id = i.module_id WHERE m.name = 'top_a'
                ORDER BY i.name"""), first_rows,
                  "D: top_a's instance rows are unchanged")

            # C: both graphs coexist, and both are still served.
            equal(published_modules(db), ["leaf", "needs", "top_a", "top_b"],
                  "C: the two closures coexist in the database")
            equal(leaf_roles(get(port, module_url("top_b")), "u_leaf_b"),
                  {"din": {("din", "consumer")}, "dout": {("dout", "driver")}},
                  "C: top_b's graph is correct alongside top_a's")
            # The shared leaf variant was replaced once, not duplicated.
            equal(query(db, "SELECT name, parameters, COUNT(*) FROM modules "
                            "GROUP BY name, parameters HAVING COUNT(*) > 1"), [],
                  "C: no module variant is duplicated")
            equal(query(db, "PRAGMA foreign_key_check"), [], "C: valid foreign keys after both")
            equal(query(db, "SELECT path, COUNT(*) FROM source_files GROUP BY path "
                            "HAVING COUNT(*) > 1"), [], "C: no source row is duplicated")


def test_library_sources(executable):
    """E: `-v` fallback, backfill with from_library=1, and the 404 index miss."""
    with tempfile.TemporaryDirectory(prefix="live-schematic-on-demand-v-") as directory:
        cwd = Path(directory).resolve()
        paths = write_project(cwd)
        db = cwd / "project.db"
        with service(executable, cwd, paths["manifest"], db) as port:
            # An index miss is a 404 and does not analyse anything.
            expect_error(port, db, module_url("ghost"), 404,
                         "E: a module declared nowhere is 404")
            equal(query(db, "SELECT COUNT(*) FROM modules"), [(0,)],
                  "E: an index miss publishes nothing")

            # E: a `-v` module is requested directly, before any backfill.  The
            # request must scan the in-memory `-v` texts instead of the index.
            graph = get(port, module_url("lib_a"))
            equal(graph["name"], "lib_a", "E: a `-v` module is a valid top")
            equal((db.parent / graph["source"]["file"]).resolve(), paths["lib_a"].resolve(),
                  "E: the `-v` module's source is its library file")
            # The closure touched the library file, so the publish backfilled it.
            equal([row for row in declaration_rows(db) if row[1] == "lib_a"],
                  [(paths["lib_a"].resolve(), "lib_a", 1)],
                  "E: the touched `-v` file is backfilled with from_library=1")
            require(paths["lib_a"].resolve() in source_paths(db),
                    "E: the backfilled library file has a snapshot")
            # The untouched library file stays out of both tables.
            equal([row for row in declaration_rows(db) if row[1] == "lib_b"], [],
                  "E: an untouched `-v` module has no index row")
            require(paths["lib_b"].resolve() not in source_paths(db),
                    "E: an untouched `-v` file has no snapshot")
            equal([row for row in declaration_rows(db)
                   if row[2] == 1 and row[0] != paths["lib_a"].resolve()], [],
                  "E: exactly the touched library file is marked")

            # E: a top whose closure reaches the other library file backfills it
            # too, which is the same rule applied to an instantiated `-v` module.
            warm(port, "v_top")
            equal([row for row in declaration_rows(db) if row[1] == "lib_b"],
                  [(paths["lib_b"].resolve(), "lib_b", 1)],
                  "E: a `-v` module reached through a closure is backfilled")
            # Now that it is indexed, the direct request takes the index path.
            equal(get(port, module_url("lib_b"))["name"], "lib_b",
                  "E: the backfilled library module is queryable directly")
            # Ordinary sources keep from_library=0.
            equal({row[2] for row in declaration_rows(db)
                   if row[0] in {paths[key].resolve() for key in ORDINARY}}, {0},
                  "E: ordinary declarations keep from_library=0")


def test_staleness(executable):
    """F: an edited top and an edited dependency both invalidate by mtime."""
    with tempfile.TemporaryDirectory(prefix="live-schematic-on-demand-stale-") as directory:
        cwd = Path(directory).resolve()
        paths = write_project(cwd)
        db = cwd / "project.db"
        with service(executable, cwd, paths["manifest"], db) as port:
            graph = get(port, module_url("top_a"))
            equal(leaf_roles(graph, "u_leaf"),
                  {"din": {("din", "consumer")}, "dout": {("dout", "driver")}},
                  "F: the initial leaf direction")
            recorded_leaf = source_row(db, paths["leaf"])
            recorded_top = source_row(db, paths["top"])

            # F: only the child's source changes.  top_a's own file is not
            # touched, so a graph that only watched its own file would keep the
            # old roles.
            advance_mtime(paths["leaf"], LEAF_FLIPPED)
            equal(paths["top"].read_text(encoding="utf-8"), TOP_SOURCE,
                  "F: the top's own source is unchanged")
            updated = get(port, module_url("top_a"))
            equal(leaf_roles(updated, "u_leaf"),
                  {"din": {("din", "driver")}, "dout": {("dout", "consumer")}},
                  "F: changing only the child updates the top's endpoint roles")
            leaf_after_flip = source_row(db, paths["leaf"])
            require(leaf_after_flip != recorded_leaf,
                    "F: the republish records the child's new mtime")
            equal(source_row(db, paths["top"]), recorded_top,
                  "F: the top's own source snapshot is not rewritten")
            # The child's own graph follows its source too.
            equal({row["name"]: row["direction"]
                   for row in get(port, module_url("leaf"))["ports"]},
                  {"din": "output", "dout": "input"},
                  "F: the child's own graph reflects its new directions")

            # F: a dependency two levels below is recorded in the top's inputs,
            # even though it cannot change the top's own flattened graph.
            warm(port, "top_c")
            # top_c only reaches leaf through mid; both files plus the header
            # must be recorded, or a change two levels down would not expire it.
            recorded_top_c = {(name, path) for name, _, path, _ in module_inputs(db)
                              if name == "top_c"}
            require({("top_c", paths["top"].resolve()),
                     ("top_c", paths["mid"].resolve())} <= recorded_top_c,
                    f"F: the recorded inputs name the top and its child: {recorded_top_c!r}")

            # F: the top's own source changes, so its own graph is republished.
            advance_mtime(paths["top"], TOP_A_WIDE + TOP_B + TOP_C)
            widened = get(port, module_url("top_a"))
            equal(named_instances(widened),
                  ["u_leaf", "u_leaf_second", "u_narrow", "u_needs"],
                  "F: editing the top's source republishes its graph")
            require(source_row(db, paths["top"]) != recorded_top,
                    "F: the republish records the top's new mtime")
            # The leaf was edited by the earlier step, so its snapshot must be
            # the newer one and must not have been refreshed again here.
            equal(source_row(db, paths["leaf"]), leaf_after_flip,
                  "F: an unrelated edit refreshes no other source snapshot")


def test_only_mtime(executable):
    """G: content changes that keep the mtime are not noticed, by design."""
    with tempfile.TemporaryDirectory(prefix="live-schematic-on-demand-mtime-") as directory:
        cwd = Path(directory).resolve()
        paths = write_project(cwd)
        db = cwd / "project.db"
        with service(executable, cwd, paths["manifest"], db) as port:
            get(port, module_url("top_a"))
            published = raw_body(port, module_url("top_a"))
            saved = paths["leaf"].stat()
            # The content really changes; only the timestamp is put back.
            paths["leaf"].write_text(LEAF_FLIPPED, encoding="utf-8")
            os.utime(paths["leaf"], ns=(saved.st_atime_ns, saved.st_mtime_ns))
            equal(paths["leaf"].read_text(encoding="utf-8"), LEAF_FLIPPED,
                  "G: the leaf content on disk is the flipped variant")
            before = snapshot(db)
            equal(raw_body(port, module_url("top_a")), published,
                  "G: an unchanged mtime serves the previously published graph")
            equal(snapshot(db), before,
                  "G: the fast path did not reparse and did not write the database")
            # Moving the mtime is the one signal that flips the result.
            os.utime(paths["leaf"], ns=(saved.st_atime_ns, saved.st_mtime_ns + 2_000_000_000))
            flipped = get(port, module_url("top_a"))
            equal(leaf_roles(flipped, "u_leaf"),
                  {"din": {("din", "driver")}, "dout": {("dout", "consumer")}},
                  "G: a moved mtime lets the same content be picked up")
            require(snapshot(db) != before,
                    "G: the stale-mtime request did reparse and republish")


def test_missing_dependency(executable):
    """H: a deleted dependency is treated as stale and surfaces the error."""
    with tempfile.TemporaryDirectory(prefix="live-schematic-on-demand-missing-") as directory:
        cwd = Path(directory).resolve()
        paths = write_project(cwd)
        db = cwd / "project.db"
        with service(executable, cwd, paths["manifest"], db) as port:
            warm(port, "top_c")
            graph = get(port, module_url("top_c"))
            equal(leaf_roles(graph, "u_mid"),
                  {"din": {("din", "consumer")}, "dout": {("dout", "driver")}},
                  "H: the initial top_c graph")
            require(("top_c", paths["mid"].resolve()) in
                    {(name, path) for name, _, path, _ in module_inputs(db)},
                    "H: top_c records the child it instantiates")
            committed = snapshot(db)
            # mid.sv is top_c's dependency, not top_c's own file.  The variant
            # is recorded against mid.sv's mtime, so deleting the file has to
            # make the next request stale; a check limited to the top's own file
            # would happily serve the cached graph.
            paths["mid"].unlink()
            body = expect_error(port, db, module_url("top_c"), 422,
                                "H: a deleted dependency makes the reparse fail")
            require("mid.sv" in body["error"],
                    f"H: the diagnostic must name the missing source, got {body['error']!r}")
            equal(snapshot(db), committed,
                  "H: the failed reparse leaves the committed analysis alone")
            # The child's own graph is the same story, one level down.
            expect_error(port, db, module_url("mid"), 422,
                         "H: the deleted module itself reports the read failure")
            # Restoring the dependency with a narrower port is picked up, so the
            # recovery is a real reparse and not the old graph coming back.
            paths["mid"].write_text(
                "module mid(input logic din, output logic dout);\n"
                "    leaf u_leaf(.din(din), .dout(dout));\n"
                "    logic unused_net;\n"
                "endmodule\n", encoding="utf-8")
            os.utime(paths["mid"], ns=(paths["mid"].stat().st_atime_ns,
                                       paths["mid"].stat().st_mtime_ns + 2_000_000_000))
            restored = get(port, module_url("top_c"))
            equal(leaf_roles(restored, "u_mid"),
                  {"din": {("din", "consumer")}, "dout": {("dout", "driver")}},
                  "H: the restored dependency is read again")
            equal(sorted(row["name"] for row in get(port, module_url("mid"))["nets"]),
                  ["din", "dout", "unused_net"],
                  "H: the restored child graph is the new source's, not the old one")


def test_required_parameters(executable):
    """I: a top without default parameters fails the analysis with 422."""
    with tempfile.TemporaryDirectory(prefix="live-schematic-on-demand-params-") as directory:
        cwd = Path(directory).resolve()
        paths = write_project(cwd)
        db = cwd / "project.db"
        with service(executable, cwd, paths["manifest"], db) as port:
            # I: `needs` has a parameter without a default, so no default variant
            # can be elaborated.  The module has never parsed, so the request
            # attempts the analysis and the elaboration failure is the answer.
            # Contract D2: 404 needs a successfully parsed top, 422 is the parse.
            body = expect_error(port, db, module_url("needs"), 422,
                                "I: a top without default parameters is 422")
            require("needs" in body["error"],
                    f"I: the diagnostic must name the module, got {body['error']!r}")
            equal(query(db, "SELECT COUNT(*) FROM modules"), [(0,)],
                  "I: the failed analysis publishes no module")
            equal(query(db, "SELECT COUNT(*) FROM module_inputs"), [(0,)],
                  "I: the failed analysis records no input")
            # The same holds for a parameterised request: nothing has been
            # published, so there is no variant to select and the analysis runs.
            expect_error(port, db, module_url("needs") + "?R=3", 422,
                         "I: a parameterised request of an unparsed top is 422")
            # A healthy top that instantiates `needs` publishes the R=3 variant on
            # the way, so the failed attempts above committed nothing permanent.
            warm(port, "top_a")
            equal(published_variants(db, "needs"), ['{"R":"3"}'],
                  "I: the closure publishes the required-parameter variant it uses")
            equal(get(port, module_url("needs") + "?R=3")["parameters"], {"R": "3"},
                  "I: the published variant answers its parameter mapping")
            # Contract D2 says a *parse* failure is 422, and that is what a
            # default request for `needs` always is: the elaboration needs a
            # default parameter value it does not have, so the request cannot be
            # answered from a published variant.  The published R=3 variant is
            # reachable, but the module never yields a default one.
            expect_error(port, db, module_url("needs"), 422,
                         "I: even a parsed module without a default variant is 422")
            expect_error(port, db, module_url("needs") + "?R=4", 422,
                         "I: an unproduced required-parameter value is 422 as well")
            expect_error(port, db, module_url("needs") + "?Z=1", 400,
                         "I: an unknown parameter name is 400")

            # 4.2 on a module whose default variant *is* published: `leaf` has
            # W=8 and W=4 in the closure, so W=2 is a combination that was never
            # produced.  That is a 404 and is not retried.
            equal(published_variants(db, "leaf"), ['{"W":"4"}', '{"W":"8"}'],
                  "I: the closure published the two leaf variants it reaches")
            expect_error(port, db, module_url("leaf") + "?W=2", 404,
                         "I: a parameter combination the closure never produced is 404")
            expect_error(port, db, module_url("leaf") + "?W=99", 404,
                         "I: another unproduced combination is 404 too")
            # Hitting the published variants still works, so the 404 above is
            # about the combination and not about leaf.
            equal(get(port, module_url("leaf") + "?W=4")["parameters"], {"W": "4"},
                  "I: a published parameter combination answers")
            equal(get(port, module_url("leaf"))["parameters"], {"W": "8"},
                  "I: the default variant answers")


def test_stale_non_default_variant(executable):
    """A stale non-default variant must not be served from its old records.

    The library row for ``leaf#W=4`` was computed from the old leaf.sv.  When the
    source changes, that row is stale; a request for it may not answer with the
    old graph.  Elaborating this top cannot reproduce W=4 any more (the top is
    what produces it), so the answer is 404 — but only after the re-analysis
    really ran, which the default variant's refreshed ports prove.
    """
    leaf_text = """module leaf #(parameter int W = 8)(
    input logic d,
    output logic q
);
    assign q = d;
endmodule
"""
    # The top instantiates the default variant and the W=4 one, so requesting it
    # publishes both and W=4 exists only because this closure produced it.
    top_text = """module top(input logic d, output logic q);
    leaf u_default(.d(d), .q(q));
    leaf #(.W(4)) u_narrow(.d(d), .q());
endmodule
"""
    with tempfile.TemporaryDirectory(prefix="live-schematic-on-demand-stale-variant-") as directory:
        cwd = Path(directory).resolve()
        leaf, top, manifest = cwd / "leaf.sv", cwd / "top.sv", cwd / "project.f"
        leaf.write_text(leaf_text, encoding="utf-8")
        top.write_text(top_text, encoding="utf-8")
        manifest.write_text("top.sv\nleaf.sv\n", encoding="utf-8")
        db = cwd / "project.db"
        with service(executable, cwd, manifest, db) as port:
            # Prerequisite: the closure really published both variants, and the
            # W=4 graph is the old one (no `extra` port).
            warm(port, "top")
            equal(published_variants(db, "leaf"), ['{"W":"4"}', '{"W":"8"}'],
                  "the closure publishes the W=4 and the default variant")
            wide = get(port, module_url("leaf") + "?W=4")
            equal(sorted(row["name"] for row in wide["nets"]), ["d", "q"],
                  "the W=4 variant before the edit has the old net set")
            nets_before = sorted(row["name"] for row in wide["nets"])

            # Only leaf.sv changes: top.sv is untouched, so the top's own graph
            # is not what expires — the child variant is.
            advance_mtime(leaf, leaf_text.replace("    input logic d,",
                                                  "    input logic extra,\n    input logic d,"))
            equal(top.read_text(encoding="utf-8"), top_text,
                  "the top's source is unchanged by the edit")

            # THE ASSERTION: a stale non-default variant may not answer 200 with
            # its old graph.  Elaborating `top` no longer produces W=4, so the
            # re-analysis cannot serve this combination.
            #
            # A bare call, not ``expect_error``: this 404 is reached *after* a
            # real re-analysis, which legitimately rewrites the default variant's
            # rows and module_inputs.  Requiring an unchanged database here would
            # assert the opposite of what the contract wants.
            status, body = raw_get(port, module_url("leaf") + "?W=4")
            equal(status, 404,
                  "a stale non-default variant is not served from old records")
            require(isinstance(body, dict) and isinstance(body.get("error"), str)
                    and body["error"].strip(),
                    f"the 404 body must carry a diagnostic, got {body!r}")
            # The row itself is kept (decision 12); only the answer is a 404.
            equal(published_variants(db, "leaf"), ['{"W":"4"}', '{"W":"8"}'],
                  "the stale variant keeps its published row")

            # The 404 must not be an artefact of the re-analysis never running:
            # the default variant's fresh ports prove leaf.sv was re-read.
            refreshed = get(port, module_url("leaf"))
            equal(refreshed["parameters"], {"W": "8"},
                  "the default variant is the one the reparse produced")
            equal(sorted(row["name"] for row in refreshed["nets"]),
                  ["d", "extra", "q"],
                  "the default variant reflects the edited source")
            require("extra" in {row["name"] for row in refreshed["nets"]},
                    "the reparse really read the new port")
            # And the old W=4 net set is not what came back above.
            require(nets_before != sorted(row["name"] for row in refreshed["nets"]),
                    "the served graph is not the pre-edit one")

            # The 404 is "this top's closure no longer produces W=4", not a
            # permanent failure: requesting the top republishes both variants.
            warm(port, "top")
            restored = get(port, module_url("leaf") + "?W=4")
            equal(sorted(row["name"] for row in restored["nets"]),
                  ["d", "extra", "q"],
                  "after the top is re-analysed the W=4 variant is served again, freshly")
            equal(published_variants(db, "leaf"), ['{"W":"4"}', '{"W":"8"}'],
                  "both variants are current again after the top request")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--executable", required=True, type=Path)
    executable = parser.parse_args().executable.resolve()
    test_startup_state(executable)
    test_first_request(executable)
    test_cumulative(executable)
    test_library_sources(executable)
    test_staleness(executable)
    test_only_mtime(executable)
    test_missing_dependency(executable)
    test_required_parameters(executable)
    test_stale_non_default_variant(executable)
    print("backend on-demand analysis tests passed")


if __name__ == "__main__":
    main()
