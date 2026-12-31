#!/usr/bin/env python3
"""Exercise logic-block ownership: REST-defined, SQLite-authoritative, RTL read-only.

A logic block and its membership are created, renamed, re-parented, and deleted
only through the REST API; SQLite is the authority and a restart rebinds the
blocks by ``(module name, parameter mapping)``.  Every instance, functional
block and logic block belongs to at most one logic block (or to none), which
``logic_block_members`` enforces with a unique ``(kind, member_id)`` index.
Logic-block ids are stable across reparses, republishes and restarts, and a
deleted id is never reused.  Nesting lives only in ``logic_block_members``;
the REST response derives ``parent_id`` from those rows and never reads a
column for it.  Every assertion compares the complete list, identifiers,
parent links, member multisets, HTTP status codes, diagnostics, and SQLite
snapshots, so a partial implementation, a lost member, an orphan, a second
source of nesting truth, or an accidental RTL write fails the test.
"""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import closing
import hashlib
from http.client import HTTPConnection
import json
from pathlib import Path
import sqlite3
import tempfile
from urllib.parse import urlencode

from test_reparse import advance_mtime, restart
from test_signal_analysis import expect_version
from test_startup_query import (equal, expect_error as expect_query_error, get, named,
                                raw_body, require, service, snapshot, warm)


GRAPH = "/api/modules/"
BLOCKS = "/logic-blocks"
# A logic block carries no layout: a layout is one document per module variant.
BLOCK_FIELDS = {"id", "name", "parent_id", "members"}
MEMBER_KINDS = {"instance", "block", "logic_block"}
ZERO_ORPHANS = {"member_rows": 0, "instances": 0, "blocks": 0, "logic_blocks": 0}


LEAF = """module leaf #(
    parameter int W = 8
) (
    input logic [W-1:0] a,
    output logic [W-1:0] b
);
    assign b = a;
endmodule
"""
TOP = """module top(input logic clk, input logic [1:0] in, output logic [1:0] out);
    logic [1:0] mid;
    for (genvar i = 0; i < 2; i++) begin : g
        leaf #(.W(1)) u(.a(in[i]), .b(mid[i]));
    end
    leaf u_wide();
    leaf #(.W(4)) u_narrow();
    always_ff @(posedge clk) mid[0] <= in[0];
    assign out[1] = mid[1];
endmodule
"""
# A comment shifts every source range without changing any syntax token.
TOP_SHIFTED = "// Shift every source range without changing the tokens.\n" + TOP
G_LOOP = "for (genvar i = 0; i < 2; i++) begin : g"
TOP_REDUCED = TOP.replace(G_LOOP, "for (genvar i = 0; i < 1; i++) begin : g")
require(TOP_REDUCED != TOP, "the reduced fixture must shrink the g loop bound")
TOP_WITHOUT_NARROW = TOP.replace("    leaf #(.W(4)) u_narrow();\n", "")
require(TOP_WITHOUT_NARROW != TOP, "the retirement fixture must remove the narrow instance")
# The two iterations of the g loop each promote their single instance to the
# loop scope, which becomes one automatic logic block on the first publish.
TOP_LOOP_LINE = next(number for number, line in enumerate(TOP.splitlines(), 1)
                     if "leaf #(.W(1)) u(" in line)
AUTO_BLOCK = f"g @ top.sv:{TOP_LOOP_LINE}-{TOP_LOOP_LINE}"
AUTO_BLOCK_MEMBERS = Counter({("instance", "g[0].u"): 1, ("instance", "g[1].u"): 1})

MEMBER_NAMES = """
SELECT b.name, m.kind, CASE m.kind
    WHEN 'instance' THEN (SELECT name FROM instances WHERE id = m.member_id)
    WHEN 'block' THEN (SELECT name FROM functional_blocks WHERE id = m.member_id)
    WHEN 'logic_block' THEN (SELECT name FROM logic_blocks WHERE id = m.member_id)
END
FROM logic_block_members m JOIN logic_blocks b ON b.id = m.logic_block_id
"""


def request(port, method, path, body=None, expected_status=None):
    payload = None
    headers = {}
    if body is not None:
        payload = body if isinstance(body, str) else json.dumps(body)
        headers["Content-Type"] = "application/json"
    with closing(HTTPConnection("127.0.0.1", port, timeout=5)) as conn:
        conn.request(method, path, body=payload, headers=headers)
        response = conn.getresponse()
        raw = response.read()
        status = response.status
    require(raw, f"{method} {path} returned an empty body")
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as error:
        raise AssertionError(f"{method} {path} returned invalid JSON: {raw!r}") from error
    if expected_status is not None:
        equal(status, expected_status, f"{method} {path} status ({data!r})")
    return status, data


def query(db, statement, args=()):
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        return conn.execute(statement, args).fetchall()


def logic_url(module, parameters=None):
    url = f"{GRAPH}{module}{BLOCKS}"
    if parameters:
        url += "?" + urlencode(parameters)
    return url


def block_url(module, block_id, parameters=None):
    url = f"{GRAPH}{module}{BLOCKS}/{block_id}"
    if parameters:
        url += "?" + urlencode(parameters)
    return url


def members_url(module, block_id, parameters=None):
    url = f"{GRAPH}{module}{BLOCKS}/{block_id}/members"
    if parameters:
        url += "?" + urlencode(parameters)
    return url


def block_list(port, module, parameters=None):
    data = get(port, logic_url(module, parameters))
    equal(set(data), {"logic_blocks"}, f"{module} logic-block response shape")
    rows = data["logic_blocks"]
    require(isinstance(rows, list), f"{module} logic_blocks must be an array")
    for row in rows:
        require(isinstance(row, dict), f"{module} logic block must be an object: {row!r}")
        equal(set(row), BLOCK_FIELDS, f"{module} logic block fields")
        require(type(row["id"]) is int, f"{module} logic block id must be an integer: {row!r}")
        require(row["parent_id"] is None or type(row["parent_id"]) is int,
                f"{module} logic block parent_id must be null or an integer: {row!r}")
        require(isinstance(row["members"], list), f"{module} logic block members must be an array")
        seen = set()
        for member in row["members"]:
            require(isinstance(member, dict), f"{module} member must be an object: {member!r}")
            equal(set(member), {"kind", "name"}, f"{module} member fields")
            require(member["kind"] in MEMBER_KINDS,
                    f"{module} unknown member kind {member['kind']!r}")
            require(isinstance(member["name"], str) and member["name"],
                    f"{module} member name must be a nonempty string")
            pair = (member["kind"], member["name"])
            require(pair not in seen, f"{module} block lists duplicate member {pair!r}")
            seen.add(pair)
    identifiers = [row["id"] for row in rows]
    equal(identifiers, sorted(identifiers), f"{module} logic blocks must be ordered by id")
    equal(len(identifiers), len(set(identifiers)), f"{module} logic block ids are unique")
    names = [row["name"] for row in rows]
    equal(len(names), len(set(names)), f"{module} logic block names are unique")
    return rows


def block_map(port, module, parameters=None):
    rows = block_list(port, module, parameters)
    return {row["name"]: row for row in rows}


def member_counter(block):
    return Counter((member["kind"], member["name"]) for member in block["members"])


def graph_names(port, module):
    graph = get(port, GRAPH + module)
    return (graph, set(named(graph["instances"], f"{module} instances")),
            named(graph["blocks"], f"{module} blocks"))


def sole_block(blocks, kind, context):
    matched = [name for name, row in blocks.items() if row["kind"] == kind]
    equal(len(matched), 1, f"{context} {kind} block count")
    return matched[0]


def default_module_id(db, name):
    rows = query(db, "SELECT id FROM modules WHERE name = ? AND is_default = 1", (name,))
    equal(len(rows), 1, f"{name} default module row")
    return rows[0][0]


def stored_members(db, module):
    rows = query(db, MEMBER_NAMES + " WHERE b.module_id = (SELECT id FROM modules "
                 "WHERE name = ? AND is_default = 1)", (module,))
    result: dict[str, Counter] = {}
    for block, kind, name in rows:
        result.setdefault(block, Counter())[(kind, name)] += 1
    return result


def stored_block_ids(db, module, parameters=None):
    # The default variant is identified by is_default, not by the text "{}":
    # a module with a default parameter value stores e.g. {"W":"8"} there.
    if parameters is None:
        return dict(query(db, """
            SELECT l.name, l.id FROM logic_blocks l JOIN modules m ON m.id = l.module_id
            WHERE m.name = ? AND m.is_default = 1
        """, (module,)))
    return dict(query(db, """
        SELECT l.name, l.id FROM logic_blocks l JOIN modules m ON m.id = l.module_id
        WHERE m.name = ? AND m.parameters = ?
    """, (module, parameters)))


PARENT_NAMES = """
SELECT c.name, p.name
FROM logic_block_members m
JOIN logic_blocks c ON c.id = m.member_id
JOIN logic_blocks p ON p.id = m.logic_block_id
WHERE m.kind = 'logic_block' AND c.module_id = ?
"""


def stored_parents(db, module):
    """Return {child name: parent name} from the only nesting authority."""
    return dict(query(db, PARENT_NAMES, (module,)))


def stored_parent(db, child_id):
    rows = query(db, """
        SELECT p.name FROM logic_block_members m
        JOIN logic_blocks p ON p.id = m.logic_block_id
        WHERE m.kind = 'logic_block' AND m.member_id = ?
    """, (child_id,))
    require(len(rows) <= 1,
            f"block {child_id} must have at most one stored parent, got {rows!r}")
    return rows[0][0] if rows else None


def dangling_logic_refs(db, block_id):
    """Count member rows that still name the block on either side."""
    return query(db, """
        SELECT COUNT(*) FROM logic_block_members
        WHERE (kind = 'logic_block' AND member_id = ?1) OR logic_block_id = ?1
    """, (block_id,))[0][0]


def orphan_counts(db):
    return {
        "member_rows": query(db, """
            SELECT COUNT(*) FROM logic_block_members m
            LEFT JOIN logic_blocks b ON b.id = m.logic_block_id WHERE b.id IS NULL
        """)[0][0],
        "instances": query(db, """
            SELECT COUNT(*) FROM logic_block_members m
            LEFT JOIN instances i ON i.id = m.member_id
            WHERE m.kind = 'instance' AND i.id IS NULL
        """)[0][0],
        "blocks": query(db, """
            SELECT COUNT(*) FROM logic_block_members m
            LEFT JOIN functional_blocks f ON f.id = m.member_id
            WHERE m.kind = 'block' AND f.id IS NULL
        """)[0][0],
        "logic_blocks": query(db, """
            SELECT COUNT(*) FROM logic_block_members m
            LEFT JOIN logic_blocks b ON b.id = m.member_id
            WHERE m.kind = 'logic_block' AND b.id IS NULL
        """)[0][0],
    }


def assert_member_integrity(db, context):
    """The single-owner and polymorphic-member invariants, checked in SQLite."""
    equal(query(db, """
        SELECT COUNT(*) FROM (
            SELECT 1 FROM logic_block_members GROUP BY kind, member_id HAVING COUNT(*) > 1)
    """), [(0,)], f"{context}: each member belongs to at most one logic block")
    equal(query(db, """
        SELECT COUNT(*) FROM logic_block_members k
        WHERE (k.kind = 'instance' AND NOT EXISTS
                   (SELECT 1 FROM instances i WHERE i.id = k.member_id))
           OR (k.kind = 'block' AND NOT EXISTS
                   (SELECT 1 FROM functional_blocks f WHERE f.id = k.member_id))
           OR (k.kind = 'logic_block' AND NOT EXISTS
                   (SELECT 1 FROM logic_blocks l WHERE l.id = k.member_id))
    """), [(0,)], f"{context}: member rows resolve to database rows")
    equal(query(db, "PRAGMA foreign_key_check"), [], f"{context}: foreign keys")


def expect_error(port, db, method, path, body, status, label):
    before = snapshot(db)
    actual, data = request(port, method, path, body)
    equal(actual, status, f"{label}: {method} {path} status ({data!r})")
    require(isinstance(data, dict), f"{label}: error response must be an object, got {data!r}")
    equal(set(data), {"error"}, f"{label}: error response shape")
    require(isinstance(data["error"], str) and data["error"].strip(),
            f"{label}: missing error diagnostic in {data!r}")
    equal(snapshot(db), before, f"{label} preserves the database snapshot")
    return data


def source_state(paths):
    return {str(path): (hashlib.sha256(path.read_bytes()).hexdigest(),
                        path.stat().st_mtime_ns) for path in paths}


def check_sources_unchanged(before, context):
    after = source_state(Path(path) for path in before)
    equal(after, before, f"{context} must not modify RTL sources or the v list")


def write_project(cwd):
    top, leaf = cwd / "top.sv", cwd / "leaf.sv"
    top.write_text(TOP, encoding="utf-8")
    leaf.write_text(LEAF, encoding="utf-8")
    manifest = cwd / "project.f"
    manifest.write_text("top.sv\nleaf.sv\n", encoding="utf-8")
    return top, leaf, manifest


def create_block(port, module, body, parameters=None):
    status, data = request(port, "POST", logic_url(module, parameters), body,
                           expected_status=201)
    equal(set(data), {"id", "name"}, f"created logic-block response fields ({data!r})")
    require(type(data["id"]) is int, f"created logic-block id must be an integer: {data!r}")
    require(isinstance(data["name"], str) and data["name"],
            f"created logic-block name must be nonempty: {data!r}")
    return data


def put_members(port, module, block_id, members, parameters=None):
    status, data = request(port, "PUT", members_url(module, block_id, parameters),
                           {"members": members}, expected_status=200)
    equal(data, {"status": "ok"}, f"PUT members for {module} block {block_id}")
    return data


def patch_block(port, module, block_id, body, parameters=None):
    status, data = request(port, "PATCH", block_url(module, block_id, parameters), body,
                           expected_status=200)
    equal(data, {"status": "ok"}, f"PATCH {module} block {block_id}")
    return data


def delete_block(port, module, block_id, parameters=None):
    status, data = request(port, "DELETE", block_url(module, block_id, parameters), None,
                           expected_status=200)
    equal(data, {"status": "ok"}, f"DELETE {module} block {block_id}")
    return data


def check_initial(port, db):
    rows = block_list(port, "top")
    equal([row["name"] for row in rows], [AUTO_BLOCK], "initial top logic blocks")
    equal(rows[0]["parent_id"], None, "initial automatic top block parent")
    equal(member_counter(rows[0]), AUTO_BLOCK_MEMBERS,
          "initial automatic top block owns the two generate instances")
    equal(block_list(port, "leaf"), [], "initial leaf logic blocks")
    graph = get(port, GRAPH + "top")
    require("logic_blocks" in graph, "module graph is missing the logic_blocks field")
    equal(graph["logic_blocks"], rows, "initial module graph logic_blocks")
    expect_error(port, db, "GET", logic_url("absent"), None, 404,
                 "logic-block list of an unknown module")
    expect_error(port, db, "GET", logic_url("top", {"Z": "1"}), None, 400,
                 "list with an unknown parameter name")
    expect_error(port, db, "GET", logic_url("leaf", {"W": "16"}), None, 404,
                 "list with an uninstantiated variant")
    return rows[0]


def test_api(executable):
    """Creation, membership transfers, errors, storage invariants and id reuse."""
    with tempfile.TemporaryDirectory(prefix="live-schematic-logic-api-") as directory:
        cwd = Path(directory).resolve()
        top, leaf, manifest = write_project(cwd)
        db = cwd / "logic.db"
        baseline = source_state([top, leaf, manifest])
        with service(executable, cwd, manifest, db) as port:
            warm(port, "top")
            _, instances, blocks = graph_names(port, "top")
            assign = sole_block(blocks, "assign", "top")
            always = sole_block(blocks, "always_ff", "top")
            require(assign != always, "the fixture must publish two functional blocks")
            for name in ("g[0].u", "g[1].u", "u_wide", "u_narrow"):
                require(name in instances, f"fixture instance {name!r} must be published")
            _, _, leaf_blocks = graph_names(port, "leaf")
            leaf_assign = sole_block(leaf_blocks, "assign", "leaf")

            auto_block = check_initial(port, db)
            # The automatic block is an ordinary logic block.  Delete it so the
            # manual REST fixture below starts with the same unowned members
            # it did before automatic grouping existed.
            delete_block(port, "top", auto_block["id"])
            equal(block_list(port, "top"), [], "deleting the automatic block removes it")
            equal(stored_members(db, "top"), {},
                  "deleting the automatic block releases its instance members")

            # Basic creation: top-level blocks, a nested block, and the same
            # block name in another module variant.
            datapath = create_block(port, "top", {"name": "datapath"})
            control = create_block(port, "top", {"name": "control"})
            alu = create_block(port, "top", {"name": "alu", "parent": datapath["id"]})
            equal(len({datapath["id"], control["id"], alu["id"]}), 3,
                  "consecutive creations allocate three distinct ids")
            leaf_datapath = create_block(port, "leaf", {"name": "datapath"})
            require(leaf_datapath["id"] != datapath["id"],
                    "a second module owns a distinct block id")

            rows = block_list(port, "top")
            equal(set(row["name"] for row in rows), {"datapath", "control", "alu"},
                  "top block names")
            equal([row["id"] for row in rows],
                  sorted([datapath["id"], control["id"], alu["id"]]), "top block ids")
            by_name = block_map(port, "top")
            equal(by_name["datapath"]["parent_id"], None, "datapath parent")
            equal(by_name["control"]["parent_id"], None, "control parent")
            equal(by_name["alu"]["parent_id"], datapath["id"], "alu parent")
            # POST parent records the child as a member of the parent immediately.
            equal(member_counter(by_name["datapath"]),
                  Counter({("logic_block", "alu"): 1}), "datapath lists the child")
            equal(member_counter(by_name["control"]), Counter(), "control has no members")
            equal(member_counter(by_name["alu"]), Counter(), "a newly created block is empty")
            equal(get(port, GRAPH + "top")["logic_blocks"], rows, "module graph logic_blocks")
            module = default_module_id(db, "top")
            stored = query(db, "SELECT id,module_id,name FROM logic_blocks "
                               "WHERE module_id = ? ORDER BY id", (module,))
            equal(sorted(stored), sorted([(datapath["id"], module, "datapath"),
                                          (control["id"], module, "control"),
                                          (alu["id"], module, "alu")]),
                  "stored top logic blocks")
            equal(stored_parents(db, module), {"alu": "datapath"},
                  "the member table is the only stored nesting authority")
            equal(query(db, "SELECT COUNT(*) FROM logic_blocks WHERE name = 'datapath'"), [(2,)],
                  "the same block name is allowed in two modules")
            equal(block_map(port, "leaf")["datapath"]["name"], "datapath",
                  "the second module has its own block of the same name")

            # Member ordering is deterministic and independent of the request's
            # array order; repeated reads return the same bytes.
            order = create_block(port, "top", {
                "name": "order",
                "members": [{"kind": "instance", "name": "g[0].u"},
                            {"kind": "instance", "name": "g[1].u"},
                            {"kind": "block", "name": assign}],
            })
            equal(member_counter(block_map(port, "top")["order"]),
                  Counter({("instance", "g[0].u"): 1, ("instance", "g[1].u"): 1,
                           ("block", assign): 1}), "creation transfers its members atomically")
            before_raw = raw_body(port, logic_url("top"))
            equal(before_raw[0], 200, "logic-block list status")
            put_members(port, "top", order["id"], [
                {"kind": "block", "name": assign},
                {"kind": "instance", "name": "g[1].u"},
                {"kind": "instance", "name": "g[0].u"},
            ])
            equal(raw_body(port, logic_url("top")), before_raw,
                  "member order is independent of request order")
            equal(raw_body(port, logic_url("top")), before_raw,
                  "repeated logic-block reads return identical bytes")
            delete_block(port, "top", order["id"])
            require("order" not in block_map(port, "top"), "deleted block must disappear")
            equal(stored_members(db, "top"),
                  {"datapath": Counter({("logic_block", "alu"): 1})},
                  "top-level deletion releases all direct members")
            equal(orphan_counts(db), ZERO_ORPHANS, "releasing members leaves no orphans")
            assert_member_integrity(db, "after member release")

            # POST with an explicit parent transfers members that belong to that
            # parent; POST at top level transfers only unowned members.
            owner_a = create_block(port, "top", {
                "name": "owner_a", "members": [{"kind": "instance", "name": "u_wide"}]})
            owner_b = create_block(port, "top", {
                "name": "owner_b", "members": [{"kind": "instance", "name": "u_narrow"}]})
            child_a = create_block(port, "top", {
                "name": "child_a", "parent": owner_a["id"],
                "members": [{"kind": "instance", "name": "u_wide"}]})
            flat_a = create_block(port, "top", {
                "name": "flat_a",
                "members": [{"kind": "instance", "name": "g[0].u"},
                            {"kind": "block", "name": assign}]})
            flat_b = create_block(port, "top", {
                "name": "flat_b", "parent": None,
                "members": [{"kind": "instance", "name": "g[1].u"}]})
            expected_members = {
                "datapath": Counter({("logic_block", "alu"): 1}),
                "owner_a": Counter({("logic_block", "child_a"): 1}),
                "child_a": Counter({("instance", "u_wide"): 1}),
                "owner_b": Counter({("instance", "u_narrow"): 1}),
                "flat_a": Counter({("instance", "g[0].u"): 1, ("block", assign): 1}),
                "flat_b": Counter({("instance", "g[1].u"): 1}),
            }
            equal(stored_members(db, "top"), expected_members,
                  "POST parent and member transfers are stored exactly once")
            equal(member_counter(block_map(port, "top")["flat_a"]),
                  Counter({("instance", "g[0].u"): 1, ("block", assign): 1}),
                  "flat_a owns its unowned members")
            equal(stored_parents(db, module), {"alu": "datapath", "child_a": "owner_a"},
                  "POST parent stores the child membership")
            assert_member_integrity(db, "after POST member transfer")

            def fail(method, path, body, status, label):
                expect_error(port, db, method, path, body, status, label)

            # Creation failures.  Each rejected creation must leave no block
            # behind and must not move any member.
            fail("POST", logic_url("top"), {"name": "datapath"}, 409,
                 "duplicate block name")
            fail("POST", logic_url("top"), {"name": "ghost", "layout": {"x": 1}}, 400,
                 "creation rejects a layout field")
            fail("POST", logic_url("top"), {"name": "ghost", "extra": 1}, 400,
                 "creation rejects an unknown field")
            fail("POST", logic_url("top"), {}, 400, "creation without a name")
            fail("POST", logic_url("top"), {"name": 12}, 400, "non-string creation name")
            fail("POST", logic_url("top"), {"name": ""}, 400, "empty creation name")
            fail("POST", logic_url("top"), "{", 400, "malformed creation body")
            fail("POST", logic_url("top"), "[]", 400, "array creation body")
            fail("POST", logic_url("top"), "null", 400, "null creation body")
            fail("POST", logic_url("top"), {"name": "ghost", "parent": 999999}, 400,
                 "missing parent id")
            fail("POST", logic_url("top"),
                 {"name": "ghost", "parent": leaf_datapath["id"]}, 400,
                 "parent from another module")
            fail("POST", logic_url("top"), {"name": "ghost", "parent": []}, 400,
                 "array parent")
            fail("POST", logic_url("top"), {"name": "ghost", "parent": True}, 400,
                 "boolean parent")
            fail("POST", logic_url("absent"), {"name": "ghost"}, 404,
                 "creation under an unknown module")
            fail("POST", logic_url("top"),
                 {"name": "ghost", "members": [{"kind": "instance", "name": "u_narrow"}]},
                 400, "top-level creation with an owned member")
            fail("POST", logic_url("top"),
                 {"name": "ghost", "parent": owner_a["id"],
                  "members": [{"kind": "block", "name": always}]}, 400,
                 "child creation with a member not owned by the parent")
            fail("POST", logic_url("top"),
                 {"name": "ghost", "parent": owner_a["id"],
                  "members": [{"kind": "instance", "name": "u_narrow"}]}, 400,
                 "child creation with a member owned elsewhere")
            fail("POST", logic_url("top"),
                 {"name": "ghost", "parent": child_a["id"],
                  "members": [{"kind": "logic_block", "name": "owner_a"}]}, 400,
                 "child creation with an ancestor member")
            fail("POST", logic_url("top"),
                 {"name": "ghost", "parent": owner_a["id"],
                  "members": [{"kind": "logic_block", "name": "owner_a"}]}, 400,
                 "child creation with its parent as a member")
            fail("POST", logic_url("top"),
                 {"name": "ghost", "members": [{"kind": "net", "name": "mid"}]}, 400,
                 "unknown member kind")
            fail("POST", logic_url("top"),
                 {"name": "ghost", "members": [{"kind": "instance", "name": "missing"}]},
                 400, "unknown member name")
            fail("POST", logic_url("top"),
                 {"name": "ghost", "members": [{"kind": "block", "name": always},
                                               {"kind": "block", "name": always}]},
                 400, "duplicate member on creation")
            fail("POST", logic_url("top"),
                 {"name": "ghost", "members": [{"kind": "instance", "name": "g[0].u"},
                                               {"kind": "instance", "name": "g[0].u"}]},
                 400, "duplicate instance member on creation")
            fail("POST", logic_url("top"),
                 {"name": "ghost", "members": "all"}, 400,
                 "non-array members on creation")
            fail("POST", logic_url("top"),
                 {"name": "ghost", "members": [{"kind": "instance"}]}, 400,
                 "member missing a name")
            fail("POST", logic_url("top"),
                 {"name": "ghost", "members": [{"name": "g[0].u"}]}, 400,
                 "member missing a kind")
            fail("POST", logic_url("top"),
                 {"name": "ghost", "members": [{"kind": "instance", "name": "g[0].u",
                                                "extra": 1}]}, 400,
                 "member with an extra field")
            fail("POST", logic_url("top"),
                 {"name": "ghost", "members": [{"kind": "instance", "name": 12}]}, 400,
                 "member with a non-string name")
            fail("POST", logic_url("top"),
                 {"name": "ghost", "members": [{"kind": "instance", "name": ""}]}, 400,
                 "member with an empty name")
            equal(set(block_map(port, "top")),
                  {"datapath", "control", "alu", "owner_a", "owner_b", "child_a",
                   "flat_a", "flat_b"},
                  "rejected creations leave no empty block")

            # PUT semantics: keep, move from the parent, promote omitted members
            # to the parent (or to no owner at top level), and reject every other
            # ownership change.
            root = create_block(port, "top", {"name": "root"})
            branch = create_block(port, "top", {"name": "branch", "parent": root["id"]})
            sib = create_block(port, "top", {"name": "sib", "parent": root["id"]})
            # PUT replaces the whole direct-member set, so the existing children
            # must be listed again to keep them while adopting the unowned block.
            put_members(port, "top", root["id"], [
                {"kind": "logic_block", "name": "branch"},
                {"kind": "logic_block", "name": "sib"},
                {"kind": "block", "name": always},
            ])
            equal(member_counter(block_map(port, "top")["root"]),
                  Counter({("logic_block", "branch"): 1, ("logic_block", "sib"): 1,
                           ("block", always): 1}),
                  "a top-level block absorbs unowned members")
            put_members(port, "top", sib["id"], [{"kind": "block", "name": always}])
            blocks_now = block_map(port, "top")
            equal(member_counter(blocks_now["root"]),
                  Counter({("logic_block", "branch"): 1, ("logic_block", "sib"): 1}),
                  "moving a member from the parent removes it from the parent")
            equal(member_counter(blocks_now["sib"]), Counter({("block", always): 1}),
                  "the child receives the member from its parent")
            put_members(port, "top", sib["id"], [{"kind": "block", "name": always}])
            equal(member_counter(block_map(port, "top")["sib"]),
                  Counter({("block", always): 1}),
                  "a member already owned by the edited block is retained")
            put_members(port, "top", branch["id"],
                        [{"kind": "logic_block", "name": "sib"}])
            blocks_now = block_map(port, "top")
            equal(blocks_now["sib"]["parent_id"], branch["id"],
                  "a logic-block member moves from the parent into the edited block")
            equal(member_counter(blocks_now["branch"]),
                  Counter({("logic_block", "sib"): 1}), "branch lists the moved child")
            equal(member_counter(blocks_now["sib"]), Counter({("block", always): 1}),
                  "moving a child preserves its own members")
            equal(stored_parent(db, sib["id"]), "branch", "stored parent follows the move")
            put_members(port, "top", branch["id"], [])
            blocks_now = block_map(port, "top")
            equal(blocks_now["sib"]["parent_id"], root["id"],
                  "an omitted child is promoted to the edited block's parent")
            equal(member_counter(blocks_now["root"]),
                  Counter({("logic_block", "branch"): 1, ("logic_block", "sib"): 1}),
                  "the parent receives the omitted child")
            equal(member_counter(blocks_now["branch"]), Counter(), "branch is now empty")
            equal(member_counter(blocks_now["sib"]), Counter({("block", always): 1}),
                  "the promoted child keeps its own members")
            equal(stored_parent(db, sib["id"]), "root", "stored promoted parent")

            fail("PUT", members_url("top", branch["id"]),
                 {"members": [{"kind": "block", "name": always}]}, 400,
                 "PUT rejects a member owned by another block")
            fail("PUT", members_url("top", branch["id"]),
                 {"members": [{"kind": "instance", "name": "u_wide"}]}, 400,
                 "PUT rejects a member owned by another block (instance)")
            put_members(port, "top", root["id"], [])
            blocks_now = block_map(port, "top")
            equal(blocks_now["branch"]["parent_id"], None,
                  "omitting a child of a top-level block makes it top-level")
            equal(blocks_now["sib"]["parent_id"], None,
                  "omitting every child promotes all of them")
            equal(member_counter(blocks_now["sib"]), Counter({("block", always): 1}),
                  "top-level promotion keeps the child's members")
            put_members(port, "top", root["id"],
                        [{"kind": "logic_block", "name": "sib"}])
            equal(block_map(port, "top")["sib"]["parent_id"], root["id"],
                  "a top-level block can adopt an unowned logic block")
            put_members(port, "top", root["id"], [])
            equal(block_map(port, "top")["sib"]["parent_id"], None,
                  "releasing the adopted block restores it to top level")

            sib_child = create_block(port, "top",
                                     {"name": "sib_child", "parent": sib["id"]})
            put_members(port, "top", sib_child["id"],
                        [{"kind": "block", "name": always}])
            blocks_now = block_map(port, "top")
            equal(member_counter(blocks_now["sib"]),
                  Counter({("logic_block", "sib_child"): 1}),
                  "the parent gives its functional-block member to the child")
            equal(member_counter(blocks_now["sib_child"]),
                  Counter({("block", always): 1}),
                  "the child receives the functional-block member from its parent")
            put_members(port, "top", sib_child["id"], [])
            blocks_now = block_map(port, "top")
            equal(member_counter(blocks_now["sib_child"]), Counter(),
                  "the child omits its functional-block member")
            equal(member_counter(blocks_now["sib"]),
                  Counter({("logic_block", "sib_child"): 1, ("block", always): 1}),
                  "an omitted functional-block member is promoted to the parent")

            put_members(port, "top", flat_a["id"], [])
            blocks_now = block_map(port, "top")
            equal(member_counter(blocks_now["flat_a"]), Counter(),
                  "a top-level block releases its omitted members to no owner")
            equal(stored_members(db, "top").get("flat_a"), None,
                  "released members have no storing block")
            put_members(port, "top", flat_a["id"],
                        [{"kind": "instance", "name": "g[0].u"}])
            equal(member_counter(block_map(port, "top")["flat_a"]),
                  Counter({("instance", "g[0].u"): 1}),
                  "a top-level block adopts an unowned member again")
            fail("PUT", members_url("top", flat_a["id"]),
                 {"members": [{"kind": "instance", "name": "g[0].u"},
                              {"kind": "instance", "name": "u_wide"}]}, 400,
                 "a rejected PUT leaves its first member unchanged")
            equal(member_counter(block_map(port, "top")["flat_a"]),
                  Counter({("instance", "g[0].u"): 1}),
                  "the rejected PUT did not move the first member")
            flat_child = create_block(port, "top",
                                      {"name": "flat_child", "parent": flat_a["id"]})
            put_members(port, "top", flat_child["id"],
                        [{"kind": "instance", "name": "g[0].u"}])
            equal(member_counter(block_map(port, "top")["flat_child"]),
                  Counter({("instance", "g[0].u"): 1}),
                  "the child receives the instance member from its parent")
            put_members(port, "top", flat_child["id"], [])
            blocks_now = block_map(port, "top")
            equal(member_counter(blocks_now["flat_child"]), Counter(),
                  "the child omits its instance member")
            equal(member_counter(blocks_now["flat_a"]),
                  Counter({("logic_block", "flat_child"): 1,
                           ("instance", "g[0].u"): 1}),
                  "an omitted instance member is promoted to the parent")

            anc = create_block(port, "top", {"name": "anc"})
            mid = create_block(port, "top", {"name": "mid", "parent": anc["id"]})
            leafb = create_block(port, "top", {"name": "leafb", "parent": mid["id"]})
            fail("PUT", members_url("top", leafb["id"]),
                 {"members": [{"kind": "logic_block", "name": "leafb"}]}, 400,
                 "self member")
            fail("PUT", members_url("top", leafb["id"]),
                 {"members": [{"kind": "logic_block", "name": "mid"}]}, 400,
                 "ancestor member")
            fail("PUT", members_url("top", leafb["id"]),
                 {"members": [{"kind": "logic_block", "name": "anc"}]}, 400,
                 "unowned ancestor member")
            put_members(port, "top", mid["id"],
                        [{"kind": "logic_block", "name": "leafb"}])
            equal(block_map(port, "top")["leafb"]["parent_id"], mid["id"],
                  "keeping an existing child leaves its parent unchanged")

            # Membership body and resolution failures.
            fail("PUT", members_url("top", flat_a["id"]),
                 {"members": [{"kind": "instance", "name": "g[0].u"},
                              {"kind": "instance", "name": "g[0].u"}]}, 400,
                 "duplicate member")
            fail("PUT", members_url("top", flat_a["id"]),
                 {"members": [{"kind": "net", "name": "mid"}]}, 400,
                 "unknown member kind")
            fail("PUT", members_url("top", flat_a["id"]),
                 {"members": [{"kind": "instance", "name": "missing"}]}, 400,
                 "unknown member name")
            fail("PUT", members_url("top", flat_a["id"]),
                 {"members": [{"kind": "logic_block", "name": "no_such_block"}]}, 400,
                 "unknown logic block member")
            fail("PUT", members_url("top", flat_a["id"]),
                 {"members": [{"kind": "block", "name": leaf_assign}]}, 400,
                 "functional block from another module")
            fail("PUT", members_url("top", flat_a["id"]), "{", 400,
                 "malformed membership body")
            fail("PUT", members_url("top", flat_a["id"]), "[]", 400,
                 "array membership body")
            fail("PUT", members_url("top", flat_a["id"]), {}, 400,
                 "membership body without members")
            fail("PUT", members_url("top", flat_a["id"]), {"members": "all"}, 400,
                 "non-array membership body")
            fail("PUT", members_url("top", flat_a["id"]),
                 {"members": [], "extra": 1}, 400,
                 "membership body with an unknown field")
            fail("PUT", members_url("top", flat_a["id"]),
                 {"members": [{"kind": "instance"}]}, 400, "member missing name")
            fail("PUT", members_url("top", flat_a["id"]),
                 {"members": [{"name": "g[0].u"}]}, 400, "member missing kind")
            fail("PUT", members_url("top", flat_a["id"]),
                 {"members": [{"kind": "instance", "name": "g[0].u", "extra": 1}]}, 400,
                 "member with an extra field")
            fail("PUT", members_url("top", flat_a["id"]),
                 {"members": [{"kind": "instance", "name": 12}]}, 400,
                 "member with a non-string name")
            fail("PUT", members_url("top", flat_a["id"]),
                 {"members": [{"kind": "instance", "name": ""}]}, 400,
                 "member with an empty name")
            fail("PUT", members_url("top", flat_a["id"]),
                 {"members": [{"kind": "instance", "name": "g[0].u"}, "bad"]}, 400,
                 "member that is not an object")
            fail("PUT", members_url("top", 999999), {"members": []}, 404,
                 "members of an unknown block")
            fail("PUT", members_url("top", leaf_datapath["id"]), {"members": []}, 404,
                 "members of a block owned by another module")
            fail("PUT", members_url("absent", 1), {"members": []}, 404,
                 "members under an unknown module")

            # The committed ownership survives every rejected request.
            final_members = {
                "datapath": Counter({("logic_block", "alu"): 1}),
                "owner_a": Counter({("logic_block", "child_a"): 1}),
                "child_a": Counter({("instance", "u_wide"): 1}),
                "owner_b": Counter({("instance", "u_narrow"): 1}),
                "flat_a": Counter({("logic_block", "flat_child"): 1,
                                   ("instance", "g[0].u"): 1}),
                "flat_b": Counter({("instance", "g[1].u"): 1}),
                "sib": Counter({("logic_block", "sib_child"): 1,
                                ("block", always): 1}),
                "anc": Counter({("logic_block", "mid"): 1}),
                "mid": Counter({("logic_block", "leafb"): 1}),
            }
            equal(stored_members(db, "top"), final_members,
                  "rejected requests preserve the committed attribution")
            equal(stored_parents(db, module),
                  {"alu": "datapath", "child_a": "owner_a", "mid": "anc",
                   "leafb": "mid", "sib_child": "sib", "flat_child": "flat_a"},
                  "rejected requests preserve the stored parents")
            equal(orphan_counts(db), ZERO_ORPHANS, "rejected requests leave no orphans")
            assert_member_integrity(db, "after rejected membership requests")
            equal(get(port, GRAPH + "top")["logic_blocks"], block_list(port, "top"),
                  "module graph logic_blocks after all membership edits")
            equal(stored_block_ids(db, "leaf"), {"datapath": leaf_datapath["id"]},
                  "the other module's block is untouched")
        check_sources_unchanged(baseline, "logic-block REST calls")
        require(db.is_file(), "logic-block REST calls did not create the database")


def test_patch_and_delete(executable):
    """PATCH parent restrictions, DELETE promotion, and read-only sources."""
    with tempfile.TemporaryDirectory(prefix="live-schematic-logic-patch-") as directory:
        cwd = Path(directory).resolve()
        top, leaf, manifest = write_project(cwd)
        db = cwd / "logic.db"
        baseline = source_state([top, leaf, manifest])
        with service(executable, cwd, manifest, db) as port:
            warm(port, "top")
            _, instances, blocks = graph_names(port, "top")
            assign = sole_block(blocks, "assign", "top")
            always = sole_block(blocks, "always_ff", "top")
            auto_block = next(row for row in block_list(port, "top")
                              if row["name"] == AUTO_BLOCK)
            delete_block(port, "top", auto_block["id"])
            equal(block_list(port, "top"), [],
                  "the automatic block is deleted before the patch fixture")
            for name in ("g[0].u", "g[1].u", "u_wide", "u_narrow"):
                require(name in instances, f"fixture instance {name!r} must be published")

            def fail(method, path, body, status, label):
                expect_error(port, db, method, path, body, status, label)

            # q -> g -> p -> {c, s}; p and its children own all three member
            # kinds, and c/s keep their own members when p is deleted.
            q = create_block(port, "top", {"name": "q"})
            g = create_block(port, "top", {
                "name": "g",
                "members": [{"kind": "instance", "name": "u_wide"},
                            {"kind": "instance", "name": "u_narrow"},
                            {"kind": "block", "name": assign}],
            })
            patch_block(port, "top", g["id"], {"parent": q["id"]})
            p = create_block(port, "top", {
                "name": "p", "parent": g["id"],
                "members": [{"kind": "instance", "name": "u_wide"},
                            {"kind": "instance", "name": "u_narrow"},
                            {"kind": "block", "name": assign}],
            })
            c = create_block(port, "top", {
                "name": "c", "parent": p["id"],
                "members": [{"kind": "instance", "name": "u_narrow"}],
            })
            s = create_block(port, "top", {"name": "s", "parent": p["id"]})
            t1 = create_block(port, "top", {"name": "t1"})
            t2 = create_block(port, "top", {"name": "t2", "parent": t1["id"]})
            leaf_block = create_block(port, "leaf", {"name": "leaf_dp"})
            blocks_now = block_map(port, "top")
            equal(blocks_now["g"]["parent_id"], q["id"], "g's parent")
            equal(member_counter(blocks_now["q"]), Counter({("logic_block", "g"): 1}),
                  "q owns g")
            equal(member_counter(blocks_now["g"]), Counter({("logic_block", "p"): 1}),
                  "g owns p after p took its members")
            equal(member_counter(blocks_now["p"]),
                  Counter({("instance", "u_wide"): 1, ("block", assign): 1,
                           ("logic_block", "c"): 1, ("logic_block", "s"): 1}),
                  "p owns the instances, block and children it inherited")
            equal(member_counter(blocks_now["c"]),
                  Counter({("instance", "u_narrow"): 1}), "c owns its own instance")
            equal(member_counter(blocks_now["s"]), Counter(), "s starts empty")

            # Rename keeps the id and updates the owner's member name.
            patch_block(port, "top", c["id"], {"name": "c_renamed"})
            blocks_now = block_map(port, "top")
            require("c" not in blocks_now and "c_renamed" in blocks_now,
                    "renamed block must appear under its new name")
            equal(blocks_now["c_renamed"]["id"], c["id"], "rename keeps the block id")
            equal(blocks_now["c_renamed"]["parent_id"], p["id"], "rename keeps the parent")
            equal(member_counter(blocks_now["c_renamed"]),
                  Counter({("instance", "u_narrow"): 1}),
                  "rename keeps the child's own members")
            equal(member_counter(blocks_now["p"]),
                  Counter({("instance", "u_wide"): 1, ("block", assign): 1,
                           ("logic_block", "c_renamed"): 1, ("logic_block", "s"): 1}),
                  "the owner sees the renamed child")
            equal(query(db, "SELECT name FROM logic_blocks WHERE id = ?", (c["id"],)),
                  [("c_renamed",)], "stored name after rename")

            # Rename and PATCH body errors.
            fail("PATCH", block_url("top", c["id"]), {"name": "s"}, 409,
                 "rename onto an existing block name")
            fail("PATCH", block_url("top", c["id"]), {"name": ""}, 400,
                 "rename to an empty name")
            fail("PATCH", block_url("top", c["id"]), {"name": 12}, 400,
                 "rename to a non-string name")
            fail("PATCH", block_url("top", c["id"]), {"name": "x", "extra": 1}, 400,
                 "PATCH rejects an unknown field")
            fail("PATCH", block_url("top", c["id"]), {"layout": {"x": 1}}, 400,
                 "PATCH rejects a layout field")
            fail("PATCH", block_url("top", c["id"]), "{", 400, "malformed PATCH body")
            fail("PATCH", block_url("top", c["id"]), "[]", 400, "array PATCH body")
            fail("PATCH", block_url("top", 999999), {"name": "x"}, 404,
                 "PATCH of an unknown block")
            fail("PATCH", block_url("top", leaf_block["id"]), {"name": "x"}, 404,
                 "PATCH of a block from another module via the top path")
            fail("PATCH", block_url("absent", c["id"]), {"name": "x"}, 404,
                 "PATCH under an unknown module")

            # Allowed parent changes: unchanged, up one level (to null when the
            # owner is top-level), and under a sibling (or another top-level
            # block when both are unowned).
            before = block_map(port, "top")
            patch_block(port, "top", c["id"], {"parent": p["id"]})
            equal(block_map(port, "top"), before, "an unchanged parent changes nothing")

            patch_block(port, "top", c["id"], {"parent": s["id"]})
            blocks_now = block_map(port, "top")
            equal(blocks_now["c_renamed"]["parent_id"], s["id"],
                  "a block can move under a sibling")
            equal(member_counter(blocks_now["p"]),
                  Counter({("instance", "u_wide"): 1, ("block", assign): 1,
                           ("logic_block", "s"): 1}),
                  "the old parent loses the moved block")
            equal(member_counter(blocks_now["s"]),
                  Counter({("logic_block", "c_renamed"): 1}),
                  "the sibling receives the moved block")
            equal(member_counter(blocks_now["c_renamed"]),
                  Counter({("instance", "u_narrow"): 1}),
                  "moving a block preserves its own members")
            equal(stored_parent(db, c["id"]), "s", "stored parent after sibling move")

            patch_block(port, "top", c["id"], {"parent": p["id"]})
            blocks_now = block_map(port, "top")
            equal(blocks_now["c_renamed"]["parent_id"], p["id"],
                  "a block can move up to its owner's parent")
            equal(member_counter(blocks_now["s"]), Counter(),
                  "the previous sibling loses the block")
            equal(member_counter(blocks_now["p"]),
                  Counter({("instance", "u_wide"): 1, ("block", assign): 1,
                           ("logic_block", "c_renamed"): 1, ("logic_block", "s"): 1}),
                  "the restored parent lists the block again")
            equal(member_counter(blocks_now["c_renamed"]),
                  Counter({("instance", "u_narrow"): 1}),
                  "the restored block keeps its members")

            patch_block(port, "top", t2["id"], {"parent": None})
            blocks_now = block_map(port, "top")
            require(blocks_now["t2"]["parent_id"] is None,
                    "a child of a top-level block moves to the top level")
            equal(member_counter(blocks_now["t1"]), Counter(),
                  "the former top-level parent loses the child")
            require(stored_parent(db, t2["id"]) is None, "stored parent is cleared")
            patch_block(port, "top", t2["id"], {"parent": t1["id"]})
            blocks_now = block_map(port, "top")
            equal(blocks_now["t2"]["parent_id"], t1["id"],
                  "two top-level blocks may join under either one")
            equal(member_counter(blocks_now["t1"]),
                  Counter({("logic_block", "t2"): 1}), "t1 lists t2")
            before = block_map(port, "top")
            patch_block(port, "top", t1["id"], {"parent": None})
            equal(block_map(port, "top"), before,
                  "a top-level block keeps its null parent")

            # Rejected parent changes: cross-level, self, cycles, missing or
            # foreign parents, and an atomic rename+parent rejection.
            before_errors = block_map(port, "top")
            fail("PATCH", block_url("top", c["id"]), {"parent": t1["id"]}, 400,
                 "cross-level move to an unrelated top-level block")
            fail("PATCH", block_url("top", c["id"]), {"parent": q["id"]}, 400,
                 "cross-level move to a grandparent")
            fail("PATCH", block_url("top", t1["id"]), {"parent": c["id"]}, 400,
                 "top-level block cannot move under a nested block")
            fail("PATCH", block_url("top", c["id"]), {"parent": c["id"]}, 400,
                 "self parent")
            fail("PATCH", block_url("top", t1["id"]), {"parent": t1["id"]}, 400,
                 "top-level self parent")
            fail("PATCH", block_url("top", q["id"]), {"parent": c["id"]}, 400,
                 "cycle through a descendant")
            fail("PATCH", block_url("top", p["id"]), {"parent": c["id"]}, 400,
                 "parent cycle through a direct child")
            fail("PATCH", block_url("top", g["id"]), {"parent": c["id"]}, 400,
                 "parent cycle through a deep descendant")
            fail("PATCH", block_url("top", c["id"]), {"parent": 999999}, 400,
                 "missing parent id")
            fail("PATCH", block_url("top", c["id"]), {"parent": leaf_block["id"]}, 400,
                 "parent from another module")
            fail("PATCH", block_url("top", c["id"]), {"parent": []}, 400,
                 "array parent")
            fail("PATCH", block_url("top", c["id"]), {"parent": True}, 400,
                 "boolean parent")
            fail("PATCH", block_url("top", c["id"]), {"parent": 1.5}, 400,
                 "fractional parent")
            fail("PATCH", block_url("top", c["id"]),
                 {"name": "should_not_stick", "parent": t1["id"]}, 400,
                 "rejected parent leaves the rename unapplied")
            equal(block_map(port, "top"), before_errors,
                  "rejected PATCH requests leave every logic block unchanged")
            equal(stored_parents(db, default_module_id(db, "top")),
                  {"g": "q", "p": "g", "c_renamed": "p", "s": "p", "t2": "t1"},
                  "rejected PATCH requests preserve the stored parents")

            # DELETE of a block with no members removes just that row.
            empty = create_block(port, "top", {"name": "empty"})
            delete_block(port, "top", empty["id"])
            require("empty" not in block_map(port, "top"), "empty block must be deleted")
            equal(dangling_logic_refs(db, empty["id"]), 0,
                  "deleting an empty block leaves no references")

            # DELETE of a nested block promotes its direct instance, block and
            # logic-block members to its parent; c's own member stays with c.
            blocks_now = block_map(port, "top")
            equal(member_counter(blocks_now["p"]),
                  Counter({("instance", "u_wide"): 1, ("block", assign): 1,
                           ("logic_block", "c_renamed"): 1, ("logic_block", "s"): 1}),
                  "p owns all three member kinds before deletion")
            delete_block(port, "top", p["id"])
            blocks_now = block_map(port, "top")
            require("p" not in blocks_now, "deleted nested block must disappear")
            equal(blocks_now["c_renamed"]["parent_id"], g["id"],
                  "children promote to the deleted block's parent")
            equal(blocks_now["s"]["parent_id"], g["id"],
                  "all children promote to the deleted block's parent")
            equal(member_counter(blocks_now["c_renamed"]),
                  Counter({("instance", "u_narrow"): 1}),
                  "a promoted child keeps its own members")
            equal(member_counter(blocks_now["g"]),
                  Counter({("instance", "u_wide"): 1, ("block", assign): 1,
                           ("logic_block", "c_renamed"): 1, ("logic_block", "s"): 1}),
                  "the deleted block's direct members move to its parent")
            equal(blocks_now["g"]["parent_id"], q["id"],
                  "the deleted block's parent keeps its own parent")
            equal(stored_parents(db, default_module_id(db, "top")),
                  {"g": "q", "c_renamed": "g", "s": "g", "t2": "t1"},
                  "stored parents after the nested deletion")
            equal(dangling_logic_refs(db, p["id"]), 0,
                  "the deleted block keeps no member rows on either side")
            equal(orphan_counts(db), ZERO_ORPHANS, "nested deletion leaves no orphans")
            assert_member_integrity(db, "after nested deletion")

            # Deleting a block that is a member elsewhere removes the dangling
            # reference and promotes its own instance member to its parent.
            delete_block(port, "top", c["id"])
            blocks_now = block_map(port, "top")
            require("c_renamed" not in blocks_now, "deleted block must disappear")
            equal(member_counter(blocks_now["g"]),
                  Counter({("instance", "u_wide"): 1, ("block", assign): 1,
                           ("logic_block", "s"): 1, ("instance", "u_narrow"): 1}),
                  "the deleted block's instance member promotes to its parent")
            equal(stored_parents(db, default_module_id(db, "top")),
                  {"g": "q", "s": "g", "t2": "t1"},
                  "stored parents after deleting a promoted child")
            equal(dangling_logic_refs(db, c["id"]), 0,
                  "deleting a member block leaves no reference")
            delete_block(port, "top", s["id"])
            blocks_now = block_map(port, "top")
            require("s" not in blocks_now, "deleted child must disappear")
            equal(member_counter(blocks_now["g"]),
                  Counter({("instance", "u_wide"): 1, ("block", assign): 1,
                           ("instance", "u_narrow"): 1}),
                  "deleting the next child keeps the parent's remaining members")
            equal(stored_parents(db, default_module_id(db, "top")),
                  {"g": "q", "t2": "t1"},
                  "stored parents after deleting the second child")

            # DELETE of a top-level block releases every direct member kind to no
            # owner; a child block survives as a top-level block with its own
            # membership intact.
            topdel = create_block(port, "top", {
                "name": "topdel",
                "members": [{"kind": "instance", "name": "g[0].u"},
                            {"kind": "instance", "name": "g[1].u"},
                            {"kind": "block", "name": always}],
            })
            topchild = create_block(port, "top", {"name": "topchild", "parent": topdel["id"]})
            grandchild = create_block(port, "top",
                                      {"name": "grandchild", "parent": topchild["id"]})
            equal(member_counter(block_map(port, "top")["topchild"]),
                  Counter({("logic_block", "grandchild"): 1}),
                  "topchild owns its own grandchild before the deletion")
            delete_block(port, "top", topdel["id"])
            blocks_now = block_map(port, "top")
            require("topdel" not in blocks_now, "deleted top-level block must disappear")
            require(blocks_now["topchild"]["parent_id"] is None,
                    "a child of a deleted top-level block becomes top-level")
            equal(member_counter(blocks_now["topchild"]),
                  Counter({("logic_block", "grandchild"): 1}),
                  "the promoted child keeps its own members")
            equal(member_counter(blocks_now["grandchild"]), Counter(),
                  "the grandchild keeps its place under topchild")
            equal(query(db, """SELECT COUNT(*) FROM logic_block_members k
                               WHERE k.kind = 'instance' AND k.member_id IN
                                     (SELECT id FROM instances WHERE name IN ('g[0].u', 'g[1].u'))"""),
                  [(0,)], "top-level deletion releases instance members")
            equal(query(db, """SELECT COUNT(*) FROM logic_block_members k
                               WHERE k.kind = 'block' AND k.member_id IN
                                     (SELECT id FROM functional_blocks WHERE name = ?)""",
                        (always,)),
                  [(0,)], "top-level deletion releases the functional-block member")
            equal(stored_parents(db, default_module_id(db, "top")),
                  {"g": "q", "t2": "t1", "grandchild": "topchild"},
                  "stored parents after the top-level deletion")
            equal(dangling_logic_refs(db, topdel["id"]), 0,
                  "the deleted top-level block keeps no member rows")
            equal(orphan_counts(db), ZERO_ORPHANS, "top-level deletion leaves no orphans")
            assert_member_integrity(db, "after top-level deletion")

            # The released instance can be adopted by a fresh top-level block.
            adopt = create_block(port, "top", {
                "name": "adopt", "members": [{"kind": "instance", "name": "g[0].u"}]})
            equal(member_counter(block_map(port, "top")["adopt"]),
                  Counter({("instance", "g[0].u"): 1}),
                  "a released member is unowned and can be adopted")
            delete_block(port, "top", topchild["id"])
            rows_now = block_map(port, "top")
            require("topchild" not in rows_now, "deleted top-level child must disappear")
            require(rows_now["grandchild"]["parent_id"] is None,
                    "the child of a deleted top-level block is promoted to top level")
            equal(stored_parents(db, default_module_id(db, "top")),
                  {"g": "q", "t2": "t1"},
                  "stored parents after deleting the promoted child")

            # A nested block whose parent is top-level promotes its members to
            # that top-level parent, not to no owner.
            t2child = create_block(port, "top", {"name": "t2child", "parent": t2["id"]})
            equal(stored_parents(db, default_module_id(db, "top")),
                  {"g": "q", "t2": "t1", "t2child": "t2"},
                  "t2child starts under t2")
            delete_block(port, "top", t2["id"])
            rows_now = block_map(port, "top")
            require("t2" not in rows_now, "deleted nested block must disappear")
            equal(rows_now["t2child"]["parent_id"], t1["id"],
                  "a child promotes to the deleted block's top-level parent")
            equal(member_counter(rows_now["t1"]),
                  Counter({("logic_block", "t2child"): 1}),
                  "the top-level parent receives the promoted child")
            equal(stored_parents(db, default_module_id(db, "top")),
                  {"g": "q", "t2child": "t1"},
                  "stored parents after deleting a child of a top-level block")
            equal(dangling_logic_refs(db, t2["id"]), 0,
                  "the deleted child leaves no reference")
            equal(orphan_counts(db), ZERO_ORPHANS,
                  "deleting a child of a top-level block leaves no orphans")
            assert_member_integrity(db, "after deleting a child of a top-level block")

            # Deletion failures leave the database unchanged.
            fail("DELETE", block_url("top", p["id"]), None, 404, "repeated deletion")
            fail("DELETE", block_url("top", 999999), None, 404,
                 "deletion of an unknown block")
            fail("DELETE", block_url("top", leaf_block["id"]), None, 404,
                 "deletion of a block from another module via the top path")
            fail("DELETE", block_url("absent", 1), None, 404,
                 "deletion under an unknown module")

            # Delete the promoted child and then its top-level parent.
            delete_block(port, "top", t2child["id"])
            require("t2child" not in block_map(port, "top"),
                    "promoted child must be deleted")
            equal(member_counter(block_map(port, "top")["t1"]), Counter(),
                  "t1 loses its deleted child")
            delete_block(port, "top", t1["id"])
            require("t1" not in block_map(port, "top"), "t1 must be deleted")

            final_rows = block_list(port, "top")
            equal(get(port, GRAPH + "top")["logic_blocks"], final_rows,
                  "module graph logic_blocks after every PATCH and DELETE")
            equal(raw_body(port, logic_url("top")), raw_body(port, logic_url("top")),
                  "repeated logic-block reads are byte-identical")
            equal(orphan_counts(db), ZERO_ORPHANS, "all deletions leave no orphans")
            assert_member_integrity(db, "after every PATCH and DELETE")
        check_sources_unchanged(baseline, "PATCH and DELETE calls")
        require(db.is_file(), "PATCH and DELETE calls did not create the database")


def check_schema(db):
    expect_version(db)
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        tables = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'")}
        require({"logic_blocks", "logic_block_members"} <= tables,
                f"logic-block tables are missing: {sorted(tables)!r}")
        # Nesting is stored only in logic_block_members; the block row carries no
        # parent column at all.
        columns = {row[1]: row for row in conn.execute("PRAGMA table_info(logic_blocks)")}
        equal(set(columns), {"id", "module_id", "name"}, "logic_blocks columns")
        require("parent_id" not in columns,
                f"logic_blocks must not store nesting in a column:{sorted(columns)!r}")
        members = {row[1]: row for row in conn.execute("PRAGMA table_info(logic_block_members)")}
        missing = {"logic_block_id", "kind", "member_id"} - set(members)
        require(not missing, f"logic_block_members is missing columns {sorted(missing)}")
        # Single ownership is an index-level guarantee covering all three kinds:
        # UNIQUE(kind, member_id) (or the same columns in the other order).
        unique = []
        for index in conn.execute("PRAGMA index_list(logic_block_members)"):
            if not index[2]:
                continue
            indexed = tuple(row[2] for row in conn.execute(f"PRAGMA index_info({index[1]})"))
            unique.append(indexed)
        require(any(indexed in (("kind", "member_id"), ("member_id", "kind"))
                    for indexed in unique),
                "logic_block_members lacks a UNIQUE(kind, member_id) index: "
                f"{unique!r}")
        # UNIQUE(module_id, name) is part of the shared data model.
        unique_names = set()
        for index in conn.execute("PRAGMA index_list(logic_blocks)"):
            if index[2]:
                unique_names.add(tuple(row[2] for row in
                                       conn.execute(f"PRAGMA index_info({index[1]})")))
        require(("module_id", "name") in unique_names,
                f"logic_blocks lacks UNIQUE(module_id, name): {sorted(unique_names)!r}")
        equal(conn.execute("PRAGMA foreign_key_check").fetchall(), [],
              "logic-block tables have no dangling foreign keys")
        rows = conn.execute("SELECT kind, member_id, logic_block_id FROM logic_block_members "
                            "ORDER BY kind, member_id").fetchall()
        require({row[0] for row in rows} == MEMBER_KINDS,
                f"the single-owner probe needs all three member kinds, got {rows!r}")
        owners = [row[0] for row in conn.execute("SELECT id FROM logic_blocks ORDER BY id")]
        require(len(owners) >= 2, "the single-owner probe needs two distinct owners")
    # The index, not application code, must reject a second owner for every kind.
    with closing(sqlite3.connect(db)) as writable:
        for kind, member_id, owner in rows:
            other = next(candidate for candidate in owners if candidate != owner)
            writable.execute("BEGIN IMMEDIATE")
            rejected = False
            try:
                try:
                    writable.execute(
                        "INSERT INTO logic_block_members(logic_block_id,kind,member_id) "
                        "VALUES(?,?,?)", (other, kind, member_id))
                except sqlite3.IntegrityError:
                    rejected = True
            finally:
                writable.rollback()
            require(rejected, f"a {kind} member accepted a second owning logic block")
    equal(query(db, "SELECT kind, member_id, logic_block_id FROM logic_block_members "
                    "ORDER BY kind, member_id"), rows,
          "rejected duplicate-owner probes roll back cleanly")


def test_schema_and_ids(executable):
    """Schema version, single-owner index, id non-reuse via API and SQLite."""
    with tempfile.TemporaryDirectory(prefix="live-schematic-logic-schema-") as directory:
        cwd = Path(directory).resolve()
        top, leaf, manifest = write_project(cwd)
        db = cwd / "logic.db"
        baseline = source_state([top, leaf, manifest])
        with service(executable, cwd, manifest, db) as port:
            warm(port, "top")
            _, _, blocks = graph_names(port, "top")
            assign = sole_block(blocks, "assign", "top")
            auto_block = next(row for row in block_list(port, "top")
                              if row["name"] == AUTO_BLOCK)
            delete_block(port, "top", auto_block["id"])
            equal(block_list(port, "top"), [],
                  "the automatic block is deleted before the schema fixture")
            parent = create_block(port, "top", {
                "name": "parent", "members": [{"kind": "instance", "name": "g[0].u"}]})
            child = create_block(port, "top", {
                "name": "child", "parent": parent["id"],
                "members": [{"kind": "instance", "name": "g[0].u"}]})
            block_owner = create_block(port, "top", {
                "name": "block_owner", "members": [{"kind": "block", "name": assign}]})
            # All three member kinds now exist in the table; the logic_block
            # kind is the parent->child edge.
            check_schema(db)
            equal(stored_members(db, "top"), {
                "parent": Counter({("logic_block", "child"): 1}),
                "child": Counter({("instance", "g[0].u"): 1}),
                "block_owner": Counter({("block", assign): 1}),
            }, "the schema fixture stores all three member kinds")

            # Deleting through the API must not recycle the highest id.
            temp_api = create_block(port, "top", {"name": "temp_api"})
            delete_block(port, "top", temp_api["id"])
            require("temp_api" not in block_map(port, "top"),
                    "API-deleted block must disappear")
            after_api = create_block(port, "top", {"name": "after_api"})
            require(after_api["id"] != temp_api["id"],
                    f"a deleted logic-block id was reused: {temp_api['id']}")

            # Deleting directly in SQLite must not recycle the highest id either.
            temp_sql = create_block(port, "top", {"name": "temp_sql"})
            with closing(sqlite3.connect(db)) as conn, conn:
                conn.execute("DELETE FROM logic_blocks WHERE id = ?", (temp_sql["id"],))
            equal(query(db, "SELECT COUNT(*) FROM logic_blocks WHERE id = ?",
                        (temp_sql["id"],)), [(0,)], "SQL deletion removes the block row")
            after_sql = create_block(port, "top", {"name": "after_sql"})
            require(after_sql["id"] != temp_sql["id"],
                    f"a SQL-deleted logic-block id was reused: {temp_sql['id']}")
            equal(orphan_counts(db), ZERO_ORPHANS, "id probes leave no orphans")
            assert_member_integrity(db, "after id-reuse probes")
            equal(get(port, GRAPH + "top")["logic_blocks"], block_list(port, "top"),
                  "module graph logic_blocks after the id probes")
        check_sources_unchanged(baseline, "schema and id probes")
        require(db.is_file(), "schema and id probes did not create the database")


def check_variant_blocks(port, db):
    equal(block_list(port, "leaf"), [], "initial default variant blocks")
    default_block = create_block(port, "leaf", {"name": "dp"})
    narrow_block = create_block(port, "leaf", {"name": "dp"}, {"W": "4"})
    require(default_block["id"] != narrow_block["id"],
            "the same block name in two variants must not share a row")
    narrow_ctl = create_block(port, "leaf", {"name": "ctl"}, {"W": "4"})

    default_rows = block_list(port, "leaf")
    narrow_rows = block_list(port, "leaf", {"W": "4"})
    equal([row["id"] for row in default_rows], [default_block["id"]],
          "default variant block id")
    equal(sorted((row["name"], row["id"]) for row in narrow_rows),
          sorted([("ctl", narrow_ctl["id"]), ("dp", narrow_block["id"])]),
          "W=4 variant block ids")
    equal([row["name"] for row in default_rows], ["dp"], "default variant block name")
    equal(sorted(row["name"] for row in narrow_rows), ["ctl", "dp"],
          "W=4 variant block names")

    # A block created in one variant is invisible in the other.
    equal({row["name"] for row in block_list(port, "leaf")}, {"dp"},
          "default variant must not see the W=4 block")
    equal({row["name"] for row in block_list(port, "leaf", {"W": "4"})}, {"dp", "ctl"},
          "W=4 variant blocks")
    equal(get(port, GRAPH + "leaf")["logic_blocks"], default_rows,
          "default module graph logic_blocks")
    equal(get(port, GRAPH + "leaf?W=4")["logic_blocks"], narrow_rows,
          "W=4 module graph logic_blocks")

    # Members resolve inside their own variant only.
    _, _, leaf_blocks = graph_names(port, "leaf")
    leaf_assign = sole_block(leaf_blocks, "assign", "leaf")
    _, _, narrow_leaf_blocks = graph_names(port, "leaf?W=4")
    narrow_leaf_assign = sole_block(narrow_leaf_blocks, "assign", "leaf W=4")
    put_members(port, "leaf", default_block["id"],
                [{"kind": "block", "name": leaf_assign}])
    equal(member_counter(block_map(port, "leaf")["dp"]),
          Counter({("block", leaf_assign): 1}), "default variant owns its functional block")
    equal(member_counter(block_map(port, "leaf", {"W": "4"})["dp"]), Counter(),
          "the W=4 variant does not see the default members")
    put_members(port, "leaf", narrow_block["id"],
                [{"kind": "block", "name": narrow_leaf_assign}], {"W": "4"})
    equal(member_counter(block_map(port, "leaf", {"W": "4"})["dp"]),
          Counter({("block", narrow_leaf_assign): 1}),
          "the W=4 variant owns its own member")
    equal(member_counter(block_map(port, "leaf")["dp"]),
          Counter({("block", leaf_assign): 1}),
          "the default variant's member survives the W=4 edit")
    equal(query(db, """
        SELECT m.parameters, COUNT(*) FROM logic_block_members k
        JOIN logic_blocks b ON b.id = k.logic_block_id
        JOIN modules m ON m.id = b.module_id
        WHERE m.name = 'leaf' GROUP BY m.parameters ORDER BY m.parameters
    """), [('{"W":"4"}', 1), ('{"W":"8"}', 1)],
          "each variant stores its own member row")

    # A third published variant (W=1, from the generate loop) stays empty.
    equal(block_list(port, "leaf", {"W": "1"}), [],
          "W=1 variant has its own empty block set")
    expect_error(port, db, "GET", logic_url("leaf", {"Z": "1"}), None, 400,
                 "unknown parameter name on a variant list")
    expect_error(port, db, "GET", logic_url("leaf", {"W": "16"}), None, 404,
                 "uninstantiated variant list")
    expect_error(port, db, "POST", logic_url("leaf", {"W": "16"}), {"name": "x"}, 404,
                 "creation on an uninstantiated variant")
    expect_error(port, db, "POST", logic_url("leaf", {"Z": "1"}), {"name": "x"}, 400,
                 "creation with an unknown parameter name")
    expect_error(port, db, "POST", logic_url("leaf"),
                 {"name": "bad_parent", "parent": narrow_block["id"]}, 400,
                 "parent from another variant")
    expect_error(port, db, "PATCH", block_url("leaf", default_block["id"]),
                 {"parent": narrow_block["id"]}, 400,
                 "PATCH parent from another variant")
    expect_error(port, db, "PATCH",
                 block_url("leaf", default_block["id"], {"W": "16"}), {"name": "x"}, 404,
                 "PATCH on an uninstantiated variant")
    expect_error(port, db, "PUT",
                 members_url("leaf", default_block["id"], {"W": "16"}), {"members": []},
                 404, "PUT on an uninstantiated variant")
    expect_error(port, db, "DELETE",
                 block_url("leaf", default_block["id"], {"W": "16"}), None, 404,
                 "DELETE on an uninstantiated variant")
    return {
        "default": default_block["id"],
        "narrow": {"ctl": narrow_ctl["id"], "dp": narrow_block["id"]},
    }


def test_variants(executable):
    with tempfile.TemporaryDirectory(prefix="live-schematic-logic-variants-") as directory:
        cwd = Path(directory).resolve()
        top, leaf, manifest = write_project(cwd)
        db = cwd / "logic.db"
        untouched = source_state([leaf, manifest])
        with service(executable, cwd, manifest, db) as port:
            warm(port, "top")
            ids = check_variant_blocks(port, db)
            equal(stored_block_ids(db, "leaf"), {"dp": ids["default"]},
                  "default leaf variant block id")
            equal(stored_block_ids(db, "leaf", '{"W":"4"}'),
                  {"ctl": ids["narrow"]["ctl"], "dp": ids["narrow"]["dp"]},
                  "W=4 leaf variant block ids")
        # Deleting the W=4 instance changes top's graph.  An incremental publish
        # never prunes a variant it no longer reaches (decision 12), so the W=4
        # variant keeps both its row, its ids and its logic blocks.  The only way
        # to republish is a restart, so the edit and the restart are one step.
        advance_mtime(top, TOP_WITHOUT_NARROW)

        def retired(port):
            warm(port, "top")
            # The variant is still published, and still owns its two blocks with
            # the ids it had before the restart.
            equal(stored_block_ids(db, "leaf", '{"W":"4"}'),
                  {"ctl": ids["narrow"]["ctl"], "dp": ids["narrow"]["dp"]},
                  "the retired variant's block ids survive the republish")
            equal(stored_block_ids(db, "leaf"), {"dp": ids["default"]},
                  "the default variant's block id survives the republish")
            equal(query(db, """
                SELECT COUNT(*) FROM logic_blocks b JOIN modules m ON m.id = b.module_id
                WHERE m.name = 'leaf' AND m.parameters = '{"W":"4"}'
            """), [(2,)], "the retired variant keeps its logic blocks")
            equal(query(db, "SELECT COUNT(*) FROM modules WHERE name = 'leaf' "
                            "AND parameters = '{\"W\":\"4\"}'"), [(1,)],
                  "the retired variant keeps its module row")
            # top.sv precedes leaf.sv, so its edit retires W=4: every route 404s.
            # The first read re-analyses (rewriting reached rows) and is asserted
            # bare; the later ones write nothing.
            equal(get(port, GRAPH + "leaf")["parameters"], {"W": "8"},
                  "the restarted project still serves the default leaf")
            default_rows = block_list(port, "leaf")
            equal([(row["name"], row["id"]) for row in default_rows],
                  [("dp", ids["default"])], "the default variant block is unchanged")
            equal(member_counter(default_rows[0]),
                  Counter({("block", sole_block(graph_names(port, "leaf")[2],
                                                "assign", "leaf")): 1}),
                  "the default variant keeps its member after the restart")
            equal(get(port, GRAPH + "leaf")["logic_blocks"], default_rows,
                  "default graph logic_blocks after the restart")
            status, body = request(port, "GET", GRAPH + "leaf?W=4", expected_status=404)
            require(isinstance(body.get("error"), str)
                    and "module variant not found" in body["error"],
                    f"the retired W=4 graph route must say why, got {body!r}")
            for route, kind in ((GRAPH + "leaf?W=4", "graph"),
                                (logic_url("leaf", {"W": "4"}), "logic-blocks"),
                                (GRAPH + "leaf/layout?W=4", "layout")):
                body = expect_error(port, db, "GET", route, None, 404,
                                    f"the retired W=4 {kind} route")
                require("module variant not found" in body["error"],
                        f"the retired W=4 {kind} route must say why, got {body['error']!r}")
            equal(block_list(port, "leaf", {"W": "1"}), [],
                  "the W=1 variant keeps no blocks")
            # Only top's graph changed: it no longer instantiates the W=4 leaf.
            equal(graph_names(port, "top")[1], {"g[0].u", "g[1].u", "u_wide"},
                  "top's instances after the deletion")
            equal(orphan_counts(db), ZERO_ORPHANS, "the variant restart leaves no orphans")
            assert_member_integrity(db, "after the variant restart")

        restart(executable, cwd, manifest, db, retired)
        # The API never rewrites RTL: only the fixture edit above changed a file.
        equal(source_state([leaf, manifest]), untouched,
              "variants never rewrite leaf.sv or the v list")
        equal(top.read_text(encoding="utf-8"), TOP_WITHOUT_NARROW,
              "the reparse never rewrites the edited top.sv")
        require(db.is_file(), "variant logic-block calls did not create the database")


def block_state(port, module, db=None):
    """Return complete name-keyed state, including the stable block ids."""
    rows = block_list(port, module)
    by_id = {row["id"]: row["name"] for row in rows}
    state = {}
    for row in rows:
        parent = None
        if row["parent_id"] is not None:
            require(row["parent_id"] in by_id,
                    f"{row['name']} parent id {row['parent_id']} is not a published block")
            parent = by_id[row["parent_id"]]
        state[row["name"]] = {
            "id": row["id"],
            "parent_id": row["parent_id"],
            "parent": parent,
            "members": sorted((member["kind"], member["name"]) for member in row["members"]),
        }
        # The derived parent must agree with the only stored nesting source.
        if db is not None:
            equal(stored_parent(db, row["id"]), parent,
                  f"{row['name']} member-table parent matches the response")
    if db is not None:
        # Every logic_block member row is the parent-side half of one child link.
        module_id = default_module_id(db, module)
        observed = {}
        for owner, child_id in query(db, """
            SELECT b.name, m.member_id FROM logic_block_members m
            JOIN logic_blocks b ON b.id = m.logic_block_id
            WHERE m.kind = 'logic_block' AND b.module_id = ?
        """, (module_id,)):
            require(child_id in by_id, f"{owner} names an unpublished logic block member")
            observed.setdefault(by_id[child_id], []).append(owner)
        derived = {name: [row["parent"]] for name, row in state.items()
                   if row["parent"] is not None}
        equal(observed, derived, "member rows and derived parents agree")
    return state


def check_reparse_setup(port, assign, instances):
    # datapath starts at top level and absorbs the unowned members; alu is then
    # created under it with a member that currently belongs to datapath.
    datapath = create_block(port, "top", {
        "name": "datapath",
        "members": [{"kind": "instance", "name": "g[0].u"},
                    {"kind": "instance", "name": "g[1].u"},
                    {"kind": "block", "name": assign},
                    {"kind": "instance", "name": "u_narrow"}],
    })
    control = create_block(port, "top", {
        "name": "control",
        "members": [{"kind": "instance", "name": "u_wide"}]})
    alu = create_block(port, "top", {
        "name": "alu", "parent": datapath["id"],
        "members": [{"kind": "instance", "name": "u_narrow"}]})
    return {"datapath": datapath, "control": control, "alu": alu,
            "assign": assign, "instances": instances}


def test_restart(executable):
    """Restart and mtime reparses preserve logic blocks, ids and bindings."""
    with tempfile.TemporaryDirectory(prefix="live-schematic-logic-restart-") as directory:
        cwd = Path(directory).resolve()
        top, leaf, manifest = write_project(cwd)
        db = cwd / "logic.db"
        untouched = source_state([leaf, manifest])
        with service(executable, cwd, manifest, db) as port:
            warm(port, "top")
            _, instances, blocks = graph_names(port, "top")
            assign = sole_block(blocks, "assign", "top")
            auto_block = next(row for row in block_list(port, "top")
                              if row["name"] == AUTO_BLOCK)
            delete_block(port, "top", auto_block["id"])
            equal(block_list(port, "top"), [],
                  "the automatic block is deleted before the restart fixture")
            for name in ("g[0].u", "g[1].u", "u_wide", "u_narrow"):
                require(name in instances, f"fixture instance {name!r} must be published")
            setup = check_reparse_setup(port, assign, instances)
            before = block_state(port, "top", db)
            equal(set(before), {"datapath", "control", "alu"},
                  "the restart fixture creates three logic blocks")
            equal(before["datapath"]["id"], setup["datapath"]["id"],
                  "datapath id")
            require(before["datapath"]["parent_id"] is None, "datapath is top level")
            equal(before["datapath"]["members"],
                  sorted([("instance", "g[0].u"), ("instance", "g[1].u"),
                          ("block", assign), ("logic_block", "alu")]),
                  "initial datapath members")
            equal(before["control"]["members"], [("instance", "u_wide")],
                  "initial control members")
            equal(before["alu"], {
                "id": setup["alu"]["id"],
                "parent_id": setup["datapath"]["id"],
                "parent": "datapath",
                "members": [("instance", "u_narrow")],
            }, "initial alu state")
        committed = snapshot(db)

        # A restart over the unchanged disk preserves the rows and their ids.
        def unchanged(port):
            warm(port, "top")
            equal(block_state(port, "top", db), before,
                  "a restart preserves logic blocks and their ids")
            equal(orphan_counts(db), ZERO_ORPHANS, "the restart leaves no orphans")
            assert_member_integrity(db, "after an unchanged restart")

        restart(executable, cwd, manifest, db, unchanged)

        # A file edit that only shifts source ranges keeps them too: the top
        # variant is republished and the members rebind by name to the new rows.
        advance_mtime(top, TOP_SHIFTED)

        def shifted(port):
            warm(port, "top")
            equal(block_state(port, "top", db), before,
                  "a shifted restart preserves logic blocks and their ids")
            equal(stored_block_ids(db, "top"),
                  {name: row["id"] for name, row in before.items()},
                  "the shifted republish keeps every logic-block id")
            equal(orphan_counts(db), ZERO_ORPHANS, "the shifted restart leaves no orphans")
            assert_member_integrity(db, "after a shifted republish")

        restart(executable, cwd, manifest, db, shifted)
        equal(source_state([leaf, manifest]), untouched, "a restart never writes other sources")
        equal(top.read_text(encoding="utf-8"), TOP_SHIFTED,
              "a restart never rewrites the published source")
        require(snapshot(db) != committed, "the shifted restart republished the analysis")

        # Removing an attributed generate instance drops only that membership;
        # the surviving blocks keep their ids and all other memberships survive.
        advance_mtime(top, TOP_REDUCED)

        def reduced(port):
            warm(port, "top")
            _, instances, _ = graph_names(port, "top")
            require("g[1].u" not in instances, "the shrunk loop must retire g[1].u")
            after = block_state(port, "top", db)
            equal(set(after), {"datapath", "control", "alu"},
                  "logic blocks survive the retired instance")
            for name in ("datapath", "control", "alu"):
                equal(after[name]["id"], before[name]["id"],
                      f"{name} keeps its id after the retired instance")
            equal(after["datapath"]["parent_id"], before["datapath"]["parent_id"],
                  "datapath keeps its parent")
            equal(after["datapath"]["members"],
                  sorted([("instance", "g[0].u"), ("block", assign),
                          ("logic_block", "alu")]),
                  "the retired generate member is removed from the attribution")
            equal(after["control"], {
                "id": before["control"]["id"], "parent_id": None, "parent": None,
                "members": [("instance", "u_wide")],
            }, "unrelated memberships survive the restart")
            equal(after["alu"], {
                "id": before["alu"]["id"], "parent_id": before["datapath"]["id"],
                "parent": "datapath", "members": [("instance", "u_narrow")],
            }, "the child relationship and its member survive the restart")
            equal(orphan_counts(db), ZERO_ORPHANS, "the restart leaves no orphans")
            assert_member_integrity(db, "after the retired instance")
            return after

        state = {}
        with service(executable, cwd, manifest, db) as port:
            state = reduced(port)

        # A failed parse answers 422, preserves the snapshot, the blocks and ids.
        failed = TOP_REDUCED.replace("endmodule\n", "", 1)
        require(failed != TOP_REDUCED, "the failing fixture must drop endmodule")
        advance_mtime(top, failed)
        with service(executable, cwd, manifest, db) as port:
            baseline = snapshot(db)
            expect_query_error(port, db, GRAPH + "top", 422,
                               "invalid RTL in the request's elaboration")
            equal(snapshot(db), baseline,
                  "a failed elaboration preserves the database snapshot")
            equal(stored_block_ids(db, "top"),
                  {name: row["id"] for name, row in state.items()},
                  "a failed elaboration keeps every logic-block id")
            equal(orphan_counts(db), ZERO_ORPHANS,
                  "a failed elaboration leaves no orphans")
            assert_member_integrity(db, "after a failed elaboration")
        advance_mtime(top, TOP_REDUCED)

        # A failed write inside the publish transaction also rolls back; the
        # blocks and ids it would have rewritten are still the committed ones.
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute("""
                CREATE TRIGGER fail_logic_publish BEFORE INSERT ON nets
                BEGIN
                    SELECT RAISE(ABORT, 'fixture logic-block write failure');
                END
            """)
        try:
            with service(executable, cwd, manifest, db) as port:
                blocked = snapshot(db)
                body = expect_query_error(port, db, GRAPH + "top", 500,
                                          "failing logic-block publish")
                equal(body["error"], "query failed",
                      "the 500 body is the server's fixed fallback")
                equal(snapshot(db), blocked,
                      "a failed publish preserves the database snapshot")
                # The logic-block endpoint calls ensure_published, which would
                # retry the failing publish while the trigger is installed; read
                # the committed rows directly to prove the ids survived.
                equal(stored_block_ids(db, "top"),
                      {name: row["id"] for name, row in state.items()},
                      "a failed publish keeps the logic blocks and their ids")
                equal(orphan_counts(db), ZERO_ORPHANS,
                      "a failed publish leaves no orphans")
                assert_member_integrity(db, "after a failed publish")
        finally:
            with closing(sqlite3.connect(db)) as conn, conn:
                conn.execute("DROP TRIGGER fail_logic_publish")

        with service(executable, cwd, manifest, db) as port:
            warm(port, "top")
            equal(block_state(port, "top", db), state,
                  "recovery after the failed publish keeps the ids")
            equal(orphan_counts(db), ZERO_ORPHANS, "recovery leaves no orphans")
            assert_member_integrity(db, "after publish recovery")
            # Capture an id to delete before a restart: the next creation must
            # not recycle it.
            doomed = create_block(port, "top", {"name": "doomed_id"})
            delete_block(port, "top", doomed["id"])
            deleted_id = doomed["id"]
        with service(executable, cwd, manifest, db) as port:
            warm(port, "top")
            fresh = create_block(port, "top", {"name": "fresh_id"})
            require(fresh["id"] != deleted_id,
                    f"a deleted logic-block id was reused across restart: {deleted_id}")
        equal(source_state([leaf, manifest]), untouched,
              "the restart sequence never writes the untouched sources")
        equal(top.read_text(encoding="utf-8"), TOP_REDUCED,
              "the restart sequence never rewrites the published source")
        require(db.is_file(), "the restart sequence did not create the database")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--executable", required=True, type=Path)
    executable = parser.parse_args().executable.resolve()
    test_api(executable)
    test_patch_and_delete(executable)
    test_schema_and_ids(executable)
    test_variants(executable)
    test_restart(executable)
    print("backend logic-block acceptance tests passed")


if __name__ == "__main__":
    main()
