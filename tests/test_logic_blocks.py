#!/usr/bin/env python3
"""Exercise logic-block ownership: REST-defined, SQLite-authoritative, RTL read-only.

A logic block and its membership are created, renamed, re-parented, and deleted
only through the REST API; SQLite is the authority and reparse rebinds the
blocks by ``(module name, parameter mapping)``.  Nesting is stored exactly once,
as ``logic_block_members`` rows with ``kind='logic_block'``; the REST response
derives ``parent_id`` from those rows and never reads a column for it.  Every
assertion compares the complete list, identifiers, parent links, member
multisets, HTTP status codes, and SQLite snapshots, so a partial implementation,
a lost layout, an orphaned member, a second source of nesting truth, or an
accidental RTL write fails the test.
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

from test_reparse import advance_mtime, file_body, post
from test_signal_analysis import expect_version
from test_startup_query import equal, expect_startup_failure, get, named, require, service, snapshot


FIXTURES = Path(__file__).resolve().parent / "fixtures"
GRAPH = "/api/modules/"
BLOCKS = "/logic-blocks"
FILE_REPARSE = "/api/reparse/file"
FULL_REPARSE = "/api/reparse"
INSTANCE_LAYOUT = {"x": 17, "y": 29}
NET_LAYOUT = {"points": [[1, 2], [3, 4]]}
BLOCK_FIELDS = {"id", "name", "parent_id", "layout", "members"}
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


def block_url(module, block_id):
    return f"{GRAPH}{module}{BLOCKS}/{block_id}"


def members_url(module, block_id):
    return block_url(module, block_id) + "/members"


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
        require(row["layout"] is None or isinstance(row["layout"], dict),
                f"{module} logic block layout must be null or an object: {row!r}")
        require(isinstance(row["members"], list), f"{module} logic block members must be an array")
        for member in row["members"]:
            require(isinstance(member, dict), f"{module} member must be an object: {member!r}")
            equal(set(member), {"kind", "name"}, f"{module} member fields")
            require(member["kind"] in MEMBER_KINDS,
                    f"{module} unknown member kind {member['kind']!r}")
            require(isinstance(member["name"], str) and member["name"],
                    f"{module} member name must be a nonempty string")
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


def put_members(port, module, block_id, members):
    status, data = request(port, "PUT", members_url(module, block_id),
                           {"members": members}, expected_status=200)
    equal(data, {"status": "ok"}, f"PUT members for {module} block {block_id}")
    return data


def check_initial(port, db):
    equal(block_list(port, "top"), [], "initial top logic blocks")
    equal(block_list(port, "leaf"), [], "initial leaf logic blocks")
    graph = get(port, GRAPH + "top")
    require("logic_blocks" in graph, "module graph is missing the logic_blocks field")
    equal(graph["logic_blocks"], [], "initial module graph logic_blocks")
    expect_error(port, db, "GET", logic_url("absent"), None, 404,
                 "logic-block list of an unknown module")


def check_create(port, db):
    status, datapath = request(port, "POST", logic_url("top"), {"name": "datapath"},
                               expected_status=201)
    equal(set(datapath), {"id", "name"}, "created logic-block response fields")
    equal(datapath["name"], "datapath", "created logic-block name")
    status, control = request(port, "POST", logic_url("top"), {"name": "control"},
                              expected_status=201)
    status, alu = request(port, "POST", logic_url("top"),
                          {"name": "alu", "parent": datapath["id"], "layout": {"x": 3, "y": 4}},
                          expected_status=201)
    equal({datapath["name"], control["name"], alu["name"]},
          {"datapath", "control", "alu"}, "created logic-block names")
    require(datapath["id"] < control["id"] < alu["id"],
            "logic-block ids must increase with each creation")

    # UNIQUE(module_id, name) is per module, not global.
    status, leaf_datapath = request(port, "POST", logic_url("leaf"), {"name": "datapath"},
                                    expected_status=201)
    require(leaf_datapath["id"] != datapath["id"], "a second module owns a distinct block id")

    rows = block_list(port, "top")
    equal([row["name"] for row in rows], ["datapath", "control", "alu"], "top block names")
    equal([row["id"] for row in rows], [datapath["id"], control["id"], alu["id"]],
          "top block ids")
    equal([row["parent_id"] for row in rows], [None, None, datapath["id"]],
          "top block parent links")
    equal([row["layout"] for row in rows], [None, None, {"x": 3, "y": 4}],
          "top block layouts")
    # Nesting lives only in the member table: POST parent must publish the child
    # in the parent's members immediately, not just derive parent_id.
    equal([row["members"] for row in rows],
          [[{"kind": "logic_block", "name": "alu"}], [], []], "top block members")
    equal(member_counter(rows[2]), Counter(), "a newly created block starts with no members")
    equal(get(port, GRAPH + "top")["logic_blocks"], rows, "module graph logic_blocks")

    module = default_module_id(db, "top")
    stored = query(db, "SELECT id,module_id,name,layout_json FROM logic_blocks "
                       "WHERE module_id = ? ORDER BY id", (module,))
    equal([(row[0], row[1], row[2]) for row in stored],
          [(datapath["id"], module, "datapath"),
           (control["id"], module, "control"),
           (alu["id"], module, "alu")], "stored top logic blocks")
    equal([None if row[3] is None else json.loads(row[3]) for row in stored],
          [None, None, {"x": 3, "y": 4}], "stored top block layouts")
    equal(stored_parents(db, module), {"alu": "datapath"},
          "the member table is the only stored nesting authority")
    equal(query(db, "SELECT COUNT(*) FROM logic_blocks WHERE name = 'datapath'"), [(2,)],
          "the same name is allowed in two modules")
    equal(block_map(port, "leaf")["datapath"]["layout"], None,
          "the second module's block has its own layout")

    # PATCH parent null must clear the derived parent_id *and* delete the member
    # row.  The link is seeded through PUT first so this probe does not depend on
    # the POST behaviour above: an implementation that keeps a second nesting
    # store still lists the detached child here.
    put_members(port, "top", datapath["id"], [{"kind": "logic_block", "name": "alu"}])
    equal(member_counter(block_map(port, "top")["datapath"]),
          Counter({("logic_block", "alu"): 1}), "seeded parent lists the child")
    request(port, "PATCH", block_url("top", alu["id"]), {"parent": None},
            expected_status=200)
    detached = block_map(port, "top")
    require(detached["alu"]["parent_id"] is None,
            f"null parent must clear the derived parent, got {detached['alu']['parent_id']!r}")
    equal(member_counter(detached["datapath"]), Counter(),
          "null parent must remove the child from the old parent's members")
    equal(stored_parents(db, module), {}, "detached child has no stored parent row")

    # Moving the child to another parent must add and remove members symmetrically.
    put_members(port, "top", datapath["id"], [{"kind": "logic_block", "name": "alu"}])
    request(port, "PATCH", block_url("top", alu["id"]), {"parent": control["id"]},
            expected_status=200)
    moved = block_map(port, "top")
    equal(moved["alu"]["parent_id"], control["id"], "moved child derived parent")
    equal(member_counter(moved["datapath"]), Counter(),
          "old parent must lose the moved child")
    equal(member_counter(moved["control"]),
          Counter({("logic_block", "alu"): 1}), "new parent must gain the moved child")
    equal(stored_parents(db, module), {"alu": "control"},
          "the stored parent row follows the move")

    # Restore the initial shape for the membership tests that follow.
    request(port, "PATCH", block_url("top", alu["id"]), {"parent": datapath["id"]},
            expected_status=200)
    restored = block_map(port, "top")
    equal(restored["alu"]["parent_id"], datapath["id"], "restored child derived parent")
    equal(member_counter(restored["datapath"]),
          Counter({("logic_block", "alu"): 1}), "restored parent regains the child")
    equal(member_counter(restored["control"]), Counter(),
          "restored parent's previous owner loses the child")
    equal(stored_parents(db, module), {"alu": "datapath"}, "restored stored parent row")
    return datapath, control, alu, leaf_datapath


def check_members(port, db, datapath, control, alu):
    _, instances, blocks = graph_names(port, "top")
    assign = sole_block(blocks, "assign", "top")
    for name in ("g[0].u", "g[1].u"):
        require(name in instances, f"fixture instance {name!r} must be published")

    put_members(port, "top", datapath["id"],
                [{"kind": "instance", "name": "g[0].u"},
                 {"kind": "block", "name": assign}])
    put_members(port, "top", alu["id"], [{"kind": "instance", "name": "g[1].u"}])
    put_members(port, "top", control["id"], [{"kind": "instance", "name": "u_wide"}])
    # A PUT replaces the list, so dropping the child entry detaches the child:
    # the previous parent must not keep listing it.
    before_adopt = block_map(port, "top")
    require(before_adopt["alu"]["parent_id"] is None,
            "a child removed from the parent's members must become top-level "
            f"(got {before_adopt['alu']['parent_id']!r})")
    equal(member_counter(before_adopt["datapath"]),
          Counter({("instance", "g[0].u"): 1, ("block", assign): 1}),
          "datapath members without the child")
    equal(stored_parent(db, alu["id"]), None,
          "dropping the logic_block member removes the stored parent row")
    # Re-adding the logic_block entry is what re-creates the parent/child relation.
    put_members(port, "top", datapath["id"],
                [{"kind": "instance", "name": "g[0].u"},
                 {"kind": "block", "name": assign},
                 {"kind": "logic_block", "name": "alu"}])

    expected = {
        "datapath": Counter({("instance", "g[0].u"): 1, ("block", assign): 1,
                             ("logic_block", "alu"): 1}),
        "control": Counter({("instance", "u_wide"): 1}),
        "alu": Counter({("instance", "g[1].u"): 1}),
    }
    blocks_now = block_map(port, "top")
    equal(set(blocks_now), set(expected), "logic-block names after the member updates")
    for name, counter in expected.items():
        equal(member_counter(blocks_now[name]), counter, f"{name} members after updates")
        for kind, member in counter:
            if kind == "instance":
                require(member in instances, f"{name} member {member!r} is a published instance")
            elif kind == "block":
                require(member in blocks, f"{name} member {member!r} is a published block")
    equal(blocks_now["alu"]["parent_id"], datapath["id"],
          "the logic_block member entry defines the child's parent")
    equal(stored_members(db, "top"), expected, "stored member attribution")
    equal(stored_parents(db, default_module_id(db, "top")), {"alu": "datapath"},
          "stored nesting matches the member list")
    equal(orphan_counts(db), ZERO_ORPHANS, "member attribution has no orphans")
    return {"assign": assign, "instances": instances}


def check_errors(port, db, datapath, control, alu, leaf_datapath, names):
    _, _, leaf_blocks = graph_names(port, "leaf")
    leaf_assign = sole_block(leaf_blocks, "assign", "leaf")

    def fail(method, path, body, status, label):
        expect_error(port, db, method, path, body, status, label)

    # Creation failures.
    fail("POST", logic_url("top"), {"name": "datapath"}, 409, "duplicate block name")
    fail("POST", logic_url("top"), {"name": "orphan", "parent": 999999}, 400,
         "missing parent id")
    fail("POST", logic_url("top"), {"name": "orphan", "parent": leaf_datapath["id"]}, 400,
         "parent from another module")
    fail("POST", logic_url("top"), "{", 400, "malformed creation body")
    fail("POST", logic_url("top"), "[]", 400, "array creation body")
    fail("POST", logic_url("top"), {}, 400, "creation body without a name")
    fail("POST", logic_url("top"), {"name": 12}, 400, "non-string creation name")
    fail("POST", logic_url("absent"), {"name": "x"}, 404, "creation under an unknown module")

    # Update failures.
    fail("PATCH", block_url("top", 999999), {"name": "x"}, 404, "update of an unknown block")
    fail("PATCH", block_url("top", 999999), {"layout": {"x": 1}}, 404,
         "layout update of an unknown block")
    fail("PATCH", block_url("top", control["id"]), {"name": "datapath"}, 409,
         "rename onto a sibling name")
    fail("PATCH", block_url("top", control["id"]), {"parent": 999999}, 400,
         "update to a missing parent id")
    fail("PATCH", block_url("top", alu["id"]), {"parent": alu["id"]}, 400,
         "self parent")
    fail("PATCH", block_url("top", datapath["id"]), {"parent": alu["id"]}, 400,
         "parent cycle")
    fail("PATCH", block_url("top", control["id"]), "{", 400, "malformed update body")
    fail("PATCH", block_url("absent", 1), {"name": "x"}, 404, "update under an unknown module")

    # Membership failures.
    fail("PUT", members_url("top", 999999), {"members": []}, 404,
         "members of an unknown block")
    fail("PUT", members_url("top", alu["id"]), {"members": [{"kind": "net", "name": "mid"}]}, 400,
         "unknown member kind")
    fail("PUT", members_url("top", alu["id"]), {"members": [{"kind": "instance", "name": "missing"}]},
         400, "unknown member name")
    fail("PUT", members_url("top", alu["id"]),
         {"members": [{"kind": "instance", "name": "u_wide"},
                      {"kind": "instance", "name": "u_wide"}]}, 400, "duplicate member")
    fail("PUT", members_url("top", alu["id"]),
         {"members": [{"kind": "logic_block", "name": "alu"}]}, 400, "self member")
    fail("PUT", members_url("top", alu["id"]),
         {"members": [{"kind": "logic_block", "name": "datapath"}]}, 400, "ancestor member")
    # Member names resolve inside the edited block's own module variant; a name
    # that only exists elsewhere (or nowhere) is an unknown member, not a link.
    fail("PUT", members_url("top", alu["id"]),
         {"members": [{"kind": "logic_block", "name": "no_such_block"}]}, 400,
         "unknown logic block member")
    fail("PUT", members_url("top", alu["id"]),
         {"members": [{"kind": "block", "name": leaf_assign}]}, 400,
         "functional block from another module")
    fail("PUT", members_url("top", alu["id"]), "{", 400, "malformed membership body")
    fail("PUT", members_url("top", alu["id"]), {"members": "all"}, 400,
         "non-array membership body")
    fail("PUT", members_url("absent", 1), {"members": []}, 404,
         "members under an unknown module")

    # Deletion failures.
    fail("DELETE", block_url("top", 999999), None, 404, "deletion of an unknown block")
    fail("DELETE", block_url("absent", 1), None, 404, "deletion under an unknown module")

    # The committed attribution survives every rejected request.
    blocks_now = block_map(port, "top")
    equal(member_counter(blocks_now["datapath"]),
          Counter({("instance", "g[0].u"): 1, ("block", names["assign"]): 1,
                   ("logic_block", "alu"): 1}), "rejected requests keep datapath members")
    equal(member_counter(blocks_now["alu"]), Counter({("instance", "g[1].u"): 1}),
          "rejected requests keep alu members")
    equal(orphan_counts(db), ZERO_ORPHANS, "rejected requests leave no orphans")


def check_patch(port, db, datapath, control, alu, assign):
    status, data = request(port, "PATCH", block_url("top", control["id"]),
                           {"name": "control_renamed"}, expected_status=200)
    equal(data, {"status": "ok"}, "rename response")
    blocks = block_map(port, "top")
    equal(set(blocks), {"datapath", "control_renamed", "alu"}, "block names after rename")
    equal(blocks["control_renamed"]["id"], control["id"], "rename keeps the block id")
    equal(query(db, "SELECT name FROM logic_blocks WHERE id = ?", (control["id"],)),
          [("control_renamed",)], "stored name after rename")

    # A child block can move under a sibling and back to the top level; the
    # member table is what carries the relation in both directions.
    request(port, "PATCH", block_url("top", control["id"]),
            {"parent": datapath["id"]}, expected_status=200)
    blocks = block_map(port, "top")
    equal(blocks["control_renamed"]["parent_id"], datapath["id"], "moved block parent")
    equal(member_counter(blocks["datapath"]),
          Counter({("instance", "g[0].u"): 1, ("block", assign): 1,
                   ("logic_block", "alu"): 1, ("logic_block", "control_renamed"): 1}),
          "new parent lists the moved child")
    equal(stored_parent(db, control["id"]), "datapath", "stored parent after the move")
    request(port, "PATCH", block_url("top", control["id"]),
            {"parent": None}, expected_status=200)
    blocks = block_map(port, "top")
    require(blocks["control_renamed"]["parent_id"] is None, "null parent must clear the link")
    equal(member_counter(blocks["datapath"]),
          Counter({("instance", "g[0].u"): 1, ("block", assign): 1,
                   ("logic_block", "alu"): 1}),
          "null parent must drop the child from the previous parent's members")
    require(stored_parent(db, control["id"]) is None, "stored parent must be cleared")

    # Renaming a nested block updates the external member name of its owner.
    request(port, "PATCH", block_url("top", alu["id"]), {"name": "alu2"}, expected_status=200)
    blocks = block_map(port, "top")
    equal(set(blocks), {"datapath", "control_renamed", "alu2"}, "block names after nested rename")
    equal(member_counter(blocks["datapath"]),
          Counter({("instance", "g[0].u"): 1, ("block", assign): 1,
                   ("logic_block", "alu2"): 1}),
          "datapath members after the nested rename")

    # Layout can be set, replaced, and cleared through PATCH.
    request(port, "PATCH", block_url("top", alu["id"]),
            {"layout": {"w": 10, "h": 20}}, expected_status=200)
    equal(block_map(port, "top")["alu2"]["layout"], {"w": 10, "h": 20}, "stored layout object")
    equal(json.loads(query(db, "SELECT layout_json FROM logic_blocks WHERE id = ?",
                           (alu["id"],))[0][0]), {"w": 10, "h": 20}, "database layout object")
    request(port, "PATCH", block_url("top", alu["id"]), {"layout": {"w": 30}},
            expected_status=200)
    equal(block_map(port, "top")["alu2"]["layout"], {"w": 30}, "replaced layout object")
    request(port, "PATCH", block_url("top", alu["id"]), {"layout": None}, expected_status=200)
    require(block_map(port, "top")["alu2"]["layout"] is None, "null layout must clear the row")
    equal(query(db, "SELECT layout_json FROM logic_blocks WHERE id = ?", (alu["id"],)),
          [(None,)], "stored null layout")

    # The datapath layout survives all of the above and is still distinct.
    equal(block_map(port, "top")["datapath"]["layout"], None, "datapath layout stays empty")


def check_delete(port, db, datapath):
    status, parent = request(port, "POST", logic_url("top"),
                             {"name": "temp_parent", "layout": {"x": 9}}, expected_status=201)
    status, child = request(port, "POST", logic_url("top"),
                            {"name": "temp_child", "parent": parent["id"]},
                            expected_status=201)
    # The POST parent above already records the child; the PUT keeps instances
    # and re-states the child, which must not duplicate the relation.
    put_members(port, "top", parent["id"],
                [{"kind": "instance", "name": "u_narrow"},
                 {"kind": "logic_block", "name": "temp_child"}])
    put_members(port, "top", child["id"], [{"kind": "instance", "name": "u_wide"}])
    require(member_counter(block_map(port, "top")["temp_parent"])
            == Counter({("instance", "u_narrow"): 1, ("logic_block", "temp_child"): 1}),
            "temp_parent must list its child exactly once")
    status, keeper = request(port, "POST", logic_url("top"), {"name": "keeper"},
                             expected_status=201)
    status, doomed = request(port, "POST", logic_url("top"),
                             {"name": "doomed", "parent": parent["id"]}, expected_status=201)
    put_members(port, "top", keeper["id"], [{"kind": "logic_block", "name": "doomed"}])
    # The PUT moved doomed under keeper: a logic_block member entry is the
    # parent/child relation, and only one parent row may exist.
    moved = block_map(port, "top")
    equal(moved["doomed"]["parent_id"], keeper["id"],
          "a PUT logic_block member re-parents the child to the new owner")
    equal(member_counter(moved["temp_parent"]),
          Counter({("instance", "u_narrow"): 1, ("logic_block", "temp_child"): 1}),
          "the previous parent keeps only its remaining members")
    equal(stored_parent(db, doomed["id"]), "keeper",
          "the stored parent row follows the PUT re-parent")

    # Deleting a parent promotes its children and drops the parent's members.
    status, data = request(port, "DELETE", block_url("top", parent["id"]), None,
                           expected_status=200)
    equal(data, {"status": "ok"}, "deletion response")
    rows = block_map(port, "top")
    require("temp_parent" not in rows, "deleted block must disappear")
    require("temp_child" in rows, "child block must survive its parent")
    require(rows["temp_child"]["parent_id"] is None,
            f"child must move to the top level, got {rows['temp_child']['parent_id']!r}")
    require(rows["doomed"]["parent_id"] == keeper["id"],
            "a block re-parented by PUT must keep its new parent through the "
            f"deletion, got {rows['doomed']['parent_id']!r}")
    equal(member_counter(rows["temp_child"]), Counter({("instance", "u_wide"): 1}),
          "child members survive the parent deletion")
    # keeper owns doomed as a member; that relation is independent of the
    # deleted parent and must survive it.
    equal(member_counter(rows["keeper"]), Counter({("logic_block", "doomed"): 1}),
          "the new parent keeps the child through the parent deletion")
    equal(stored_parent(db, doomed["id"]), "keeper",
          "the stored parent survives the unrelated parent deletion")
    equal(dangling_logic_refs(db, parent["id"]), 0,
          "the deleted block keeps no member rows on either side")
    equal(orphan_counts(db), ZERO_ORPHANS, "parent deletion leaves no orphans")

    # A nested child is promoted to the deleted block's parent, not always to top.
    status, middle = request(port, "POST", logic_url("top"),
                             {"name": "middle", "parent": datapath["id"]},
                             expected_status=201)
    status, nested = request(port, "POST", logic_url("top"),
                             {"name": "nested", "parent": middle["id"]}, expected_status=201)
    # Keep the child in the member list so the deletion, not the PUT, promotes it.
    put_members(port, "top", middle["id"],
                [{"kind": "instance", "name": "u_narrow"},
                 {"kind": "logic_block", "name": "nested"}])
    # Every nesting row in the module, including the ones made earlier: alu2
    # (renamed from alu in check_patch) and doomed (re-parented by the PUT).
    equal(stored_parents(db, default_module_id(db, "top")),
          {"alu2": "datapath", "doomed": "keeper",
           "middle": "datapath", "nested": "middle"},
          "stored nesting before the nested deletion")
    status, data = request(port, "DELETE", block_url("top", middle["id"]), None,
                           expected_status=200)
    equal(data, {"status": "ok"}, "nested parent deletion response")
    rows = block_map(port, "top")
    require("middle" not in rows, "deleted nested parent must disappear")
    equal(rows["nested"]["parent_id"], datapath["id"],
          "grandchild is promoted to the deleted block's parent")
    equal(stored_parent(db, nested["id"]), "datapath", "stored promoted parent")
    _, _, top_blocks = graph_names(port, "top")
    equal(member_counter(rows["datapath"]),
          Counter({("instance", "g[0].u"): 1,
                   ("block", sole_block(top_blocks, "assign", "top")): 1,
                   ("logic_block", "alu2"): 1, ("logic_block", "nested"): 1}),
          "the deleted block's parent lists the promoted grandchild")
    equal(member_counter(rows["nested"]), Counter(), "promotion keeps no members")
    equal(dangling_logic_refs(db, middle["id"]), 0,
          "the deleted nested parent keeps no member rows")
    equal(orphan_counts(db), ZERO_ORPHANS, "nested deletion leaves no orphans")
    status, data = request(port, "DELETE", block_url("top", nested["id"]), None,
                           expected_status=200)

    # Deleting a block that is a member elsewhere removes the dangling reference.
    status, data = request(port, "DELETE", block_url("top", doomed["id"]), None,
                           expected_status=200)
    equal(data, {"status": "ok"}, "member block deletion response")
    rows = block_map(port, "top")
    equal(member_counter(rows["keeper"]), Counter(), "deleted member leaves no reference")
    equal(orphan_counts(db), ZERO_ORPHANS, "member deletion leaves no orphans")

    status, data = request(port, "DELETE", block_url("top", child["id"]), None,
                           expected_status=200)
    equal(data, {"status": "ok"}, "child deletion response")
    require("temp_child" not in block_map(port, "top"), "deleted child must disappear")
    equal(orphan_counts(db), ZERO_ORPHANS, "child deletion leaves no orphans")

    # Every remaining graph block has exactly one row and vice versa.
    rows = block_list(port, "top")
    module = default_module_id(db, "top")
    stored = query(db, "SELECT name FROM logic_blocks WHERE module_id = ? ORDER BY id", (module,))
    equal(set(name for name, in stored), {row["name"] for row in rows},
          "database rows match the published blocks")
    equal(len(stored), len(rows), "database row count matches the published blocks")

    # The ids accepted before the deletions still refer to deleted rows.
    expect_error(port, db, "DELETE", block_url("top", parent["id"]), None, 404,
                 "repeated deletion")


def check_schema(db):
    expect_version(db, 5)
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        tables = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'")}
        require({"logic_blocks", "logic_block_members"} <= tables,
                f"logic-block tables are missing: {sorted(tables)!r}")
        # Nesting is stored only in logic_block_members; the block row carries no
        # parent column at all.
        columns = {row[1]: row for row in conn.execute("PRAGMA table_info(logic_blocks)")}
        equal(set(columns), {"id", "module_id", "name", "layout_json"},
              "logic_blocks columns")
        require("parent_id" not in columns,
                f"logic_blocks must not store nesting in a column:{sorted(columns)!r}")
        equal(columns["layout_json"][3], 0, "logic_blocks.layout_json allows NULL")
        members = {row[1]: row for row in conn.execute("PRAGMA table_info(logic_block_members)")}
        missing = {"logic_block_id", "kind", "member_id"} - set(members)
        require(not missing, f"logic_block_members is missing columns {sorted(missing)}")
        # The partial unique index enforces at most one parent per logic block.
        by_name = {row[1]: row for row in conn.execute("PRAGMA index_list(logic_block_members)")}
        require("logic_block_parent" in by_name,
                "logic_block_members lacks the logic_block_parent index: "
                f"{sorted(by_name)!r}")
        index = by_name["logic_block_parent"]
        equal(tuple(row[2] for row in
                    conn.execute(f"PRAGMA index_info({index[1]})")), ("member_id",),
              "logic_block_parent index columns")
        require(index[2], "logic_block_parent must be a UNIQUE index")
        require(index[4], "logic_block_parent must be a partial index (WHERE kind)")
        # The index, not application code, must reject a second parent.  Pick a
        # child that currently has no parent row; the probe transaction is
        # always rolled back.
        free = [row[0] for row in conn.execute("""
            SELECT id FROM logic_blocks b WHERE NOT EXISTS (
                SELECT 1 FROM logic_block_members m
                WHERE m.kind = 'logic_block' AND m.member_id = b.id)
            ORDER BY id
        """)]
        owners = [row[0] for row in conn.execute("SELECT id FROM logic_blocks ORDER BY id")]
        require(len(free) >= 1 and len(owners) >= 3,
                "the single-parent probe needs a top-level block and two owners")
        child_id = free[0]
        owners = [owner for owner in owners if owner != child_id][:2]
        equal(len(owners), 2, "the single-parent probe needs two distinct owners")
        with closing(sqlite3.connect(db)) as writable:
            writable.execute("BEGIN IMMEDIATE")
            try:
                insert = ("INSERT INTO logic_block_members(logic_block_id,kind,member_id) "
                          "VALUES(?, 'logic_block', ?)")
                writable.execute(insert, (owners[0], child_id))
                duplicate_rejected = False
                try:
                    writable.execute(insert, (owners[1], child_id))
                except sqlite3.IntegrityError:
                    duplicate_rejected = True
                require(duplicate_rejected,
                        "a logic block may have at most one parent row")
            finally:
                writable.rollback()
        # UNIQUE(module_id, name) is part of the shared data model.
        unique = set()
        for index in conn.execute("PRAGMA index_list(logic_blocks)"):
            if index[2]:
                unique.add(tuple(row[2] for row in
                                 conn.execute(f"PRAGMA index_info({index[1]})")))
        require(("module_id", "name") in unique,
                f"logic_blocks lacks UNIQUE(module_id, name): {sorted(unique)!r}")
        equal(conn.execute("PRAGMA foreign_key_check").fetchall(), [],
              "logic-block tables have no dangling foreign keys")


def test_api(executable):
    with tempfile.TemporaryDirectory(prefix="live-schematic-logic-api-") as directory:
        cwd = Path(directory).resolve()
        top, leaf, manifest = write_project(cwd)
        db = cwd / "logic.db"
        baseline = source_state([top, leaf, manifest])
        with service(executable, cwd, manifest, db) as port:
            check_initial(port, db)
            datapath, control, alu, leaf_datapath = check_create(port, db)
            names = check_members(port, db, datapath, control, alu)
            check_errors(port, db, datapath, control, alu, leaf_datapath, names)
            check_patch(port, db, datapath, control, alu, names["assign"])
            check_delete(port, db, datapath)
            check_schema(db)
            # The graph payload agrees with the dedicated endpoint at the end.
            equal(get(port, GRAPH + "top")["logic_blocks"], block_list(port, "top"),
                  "module graph logic_blocks after all edits")
        check_sources_unchanged(baseline, "logic-block REST calls")
        require(db.is_file(), "logic-block REST calls did not create the database")


def check_variant_blocks(port, db):
    equal(block_list(port, "leaf"), [], "initial default variant blocks")
    status, default_block = request(port, "POST", logic_url("leaf"),
                                    {"name": "dp", "layout": {"x": 1}}, expected_status=201)
    status, narrow_block = request(port, "POST", logic_url("leaf", {"W": "4"}),
                                   {"name": "dp", "layout": {"x": 2}}, expected_status=201)
    require(default_block["id"] != narrow_block["id"],
            "the same block name in two variants must not share a row")

    default_rows = block_list(port, "leaf")
    narrow_rows = block_list(port, "leaf", {"W": "4"})
    equal([row["id"] for row in default_rows], [default_block["id"]],
          "default variant block id")
    equal([row["id"] for row in narrow_rows], [narrow_block["id"]],
          "W=4 variant block id")
    equal(default_rows[0]["layout"], {"x": 1}, "default variant layout")
    equal(narrow_rows[0]["layout"], {"x": 2}, "W=4 variant layout")

    # A block created in one variant is invisible in the other.
    status, narrow_control = request(port, "POST", logic_url("leaf", {"W": "4"}),
                                     {"name": "ctl"}, expected_status=201)
    equal({row["name"] for row in block_list(port, "leaf")}, {"dp"},
          "default variant must not see the W=4 block")
    equal({row["name"] for row in block_list(port, "leaf", {"W": "4"})}, {"dp", "ctl"},
          "W=4 variant blocks")
    equal(get(port, GRAPH + "leaf")["logic_blocks"], block_list(port, "leaf"),
          "default module graph logic_blocks")
    equal(get(port, GRAPH + "leaf?W=4")["logic_blocks"],
          block_list(port, "leaf", {"W": "4"}), "W=4 module graph logic_blocks")

    # A third published variant (W=1, from the generate loop) stays empty.
    equal(block_list(port, "leaf", {"W": "1"}), [], "W=1 variant has its own empty block set")
    expect_error(port, db, "GET", logic_url("leaf", {"Z": "1"}), None, 400,
                 "unknown parameter name on a variant list")
    expect_error(port, db, "GET", logic_url("leaf", {"W": "16"}), None, 404,
                 "uninstantiated variant list")


def test_variants(executable):
    with tempfile.TemporaryDirectory(prefix="live-schematic-logic-variants-") as directory:
        cwd = Path(directory).resolve()
        top, leaf, manifest = write_project(cwd)
        db = cwd / "logic.db"
        with service(executable, cwd, manifest, db) as port:
            check_variant_blocks(port, db)
            # Retiring the W=4 instance retires that variant and its blocks.
            advance_mtime(top, TOP_WITHOUT_NARROW)
            post(port, FULL_REPARSE)
            get(port, logic_url("leaf", {"W": "4"}), expected_status=404)
            equal(query(db, """
                SELECT COUNT(*) FROM logic_blocks b JOIN modules m ON m.id = b.module_id
                WHERE m.name = 'leaf' AND m.parameters = '{"W":"4"}'
            """), [(0,)], "retired variant blocks are deleted")
            equal(block_list(port, "leaf")[0]["layout"], {"x": 1},
                  "default variant layout survives the retirement")
            equal({row["name"] for row in block_list(port, "leaf")}, {"dp"},
                  "default variant blocks survive the retirement")
            equal(block_list(port, "leaf", {"W": "1"}), [],
                  "the surviving W=1 variant keeps no blocks")
        # The API never rewrites RTL: only the fixture edit above changed a file.
        equal(leaf.read_text(encoding="utf-8"), LEAF, "leaf.sv is never rewritten")
        equal(manifest.read_text(encoding="utf-8"), "top.sv\nleaf.sv\n",
              "the v list is never rewritten")
        equal(top.read_text(encoding="utf-8"), TOP_WITHOUT_NARROW,
              "the reparse never rewrites the edited top.sv")
        require(db.is_file(), "variant logic-block calls did not create the database")


def block_state(port, module, db=None):
    """Return name-keyed state so reparse may recreate rows and ids."""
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
            "parent": parent,
            "layout": row["layout"],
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


def check_reparse_setup(port):
    _, instances, blocks = graph_names(port, "top")
    assign = sole_block(blocks, "assign", "top")
    status, datapath = request(port, "POST", logic_url("top"),
                               {"name": "datapath", "layout": {"x": 11, "y": 22}},
                               expected_status=201)
    status, control = request(port, "POST", logic_url("top"), {"name": "control"},
                              expected_status=201)
    status, alu = request(port, "POST", logic_url("top"),
                          {"name": "alu", "parent": datapath["id"]}, expected_status=201)
    # The parent's member list must retain the logic_block entry, otherwise the
    # replacement would detach the child.
    put_members(port, "top", datapath["id"],
                [{"kind": "instance", "name": "g[0].u"},
                 {"kind": "instance", "name": "g[1].u"},
                 {"kind": "block", "name": assign},
                 {"kind": "logic_block", "name": "alu"}])
    put_members(port, "top", control["id"], [{"kind": "instance", "name": "u_wide"}])
    put_members(port, "top", alu["id"], [{"kind": "instance", "name": "u_narrow"}])
    return {"assign": assign, "instances": instances}


def test_reparse(executable):
    with tempfile.TemporaryDirectory(prefix="live-schematic-logic-reparse-") as directory:
        cwd = Path(directory).resolve()
        top, leaf, manifest = write_project(cwd)
        db = cwd / "logic.db"
        untouched = source_state([leaf, manifest])
        with service(executable, cwd, manifest, db) as port:
            names = check_reparse_setup(port)
            before = block_state(port, "top", db)
            equal(before["datapath"]["members"],
                  sorted([("instance", "g[0].u"), ("instance", "g[1].u"),
                          ("block", names["assign"]), ("logic_block", "alu")]),
                  "initial datapath members")
            equal(before["alu"], {"parent": "datapath", "layout": None,
                                  "members": [("instance", "u_narrow")]}, "initial alu state")

            # A full reparse republishes every module and rebinds the blocks.
            post(port, FULL_REPARSE)
            equal(block_state(port, "top", db), before, "full reparse preserves logic blocks")

            # A single-file reparse that only shifts source ranges keeps them too.
            advance_mtime(top, TOP_SHIFTED)
            post(port, FILE_REPARSE, file_body(top.name))
            equal(block_state(port, "top", db), before,
                  "single-file reparse preserves logic blocks")

            # Removing an attributed generate instance drops only that membership.
            advance_mtime(top, TOP_REDUCED)
            post(port, FILE_REPARSE, file_body(top.name))
            _, instances, _ = graph_names(port, "top")
            require("g[1].u" not in instances, "the shrunk loop must retire g[1].u")
            after = block_state(port, "top", db)
            equal(set(after), {"datapath", "control", "alu"},
                  "logic blocks survive the retired instance")
            equal(after["datapath"],
                  {"parent": None, "layout": {"x": 11, "y": 22},
                   "members": sorted([("instance", "g[0].u"),
                                      ("block", names["assign"]),
                                      ("logic_block", "alu")])},
                  "retired generate member is removed from the attribution")
            equal(after["control"], {"parent": None, "layout": None,
                                     "members": [("instance", "u_wide")]},
                  "unrelated memberships survive the reparse")
            equal(after["alu"], {"parent": "datapath", "layout": None,
                                 "members": [("instance", "u_narrow")]},
                  "child relationship and layout survive the reparse")
            equal(orphan_counts(db), ZERO_ORPHANS, "reparse leaves no orphans")

            # A failed parse keeps the committed blocks.
            failed = TOP_REDUCED.replace("endmodule\n", "", 1)
            require(failed != TOP_REDUCED, "the failing fixture must drop endmodule")
            advance_mtime(top, failed)
            baseline = snapshot(db)
            post(port, FILE_REPARSE, file_body(top.name), expected_status=422)
            equal(snapshot(db), baseline, "failed reparse preserves the database snapshot")
            equal(block_state(port, "top", db), after, "failed reparse preserves logic blocks")

            # A failed write inside the publish transaction also rolls back.
            advance_mtime(top, TOP_REDUCED)
            post(port, FILE_REPARSE, file_body(top.name))
            equal(block_state(port, "top", db), after, "recovered reparse preserves logic blocks")
            with closing(sqlite3.connect(db)) as conn, conn:
                conn.execute("""
                    CREATE TRIGGER fail_logic_publish BEFORE INSERT ON nets
                    BEGIN
                        SELECT RAISE(ABORT, 'fixture logic-block write failure');
                    END
                """)
            try:
                baseline = snapshot(db)
                post(port, FULL_REPARSE, expected_status=500)
                equal(snapshot(db), baseline, "failed publish preserves the database snapshot")
                equal(block_state(port, "top", db), after, "failed publish preserves logic blocks")
            finally:
                with closing(sqlite3.connect(db)) as conn, conn:
                    conn.execute("DROP TRIGGER fail_logic_publish")
            post(port, FULL_REPARSE)
            equal(block_state(port, "top", db), after, "recovery after the failed publish")
            equal(source_state([leaf, manifest]), untouched,
                  "reparse never writes the untouched sources")
            equal(top.read_text(encoding="utf-8"), TOP_REDUCED,
                  "reparse never rewrites the reparsed source")
        require(db.is_file(), "reparse logic-block calls did not create the database")


def make_v4(db):
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.executescript((FIXTURES / "logic_schema_v4.sql").read_text(encoding="utf-8"))


def check_migrated_signals(port, db):
    expect_version(db, 5)
    graph = get(port, GRAPH + "signals")
    equal(named(graph["instances"], "signals instances")["u_sink"]["layout"],
          INSTANCE_LAYOUT, "v4 instance layout after the migration")
    equal(named(graph["nets"], "signals nets")["a"]["layout"], NET_LAYOUT,
          "v4 net layout after the migration")
    equal(block_list(port, "signals"), [], "upgraded database has no logic blocks")
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        tables = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'")}
        require({"logic_blocks", "logic_block_members"} <= tables,
                f"migration did not create the logic-block tables: {sorted(tables)!r}")


def test_migration(executable):
    with tempfile.TemporaryDirectory(prefix="live-schematic-logic-migration-") as directory:
        cwd = Path(directory).resolve()
        source = cwd / "signals.sv"
        source.write_text((FIXTURES / "signal_flow.sv").read_text(encoding="utf-8"),
                          encoding="utf-8")
        manifest = cwd / "signals.f"
        manifest.write_text("signals.sv\n", encoding="utf-8")

        baseline = source_state([source, manifest])
        upgraded = cwd / "v4.db"
        make_v4(upgraded)
        expect_version(upgraded, 4)
        with service(executable, cwd, manifest, upgraded) as port:
            check_migrated_signals(port, upgraded)
        require(upgraded.is_file(), "the v4 database was not upgraded")
        check_sources_unchanged(baseline, "the v4 migration")

        # The v4 -> v5 migration shares the publish transaction: a write failure
        # must roll the schema back to v4 and keep the layouts.
        rollback = cwd / "rollback.db"
        make_v4(rollback)
        with closing(sqlite3.connect(rollback)) as conn, conn:
            conn.execute("""
                CREATE TRIGGER fail_logic_import BEFORE INSERT ON nets
                BEGIN
                    SELECT RAISE(ABORT, 'fixture logic migration failure');
                END
            """)
        original = snapshot(rollback)
        expect_startup_failure(executable, cwd, manifest, rollback, "v4 import failure",
                               diagnostic="fixture logic migration failure")
        equal(snapshot(rollback), original, "failed v4 import rolls back the migration")
        expect_version(rollback, 4)
        with closing(sqlite3.connect(rollback.as_uri() + "?mode=ro", uri=True)) as conn:
            tables = {row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'")}
            require("logic_blocks" not in tables,
                    "a failed migration must not leave logic_blocks behind")
            require("logic_block_members" not in tables,
                    "a failed migration must not leave logic_block_members behind")
        with closing(sqlite3.connect(rollback)) as conn, conn:
            conn.execute("DROP TRIGGER fail_logic_import")
        with service(executable, cwd, manifest, rollback) as port:
            check_migrated_signals(port, rollback)
        require(rollback.is_file(), "the rolled-back database was not upgraded")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--executable", required=True, type=Path)
    executable = parser.parse_args().executable.resolve()
    test_api(executable)
    test_variants(executable)
    test_reparse(executable)
    test_migration(executable)
    print("backend logic-block acceptance tests passed")


if __name__ == "__main__":
    main()
