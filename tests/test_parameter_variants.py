#!/usr/bin/env python3
"""Exercise published parameter variants, variant queries, and layout retention."""
from __future__ import annotations

import argparse
from contextlib import closing
from http.client import HTTPConnection
import json
from pathlib import Path
import sqlite3
import tempfile
from urllib.parse import quote, urlencode

from test_reparse import advance_mtime, file_body, post
from test_signal_analysis import expect_version
from test_startup_query import equal, get, named, require, service, snapshot


LEAF = """module leaf #(
    parameter int W = 8,
    parameter int D = W * 2,
    parameter type T = logic [7:0],
    localparam int L = W + 1
) (
    input logic [W-1:0] din,
    output logic [D-1:0] dout,
    input T tin,
    output T tout
);
    assign dout = {D{din[0]}};
    assign tout = tin;
endmodule

module needs #(
    parameter int R
) (
    input logic [R-1:0] rin,
    output logic [R-1:0] rout
);
    assign rout = rin;
endmodule

module multi #(
    parameter int M = 1,
    parameter int K = 0
) (
    input logic [M-1:0] min,
    output logic [M-1:0] mout
);
    assign mout = min;
endmodule
"""
TOP = """module top;
    leaf u_default();
    leaf #(.W(8)) u_explicit();
    leaf #(.W(4)) u_narrow();
    leaf #(.T(logic [3:0])) u_typed();
    needs #(.R(3)) u_required();
    multi #(.M(1)) u_m1();
    multi #(.M(1), .K(2)) u_m2();
    missing_mod u_missing();
endmodule
"""
TOP_NARROW = TOP.replace("leaf #(.W(4)) u_narrow();", "leaf #(.W(2)) u_narrow();")
DEFAULT_PARAMETERS = {"W": "8", "D": "16", "T": "logic[7:0]"}
NARROW_PARAMETERS = {"W": "4", "D": "8", "T": "logic[7:0]"}
TYPED_PARAMETERS = {"W": "8", "D": "16", "T": "logic[3:0]"}
DEFAULT_JSON = '{"D":"16","T":"logic[7:0]","W":"8"}'
NARROW_JSON = '{"D":"8","T":"logic[7:0]","W":"4"}'
TYPED_JSON = '{"D":"16","T":"logic[3:0]","W":"8"}'
W2_JSON = '{"D":"4","T":"logic[7:0]","W":"2"}'
DEFAULT_WIDTHS = {"din": 8, "dout": 16, "tin": 8, "tout": 8}
NARROW_WIDTHS = {"din": 4, "dout": 8, "tin": 8, "tout": 8}
TYPED_WIDTHS = {"din": 8, "dout": 16, "tin": 4, "tout": 4}
MODULE_FIELDS = {"name", "source", "ports", "instances", "nets", "blocks", "domains",
                 "parameters", "logic_blocks"}
INSTANCE_LAYOUT = {"x": 17, "y": 29}
NET_LAYOUT = {"points": [[1, 2], [3, 4]]}
# Written into a non-default variant that the default variant already shares a
# name with.  The two layouts must stay apart across writes and reparses.
NARROW_NET_LAYOUT = {"points": [[8, 9], [10, 11]]}
TYPED_INSTANCE_LAYOUT = {"x": 51, "y": 62}
TYPED_NET_LAYOUT = {"points": [[5, 6], [7, 8]]}
FILE_REPARSE = "/api/reparse/file"
FULL_REPARSE = "/api/reparse"


def module_url(name, **parameters):
    url = "/api/modules/" + quote(name, safe="")
    if parameters:
        url += "?" + urlencode(parameters)
    return url


def fetch(port, path):
    with closing(HTTPConnection("127.0.0.1", port, timeout=5)) as conn:
        conn.request("GET", path)
        response = conn.getresponse()
        body = response.read()
        status = response.status
    require(body, f"GET {path} returned an empty body")
    return status, json.loads(body)


def query(db, statement, args=()):
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        return conn.execute(statement, args).fetchall()


def check_module(graph, name, parameters, widths, context):
    missing = MODULE_FIELDS - set(graph)
    require(not missing, f"{context} missing fields {sorted(missing)}")
    equal(graph["name"], name, f"{context} module name")
    equal(graph["parameters"], parameters, f"{context} parameters")
    ports = named(graph["ports"], f"{context} ports")
    missing = set(widths) - set(ports)
    require(not missing, f"{context} missing ports {sorted(missing)}")
    equal({port: ports[port]["bit_width"] for port in widths}, widths, f"{context} port widths")
    return graph


def check_schema(db):
    expect_version(db, 6)
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        for table, column, kind in (
            ("modules", "parameters", "TEXT"),
            ("modules", "is_default", "INTEGER"),
            ("instances", "target_parameters", "TEXT"),
        ):
            info = {row[1]: row for row in conn.execute(f"PRAGMA table_info({table})")}
            require(column in info, f"{table} is missing the {column} column")
            equal(info[column][2].upper(), kind, f"{table}.{column} declared type")
            if column != "is_default":
                equal(info[column][3], 1, f"{table}.{column} NOT NULL")
        unique = set()
        for index in conn.execute("PRAGMA index_list(modules)"):
            if not index[2]:
                continue
            columns = tuple(row[2] for row in conn.execute(f"PRAGMA index_info({index[1]})"))
            if not index[4]:
                unique.add(columns)
        require(("name", "parameters") in unique, "modules lacks UNIQUE(name, parameters)")
        require(("name",) not in unique, "modules still allows only one row per module name")
        target = {row[1]: row for row in conn.execute("PRAGMA table_info(instances)")}
        equal(target["target_parameters"][4], "'{}'",
              "instances.target_parameters default text")
    check_single_default(db)


def check_single_default(db):
    """Probe the one-default rule instead of requiring a particular index shape."""
    statement = """
        INSERT INTO modules(name,parameters,is_default,file_id,start_line,end_line)
        VALUES(?,?,?,?,1,1)
    """
    with closing(sqlite3.connect(db)) as conn:
        row = conn.execute(
            "SELECT name, file_id FROM modules WHERE is_default = 1 LIMIT 1").fetchone()
        require(row is not None, "no default variant is available to probe")
        name, file_id = row
        count = conn.execute("SELECT COUNT(*) FROM modules WHERE name = ?", (name,)).fetchone()
        try:
            try:
                conn.execute(statement, (name, '{"__probe__":"1"}', 1, file_id))
            except sqlite3.IntegrityError:
                pass
            else:
                raise AssertionError(f"modules accepts a second default variant for {name!r}")
            # The rejection above must come from is_default, not from parameters.
            try:
                conn.execute(statement, (name, '{"__probe__":"1"}', 0, file_id))
            except sqlite3.IntegrityError as error:
                raise AssertionError(
                    f"modules rejects a non-default variant with new parameters: {error}") from error
        finally:
            conn.rollback()
        equal(conn.execute("SELECT COUNT(*) FROM modules WHERE name = ?", (name,)).fetchone(),
              count, "duplicate-default probes leave the modules table unchanged")


def variants(db, name):
    rows = query(db, "SELECT parameters, is_default FROM modules WHERE name = ?", (name,))
    return {row[0] for row in rows}, [row[0] for row in rows if row[1]]


def instance_target(db, module, instance):
    rows = query(db, """
        SELECT i.target_parameters,
               (SELECT name FROM modules WHERE id = i.target_module_id),
               (SELECT parameters FROM modules WHERE id = i.target_module_id)
        FROM instances i JOIN modules m ON m.id = i.module_id
        WHERE m.name = ? AND i.name = ?
    """, (module, instance))
    equal(len(rows), 1, f"instance row {module}.{instance}")
    return rows[0]


def expect_failure(port, path, status, db, label):
    before = snapshot(db)
    actual, data = fetch(port, path)
    equal(actual, status, f"{label}: GET {path} status ({data!r})")
    require(isinstance(data, dict), f"{label}: error response must be an object, got {data!r}")
    equal(set(data), {"error"}, f"{label}: error response shape")
    require(isinstance(data["error"], str) and data["error"].strip(),
            f"{label}: missing error diagnostic in {data!r}")
    equal(snapshot(db), before, f"{label} preserves the database snapshot")


def check_initial(port, db):
    check_schema(db)
    leaf = check_module(get(port, module_url("leaf")), "leaf", DEFAULT_PARAMETERS,
                        DEFAULT_WIDTHS, "default leaf")
    require("L" not in leaf["parameters"], "localparam L leaked into the default parameters")
    equal(variants(db, "leaf"), ({DEFAULT_JSON, NARROW_JSON, TYPED_JSON}, [DEFAULT_JSON]),
          "leaf published variants and default")
    equal(variants(db, "top"), ({"{}"}, ["{}"]), "parameterless top variant")
    equal(variants(db, "needs"), ({"{\"R\":\"3\"}"}, []),
          "required-parameter module has no default variant")
    equal(variants(db, "missing_mod"), (set(), []), "unbound target is not published")
    equal(instance_target(db, "top", "u_default"), (DEFAULT_JSON, "leaf", DEFAULT_JSON),
          "default instance target")
    equal(instance_target(db, "top", "u_explicit"), (DEFAULT_JSON, "leaf", DEFAULT_JSON),
          "explicit default-valued instance target")
    equal(instance_target(db, "top", "u_narrow"), (NARROW_JSON, "leaf", NARROW_JSON),
          "narrow instance target")
    equal(instance_target(db, "top", "u_typed"), (TYPED_JSON, "leaf", TYPED_JSON),
          "typed instance target")
    equal(instance_target(db, "top", "u_required"), ('{"R":"3"}', "needs", '{"R":"3"}'),
          "required-parameter instance target")
    equal(instance_target(db, "top", "u_missing"), ("{}", None, None),
          "unbound instance target")

    top = get(port, module_url("top"))
    equal(top["parameters"], {}, "top module parameters")
    instances = named(top["instances"], "top instances")
    equal(set(instances), {"u_default", "u_explicit", "u_narrow", "u_typed", "u_required",
                           "u_m1", "u_m2", "u_missing"}, "top instance names")
    equal({name: row["parameters"] for name, row in instances.items()}, {
        "u_default": DEFAULT_PARAMETERS,
        "u_explicit": DEFAULT_PARAMETERS,
        "u_narrow": NARROW_PARAMETERS,
        "u_typed": TYPED_PARAMETERS,
        "u_required": {"R": "3"},
        "u_m1": {"K": "0", "M": "1"},
        "u_m2": {"K": "2", "M": "1"},
        "u_missing": {},
    }, "instance parameter mappings")

    # b) Query the child variant through the parent instance mapping.
    narrow = check_module(get(port, module_url("leaf", **instances["u_narrow"]["parameters"])),
                          "leaf", NARROW_PARAMETERS, NARROW_WIDTHS, "narrow variant")
    equal(narrow["source"], leaf["source"], "parameter variants share the module source")
    # c) Partial mappings constrain only the given names.
    check_module(get(port, module_url("leaf", W="4")), "leaf", NARROW_PARAMETERS,
                 NARROW_WIDTHS, "partial W=4")
    check_module(get(port, module_url("leaf", D="8")), "leaf", NARROW_PARAMETERS,
                 NARROW_WIDTHS, "derived D=8")
    check_module(get(port, module_url("leaf", W="4", T="logic[7:0]")), "leaf", NARROW_PARAMETERS,
                 NARROW_WIDTHS, "partial W and T")
    check_module(get(port, module_url("multi", K="2")), "multi", {"K": "2", "M": "1"},
                 {"min": 1, "mout": 1}, "partial K=2")
    check_module(get(port, module_url("needs", R="3")), "needs", {"R": "3"},
                 {"rin": 3, "rout": 3}, "required-parameter variant")

    # g) A type parameter value from the instance response round-trips URL-encoded.
    type_value = instances["u_typed"]["parameters"]["T"]
    equal(type_value, "logic[3:0]", "typed instance T text")
    typed = check_module(get(port, module_url("leaf", T=type_value)), "leaf", TYPED_PARAMETERS,
                         TYPED_WIDTHS, "type variant round trip")
    equal(typed["source"], leaf["source"], "type variant shares the module source")

    # d) Failure responses are exact and leave the committed database untouched.
    expect_failure(port, module_url("absent"), 404, db, "unknown module")
    expect_failure(port, module_url("absent", W="4"), 404, db, "unknown module with parameters")
    expect_failure(port, module_url("needs"), 404, db, "module without a default variant")
    expect_failure(port, module_url("missing_mod"), 404, db, "unbound target module")
    expect_failure(port, module_url("leaf", W="4", Z="1"), 400, db, "unknown parameter name")
    expect_failure(port, module_url("leaf", L="9"), 400, db, "localparam is not a parameter name")
    expect_failure(port, module_url("leaf", W="16"), 404, db, "uninstantiated parameter value")
    expect_failure(port, module_url("leaf", D="10"), 404, db, "uninstantiated derived value")
    expect_failure(port, module_url("leaf", W="04"), 404, db, "numeric text is not normalized")
    expect_failure(port, "/api/modules/leaf?W=%204", 404, db, "parameter text is not trimmed")
    expect_failure(port, module_url("multi", M="1"), 400, db, "ambiguous partial mapping")
    expect_failure(port, module_url("leaf", T="logic[7:0]"), 400, db, "ambiguous type mapping")


def set_layout(db, table, entity, module, layout, default_only=False):
    where = "name = ? AND module_id = (SELECT id FROM modules WHERE name = ?"
    if default_only:
        where += " AND is_default = 1"
    where += ")"
    with closing(sqlite3.connect(db)) as conn, conn:
        count = conn.execute(f"UPDATE {table} SET layout_json = ? WHERE {where}",
                             (json.dumps(layout), entity, module)).rowcount
        equal(count, 1, f"updated {table}.{entity} layout rows")


def set_variant_layout(db, table, entity, module, parameters, layout):
    """Write one layout row of exactly one (module name, parameter mapping) variant."""
    with closing(sqlite3.connect(db)) as conn, conn:
        rows = conn.execute("SELECT id FROM modules WHERE name = ? AND parameters = ?",
                            (module, parameters)).fetchall()
        equal(len(rows), 1, f"{module} publishes exactly one {parameters} variant")
        count = conn.execute(f"UPDATE {table} SET layout_json = ? WHERE name = ? AND module_id = ?",
                             (json.dumps(layout), entity, rows[0][0])).rowcount
        equal(count, 1, f"updated {table}.{entity} layout of {module} {parameters}")


def variant_layouts(db, table, module, entity):
    """{parameter text: stored layout} of one object across every module variant."""
    rows = query(db, f"""
        SELECT m.parameters, t.layout_json FROM {table} t JOIN modules m ON m.id = t.module_id
        WHERE m.name = ? AND t.name = ? ORDER BY m.parameters
    """, (module, entity))
    return {parameters: None if text is None else json.loads(text) for parameters, text in rows}


def assert_variant_parameters(port, db):
    """The layout checks below read exactly these variants; fail if one is missing."""
    for parameters in (DEFAULT_PARAMETERS, NARROW_PARAMETERS, TYPED_PARAMETERS):
        equal(get(port, module_url("leaf", **parameters))["parameters"], parameters,
              f"the fixture publishes the {parameters} leaf variant")
    equal(get(port, module_url("top"))["parameters"], {}, "the fixture publishes top unparameterized")
    equal(variants(db, "leaf"), ({DEFAULT_JSON, NARROW_JSON, TYPED_JSON}, [DEFAULT_JSON]),
          "the layout fixture publishes the three leaf variants")


def check_layout(port, parameters, net_layout, context):
    graph = get(port, module_url("leaf", **parameters))
    equal(graph["parameters"], parameters, f"{context} parameters")
    nets = named(graph["nets"], f"{context} nets")
    equal(sorted(nets), ["din", "dout", "tin", "tout"], f"{context} net names")
    equal(nets["din"]["layout"], net_layout, f"{context} din layout")
    equal(nets["dout"]["layout"], None, f"{context} dout layout")


def check_layouts(port, db):
    """Layouts belong to one parameter variant and never leak into another."""
    # Every assertion below reads the same three leaf variants by name, so
    # prove first that they exist exactly as the fixture constants describe.
    assert_variant_parameters(port, db)
    # Both writes happen inside one publish, exactly as the old test did: the
    # first layout is written into the default variant only, while the other
    # variants' rows of the same names stay NULL.
    set_layout(db, "nets", "din", "leaf", NET_LAYOUT, default_only=True)
    set_layout(db, "instances", "u_default", "top", INSTANCE_LAYOUT)
    post(port, FULL_REPARSE)
    check_layout(port, DEFAULT_PARAMETERS, NET_LAYOUT, "default layout")
    check_layout(port, NARROW_PARAMETERS, None, "narrow layout")
    check_layout(port, TYPED_PARAMETERS, None, "typed layout")
    equal(variant_layouts(db, "nets", "leaf", "din"), {
        DEFAULT_JSON: NET_LAYOUT, NARROW_JSON: None, TYPED_JSON: None,
    }, "only the default variant net row carries a layout after the reparse")
    equal(query(db, """
        SELECT m.parameters, n.layout_json FROM nets n JOIN modules m ON m.id = n.module_id
        WHERE m.name = 'leaf' AND n.name = 'din' ORDER BY m.parameters
    """), [(TYPED_JSON, None), (DEFAULT_JSON, json.dumps(NET_LAYOUT)), (NARROW_JSON, None)],
          "the stored din layout text of every variant after the reparse")
    top = get(port, module_url("top"))
    equal(named(top["instances"], "top instances")["u_default"]["layout"], INSTANCE_LAYOUT,
          "top instance layout after reparse")

    # The core assertion of this node: a second variant keeps its own layout.
    set_variant_layout(db, "nets", "din", "leaf", NARROW_JSON, NARROW_NET_LAYOUT)
    set_variant_layout(db, "instances", "u_typed", "top", "{}", TYPED_INSTANCE_LAYOUT)
    set_variant_layout(db, "nets", "tout", "leaf", TYPED_JSON, TYPED_NET_LAYOUT)
    equal(variant_layouts(db, "nets", "leaf", "din"), {
        DEFAULT_JSON: NET_LAYOUT, NARROW_JSON: NARROW_NET_LAYOUT, TYPED_JSON: None,
    }, "net din holds a different layout in the default and the narrow variant")
    equal(query(db, """
        SELECT m.parameters, n.layout_json FROM nets n JOIN modules m ON m.id = n.module_id
        WHERE m.name = 'leaf' AND n.name = 'din' ORDER BY m.parameters
    """), [(TYPED_JSON, None), (DEFAULT_JSON, json.dumps(NET_LAYOUT)),
           (NARROW_JSON, json.dumps(NARROW_NET_LAYOUT))],
          "the stored din layout text of every variant before the reparse")
    check_layout(port, DEFAULT_PARAMETERS, NET_LAYOUT, "default layout before the reparse")
    check_layout(port, NARROW_PARAMETERS, NARROW_NET_LAYOUT, "narrow layout before the reparse")
    check_layout(port, TYPED_PARAMETERS, None, "typed din layout before the reparse")
    typed = named(get(port, module_url("leaf", **TYPED_PARAMETERS))["nets"], "typed nets")
    equal(typed["tout"]["layout"], TYPED_NET_LAYOUT, "typed tout layout before the reparse")
    equal(variant_layouts(db, "nets", "leaf", "tout"), {
        DEFAULT_JSON: None, NARROW_JSON: None, TYPED_JSON: TYPED_NET_LAYOUT,
    }, "net tout holds a layout only in the typed variant before the reparse")
    equal(named(get(port, module_url("top"))["instances"], "top instances")["u_typed"]["layout"],
          TYPED_INSTANCE_LAYOUT, "typed instance layout before the reparse")

    # A publish must rebind each layout inside its own variant, never copy or
    # overwrite across variants (contract items 2 and 3).
    post(port, FULL_REPARSE)
    check_layout(port, DEFAULT_PARAMETERS, NET_LAYOUT, "default layout after the reparse")
    check_layout(port, NARROW_PARAMETERS, NARROW_NET_LAYOUT, "narrow layout after the reparse")
    check_layout(port, TYPED_PARAMETERS, None, "typed din layout after the reparse")
    typed = named(get(port, module_url("leaf", **TYPED_PARAMETERS))["nets"], "typed nets")
    equal(typed["tout"]["layout"], TYPED_NET_LAYOUT, "typed tout layout after the reparse")
    equal(variant_layouts(db, "nets", "leaf", "din"), {
        DEFAULT_JSON: NET_LAYOUT, NARROW_JSON: NARROW_NET_LAYOUT, TYPED_JSON: None,
    }, "the reparsed din rows keep the layouts of their own variant")
    equal(variant_layouts(db, "nets", "leaf", "tout"), {
        DEFAULT_JSON: None, NARROW_JSON: None, TYPED_JSON: TYPED_NET_LAYOUT,
    }, "the reparsed tout rows keep the layout of the typed variant")
    equal(query(db, """
        SELECT m.parameters, n.layout_json FROM nets n JOIN modules m ON m.id = n.module_id
        WHERE m.name = 'leaf' AND n.name = 'din' ORDER BY m.parameters
    """), [(TYPED_JSON, None), (DEFAULT_JSON, json.dumps(NET_LAYOUT)),
           (NARROW_JSON, json.dumps(NARROW_NET_LAYOUT))],
          "the stored din layout text of every variant after the reparse")
    top = get(port, module_url("top"))
    equal(named(top["instances"], "top instances")["u_default"]["layout"], INSTANCE_LAYOUT,
          "default instance layout after the second reparse")
    equal(named(top["instances"], "top instances")["u_typed"]["layout"], TYPED_INSTANCE_LAYOUT,
          "typed instance layout after the second reparse")
    equal(variant_layouts(db, "instances", "top", "u_default"), {"{}": INSTANCE_LAYOUT},
          "top stores the instance layout in its only variant")


def check_reparse(port, db, top_source):
    before = get(port, module_url("leaf"))
    advance_mtime(top_source, TOP_NARROW)
    post(port, FILE_REPARSE, file_body(top_source.name))
    expect_failure(port, module_url("leaf", W="4"), 404, db, "retired variant")
    narrow = check_module(get(port, module_url("leaf", W="2")), "leaf",
                          {"W": "2", "D": "4", "T": "logic[7:0]"},
                          {"din": 2, "dout": 4, "tin": 8, "tout": 8}, "new variant")
    equal(narrow["source"], before["source"], "new variant keeps the module source")
    equal(get(port, module_url("leaf")), before, "default variant is unchanged by the reparse")
    equal(variants(db, "leaf"), ({DEFAULT_JSON, TYPED_JSON, W2_JSON},
                                 [DEFAULT_JSON]), "retired variant rows are replaced")
    equal(instance_target(db, "top", "u_narrow"),
          ('{"D":"4","T":"logic[7:0]","W":"2"}', "leaf",
           '{"D":"4","T":"logic[7:0]","W":"2"}'), "reparsed instance target")
    # The retired W=4 variant took its layout with it; the new W=2 variant is
    # not given a copy of it (contract item 2), and the variants that survive
    # keep exactly what they held before the reparse.
    check_layout(port, {"W": "2", "D": "4", "T": "logic[7:0]"}, None, "new variant layout")
    check_layout(port, DEFAULT_PARAMETERS, NET_LAYOUT, "default layout after the variant change")
    check_layout(port, TYPED_PARAMETERS, None, "typed layout after the variant change")
    equal(variant_layouts(db, "nets", "leaf", "din"), {
        DEFAULT_JSON: NET_LAYOUT, W2_JSON: None, TYPED_JSON: None,
    }, "the surviving variants keep their own din layouts after the variant change")
    equal(variant_layouts(db, "nets", "leaf", "tout"), {
        DEFAULT_JSON: None, W2_JSON: None, TYPED_JSON: TYPED_NET_LAYOUT,
    }, "the typed variant also keeps its own tout layout after the variant change")
    equal(query(db, """
        SELECT m.parameters, n.layout_json FROM nets n JOIN modules m ON m.id = n.module_id
        WHERE m.name = 'leaf' AND n.name = 'din' ORDER BY m.parameters
    """), [(TYPED_JSON, None), (DEFAULT_JSON, json.dumps(NET_LAYOUT)), (W2_JSON, None)],
          "the retired variant's layout text does not move to another variant")
    top = get(port, module_url("top"))
    equal(named(top["instances"], "top instances")["u_typed"]["layout"], TYPED_INSTANCE_LAYOUT,
          "typed instance layout after the coverage change")


def test_parameter_variants(executable):
    with tempfile.TemporaryDirectory(prefix="live-schematic-variants-") as directory:
        cwd = Path(directory).resolve()
        leaf_source = cwd / "leaf.sv"
        top_source = cwd / "top.sv"
        leaf_source.write_text(LEAF, encoding="utf-8")
        top_source.write_text(TOP, encoding="utf-8")
        manifest = cwd / "project.f"
        manifest.write_text("leaf.sv\ntop.sv\n", encoding="utf-8")
        db = cwd / "project.db"
        with service(executable, cwd, manifest, db) as port:
            check_initial(port, db)
            check_layouts(port, db)
            check_reparse(port, db, top_source)
        check_schema(db)
        require(db.is_file(), "variant queries did not create the database")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--executable", required=True, type=Path)
    executable = parser.parse_args().executable.resolve()
    test_parameter_variants(executable)
    print("backend parameter variant tests passed")


if __name__ == "__main__":
    main()
