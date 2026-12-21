#!/usr/bin/env python3
"""Exercise complex hierarchy, generate elaboration, and flattened graph names.

The fixture elaborates one module body with a named generate loop, an if
generate, an unnamed generate loop, nested named generate loops, a named
generate loop with local state and an always_ff, and a two-element instance
array. Every assertion compares concrete names, widths, endpoints, or status
codes so a missing or renamed object fails the test.
"""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3
import tempfile
from http.client import HTTPConnection
from urllib.parse import quote

from test_reparse import advance_mtime, restart
from test_signal_analysis import expect_version
from test_startup_query import check_source, equal, get, named, require, service, snapshot


LEAF = """module leaf(input logic a, output logic b);
    assign b = a;
endmodule
"""

TOP = """module top(input logic [1:0] in, output logic [1:0] out);
    logic [1:0] mid;
    for (genvar i = 0; i < 2; i++) begin : g
        logic tmp;
        assign tmp = in[i];
        leaf u(.a(tmp), .b(mid[i]));
    end
    if (1) begin : h
        leaf v(.a(mid[0]), .b(out[0]));
    end
    for (genvar j = 0; j < 2; j++) begin
        leaf w(.a(mid[j]), .b(out[j]));
    end
    for (genvar k = 0; k < 2; k++) begin : outer
        for (genvar n = 0; n < 2; n++) begin : inner
            leaf nested(.a(mid[0]), .b(out[1]));
        end
    end
    for (genvar c = 0; c < 2; c++) begin : d
        logic clk_g;
        logic q;
        always_ff @(posedge clk_g) q <= in[0];
    end
    leaf arr [1:0] (.a(in[0]), .b(out[1]));
endmodule
"""

# A plain module-body instance keeps the pre-generate endpoint behavior.
PLAIN = """module plain(input logic din, output logic dout);
    leaf p(.a(din), .b(dout));
endmodule
"""

G_LOOP = "for (genvar i = 0; i < 2; i++) begin : g"
TOP_REDUCED = TOP.replace(G_LOOP, "for (genvar i = 0; i < 1; i++) begin : g")
require(TOP_REDUCED != TOP, "the reduced fixture must shrink the g loop bound")

GRAPH = "/api/modules/"
NESTED_NAMES = {f"outer[{k}].inner[{n}].nested" for k in (0, 1) for n in (0, 1)}
UNNAMED = re.compile(r"(genblk\d+)\[([01])\]\.w")
SCHEMA_TABLES = {
    "source_files", "modules", "instances", "nets", "module_ports", "net_endpoints",
    "clock_domains", "functional_blocks", "block_accesses", "block_enables",
    "logic_blocks", "logic_block_members", "module_layouts", "module_declarations",
    "module_inputs", "analysis_config",
}
SCHEMA_COLUMNS = {
    "modules": {"id", "name", "parameters", "is_default", "file_id", "start_line", "end_line"},
    "instances": {"id", "module_id", "name", "kind", "parent_instance_id", "target_module_name",
                  "target_module_id", "file_id", "start_line", "end_line",
                  "target_parameters"},
    "nets": {"id", "module_id", "name", "data_type", "bit_width",
             "file_id", "start_line", "end_line"},
    "module_ports": {"module_id", "name", "direction", "net_id",
                     "file_id", "start_line", "end_line"},
    "functional_blocks": {"id", "module_id", "name", "kind", "file_id", "start_line", "end_line",
                          "domain_id"},
    "clock_domains": {"id", "module_id", "clock", "edge", "reset", "reset_edge",
                      "reset_kind"},
    "logic_blocks": {"id", "module_id", "name"},
    "module_layouts": {"module_name", "parameters", "layout_json", "updated_at"},
}


def line_of(text, needle):
    matches = [number for number, line in enumerate(text.splitlines(), 1) if needle in line]
    equal(len(matches), 1, f"fixture line containing {needle!r}")
    return matches[0]


def query(db, statement, args=()):
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        return conn.execute(statement, args).fetchall()


def graph_url(name):
    return GRAPH + name


def instance_url(name):
    return f"{GRAPH}top/instances/{quote(name, safe='')}/source"


def endpoints(net):
    require(isinstance(net["endpoints"], list), f"{net['name']} endpoints must be an array")
    for row in net["endpoints"]:
        equal(set(row), {"instance", "port", "role"}, f"{net['name']} endpoint fields")
    return Counter((row["instance"], row["port"], row["role"]) for row in net["endpoints"])


def access_key(block):
    return tuple(sorted((row["net"], row["role"]) for row in block["accesses"]))


def source_key(location):
    return json.dumps(location, sort_keys=True)


def check_schema(db):
    expect_version(db)
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        tables = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'")}
        # sqlite_sequence is SQLite's internal AUTOINCREMENT bookkeeping table;
        # it appears only when a table opts into AUTOINCREMENT.
        tables.discard("sqlite_sequence")
        equal(tables, SCHEMA_TABLES, "schema tables are unchanged")
        for table, expected in SCHEMA_COLUMNS.items():
            columns = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
            equal(columns, expected, f"{table} columns are unchanged")
        equal(conn.execute("PRAGMA foreign_key_check").fetchall(), [], "SQLite foreign keys")


def unnamed_instances(names):
    """Return {genblkN[index].w: base} for the two unnamed generate instances."""
    matched = {}
    for name in names:
        match = UNNAMED.fullmatch(name)
        if not match:
            continue
        require(name not in matched, f"duplicate unnamed generate instance {name!r}")
        matched[name] = match.group(1)
    equal(len(matched), 2, "unnamed generate instance count")
    equal(len(set(matched.values())), 1, "unnamed generate block array name")
    equal({UNNAMED.fullmatch(name).group(2) for name in matched}, {"0", "1"},
          "unnamed generate indexes")
    return matched


def expected_names(g_iterations, unnamed):
    instances = {"h.v", "arr[0]", "arr[1]", *NESTED_NAMES, *unnamed}
    instances |= {f"g[{index}].u" for index in range(g_iterations)}
    nets = {"in", "out", "mid", "d[0].clk_g", "d[0].q", "d[1].clk_g", "d[1].q"}
    nets |= {f"g[{index}].tmp" for index in range(g_iterations)}
    return instances, nets


def check_ports(graph):
    ports = named(graph["ports"], "top ports")
    equal({name: (row["direction"], row["bit_width"]) for name, row in ports.items()},
          {"in": ("input", 2), "out": ("output", 2)}, "top port names, directions, and widths")


def check_instances(port, db, top_source, graph, g_iterations, unnamed):
    instances = named(graph["instances"], "top instances")
    expected, _ = expected_names(g_iterations, unnamed)
    equal(set(instances), expected, "top instance names")
    equal(len(graph["instances"]), len(expected), "top instance total")
    statement_lines = {
        "g[0].u": line_of(TOP, "leaf u("),
        "h.v": line_of(TOP, "leaf v("),
        "arr[0]": line_of(TOP, "leaf arr [1:0]"),
        "arr[1]": line_of(TOP, "leaf arr [1:0]"),
    }
    if g_iterations > 1:
        statement_lines["g[1].u"] = line_of(TOP, "leaf u(")
    for name in unnamed:
        statement_lines[name] = line_of(TOP, "leaf w(")
    for name in NESTED_NAMES:
        statement_lines[name] = line_of(TOP, "leaf nested(")
    for name in expected:
        row = instances[name]
        equal(row["target"], "leaf", f"{name} target")
        equal(row["parameters"], {}, f"{name} parameter mapping")
        equal(get(port, instance_url(name)), row["source"], f"{name} /source response")
        line = statement_lines[name]
        check_source(row["source"], db, top_source, line, line, f"{name} source")
    if g_iterations > 1:
        equal(instances["g[0].u"]["source"], instances["g[1].u"]["source"],
              "g iterations share the instantiation source range")
    equal(instances["arr[0]"]["source"], instances["arr[1]"]["source"],
          "instance array elements share the instantiation source range")
    equal(len({source_key(instances[name]["source"]) for name in NESTED_NAMES}), 1,
          "nested generate iterations share the instantiation source range")
    equal(len({source_key(instances[name]["source"]) for name in unnamed}), 1,
          "unnamed generate iterations share the instantiation source range")
    return instances


def check_nets(graph, g_iterations):
    nets = named(graph["nets"], "top nets")
    expected = expected_names(g_iterations, set())[1]
    equal(set(nets), expected, "top net names")
    equal(len(graph["nets"]), len(expected), "top net total")
    equal((nets["in"]["bit_width"], nets["mid"]["bit_width"], nets["out"]["bit_width"]),
          (2, 2, 2), "module-level net widths")
    require(re.fullmatch(r"(wire )?logic\[1:0\]", nets["in"]["data_type"]),
            f"in data type is a packed two-bit logic: {nets['in']['data_type']!r}")
    equal(nets["mid"]["data_type"], "logic[1:0]", "mid data type")
    equal(nets["out"]["data_type"], "logic[1:0]", "out data type")
    generated = {f"g[{index}].tmp" for index in range(g_iterations)}
    generated |= {"d[0].clk_g", "d[0].q", "d[1].clk_g", "d[1].q"}
    for name in sorted(generated):
        equal(nets[name]["bit_width"], 1, f"{name} bit width")
        equal(nets[name]["data_type"], "logic", f"{name} data type")
        # A layout is a whole-module document now, so a net carries none.
        equal(set(nets[name]), {"name", "data_type", "bit_width", "endpoints", "source"},
              f"{name} net fields")
    return nets


def check_endpoints(graph, g_iterations, unnamed):
    nets = named(graph["nets"], "top nets")
    mid = Counter({("h.v", "a", "consumer"): 1})
    out = Counter({("h.v", "b", "driver"): 1, ("arr[0]", "b", "driver"): 1,
                   ("arr[1]", "b", "driver"): 1})
    for name in unnamed:
        mid[(name, "a", "consumer")] += 1
        out[(name, "b", "driver")] += 1
    for name in NESTED_NAMES:
        mid[(name, "a", "consumer")] += 1
        out[(name, "b", "driver")] += 1
    for index in range(g_iterations):
        mid[(f"g[{index}].u", "b", "driver")] += 1
    expected = {
        "in": Counter({("arr[0]", "a", "consumer"): 1, ("arr[1]", "a", "consumer"): 1}),
        "mid": mid,
        "out": out,
    }
    for name, counter in expected.items():
        equal(endpoints(nets[name]), counter, f"{name} endpoints")
    temporary = {f"g[{index}].tmp" for index in range(g_iterations)}
    for index in range(g_iterations):
        name = f"g[{index}].tmp"
        equal(endpoints(nets[name]), Counter({(f"g[{index}].u", "a", "consumer"): 1}),
              f"{name} endpoints")
    connected = set(expected) | temporary
    others = set(nets) - connected
    equal(others, {"d[0].clk_g", "d[0].q", "d[1].clk_g", "d[1].q"},
          "nets without instance connections")
    for name in others:
        equal(endpoints(nets[name]), Counter(), f"{name} endpoints")


def check_blocks(db, top_source, graph, g_iterations):
    blocks = graph["blocks"]
    require(isinstance(blocks, list), "blocks must be an array")
    names = [block["name"] for block in blocks]
    equal(len(names), len(set(names)), "functional block names are unique")
    assigns = [block for block in blocks if block["kind"] == "assign"]
    processes = [block for block in blocks if block["kind"] == "always_ff"]
    equal(Counter(block["kind"] for block in blocks),
          Counter({"assign": g_iterations, "always_ff": 2}), "functional block kinds")

    assign_source = line_of(TOP, "assign tmp = in[i];")
    assign_expected = Counter()
    for index in range(g_iterations):
        assign_expected[((f"g[{index}].tmp", "write"), ("in", "read"))] += 1
    equal(Counter(access_key(block) for block in assigns), assign_expected,
          "generate assign read/write accesses")
    require(all(block["domain_id"] is None for block in assigns),
            "generate assigns are combinational")
    equal(len({source_key(block["source"]) for block in assigns}), 1,
          "generate assign iterations share the source range")
    for block in assigns:
        check_source(block["source"], db, top_source, assign_source, assign_source,
                     f"{block['name']} source")
        require(block["name"].startswith("assign@"), f"unexpected assign name {block['name']!r}")

    process_source = line_of(TOP, "always_ff @(posedge clk_g) q <= in[0];")
    always_expected = Counter()
    for index in range(2):
        always_expected[((f"d[{index}].q", "write"), ("in", "read"))] += 1
    equal(Counter(access_key(block) for block in processes), always_expected,
          "generate always_ff read/write accesses")
    equal(sorted(block["domain_id"] for block in processes),
          ["d[0].clk_g:posedge", "d[1].clk_g:posedge"], "always_ff clock domains")
    equal(len({source_key(block["source"]) for block in processes}), 1,
          "generate always_ff iterations share the source range")
    for block in processes:
        check_source(block["source"], db, top_source, process_source, process_source,
                     f"{block['name']} source")
        require(block["name"].startswith("always_ff@"),
                f"unexpected always_ff name {block['name']!r}")

    # Repeated generate syntax uses ordinals, not duplicate hashes.
    for prefix, group in (("assign", assigns), ("always_ff", processes)):
        generated = sorted(block["name"] for block in group)
        require(re.fullmatch(rf"{prefix}@\d+", generated[0]),
                f"unexpected {prefix} block name {generated[0]!r}")
        equal(generated[1:],
              [generated[0] + f":{ordinal}" for ordinal in range(2, len(generated) + 1)],
              f"{prefix} block ordinals in repeated generate iterations")

    domains = graph["domains"]
    require(isinstance(domains, list), "domains must be an array")
    equal(len(domains), 2, "clock domain total")
    ids = [row["id"] for row in domains]
    equal(len(ids), len(set(ids)), "clock domain ids are unique")
    nets = named(graph["nets"], "top nets")
    for row in domains:
        equal(row["id"], row["clock"] + ':posedge', f"{row['id']} domain id")
        require(row["clock"] in nets, f"{row['id']} clock net is published")
        equal((row["edge"], row["reset"], row["reset_kind"], row["reset_edge"]),
              ("posedge", None, None, None), f"{row['id']} domain shape")
    equal(set(ids), {"d[0].clk_g:posedge", "d[1].clk_g:posedge"}, "clock domain ids")


def check_database_rows(db, module, graph):
    """Every published graph object has exactly one default-variant row."""
    for table, field in (("instances", "instances"), ("nets", "nets"),
                         ("functional_blocks", "blocks")):
        stored = [row[0] for row in query(db, f"""
            SELECT t.name FROM {table} t JOIN modules m ON m.id = t.module_id
            WHERE m.name = ? AND m.is_default = 1
        """, (module,))]
        equal(len(stored), len(set(stored)), f"{module} {table} rows are unique")
        graph_names = [row["name"] for row in graph[field]]
        equal(len(graph_names), len(set(graph_names)), f"{module} graph {field} names are unique")
        equal(set(stored), set(graph_names), f"{module} {table} rows match the graph")
        equal(len(stored), len(graph_names), f"{module} {table} row count")


# One opaque whole-canvas document per module variant.  Reparses neither read
# nor rewrite module_layouts, so the document must survive both of them.
TOP_DOCUMENT = {"nodes": [{"id": "g[0].u", "at": [1, 2]},
                          {"id": "outer[1].inner[1].nested", "at": [5, 6]}],
                "wires": [{"points": [[9, 10]]}],
                "note": "hierarchical names are just text"}


def set_document(db, module, document):
    """Store the document of every published variant of ``module`` directly."""
    stored = json.dumps(document)
    with closing(sqlite3.connect(db)) as conn, conn:
        variants = [row[0] for row in conn.execute(
            "SELECT parameters FROM modules WHERE name = ? ORDER BY parameters", (module,))]
        require(variants, f"{module} is not published, so it has no layout variant")
        for parameters in variants:
            conn.execute(
                "INSERT INTO module_layouts(module_name,parameters,layout_json,updated_at) "
                "VALUES(?, ?, ?, strftime('%s','now')) "
                "ON CONFLICT(module_name,parameters) DO UPDATE "
                "SET layout_json = excluded.layout_json",
                (module, parameters, stored))
        equal([(row[0], row[1]) for row in conn.execute(
            "SELECT parameters, layout_json FROM module_layouts "
            "WHERE module_name = ? ORDER BY parameters", (module,))],
              [(parameters, stored) for parameters in variants],
              f"every {module} variant carries the fixture document")


def stored_documents(db):
    """{(module, parameters): document} of the whole module_layouts table."""
    return {(module, parameters): json.loads(text) for module, parameters, text in query(
        db, "SELECT module_name, parameters, layout_json FROM module_layouts "
            "ORDER BY module_name, parameters")}


def check_document(port, db, document, context):
    graph = get(port, graph_url("top"))
    equal(graph["layout"], document, f"{context}: the top layout document")
    equal(read_document(port, "top"), document,
          f"{context}: the top document through the dedicated endpoint")
    equal(stored_documents(db), {("top", "{}"): document},
          f"{context}: the stored top document, keyed by variant")
    return graph


def make_request(port, method, path, body=None):
    """Issue one REST call; returns (status, decoded body)."""
    with closing(HTTPConnection("127.0.0.1", port, timeout=5)) as conn:
        payload = None if body is None else json.dumps(body)
        headers = {} if payload is None else {"Content-Type": "application/json"}
        conn.request(method, path, body=payload, headers=headers)
        response = conn.getresponse()
        raw = response.read()
        status = response.status
    require(raw, f"{method} {path} returned an empty body")
    return status, json.loads(raw)


def read_document(port, module):
    return make_request(port, "GET", f"{GRAPH}{module}/layout")[1]


def expect_missing_instance(port, db, name):
    before = snapshot(db)
    data = get(port, instance_url(name), expected_status=404)
    equal(set(data), {"error"}, f"unknown instance {name!r}: error response shape")
    require(isinstance(data["error"], str) and data["error"].strip(),
            f"unknown instance {name!r}: missing error diagnostic in {data!r}")
    equal(snapshot(db), before, f"unknown instance {name!r} preserves the database snapshot")


def check_initial(port, db, top_source, leaf_source, plain_source):
    graph = get(port, graph_url("top"))
    equal(graph["name"], "top", "top module name")
    equal(graph["parameters"], {}, "top module parameters")
    check_source(graph["source"], db, top_source, 1, len(TOP.splitlines()), "top module source")
    equal(get(port, graph_url("top") + "/source"), graph["source"], "top /source response")
    check_ports(graph)

    # Submodule internals stay in their own graph and are never expanded into top.
    leaf = get(port, graph_url("leaf"))
    equal(leaf["name"], "leaf", "leaf module name")
    check_source(leaf["source"], db, leaf_source, 1, len(LEAF.splitlines()), "leaf module source")
    equal(get(port, graph_url("leaf") + "/source"), leaf["source"], "leaf /source response")
    equal(leaf["instances"], [], "leaf instances")
    leaf_nets = named(leaf["nets"], "leaf nets")
    equal(set(leaf_nets), {"a", "b"}, "leaf net names")
    equal({name: row["bit_width"] for name, row in leaf_nets.items()}, {"a": 1, "b": 1},
          "leaf net widths")
    equal(Counter(block["kind"] for block in leaf["blocks"]), Counter({"assign": 1}),
          "leaf blocks")

    # A module-body instance keeps the existing endpoint behavior.
    plain = get(port, graph_url("plain"))
    plain_instances = named(plain["instances"], "plain instances")
    equal(set(plain_instances), {"p"}, "module-body instance names")
    equal(get(port, graph_url("plain") + "/instances/p/source"), plain_instances["p"]["source"],
          "module-body instance /source response")
    check_source(plain_instances["p"]["source"], db, plain_source, 2, 2, "plain p source")
    plain_nets = named(plain["nets"], "plain nets")
    equal(endpoints(plain_nets["din"]), Counter({("p", "a", "consumer"): 1}),
          "module-body consumer endpoint")
    equal(endpoints(plain_nets["dout"]), Counter({("p", "b", "driver"): 1}),
          "module-body driver endpoint")

    instances = named(graph["instances"], "top instances")
    unnamed = unnamed_instances(set(instances))
    equal(len(unnamed), 2, "unnamed generate instances")
    check_instances(port, db, top_source, graph, 2, unnamed)
    check_nets(graph, 2)
    check_endpoints(graph, 2, unnamed)
    check_blocks(db, top_source, graph, 2)
    check_database_rows(db, "top", graph)
    check_database_rows(db, "leaf", leaf)
    check_database_rows(db, "plain", plain)
    return unnamed


def check_same_disk(port, db, document):
    """A restart over the unchanged disk reproduces the same graph."""
    return check_document(port, db, document, "restart")


def check_reduced(port, db, top_source, document):
    """Shrinking the loop bound retires only that iteration's objects."""
    graph = check_document(port, db, document, "restart")
    instances = named(graph["instances"], "top instances")
    nets = named(graph["nets"], "top nets")
    matched = unnamed_instances(set(instances))
    expected_instances, expected_nets = expected_names(1, matched)
    equal(set(instances), expected_instances, "instances after the loop-bound change")
    equal(set(nets), expected_nets, "nets after the loop-bound change")
    require("g[1].u" not in instances, "g[1].u must be retired")
    require("g[1].tmp" not in nets, "g[1].tmp must be retired")
    equal(query(db, """
        SELECT COUNT(*) FROM instances i JOIN modules m ON m.id = i.module_id
        WHERE m.name = 'top' AND i.name = 'g[1].u'
    """), [(0,)], "g[1].u database rows are retired")
    equal(query(db, """
        SELECT COUNT(*) FROM nets n JOIN modules m ON m.id = n.module_id
        WHERE m.name = 'top' AND n.name = 'g[1].tmp'
    """), [(0,)], "g[1].tmp database rows are retired")

    check_instances(port, db, top_source, graph, 1, matched)
    check_nets(graph, 1)
    check_endpoints(graph, 1, matched)
    check_blocks(db, top_source, graph, 1)
    check_database_rows(db, "top", graph)
    expect_missing_instance(port, db, "g[1].u")
    return matched


def test_generate_hierarchy(executable):
    with tempfile.TemporaryDirectory(prefix="live-schematic-generate-") as directory:
        cwd = Path(directory).resolve()
        top_source = cwd / "top.sv"
        leaf_source = cwd / "leaf.sv"
        plain_source = cwd / "plain.sv"
        top_source.write_text(TOP, encoding="utf-8")
        leaf_source.write_text(LEAF, encoding="utf-8")
        plain_source.write_text(PLAIN, encoding="utf-8")
        manifest = cwd / "project.f"
        manifest.write_text("top.sv\nleaf.sv\nplain.sv\n", encoding="utf-8")
        db = cwd / "project.db"
        with service(executable, cwd, manifest, db) as port:
            unnamed = check_initial(port, db, top_source, leaf_source, plain_source)
            base = next(iter(unnamed.values()))
            # The document names hierarchical instances as plain text: the
            # backend must not interpret them or tie them to analysed rows.
            require("g[0].u" in named(get(port, graph_url("top"))["instances"], "instances"),
                    "the document fixture names a published instance")
            set_document(db, "top", TOP_DOCUMENT)
            check_document(port, db, TOP_DOCUMENT, "fresh import")

            for name in ("g[2].u", "outer[2].inner[0].nested", f"{base}[2].w", "missing"):
                expect_missing_instance(port, db, name)
            # The only republish path is a restart over the same disk, which
            # must reproduce the same graph and keep the document.
            restart(executable, cwd, manifest, db,
                    lambda live: equal(set(unnamed_instances(
                        set(named(check_same_disk(live, db, TOP_DOCUMENT)["instances"],
                                  "top instances")))),
                                       set(unnamed),
                                       "unnamed generate names are stable after a restart"))
            # Shrinking the loop bound retires only that iteration's objects.
            advance_mtime(top_source, TOP_REDUCED)
            reduced = {}
            restart(executable, cwd, manifest, db,
                    lambda live: reduced.update(names=check_reduced(live, db, top_source,
                                                                   TOP_DOCUMENT)))
            equal(set(reduced["names"]), set(unnamed),
                  "unnamed generate names are stable after the loop-bound change")
        check_schema(db)
        require(db.is_file(), "generate hierarchy queries did not create the database")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--executable", required=True, type=Path)
    executable = parser.parse_args().executable.resolve()
    test_generate_hierarchy(executable)
    print("backend generate hierarchy tests passed")


if __name__ == "__main__":
    main()
