#!/usr/bin/env python3
"""Exercise start-up indexing, on-demand analysis, and loopback REST queries.

Start-up no longer analyses anything: it reads the v list, scans every ordinary
source for `module` declarations, records the index and listens.  The graph of a
module is produced the first time it is requested, which is what this module's
`warm` helper expresses, and the rest of the suite imports both from here.
"""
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
from urllib.parse import quote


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

# Schema 12 makes logic-block membership single-owner: a member row may name one
# logic block at most, and logic-block ids are never reused after deletion.
SCHEMA_VERSION = 12
GUARDED_TABLES = {"source_files", "modules", "instances", "nets", "module_ports",
                  "net_endpoints", "clock_domains", "functional_blocks", "block_accesses",
                  "logic_blocks", "logic_block_members", "module_layouts",
                  "module_declarations", "module_inputs"}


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
    with closing(HTTPConnection("127.0.0.1", port, timeout=5)) as conn:
        conn.request("GET", path)
        response = conn.getresponse()
        body = response.read()
    require(body, f"GET {path} returned an empty body")
    return response.status, json.loads(body)


def raw_body(port, path):
    """The exact response bytes of one GET, for byte-for-byte comparisons."""
    with closing(HTTPConnection("127.0.0.1", port, timeout=5)) as conn:
        conn.request("GET", path)
        response = conn.getresponse()
        return response.status, response.read()


def get(port, path, expected_status=200):
    with closing(HTTPConnection("127.0.0.1", port, timeout=5)) as conn:
        conn.request("GET", path)
        response = conn.getresponse()
        body = response.read()
        equal(response.status, expected_status, f"GET {path} status ({body!r})")
    data = json.loads(body)
    require(isinstance(data, dict), f"GET {path} should return a JSON object, got {data!r}")
    return data


def module_url(name):
    return "/api/modules/" + quote(name, safe="")


def warm(port, *names):
    """Request the named tops so their closures are published, and return them.

    On-demand analysis publishes on the first request of a module, so a test
    that asserts a graph asks for it here instead of relying on a start-up that
    no longer analyses.  A warm-up must succeed: a silent 404 would turn the
    graph checks that follow into vacuous ones.
    """
    return [get(port, module_url(name)) for name in names]


def expect_error(port, db, path, expected_status, context):
    """A rejected query states its status, says why, and moves no rows."""
    before = snapshot(db)
    status, body = raw_get(port, path)
    equal(status, expected_status, f"{context}: GET {path} status ({body!r})")
    require(isinstance(body, dict), f"{context}: error body must be an object, got {body!r}")
    equal(set(body), {"error"}, f"{context}: error body shape")
    require(isinstance(body["error"], str) and body["error"].strip(),
            f"{context}: missing error diagnostic in {body!r}")
    equal(snapshot(db), before, f"{context}: the rejected query preserves the database")
    return body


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
    top_url = module_url("top")
    leaf_url = module_url("leaf")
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

    for data, url, file, directions, lines, shift in (
        (graph, top_url, top, {"stimulus": "input", "result": "output"},
         {"stimulus": 3, "result": 4}, offset),
        (graph_leaf, leaf_url, leaf, {"din": "input", "dout": "output"},
         {"din": 3, "dout": 4}, 0),
    ):
        ports = named(data["ports"], f"{data['name']} ports")
        equal({name: row["direction"] for name, row in ports.items()}, directions,
              f"{data['name']} port directions")
        for name, row in ports.items():
            equal(set(row), {"name", "direction", "bit_width", "source"},
                  f"{data['name']} port {name} fields")
            check_source(row["source"], db, file, lines[name] + shift,
                         lines[name] + shift, f"{data['name']} port {name} source")
            equal(get(port, f"{url}/ports/{name}/source"), row["source"],
                  f"{data['name']} port {name} /source response")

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
    for name, kind, driver, consumer, line in (
        ("relay_wire", "wire", "u_named", "u_positional", 6),
        ("relay_logic", "logic", "u_positional", "u_tail", 7),
    ):
        row = nets[name]
        equal(row["data_type"], kind, f"{name} data type")
        equal(set(row), {"name", "data_type", "bit_width", "endpoints", "source"},
              f"{name} net fields")
        check_source(row["source"], db, top, line + offset, line + offset, f"{name} source")
        equal(get(port, f"{top_url}/nets/{name}/source"), row["source"],
              f"{name} /source response")
        require(isinstance(row["endpoints"], list), f"{name} endpoints must be an array")
        actual = Counter((end["instance"], end["port"], end["role"]) for end in row["endpoints"])
        expected = Counter([(driver, "dout", "driver"), (consumer, "din", "consumer")])
        equal(actual, expected, f"{name} endpoints")
    # A top-level port's own net points at the same declaration line as its port.
    for url, data, file, lines, shift in (
        (top_url, graph, top, {"stimulus": 3, "result": 4}, offset),
        (leaf_url, graph_leaf, leaf, {"din": 3, "dout": 4}, 0),
    ):
        all_nets = named(data["nets"], f"{data['name']} nets")
        for name, line in lines.items():
            check_source(all_nets[name]["source"], db, file, line + shift, line + shift,
                         f"{data['name']} port net {name} source")
            equal(get(port, f"{url}/nets/{name}/source"), all_nets[name]["source"],
                  f"{data['name']} port net {name} /source response")


def query(db, statement, args=()):
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        return conn.execute(statement, args).fetchall()


def published_modules(db):
    """Every module name with at least one published variant."""
    return [row[0] for row in query(db, "SELECT DISTINCT name FROM modules ORDER BY name")]


def published_variants(db, name):
    return [row[0] for row in query(db,
                                    "SELECT parameters FROM modules WHERE name = ? "
                                    "ORDER BY parameters", (name,))]


def declaration_rows(db):
    """(absolute path, module name, from_library) for every index row."""
    return [(Path(row[0]).resolve(), row[1], row[2]) for row in query(
        db, "SELECT f.path, d.module_name, d.from_library FROM module_declarations d "
            "JOIN source_files f ON f.id = d.file_id "
            "ORDER BY f.path, d.module_name")]


def indexed_modules(db):
    return {row[1] for row in declaration_rows(db)}


def source_paths(db):
    return {Path(row[0]).resolve() for row in query(db, "SELECT path FROM source_files")}


def module_inputs(db):
    """[(module name, parameters, absolute path, mtime)] of the recorded inputs."""
    return [(row[0], row[1], (db.parent / row[2]).resolve(), row[3]) for row in query(db, """
        SELECT m.name, m.parameters, f.path, i.mtime
        FROM module_inputs i
        JOIN modules m ON m.id = i.module_id
        JOIN source_files f ON f.id = i.file_id
        ORDER BY m.name, m.parameters, f.path""")]


def set_layout_document(db, document_json):
    """Store the opaque layout document of every published ``top`` variant.

    A layout is one whole-canvas document per module variant, keyed by the
    variant's canonical parameters text and deliberately without a foreign key,
    so publishing neither reads, rewrites, nor prunes it.  The fixture writes
    the row directly to prove the publish leaves it alone.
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


VERSION_GUARD = ("unsupported SQLite schema version: {version} (expected "
                 f"{SCHEMA_VERSION}); delete the database and restart")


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
                            text=True, encoding="utf-8", errors="replace", timeout=10)
    require(result.returncode > 0, f"{context}: expected a reported failure, got {result!r}")
    require(not LISTENING.search(result.stdout), f"{context}: unexpectedly started server")
    require(result.stderr.strip(), f"{context}: missing error diagnostic")
    if diagnostic is not None:
        require(diagnostic in result.stderr, f"{context}: unexpected diagnostic {result.stderr!r}")


def write_project(cwd):
    """The two-file fixture used by the start-up and graph checks."""
    top = cwd / "rtl sources" / "top.sv"
    leaf = cwd / "rtl sources" / "leaf.sv"
    top.parent.mkdir(parents=True, exist_ok=True)
    top.write_text(TOP, encoding="utf-8")
    leaf.write_text(LEAF, encoding="utf-8")
    manifest = Path("lists/project.f")
    (cwd / "lists").mkdir(exist_ok=True)
    (cwd / manifest).write_text(f"rtl sources/top.sv\n{leaf}\n", encoding="utf-8")
    return top, leaf, manifest


def test_startup_index(executable):
    """A: a clean start indexes the declarations and analyses nothing."""
    with tempfile.TemporaryDirectory(prefix="live-schematic-startup-index-") as directory:
        cwd = Path(directory).resolve()
        top, leaf, manifest = write_project(cwd)
        db = cwd / "project.db"
        with service(executable, cwd, manifest, db) as port:
            # The start-up scan is complete: both ordinary sources are indexed
            # and have snapshots, even though no graph exists yet.
            equal(query(db, "SELECT COUNT(*) FROM source_files"), [(2,)],
                  "start-up records a snapshot of every ordinary source")
            equal(query(db, "SELECT COUNT(*) FROM modules"), [(0,)],
                  "a clean start publishes no module graph")
            equal(sorted(declaration_rows(db)),
                  sorted([(top.resolve(), "top", 0), (leaf.resolve(), "leaf", 0)]),
                  "start-up indexes exactly the module declarations of the sources")
            equal(indexed_modules(db), {"leaf", "top"}, "the indexed module set")
            equal(source_paths(db), {top.resolve(), leaf.resolve()},
                  "the indexed source set")
            # No module_inputs row can exist without a published module, and none
            # of the analysis tables may hold a row either.
            equal(query(db, "SELECT COUNT(*) FROM module_inputs"), [(0,)],
                  "a start-up analyses nothing, so no input is recorded")
            for table in ("instances", "nets", "module_ports", "net_endpoints",
                          "clock_domains", "functional_blocks", "block_accesses",
                          "block_enables", "logic_blocks", "logic_block_members",
                          "module_layouts"):
                equal(query(db, f"SELECT COUNT(*) FROM {table}"), [(0,)],
                      f"a clean start leaves {table} empty")
            require(db.is_file(), "start-up did not create the database")
            # The schema is the on-demand one.
            equal(query(db, "PRAGMA user_version"), [(SCHEMA_VERSION,)],
                  "start-up creates the current schema version")
            equal(query(db, "PRAGMA foreign_key_check"), [], "start-up leaves valid foreign keys")


def check_graph_after_warm(port, db, top, leaf, offset=0, documents=None):
    """The same graph assertions as before, after the first request parsed it."""
    check_graph(port, db, top, leaf, offset=offset, documents=documents)
    # The first request of a module is what publishes it, and it records the
    # files the variant was computed from.
    require(published_modules(db) == ["leaf", "top"],
            f"requesting top publishes top and its reachable child, got "
            f"{published_modules(db)!r}")
    inputs = {(name, path) for name, _, path, _ in module_inputs(db)}
    equal(inputs, {("top", top.resolve()), ("top", leaf.resolve()),
                   ("leaf", leaf.resolve()), ("leaf", top.resolve())},
          "module_inputs records each variant's own file and closure, and the "
          "sources before each in the list")


def test_startup_query(executable):
    """B/C/D/G: on demand analysis, the fast path, and cumulative publishing."""
    with tempfile.TemporaryDirectory(prefix="live-schematic-query-") as directory:
        cwd = Path(directory).resolve()
        top, leaf, manifest = write_project(cwd)
        (cwd / "db").mkdir()
        db = cwd / "db" / "project.db"

        with service(executable, cwd, manifest, db) as port:
            equal(query(db, "SELECT COUNT(*) FROM modules"), [(0,)],
                  "the first request is the first analysis")
            first = raw_body(port, module_url("top"))
            equal(first[0], 200, f"GET a never analysed top ({first[1]!r})")
            check_graph_after_warm(port, db, top, leaf)
            recorded = query(db, "SELECT path, mtime FROM source_files ORDER BY path")
            # B: the second request is served from the database, byte for byte.
            equal(raw_body(port, module_url("top")), first,
                  "a repeated request answers the identical graph bytes")
            # D5: and the fast path rewrites nothing, the source snapshots included.
            equal(query(db, "SELECT path, mtime FROM source_files ORDER BY path"), recorded,
                  "the fast path leaves the recorded source snapshots unchanged")
            equal(query(db, "SELECT COUNT(*) FROM source_files WHERE mtime = 0"), [(0,)],
                  "every source snapshot carries a real mtime")
            for path in (
                module_url("missing"),
                module_url("missing") + "/source",
                module_url("top") + "/instances/missing/source",
                module_url("leaf") + "/instances/u_named/source",
            ):
                expect_error(port, db, path, 404, f"unknown target {path}")
        require(db.is_file(), "the first request did not create the requested database")

        document = {"nodes": [{"id": "u_named", "at": [17, 29]}], "version": "one"}
        set_layout_document(db, json.dumps(document))
        shifted_top = "// Added before the module on restart.\n" + TOP
        # The restart invalidates top: the mtime moved, so the next request
        # reparses and returns the shifted source range.
        top.write_text(shifted_top, encoding="utf-8")
        with service(executable, cwd, manifest, db) as port:
            check_graph(port, db, top, leaf, offset=1, documents=document)

        # An RTL error is reported when the module is requested, not at start-up.
        # The failed request also rolls back the start-up publication of the new
        # mtimes, so the baseline is taken while the process is alive: the
        # start-up scan of the next process re-reads the disk and writes the
        # changed snapshots before the failing request can act.
        top.write_text(shifted_top.replace("module top(", "module pending_update("),
                       encoding="utf-8")
        for label, invalid_leaf in (
            ("missing endmodule", LEAF.removesuffix("endmodule\n")),
            ("missing parameter value", "module leaf #(parameter int WIDTH = ) ();\nendmodule\n"),
        ):
            leaf.write_text(invalid_leaf, encoding="utf-8")
            with service(executable, cwd, manifest, db) as port:
                # The start-up scan only looks for the `module` keyword, so a
                # broken body does not stop it.
                before = snapshot(db)
                expect_error(port, db, module_url("top"), 422, label)
            equal(snapshot(db), before, f"{label} preserves the database")
            equal(query(db, "SELECT COUNT(*) FROM modules"), [(2,)],
                  f"{label}: the committed graphs are still published")
            equal(query(db, "SELECT name FROM modules ORDER BY name"), [("leaf",), ("top",)],
                  f"{label}: the committed variants are the ones before the failure")

        # A source that cannot be read is still a start-up error: the scan needs
        # the text of every ordinary source.
        leaf.unlink()
        before_missing = snapshot(db)
        expect_startup_failure(executable, cwd, manifest, db, "missing source file")
        equal(snapshot(db), before_missing, "missing source file preserves the database")
        expect_startup_failure(executable, cwd, Path("lists/missing.f"), db, "missing file list")
        equal(snapshot(db), before_missing, "missing file list preserves the database")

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
        with service(executable, cwd, manifest, db) as port:
            # A failed publish is a server error and rolls the whole transaction
            # back: the previous graph is still what the next request serves.
            before_write = snapshot(db)
            expect_error(port, db, module_url("top"), 500, "endpoint write failure")
            equal(snapshot(db), before_write,
                  "endpoint write failure rolls back the entire publish")
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute("DROP TRIGGER fail_endpoint_insert")
        with service(executable, cwd, manifest, db) as port:
            recovered = get(port, module_url("top"))
            check_source(recovered["source"], db, top, 4, 16, "source after retry")
            nets = named(recovered["nets"], "nets after retry")
            wire_consumers = {end["instance"] for end in nets["relay_wire"]["endpoints"]
                              if end["port"] == "din" and end["role"] == "consumer"}
            equal(wire_consumers, {"u_positional", "u_tail"}, "relay_wire consumers after retry")
            require(not any(end["instance"] == "u_tail" for end in nets["relay_logic"]["endpoints"]),
                    "retry retained the old u_tail connection")

        top.write_text(shifted_top, encoding="utf-8")
        # The document written before the failed publishes is still served as a
        # whole: the failed transactions rolled back and the later publishes left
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
        # Every schema but the current one is rejected, including the previous
        # version 11 that this node supersedes.
        for version in (7, 9, 10, 11, 99):
            check_version_guard(executable, cwd, manifest, version)


def test_startup_does_not_analyse(executable):
    """J: a broken RTL body in the v list no longer stops the server.

    The scan only needs the text of each source, so a syntax error must not
    prevent listening; it surfaces as a 422 on the request that needs the
    elaboration, and the diagnostic names the offending file.
    """
    with tempfile.TemporaryDirectory(prefix="live-schematic-startup-broken-") as directory:
        cwd = Path(directory).resolve()
        broken = cwd / "broken.sv"
        broken.write_text("module broken(input logic d);\n  assign d = ;\nendmodule\n",
                          encoding="utf-8")
        # A second, healthy source: the point of this case is that the *start*
        # survives the broken one, not that the healthy graph can be produced
        # from a project whose elaboration is broken.
        (cwd / "good.sv").write_text("module good(input logic d);\nendmodule\n",
                                     encoding="utf-8")
        manifest = cwd / "project.f"
        manifest.write_text("good.sv\nbroken.sv\n", encoding="utf-8")
        db = cwd / "project.db"
        with service(executable, cwd, manifest, db) as port:
            equal(query(db, "SELECT COUNT(*) FROM modules"), [(0,)],
                  "J: the broken source does not stop the start-up scan")
            equal(indexed_modules(db), {"good", "broken"},
                  "J: the declaration scan indexes a syntactically invalid source")
            equal(query(db, "SELECT COUNT(*) FROM source_files"), [(2,)],
                  "J: both ordinary sources have a snapshot after the start")
            before = snapshot(db)
            body = expect_error(port, db, module_url("broken"), 422,
                                "J: requesting the broken module reports the elaboration error")
            equal(snapshot(db), before,
                  "J: the failed elaboration publishes no partial graph")
            require("broken.sv" in body["error"],
                    f"J: the 422 diagnostic must name the source, got {body['error']!r}")
            # Requesting the same module again re-attempts the parse (nothing was
            # published), so a broken project does not get cached as healthy.
            expect_error(port, db, module_url("broken"), 422,
                         "J: the broken module is still broken on the next request")

        # A healthy project still analyses normally, so the 422 above comes from
        # the broken file and not from the deferred-analysis path as such.
        healthy = cwd / "healthy.f"
        healthy.write_text("good.sv\n", encoding="utf-8")
        with service(executable, cwd, healthy, cwd / "healthy.db") as port:
            equal(get(port, module_url("good"))["name"], "good",
                  "J: a project without a broken file serves its module")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--executable", required=True, type=Path)
    executable = parser.parse_args().executable.resolve()
    test_startup_index(executable)
    test_startup_query(executable)
    test_startup_does_not_analyse(executable)
    test_version_guard(executable)
    print("backend startup and query tests passed")


if __name__ == "__main__":
    main()
