#!/usr/bin/env python3
"""Exercise the instance and net layout write API.

``PUT /api/modules/<module>/layout`` writes opaque layout JSON into the
committed ``instances.layout_json`` / ``nets.layout_json`` columns of the module
variant named by the query string.  The endpoint merges instead of replacing,
clears on ``null``, rejects the whole request when any named object or any
field is invalid, never touches the parsed graph, the RTL sources, or the v
list, and survives a reparse because layouts are rebound by
``(module name, local object name)``.

Every assertion compares concrete values: the layout read back through
``GET /api/modules/<name>``, the raw ``layout_json`` column, the parsed fields
of the object, the RTL file contents and mtimes, or the complete SQLite dump
before and after a rejected request.  A route that ignores the body, replaces
instead of merging, partially commits, rewrites analysis columns, or loses
layouts on a reparse fails the test.
"""
from __future__ import annotations

import argparse
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
from urllib.parse import quote, urlencode

from test_logic_blocks import request
from test_reparse import advance_mtime, file_body, post
from test_startup_query import equal, get, named, require, service, snapshot


GRAPH = "/api/modules/"
FILE_REPARSE = "/api/reparse/file"
FULL_REPARSE = "/api/reparse"

LEAF = """module leaf #(
    parameter int W = 8
) (
    input logic [W-1:0] a,
    output logic [W-1:0] b
);
    assign b = a;
endmodule
"""
# A generate loop plus an instance array supplies the hierarchical names
# ``g[0].u`` and ``arr[0]`` that the layout identity uses verbatim.  The two
# plain instances carry different parameter mappings, so the elaboration keeps
# a W=8 and a W=4 leaf variant and never elides an instance as redundant.
TOP = """module top(input logic clk, input logic [1:0] in, output logic [1:0] out);
    logic [1:0] mid;
    logic [3:0] bus;
    for (genvar i = 0; i < 2; i++) begin : g
        leaf #(.W(1)) u(.a(in[i]), .b(mid[i]));
    end
    leaf #(.W(2)) arr [1:0] (.a(in), .b(out));
    leaf u_wide(.a(bus[1:0]), .b());
    leaf #(.W(4)) u_narrow();
    always_ff @(posedge clk) mid[0] <= in[0];
    assign out[0] = bus[3];
endmodule
"""
# A leading comment shifts every source range without changing any token.
TOP_SHIFTED = "// Shift every source range without changing the tokens.\n" + TOP
ARRAY_LINE = "    leaf #(.W(2)) arr [1:0] (.a(in), .b(out));\n"
require(ARRAY_LINE in TOP, "the array fixture must contain the instance array line")
TOP_WITHOUT_ARRAY = TOP.replace(ARRAY_LINE, "")
require(TOP_WITHOUT_ARRAY != TOP, "the retirement fixture must remove the instance array")

TOP_INSTANCES = {"g[0].u", "g[1].u", "arr[0]", "arr[1]", "u_wide", "u_narrow"}
TOP_NETS = {"clk", "in", "out", "mid", "bus"}
DEFAULT_LEAF = {"W": "8"}
WIDE_LEAF = {"W": "2"}
NARROW_LEAF = {"W": "4"}
NET_FIELDS = {"name", "data_type", "bit_width", "layout", "endpoints"}
INSTANCE_FIELDS = {"name", "target", "parameters", "source", "layout"}


def url(name, parameters=None, suffix=""):
    text = GRAPH + quote(name, safe="") + suffix
    if parameters:
        text += "?" + urlencode(parameters)
    return text


def query(db, statement, args=()):
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        return conn.execute(statement, args).fetchall()


def parameters_json(parameters=None):
    return json.dumps(parameters or {}, sort_keys=True, separators=(",", ":"))


def graph(port, module="top", parameters=None):
    return get(port, url(module, parameters))


def layouts(port, module="top", parameters=None):
    """Return (instance layouts, net layouts) that are not null."""
    data = graph(port, module, parameters)
    instances = named(data["instances"], f"{module} instances")
    nets = named(data["nets"], f"{module} nets")
    return ({name: row["layout"] for name, row in instances.items() if row["layout"] is not None},
            {name: row["layout"] for name, row in nets.items() if row["layout"] is not None})


def stored(db, table, module, parameters=None):
    """Return {name: parsed layout_json} for one module variant, NULL as None."""
    rows = query(db, f"""
        SELECT t.name, t.layout_json FROM {table} t
        JOIN modules m ON m.id = t.module_id
        WHERE m.name = ? AND m.parameters = ?
        ORDER BY t.name
    """, (module, parameters_json(parameters)))
    names = [name for name, _ in rows]
    equal(len(names), len(set(names)), f"{table} rows of {module} {parameters} are unique")
    return {name: (None if text is None else json.loads(text)) for name, text in rows}


def analysis_state(db):
    """The parsed graph columns a layout write must never touch."""
    return {
        "instances": query(db, """
            SELECT m.name, m.parameters, i.name, i.kind, i.target_module_name,
                   i.start_line, i.end_line, i.target_parameters
            FROM instances i JOIN modules m ON m.id = i.module_id
            ORDER BY m.id, i.id
        """),
        # target_module_id is compared through the target's identity, not its
        # row id: the id only has to stay put for a write without a reparse.
        "targets": query(db, """
            SELECT m.name, m.parameters, i.name, t.name, t.parameters
            FROM instances i JOIN modules m ON m.id = i.module_id
            LEFT JOIN modules t ON t.id = i.target_module_id
            ORDER BY m.id, i.id
        """),
        "nets": query(db, """
            SELECT m.name, m.parameters, n.name, n.data_type, n.bit_width
            FROM nets n JOIN modules m ON m.id = n.module_id
            ORDER BY m.id, n.id
        """),
        "modules": query(db, """
            SELECT name, parameters, is_default, start_line, end_line
            FROM modules ORDER BY name, parameters
        """),
    }


def source_state(paths):
    return {str(path): (hashlib.sha256(path.read_bytes()).hexdigest(), path.stat().st_mtime_ns)
            for path in paths}


def expect_version(db):
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        equal(conn.execute("PRAGMA user_version").fetchone(), (6,), "SQLite schema version")
        equal(conn.execute("PRAGMA foreign_key_check").fetchall(), [], "SQLite foreign keys")


def put(port, path, body):
    """PUT one layout request; returns (status, decoded JSON body)."""
    return request(port, "PUT", path, body)


def put_ok(port, path, body):
    status, data = put(port, path, body)
    equal(status, 200, f"PUT {path} must succeed ({data!r})")
    # Success never echoes layout content.
    equal(data, {"status": "ok"}, f"PUT {path} response body")
    return data


def expect_error(port, db, path, body, status, label):
    """Every rejected request: status, a nonempty diagnostic, and no write."""
    before = snapshot(db)
    actual, data = put(port, path, body)
    equal(actual, status, f"{label}: PUT {path} status ({data!r})")
    require(isinstance(data, dict), f"{label}: error response must be an object, got {data!r}")
    equal(set(data), {"error"}, f"{label}: error response shape")
    require(isinstance(data["error"], str) and data["error"].strip(),
            f"{label}: missing error diagnostic in {data!r}")
    equal(snapshot(db), before, f"{label}: the database snapshot is unchanged")
    return data


def instance_row(db, name, module="top", parameters=None):
    rows = query(db, """
        SELECT i.target_module_name, i.target_module_id, i.start_line, i.end_line,
               (SELECT m.name FROM modules m WHERE m.id = i.target_module_id)
        FROM instances i JOIN modules m ON m.id = i.module_id
        WHERE m.name = ? AND m.parameters = ? AND i.name = ?
    """, (module, parameters_json(parameters), name))
    equal(len(rows), 1, f"instance row of {module} {name!r}")
    return rows[0]


def net_row(db, name, module="top", parameters=None):
    rows = query(db, """
        SELECT n.data_type, n.bit_width FROM nets n JOIN modules m ON m.id = n.module_id
        WHERE m.name = ? AND m.parameters = ? AND n.name = ?
    """, (module, parameters_json(parameters), name))
    equal(len(rows), 1, f"net row of {module} {name!r}")
    return rows[0]


def check_fixture(port, db):
    """Fail fast if the fixture lacks the objects every later check uses."""
    data = graph(port)
    instances = named(data["instances"], "top instances")
    nets = named(data["nets"], "top nets")
    equal(set(instances), TOP_INSTANCES, "fixture top instance names")
    equal(set(nets), TOP_NETS, "fixture top net names")
    for name in TOP_INSTANCES:
        equal(set(instances[name]), INSTANCE_FIELDS, f"fixture {name} fields")
    for name in TOP_NETS:
        equal(set(nets[name]), NET_FIELDS, f"fixture net {name} fields")
    # The effective parameters of each variant come from the instances.
    equal(instances["g[0].u"]["parameters"], {"W": "1"}, "fixture g[0].u parameters")
    equal(instances["arr[0]"]["parameters"], WIDE_LEAF, "fixture arr[0] parameters")
    equal(instances["u_narrow"]["parameters"], NARROW_LEAF, "fixture u_narrow parameters")
    equal(instances["u_wide"]["parameters"], DEFAULT_LEAF, "fixture u_wide parameters")
    equal((nets["bus"]["data_type"], nets["bus"]["bit_width"]), ("logic[3:0]", 4),
          "fixture bus type and width")
    equal((nets["in"]["data_type"], nets["in"]["bit_width"]), ("wire logic[1:0]", 2),
          "fixture in type and width")
    equal((nets["mid"]["data_type"], nets["mid"]["bit_width"]), ("logic[1:0]", 2),
          "fixture mid type and width")
    equal((nets["clk"]["data_type"], nets["clk"]["bit_width"]), ("wire logic", 1),
          "fixture clk type and width")
    # Every layout starts empty, in the response and in the database.
    equal(layouts(port, "top"), ({}, {}), "initial top layouts")
    equal(layouts(port, "leaf"), ({}, {}), "initial default leaf layouts")
    equal(layouts(port, "leaf", NARROW_LEAF), ({}, {}), "initial W=4 leaf layouts")
    for table in ("instances", "nets"):
        require(all(value is None for value in stored(db, table, "top").values()),
                f"initial {table} rows of top carry no layout")
    equal(query(db, "SELECT COUNT(*) FROM instances WHERE layout_json IS NOT NULL"), [(0,)],
          "fresh database has no instance layout")
    equal(query(db, "SELECT COUNT(*) FROM nets WHERE layout_json IS NOT NULL"), [(0,)],
          "fresh database has no net layout")
    expect_version(db)


G_LAYOUT = {"x": 1, "y": 2, "w": 3, "h": 4}
ARRAY_LAYOUT = {"x": 30, "y": 40, "rotated": True}
U_WIDE_LAYOUT = {"x": 10, "y": 20}
NET_LAYOUT = {"points": [[1, 2], [3, 4]]}
BUS_LAYOUT = {"points": [[0, 0], [80, 0]]}
WRITTEN = {"g[0].u": G_LAYOUT, "arr[0]": ARRAY_LAYOUT, "u_wide": U_WIDE_LAYOUT}
WRITTEN_NETS = {"mid": NET_LAYOUT, "bus": BUS_LAYOUT}


def check_normal(port, db):
    """Contract 1: set and read back instance and net layouts, hierarchical names included."""
    for name, layout in (("g[0].u", G_LAYOUT), ("arr[0]", ARRAY_LAYOUT)):
        require(name in TOP_INSTANCES, f"fixture instance {name!r} exists")
        put_ok(port, url("top", suffix="/layout"), {"instances": {name: layout}})
        equal(layouts(port)[0].get(name), layout, f"{name} layout reads back through the API")
        equal(stored(db, "instances", "top")[name], layout, f"{name} layout is stored verbatim")

    put_ok(port, url("top", suffix="/layout"), {"instances": {"u_wide": U_WIDE_LAYOUT}})
    equal(layouts(port)[0].get("u_wide"), U_WIDE_LAYOUT, "u_wide layout reads back")
    equal(stored(db, "instances", "top")["u_wide"], U_WIDE_LAYOUT, "u_wide stored layout")

    for name, layout in (("mid", NET_LAYOUT), ("bus", BUS_LAYOUT)):
        require(name in TOP_NETS, f"fixture net {name!r} exists")
        put_ok(port, url("top", suffix="/layout"), {"nets": {name: layout}})
        equal(layouts(port)[1].get(name), layout, f"net {name} layout reads back through the API")
        equal(stored(db, "nets", "top")[name], layout, f"net {name} layout is stored verbatim")

    # The complete observed state, read back through GET, matches the writes.
    equal(layouts(port), (WRITTEN, WRITTEN_NETS), "top layouts after the writes")
    # Exactly the written rows carry a layout; a top write never touches leaf.
    equal(query(db, "SELECT COUNT(*) FROM instances WHERE layout_json IS NOT NULL"), [(3,)],
          "exactly the three written instance rows carry a layout")
    equal(query(db, "SELECT COUNT(*) FROM nets WHERE layout_json IS NOT NULL"), [(2,)],
          "exactly the two written net rows carry a layout")
    require(all(value is None for value in stored(db, "instances", "leaf").values()),
            "a top layout write never touches leaf instance rows")
    require(all(value is None for value in stored(db, "nets", "leaf").values()),
            "a top layout write never touches leaf net rows")
    # A net write is independent of the instance layouts written before it.
    equal(layouts(port)[0], WRITTEN, "the net writes keep the instance layouts")
    # The hierarchical names are read back verbatim, not normalized.
    instances = named(graph(port)["instances"], "top instances")
    equal(instances["g[0].u"]["layout"], G_LAYOUT, "g[0].u keeps its brackets and dot")
    equal(instances["arr[0]"]["layout"], ARRAY_LAYOUT, "arr[0] keeps its brackets")
    equal(instances["g[1].u"]["layout"], None, "an unwritten g[1].u stays null")
    equal(named(graph(port)["nets"], "top nets")["clk"]["layout"], None,
          "an unwritten net stays null")


def check_merge(port, db):
    """Contract 2: the request merges; an absent key keeps the earlier layout."""
    # Writing B alone leaves A (a different object) and every other object alone.
    put_ok(port, url("top", suffix="/layout"), {"instances": {"g[1].u": {"x": 7, "y": 8}}})
    equal(layouts(port)[0], {"g[0].u": G_LAYOUT, "arr[0]": ARRAY_LAYOUT,
                             "u_wide": U_WIDE_LAYOUT, "g[1].u": {"x": 7, "y": 8}},
          "a single-object instance write merges instead of replacing")
    equal(layouts(port)[1], WRITTEN_NETS, "an instance write keeps every net layout")
    equal(stored(db, "instances", "top")["g[1].u"], {"x": 7, "y": 8}, "the merged row is stored")

    # An updated layout for one object keeps the others untouched.
    put_ok(port, url("top", suffix="/layout"), {"instances": {"u_wide": {"x": 100}}})
    instance_layouts = layouts(port)[0]
    equal(instance_layouts["u_wide"], {"x": 100}, "u_wide's layout was replaced")
    equal(instance_layouts["g[0].u"], G_LAYOUT, "the earlier g[0].u layout survives")
    equal(instance_layouts["arr[0]"], ARRAY_LAYOUT, "the earlier arr[0] layout survives")

    # A net write alone keeps every instance layout and the other nets.
    put_ok(port, url("top", suffix="/layout"), {"nets": {"clk": {"x": 0, "y": 0}}})
    equal(layouts(port)[0], instance_layouts, "a net-only write keeps every instance layout")
    equal(layouts(port)[1], {"mid": NET_LAYOUT, "bus": BUS_LAYOUT, "clk": {"x": 0, "y": 0}},
          "a net-only write merges the new net")

    # A batch over disjoint objects on both sides keeps everything else.
    put_ok(port, url("top", suffix="/layout"),
           {"instances": {"u_narrow": {"x": 41}}, "nets": {"out": {"points": [[9, 9]]}}})
    instance_layouts, net_layouts = layouts(port)
    equal(instance_layouts["u_narrow"], {"x": 41}, "the batch instance layout")
    equal(instance_layouts["g[0].u"], G_LAYOUT, "the batch keeps g[0].u")
    equal(instance_layouts["g[1].u"], {"x": 7, "y": 8}, "the batch keeps g[1].u")
    equal(instance_layouts["u_wide"], {"x": 100}, "the batch keeps u_wide")
    equal(net_layouts["out"], {"points": [[9, 9]]}, "the batch net layout")
    equal(net_layouts["mid"], NET_LAYOUT, "the batch keeps mid")
    equal(net_layouts["clk"], {"x": 0, "y": 0}, "the batch keeps clk")


def check_clear(port, db):
    """Contract 3: a null value clears exactly that object's layout."""
    put_ok(port, url("top", suffix="/layout"), {"instances": {"u_wide": None}})
    require("u_wide" not in layouts(port)[0], "a null instance layout reads back as null")
    equal(stored(db, "instances", "top")["u_wide"], None, "a null instance layout is SQL NULL")
    equal(layouts(port)[0]["g[0].u"], G_LAYOUT, "clearing u_wide keeps g[0].u")
    equal(layouts(port)[0]["u_narrow"], {"x": 41}, "clearing u_wide keeps u_narrow")

    put_ok(port, url("top", suffix="/layout"), {"nets": {"mid": None}})
    require("mid" not in layouts(port)[1], "a null net layout reads back as null")
    equal(stored(db, "nets", "top")["mid"], None, "a null net layout is SQL NULL")
    equal(layouts(port)[1]["bus"], BUS_LAYOUT, "clearing mid keeps bus")

    # Objects and nulls in one request: only the named keys change.
    put_ok(port, url("top", suffix="/layout"),
           {"instances": {"g[0].u": {"x": 55}, "arr[0]": None},
            "nets": {"bus": None, "in": {"points": [[2, 2]]}}})
    equal(layouts(port), ({"g[0].u": {"x": 55}, "g[1].u": {"x": 7, "y": 8},
                           "u_narrow": {"x": 41}},
                          {"clk": {"x": 0, "y": 0}, "out": {"points": [[9, 9]]},
                           "in": {"points": [[2, 2]]}}),
          "mixed object/null request layouts")
    equal(stored(db, "instances", "top")["arr[0]"], None, "the cleared array element is SQL NULL")
    equal(stored(db, "nets", "top")["bus"], None, "the cleared net is SQL NULL")
    # Clearing an already-empty object stays a no-op.
    put_ok(port, url("top", suffix="/layout"), {"instances": {"arr[1]": None}})
    equal(stored(db, "instances", "top")["arr[1]"], None, "null on an empty layout stays null")
    equal(stored(db, "instances", "top")["g[0].u"], {"x": 55}, "an unrelated null keeps g[0].u")


OPAQUE = {
    "nested": {"a": {"b": {"c": [1, 2.5, -3, True, False, None]}}},
    "array": [3, "three", [4, "four"], {"five": 5}],
    "number": 12.75,
    "integer": -987654321,
    "string": "节点标签 · <&> \"quoted\" \n",
    "empty_object": {},
    "empty_array": [],
    "bool": True,
    "null": None,
    "unicode_key_键": "值",
}
NET_OPAQUE = {"pins": [{"name": "a", "at": [0, 0]}], "style": {"stroke": "#ff0000", "w": 2}}


def check_opaque(port, db):
    """Contract 4: the layout is opaque, round-tripping any JSON object unchanged."""
    put_ok(port, url("top", suffix="/layout"), {"instances": {"u_narrow": OPAQUE}})
    equal(layouts(port)[0]["u_narrow"], OPAQUE, "an arbitrary layout round-trips through GET")
    equal(stored(db, "instances", "top")["u_narrow"], OPAQUE,
          "an arbitrary layout round-trips through the database")
    raw = query(db, "SELECT layout_json FROM instances i JOIN modules m ON m.id = i.module_id "
                    "WHERE m.name = 'top' AND m.parameters = '{}' AND i.name = 'u_narrow'")
    equal(len(raw), 1, "the opaque layout row")
    decoded = json.loads(raw[0][0])
    equal(decoded, OPAQUE, "the stored JSON text decodes to the written object")
    # The backend keeps arrays and objects distinct and drops no key.
    require(isinstance(decoded["array"], list) and isinstance(decoded["nested"], dict),
            "the backend keeps arrays and objects distinct")
    equal(sorted(decoded), sorted(OPAQUE), "the backend drops no layout key")

    put_ok(port, url("top", suffix="/layout"), {"nets": {"bus": NET_OPAQUE}})
    equal(layouts(port)[1]["bus"], NET_OPAQUE, "an arbitrary net layout round-trips through GET")
    equal(stored(db, "nets", "top")["bus"], NET_OPAQUE,
          "an arbitrary net layout round-trips through the database")
    equal(layouts(port)[1]["in"], {"points": [[2, 2]]}, "the opaque net write keeps in")


def check_errors(port, db):
    """Contract 5: rejected requests never change the database."""
    path = url("top", suffix="/layout")
    before_instances, before_nets = layouts(port)
    equal(set(before_instances), {"g[0].u", "g[1].u", "u_narrow"},
          "instance layouts before the rejected requests")
    equal(set(before_nets), {"clk", "out", "in", "bus"}, "net layouts before the rejected requests")
    baseline = snapshot(db)

    # Unknown instance names: the legal object in the same request stays absent.
    for missing in ("no_such_instance", "g[2].u", "arr[2]", "U_WIDE"):
        expect_error(port, db, path,
                     {"instances": {"u_wide": {"x": 1}, missing: {"x": 2}}}, 404,
                     f"unknown instance name {missing!r}")
        require("u_wide" not in layouts(port)[0],
                f"unknown instance {missing!r}: the legal u_wide in the same request is not written")
        equal(stored(db, "instances", "top")["u_wide"], None,
              f"unknown instance {missing!r}: u_wide stays SQL NULL")
        equal(snapshot(db), baseline, f"unknown instance {missing!r}: database is unchanged")
    # An unknown name next to a legal *change* to an object that already has a layout.
    expect_error(port, db, path,
                 {"instances": {"g[0].u": {"x": 999}, "no_such_instance": None}}, 404,
                 "unknown instance name next to a legal object write")
    equal(layouts(port)[0]["g[0].u"], before_instances["g[0].u"],
          "unknown instance name: the legal g[0].u keeps its earlier layout")

    # Unknown net names follow the same rule.
    for missing in ("no_such_net", "mid[0]", "MID"):
        expect_error(port, db, path,
                     {"nets": {"mid": {"points": [[1, 1]]}, missing: {"points": [[0, 0]]}}}, 404,
                     f"unknown net name {missing!r}")
        require("mid" not in layouts(port)[1],
                f"unknown net {missing!r}: the legal mid in the same request is not written")
        equal(stored(db, "nets", "top")["mid"], None,
              f"unknown net {missing!r}: mid stays SQL NULL")
        equal(snapshot(db), baseline, f"unknown net {missing!r}: database is unchanged")
    expect_error(port, db, path, {"nets": {"bus": {"x": 1}, "no_such_net": {"y": 2}}}, 404,
                 "unknown net name next to a known net with a layout")
    equal(layouts(port)[1]["bus"], before_nets["bus"],
          "unknown net name: bus keeps its earlier layout")

    # A failing part of either class rolls back a legal write to the other class.
    expect_error(port, db, path,
                 {"instances": {"u_wide": {"x": 1}}, "nets": {"no_such_net": {"y": 2}}}, 404,
                 "unknown net rolls back a legal instance write")
    equal(stored(db, "instances", "top")["u_wide"], None,
          "an unknown net name leaves the instance layout SQL NULL")
    expect_error(port, db, path,
                 {"instances": {"no_such_instance": {"x": 1}}, "nets": {"mid": {"y": 2}}}, 404,
                 "unknown instance rolls back a legal net write")
    equal(stored(db, "nets", "top")["mid"], None,
          "an unknown instance name leaves the net layout SQL NULL")

    # Unknown module or unknown parameter variant.
    expect_error(port, db, url("absent", suffix="/layout"), {"instances": {"u_wide": {"x": 1}}},
                 404, "unknown module")
    expect_error(port, db, url("absent", suffix="/layout"), {}, 404,
                 "unknown module with an empty body")
    # W=1 is published by the generate loop, so it must accept a layout write.
    put_ok(port, url("leaf", {"W": "1"}, "/layout"), {"nets": {"b": {"points": [[3, 3]]}}})
    equal(stored(db, "nets", "leaf", {"W": "1"})["b"], {"points": [[3, 3]]},
          "the W=1 variant accepts a layout write")
    put_ok(port, url("leaf", {"W": "1"}, "/layout"), {"nets": {"b": None}})
    equal(stored(db, "nets", "leaf", {"W": "1"})["b"], None, "the W=1 layout is cleared again")
    # A known parameter whose variant value was never elaborated is a 404.
    equal(sorted(row[0] for row in query(db, "SELECT parameters FROM modules WHERE name = 'leaf'")),
          ['{"W":"1"}', '{"W":"2"}', '{"W":"4"}', '{"W":"8"}'],
          "the fixture publishes exactly four leaf variants")
    expect_error(port, db, url("leaf", {"W": "12"}, "/layout"), {"nets": {"a": {"x": 1}}}, 404,
                 "uninstantiated parameter variant")
    # A parameter the module does not declare is a client error, as for GET.
    expect_error(port, db, url("top", {"W": "4"}, "/layout"),
                 {"instances": {"u_wide": {"x": 1}}}, 400, "top has no W parameter at all")
    expect_error(port, db, url("top", {"Z": "1"}, "/layout"),
                 {"instances": {"u_wide": {"x": 1}}}, 400, "unknown parameter name")
    equal(stored(db, "instances", "top")["u_wide"], None,
          "a rejected variant request writes no layout")
    # A rejected write through a variant that does exist writes nothing either.
    expect_error(port, db, url("leaf", NARROW_LEAF, "/layout"),
                 {"nets": {"a": {"x": 1}, "no_such_net": {"y": 2}}}, 404,
                 "unknown net name inside an existing parameter variant")
    equal(stored(db, "nets", "leaf", NARROW_LEAF)["a"], None,
          "a rejected variant write leaves the variant net SQL NULL")

    # Illegal layout values.
    for value in ("string", [1, 2], 3, True):
        expect_error(port, db, path, {"instances": {"u_wide": value}}, 400,
                     f"illegal instance layout value {value!r}")
    expect_error(port, db, path, {"nets": {"mid": "string"}}, 400,
                 "illegal net layout value 'string'")
    expect_error(port, db, path, {"nets": {"mid": [[1, 2]]}}, 400,
                 "illegal net layout value [[1, 2]]")
    expect_error(port, db, path, {"nets": {"in": 4}}, 400, "illegal net layout value 4")
    expect_error(port, db, path, {"instances": {"u_narrow": "other"}, "nets": {"mid": {"x": 1}}},
                 400, "an illegal value rejects the legal net in the same request")
    equal(stored(db, "nets", "top")["mid"], None,
          "the legal net next to an illegal value stays SQL NULL")

    # Unknown top-level fields and malformed containers.
    for body in ({"instances": {"u_wide": {"x": 1}}, "extra": 1},
                 {"instances": {"u_wide": {"x": 1}}, "net": {}},
                 {"Instances": {"u_wide": {"x": 1}}}):
        expect_error(port, db, path, body, 400, f"unknown top-level field in {body!r}")
        equal(stored(db, "instances", "top")["u_wide"], None,
              f"unknown top-level field in {body!r}: no instance layout written")
    for body in ({"instances": [{"u_wide": {"x": 1}}]}, {"instances": []},
                 {"instances": "u_wide"}, {"instances": 5}):
        expect_error(port, db, path, body, 400, f"instances is not an object: {body!r}")
    for body in ({"nets": []}, {"nets": "mid"}, {"nets": 7}):
        expect_error(port, db, path, body, 400, f"nets is not an object: {body!r}")
    for body in ("{", "[]", "null", "\"layout\"", "12"):
        expect_error(port, db, path, body, 400, f"request body {body!r} is not a JSON object")

    # Nothing above committed anything.
    equal(snapshot(db), baseline, "the rejected requests leave the whole database unchanged")
    equal(layouts(port), (before_instances, before_nets),
          "the rejected requests leave every layout unchanged")


def strip_layout(rows, context):
    return {name: {key: value for key, value in row.items() if key != "layout"}
            for name, row in named(rows, context).items()}


def check_parsed_fields(port, db, sources):
    """Contract 6: a layout write changes only layout_json, never the graph or RTL."""
    before_graph = graph(port)
    before_leaf = graph(port, "leaf", NARROW_LEAF)
    before_state = analysis_state(db)
    before_sources = source_state(sources)
    before_version = query(db, "PRAGMA user_version")
    before_schema = query(db, "SELECT type, name, sql FROM sqlite_master ORDER BY name")
    before_rows = {table: query(db, f"SELECT id, name FROM {table} ORDER BY id")
                   for table in ("instances", "nets", "modules")}
    before_leaf_layouts = stored(db, "nets", "leaf", NARROW_LEAF)
    target_id = instance_row(db, "g[0].u")[1]

    put_ok(port, url("top", suffix="/layout"),
           {"instances": {"g[0].u": {"x": 71, "y": 72}, "arr[1]": {"x": 73}},
            "nets": {"mid": {"points": [[7, 7]]}}})
    put_ok(port, url("leaf", NARROW_LEAF, "/layout"), {"nets": {"a": {"points": [[8, 8]]}}})

    after_graph = graph(port)
    equal({key: value for key, value in after_graph.items() if key not in ("instances", "nets")},
          {key: value for key, value in before_graph.items() if key not in ("instances", "nets")},
          "a layout write changes no module-level graph field")
    equal(strip_layout(after_graph["instances"], "instances"),
          strip_layout(before_graph["instances"], "instances"),
          "a layout write changes no instance field other than layout")
    equal(strip_layout(after_graph["nets"], "nets"), strip_layout(before_graph["nets"], "nets"),
          "a layout write changes no net field other than layout")
    equal(strip_layout(graph(port, "leaf", NARROW_LEAF)["nets"], "W=4 nets"),
          strip_layout(before_leaf["nets"], "W=4 nets"),
          "a layout write changes no variant net field other than layout")

    # The parsed columns, schema, and row identities are unchanged.
    equal(analysis_state(db), before_state,
          "a layout write changes no parsed instance, target, net, or module column")
    equal(query(db, "PRAGMA user_version"), before_version, "a layout write keeps user_version")
    equal(query(db, "SELECT type, name, sql FROM sqlite_master ORDER BY name"), before_schema,
          "a layout write changes no schema object")
    equal({table: query(db, f"SELECT id, name FROM {table} ORDER BY id") for table in before_rows},
          before_rows, "a layout write creates or renumbers no row")
    # The target of an instance is the same module row before and after.
    equal(instance_row(db, "g[0].u")[0], "leaf", "g[0].u still targets leaf")
    equal(instance_row(db, "g[0].u")[1], target_id, "g[0].u keeps target_module_id")
    equal(instance_row(db, "g[0].u")[2:4], (5, 5), "g[0].u keeps its source line range")
    equal(instance_row(db, "u_narrow")[0], "leaf", "u_narrow still targets leaf")
    equal(net_row(db, "mid"), ("logic[1:0]", 2), "mid keeps its data type and bit width")
    equal(net_row(db, "bus"), ("logic[3:0]", 4), "bus keeps its data type and bit width")
    # Only layout_json moved in the target rows.
    equal(stored(db, "instances", "top")["g[0].u"], {"x": 71, "y": 72}, "the written instance layout")
    equal(stored(db, "instances", "top")["arr[1]"], {"x": 73}, "the written array element layout")
    equal(stored(db, "nets", "top")["mid"], {"points": [[7, 7]]}, "the written net layout")
    equal(stored(db, "nets", "leaf", NARROW_LEAF)["a"], {"points": [[8, 8]]},
          "the W=4 variant net layout is stored")
    equal(stored(db, "nets", "leaf", DEFAULT_LEAF)["a"], None,
          "the default W=8 net row keeps no layout of its own")
    equal(stored(db, "nets", "leaf", NARROW_LEAF)["b"], before_leaf_layouts["b"],
          "an unrelated variant net keeps its layout column")

    # QR-04: no source, header, or v list is rewritten, not even its mtime.
    equal(source_state(sources), before_sources,
          "a layout write leaves every source, header, and the v list untouched")


def check_variants(port, db):
    """Contract 8: every parameter variant owns its layouts, written or reparsed.

    Reads and writes resolve the query string the same way, so ``PUT ?W=4``
    writes the W=4 row and ``GET ?W=4`` reads that row back unchanged, while the
    other variants keep their own (possibly empty) rows.  A full reparse
    republishes every variant and rebinds each layout inside the variant that
    owned it: no layout is copied, shared, or collapsed across variants.
    """
    # check_parsed_fields wrote a W=4 layout; move it out of the way so every
    # assertion below starts from a known state.
    put_ok(port, url("leaf", NARROW_LEAF, "/layout"), {"nets": {"a": None}})
    equal(layouts(port, "leaf", DEFAULT_LEAF), ({}, {}),
          "the default leaf variant starts with no layout")
    equal(layouts(port, "leaf", NARROW_LEAF), ({}, {}),
          "the W=4 leaf variant starts with no layout")
    equal(layouts(port, "leaf", WIDE_LEAF), ({}, {}),
          "the W=2 leaf variant starts with no layout")
    equal(stored(db, "nets", "leaf", DEFAULT_LEAF), {"a": None, "b": None},
          "the default leaf net rows start empty")
    equal(stored(db, "nets", "leaf", WIDE_LEAF), {"a": None, "b": None},
          "the W=2 leaf net rows start empty")
    equal(stored(db, "nets", "leaf", NARROW_LEAF), {"a": None, "b": None},
          "the W=4 leaf net rows start empty")

    def variant_layouts(table="nets"):
        """{parameter text: {net name: layout}} for every published leaf variant."""
        return {parameters_json(parameters): stored(db, table, "leaf", parameters)
                for parameters in (DEFAULT_LEAF, WIDE_LEAF, NARROW_LEAF)}

    # Written through the W=4 variant, read back through the W=4 variant only.
    put_ok(port, url("leaf", NARROW_LEAF, "/layout"), {"nets": {"a": {"points": [[1, 1]]}}})
    equal(layouts(port, "leaf", NARROW_LEAF)[1].get("a"), {"points": [[1, 1]]},
          "a W=4 net layout reads back in the W=4 variant")
    equal(stored(db, "nets", "leaf", NARROW_LEAF)["a"], {"points": [[1, 1]]},
          "the W=4 net row carries the layout")
    equal(layouts(port, "leaf", DEFAULT_LEAF)[1], {},
          "the default variant reads its own empty rows, not the W=4 layout")
    equal(layouts(port, "leaf", WIDE_LEAF)[1], {},
          "the W=2 variant reads its own empty rows, not the W=4 layout")

    # Written through the default variant, read back through the default variant.
    put_ok(port, url("leaf", suffix="/layout"), {"nets": {"b": {"points": [[2, 2]]}}})
    equal(layouts(port, "leaf", DEFAULT_LEAF)[1].get("b"), {"points": [[2, 2]]},
          "a default variant net layout reads back in the default variant")
    equal(stored(db, "nets", "leaf", DEFAULT_LEAF)["b"], {"points": [[2, 2]]},
          "the default net row carries the layout")
    equal(stored(db, "nets", "leaf", NARROW_LEAF)["b"], None,
          "the W=4 row keeps no layout of its own")

    # The same net name now holds a different layout in three variants.
    put_ok(port, url("leaf", WIDE_LEAF, "/layout"), {"nets": {"a": {"points": [[5, 5]]}}})
    put_ok(port, url("leaf", DEFAULT_LEAF, "/layout"), {"nets": {"a": {"points": [[6, 6]]}}})
    equal(layouts(port, "leaf", DEFAULT_LEAF)[1]["a"], {"points": [[6, 6]]},
          "the default variant reads back its own net-a layout")
    equal(layouts(port, "leaf", NARROW_LEAF)[1]["a"], {"points": [[1, 1]]},
          "the W=4 variant keeps its own net-a layout")
    equal(layouts(port, "leaf", WIDE_LEAF)[1]["a"], {"points": [[5, 5]]},
          "the W=2 variant keeps its own net-a layout")
    # A variant of another object class stays out of it too: the leaf instance
    # rows never receive a net write from top, and top keeps its own layout.
    put_ok(port, url("top", suffix="/layout"), {"instances": {"u_narrow": {"x": 9, "y": 9}}})
    equal(layouts(port, "top")[0].get("u_narrow"), {"x": 9, "y": 9},
          "an instance layout written and read through the default top variant")

    independent = {
        parameters_json(DEFAULT_LEAF): {"a": {"points": [[6, 6]]}, "b": {"points": [[2, 2]]}},
        parameters_json(WIDE_LEAF): {"a": {"points": [[5, 5]]}, "b": None},
        parameters_json(NARROW_LEAF): {"a": {"points": [[1, 1]]}, "b": None},
    }
    equal({f"{parameters}|{name}": layout
           for parameters, rows in independent.items() for name, layout in rows.items()},
          {f"{parameters_json(parameters)}|{name}": stored(db, "nets", "leaf", parameters)[name]
           for parameters in (DEFAULT_LEAF, WIDE_LEAF, NARROW_LEAF)
           for name in ("a", "b")},
          "every leaf variant stores its own net layouts")

    # A publish (full reparse) rebinds each layout inside its own variant.
    post(port, FULL_REPARSE)
    equal(variant_layouts(), independent,
          "the reparsed leaf variants keep their own net layouts")
    equal(layouts(port, "leaf", DEFAULT_LEAF)[1], {"a": {"points": [[6, 6]]},
                                                  "b": {"points": [[2, 2]]}},
          "the default variant reads its own layouts after a reparse")
    equal(layouts(port, "leaf", NARROW_LEAF)[1], {"a": {"points": [[1, 1]]}},
          "the W=4 variant reads its own layout after a reparse")
    equal(layouts(port, "leaf", WIDE_LEAF)[1], {"a": {"points": [[5, 5]]}},
          "the W=2 variant reads its own layout after a reparse")
    put_ok(port, url("leaf", DEFAULT_LEAF, "/layout"), {"nets": {"a": {"z": 1}}})
    post(port, FULL_REPARSE)
    equal(layouts(port, "leaf", DEFAULT_LEAF)[1]["a"], {"z": 1},
          "the default variant keeps the layout it was last given")
    equal(layouts(port, "leaf", WIDE_LEAF)[1]["a"], {"points": [[5, 5]]},
          "updating the default layout leaves the W=2 layout alone")
    equal(layouts(port, "leaf", NARROW_LEAF)[1]["a"], {"points": [[1, 1]]},
          "updating the default layout leaves the W=4 layout alone")
    equal(layouts(port, "top")[0].get("u_narrow"), {"x": 9, "y": 9},
          "an instance layout survives the publish")

    # A top layout is not shared with a same-named object in another module.
    equal(layouts(port, "leaf")[0], {},
          "leaf instances keep no layout from the top writes")
    equal(stored(db, "instances", "leaf"),
          {row: None for row in stored(db, "instances", "leaf")},
          "no leaf instance row carries a layout")
    equal(stored(db, "instances", "top")["u_narrow"], {"x": 9, "y": 9},
          "the top instance layout stays in the top row")


def check_noop(port, db):
    """Contract 9: empty requests are 200 and change nothing."""
    before = snapshot(db)
    before_layouts = layouts(port)
    for body in ({}, {"instances": {}}, {"nets": {}}, {"instances": {}, "nets": {}},
                 {"instances": None}, {"nets": None}, {"instances": None, "nets": None}):
        put_ok(port, url("top", suffix="/layout"), body)
        put_ok(port, url("leaf", NARROW_LEAF, "/layout"), body)
        equal(snapshot(db), before, f"an empty request {body!r} changes no data")
        equal(layouts(port), before_layouts, f"an empty request {body!r} keeps every layout")
    expect_version(db)


def check_persistence(port, db, top, sources):
    """Contract 7: layouts survive reparses, follow shifted lines, retire with the object."""
    # Clear what the earlier checks left so the reparses start from a known set.
    put_ok(port, url("top", suffix="/layout"),
           {"instances": {"arr[1]": None, "u_narrow": None},
            "nets": {"in": None, "out": None, "bus": None}})
    put_ok(port, url("top", suffix="/layout"),
           {"instances": {"g[0].u": {"x": 201, "y": 202}, "arr[0]": {"x": 203},
                          "g[1].u": {"x": 204}},
            "nets": {"mid": {"points": [[11, 12]]}, "clk": {"x": 0}}})
    instance_layouts, net_layouts = layouts(port)
    equal(instance_layouts, {"g[0].u": {"x": 201, "y": 202}, "arr[0]": {"x": 203},
                             "g[1].u": {"x": 204}}, "instance layouts before the reparses")
    equal(net_layouts, {"mid": {"points": [[11, 12]]}, "clk": {"x": 0}},
          "net layouts before the reparses")
    lines = {name: instance_row(db, name)[2:4] for name in ("g[0].u", "arr[0]")}
    equal(lines["g[0].u"], (5, 5), "the initial g[0].u source range")
    equal(lines["arr[0]"], (7, 7), "the initial arr[0] source range")
    equal(net_row(db, "mid"), ("logic[1:0]", 2), "mid's parsed fields before the reparses")
    equal(net_row(db, "clk"), ("wire logic", 1), "clk's parsed fields before the reparses")
    # Files the reparse below must not touch, measured before any edit.
    untouched = source_state([path for path in sources if path != top])

    def expect_kept(context, expected_instances):
        equal(layouts(port)[0], expected_instances, f"{context}: every surviving instance layout")
        equal(layouts(port)[1], {"mid": {"points": [[11, 12]]}, "clk": {"x": 0}},
              f"{context}: every surviving net layout")
        equal({name: value for name, value in stored(db, "instances", "top").items()
               if value is not None}, expected_instances, f"{context}: stored instance layouts")
        equal({name: value for name, value in stored(db, "nets", "top").items()
               if value is not None}, {"mid": {"points": [[11, 12]]}, "clk": {"x": 0}},
              f"{context}: stored net layouts")

    # A full reparse republishes every module variant and rebinds layouts by name.
    post(port, FULL_REPARSE)
    expect_kept("full reparse", {"g[0].u": {"x": 201, "y": 202}, "arr[0]": {"x": 203},
                                 "g[1].u": {"x": 204}})
    equal(net_row(db, "mid"), ("logic[1:0]", 2), "a full reparse keeps mid's type and width")
    equal(net_row(db, "clk"), ("wire logic", 1), "a full reparse keeps clk's type and width")

    # Shifting the source ranges must not move the layouts: they follow names.
    advance_mtime(top, TOP_SHIFTED)
    post(port, FILE_REPARSE, file_body(top.name))
    expect_kept("line-shifted reparse", {"g[0].u": {"x": 201, "y": 202},
                                         "arr[0]": {"x": 203}, "g[1].u": {"x": 204}})
    shifted = {name: instance_row(db, name)[2:4] for name in ("g[0].u", "arr[0]")}
    equal(shifted["g[0].u"], (6, 6), "the shifted g[0].u source range")
    equal(shifted["arr[0]"], (8, 8), "the shifted arr[0] source range")
    require(shifted != lines, "the line shift must actually move the source ranges")

    # Retiring the array drops only the array elements and their layouts.
    advance_mtime(top, TOP_WITHOUT_ARRAY)
    post(port, FILE_REPARSE, file_body(top.name))
    remaining = named(graph(port)["instances"], "instances after retirement")
    require("arr[0]" not in remaining and "arr[1]" not in remaining,
            "the removed instance array must retire both elements")
    require("g[0].u" in remaining, "the removed array must not retire g[0].u")
    expect_kept("array retirement", {"g[0].u": {"x": 201, "y": 202},
                                     "g[1].u": {"x": 204}})
    require("arr[0]" not in layouts(port)[0], "the retired arr[0] layout disappears")
    equal(query(db, """
        SELECT COUNT(*) FROM instances i JOIN modules m ON m.id = i.module_id
        WHERE m.name = 'top' AND i.name LIKE 'arr[%]'
    """), [(0,)], "the retired instance array rows are deleted")
    equal(stored(db, "instances", "top")["g[0].u"], {"x": 201, "y": 202},
          "the surviving instance layout row after the retirement")

    # A second full reparse from disk keeps the surviving layouts.
    post(port, FULL_REPARSE)
    expect_kept("second full reparse", {"g[0].u": {"x": 201, "y": 202},
                                        "g[1].u": {"x": 204}})
    # The RTL edits above are the only ones; the API wrote nothing to disk and
    # the reparse rewrote neither leaf.sv nor the v list.
    equal(source_state([path for path in sources if path != top]), untouched,
          "the reparse never rewrites the untouched sources")
    equal(top.read_text(encoding="utf-8"), TOP_WITHOUT_ARRAY,
          "the reparse never rewrites the reparsed source")


def test_api(executable):
    with tempfile.TemporaryDirectory(prefix="live-schematic-layout-api-") as directory:
        cwd = Path(directory).resolve()
        top, leaf = cwd / "top.sv", cwd / "leaf.sv"
        top.write_text(TOP, encoding="utf-8")
        leaf.write_text(LEAF, encoding="utf-8")
        manifest = cwd / "project.f"
        manifest.write_text("top.sv\nleaf.sv\n", encoding="utf-8")
        db = cwd / "layout.db"
        sources = [top, leaf, manifest]
        untouched = source_state([leaf, manifest])
        with service(executable, cwd, manifest, db) as port:
            check_fixture(port, db)
            check_normal(port, db)
            check_merge(port, db)
            check_clear(port, db)
            check_opaque(port, db)
            check_errors(port, db)
            check_parsed_fields(port, db, sources)
            check_variants(port, db)
            check_noop(port, db)
            check_persistence(port, db, top, sources)
            expect_version(db)
        require(db.is_file(), "the layout API calls did not create the database")
        # The API never wrote RTL; only the persistence fixture edited files.
        equal(source_state([leaf, manifest]), untouched,
              "the layout API never touches leaf.sv or the v list")
        equal(leaf.read_text(encoding="utf-8"), LEAF, "leaf.sv is never rewritten")
        equal(manifest.read_text(encoding="utf-8"), "top.sv\nleaf.sv\n",
              "the v list is never rewritten")
        equal(top.read_text(encoding="utf-8"), TOP_WITHOUT_ARRAY,
              "only the fixture edit above changed top.sv")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--executable", required=True, type=Path)
    executable = parser.parse_args().executable.resolve()
    test_api(executable)
    print("backend layout API tests passed")


if __name__ == "__main__":
    main()
