#!/usr/bin/env python3
"""Exercise read/write dependencies recorded from function and task bodies.

The fixture keeps one module-level ``always_comb``, one ``always_ff``, one
continuous ``assign``, and a generate loop with a scope-local function.  Every
assertion compares the complete ``(net, role)`` multiset, the source range, the
clock domain, and the published net set, so a function body that is not
traversed, a leaked formal/local, or a duplicated access fails the test.
"""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import closing
from pathlib import Path
import re
import sqlite3
import tempfile

from test_reparse import advance_mtime, restart
from test_signal_analysis import expect_version
from test_startup_query import check_source, equal, get, named, require, service, snapshot


FUNCS = """module funcs(input logic clk, input logic a, input logic b,
             output logic y, output logic z);
    logic state;

    function automatic logic pick(input logic sel);
        logic tmp;
        tmp = sel ? a : b;
        pick = tmp;
    endfunction

    function automatic logic inner(input logic v);
        inner = v & state;
    endfunction

    function automatic logic outer(input logic v);
        outer = inner(v) | b;
    endfunction

    function automatic void bump();
        state = state + 1'b1;
    endfunction

    always_comb begin
        y = pick(b);
    end

    always_ff @(posedge clk) begin
        bump();
    end

    assign z = outer(a);

    for (genvar i = 0; i < 2; i++) begin : g
        logic t;
        function automatic logic genf(input logic v);
            genf = v ^ t;
        endfunction
        always_comb begin
            t = genf(a);
        end
    end
endmodule
"""
# The second fixture proves that calling the same function twice in one block
# does not duplicate its body accesses.
DUP_CALL = FUNCS.replace("        y = pick(b);", "        y = pick(b) ^ pick(b);")
require(DUP_CALL != FUNCS, "the duplicate-call fixture must add a second pick call")

MODULE = "funcs"
GRAPH = "/api/modules/"
# layout is the whole-variant canvas document, added by the module-layout node.
MODULE_FIELDS = {"name", "source", "ports", "instances", "nets", "blocks", "domains",
                 "parameters", "logic_blocks", "layout"}
EXPECTED_NETS = {"clk", "a", "b", "y", "z", "state", "g[0].t", "g[1].t"}
FORBIDDEN_NETS = {"tmp", "sel", "v", "pick", "inner", "outer", "bump", "genf"}
EXPECTED_KINDS = Counter({"always_comb": 3, "always_ff": 1, "assign": 1})
MODULE_COMB_ACCESSES = Counter({("a", "read"): 1, ("b", "read"): 1, ("y", "write"): 1})
ALWAYS_FF_ACCESSES = Counter({("state", "read"): 1, ("state", "write"): 1})
ASSIGN_ACCESSES = Counter({("a", "read"): 1, ("b", "read"): 1,
                           ("state", "read"): 1, ("z", "write"): 1})
MODULE_END = len(FUNCS.splitlines())

# A second fixture covers task bodies, a recursive function, and a system call
# whose argument is a module net. Locals and formals must stay out of the graph.
EXTRAS = """module extras(input logic clk, input logic a, input logic b,
              input logic d, output logic q, output logic r);
    logic state;

    task automatic apply(input logic v);
        logic local_value;
        local_value = v & state;
        state = local_value;
        $display("d=%0d", d);
    endtask

    function automatic logic rec(input logic v, input int depth);
        if (depth > 0) rec = rec(v, depth - 1) ^ state;
        else rec = v;
    endfunction

    always_ff @(posedge clk) begin
        apply(a);
        q <= rec(b, 2);
    end

    always_comb begin
        r = state;
        $display("r=%0d", r);
    end
endmodule
"""
EXTRAS_MODULE = "extras"
EXTRAS_END = len(EXTRAS.splitlines())
EXTRAS_NETS = {"clk", "a", "b", "d", "q", "r", "state"}
EXTRAS_FORBIDDEN = {"v", "depth", "local_value", "apply", "rec"}
EXTRAS_FF_ACCESSES = Counter({("a", "read"): 1, ("b", "read"): 1, ("d", "read"): 1,
                              ("state", "read"): 1, ("state", "write"): 1,
                              ("q", "write"): 1})
EXTRAS_COMB_ACCESSES = Counter({("state", "read"): 1, ("r", "read"): 1, ("r", "write"): 1})


def line_of(text, needle):
    matches = [number for number, line in enumerate(text.splitlines(), 1) if needle in line]
    equal(len(matches), 1, f"fixture line containing {needle!r}")
    return matches[0]


COMB_CALL = line_of(FUNCS, "y = pick(b);")
FF_CALL = line_of(FUNCS, "        bump();")
ASSIGN_LINE = line_of(FUNCS, "assign z = outer(a);")
GEN_CALL = line_of(FUNCS, "t = genf(a);")
MODULE_COMB = (COMB_CALL - 1, COMB_CALL + 1)
ALWAYS_FF = (FF_CALL - 1, FF_CALL + 1)
ASSIGN = (ASSIGN_LINE, ASSIGN_LINE)
GEN_COMB = (GEN_CALL - 1, GEN_CALL + 1)
equal(MODULE_END, 42, "fixture line count")
for start, opener in ((MODULE_COMB[0], "always_comb begin"),
                      (ALWAYS_FF[0], "always_ff @(posedge clk) begin"),
                      (GEN_COMB[0], "always_comb begin")):
    equal(FUNCS.splitlines()[start - 1].strip(), opener, f"fixture line {start} opener")

EXTRAS_APPLY_CALL = line_of(EXTRAS, "        apply(a);")
EXTRAS_R_CALL = line_of(EXTRAS, "        r = state;")
EXTRAS_FF = (EXTRAS_APPLY_CALL - 1, EXTRAS_APPLY_CALL + 2)
EXTRAS_COMB = (EXTRAS_R_CALL - 1, EXTRAS_R_CALL + 2)
equal(EXTRAS_END, 26, "extras fixture line count")
for start, opener in ((EXTRAS_FF[0], "always_ff @(posedge clk) begin"),
                      (EXTRAS_COMB[0], "always_comb begin")):
    equal(EXTRAS.splitlines()[start - 1].strip(), opener, f"extras fixture line {start} opener")


def query(db, statement, args=()):
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        return conn.execute(statement, args).fetchall()


def source_mtimes(db):
    return {Path(path).resolve(): mtime for path, mtime in query(
        db, "SELECT path, mtime FROM source_files")}


def check_no_enables(block, context):
    """A block that recognizes no control input publishes no enable."""
    require(isinstance(block["enables"], list), f"{context} enables must be an array")
    equal(block["enables"], [], f"{context} enables")


def access_counter(block):
    rows = block["accesses"]
    require(isinstance(rows, list), f"{block['name']} accesses must be an array")
    for row in rows:
        require(isinstance(row, dict), f"{block['name']} access must be an object: {row!r}")
        equal(set(row), {"net", "role"}, f"{block['name']} access fields")
        require(isinstance(row["net"], str) and row["net"],
                f"{block['name']} access net must be a nonempty string")
        require(row["role"] in ("read", "write"),
                f"{block['name']} access role must be read or write, got {row['role']!r}")
    return Counter((row["net"], row["role"]) for row in rows)


def blocks_at(blocks, kind, start):
    return [block for block in blocks
            if block["kind"] == kind and block["source"]["start_line"] == start]


def locate(blocks, kind, lines, count, context):
    matches = blocks_at(blocks, kind, lines[0])
    equal(len(matches), count, f"{context} block count")
    return matches


def check_ports(graph):
    ports = named(graph["ports"], "funcs ports")
    equal({name: row["direction"] for name, row in ports.items()},
          {"clk": "input", "a": "input", "b": "input", "y": "output", "z": "output"},
          "funcs port directions")
    equal({name: row["bit_width"] for name, row in ports.items()},
          {"clk": 1, "a": 1, "b": 1, "y": 1, "z": 1}, "funcs port widths")


def check_nets(graph):
    nets = named(graph["nets"], "funcs nets")
    equal(set(nets), EXPECTED_NETS, "funcs net names")
    equal(len(graph["nets"]), len(EXPECTED_NETS), "funcs net total")
    equal({name: row["bit_width"] for name, row in nets.items()},
          {name: 1 for name in EXPECTED_NETS}, "funcs net widths")
    for name in FORBIDDEN_NETS:
        require(name not in nets, f"function formal, local, or name leaked as net {name!r}")
    return nets


def check_domains(graph, nets):
    domains = graph["domains"]
    require(isinstance(domains, list), "domains must be an array")
    equal(len(domains), 1, "clock domain total")
    row = domains[0]
    equal(set(row), {"id", "clock", "edge", "reset", "reset_kind", "reset_edge"},
          "clk:posedge domain fields")
    equal((row["id"], row["clock"], row["edge"], row["reset"], row["reset_kind"],
           row["reset_edge"]),
          ("clk:posedge", "clk", "posedge", None, None, None), "clk:posedge domain shape")
    require(row["clock"] in nets, "the clock domain references a published net")
    return row


def check_module_shape(port, db, source, graph):
    equal(set(graph), MODULE_FIELDS, "module response fields are unchanged")
    equal(graph["name"], MODULE, "module name")
    equal(graph["parameters"], {}, "funcs parameter mapping")
    check_source(graph["source"], db, source, 1, MODULE_END, "funcs module source")
    equal(get(port, GRAPH + MODULE + "/source"), graph["source"], "funcs /source response")
    equal(graph["instances"], [], "function declarations are not published as instances")
    check_ports(graph)


def check_blocks(db, source, graph):
    blocks = graph["blocks"]
    require(isinstance(blocks, list), "blocks must be an array")
    equal(len(blocks), 5, "functional block total")
    equal(Counter(block["kind"] for block in blocks), EXPECTED_KINDS, "functional block kinds")
    names = [block["name"] for block in blocks]
    equal(len(names), len(set(names)), "functional block names are unique")
    for block in blocks:
        require(re.fullmatch(rf"{block['kind']}@\d+(?::\d+)?", block["name"]),
                f"unexpected {block['kind']} block name {block['name']!r}")
        equal(set(block), {"name", "kind", "source", "domain_id", "enables", "accesses"},
              f"{block['name']} block fields")

    comb = locate(blocks, "always_comb", MODULE_COMB, 1, "module always_comb")
    check_source(comb[0]["source"], db, source, *MODULE_COMB, "module always_comb source")
    equal(comb[0]["domain_id"], None, "module always_comb has no clock domain")
    check_no_enables(comb[0], "module always_comb")
    equal(access_counter(comb[0]), MODULE_COMB_ACCESSES,
          "module always_comb records the called function body")
    equal(len(comb[0]["accesses"]), 3, "module always_comb access count")

    ff = locate(blocks, "always_ff", ALWAYS_FF, 1, "module always_ff")
    check_source(ff[0]["source"], db, source, *ALWAYS_FF, "module always_ff source")
    equal(ff[0]["domain_id"], "clk:posedge", "module always_ff clock domain")
    check_no_enables(ff[0], "module always_ff")
    equal(access_counter(ff[0]), ALWAYS_FF_ACCESSES,
          "module always_ff records the called function body")

    assign = locate(blocks, "assign", ASSIGN, 1, "module assign")
    check_source(assign[0]["source"], db, source, *ASSIGN, "module assign source")
    equal(assign[0]["domain_id"], None, "module assign has no clock domain")
    check_no_enables(assign[0], "module assign")
    equal(access_counter(assign[0]), ASSIGN_ACCESSES,
          "module assign records nested called function bodies")

    generated = locate(blocks, "always_comb", GEN_COMB, 2, "generate always_comb")
    seen = {}
    for block in generated:
        check_source(block["source"], db, source, *GEN_COMB,
                     f"generate always_comb {block['name']} source")
        equal(block["domain_id"], None, f"generate always_comb {block['name']} has no domain")
        accesses = access_counter(block)
        candidates = {net for net, _ in accesses if net in {"g[0].t", "g[1].t"}}
        equal(len(candidates), 1,
              f"generate always_comb {block['name']} references one iteration net")
        iteration_net = next(iter(candidates))
        require(iteration_net not in seen,
                f"{iteration_net} is recorded by more than one generate always_comb")
        seen[iteration_net] = block
        equal(accesses, Counter({("a", "read"): 1, (iteration_net, "read"): 1,
                                 (iteration_net, "write"): 1}),
              f"{iteration_net} generate always_comb accesses")
        equal(len(block["accesses"]), 3, f"{iteration_net} generate access count")
    equal(set(seen), {"g[0].t", "g[1].t"}, "generate always_comb iteration nets")


def check_database_rows(db, module, block_count, access_count):
    equal(query(db, """
        SELECT COUNT(*) FROM functional_blocks b JOIN modules m ON m.id = b.module_id
        WHERE m.name = ?
    """, (module,)), [(block_count,)], f"stored functional block rows for {module}")
    equal(query(db, """
        SELECT COUNT(*) FROM block_accesses a
        JOIN functional_blocks b ON b.id = a.block_id
        JOIN modules m ON m.id = b.module_id
        WHERE m.name = ?
    """, (module,)), [(access_count,)], f"stored block access rows for {module}")


def check_graph(port, db, source):
    graph = get(port, GRAPH + MODULE)
    check_module_shape(port, db, source, graph)
    nets = check_nets(graph)
    check_domains(graph, nets)
    check_blocks(db, source, graph)
    check_database_rows(db, MODULE, 5, 15)
    return graph


def check_extras(port, db, source):
    graph = get(port, GRAPH + EXTRAS_MODULE)
    equal(set(graph), MODULE_FIELDS, "extras response fields are unchanged")
    equal(graph["name"], EXTRAS_MODULE, "extras module name")
    equal(graph["parameters"], {}, "extras parameter mapping")
    check_source(graph["source"], db, source, 1, EXTRAS_END, "extras module source")
    equal(get(port, GRAPH + EXTRAS_MODULE + "/source"), graph["source"],
          "extras /source response")
    equal(graph["instances"], [], "task and function declarations are not instances")

    ports = named(graph["ports"], "extras ports")
    equal({name: row["direction"] for name, row in ports.items()},
          {"clk": "input", "a": "input", "b": "input", "d": "input",
           "q": "output", "r": "output"}, "extras port directions")
    equal({name: row["bit_width"] for name, row in ports.items()},
          {"clk": 1, "a": 1, "b": 1, "d": 1, "q": 1, "r": 1}, "extras port widths")

    nets = named(graph["nets"], "extras nets")
    equal(set(nets), EXTRAS_NETS, "extras net names")
    equal({name: row["bit_width"] for name, row in nets.items()},
          {name: 1 for name in EXTRAS_NETS}, "extras net widths")
    for name in EXTRAS_FORBIDDEN:
        require(name not in nets, f"task/function local or specifier leaked as net {name!r}")
    check_domains(graph, nets)

    blocks = graph["blocks"]
    require(isinstance(blocks, list), "extras blocks must be an array")
    equal(len(blocks), 2, "extras functional block total")
    equal(Counter(block["kind"] for block in blocks),
          Counter({"always_ff": 1, "always_comb": 1}), "extras functional block kinds")
    names = [block["name"] for block in blocks]
    equal(len(names), len(set(names)), "extras functional block names are unique")
    for block in blocks:
        require(re.fullmatch(rf"{block['kind']}@\d+(?::\d+)?", block["name"]),
                f"unexpected extras block name {block['name']!r}")

    ff = locate(blocks, "always_ff", EXTRAS_FF, 1, "extras always_ff")
    check_source(ff[0]["source"], db, source, *EXTRAS_FF, "extras always_ff source")
    equal(ff[0]["domain_id"], "clk:posedge", "extras always_ff clock domain")
    # The always_ff body opens with `apply(a)`, not a condition: no enable.
    check_no_enables(ff[0], "extras always_ff")
    equal(access_counter(ff[0]), EXTRAS_FF_ACCESSES,
          "extras always_ff records task, recursive function, and system call arguments")

    comb = locate(blocks, "always_comb", EXTRAS_COMB, 1, "extras always_comb")
    check_source(comb[0]["source"], db, source, *EXTRAS_COMB, "extras always_comb source")
    equal(comb[0]["domain_id"], None, "extras always_comb has no clock domain")
    check_no_enables(comb[0], "extras always_comb")
    equal(access_counter(comb[0]), EXTRAS_COMB_ACCESSES, "extras always_comb accesses")

    check_database_rows(db, EXTRAS_MODULE, 2, 9)


def check_missing(port, db):
    before = snapshot(db)
    for path, context in (
        (GRAPH + "missing/source", "unknown module source"),
        (f"{GRAPH}{MODULE}/instances/missing/source", "unknown instance source"),
    ):
        data = get(port, path, expected_status=404)
        equal(set(data), {"error"}, f"{context}: error response shape")
        require(isinstance(data["error"], str) and data["error"].strip(),
                f"{context}: missing error diagnostic in {data!r}")
    equal(snapshot(db), before, "404 responses leave the committed database unchanged")


def test_extended_subroutines(executable):
    with tempfile.TemporaryDirectory(prefix="live-schematic-subroutines-") as directory:
        cwd = Path(directory).resolve()
        source = cwd / "extras.sv"
        source.write_text(EXTRAS, encoding="utf-8")
        manifest = cwd / "extras.f"
        manifest.write_text("extras.sv\n", encoding="utf-8")
        db = cwd / "extras.db"
        with service(executable, cwd, manifest, db) as port:
            check_extras(port, db, source)
        expect_version(db, 9)
        require(db.is_file(), "extended subroutine analysis did not create the database")


def test_function_access(executable):
    with tempfile.TemporaryDirectory(prefix="live-schematic-functions-") as directory:
        cwd = Path(directory).resolve()
        source = cwd / "funcs.sv"
        source.write_text(FUNCS, encoding="utf-8")
        manifest = cwd / "funcs.f"
        manifest.write_text("funcs.sv\n", encoding="utf-8")
        db = cwd / "funcs.db"
        with service(executable, cwd, manifest, db) as port:
            check_graph(port, db, source)
            check_missing(port, db)
            initial_mtime = source_mtimes(db)[source]

        # The only republish path is a restart, so the edit and the restart are
        # one step: the second start must analyse the duplicate-call source.
        advance_mtime(source, DUP_CALL)

        def duplicate_call(port):
            require(source_mtimes(db)[source] != initial_mtime,
                    "the restart published the duplicate-call source")
            check_graph(port, db, source)
            check_missing(port, db)

        restart(executable, cwd, manifest, db, duplicate_call)
        expect_version(db, 9)
        require(db.is_file(), "function access queries did not create the database")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--executable", required=True, type=Path)
    executable = parser.parse_args().executable.resolve()
    test_function_access(executable)
    test_extended_subroutines(executable)
    print("backend function access tests passed")


if __name__ == "__main__":
    main()
