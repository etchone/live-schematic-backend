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
from urllib.parse import quote

from test_reparse import advance_mtime, file_body, post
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
FILE_REPARSE = "/api/reparse/file"
FULL_REPARSE = "/api/reparse"
G_INSTANCE_LAYOUT = {"x": 1, "y": 2}
G_NET_LAYOUT = {"points": [[1, 2], [3, 4]]}
NESTED_LAYOUT = {"x": 5, "y": 6}
ARRAY_LAYOUT = {"x": 7, "y": 8}
CLOCK_LAYOUT = {"points": [[9, 10]]}
NESTED_NAMES = {f"outer[{k}].inner[{n}].nested" for k in (0, 1) for n in (0, 1)}
UNNAMED = re.compile(r"(genblk\d+)\[([01])\]\.w")
SCHEMA_TABLES = {
    "source_files", "modules", "instances", "nets", "module_ports", "net_endpoints",
    "clock_domains", "functional_blocks", "block_accesses",
    "logic_blocks", "logic_block_members",
}
SCHEMA_COLUMNS = {
    "modules": {"id", "name", "parameters", "is_default", "file_id", "start_line", "end_line"},
    "instances": {"id", "module_id", "name", "kind", "parent_instance_id", "target_module_name",
                  "target_module_id", "file_id", "start_line", "end_line", "layout_json",
                  "target_parameters"},
    "nets": {"id", "module_id", "name", "data_type", "layout_json", "bit_width"},
    "functional_blocks": {"id", "module_id", "name", "kind", "file_id", "start_line", "end_line",
                          "domain_id"},
    "clock_domains": {"id", "module_id", "clock", "edge", "reset", "reset_edge"},
    "logic_blocks": {"id", "module_id", "name", "layout_json"},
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
    expect_version(db, 6)
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        tables = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'")}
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
        require(nets[name]["layout"] is None or isinstance(nets[name]["layout"], dict),
                f"{name} layout shape")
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
        equal((row["edge"], row["reset"], row["reset_edge"]), ("posedge", None, None),
              f"{row['id']} domain shape")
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


def set_layout(db, table, name, module, layout):
    """Write a layout into every parameter variant of ``module``.

    Layouts are per variant now, so a variant-agnostic fixture write has to
    name every variant row instead of letting a single-row subquery pick one.
    """
    with closing(sqlite3.connect(db)) as conn, conn:
        variants = [row[0] for row in conn.execute(
            "SELECT parameters FROM modules WHERE name = ? ORDER BY parameters", (module,))]
        require(variants, f"{module} is not published, so {table}.{name} cannot be laid out")
        for parameters in variants:
            equal(conn.execute(
                f"UPDATE {table} SET layout_json = ? WHERE name = ? AND module_id = "
                "(SELECT id FROM modules WHERE name = ? AND parameters = ?)",
                (json.dumps(layout), name, module, parameters)).rowcount, 1,
                f"{table}.{name} layout update of {module} {parameters}")


def stored_layouts(db, table, module):
    rows = query(db, f"""
        SELECT m.is_default, t.name, t.layout_json FROM {table} t JOIN modules m ON m.id = t.module_id
        WHERE m.name = ? AND t.layout_json IS NOT NULL
    """, (module,))
    # Only the default variant's rows are reported: the caller compares the
    # REST graph, which is always read through the default variant, so other
    # variants' layouts must not appear here.
    rows = [row for row in rows if row[0] == 1]
    names = [name for _, name, _ in rows]
    equal(len(names), len(set(names)), f"{module} {table} layout rows are unique")
    return {name: json.loads(text) for _, name, text in rows}


def check_layouts(port, db, expected_instances, expected_nets, context):
    graph = get(port, graph_url("top"))
    instances = named(graph["instances"], "top instances")
    nets = named(graph["nets"], "top nets")
    equal({name: row["layout"] for name, row in instances.items() if row["layout"] is not None},
          expected_instances, f"{context} instance layouts")
    equal({name: row["layout"] for name, row in nets.items() if row["layout"] is not None},
          expected_nets, f"{context} net layouts")
    equal(stored_layouts(db, "instances", "top"), expected_instances,
          f"{context} stored instance layouts")
    equal(stored_layouts(db, "nets", "top"), expected_nets,
          f"{context} stored net layouts")
    return graph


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


def check_reparse(port, db, top_source, instance_layouts, net_layouts):
    # A full reparse republishes every elaborated object and keeps its layout.
    post(port, FULL_REPARSE)
    check_layouts(port, db, instance_layouts, net_layouts, "full reparse")

    # Shrinking the loop bound retires only that iteration's objects and layout.
    advance_mtime(top_source, TOP_REDUCED)
    post(port, FILE_REPARSE, file_body(top_source.name))
    graph = check_layouts(port, db, instance_layouts, net_layouts, "single-file reparse")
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
            instance_layouts = {
                "g[0].u": G_INSTANCE_LAYOUT,
                f"{base}[1].w": ARRAY_LAYOUT,
                "outer[1].inner[1].nested": NESTED_LAYOUT,
                "arr[0]": ARRAY_LAYOUT,
            }
            net_layouts = {"g[0].tmp": G_NET_LAYOUT, "d[0].clk_g": CLOCK_LAYOUT}
            for name, layout in instance_layouts.items():
                require(name in named(get(port, graph_url("top"))["instances"], "instances"),
                        f"layout fixture instance {name!r} is published")
                set_layout(db, "instances", name, "top", layout)
            for name, layout in net_layouts.items():
                set_layout(db, "nets", name, "top", layout)
            check_layouts(port, db, instance_layouts, net_layouts, "fresh import")

            for name in ("g[2].u", "outer[2].inner[0].nested", f"{base}[2].w", "missing"):
                expect_missing_instance(port, db, name)
            reduced = check_reparse(port, db, top_source, instance_layouts, net_layouts)
            equal(set(reduced), set(unnamed), "unnamed generate names are stable")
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
