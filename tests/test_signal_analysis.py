#!/usr/bin/env python3
"""Exercise signal analysis, the graph API, and transactional publish rollback."""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import closing
from pathlib import Path
import json
import sqlite3
import tempfile

from test_reparse import advance_mtime
from test_startup_query import (SCHEMA_VERSION, check_source, equal, expect_error, get,
                                query, require, service, snapshot)


FIXTURES = Path(__file__).resolve().parent / "fixtures"
MODULE_URL = "/api/modules/signals"
# One opaque whole-canvas document per module variant.
LAYOUT_DOCUMENT = {"nodes": [{"id": "u_sink", "at": [17, 29]}],
                   "wires": [{"points": [[1, 2], [3, 4]]}]}


# Domain expectations use signal names and edges instead of generated identifiers.
# A domain is (clock, edge, reset, reset_kind, reset_edge): an asynchronous reset
# reports its edge, a synchronous reset has no reliable polarity and reports none.
ASYNC = ("clk", "posedge", "rst_n", "async", "negedge")
SYNC = ("clk", "posedge", "sync_reset", "sync", None)
NEGEDGE = ("clk", "negedge", None, None, None)
ACTIVE_HIGH = ("fast_clk", "posedge", "clear", "async", "posedge")
# (end line, kind, domain, reads, writes, enables). The synchronous reset is a
# control guard, so sync_reset is no longer a data read of its block.
BLOCKS = {
    11: (11, "assign", None, ("b", "c"), "a", ()),
    13: (18, "always", ASYNC, ("b",), "q_async", ()),
    20: (23, "always_ff", ASYNC, ("c",), "q_ff", ()),
    25: (28, "always", SYNC, ("b", "c"), "q_sync", ()),
    30: (31, "always", NEGEDGE, ("c",), "q_neg", ()),
    33: (36, "always", ACTIVE_HIGH, ("c",), "q_fast", ()),
    38: (38, "always", None, ("b", "c"), "q_comb", ()),
}


def objects(rows, context):
    require(type(rows) is list, f"{context} must be an array")
    for row in rows:
        require(type(row) is dict, f"{context} item must be an object: {row!r}")
    return rows


def nonempty_string(value, context):
    require(type(value) is str and bool(value), f"{context} must be a nonempty string")
    return value


def by_name(rows, context):
    result = {}
    for row in objects(rows, context):
        name = nonempty_string(row["name"], f"{context}.name")
        require(name not in result, f"duplicate {context} name {name!r}")
        result[name] = row
    return result


def check_domains(graph, nets):
    domains = {}
    for row in objects(graph["domains"], "domains"):
        equal(set(row), {"id", "clock", "edge", "reset", "reset_kind", "reset_edge"},
              "clock domain fields")
        identifier = nonempty_string(row["id"], "domain.id")
        require(identifier not in domains, f"duplicate domain id {identifier!r}")
        clock = nonempty_string(row["clock"], "domain.clock")
        require(clock in nets, f"domain clock {clock!r} has no net")
        edge = nonempty_string(row["edge"], "domain.edge")
        require(edge in ("posedge", "negedge"), f"unknown clock edge {edge!r}")
        reset, reset_edge, reset_kind = row["reset"], row["reset_edge"], row["reset_kind"]
        if reset is None:
            require(reset_edge is None and reset_kind is None,
                    "clock-only domain must have null reset_edge and reset_kind")
            equal(identifier, f"{clock}:{edge}", "clock-only domain id")
        else:
            nonempty_string(reset, "domain.reset")
            require(reset in nets, f"domain reset {reset!r} has no net")
            require(reset_kind in ("sync", "async"), f"unknown reset kind {reset_kind!r}")
            if reset_kind == "sync":
                # A sync reset has no reliable polarity, so it reports no edge.
                require(reset_edge is None, "a sync reset domain must have null reset_edge")
                equal(identifier, f"{clock}:{edge}:{reset}:sync", "sync domain id")
            else:
                require(reset_edge in ("posedge", "negedge"), f"unknown reset edge {reset_edge!r}")
                equal(identifier, f"{clock}:{edge}:{reset}:{reset_edge}", "async domain id")
        domains[identifier] = (clock, edge, reset, reset_kind, reset_edge)
    equal(Counter(domains.values()), Counter((ASYNC, SYNC, NEGEDGE, ACTIVE_HIGH)),
          "distinct domain signatures and shared asynchronous reset")
    return domains


def check_blocks(graph, db, source, nets, domains, offset):
    seen = set()
    for block in by_name(graph["blocks"], "blocks").values():
        location = block["source"]
        require(type(location) is dict, "block.source must be an object")
        require(type(location["start_line"]) is int, "block start line must be an integer")
        start = location["start_line"] - offset
        require(start in BLOCKS and start not in seen, f"unexpected or duplicate block at line {start}")
        seen.add(start)
        end, kind, expected_domain, reads, writes, enables = BLOCKS[start]
        equal(set(block), {"name", "kind", "source", "domain_id", "enables", "accesses"},
              f"block fields at line {start}")
        equal(block["kind"], kind, f"kind at line {start}")
        equal(block["enables"], list(enables), f"enables at line {start}")
        check_source(location, db, source, start + offset, end + offset, f"block at line {start}")
        domain_id = block["domain_id"]
        if expected_domain is None:
            require(domain_id is None, f"combinational block at line {start} must have a null domain")
        else:
            nonempty_string(domain_id, f"domain id at line {start}")
            require(domain_id in domains, f"block at line {start} references an unknown domain")
            equal(domains[domain_id], expected_domain, f"domain at line {start}")
        accesses = []
        for row in objects(block["accesses"], f"accesses at line {start}"):
            net = nonempty_string(row["net"], "access.net")
            require(net in nets, f"accessed net {net!r} has no graph net")
            role = nonempty_string(row["role"], "access.role")
            accesses.append((net, role))
        expected = [(net, "read") for net in reads] + [(writes, "write")]
        equal(Counter(accesses), Counter(expected), f"read/write accesses at line {start}")
    equal(seen, set(BLOCKS), "functional block source lines")


def check_graph(port, db, source, offset=0, documents=None):
    graph = get(port, MODULE_URL)
    equal(graph["name"], "signals", "signals module name")
    check_source(graph["source"], db, source, 4 + offset, 39 + offset, "signals module")
    equal(get(port, MODULE_URL + "/source"), graph["source"], "module source query")
    leaf = get(port, "/api/modules/sink")
    equal(leaf["blocks"], [], "sink blocks")
    equal(leaf["domains"], [], "sink domains")
    instances = by_name(graph["instances"], "instances")
    equal(set(instances), {"u_sink"}, "instance names")
    instance = instances["u_sink"]
    equal(instance["target"], "sink", "sink target module")
    check_source(instance["source"], db, source, 9 + offset, 9 + offset, "sink instance")
    equal(get(port, MODULE_URL + "/instances/u_sink/source"), instance["source"], "instance source query")
    # A layout is a whole-module document now: no instance or net carries one.
    equal(set(instance), {"name", "target", "parameters", "source"},
          "instance fields without a layout")
    nets = by_name(graph["nets"], "nets")
    net = nets["a"]
    equal(net["data_type"], "wire", "output net type")
    equal(set(net), {"name", "data_type", "bit_width", "endpoints", "source"},
          "net fields without a layout")
    equal(graph["layout"], documents, "signals layout document")
    endpoints = objects(net["endpoints"], "a endpoints")
    equal([(row["instance"], row["port"], row["role"]) for row in endpoints],
          [("u_sink", "d", "consumer")], "a instance endpoint")
    check_blocks(graph, db, source, nets, check_domains(graph, nets), offset)


def expect_version(db, version=SCHEMA_VERSION):
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        equal(conn.execute("PRAGMA user_version").fetchone(), (version,), "SQLite schema version")
        equal(conn.execute("PRAGMA foreign_key_check").fetchall(), [], "SQLite foreign keys")
        # The reset kind is stored beside the domain, and a control input is
        # never stored as an access role: enables have their own table.
        equal({row[1] for row in conn.execute("PRAGMA table_info(clock_domains)")},
              {"id", "module_id", "clock", "edge", "reset", "reset_edge", "reset_kind"},
              "clock_domains columns")
        equal({row[1] for row in conn.execute("PRAGMA table_info(block_enables)")},
              {"block_id", "net_id", "ordinal"}, "block_enables columns")


def published_parameters(db, name):
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        return [row[0] for row in conn.execute(
            "SELECT parameters FROM modules WHERE name = ? ORDER BY parameters", (name,))]


def write_layout_document(db):
    """Store the opaque layout document of the published signals variant."""
    with closing(sqlite3.connect(db)) as conn, conn:
        variants = published_parameters(db, "signals")
        require(len(variants) == 1,
                f"the signals fixture publishes exactly one variant, got {variants!r}")
        conn.execute(
            "INSERT INTO module_layouts(module_name,parameters,layout_json,updated_at) "
            "VALUES('signals', ?, ?, strftime('%s','now'))",
            (variants[0], json.dumps(LAYOUT_DOCUMENT)))
        equal(conn.execute("SELECT module_name, parameters, layout_json FROM module_layouts").fetchall(),
              [("signals", variants[0], json.dumps(LAYOUT_DOCUMENT))],
              "the signals layout document row")


def test_signals(executable):
    with tempfile.TemporaryDirectory(prefix="live-schematic-signals-") as directory:
        cwd = Path(directory).resolve()
        source = cwd / "signals.sv"
        fixture = (FIXTURES / "signal_flow.sv").read_text(encoding="utf-8")
        source.write_text(fixture, encoding="utf-8")
        manifest = cwd / "signals.f"
        manifest.write_text("signals.sv\n", encoding="utf-8")
        database = cwd / "signals.db"
        with service(executable, cwd, manifest, database) as port:
            # Start-up only indexed the declaration; this request analysed it.
            check_graph(port, database, source)
            expect_version(database)

        # The layout document lives in module_layouts, which a publish never
        # reads or rewrites. A publish write failure must leave the schema, its
        # version, and that document exactly as they were.  Moving the source's
        # mtime is what makes the next request take the publish path again.
        write_layout_document(database)
        with closing(sqlite3.connect(database)) as conn, conn:
            conn.execute("""
                CREATE TRIGGER fail_publish BEFORE INSERT ON nets
                BEGIN
                    SELECT RAISE(ABORT, 'fixture publish write failure');
                END
            """)
        shifted = "// Shift source ranges on the next import.\n" + fixture
        advance_mtime(source, shifted)
        with service(executable, cwd, manifest, database) as port:
            # The start-up scan commits the changed snapshots before any request,
            # so the baseline is taken once the process is listening: everything
            # the failing publish would have written must then roll back.
            committed = snapshot(database)
            body = expect_error(port, database, MODULE_URL, 500,
                                "a write failure inside the publish transaction")
            # The 500 body is the generic fallback, not the SQLite message: the
            # server does not leak storage diagnostics to the client, and the
            # error is written to stderr instead.
            equal(body["error"], "query failed",
                  "the 500 body is the server's fixed fallback diagnostic")
            equal(snapshot(database), committed,
                  "a failed publish preserves the schema and the layout document")
        equal(snapshot(database), committed,
              "the failed publish left the database where it was")
        expect_version(database)
        with closing(sqlite3.connect(database)) as conn, conn:
            conn.execute("DROP TRIGGER fail_publish")
        with service(executable, cwd, manifest, database) as port:
            check_graph(port, database, source, offset=1, documents=LAYOUT_DOCUMENT)
            expect_version(database)

        # A malformed body is no longer a start-up failure: the scan only needs
        # the text.  The request that elaborates the file answers 422 and the
        # last committed graph stays.  The baseline is taken after the start has
        # committed the changed snapshot, so only the failed request is measured.
        invalid = shifted.replace("assign a = b & c;", "assign a = ;", 1)
        require(invalid != shifted, "malformed syntax fixture must replace the original assign")
        advance_mtime(source, invalid)
        with service(executable, cwd, manifest, database) as port:
            baseline = snapshot(database)
            body = expect_error(port, database, MODULE_URL, 422,
                                "a malformed body fails the request that elaborates it")
            require(f"{source}:12:" in body["error"],
                    f"the 422 diagnostic must name line 12 of {source}, got {body['error']!r}")
            equal(snapshot(database), baseline,
                  "malformed syntax preserves the last committed graph")
            equal(query(database, "SELECT name FROM modules ORDER BY name"),
                  [("signals",), ("sink",)],
                  "the committed variants survive the failed elaboration")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--executable", required=True, type=Path)
    test_signals(parser.parse_args().executable.resolve())
    print("backend signal analysis tests passed")


if __name__ == "__main__":
    main()
