#!/usr/bin/env python3
"""Verify port and net source ranges and the five source endpoints.

The graph carries a ``source`` range on every port and net, as it already does
on modules, instances, and functional blocks.  Port ranges point at the actual
port declaration line for ANSI and non-ANSI headers, net ranges point at the
net/variable declaration line (implicit nets at their use, macro output at the
real ``.sv`` call site), and a top-level port's net shares the port line.

The five source endpoints answer the graph range object byte for byte, accept
the same parameter variant query as the graph, preserve the existing 400/404/422
semantics, and never write to the database on a rejected request.
"""
from __future__ import annotations

import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
from urllib.parse import quote, urlencode

from test_reparse import advance_mtime
from test_startup_query import (SCHEMA_VERSION, check_source, equal, expect_error, get,
                                module_url, named, query, raw_body, require, service,
                                snapshot, warm)


ANSI_SOURCE = """module ansi_ports(
    input logic a,
    output logic b
);
    logic internal_logic;
    wire internal_wire;
    assign internal_logic = a;
    assign internal_wire = internal_logic;
    assign b = internal_wire;
endmodule
"""

NON_ANSI_SOURCE = """module non_ansi_ports(
    a,
    b
);
    input logic a;
    output logic b;
    wire internal_wire;
    logic internal_logic;
    assign internal_wire = a;
    assign internal_logic = internal_wire;
    assign b = internal_logic;
endmodule
"""

IMPLICIT_SOURCE = """module implicit_net(
    input logic a,
    output logic b
);
    assign implicit_signal = a;
    assign b = implicit_signal;
endmodule
"""

GENERATE_SOURCE = """module generate_net(
    input logic [1:0] a,
    output logic b
);
    for (genvar i = 0; i < 2; i++) begin : g
        logic generated_wire;
        assign generated_wire = a[i];
    end
    assign b = g[0].generated_wire;
endmodule
"""

MACRO_SOURCE = """`define MACRO_PORT(name) input logic name
`define MACRO_NET(name) logic name;
module macro_ports(
    `MACRO_PORT(mp_in),
    output logic mp_out
);
    `MACRO_NET(mp_mid)
    assign mp_mid = mp_in;
    assign mp_out = mp_mid;
endmodule
"""

TOY = """module toy(input logic a, output logic b);
    assign b = a;
endmodule
"""

LEAF = """module leaf #(
    parameter int W = 1
) (
    input logic din,
    output logic dout
);
    if (W == 1) begin : narrow
        logic small_w;
        toy u_small();
        assign small_w = din;
        assign dout = small_w;
    end else begin : big
        logic [W-1:0] big_w;
        toy u_big();
        assign big_w = din;
        assign dout = big_w[0];
    end
endmodule
"""

TOP = """module top(
    input logic clk,
    input logic [1:0] in,
    output logic [1:0] out
);
    leaf u_default();
    leaf #(.W(4)) u_wide();
    logic [1:0] q;
    for (genvar i = 0; i < 2; i++) begin : g
        logic g_net;
        assign g_net = in[i];
        toy g_toy(.a(g_net), .b());
    end
    always_ff @(posedge clk) q <= in;
    assign out = q;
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

NULLABLE_SOURCE = """module nullable(
    input logic a,
    output logic b
);
    logic mid;
    assign mid = a;
    assign b = mid;
endmodule
"""

ROLLBACK_SOURCE = """module rollback_top(
    input logic a,
    output logic b
);
    logic mid;
    assign mid = a;
    assign b = mid;
endmodule
"""
ROLLBACK_SHIFTED = "// Shift every source range by one line.\n" + ROLLBACK_SOURCE

PROJECT_SOURCES = {
    "ansi.sv": ANSI_SOURCE,
    "non_ansi.sv": NON_ANSI_SOURCE,
    "implicit.sv": IMPLICIT_SOURCE,
    "generate.sv": GENERATE_SOURCE,
    "macro.sv": MACRO_SOURCE,
    "toy.sv": TOY,
    "leaf.sv": LEAF,
    "top.sv": TOP,
    "needs.sv": NEEDS,
}


def line_of(text, needle):
    matches = [number for number, line in enumerate(text.splitlines(), 1)
               if needle in line]
    equal(len(matches), 1, f"fixture line containing {needle!r}")
    return matches[0]


def module_path(name, parameters=None):
    path = module_url(name)
    if parameters:
        path += "?" + urlencode(parameters)
    return path


def source_url(module, parameters=None, kind=None, name=None):
    path = module_url(module)
    if kind is not None:
        path += f"/{kind}/" + quote(name, safe="")
    path += "/source"
    if parameters:
        path += "?" + urlencode(parameters)
    return path


def with_query(path, parameters):
    return path + "?" + urlencode(parameters)


def check_range_shape(range_object, context):
    require(isinstance(range_object, dict),
            f"{context}: source range must be an object or null, got {range_object!r}")
    equal(set(range_object), {"file", "start_line", "end_line"},
          f"{context}: source range fields")
    require(isinstance(range_object["file"], str) and range_object["file"],
            f"{context}: source file must be a nonempty string")
    for key in ("start_line", "end_line"):
        require(type(range_object[key]) is int,
                f"{context}: {key} must be an integer, got {range_object[key]!r}")
    require(1 <= range_object["start_line"] <= range_object["end_line"],
            f"{context}: source line range is unreasonable: {range_object!r}")


def check_range(row, db, file, start, end, context):
    check_range_shape(row["source"], context)
    check_source(row["source"], db, file, start, end, context)


def check_all_endpoints(port, db, module, graph, context, parameters=None):
    """Every graph object's source endpoint matches the graph, byte for byte."""
    graph_path = module_path(module, parameters)
    status, graph_raw = raw_body(port, graph_path)
    equal(status, 200, f"{context}: GET {graph_path} status ({graph_raw!r})")
    equal(raw_body(port, graph_path), (status, graph_raw),
          f"{context}: repeated graph request answers the identical bytes")
    for row in graph["ports"]:
        equal(set(row), {"name", "direction", "bit_width", "source"},
              f"{context}: port {row['name']} fields")
    for row in graph["nets"]:
        equal(set(row), {"name", "data_type", "bit_width", "endpoints", "source"},
              f"{context}: net {row['name']} fields")
    check_range_shape(graph["source"], f"{context}: module source")
    module_endpoint = source_url(module, parameters)
    status, raw = raw_body(port, module_endpoint)
    equal(status, 200, f"{context}: GET {module_endpoint} status ({raw!r})")
    equal(json.loads(raw), graph["source"], f"{context}: module source endpoint")
    require(b'"source":' + raw in graph_raw,
            f"{context}: module source endpoint bytes are the graph's source bytes")
    equal(raw_body(port, module_endpoint), (status, raw),
          f"{context}: repeated module source request answers the identical bytes")
    for kind in ("ports", "nets", "instances", "blocks"):
        names = set()
        for item in graph[kind]:
            name = item["name"]
            require(name not in names, f"{context}: duplicate {kind} name {name!r}")
            names.add(name)
            range_object = item["source"]
            check_range_shape(range_object, f"{context}: {kind} {name} source")
            endpoint = source_url(module, parameters, kind, name)
            status, raw = raw_body(port, endpoint)
            equal(status, 200, f"{context}: GET {endpoint} status ({raw!r})")
            equal(json.loads(raw), range_object,
                  f"{context}: {kind} {name} source endpoint")
            require(b'"source":' + raw in graph_raw,
                    f"{context}: {kind} {name} endpoint bytes are the graph's source bytes")
            equal(raw_body(port, endpoint), (status, raw),
                  f"{context}: repeated {kind} {name} source request answers identical bytes")


def check_schema(db):
    equal(query(db, "PRAGMA user_version"), [(SCHEMA_VERSION,)],
          "SQLite schema version")
    equal(query(db, "PRAGMA foreign_key_check"), [], "SQLite foreign keys")
    for table in ("nets", "module_ports"):
        columns = {row[1]: row for row in query(db, f"PRAGMA table_info({table})")}
        for column in ("file_id", "start_line", "end_line"):
            require(column in columns, f"{table} is missing the {column} column")
            equal(columns[column][2].upper(), "INTEGER", f"{table}.{column} type")
            equal(columns[column][3], 0, f"{table}.{column} is nullable")


def check_ansi(port, db, path):
    graph = get(port, module_url("ansi_ports"))
    check_all_endpoints(port, db, "ansi_ports", graph, "ansi_ports")
    ports = named(graph["ports"], "ansi_ports ports")
    nets = named(graph["nets"], "ansi_ports nets")
    equal(set(ports), {"a", "b"}, "ansi_ports port names")
    equal(set(nets), {"a", "b", "internal_logic", "internal_wire"},
          "ansi_ports net names")
    a = line_of(ANSI_SOURCE, "input logic a,")
    b = line_of(ANSI_SOURCE, "output logic b")
    logic_line = line_of(ANSI_SOURCE, "logic internal_logic;")
    wire_line = line_of(ANSI_SOURCE, "wire internal_wire;")
    for name in ("a", "b"):
        line = a if name == "a" else b
        check_range(ports[name], db, path, line, line, f"ansi port {name}")
        check_range(nets[name], db, path, line, line, f"ansi port net {name}")
    check_range(nets["internal_logic"], db, path, logic_line, logic_line,
                "ansi internal logic")
    check_range(nets["internal_wire"], db, path, wire_line, wire_line,
                "ansi internal wire")


def check_non_ansi(port, db, path):
    graph = get(port, module_url("non_ansi_ports"))
    check_all_endpoints(port, db, "non_ansi_ports", graph, "non_ansi_ports")
    ports = named(graph["ports"], "non_ansi_ports ports")
    nets = named(graph["nets"], "non_ansi_ports nets")
    equal(set(ports), {"a", "b"}, "non_ansi_ports port names")
    equal(set(nets), {"a", "b", "internal_logic", "internal_wire"},
          "non_ansi_ports net names")
    a = line_of(NON_ANSI_SOURCE, "input logic a;")
    b = line_of(NON_ANSI_SOURCE, "output logic b;")
    wire_line = line_of(NON_ANSI_SOURCE, "wire internal_wire;")
    logic_line = line_of(NON_ANSI_SOURCE, "logic internal_logic;")
    for name in ("a", "b"):
        line = a if name == "a" else b
        check_range(ports[name], db, path, line, line, f"non-ANSI port {name}")
        check_range(nets[name], db, path, line, line, f"non-ANSI port net {name}")
    check_range(nets["internal_wire"], db, path, wire_line, wire_line,
                "non-ANSI internal wire")
    check_range(nets["internal_logic"], db, path, logic_line, logic_line,
                "non-ANSI internal logic")


def check_implicit(port, db, path):
    graph = get(port, module_url("implicit_net"))
    check_all_endpoints(port, db, "implicit_net", graph, "implicit_net")
    ports = named(graph["ports"], "implicit_net ports")
    nets = named(graph["nets"], "implicit_net nets")
    equal(set(ports), {"a", "b"}, "implicit_net port names")
    equal(set(nets), {"a", "b", "implicit_signal"}, "implicit_net net names")
    use_line = line_of(IMPLICIT_SOURCE, "assign implicit_signal = a;")
    check_range(nets["implicit_signal"], db, path, use_line, use_line,
                "implicit net use line")
    a = line_of(IMPLICIT_SOURCE, "input logic a,")
    b = line_of(IMPLICIT_SOURCE, "output logic b")
    check_range(nets["a"], db, path, a, a, "implicit_net port net a")
    check_range(nets["b"], db, path, b, b, "implicit_net port net b")


def check_generate(port, db, path):
    graph = get(port, module_url("generate_net"))
    check_all_endpoints(port, db, "generate_net", graph, "generate_net")
    nets = named(graph["nets"], "generate_net nets")
    equal(set(nets), {"a", "b", "g[0].generated_wire", "g[1].generated_wire"},
          "generate_net net names")
    declaration = line_of(GENERATE_SOURCE, "logic generated_wire;")
    for name in ("g[0].generated_wire", "g[1].generated_wire"):
        check_range(nets[name], db, path, declaration, declaration,
                    f"generate net {name}")
    assign = line_of(GENERATE_SOURCE, "assign generated_wire = a[i];")
    final = line_of(GENERATE_SOURCE, "assign b = g[0].generated_wire;")
    equal({row["source"]["start_line"] for row in graph["blocks"]}, {assign, final},
          "generate block source lines")


def check_macro(port, db, path):
    graph = get(port, module_url("macro_ports"))
    check_all_endpoints(port, db, "macro_ports", graph, "macro_ports")
    ports = named(graph["ports"], "macro_ports ports")
    nets = named(graph["nets"], "macro_ports nets")
    equal(set(ports), {"mp_in", "mp_out"}, "macro_ports port names")
    equal(set(nets), {"mp_in", "mp_out", "mp_mid"}, "macro_ports net names")
    port_call = line_of(MACRO_SOURCE, "`MACRO_PORT(mp_in),")
    out_line = line_of(MACRO_SOURCE, "output logic mp_out")
    net_call = line_of(MACRO_SOURCE, "`MACRO_NET(mp_mid)")
    check_range(ports["mp_in"], db, path, port_call, port_call,
                "macro-generated port")
    check_range(nets["mp_in"], db, path, port_call, port_call,
                "macro-generated port net")
    check_range(ports["mp_out"], db, path, out_line, out_line,
                "ordinary port beside a macro port")
    check_range(nets["mp_out"], db, path, out_line, out_line,
                "ordinary net beside a macro net")
    check_range(nets["mp_mid"], db, path, net_call, net_call,
                "macro-generated net")


def check_top(port, db, path):
    graph = get(port, module_url("top"))
    check_all_endpoints(port, db, "top", graph, "top")
    ports = named(graph["ports"], "top ports")
    nets = named(graph["nets"], "top nets")
    instances = named(graph["instances"], "top instances")
    equal(set(ports), {"clk", "in", "out"}, "top port names")
    equal(set(instances), {"u_default", "u_wide", "g[0].g_toy", "g[1].g_toy"},
          "top instance names")
    require({"g[0].g_net", "g[1].g_net"} <= set(nets),
            f"top generated net names are missing: {sorted(nets)!r}")
    clk = line_of(TOP, "input logic clk,")
    inp = line_of(TOP, "input logic [1:0] in,")
    out = line_of(TOP, "output logic [1:0] out")
    q_line = line_of(TOP, "logic [1:0] q;")
    g_net_line = line_of(TOP, "logic g_net;")
    g_assign_line = line_of(TOP, "assign g_net = in[i];")
    g_instance_line = line_of(TOP, "toy g_toy(.a(g_net), .b());")
    ff_line = line_of(TOP, "always_ff @(posedge clk) q <= in;")
    out_assign_line = line_of(TOP, "assign out = q;")
    for name, line in (("clk", clk), ("in", inp), ("out", out)):
        check_range(ports[name], db, path, line, line, f"top port {name}")
        check_range(nets[name], db, path, line, line, f"top port net {name}")
    check_range(nets["q"], db, path, q_line, q_line, "top internal q")
    for name in ("g[0].g_net", "g[1].g_net"):
        check_range(nets[name], db, path, g_net_line, g_net_line, f"top {name}")
    for name, line in (("u_default", line_of(TOP, "leaf u_default();")),
                       ("u_wide", line_of(TOP, "leaf #(.W(4)) u_wide();")),
                       ("g[0].g_toy", g_instance_line),
                       ("g[1].g_toy", g_instance_line)):
        check_range(instances[name], db, path, line, line, f"top instance {name}")
    equal({row["source"]["start_line"] for row in graph["blocks"]},
          {g_assign_line, ff_line, out_assign_line}, "top block source lines")
    names = [row["name"] for row in graph["blocks"]]
    require(any("@" in name for name in names),
            f"top fixtures need a block name with a URL-special character: {names!r}")
    require(any(":" in name for name in names),
            f"top fixtures need a repeated block name with an ordinal: {names!r}")


def check_leaf_variants(port, db, path):
    default = get(port, module_path("leaf"))
    explicit = get(port, module_path("leaf", {"W": "1"}))
    wide = get(port, module_path("leaf", {"W": "4"}))
    check_all_endpoints(port, db, "leaf", default, "leaf default")
    check_all_endpoints(port, db, "leaf", explicit, "leaf explicit W=1", {"W": "1"})
    check_all_endpoints(port, db, "leaf", wide, "leaf W=4", {"W": "4"})
    din = line_of(LEAF, "input logic din,")
    dout = line_of(LEAF, "output logic dout")
    small_w = line_of(LEAF, "logic small_w;")
    big_w = line_of(LEAF, "logic [W-1:0] big_w;")
    u_small = line_of(LEAF, "toy u_small();")
    u_big = line_of(LEAF, "toy u_big();")
    small_assign = line_of(LEAF, "assign small_w = din;")
    small_out = line_of(LEAF, "assign dout = small_w;")
    big_assign = line_of(LEAF, "assign big_w = din;")
    big_out = line_of(LEAF, "assign dout = big_w[0];")
    for graph, label in ((default, "leaf default"), (explicit, "leaf W=1")):
        ports = named(graph["ports"], f"{label} ports")
        nets = named(graph["nets"], f"{label} nets")
        instances = named(graph["instances"], f"{label} instances")
        equal(set(ports), {"din", "dout"}, f"{label} port names")
        require("narrow.small_w" in nets and "big.big_w" not in nets,
                f"{label}: expected only the W=1 generate branch: {sorted(nets)!r}")
        require("narrow.u_small" in instances and "big.u_big" not in instances,
                f"{label}: expected only the W=1 instance: {sorted(instances)!r}")
        check_range(ports["din"], db, path, din, din, f"{label} port din")
        check_range(ports["dout"], db, path, dout, dout, f"{label} port dout")
        check_range(nets["narrow.small_w"], db, path, small_w, small_w,
                    f"{label} narrow net")
        check_range(instances["narrow.u_small"], db, path, u_small, u_small,
                    f"{label} narrow instance")
        equal({row["source"]["start_line"] for row in graph["blocks"]},
              {small_assign, small_out}, f"{label} block source lines")
    wide_ports = named(wide["ports"], "leaf W=4 ports")
    wide_nets = named(wide["nets"], "leaf W=4 nets")
    wide_instances = named(wide["instances"], "leaf W=4 instances")
    equal(set(wide_ports), {"din", "dout"}, "leaf W=4 port names")
    require("big.big_w" in wide_nets and "narrow.small_w" not in wide_nets,
            f"leaf W=4: expected only the W=4 generate branch: {sorted(wide_nets)!r}")
    require("big.u_big" in wide_instances and "narrow.u_small" not in wide_instances,
            f"leaf W=4: expected only the W=4 instance: {sorted(wide_instances)!r}")
    check_range(wide_ports["din"], db, path, din, din, "leaf W=4 port din")
    check_range(wide_ports["dout"], db, path, dout, dout, "leaf W=4 port dout")
    check_range(wide_nets["big.big_w"], db, path, big_w, big_w, "leaf W=4 big net")
    check_range(wide_instances["big.u_big"], db, path, u_big, u_big,
                "leaf W=4 big instance")
    equal({row["source"]["start_line"] for row in wide["blocks"]},
          {big_assign, big_out}, "leaf W=4 block source lines")
    # An object of one variant is absent from the other and from the default.
    expect_error(port, db, source_url("leaf", {"W": "1"}, "nets", "big.big_w"), 404,
                 "W=1 variant lacks big.big_w")
    expect_error(port, db, source_url("leaf", {"W": "4"}, "nets", "narrow.small_w"), 404,
                 "W=4 variant lacks narrow.small_w")
    expect_error(port, db, source_url("leaf", None, "nets", "big.big_w"), 404,
                 "default variant lacks big.big_w")
    expect_error(port, db, source_url("leaf", {"W": "4"}, "instances", "narrow.u_small"),
                 404, "W=4 variant lacks narrow.u_small")
    expect_error(port, db, source_url("leaf", {"W": "1"}, "instances", "big.u_big"),
                 404, "W=1 variant lacks big.u_big")


def test_source_ranges(executable):
    with tempfile.TemporaryDirectory(prefix="live-schematic-source-ranges-") as directory:
        cwd = Path(directory).resolve()
        paths = {}
        for name, text in PROJECT_SOURCES.items():
            paths[name] = cwd / name
            paths[name].write_text(text, encoding="utf-8")
        manifest = cwd / "project.f"
        manifest.write_text("".join(f"{name}\n" for name in PROJECT_SOURCES),
                            encoding="utf-8")
        db = cwd / "project.db"
        with service(executable, cwd, manifest, db) as port:
            check_schema(db)
            warm(port, "top", "ansi_ports", "non_ansi_ports", "implicit_net",
                 "generate_net", "macro_ports")
            check_ansi(port, db, paths["ansi.sv"])
            check_non_ansi(port, db, paths["non_ansi.sv"])
            check_implicit(port, db, paths["implicit.sv"])
            check_generate(port, db, paths["generate.sv"])
            check_macro(port, db, paths["macro.sv"])
            check_top(port, db, paths["top.sv"])
            check_leaf_variants(port, db, paths["leaf.sv"])

            # The variant query has the same 400/404 semantics on every new endpoint.
            default_leaf = get(port, module_url("leaf"))
            block_name = default_leaf["blocks"][0]["name"]
            leaf_paths = (
                source_url("leaf"),
                source_url("leaf", None, "ports", "din"),
                source_url("leaf", None, "nets", "narrow.small_w"),
                source_url("leaf", None, "instances", "narrow.u_small"),
                source_url("leaf", None, "blocks", block_name),
            )
            for path in leaf_paths:
                expect_error(port, db, with_query(path, {"Z": "1"}), 400,
                             f"unknown parameter name on {path}")
                expect_error(port, db, with_query(path, {"W": "16"}), 404,
                             f"absent variant on {path}")

            # An analysis failure is 422 on all five endpoints too.
            for path in (
                source_url("needs"),
                source_url("needs", None, "ports", "rin"),
                source_url("needs", None, "nets", "rin"),
                source_url("needs", None, "instances", "u_missing"),
                source_url("needs", None, "blocks", "missing"),
            ):
                expect_error(port, db, path, 422, f"analysis failure on {path}")

            # Unknown modules and unknown objects answer 404 and write nothing.
            for path in (
                source_url("absent"),
                source_url("absent", {"W": "4"}, "ports", "p"),
                source_url("top", None, "ports", "missing"),
                source_url("top", None, "nets", "missing"),
                source_url("top", None, "blocks", "missing"),
                source_url("top", None, "instances", "missing"),
            ):
                expect_error(port, db, path, 404, f"unknown source target {path}")
            equal(query(db, "PRAGMA foreign_key_check"), [], "source queries keep keys valid")


def test_null_source_ranges(executable):
    with tempfile.TemporaryDirectory(prefix="live-schematic-null-source-") as directory:
        cwd = Path(directory).resolve()
        source = cwd / "nullable.sv"
        source.write_text(NULLABLE_SOURCE, encoding="utf-8")
        manifest = cwd / "project.f"
        manifest.write_text("nullable.sv\n", encoding="utf-8")
        db = cwd / "project.db"
        with service(executable, cwd, manifest, db) as port:
            graph = warm(port, "nullable")[0]
            check_schema(db)
            check_all_endpoints(port, db, "nullable", graph, "nullable before nulling")
            a = line_of(NULLABLE_SOURCE, "input logic a,")
            b = line_of(NULLABLE_SOURCE, "output logic b")
            mid = line_of(NULLABLE_SOURCE, "logic mid;")
            check_range(named(graph["ports"], "nullable ports")["a"],
                        db, source, a, a, "nullable port a before nulling")
            check_range(named(graph["nets"], "nullable nets")["mid"],
                        db, source, mid, mid, "nullable net mid before nulling")
            # Slang gives every RTL object a location, so make the nullable
            # schema state explicit: a port and a net lose their source columns.
            with closing(sqlite3.connect(db)) as conn, conn:
                module_id = conn.execute(
                    "SELECT id FROM modules WHERE name = 'nullable' AND is_default = 1"
                ).fetchone()[0]
                for table, name in (("module_ports", "a"), ("nets", "mid")):
                    cursor = conn.execute(
                        f"UPDATE {table} SET file_id = NULL, start_line = NULL, end_line = NULL "
                        "WHERE module_id = ? AND name = ?", (module_id, name))
                    equal(cursor.rowcount, 1, f"nulling {table}.{name} source columns")
            before = snapshot(db)
            status, raw = raw_body(port, module_url("nullable"))
            equal(status, 200, f"GET nullable with null ranges ({raw!r})")
            equal(raw_body(port, module_url("nullable")), (status, raw),
                  "null-range graph repeated bytes")
            equal(snapshot(db), before, "reading null ranges does not write the database")
            graph = json.loads(raw)
            ports = named(graph["ports"], "nullable ports after nulling")
            nets = named(graph["nets"], "nullable nets after nulling")
            equal(ports["a"]["source"], None, "port without a location has source null")
            equal(nets["mid"]["source"], None, "net without a location has source null")
            require(raw.count(b'"source":null') >= 2,
                    f"the graph must serialize each missing range as null: {raw!r}")
            check_range(ports["b"], db, source, b, b, "nullable port b keeps its range")
            check_range(nets["a"], db, source, a, a, "nullable net a keeps its range")
            check_range(nets["b"], db, source, b, b, "nullable net b keeps its range")
            # A null range is a missing source target, so its endpoint is 404.
            expect_error(port, db, source_url("nullable", None, "ports", "a"), 404,
                         "port source endpoint with null range")
            expect_error(port, db, source_url("nullable", None, "nets", "mid"), 404,
                         "net source endpoint with null range")
            equal(get(port, source_url("nullable", None, "ports", "b")),
                  ports["b"]["source"], "port source endpoint beside a null range")


def test_source_write_failure_rollback(executable):
    with tempfile.TemporaryDirectory(prefix="live-schematic-source-rollback-") as directory:
        cwd = Path(directory).resolve()
        source = cwd / "rollback.sv"
        source.write_text(ROLLBACK_SOURCE, encoding="utf-8")
        manifest = cwd / "project.f"
        manifest.write_text("rollback.sv\n", encoding="utf-8")
        db = cwd / "project.db"
        with service(executable, cwd, manifest, db) as port:
            graph = get(port, module_url("rollback_top"))
            check_all_endpoints(port, db, "rollback_top", graph,
                                "rollback_top before the edit")
            check_range(named(graph["ports"], "rollback ports")["a"],
                        db, source, 2, 2, "initial rollback port a")
            check_range(named(graph["nets"], "rollback nets")["mid"],
                        db, source, 5, 5, "initial rollback net mid")
        advance_mtime(source, ROLLBACK_SHIFTED)
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute("""
                CREATE TRIGGER fail_port_insert BEFORE INSERT ON module_ports
                BEGIN
                    SELECT RAISE(ABORT, 'fixture module_ports write failure');
                END
            """)
            equal(conn.execute(
                "SELECT COUNT(*) FROM sqlite_master "
                "WHERE type = 'trigger' AND name = 'fail_port_insert'").fetchone(), (1,),
                "module_ports failure trigger created")
        with service(executable, cwd, manifest, db) as port:
            before = snapshot(db)
            expect_error(port, db, module_url("rollback_top"), 500,
                         "module_ports write failure")
            equal(snapshot(db), before,
                  "module_ports write failure rolls back the whole publish")
            equal(query(db, "SELECT p.name, p.start_line, p.end_line FROM module_ports p "
                            "JOIN modules m ON m.id = p.module_id "
                            "WHERE m.name = 'rollback_top' ORDER BY p.name"),
                  [("a", 2, 2), ("b", 3, 3)],
                  "failed publish keeps the old port source columns")
            equal(query(db, "SELECT n.name, n.start_line, n.end_line FROM nets n "
                            "JOIN modules m ON m.id = n.module_id "
                            "WHERE m.name = 'rollback_top' ORDER BY n.name"),
                  [("a", 2, 2), ("b", 3, 3), ("mid", 5, 5)],
                  "failed publish keeps the old net source columns")
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute("DROP TRIGGER fail_port_insert")
        with service(executable, cwd, manifest, db) as port:
            recovered = get(port, module_url("rollback_top"))
            check_all_endpoints(port, db, "rollback_top", recovered,
                                "rollback_top after the retry")
            ports = named(recovered["ports"], "recovered rollback ports")
            nets = named(recovered["nets"], "recovered rollback nets")
            check_range(ports["a"], db, source, 3, 3, "shifted rollback port a")
            check_range(ports["b"], db, source, 4, 4, "shifted rollback port b")
            check_range(nets["mid"], db, source, 6, 6, "shifted rollback net mid")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--executable", required=True, type=Path)
    executable = parser.parse_args().executable.resolve()
    test_source_ranges(executable)
    test_null_source_ranges(executable)
    test_source_write_failure_rollback(executable)
    print("source range and endpoint tests passed")


if __name__ == "__main__":
    main()
