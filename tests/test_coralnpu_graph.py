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
import sys
import tempfile
from urllib.parse import urlencode

import coralnpu_fixture
from test_logic_blocks import request
from test_reparse import advance_mtime
from test_reparse import restart
from test_startup_query import check_source, equal, get, named, require, service


CORAL_REVISION = coralnpu_fixture.REVISION
SKIP_RETURN_CODE = 77
RTL = Path("hdl/verilog/rvv")
SOURCES = (
    RTL / "design/Aligner.sv",
    RTL / "design/MultiFifo.sv",
    RTL / "common/handshake_ff.sv",
    RTL / "common/edff.sv",
    RTL / "common/cdffr.sv",
)
# A domain is (clock, edge, reset, reset_kind, reset_edge).  The pinned sources
# only use asynchronous resets, so no domain reports a synchronous one.
CLOCK = ("clk", "posedge", None, None, None)
ASYNC = ("clk", "posedge", "rstn", "async", "negedge")
FIFO_PORTS = {
    "clk": ("input", 1),
    "rstn": ("input", 1),
    "valid_in": ("input", 3),
    "data_in": ("input", 32),
    "fill_level": ("output", 5),
    "data_out": ("output", 32),
    "ready_out": ("input", 3),
}
# One opaque whole-canvas document per module variant.  The graph itself never
# carries a layout now; these are written to module_layouts and read back
# through the module and the dedicated layout endpoint.
NET_LAYOUT = {"wires": [{"points": [[5, 7], [19, 7]]}]}
INSTANCE_LAYOUT = {"nodes": [{"id": "data_reg", "at": [25, 30]}]}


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
    domains = {row["id"]: (row["clock"], row["edge"], row["reset"],
                           row["reset_kind"], row["reset_edge"])
               for row in graph["domains"]}
    equal(len(domains), len(graph["domains"]), f"{module} unique domain identifiers")
    equal(Counter(domains.values()), Counter({domain: 1 for _, _, domain, _, _, _ in expected.values()
                                             if domain is not None}), f"{module} clock domains")
    by_start = {block["source"]["start_line"]: block for block in blocks.values()}
    equal(len(by_start), len(blocks), f"{module} unique process start lines")
    equal(set(by_start), {line + offset for line in expected}, f"{module} functional block set")
    for start, (end, kind, domain, reads, writes, enables) in expected.items():
        block = by_start[start + offset]
        context = f"{module} {kind} on line {start + offset}"
        equal(block["kind"], kind, f"{context} kind")
        check_source(block["source"], db, file, start + offset, end + offset, context)
        domain_id = block["domain_id"]
        equal(None if domain_id is None else domains[domain_id], domain, f"{context} domain")
        equal(block["enables"], list(enables), f"{context} enables")
        accesses = Counter((row["net"], row["role"]) for row in block["accesses"])
        equal(accesses, Counter([(net, "read") for net in reads] + [(net, "write") for net in writes]),
              f"{context} read/write dependencies")
    return {line - offset: block["name"] for line, block in by_start.items()}


def check_aligner(port, db, file, lanes=8, offset=0, document=None):
    graph = load_graph(port, db, file, "Aligner", 19 + offset, 62 + offset)
    nets = check_widths(
        graph,
        {"valid_in": ("input", lanes), "data_in": ("input", 8 * lanes),
         "valid_out": ("output", lanes), "data_out": ("output", 8 * lanes)},
        {"output_valid_map": lanes * lanes, "valid_count": None, "valid_idx": None},
    )
    equal(set(nets["output_valid_map"]),
          {"name", "data_type", "bit_width", "endpoints", "source"},
          "Aligner output_valid_map has no per-object layout")
    equal(get(port, "/api/modules/Aligner")["layout"], document,
          "Aligner layout document")
    equal(request(port, "GET", "/api/modules/Aligner/layout")[0], 200,
          "Aligner dedicated layout endpoint")
    equal(request(port, "GET", "/api/modules/Aligner/layout")[1], document,
          "Aligner dedicated layout document")
    equal(graph["instances"], [], "Aligner instances")
    return check_processes(graph, db, file, {
        36: (41, "always_comb", None, ("valid_count", "valid_in"), ("valid_count",), ()),
        45: (58, "always_comb", None,
             ("valid_count", "valid_in", "valid_idx", "output_valid_map", "data_in"),
             ("valid_idx", "output_valid_map", "valid_out", "data_out"), ()),
    }, offset)


def check_fifo(port, db, file):
    graph = load_graph(port, db, file, "MultiFifo", 16, 101)
    check_widths(graph, FIFO_PORTS, {"head": 5, "tail": 5, "m_fill_level": 5, "buffer": 128})
    equal(graph["instances"], [], "MultiFifo instances")
    # The posedge-only buffer block opens with `if (i < valid_in)` inside a for
    # loop: after leaving the loop header only the variable declaration remains,
    # so its leading statement is not a condition and valid_in stays a read.
    check_processes(graph, db, file, {
        55: (57, "always_comb", None, ("m_fill_level",), ("fill_level",), ()),
        59: (69, "always_ff", ASYNC, ("head", "tail", "m_fill_level", "valid_in", "ready_out"),
             ("head", "tail", "m_fill_level"), ()),
        71: (78, "always_ff", CLOCK, ("valid_in", "head", "data_in"), ("buffer",), ()),
        80: (84, "always_comb", None, ("tail", "buffer"), ("data_out",), ()),
        88: (98, "always", CLOCK, ("valid_in", "ready_out", "m_fill_level"), (), ()),
    })


def check_handshake(port, db, project, offset=0, document=None):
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
    equal(set(instances["data_reg"]), {"name", "target", "parameters", "source"},
          "handshake_ff data_reg has no per-object layout")
    equal(get(port, "/api/modules/handshake_ff")["layout"], document,
          "handshake_ff layout document")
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
# The pinned handshake_ff source declares these parameters as its defaults.
HANDSHAKE_JSON = '{"INIT":"1\'b0","T":"logic"}'


def put_documents(port):
    """Write the fixture document of each module variant through the REST API.

    A layout is one opaque document per (module name, parameters) variant, so
    the write names a variant directly instead of a row of an analysed object.
    """
    put_document(port, "Aligner", NET_LAYOUT)
    put_document(port, "handshake_ff", INSTANCE_LAYOUT)


def put_document(port, module, document, parameters=None):
    path = f"/api/modules/{module}/layout"
    if parameters:
        path += "?" + urlencode(parameters)
    status, data = request(port, "PUT", path, json.dumps(document))
    equal(status, 200, f"PUT {path} status ({data!r})")
    equal(data, {"status": "ok"}, f"PUT {path} response body")
    equal(request(port, "GET", path)[1], document, f"the {module} layout document reads back")


def read_documents(db):
    """{(module, parameters): document} of the committed module_layouts table."""
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        return {(module, parameters): json.loads(text) for module, parameters, text in conn.execute(
            "SELECT module_name, parameters, layout_json FROM module_layouts "
            "ORDER BY module_name, parameters")}


def check_aligner_documents(db):
    """The lane-count change adds the N=4 variant and keeps the N=8 one.

    This node publishes incrementally, so a variant the analysis no longer
    reaches is not pruned (decision 12).  Both variants exist and each keeps
    its own document; no document is copied between them.
    """
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        equal([row[0] for row in conn.execute(
            "SELECT parameters FROM modules WHERE name = 'Aligner' ORDER BY parameters")],
              ['{"N":"4","T":"logic[7:0]"}', '{"N":"8","T":"logic[7:0]"}'],
              "the lane-count change adds the N=4 variant beside the N=8 one")
    equal(read_documents(db), {("Aligner", '{"N":"4","T":"logic[7:0]"}'): NET_LAYOUT,
                               ("Aligner", '{"N":"8","T":"logic[7:0]"}'): NET_LAYOUT,
                               ("handshake_ff", HANDSHAKE_JSON): INSTANCE_LAYOUT},
          "every module variant keeps exactly its own document, keyed by variant")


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
            put_documents(port)
            equal(read_documents(db), {("Aligner", '{"N":"8","T":"logic[7:0]"}'): NET_LAYOUT,
                                       ("handshake_ff", HANDSHAKE_JSON): INSTANCE_LAYOUT},
                  "the two documents before the restart")

        # A restart over the unchanged disk must reproduce every published
        # graph and leave both documents in place.  Its process has to be
        # stopped before the sources below are edited.
        restart(executable, project, manifest, db,
                lambda live: (check_aligner(live, db, aligner, document=NET_LAYOUT),
                              check_fifo(live, db, fifo),
                              check_handshake(live, db, project, document=INSTANCE_LAYOUT),
                              equal(read_documents(db),
                                    {("Aligner", '{"N":"8","T":"logic[7:0]"}'): NET_LAYOUT,
                                     ("handshake_ff", HANDSHAKE_JSON): INSTANCE_LAYOUT},
                                    "a restart leaves every document row unchanged")))

        # The new lane count retires the N=8 Aligner variant.  Its layout
        # document is keyed by variant and carries no foreign key, so it stays
        # in module_layouts untouched: the document survives the variant it
        # described.  The newly published N=4 variant has no document of its
        # own, so it reads null (test_module_layouts covers the restore path).
        advance_mtime(handshake,
                      "// Move the instance line ranges without changing the RTL.\n"
                      + handshake.read_text(encoding="utf-8"))
        source = aligner.read_text(encoding="utf-8")
        changed = source.replace("parameter N = 8", "parameter N = 4", 1)
        require(changed != source, "Aligner fixture contains the pinned default lane count")
        advance_mtime(aligner, "// Shift source ranges.\n" + changed)

        def relabelled(live):
            equal(read_documents(db),
                  {("Aligner", '{"N":"8","T":"logic[7:0]"}'): NET_LAYOUT,
                   ("handshake_ff", HANDSHAKE_JSON): INSTANCE_LAYOUT},
                  "the retired Aligner variant keeps its document row verbatim")
            equal(request(live, "GET", "/api/modules/Aligner/layout")[1], None,
                  "the re-elaborated N=4 Aligner variant starts without a document")
            put_document(live, "Aligner", NET_LAYOUT, {"N": "4", "T": "logic[7:0]"})
            check_aligner_documents(db)
            equal(check_aligner(live, db, aligner, lanes=4, offset=1, document=NET_LAYOUT),
                  block_names, "Aligner process identifiers across the restart")
            check_fifo(live, db, fifo)
            check_handshake(live, db, project, offset=1, document=INSTANCE_LAYOUT)
            # A second restart changes nothing further.
            equal(read_documents(db),
                  {("Aligner", '{"N":"4","T":"logic[7:0]"}'): NET_LAYOUT,
                   ("Aligner", '{"N":"8","T":"logic[7:0]"}'): NET_LAYOUT,
                   ("handshake_ff", HANDSHAKE_JSON): INSTANCE_LAYOUT},
                  "the second restart leaves every document row unchanged")

        restart(executable, project, manifest, db, relabelled)

        def repeated(live):
            check_handshake(live, db, project, offset=1, document=INSTANCE_LAYOUT)
            check_aligner_documents(db)
            check_aligner(live, db, aligner, lanes=4, offset=1, document=NET_LAYOUT)

        restart(executable, project, manifest, db, repeated)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--executable", type=Path, required=True)
    args = parser.parse_args()
    try:
        coral_root = coralnpu_fixture.ready()
    except coralnpu_fixture.Unavailable as error:
        print(f"SKIP: CoralNPU REST graph tests: {error}", file=sys.stderr)
        return SKIP_RETURN_CODE
    test_coralnpu_graph(args.executable.resolve(), coral_root)
    print("CoralNPU REST graph tests passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
