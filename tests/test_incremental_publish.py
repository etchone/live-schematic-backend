#!/usr/bin/env python3
"""Verify that ``Storage::publish`` replaces one module variant at a time.

The reparse endpoints are gone, so every publish this test observes is the
start-up publish of a fresh process.  "Publish one closure, then publish
another closure" is therefore modelled as two restarts on the same database,
with the file list naming the sources each closure is expected to elaborate.

The fixture is shaped so that one module's graph references nets of another:

    top_a.sv   top_a instantiates leaf and ring
    top_b.sv   top_b instantiates leaf, and later a second leaf too
    leaf.sv    leaf, plus leaf_lib, which only the first file list publishes
    ring.sv    ring, reachable only from the first closure
    spare.sv   spare, which no closure instantiates

``leaf_lib`` is declared beside ``leaf`` but nothing instantiates it, so it is
published only because the first closure names its file.  The second closure
leaves that file out: a publish that cleared the analysis tables would drop
``leaf_lib``, an incremental one keeps it.  That is the observable difference.

The contract's seven required checks map onto this file as:

    idempotency            test_idempotent
    per-variant replace    test_module_replacement
    no residue             check_no_residue, called for every published module
    logic-block rebinding  test_logic_block_rebinding
    layout documents       test_layouts_untouched
    transactionality       test_publish_failure_rolls_back
    constraints            check_integrity, called by every test

Comparisons are exact.  A published graph is read back from the tables through
its row identity (module name, canonical parameters), every sub-row is keyed by
``module_id``, and the expected per-module rows are derived from the REST graph.
"""
from __future__ import annotations

import argparse
from contextlib import closing
import json
from http.client import HTTPConnection
from pathlib import Path
import sqlite3
import tempfile
from urllib.parse import quote

from test_logic_blocks import request
from test_startup_query import (equal, expect_startup_failure, get, named, require,
                                service)


GRAPH = "/api/modules/"
BLOCKS = "/logic-blocks"
ANALYSIS_TABLES = ("source_files", "instances", "nets", "module_ports", "net_endpoints",
                   "clock_domains", "functional_blocks", "block_accesses", "block_enables",
                   "logic_blocks", "logic_block_members")
MODULE_KEYS = (("instances", "module_id, name"),
               ("nets", "module_id, name"),
               ("functional_blocks", "module_id, name"),
               ("logic_blocks", "module_id, name"))


RING = """module ring(input logic d, output logic q);
    assign q = d;
endmodule
"""
SPARE = """module spare(input logic d, output logic q);
    assign q = d;
endmodule
"""
LEAF = """module leaf(input logic d, output logic q);
    logic mid;
    assign mid = d;
    assign q = mid;
endmodule

module leaf_lib(input logic d, output logic q);
    assign q = d;
endmodule
"""
TOP_A = """module top_a(input logic din, output logic dout);
    logic mid;
    leaf u_leaf(.d(din), .q(mid));
    ring u_ring(.d(din), .q(dout));
    assign dout = mid;
endmodule
"""
TOP_B = """module top_b(input logic din, output logic dout);
    leaf u_leaf(.d(din), .q(dout));
endmodule
"""
TOP_B_WIDE = """module top_b(input logic din, output logic dout);
    leaf u_leaf(.d(din), .q(dout));
    leaf u_second(.d(dout), .q(din));
endmodule
"""
TOP_RENAMED = """module top_renamed(input logic din, output logic dout);
    ring u_ring(.d(din), .q(dout));
endmodule
"""
# The first closure names every source, so every module of the disk elaborates.
ALL_SOURCES = ("leaf.sv", "ring.sv", "spare.sv", "top.sv")
ALL_MODULES = ["leaf", "leaf_lib", "ring", "spare", "top_a", "top_b"]
# The second closure over the same disk: top_a renamed, top_b widened, ring.sv
# left out of the file list.  It publishes three variants and adds one module.
SECOND_SOURCES = ("leaf.sv", "spare.sv", "top.sv")
SECOND_MODULES = ["leaf", "top_b", "top_renamed"]
SECOND_ONLY = {"top_renamed"}
SECOND_VARIANTS = SECOND_MODULES
FIRST_ONLY = ["leaf_lib", "ring", "spare", "top_a"]


def write_sources(cwd, top_text):
    (cwd / "ring.sv").write_text(RING, encoding="utf-8")
    (cwd / "spare.sv").write_text(SPARE, encoding="utf-8")
    (cwd / "leaf.sv").write_text(LEAF, encoding="utf-8")
    (cwd / "top.sv").write_text(top_text, encoding="utf-8")


def write_manifest(cwd, sources):
    (cwd / "project.f").write_text("".join(f"{source}\n" for source in sources), encoding="utf-8")
    return Path("project.f")


def publish(executable, cwd, db, sources):
    """Publish ``sources`` as the start-up of a fresh process, then stop it."""
    with service(executable, cwd, write_manifest(cwd, sources), db) as port:
        require(0 < port <= 65535, f"invalid listening port {port}")


def session(executable, cwd, db, sources):
    """Publish ``sources`` and keep the process alive for REST work."""
    return service(executable, cwd, write_manifest(cwd, sources), db)


def query(db, statement, args=()):
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        return conn.execute(statement, args).fetchall()


def graph(port, name):
    return get(port, GRAPH + quote(name, safe=""))


def logic_blocks(port, name):
    path = f"{GRAPH}{quote(name, safe='')}{BLOCKS}"
    status, body = request(port, "GET", path)
    equal(status, 200, f"GET {path} status ({body!r})")
    equal(set(body), {"logic_blocks"}, f"{path} response shape")
    return body["logic_blocks"]


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def published_modules(db):
    return [row[0] for row in query(db, "SELECT name FROM modules ORDER BY name")]


def module_parameters(db, name):
    rows = query(db, "SELECT parameters FROM modules WHERE name = ? ORDER BY parameters", (name,))
    require(rows, f"{name} is not published")
    return [row[0] for row in rows]


def module_id(db, name, parameters="{}"):
    rows = query(db, "SELECT id FROM modules WHERE name = ? AND parameters = ?", (name, parameters))
    equal(len(rows), 1, f"{name} {parameters} publishes exactly one module row")
    return rows[0][0]


def module_sub_rows(db, name, parameters="{}"):
    """Every analysis row one module variant owns, keyed without row ids.

    The tuples are exactly what the module's REST graph reports, so the expected
    rows can be derived from the graph.  Filtering by ``module_id`` means a row
    a publish rebound to another module never appears here; the cross-module
    checks in ``check_integrity`` catch that case.
    """
    module = module_id(db, name, parameters)
    return {
        "instances": query(db, "SELECT name, COALESCE(target_module_name, ''), target_parameters "
                               "FROM instances WHERE module_id = ? ORDER BY name", (module,)),
        "nets": query(db, "SELECT name, data_type, COALESCE(bit_width, 0) FROM nets "
                          "WHERE module_id = ? ORDER BY name", (module,)),
        "ports": query(db, "SELECT name, direction FROM module_ports "
                           "WHERE module_id = ? ORDER BY name", (module,)),
        "endpoints": query(db, """SELECT n.name, i.name, e.port_name, e.role FROM net_endpoints e
                                  JOIN nets n ON n.id = e.net_id
                                  JOIN instances i ON i.id = e.instance_id
                                  WHERE n.module_id = ? ORDER BY n.name, i.name, e.port_name""",
                           (module,)),
        "domains": query(db, """SELECT id, clock, edge, COALESCE(reset, ''), COALESCE(reset_edge, ''),
                                       COALESCE(reset_kind, '') FROM clock_domains
                                WHERE module_id = ? ORDER BY id""", (module,)),
        "blocks": query(db, """SELECT name, kind, start_line, end_line, COALESCE(domain_id, '')
                               FROM functional_blocks WHERE module_id = ? ORDER BY name""",
                        (module,)),
        "accesses": query(db, """SELECT b.name, n.name, a.role FROM block_accesses a
                                 JOIN functional_blocks b ON b.id = a.block_id
                                 JOIN nets n ON n.id = a.net_id
                                 WHERE b.module_id = ? ORDER BY b.name, n.name, a.role""",
                          (module,)),
        "enables": query(db, """SELECT b.name, n.name, e.ordinal FROM block_enables e
                                JOIN functional_blocks b ON b.id = e.block_id
                                JOIN nets n ON n.id = e.net_id
                                WHERE b.module_id = ? ORDER BY b.name, e.ordinal""", (module,)),
    }


def expected_sub_rows(value):
    """``module_sub_rows`` for a graph as returned by the REST API."""
    return {
        "instances": sorted((row["name"], row["target"], canonical(row["parameters"]))
                            for row in value["instances"]),
        "nets": sorted((row["name"], row["data_type"], row["bit_width"] or 0)
                       for row in value["nets"]),
        "ports": sorted((row["name"], row["direction"]) for row in value["ports"]),
        "endpoints": sorted((net["name"], end["instance"], end["port"], end["role"])
                            for net in value["nets"] for end in net["endpoints"]),
        "domains": sorted((row["id"], row["clock"], row["edge"], row["reset"] or "",
                           row["reset_edge"] or "", row["reset_kind"] or "")
                          for row in value["domains"]),
        "blocks": sorted((row["name"], row["kind"], row["source"]["start_line"],
                          row["source"]["end_line"], row["domain_id"] or "")
                         for row in value["blocks"]),
        "accesses": sorted((block["name"], access["net"], access["role"])
                           for block in value["blocks"] for access in block["accesses"]),
        "enables": sorted((block["name"], net, ordinal) for block in value["blocks"]
                          for ordinal, net in enumerate(block["enables"])),
    }


def check_no_residue(db, port, name, context):
    """The module's rows are exactly its current graph: no fewer, no more."""
    value = graph(port, name)
    actual = module_sub_rows(db, name)
    expected = expected_sub_rows(value)
    for table in ("instances", "nets", "ports", "endpoints", "domains", "blocks",
                  "accesses", "enables"):
        equal(actual[table], expected[table], f"{context}: {name} {table} rows")
    return value


def check_no_stale_reference(db, context):
    """No analysis row refers to another module's row."""
    equal(query(db, """SELECT n.name, i.name FROM net_endpoints e
                       JOIN nets n ON n.id = e.net_id
                       JOIN instances i ON i.id = e.instance_id
                       WHERE n.module_id <> i.module_id"""), [],
          f"{context}: endpoint joins two modules")
    equal(query(db, """SELECT p.name FROM module_ports p JOIN nets n ON n.id = p.net_id
                       WHERE n.module_id <> p.module_id"""), [],
          f"{context}: port bound to another module's net")
    equal(query(db, """SELECT i.name FROM instances i JOIN modules m ON m.id = i.target_module_id
                       WHERE m.name <> i.target_module_name
                          OR m.parameters <> i.target_parameters"""), [],
          f"{context}: instance bound to the wrong target variant")


def check_integrity(db, context):
    """Constraints a publish must leave intact, plus the cross-module bindings."""
    equal(query(db, "PRAGMA foreign_key_check"), [], f"{context}: foreign_key_check")
    for table, columns in MODULE_KEYS:
        equal(query(db, f"SELECT {columns}, COUNT(*) FROM {table} GROUP BY {columns} "
                        f"HAVING COUNT(*) > 1"), [], f"{context}: duplicate {table} key")
    equal(query(db, "SELECT name, parameters, COUNT(*) FROM modules "
                    "GROUP BY name, parameters HAVING COUNT(*) > 1"), [],
          f"{context}: duplicate module variant row")
    equal(query(db, "SELECT path, COUNT(*) FROM source_files GROUP BY path HAVING COUNT(*) > 1"),
          [], f"{context}: duplicate source_files path")
    check_no_stale_reference(db, context)


def snapshot_rows(db):
    """Row-id free content of every table a publish can touch."""
    state = {table: sorted(query(db, f"SELECT * FROM {table}")) for table in ANALYSIS_TABLES}
    state["modules"] = sorted(query(db, "SELECT * FROM modules"))
    return state


def snapshot_all(db):
    """Every table plus user_version, for "the database did not move" checks."""
    tables = [row[0] for row in query(db, "SELECT name FROM sqlite_master "
                                          "WHERE type = 'table' ORDER BY name")]
    state = {table: sorted(query(db, f'SELECT * FROM "{table}"')) for table in tables}
    state["schema"] = (query(db, "SELECT type, name, sql FROM sqlite_master ORDER BY name"),
                       query(db, "PRAGMA user_version"))
    return state


def layout_rows(db):
    return query(db, "SELECT module_name, parameters, layout_json, updated_at "
                     "FROM module_layouts ORDER BY module_name, parameters")


def put_layout(port, name, document):
    path = f"{GRAPH}{quote(name, safe='')}/layout"
    status, body = request(port, "PUT", path, canonical(document))
    equal((status, body), (200, {"status": "ok"}), f"PUT {path}")


def test_idempotent(executable):
    """Publishing the same input twice leaves database and graphs equal."""
    with tempfile.TemporaryDirectory(prefix="live-schematic-idempotent-") as directory:
        cwd = Path(directory).resolve()
        write_sources(cwd, TOP_A + TOP_B)
        db = cwd / "project.db"
        publish(executable, cwd, db, ALL_SOURCES)
        check_integrity(db, "first publish")
        equal(published_modules(db), ALL_MODULES, "modules published by the first closure")
        document = {"nodes": [{"id": "u_leaf", "at": [3, 4]}], "version": "one"}
        with session(executable, cwd, db, ALL_SOURCES) as port:
            # The REST writes come first, so the graphs captured below already
            # contain the block and the document the republish has to preserve.
            put_layout(port, "top_a", document)
            status, body = request(port, "POST", f"{GRAPH}leaf{BLOCKS}", {"name": "dp"})
            equal(status, 201, f"POST leaf logic block status ({body!r})")
            blocks = logic_blocks(port, "leaf")
            equal([row["name"] for row in blocks], ["dp"], "the created logic block")
            first_graphs = {name: check_no_residue(db, port, name, "first publish")
                            for name in ALL_MODULES}
        before = snapshot_rows(db)
        layouts_before = layout_rows(db)
        equal([(row[0], row[1], json.loads(row[2])) for row in layouts_before],
              [("top_a", "{}", document)], "the layout row before the republish")

        # The second publish has to carry the layout document and the logic
        # block across the replacement of the very same variants.  Comparing
        # only row counts would miss a duplicated row or a changed document.
        parse_errors_before = snapshot_all(db)
        publish(executable, cwd, db, ALL_SOURCES)
        check_integrity(db, "second publish")
        equal(snapshot_rows(db), before, "the second publish of the same input")
        equal(layout_rows(db), layouts_before, "the layout row is byte-identical")
        equal(snapshot_all(db), parse_errors_before,
              "a republish of the same disk changes nothing else either")
        with session(executable, cwd, db, ALL_SOURCES) as port:
            for name in ALL_MODULES:
                equal(graph(port, name), first_graphs[name], f"{name} graph after republishing")
                check_no_residue(db, port, name, "second publish")
            equal(logic_blocks(port, "leaf"), blocks, "the logic block is unchanged")


def test_module_replacement(executable):
    """A second closure replaces some variants; the first closure's remain."""
    with tempfile.TemporaryDirectory(prefix="live-schematic-replace-") as directory:
        cwd = Path(directory).resolve()
        write_sources(cwd, TOP_A + TOP_B)
        db = cwd / "project.db"
        publish(executable, cwd, db, ALL_SOURCES)
        check_integrity(db, "first publish")
        equal(published_modules(db), ALL_MODULES, "modules published by the first closure")
        before = {name: module_sub_rows(db, name) for name in ALL_MODULES}
        with session(executable, cwd, db, ALL_SOURCES) as port:
            first_graphs = {name: graph(port, name) for name in ALL_MODULES}

        # The second closure renames top_a, widens top_b and drops ring.sv.
        write_sources(cwd, TOP_RENAMED + TOP_B_WIDE)
        publish(executable, cwd, db, SECOND_SOURCES)
        check_integrity(db, "second publish")
        # The published set is the union of both closures, not the second one:
        # an incremental publish never prunes a module it was not given.
        equal(published_modules(db), sorted(set(ALL_MODULES) | SECOND_ONLY),
              "the second publish adds without pruning")
        require(set(published_modules(db)) != set(SECOND_MODULES),
                "an incremental publish must not leave only the second closure")

        # 1) Only the first closure published these; they are exactly what it
        #    published.  A full rebuild has them gone.
        for name in FIRST_ONLY:
            equal(module_sub_rows(db, name), before[name],
                  f"{name} is left exactly as the first closure published it")
        with session(executable, cwd, db, SECOND_SOURCES) as port:
            equal(graph(port, "top_a"), first_graphs["top_a"],
                  "top_a is still served unchanged although the second closure drops it")
            equal(graph(port, "ring"), first_graphs["ring"], "ring is still served unchanged")
            # 2) The variants the second closure replaced are complete and have
            #    no stale sub-row.
            for name in SECOND_VARIANTS:
                check_no_residue(db, port, name, "second publish")
            equal(sorted(named(graph(port, "top_b")["instances"], "top_b instances")),
                  ["u_leaf", "u_second"], "top_b's new instance set")
            equal(sorted(named(graph(port, "top_renamed")["instances"], "top_renamed instances")),
                  ["u_ring"], "the renamed top's instance set")
            # 3) Endpoints are recorded on the module that owns the instance, so
            #    top_b's endpoints name its own instances and no other module's.
            top_b = module_id(db, "top_b")
            equal(sorted(query(db, """SELECT DISTINCT i.module_id FROM net_endpoints e
                                      JOIN nets n ON n.id = e.net_id
                                      JOIN instances i ON i.id = e.instance_id
                                      WHERE n.module_id = ?""", (top_b,))),
                  [(top_b,)], "top_b's nets carry only top_b's instances")
            equal(sorted(row[0] for row in query(db, """SELECT DISTINCT i.name FROM net_endpoints e
                                                       JOIN nets n ON n.id = e.net_id
                                                       JOIN instances i ON i.id = e.instance_id
                                                       WHERE n.module_id = ?""", (top_b,))),
                  ["u_leaf", "u_second"], "top_b's endpoints name its two instances")
            # leaf itself owns no endpoint: nothing instantiates a leaf module
            # other than the tops, and they record their ports on themselves.
            equal(query(db, """SELECT COUNT(*) FROM net_endpoints e
                               WHERE e.instance_id IN
                                 (SELECT id FROM instances WHERE module_id = ?)""",
                        (module_id(db, "leaf"),)),
                  [(0,)], "leaf owns no endpoint")
            # 4) top_a was not in the second closure, so its endpoints are the
            #    four the first closure recorded, on its own two instances.
            top_a = module_id(db, "top_a")
            equal(query(db, """SELECT i.name, e.port_name, e.role FROM net_endpoints e
                               JOIN instances i ON i.id = e.instance_id
                               WHERE i.module_id = ? ORDER BY i.name, e.port_name""", (top_a,)),
                  [("u_leaf", "d", "consumer"), ("u_leaf", "q", "driver"),
                   ("u_ring", "d", "consumer"), ("u_ring", "q", "driver")],
                  "top_a's endpoint rows after a publish that never mentions it")

        # 5) A variant the second closure stops producing is not deleted: the
        #    analysis rows of top_a survive a publish that has no top_a.
        equal(module_parameters(db, "top_a"), ["{}"], "top_a keeps its one variant")
        equal(module_sub_rows(db, "top_a"), before["top_a"],
              "top_a is unchanged although the second closure never mentions it")
        equal(module_sub_rows(db, "ring"), before["ring"], "ring is unchanged too")


def test_logic_block_rebinding(executable):
    """A logic block's members still resolve inside their own modules."""
    with tempfile.TemporaryDirectory(prefix="live-schematic-rebind-") as directory:
        cwd = Path(directory).resolve()
        write_sources(cwd, TOP_A + TOP_B)
        db = cwd / "project.db"
        publish(executable, cwd, db, ALL_SOURCES)
        with session(executable, cwd, db, ALL_SOURCES) as port:
            # A functional block is named by its derived identifier, so take it
            # from the graph instead of assuming the source keyword.
            top_blocks = named(graph(port, "top_a")["blocks"], "top_a blocks")
            leaf_blocks = named(graph(port, "leaf")["blocks"], "leaf blocks")
            top_assign = next(iter(named(graph(port, "top_a")["blocks"], "top_a blocks")))
            leaf_assign = next(iter(named(graph(port, "leaf")["blocks"], "leaf blocks")))
            status, datapath = request(port, "POST", f"{GRAPH}top_a{BLOCKS}",
                                       {"name": "datapath"})
            equal(status, 201, f"create top_a.datapath ({datapath!r})")
            status, body = request(port, "PUT", f"{GRAPH}top_a{BLOCKS}/{datapath['id']}/members",
                                   {"members": [{"kind": "instance", "name": "u_leaf"},
                                                {"kind": "instance", "name": "u_ring"},
                                                {"kind": "block", "name": top_assign}]})
            equal((status, body), (200, {"status": "ok"}), "set top_a.datapath members")
            status, cell = request(port, "POST", f"{GRAPH}leaf{BLOCKS}", {"name": "cell"})
            equal(status, 201, f"create leaf.cell ({cell!r})")
            # The block below references leaf's own functional block.
            status, body = request(port, "PUT", f"{GRAPH}leaf{BLOCKS}/{cell['id']}/members",
                                   {"members": [{"kind": "block", "name": leaf_assign}]})
            equal((status, body), (200, {"status": "ok"}), "set leaf.cell members")
            expected = {name: {row["name"]: sorted((member["kind"], member["name"])
                                                   for member in row["members"])
                               for row in logic_blocks(port, name)}
                        for name in ("top_a", "leaf")}
        equal(expected, {"top_a": {"datapath": sorted([("block", top_assign),
                                                       ("instance", "u_leaf"),
                                                       ("instance", "u_ring")])},
                         "leaf": {"cell": [("block", leaf_assign)]}},
              "the members before any republish")

        def members(port):
            return {name: {row["name"]: sorted((member["kind"], member["name"])
                                               for member in row["members"])
                           for row in logic_blocks(port, name)}
                    for name in ("top_a", "leaf")}

        def stored(db):
            """{(block, kind, member name)} from the tables only."""
            return set(query(db, """
                SELECT b.name, m.kind, CASE m.kind
                    WHEN 'instance' THEN (SELECT name FROM instances WHERE id = m.member_id)
                    WHEN 'block' THEN (SELECT name FROM functional_blocks WHERE id = m.member_id)
                    ELSE (SELECT name FROM logic_blocks WHERE id = m.member_id)
                END
                FROM logic_block_members m JOIN logic_blocks b ON b.id = m.logic_block_id"""))

        expected_stored = {("datapath", "instance", "u_leaf"),
                           ("datapath", "instance", "u_ring"),
                           ("datapath", "block", top_assign),
                           ("cell", "block", leaf_assign)}
        equal(stored(db), expected_stored, "the stored member rows")

        # Republishing the same closure must neither duplicate nor lose members.
        for label in ("first", "second"):
            publish(executable, cwd, db, ALL_SOURCES)
            check_integrity(db, f"{label} republish")
            equal(stored(db), expected_stored, f"{label} republish keeps the member rows")
            with session(executable, cwd, db, ALL_SOURCES) as port:
                equal(members(port), expected, f"{label} republish keeps the members")

        # The second closure replaces leaf and top_b and never mentions top_a.
        write_sources(cwd, TOP_RENAMED + TOP_B_WIDE)
        publish(executable, cwd, db, SECOND_SOURCES)
        check_integrity(db, "closure change")
        equal(stored(db), expected_stored, "the member rows survive the closure change")
        with session(executable, cwd, db, SECOND_SOURCES) as port:
            equal(members(port)["top_a"], expected["top_a"],
                  "top_a's members survive a publish that replaced leaf and top_b")
            equal(members(port)["leaf"], {"cell": [("block", leaf_assign)]},
                  "leaf's block survives the replacement of leaf itself")
            equal(graph(port, "leaf")["instances"], [], "leaf still owns no instance")


def test_layouts_untouched(executable):
    """A layout document outlives every publish that replaces its variant."""
    with tempfile.TemporaryDirectory(prefix="live-schematic-layouts-") as directory:
        cwd = Path(directory).resolve()
        write_sources(cwd, TOP_A + TOP_B)
        db = cwd / "project.db"
        document = {"canvas": {"zoom": 2.5}, "nodes": [{"id": "u_leaf", "at": [-1, 2.25]}],
                    "labels": {"title": "顶层 · \"q\""}, "empty": {}, "null": None}
        publish(executable, cwd, db, ALL_SOURCES)
        with session(executable, cwd, db, ALL_SOURCES) as port:
            put_layout(port, "top_a", document)
            equal(graph(port, "top_a")["layout"], document, "top_a's layout reads back")
            equal(graph(port, "leaf")["layout"], None, "leaf has no layout")
        equal([(row[0], row[1], json.loads(row[2])) for row in layout_rows(db)],
              [("top_a", "{}", document)], "the stored layout rows")
        layouts = layout_rows(db)
        # The first publish replaces top_a itself; the second replaces leaf and
        # top_b and never mentions top_a.  Both must leave the row alone,
        # updated_at included.
        for sources in (ALL_SOURCES, SECOND_SOURCES):
            publish(executable, cwd, db, sources)
            equal(layout_rows(db), layouts, f"publishing {sources} keeps the layout row")
            with session(executable, cwd, db, sources) as port:
                equal(graph(port, "top_a")["layout"], document,
                      f"top_a still serves its document after {sources}")
                equal(request(port, "GET", f"{GRAPH}top_a/layout")[1], document,
                      "the dedicated layout endpoint serves the document")
        # Clearing is the one write that must change the row.
        with session(executable, cwd, db, ALL_SOURCES) as port:
            status, body = request(port, "PUT", f"{GRAPH}top_a/layout", "null")
            equal((status, body), (200, {"status": "ok"}), "clear top_a's layout")
        equal(layout_rows(db), [], "clearing removes exactly the one row")


def test_publish_failure_rolls_back(executable):
    """A failed start-up publish leaves the database exactly as it was."""
    with tempfile.TemporaryDirectory(prefix="live-schematic-rollback-") as directory:
        cwd = Path(directory).resolve()
        write_sources(cwd, TOP_A + TOP_B)
        db = cwd / "project.db"
        publish(executable, cwd, db, ALL_SOURCES)
        with session(executable, cwd, db, ALL_SOURCES) as port:
            put_layout(port, "top_a", {"keep": True})
            served = {name: graph(port, name) for name in ALL_MODULES}
        check_integrity(db, "committed state")
        committed = snapshot_all(db)

        def expect_rollback(sources, label, diagnostic):
            """A failed start leaves the database exactly as it was.

            ``snapshot_all`` includes sqlite_master, so the baseline is taken
            right before the failing start (with whatever fixture trigger is
            installed) and compared with the state right after it.
            """
            before = snapshot_all(db)
            expect_startup_failure(executable, cwd, write_manifest(cwd, sources), db, label,
                                   diagnostic=diagnostic)
            equal(snapshot_all(db), before, f"{label} rolls the whole publish back")
            return before

        # A failing write inside the transaction: the graph rows, the upserted
        # source_files mtime, the logic blocks and the layout must all roll back.
        for table in ("net_endpoints", "instances", "modules", "nets"):
            with closing(sqlite3.connect(db)) as conn, conn:
                conn.execute(f"""CREATE TRIGGER fail_publish BEFORE INSERT ON {table}
                                 BEGIN SELECT RAISE(ABORT, 'fixture publish failure'); END""")
            try:
                expect_rollback(ALL_SOURCES, f"write failure on {table}",
                                "fixture publish failure")
                expect_rollback(SECOND_SOURCES, f"write failure on {table} for the second closure",
                                "fixture publish failure")
            finally:
                with closing(sqlite3.connect(db)) as conn, conn:
                    conn.execute("DROP TRIGGER fail_publish")
            equal(snapshot_all(db), committed,
                  f"the {table} failure leaves the committed database")
            check_integrity(db, f"after the {table} failure")

        # A source that fails to parse never reaches the publish transaction.
        (cwd / "top.sv").write_text(TOP_B.replace("endmodule\n", "", 1), encoding="utf-8")
        expect_rollback(ALL_SOURCES, "invalid RTL", str(cwd / "top.sv"))
        write_sources(cwd, TOP_A + TOP_B)

        with session(executable, cwd, db, ALL_SOURCES) as port:
            for name in ALL_MODULES:
                equal(graph(port, name), served[name],
                      f"{name} is still served after the failed publishes")
        check_integrity(db, "after every failed publish")


def test_restart_sequences(executable):
    """The two restart sequences the node exists for must both start."""
    with tempfile.TemporaryDirectory(prefix="live-schematic-restart-") as directory:
        cwd = Path(directory).resolve()
        write_sources(cwd, TOP_A + TOP_B)

        # 1) Publish A, then publish A+B on the same database.  The second
        #    start must not collide on the (name, parameters) key of a module
        #    that A already published.
        growing = cwd / "growing.db"
        publish(executable, cwd, growing, ("leaf.sv", "ring.sv", "top.sv"))
        equal(published_modules(growing), ["leaf", "leaf_lib", "ring", "top_a", "top_b"],
              "the first closure of the growing sequence")
        already = {name: module_sub_rows(growing, name)
                   for name in ("leaf", "ring", "top_a", "top_b")}
        publish(executable, cwd, growing, ALL_SOURCES)
        check_integrity(growing, "growing sequence")
        equal(published_modules(growing), sorted(set(ALL_MODULES) | {"top_a", "top_b"}),
              "the growing sequence publishes the union")
        # Every module the first closure already published keeps exactly the
        # rows it had: publishing A+B must not double-insert a variant that A
        # published, which is what the UNIQUE(name, parameters) key would catch.
        for name, rows in already.items():
            equal(module_sub_rows(growing, name), rows,
                  f"{name} rows after the growing sequence")
        equal(module_parameters(growing, "leaf"), ["{}"], "the growing sequence leaves one leaf row")
        with session(executable, cwd, growing, ALL_SOURCES) as port:
            for name in ALL_MODULES:
                check_no_residue(growing, port, name, "growing sequence")

        # 2) Publish A+B, then publish B only.  The second start must not break
        #    a foreign key while it drops the modules only A published.
        shrinking = cwd / "shrinking.db"
        publish(executable, cwd, shrinking, ALL_SOURCES)
        equal(published_modules(shrinking), ALL_MODULES,
              "the first closure of the shrinking sequence")
        kept = {name: module_sub_rows(shrinking, name) for name in FIRST_ONLY}
        # Renaming top_a and widening top_b is what makes the second closure a
        # different analysis over the same files.
        write_sources(cwd, TOP_RENAMED + TOP_B_WIDE)
        publish(executable, cwd, shrinking, SECOND_SOURCES)
        check_integrity(shrinking, "shrinking sequence")
        equal(published_modules(shrinking), sorted(set(ALL_MODULES) | SECOND_ONLY),
              "the shrinking sequence keeps the modules it was not given")
        for name, rows in kept.items():
            equal(module_sub_rows(shrinking, name), rows,
                  f"{name} survives the shrinking sequence unchanged")
        with session(executable, cwd, shrinking, SECOND_SOURCES) as port:
            for name in SECOND_MODULES:
                check_no_residue(shrinking, port, name, "shrinking sequence")
            equal(sorted(named(graph(port, "top_b")["instances"], "top_b instances")),
                  ["u_leaf", "u_second"], "top_b after the shrinking sequence")


def raw_request(port, method, path, body=None):
    """Issue one request and return (status, raw body bytes)."""
    headers = {} if body is None else {"Content-Type": "application/json"}
    with closing(HTTPConnection("127.0.0.1", port, timeout=5)) as conn:
        conn.request(method, path, body=body, headers=headers)
        response = conn.getresponse()
        return response.status, response.read()


def test_reparse_endpoints_removed(executable):
    """The two reparse routes are gone; no request may publish anything."""
    with tempfile.TemporaryDirectory(prefix="live-schematic-no-reparse-") as directory:
        cwd = Path(directory).resolve()
        write_sources(cwd, TOP_A + TOP_B)
        db = cwd / "project.db"
        publish(executable, cwd, db, ALL_SOURCES)
        committed = snapshot_all(db)
        with session(executable, cwd, db, ALL_SOURCES) as port:
            for method, path, body in (("POST", "/api/reparse", None),
                                       ("POST", "/api/reparse/file",
                                        canonical({"path": "top.sv"}))):
                # The routes are removed, so the server answers its own unrouted
                # response: a 404 that never reaches the project service.
                status, raw = raw_request(port, method, path, body)
                equal(status, 404, f"{method} {path} must be gone")
                equal(raw, b"Could not find a matching route",
                      f"{method} {path} must not be served by any route")
        equal(snapshot_all(db), committed, "a reparse request never publishes")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--executable", required=True, type=Path)
    executable = parser.parse_args().executable.resolve()
    test_idempotent(executable)
    test_module_replacement(executable)
    test_logic_block_rebinding(executable)
    test_layouts_untouched(executable)
    test_publish_failure_rolls_back(executable)
    test_restart_sequences(executable)
    test_reparse_endpoints_removed(executable)
    print("backend incremental publish tests passed")


if __name__ == "__main__":
    main()
