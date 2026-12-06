#!/usr/bin/env python3
"""Exercise live project reparsing, cross-file binding, and rollback."""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import closing
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import sqlite3
import tempfile

from test_startup_query import (check_source, equal, get, named, require, service,
                                set_layout_document, snapshot)


LEAF = """module leaf(input wire din, output wire dout);
endmodule

module retired;
endmodule
"""
LEAF_EDITED = """// The signature changes the directions of both instances in top.
module leaf(
    output wire din,
    input wire dout
);
endmodule

module added;
endmodule
"""
ONLY_ADDED = """module added;
endmodule
"""
TOP = """module top(input wire stimulus, output wire result);
    wire relay_wire;
    leaf u_named(.din(stimulus), .dout(relay_wire));
    leaf u_remove(.din(relay_wire), .dout(result));
endmodule
"""
TOP_EDITED = """// The retained instance now spans several lines.
module top(input wire stimulus, output wire result);
    wire relay_wire;
    leaf u_named(
        .din(stimulus),
        .dout(relay_wire)
    );
    leaf u_new(.din(relay_wire), .dout(result));
endmodule
"""
TOP_FULL = "// Also update top during a full reparse.\n" + TOP_EDITED.replace(
    "u_new(.din(relay_wire)", "u_new(.din(stimulus)"
)
BLOCKS = """module logic_block(input logic d, clk, output wire a, output logic q);
    assign a = d;
    always @(posedge clk) begin
        q <= d;
    end
endmodule
"""

GRAPH = "/api/modules/"
FILE_REPARSE = "/api/reparse/file"
FULL_REPARSE = "/api/reparse"
# One opaque whole-canvas document per module variant; a reparse never rewrites it.
LAYOUT_DOCUMENT = {"nodes": [{"id": "u_named", "at": [17, 29]}],
                   "wires": [{"points": [[1, 2], [3, 4]]}]}
LAYOUT_JSON = json.dumps(LAYOUT_DOCUMENT)
NORMAL = {"din": "input", "dout": "output"}
REVERSED = {"din": "output", "dout": "input"}


def post(port, url, body=None, expected_status=200):
    headers = {} if body is None else {"Content-Type": "application/json"}
    with closing(HTTPConnection("127.0.0.1", port, timeout=5)) as conn:
        conn.request("POST", url, body=body, headers=headers)
        response = conn.getresponse()
        data = response.read()
    equal(response.status, expected_status, f"POST {url} status ({data!r})")
    result = json.loads(data)
    require(isinstance(result, dict), f"POST {url} should return a JSON object, got {result!r}")
    if expected_status >= 400:
        require(isinstance(result.get("error"), str) and result["error"].strip(),
                f"POST {url} should return an error diagnostic, got {result!r}")
    else:
        equal(result.get("status"), "ok", f"POST {url} success response")
    return result


def file_body(path):
    return json.dumps({"path": str(path)})


def check_leaf(port, db, leaf, directions, lines):
    graph = get(port, GRAPH + "leaf")
    equal(graph["name"], "leaf", "leaf module name")
    check_source(graph["source"], db, leaf, *lines, "leaf source")
    equal(get(port, GRAPH + "leaf/source"), graph["source"], "leaf /source response")
    equal({name: row["direction"] for name, row in named(graph["ports"], "leaf ports").items()},
          directions, "leaf port directions")


def check_top(port, db, top, lines, instance_lines, directions, other_input="relay_wire"):
    graph = get(port, GRAPH + "top")
    equal(graph["name"], "top", "top module name")
    check_source(graph["source"], db, top, *lines, "top source")
    equal(get(port, GRAPH + "top/source"), graph["source"], "top /source response")
    instances = named(graph["instances"], "top instances")
    equal(set(instances), set(instance_lines), "top instance names")
    for name, row in instances.items():
        equal(row["target"], "leaf", f"{name} keeps the source target name")
        check_source(row["source"], db, top, *instance_lines[name], f"{name} source")
        equal(get(port, GRAPH + f"top/instances/{name}/source"), row["source"], f"{name} /source response")
        equal(set(row), {"name", "target", "parameters", "source"},
              f"{name} instance fields without a layout")

    nets = named(graph["nets"], "top nets")
    equal(set(nets), {"stimulus", "relay_wire", "result"}, "top net names")
    equal(graph["layout"], LAYOUT_DOCUMENT, "top layout document survives the reparse")
    expected = {name: Counter() for name in nets}
    if directions:
        for name in instances:
            connected = (("din", "stimulus"), ("dout", "relay_wire")) if name == "u_named" else (
                ("din", other_input), ("dout", "result")
            )
            for pin, net in connected:
                role = "driver" if directions[pin] == "output" else "consumer"
                expected[net][name, pin, role] += 1
    for name, row in nets.items():
        actual = Counter((end["instance"], end["port"], end["role"]) for end in row["endpoints"])
        equal(actual, expected[name], f"{name} endpoints")
    return graph


def mtimes(db):
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        return {(db.parent / path).resolve(): mtime for path, mtime in conn.execute(
            "SELECT path, mtime FROM source_files"
        )}


def advance_mtime(path, text):
    old = path.stat()
    path.write_text(text, encoding="utf-8")
    os.utime(path, ns=(old.st_atime_ns, old.st_mtime_ns + 2_000_000_000))


def check_single_and_full(port, cwd, db, leaf, top):
    old_instances = {"u_named": (3, 3), "u_remove": (4, 4)}
    new_instances = {"u_named": (4, 7), "u_new": (8, 8)}
    full_instances = {"u_named": (5, 8), "u_new": (9, 9)}
    original_mtimes = mtimes(db)
    set_layout_document(db, LAYOUT_JSON)
    equal(get(port, GRAPH + "top")["layout"], LAYOUT_DOCUMENT,
          "the written top layout document reads back")
    check_leaf(port, db, leaf, NORMAL, (1, 2))
    check_top(port, db, top, (1, 5), old_instances, NORMAL)
    get(port, GRAPH + "retired")
    get(port, GRAPH + "added", expected_status=404)

    advance_mtime(top, TOP_EDITED)
    advance_mtime(leaf, LEAF_EDITED)
    post(port, FILE_REPARSE, file_body(leaf.relative_to(cwd)))
    check_leaf(port, db, leaf, REVERSED, (2, 6))
    check_top(port, db, top, (1, 5), old_instances, REVERSED)
    get(port, GRAPH + "retired", expected_status=404)
    check_source(get(port, GRAPH + "added/source"), db, leaf, 8, 9, "added module source")
    refreshed = mtimes(db)
    equal(refreshed[top], original_mtimes[top], "single-file reparse keeps the old top mtime")
    require(refreshed[leaf] != original_mtimes[leaf], "single-file reparse publishes the new leaf mtime")

    advance_mtime(leaf, ONLY_ADDED)
    post(port, FILE_REPARSE, file_body(leaf))
    get(port, GRAPH + "leaf", expected_status=404)
    check_top(port, db, top, (1, 5), old_instances, None)
    advance_mtime(leaf, LEAF_EDITED)
    post(port, FILE_REPARSE, file_body(leaf))
    check_top(port, db, top, (1, 5), old_instances, REVERSED)

    post(port, FILE_REPARSE, file_body(top))
    check_top(port, db, top, (2, 9), new_instances, REVERSED)
    get(port, GRAPH + "top/instances/u_remove/source", expected_status=404)
    require(mtimes(db)[top] != original_mtimes[top], "reparsing top publishes its new mtime")

    advance_mtime(leaf, LEAF)
    advance_mtime(top, TOP_FULL)
    post(port, FULL_REPARSE)
    check_leaf(port, db, leaf, NORMAL, (1, 2))
    check_top(port, db, top, (3, 10), full_instances, NORMAL, other_input="stimulus")
    get(port, GRAPH + "retired")
    get(port, GRAPH + "added", expected_status=404)


def check_errors(port, cwd, outside, db, leaf, top):
    old_top = get(port, GRAPH + "top")
    old_leaf = get(port, GRAPH + "leaf")
    old_database = snapshot(db)

    def expect_failure(url, body, status, label, baseline=old_database):
        response = post(port, url, body, expected_status=status)
        equal(snapshot(db), baseline, f"{label} preserves the database snapshot")
        equal(get(port, GRAPH + "top"), old_top, f"{label} keeps top queryable")
        equal(get(port, GRAPH + "leaf"), old_leaf, f"{label} keeps leaf queryable")
        return response

    for body in ("{", "[]", "{}", '{"path": 12}', '{"path": ""}', '{"path": "leaf.sv", "extra": 0}'):
        expect_failure(FILE_REPARSE, body, 400, f"invalid file request {body!r}")
    expect_failure(FILE_REPARSE, file_body(outside), 404, "file outside the project")
    expect_failure(FILE_REPARSE, file_body(cwd / "not-listed.sv"), 404, "file absent from the manifest")

    leaf.unlink()
    expect_failure(FILE_REPARSE, file_body(leaf), 422, "missing registered file")
    leaf.write_text(LEAF.replace("endmodule", "", 1), encoding="utf-8")
    expect_failure(FILE_REPARSE, file_body(leaf), 422, "invalid RTL in a file reparse")
    expect_failure(FULL_REPARSE, None, 422, "invalid RTL in a full reparse")

    advance_mtime(leaf, LEAF_EDITED)
    advance_mtime(top, TOP_EDITED)
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("""
            CREATE TRIGGER fail_reparse_endpoint BEFORE INSERT ON net_endpoints
            BEGIN
                SELECT RAISE(ABORT, 'fixture reparse write failure');
            END
        """)
    try:
        before_write = snapshot(db)
        expect_failure(FILE_REPARSE, file_body(leaf), 500, "SQLite failure in a file reparse", before_write)
        expect_failure(FULL_REPARSE, None, 500, "SQLite failure in a full reparse", before_write)
    finally:
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute("DROP TRIGGER fail_reparse_endpoint")
    equal(snapshot(db), old_database, "failed writes leave the previous data intact")

    post(port, FULL_REPARSE)
    check_leaf(port, db, leaf, REVERSED, (2, 6))
    check_top(port, db, top, (2, 9), {"u_named": (4, 7), "u_new": (8, 8)}, REVERSED)
    get(port, GRAPH + "retired", expected_status=404)


def check_manifest(port, cwd, manifest, db):
    new_source = cwd / "enrolled.sv"
    new_source.write_text("module enrolled;\nendmodule\n", encoding="utf-8")
    filelist = cwd / manifest
    original = filelist.read_text(encoding="utf-8")
    filelist.write_text(original + "enrolled.sv\n", encoding="utf-8")
    baseline = snapshot(db)
    post(port, FILE_REPARSE, file_body(new_source), expected_status=404)
    equal(snapshot(db), baseline, "single-file rejection preserves the committed manifest")
    get(port, GRAPH + "enrolled", expected_status=404)

    post(port, FULL_REPARSE)
    check_source(get(port, GRAPH + "enrolled/source"), db, new_source, 1, 2, "new manifest entry")
    require(new_source in mtimes(db), "new manifest entry is recorded in source_files")

    filelist.write_text(original, encoding="utf-8")
    post(port, FULL_REPARSE)
    get(port, GRAPH + "enrolled", expected_status=404)
    require(new_source not in mtimes(db), "removed manifest entry is deleted from source_files")
    post(port, FILE_REPARSE, file_body(new_source), expected_status=404)


def test_reparse(executable):
    with tempfile.TemporaryDirectory(prefix="live-schematic-reparse-") as directory:
        root = Path(directory).resolve()
        cwd = root / "project"
        (cwd / "lists").mkdir(parents=True)
        rtl = cwd / "rtl sources"
        rtl.mkdir()
        top, leaf = rtl / "top.sv", rtl / "leaf.sv"
        top.write_text(TOP, encoding="utf-8")
        leaf.write_text(LEAF, encoding="utf-8")
        outside = root / "outside.sv"
        for path in (outside, cwd / "not-listed.sv"):
            path.write_text("module outside;\nendmodule\n", encoding="utf-8")
        manifest = Path("lists/project.f")
        (cwd / manifest).write_text(f"{top.relative_to(cwd)}\n{leaf}\n", encoding="utf-8")
        db = cwd / "project.db"
        with service(executable, cwd, manifest, db) as port:
            check_single_and_full(port, cwd, db, leaf, top)
            check_errors(port, cwd, outside, db, leaf, top)
            check_manifest(port, cwd, manifest, db)


def test_block_ids(executable):
    with tempfile.TemporaryDirectory(prefix="live-schematic-block-ids-") as directory:
        cwd = Path(directory).resolve()
        source = cwd / "blocks.sv"
        source.write_text(BLOCKS, encoding="utf-8")
        manifest = cwd / "blocks.f"
        manifest.write_text("blocks.sv\n", encoding="utf-8")
        db = cwd / "blocks.db"
        url = GRAPH + "logic_block"
        with service(executable, cwd, manifest, db) as port:
            before = {block["kind"]: block for block in get(port, url)["blocks"]}
            equal(set(before), {"assign", "always"}, "initial functional blocks")
            edited = "// Insert lines without changing tokens.\n\n" + BLOCKS.replace(
                "        q <= d;", "        // Another comment in the block.\n        q <= d;"
            )
            advance_mtime(source, edited)
            post(port, FILE_REPARSE, file_body(source))
            after = {block["kind"]: block for block in get(port, url)["blocks"]}
            equal(set(after), set(before), "reparsed functional blocks")
            for kind, (initial_lines, edited_lines) in {
                "assign": ((2, 2), (4, 4)),
                "always": ((3, 5), (5, 8)),
            }.items():
                check_source(before[kind]["source"], db, source, *initial_lines, f"initial {kind} source")
                check_source(after[kind]["source"], db, source, *edited_lines, f"reparsed {kind} source")
                equal(after[kind]["name"], before[kind]["name"], f"stable {kind} identifier")
                equal(after[kind]["accesses"], before[kind]["accesses"], f"stable {kind} accesses")
                equal(after[kind]["enables"], before[kind]["enables"], f"stable {kind} enables")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--executable", required=True, type=Path)
    executable = parser.parse_args().executable.resolve()
    test_reparse(executable)
    test_block_ids(executable)
    print("backend live reparse tests passed")


if __name__ == "__main__":
    main()
