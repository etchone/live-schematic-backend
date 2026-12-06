#!/usr/bin/env python3
"""Exercise the first import, SQLite persistence, and loopback REST queries."""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import closing, contextmanager
from http.client import HTTPConnection
import json
from pathlib import Path
import re
import sqlite3
import subprocess
import tempfile
import time


LEAF = """// The leaf is defined in a separate file.
module leaf(
    input wire din,
    output logic dout
);
endmodule
"""
TOP = """// The two internal nets connect three instances.
module top(
    input logic stimulus,
    output wire result
);
    wire relay_wire;
    logic relay_logic;
    leaf u_named (
        .dout(relay_wire),
        .din(stimulus)
    );
    leaf u_positional(relay_wire, relay_logic);
    leaf u_tail(.din(relay_logic), .dout(result));
endmodule
"""
LISTENING = re.compile(r"^Listening on 127\.0\.0\.1:(\d+)\r?\n", re.MULTILINE)


def require(condition, context):
    if not condition:
        raise AssertionError(context)


def equal(actual, expected, context):
    require(actual == expected, f"{context}: expected {expected!r}, got {actual!r}")


def command(executable, manifest, db):
    return [str(executable), "-f", str(manifest), str(db), "--port", "0"]


@contextmanager
def service(executable, cwd, manifest, db):
    with tempfile.TemporaryDirectory(prefix="live-schematic-server-") as log_dir:
        stdout = Path(log_dir) / "stdout.log"
        stderr = Path(log_dir) / "stderr.log"
        with stdout.open("wb") as output, stderr.open("wb") as errors:
            proc = subprocess.Popen(command(executable, manifest, db), cwd=cwd,
                                    stdout=output, stderr=errors)
        try:
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                require(proc.poll() is None, f"server exited before listening (rc={proc.returncode})")
                match = LISTENING.search(stdout.read_text(encoding="utf-8", errors="replace"))
                if match:
                    port = int(match.group(1))
                    require(0 < port <= 65535, f"invalid listening port {port}")
                    yield port
                    require(proc.poll() is None, f"server exited during queries (rc={proc.returncode})")
                    return
                time.sleep(0.025)
            raise AssertionError("server did not announce its loopback port within 10 seconds")
        except Exception as error:
            raise AssertionError(
                f"{error}\nserver stdout:\n{stdout.read_text(encoding='utf-8', errors='replace')}"
                f"\nserver stderr:\n{stderr.read_text(encoding='utf-8', errors='replace')}"
            ) from error
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()


def raw_get(port, path):
    """GET any path; returns (status, body). The body need not be an object.

    ``get`` refuses non-object bodies, but a layout endpoint legitimately
    answers ``null`` for a variant that has no document yet.
    """
    with closing(HTTPConnection("127.0.0.1", port, timeout=3)) as conn:
        conn.request("GET", path)
        response = conn.getresponse()
        body = response.read()
    require(body, f"GET {path} returned an empty body")
    return response.status, json.loads(body)


def get(port, path, expected_status=200):
    with closing(HTTPConnection("127.0.0.1", port, timeout=3)) as conn:
        conn.request("GET", path)
        response = conn.getresponse()
        body = response.read()
        equal(response.status, expected_status, f"GET {path} status ({body!r})")
    data = json.loads(body)
    require(isinstance(data, dict), f"GET {path} should return a JSON object, got {data!r}")
    return data


def check_source(source, db, file, start, end, context):
    require(isinstance(source["file"], str), f"{context}: file must be a string")
    equal((db.parent / source["file"]).resolve(), file.resolve(), f"{context} file")
    for key, line in (("start_line", start), ("end_line", end)):
        require(type(source[key]) is int, f"{context}: {key} must be an integer")
        equal(source[key], line, f"{context} {key}")


def named(items, context):
    require(isinstance(items, list), f"{context} must be an array")
    result = {item["name"]: item for item in items}
    equal(len(result), len(items), f"{context} unique names")
    return result


def check_graph(port, db, top, leaf, offset=0, documents=None):
    top_url = "/api/modules/top"
    leaf_url = "/api/modules/leaf"
    graph = get(port, top_url)
    equal(graph["name"], "top", "top module name")
    check_source(graph["source"], db, top, 2 + offset, 14 + offset, "top graph source")
    equal(get(port, top_url + "/source"), graph["source"], "top /source response")

    graph_leaf = get(port, leaf_url)
    equal(graph_leaf["name"], "leaf", "leaf module name")
    check_source(graph_leaf["source"], db, leaf, 2, 6, "leaf graph source")
    equal(get(port, leaf_url + "/source"), graph_leaf["source"], "leaf /source response")
    equal(graph_leaf["instances"], [], "leaf instances")
    named(graph_leaf["nets"], "leaf nets")

    for data, directions in (
        (graph, {"stimulus": "input", "result": "output"}),
        (graph_leaf, {"din": "input", "dout": "output"}),
    ):
        ports = named(data["ports"], f"{data['name']} ports")
        equal({name: row["direction"] for name, row in ports.items()}, directions,
              f"{data['name']} port directions")

    instances = named(graph["instances"], "top instances")
    ranges = {"u_named": (8, 11), "u_positional": (12, 12), "u_tail": (13, 13)}
    equal(instances.keys(), ranges.keys(), "top instance names")
    for name, row in instances.items():
        start, end = ranges[name]
        equal(row["target"], "leaf", f"{name} target")
        check_source(row["source"], db, top, start + offset, end + offset, f"{name} source")
        equal(get(port, f"{top_url}/instances/{name}/source"), row["source"],
              f"{name} /source response")
        # A layout is a whole-module document now, so an instance carries none.
        equal(set(row), {"name", "target", "parameters", "source"}, f"{name} instance fields")

    equal(graph["layout"], documents, "top layout document")
    nets = named(graph["nets"], "top nets")
    for name, kind, driver, consumer in (
        ("relay_wire", "wire", "u_named", "u_positional"),
        ("relay_logic", "logic", "u_positional", "u_tail"),
    ):
        row = nets[name]
        equal(row["data_type"], kind, f"{name} data type")
        equal(set(row), {"name", "data_type", "bit_width", "endpoints"}, f"{name} net fields")
        require(isinstance(row["endpoints"], list), f"{name} endpoints must be an array")
        actual = Counter((end["instance"], end["port"], end["role"]) for end in row["endpoints"])
        expected = Counter([(driver, "dout", "driver"), (consumer, "din", "consumer")])
        equal(actual, expected, f"{name} endpoints")


def set_layout_document(db, document_json):
    """Store the opaque layout document of every published ``top`` variant.

    A layout is one whole-canvas document per module variant, keyed by the
    variant's canonical parameters text and deliberately without a foreign key,
    so a startup import neither reads, rewrites, nor prunes it.  The fixture
    writes the row directly to prove the import leaves it alone.
    """
    stored = json.loads(document_json)
    require(isinstance(stored, dict),
            f"the fixture layout document must be a JSON object: {document_json!r}")
    with closing(sqlite3.connect(db)) as conn, conn:
        variants = [row[0] for row in conn.execute(
            "SELECT parameters FROM modules WHERE name = 'top' ORDER BY parameters")]
        require(variants, "top is not published, so it has no layout variant")
        for parameters in variants:
            conn.execute(
                "INSERT INTO module_layouts(module_name,parameters,layout_json,updated_at) "
                "VALUES('top', ?, ?, strftime('%s','now')) "
                "ON CONFLICT(module_name,parameters) DO UPDATE "
                "SET layout_json = excluded.layout_json",
                (parameters, document_json))
        equal(sorted(row[0] for row in conn.execute(
            "SELECT parameters FROM module_layouts WHERE module_name = 'top'")), variants,
              "every published top variant has a layout document row")
        equal([row[0] for row in conn.execute(
            "SELECT layout_json FROM module_layouts WHERE module_name = 'top' ORDER BY parameters")],
              [document_json] * len(variants), "the stored top layout document text")


def snapshot(db):
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        return conn.execute("PRAGMA user_version").fetchone(), tuple(conn.iterdump())


def tables(db):
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        return {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'")}


VERSION_GUARD = "unsupported SQLite schema version: {version} (expected 9); delete the database and restart"
GUARDED_TABLES = {"source_files", "modules", "instances", "nets", "module_ports",
                  "net_endpoints", "clock_domains", "functional_blocks", "block_accesses",
                  "logic_blocks", "logic_block_members", "module_layouts"}


def check_version_guard(executable, cwd, manifest, version):
    """A database at any other schema version is rejected without being touched."""
    db = cwd / f"version-{version}.db"
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.executescript("""
            CREATE TABLE marker(id INTEGER PRIMARY KEY, label TEXT NOT NULL);
            INSERT INTO marker(id, label) VALUES (1, 'preserve me');
        """)
        conn.execute(f"PRAGMA user_version = {version}")
    original = snapshot(db)
    original_tables = tables(db)
    equal(original[0], (version,), f"version-{version} fixture user_version")
    require("marker" in original_tables, f"version-{version} fixture marker table")
    expect_startup_failure(executable, cwd, manifest, db, f"schema version {version}",
                           diagnostic=VERSION_GUARD.format(version=version))
    equal(snapshot(db), original,
          f"schema version {version} rejection preserves the database dump and user_version")
    equal(snapshot(db)[0], (version,), f"schema version {version} rejection keeps user_version")
    rejected_tables = tables(db)
    equal(rejected_tables, original_tables,
          f"schema version {version} rejection adds no tables")
    require(not (GUARDED_TABLES & rejected_tables),
            f"schema version {version} rejection created schema tables: "
            f"{sorted(GUARDED_TABLES & rejected_tables)!r}")
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        equal(conn.execute("SELECT id,label FROM marker").fetchall(), [(1, "preserve me")],
              f"schema version {version} rejection preserves the marker row")


def expect_startup_failure(executable, cwd, manifest, db, context, diagnostic=None):
    result = subprocess.run(command(executable, manifest, db), cwd=cwd, capture_output=True,
                            text=True, encoding="utf-8", errors="replace", timeout=5)
    require(result.returncode > 0, f"{context}: expected a reported failure, got {result!r}")
    require(not LISTENING.search(result.stdout), f"{context}: unexpectedly started server")
    require(result.stderr.strip(), f"{context}: missing error diagnostic")
    if diagnostic is not None:
        require(diagnostic in result.stderr, f"{context}: unexpected diagnostic {result.stderr!r}")


def test_startup_query(executable):
    with tempfile.TemporaryDirectory(prefix="live-schematic-query-") as directory:
        cwd = Path(directory).resolve()
        (cwd / "lists").mkdir()
        (cwd / "rtl sources").mkdir()
        (cwd / "db").mkdir()
        top = cwd / "rtl sources" / "top.sv"
        leaf = cwd / "rtl sources" / "leaf.sv"
        manifest = Path("lists/project.f")
        db = cwd / "db" / "project.db"
        top.write_text(TOP, encoding="utf-8")
        leaf.write_text(LEAF, encoding="utf-8")
        (cwd / manifest).write_text(f"rtl sources/top.sv\n{leaf}\n", encoding="utf-8")

        with service(executable, cwd, manifest, db.relative_to(cwd)) as port:
            check_graph(port, db, top, leaf)
            for path in (
                "/api/modules/missing",
                "/api/modules/missing/source",
                "/api/modules/top/instances/missing/source",
                "/api/modules/leaf/instances/u_named/source",
            ):
                get(port, path, expected_status=404)
        require(db.is_file(), "initial import did not create the requested database")

        document = {"nodes": [{"id": "u_named", "at": [17, 29]}], "version": "one"}
        set_layout_document(db, json.dumps(document))
        shifted_top = "// Added before the module on restart.\n" + TOP
        top.write_text(shifted_top, encoding="utf-8")
        with service(executable, cwd, manifest, db) as port:
            check_graph(port, db, top, leaf, offset=1, documents=document)

        baseline = snapshot(db)
        top.write_text(shifted_top.replace("module top(", "module pending_update("), encoding="utf-8")
        for label, invalid_leaf in (
            ("missing endmodule", LEAF.removesuffix("endmodule\n")),
            ("missing parameter value", "module leaf #(parameter int WIDTH = ) ();\nendmodule\n"),
            ("missing source file", None),
        ):
            if invalid_leaf is None:
                leaf.unlink()
            else:
                leaf.write_text(invalid_leaf, encoding="utf-8")
            expect_startup_failure(executable, cwd, manifest, db, label)
            equal(snapshot(db), baseline, f"{label} preserves committed database")
            fresh_db = cwd / "db" / "fresh.db"
            expect_startup_failure(executable, cwd, manifest, fresh_db, f"{label} on fresh DB")
            require(not fresh_db.exists(), f"{label}: import created a database before validation")
        expect_startup_failure(executable, cwd, Path("lists/missing.f"), db, "missing file list")
        equal(snapshot(db), baseline, "missing file list preserves committed database")

        leaf.write_text(LEAF, encoding="utf-8")
        changed_top = "// Shift the source range during this import.\n" + shifted_top.replace(
            ".din(relay_logic)", ".din(relay_wire)")
        top.write_text(changed_top, encoding="utf-8")
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute("""
                CREATE TRIGGER fail_endpoint_insert BEFORE INSERT ON net_endpoints
                BEGIN
                    SELECT RAISE(ABORT, 'fixture write failure');
                END
            """)
        before_write = snapshot(db)
        expect_startup_failure(executable, cwd, manifest, db, "endpoint write failure",
                               diagnostic="fixture write failure")
        equal(snapshot(db), before_write, "endpoint write failure rolls back the entire import")
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute("DROP TRIGGER fail_endpoint_insert")
        with service(executable, cwd, manifest, db) as port:
            recovered = get(port, "/api/modules/top")
            check_source(recovered["source"], db, top, 4, 16, "source after retry")
            nets = named(recovered["nets"], "nets after retry")
            wire_consumers = {end["instance"] for end in nets["relay_wire"]["endpoints"]
                              if end["port"] == "din" and end["role"] == "consumer"}
            equal(wire_consumers, {"u_positional", "u_tail"}, "relay_wire consumers after retry")
            require(not any(end["instance"] == "u_tail" for end in nets["relay_logic"]["endpoints"]),
                    "retry retained the old u_tail connection")

        top.write_text(shifted_top, encoding="utf-8")
        # The document written before the failed imports is still served as a
        # whole: the failed transactions rolled back and the later imports left
        # module_layouts alone (it carries no foreign key to the analysis rows).
        with service(executable, cwd, manifest, db) as port:
            check_graph(port, db, top, leaf, offset=1, documents=document)


VERSION_GUARD_SOURCE = """module guard(input logic din, output logic dout);
    assign dout = din;
endmodule
"""


def test_version_guard(executable):
    with tempfile.TemporaryDirectory(prefix="live-schematic-version-guard-") as directory:
        cwd = Path(directory).resolve()
        (cwd / "guard.sv").write_text(VERSION_GUARD_SOURCE, encoding="utf-8")
        manifest = cwd / "guard.f"
        manifest.write_text("guard.sv\n", encoding="utf-8")
        for version in (7, 99):
            check_version_guard(executable, cwd, manifest, version)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--executable", required=True, type=Path)
    executable = parser.parse_args().executable.resolve()
    test_startup_query(executable)
    test_version_guard(executable)
    print("backend startup and query tests passed")


if __name__ == "__main__":
    main()
