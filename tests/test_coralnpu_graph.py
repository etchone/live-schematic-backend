#!/usr/bin/env python3
"""Verify REST graphs for real modules from the pinned CoralNPU revision."""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import closing
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile

from test_reparse import file_body, post
from test_startup_query import check_source, equal, get, named, require, service


CORAL_REVISION = "a53eaab1f191544d3a7e5052b0aeb4722d29aaee"
RTL = Path("hdl/verilog/rvv")
SOURCES = (
    RTL / "design/Aligner.sv",
    RTL / "design/MultiFifo.sv",
    RTL / "common/handshake_ff.sv",
    RTL / "common/edff.sv",
    RTL / "common/cdffr.sv",
)
CLOCK = ("clk", "posedge", None, None)
ASYNC = ("clk", "posedge", "rstn", "negedge")
FIFO_PORTS = {
    "clk": ("input", 1),
    "rstn": ("input", 1),
    "valid_in": ("input", 3),
    "data_in": ("input", 32),
    "fill_level": ("output", 5),
    "data_out": ("output", 32),
    "ready_out": ("input", 3),
}
NET_LAYOUT = {"points": [[5, 7], [19, 7]]}
INSTANCE_LAYOUT = {"x": 25, "y": 30}


def load_graph(port, db, file, module, start, end):
    url = f"/api/modules/{module}"
    graph = get(port, url)
    equal(graph["name"], module, "queried module name")
    check_source(graph["source"], db, file, start, end, module)
    equal(get(port, url + "/source"), graph["source"], f"{module} source endpoint")
    return graph


def width(row, context):
    value = row["bit_width"]
    require(value is None or (type(value) is int and value > 0), f"{context} invalid width {value!r}")
    return value


def check_widths(graph, port_widths, net_widths):
    module = graph["name"]
    ports = named(graph["ports"], f"{module} ports")
    nets = named(graph["nets"], f"{module} nets")
    equal({name: (row["direction"], width(row, f"{module}.{name} port"))
           for name, row in ports.items()}, port_widths, f"{module} port directions and widths")
    expected = {name: bits for name, (_, bits) in port_widths.items()} | net_widths
    equal({name: width(nets[name], f"{module}.{name} net") for name in expected},
          expected, f"{module} net widths")
    return nets


def check_processes(graph, db, file, expected, offset=0):
    module = graph["name"]
    blocks = named(graph["blocks"], f"{module} functional blocks")
    domains = {row["id"]: (row["clock"], row["edge"], row["reset"], row["reset_edge"])
               for row in graph["domains"]}
    equal(len(domains), len(graph["domains"]), f"{module} unique domain identifiers")
    equal(Counter(domains.values()), Counter({domain: 1 for _, _, domain, _, _ in expected.values()
                                             if domain is not None}), f"{module} clock domains")
    by_start = {block["source"]["start_line"]: block for block in blocks.values()}
    equal(len(by_start), len(blocks), f"{module} unique process start lines")
    equal(set(by_start), {line + offset for line in expected}, f"{module} functional block set")
    for start, (end, kind, domain, reads, writes) in expected.items():
        block = by_start[start + offset]
        context = f"{module} {kind} on line {start + offset}"
        equal(block["kind"], kind, f"{context} kind")
        check_source(block["source"], db, file, start + offset, end + offset, context)
        domain_id = block["domain_id"]
        equal(None if domain_id is None else domains[domain_id], domain, f"{context} domain")
        accesses = Counter((row["net"], row["role"]) for row in block["accesses"])
        equal(accesses, Counter([(net, "read") for net in reads] + [(net, "write") for net in writes]),
              f"{context} read/write dependencies")
    return {line - offset: block["name"] for line, block in by_start.items()}


def check_aligner(port, db, file, lanes=8, offset=0, layout=None):
    graph = load_graph(port, db, file, "Aligner", 19 + offset, 62 + offset)
    nets = check_widths(
        graph,
        {"valid_in": ("input", lanes), "data_in": ("input", 8 * lanes),
         "valid_out": ("output", lanes), "data_out": ("output", 8 * lanes)},
        {"output_valid_map": lanes * lanes, "valid_count": None, "valid_idx": None},
    )
    equal(nets["output_valid_map"]["layout"], layout, "Aligner output_valid_map layout")
    equal(graph["instances"], [], "Aligner instances")
    return check_processes(graph, db, file, {
        36: (41, "always_comb", None, ("valid_count", "valid_in"), ("valid_count",)),
        45: (58, "always_comb", None,
             ("valid_count", "valid_in", "valid_idx", "output_valid_map", "data_in"),
             ("valid_idx", "output_valid_map", "valid_out", "data_out")),
    }, offset)


def check_fifo(port, db, file):
    graph = load_graph(port, db, file, "MultiFifo", 16, 101)
    check_widths(graph, FIFO_PORTS, {"head": 5, "tail": 5, "m_fill_level": 5, "buffer": 128})
    equal(graph["instances"], [], "MultiFifo instances")
    check_processes(graph, db, file, {
        55: (57, "always_comb", None, ("m_fill_level",), ("fill_level",)),
        59: (69, "always_ff", ASYNC, ("head", "tail", "m_fill_level", "valid_in", "ready_out"),
             ("head", "tail", "m_fill_level")),
        71: (78, "always_ff", CLOCK, ("valid_in", "head", "data_in"), ("buffer",)),
        80: (84, "always_comb", None, ("tail", "buffer"), ("data_out",)),
        88: (98, "always", CLOCK, ("valid_in", "ready_out", "m_fill_level"), ()),
    })


def check_handshake(port, db, project, offset=0, layout=None):
    file = project / SOURCES[2]
    graph = load_graph(port, db, file, "handshake_ff", 3 + offset, 37 + offset)
    instances = named(graph["instances"], "handshake_ff instances")
    equal(set(instances), {"data_reg", "valid_reg"}, "handshake_ff instances")
    for name, target, line in (("data_reg", "edff", 31), ("valid_reg", "cdffr", 34)):
        row = instances[name]
        equal(row["target"], target, f"{name} target")
        check_source(row["source"], db, file, line + offset, line + offset, name)
        equal(get(port, f"/api/modules/handshake_ff/instances/{name}/source"), row["source"],
              f"{name} source endpoint")
    equal(instances["data_reg"]["layout"], layout, "handshake_ff data_reg layout")
    load_graph(port, db, project / SOURCES[3], "edff", 3, 19)
    load_graph(port, db, project / SOURCES[4], "cdffr", 3, 16)

    nets = named(graph["nets"], "handshake_ff nets")
    for net, expected in {
        "indata": [("data_reg", "d", "consumer")],
        "outdata": [("data_reg", "q", "driver")],
        "invalid": [("valid_reg", "d", "consumer")],
        "outvalid": [("valid_reg", "q", "driver")],
        "clk": [("data_reg", "clk", "consumer"), ("valid_reg", "clk", "consumer")],
    }.items():
        endpoints = Counter((row["instance"], row["port"], row["role"]) for row in nets[net]["endpoints"])
        equal(endpoints, Counter(expected), f"handshake_ff {net} cross-file endpoints")


ALIGNER_DEFAULT = {"N": "8", "T": "logic[7:0]"}


def save_layouts(db):
    """Write a layout into the module variants that exist before the reparse.

    Layouts are per parameter variant, so a variant-agnostic fixture write has
    to name every published variant row instead of letting a single-row
    subquery pick one.  ``restore_layouts`` afterwards puts the same layout on
    the variants the reparse created; see ``test_coralnpu_graph`` for why the
    Aligner gains a variant with the new lane count.
    """
    restore_layouts(db)


def restore_layouts(db):
    """Give every current row of the two objects the layout the fixture expects."""
    with closing(sqlite3.connect(db)) as conn, conn:
        for table, entity, module, layout in (
            ("nets", "output_valid_map", "Aligner", NET_LAYOUT),
            ("instances", "data_reg", "handshake_ff", INSTANCE_LAYOUT),
        ):
            count = conn.execute(f"""
                UPDATE {table} SET layout_json = ?
                WHERE name = ? AND module_id IN (SELECT id FROM modules WHERE name = ?)
            """, (json.dumps(layout), entity, module)).rowcount
            require(count >= 1, f"{module}.{entity} has no row to give a layout")
            equal({row[0] for row in conn.execute(f"""
                SELECT layout_json FROM {table}
                WHERE name = ? AND module_id IN (SELECT id FROM modules WHERE name = ?)
            """, (entity, module))}, {json.dumps(layout)},
                  f"every {module}.{entity} row carries the layout")


def check_aligner_layouts(db):
    """Every Aligner variant row of output_valid_map carries the fixture layout."""
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        equal([row[0] for row in conn.execute(
            "SELECT parameters FROM modules WHERE name = 'Aligner' ORDER BY parameters")],
              ['{"N":"4","T":"logic[7:0]"}'],
              "the lane-count change leaves exactly the re-elaborated Aligner variant")
        equal(conn.execute("""
            SELECT m.parameters, n.name, n.layout_json FROM nets n JOIN modules m ON m.id = n.module_id
            WHERE m.name = 'Aligner' AND n.name = 'output_valid_map'
        """).fetchall(), [('{"N":"4","T":"logic[7:0]"}', "output_valid_map", json.dumps(NET_LAYOUT))],
              "the Aligner variant keeps its own output_valid_map layout")


def test_coralnpu_graph(executable, coral_root):
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=coral_root, text=True).strip()
    equal(revision, CORAL_REVISION, "CoralNPU revision")
    with tempfile.TemporaryDirectory(prefix="live-schematic-coralnpu-") as directory:
        project = Path(directory).resolve()
        for relative in SOURCES:
            destination = project / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(coral_root / relative, destination)
        manifest, db = project / "coralnpu.f", project / "coralnpu.db"
        manifest.write_text("".join(f"{relative.as_posix()}\n" for relative in SOURCES), encoding="utf-8")
        aligner, fifo, handshake = (project / relative for relative in SOURCES[:3])
        with service(executable, project, manifest, db) as port:
            block_names = check_aligner(port, db, aligner)
            check_fifo(port, db, fifo)
            check_handshake(port, db, project)
            save_layouts(db)

            handshake.write_text("// Move the instance line ranges without changing the RTL.\n"
                                 + handshake.read_text(encoding="utf-8"), encoding="utf-8")
            source = aligner.read_text(encoding="utf-8")
            changed = source.replace("parameter N = 8", "parameter N = 4", 1)
            require(changed != source, "Aligner fixture contains the pinned default lane count")
            aligner.write_text("// Shift source ranges.\n" + changed, encoding="utf-8")

            # The new lane count retires the N=8 Aligner variant, so its rows and
            # layouts go with it (contract item 2).  Layouts are per variant and
            # never copied, so the newly published N=4 variant starts without
            # one; the fixture gives it its own copy because this test is about
            # graph identity, not layout propagation (test_layout_api and
            # test_parameter_variants cover the independence itself).
            post(port, "/api/reparse/file", file_body(SOURCES[0].as_posix()))
            with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
                equal(conn.execute("""
                    SELECT m.parameters, n.layout_json FROM nets n
                    JOIN modules m ON m.id = n.module_id
                    WHERE m.name = 'Aligner' AND n.name = 'output_valid_map'
                    ORDER BY m.parameters
                """).fetchall(), [('{"N":"4","T":"logic[7:0]"}', None)],
                      "the retired Aligner variant took its layout, the new one has none")
            restore_layouts(db)
            check_aligner_layouts(db)
            equal(check_aligner(port, db, aligner, lanes=4, offset=1, layout=NET_LAYOUT),
                  block_names, "Aligner process identifiers across the reparse")
            check_fifo(port, db, fifo)
            check_handshake(port, db, project, layout=INSTANCE_LAYOUT)

            post(port, "/api/reparse/file", file_body(handshake))
            check_handshake(port, db, project, offset=1, layout=INSTANCE_LAYOUT)
            check_aligner_layouts(db)
            check_aligner(port, db, aligner, lanes=4, offset=1, layout=NET_LAYOUT)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--executable", type=Path, required=True)
    parser.add_argument("--coral-root", type=Path, required=True)
    args = parser.parse_args()
    test_coralnpu_graph(args.executable.resolve(), args.coral_root.resolve())
    print("CoralNPU REST graph tests passed")


if __name__ == "__main__":
    main()
