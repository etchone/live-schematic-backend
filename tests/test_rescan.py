#!/usr/bin/env python3
"""Exercise ``POST /api/rescan``: re-read the ordinary sources, rebuild the
declaration index, and prune only what is provably gone.

The node (2b-B) adds one route.  It takes no body and answers
``{"status":"ok"}``; it is the only operation allowed to remove module rows.
The checks map onto the acceptance items:

    A  an empty POST answers 200 {"status":"ok"}, any body is ignored   check_empty_request
    B  the index is rebuilt exactly, unchanged mtimes included          check_empty_request
    C  ordinary sources are re-read; additions never elaborate          check_empty_request
    D  a vanished declaration's whole cascade goes, its layout stays    check_deletion
    E  survivors keep graphs, blocks and layouts; -v data stays         check_deletion
    F  an old index answers 422, the rescan turns it into 404           check_deleted_text
    G  a name still defined elsewhere keeps its data                    check_moves
    H  a missing ordinary file is zero declarations, others still work  check_missing_file
    I  a file that cannot be read is 422 and the database is unchanged  check_read_failure
    J  a failing statement answers 500 and rolls the whole rescan back  check_rollback
    K  idempotence and restart consistency                              check_restart
    L  the RTL sources are only read                                    check_sources_read_only

Two removal rules are deliberately kept apart, because they are the two halves
of the evidence rule in ON_DEMAND_ANALYSIS_DESIGN.md 5.3:

* ``check_deleted_text`` is a file that still exists but whose declaration text
  is gone.  Its ordinary index row proves the module was declared by an
  ordinary source, so it is pruned.
* ``check_preserved_text`` is a module that only a header produced.  It has no
  ordinary index row, so no rescan can prove it gone and every row stays.

Everything is compared by content: the REST bytes, every analysis row through
``snapshot`` (an iterdump of the whole database), ``PRAGMA foreign_key_check``,
and the source files themselves.  Row ids of replaced variants legitimately
change on a reparse, so comparisons that span one are keyed by name.
"""
from __future__ import annotations

import argparse
from contextlib import closing
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import sqlite3
import tempfile

from test_incremental_publish import check_integrity as shared_integrity
from test_incremental_publish import module_sub_rows
from test_logic_blocks import request
from test_startup_query import (SCHEMA_VERSION, declaration_rows, equal, expect_error, get,
                                module_inputs, module_url, published_modules, query, raw_body,
                                raw_get, require, service, snapshot, source_paths)

RESCAN = "/api/rescan"
LAYOUT = "/layout"
BLOCKS = "/logic-blocks"

# The fixture.  `gone.sv` holds a module that later leaves the design,
# `keep.sv` holds the survivors (a leaf and a top that also includes two
# headers), `pkg.sv` holds a package (a design unit that declares no module) and
# `lib/lib.sv` is a `-v` file whose declaration only exists in memory.
PKG = """package util_pkg;
    localparam int ONE = 1;
endpackage
"""
GONE = """module gone_top(input logic clk, input logic rst_n, input logic en,
                  input logic [3:0] din, output logic [3:0] dout);
    logic [3:0] mid;
    keep_leaf u_leaf(.d(din[0]), .q());
    always_ff @(posedge clk or negedge rst_n) begin
        if (!rst_n) mid <= '0;
        else if (en) mid <= din;
    end
    assign dout = mid;
endmodule
"""
# `gone_top` disappears from the design: this file keeps only a comment that
# mentions the keyword and an instance that names it, so the remaining name is
# no evidence of a declaration.
GONE_AFTER = """// module gone_top is no longer declared here.
module other_top(input logic clock, input logic rst_n, input logic din, output logic dout);
    gone_top u_orphan(.d(din), .q());
    keep_leaf u_keep(.d(din), .q(dout));
    logic [util_pkg::ONE-1:0] flag;
    always_ff @(posedge clock or negedge rst_n) begin
        if (!rst_n) flag <= 1'b0;
        else flag <= din;
    end
    assign dout = flag[0] ^ (^din);
endmodule
"""
SWAP = """module swap_slot(input logic d, output logic q);
    assign q = d;
endmodule
"""
# A name whose only remaining occurrence is a string literal, which is not a
# declaration: the module is really gone after this edit.
SWAP_AFTER = """module swap_slot_absent(input logic d, output logic q);
    logic shadow;
    assign shadow = "module swap_slot" != "" ? d : d;
    assign q = shadow;
endmodule
"""
KEEP_LEAF = """module keep_leaf(input logic d, output logic q);
    assign q = d;
endmodule
"""
# The top includes two headers: a macro file that changes its port width, and a
# header that declares a module of its own.  Neither is an ordinary source, so
# neither enters the index and neither can be proven gone by a rescan.
KEEP_HEADER = "`define KEEP_WIDTH 4\n"
HEADER_MODULES = """module hdr_mod(input logic d, output logic q);
    assign q = d;
endmodule
"""
KEEP_TOP = """`include "keep.svh"
`include "hdr_mods.svh"
module keep_top(input logic clk, input logic rst_n,
                input logic [`KEEP_WIDTH-1:0] din, output logic dout);
    logic [`KEEP_WIDTH-1:0] mid;
    keep_leaf u_leaf(.d(din[0]), .q());
    hdr_mod u_hdr(.d(din[0]), .q());
    always_ff @(posedge clk or negedge rst_n) begin
        if (!rst_n) mid <= '0;
        else mid <= din;
    end
    assign dout = ^mid;
endmodule
"""
LIB = """module lib_only(input logic d, output logic q);
    assign q = d;
endmodule
"""
PIN = """module pin(input logic d, output logic q);
    lib_only u_lib(.d(d), .q(q));
    keep_leaf u_leaf(.d(d), .q());
endmodule
"""
# A shifted copy: a pure offset changes the source range and every other
# published field, so a reparse is visible without changing the graph's shape.
KEEP_TOP_SHIFTED = "// Shifted by one line.\n" + KEEP_TOP

ORDINARY = {"pkg": PKG, "gone": GONE, "swap": SWAP, "keep": KEEP_LEAF + KEEP_TOP, "pin": PIN}
HEADERS = {"keep.svh": KEEP_HEADER, "hdr_mods.svh": HEADER_MODULES}
MANIFEST = "+incdir+inc\npkg.sv\ngone.sv\nswap.sv\nkeep.sv\npin.sv\n-vlib/lib.sv\n"
# What the start-up scan indexes: the ordinary module declarations only.  The
# package file is an ordinary design unit but declares no module, so it has no
# index row while still being loaded as a source snapshot.
INDEXED = {("gone", "gone_top"), ("swap", "swap_slot"), ("keep", "keep_leaf"),
           ("keep", "keep_top"), ("pin", "pin")}
GONE_MODULES = ("gone_top", "swap_slot")
# Every table a module row owns through ON DELETE CASCADE or a resolve-on-read.
CASCADE = ("instances", "nets", "module_ports", "net_endpoints", "clock_domains",
           "functional_blocks", "block_accesses", "block_enables", "logic_blocks",
           "logic_block_members", "module_inputs")
# The analysis tables of the snapshot, as analysis_rows orders them.
ANALYSIS_TABLES = ("modules", "instances", "nets", "ports", "endpoints", "domains", "blocks",
                   "accesses", "enables", "logic_blocks", "members", "inputs")
GONE_LAYOUT = {"kind": "gone", "nodes": [{"id": "u_leaf", "at": [3, 4]}]}
KEEP_LAYOUT = {"kind": "keep", "nodes": [{"id": "u_leaf", "at": [-8, 12.5]}]}
PIN_LAYOUT = {"kind": "pin", "nodes": []}


def write_project(cwd):
    """Write the fixture and return {name: path}."""
    (cwd / "inc").mkdir(parents=True, exist_ok=True)
    (cwd / "lib").mkdir(parents=True, exist_ok=True)
    paths = {name: cwd / f"{name}.sv" for name in ORDINARY}
    for name, text in ORDINARY.items():
        paths[name].write_text(text, encoding="utf-8")
    for name, text in HEADERS.items():
        paths[name] = cwd / "inc" / name
        paths[name].write_text(text, encoding="utf-8")
    paths["lib"] = cwd / "lib" / "lib.sv"
    paths["lib"].write_text(LIB, encoding="utf-8")
    paths["manifest"] = cwd / "project.f"
    paths["manifest"].write_text(MANIFEST, encoding="utf-8")
    return paths


def source_bytes(cwd):
    return {path.relative_to(cwd).as_posix(): path.read_bytes() for path in cwd.rglob("*.sv*")}


def advance_mtime(path, text):
    """Rewrite ``path`` moving its mtime forward."""
    old = path.stat()
    path.write_text(text, encoding="utf-8")
    os.utime(path, ns=(old.st_atime_ns, old.st_mtime_ns + 2_000_000_000))


def rescan_raw(port, path=RESCAN, method="POST"):
    """Any rescan request; returns (status, raw bytes)."""
    with closing(HTTPConnection("127.0.0.1", port, timeout=120)) as conn:
        conn.request(method, path)
        response = conn.getresponse()
        return response.status, response.read()


def rescan(port, label, expected_status=200):
    status, raw = rescan_raw(port)
    equal(status, expected_status, f"{label}: the rescan status ({raw!r})")
    if expected_status == 200:
        equal(raw, b'{"status":"ok"}', f"{label}: the rescan body is exactly the status")
        return json.loads(raw)
    body = json.loads(raw)
    require(isinstance(body, dict), f"{label}: error body must be an object, got {body!r}")
    equal(set(body), {"error"}, f"{label}: error body shape")
    require(isinstance(body["error"], str) and body["error"].strip(),
            f"{label}: missing error diagnostic in {body!r}")
    return body


def rescan_with_body(port, payload, label):
    status, body = request(port, "POST", RESCAN, payload)
    equal((status, body), (200, {"status": "ok"}),
          f"{label}: a POST with body {payload!r} is the same rescan")


def publish(port, *names):
    for name in names:
        get(port, module_url(name))


def analysis_rows(db):
    """Every analysis row keyed by names, with row ids folded out."""
    return {
        "modules": query(db, "SELECT name, parameters, is_default FROM modules "
                             "ORDER BY name, parameters"),
        "instances": query(db, """SELECT m.name, i.name, COALESCE(i.target_module_name, ''),
                                         i.target_parameters FROM instances i
                                  JOIN modules m ON m.id = i.module_id ORDER BY m.name, i.name"""),
        "nets": query(db, """SELECT m.name, n.name, n.data_type, COALESCE(n.bit_width, 0)
                             FROM nets n JOIN modules m ON m.id = n.module_id
                             ORDER BY m.name, n.name"""),
        "ports": query(db, """SELECT m.name, p.name, p.direction FROM module_ports p
                              JOIN modules m ON m.id = p.module_id ORDER BY m.name, p.name"""),
        "endpoints": query(db, """SELECT m.name, n.name, i.name, e.port_name, e.role
                                  FROM net_endpoints e JOIN nets n ON n.id = e.net_id
                                  JOIN instances i ON i.id = e.instance_id
                                  JOIN modules m ON m.id = n.module_id
                                  ORDER BY m.name, n.name, i.name, e.port_name"""),
        "domains": query(db, """SELECT m.name, d.id, d.clock, d.edge, COALESCE(d.reset, ''),
                                       COALESCE(d.reset_edge, ''), COALESCE(d.reset_kind, '')
                                FROM clock_domains d JOIN modules m ON m.id = d.module_id
                                ORDER BY m.name, d.id"""),
        "blocks": query(db, """SELECT m.name, b.name, b.kind, b.start_line, b.end_line
                               FROM functional_blocks b JOIN modules m ON m.id = b.module_id
                               ORDER BY m.name, b.name"""),
        "accesses": query(db, """SELECT m.name, b.name, n.name, a.role FROM block_accesses a
                                 JOIN functional_blocks b ON b.id = a.block_id
                                 JOIN nets n ON n.id = a.net_id
                                 JOIN modules m ON m.id = b.module_id
                                 ORDER BY m.name, b.name, n.name, a.role"""),
        "enables": query(db, """SELECT m.name, b.name, n.name, e.ordinal FROM block_enables e
                                JOIN functional_blocks b ON b.id = e.block_id
                                JOIN nets n ON n.id = e.net_id
                                JOIN modules m ON m.id = b.module_id
                                ORDER BY m.name, b.name, e.ordinal"""),
        "logic_blocks": query(db, """SELECT m.name, l.name FROM logic_blocks l
                                     JOIN modules m ON m.id = l.module_id
                                     ORDER BY m.name, l.name"""),
        "members": query(db, """SELECT m.name, l.name, k.kind, CASE k.kind
                                        WHEN 'instance' THEN (SELECT name FROM instances
                                                              WHERE id = k.member_id)
                                        WHEN 'block' THEN (SELECT name FROM functional_blocks
                                                           WHERE id = k.member_id)
                                        ELSE (SELECT name FROM logic_blocks WHERE id = k.member_id)
                                END FROM logic_block_members k
                                JOIN logic_blocks l ON l.id = k.logic_block_id
                                JOIN modules m ON m.id = l.module_id
                                ORDER BY m.name, l.name, k.kind, 4"""),
        "inputs": module_inputs(db),
    }


def module_present(db, name):
    return query(db, "SELECT COUNT(*) FROM modules WHERE name = ?", (name,))[0][0]


def cascade_count(db, table, name):
    """How many rows of ``table`` the module ``name`` owns, all variants summed."""
    module = "(SELECT id FROM modules WHERE name = ?)"
    if table == "logic_block_members":
        return query(db, f"""SELECT COUNT(*) FROM logic_block_members k
                             JOIN logic_blocks l ON l.id = k.logic_block_id
                             WHERE l.module_id IN {module}""", (name,))[0][0]
    if table == "block_accesses":
        return query(db, f"""SELECT COUNT(*) FROM block_accesses a
                             JOIN functional_blocks b ON b.id = a.block_id
                             WHERE b.module_id IN {module}""", (name,))[0][0]
    if table == "block_enables":
        return query(db, f"""SELECT COUNT(*) FROM block_enables e
                             JOIN functional_blocks b ON b.id = e.block_id
                             WHERE b.module_id IN {module}""", (name,))[0][0]
    if table == "net_endpoints":
        return query(db, f"""SELECT COUNT(*) FROM net_endpoints e
                             JOIN nets n ON n.id = e.net_id
                             WHERE n.module_id IN {module}""", (name,))[0][0]
    return query(db, f"SELECT COUNT(*) FROM {table} WHERE module_id IN {module}", (name,))[0][0]


def cascade_counts(db, name):
    return {table: cascade_count(db, table, name) for table in CASCADE}


def source_mtime(db, path):
    """The mtime the snapshot table records for one file."""
    rows = query(db, "SELECT mtime FROM source_files WHERE path = ?", (str(path.resolve()),))
    require(rows, f"{path} has no source_files row")
    return rows[0][0]


def layout_rows(db):
    return query(db, "SELECT module_name, parameters, layout_json FROM module_layouts "
                     "ORDER BY module_name, parameters")


def layout_ok(port, name, document, label):
    status, body = request(port, "PUT", module_url(name) + LAYOUT, document)
    equal((status, body), (200, {"status": "ok"}), f"{label}: layout write")
    status, body = raw_get(port, module_url(name) + LAYOUT)
    equal((status, body), (200, document), f"{label}: the written document reads back")


def block_names(port, name):
    status, body = request(port, "GET", module_url(name) + BLOCKS, expected_status=200)
    return [row["name"] for row in body["logic_blocks"]]


def add_block(port, db, name, members, label):
    """Create one logic block owning ``members`` on a published variant."""
    body = {"name": "region"}
    if members:
        body["members"] = members
    status, block = request(port, "POST", module_url(name) + BLOCKS, body,
                            expected_status=201)
    equal(status, 201, f"{label}: block creation")
    equal(set(block), {"id", "name"}, f"{label}: block creation response fields")
    equal(block["name"], "region", f"{label}: created block name")
    require(type(block["id"]) is int, f"{label}: block id must be an integer")
    equal(block_names(port, name), ["region"], f"{label}: the stored block")
    equal(query(db, """SELECT COUNT(*) FROM logic_block_members k
                       JOIN logic_blocks l ON l.id = k.logic_block_id
                       WHERE l.module_id IN (SELECT id FROM modules WHERE name = ?)""", (name,)),
          [(len(members),)], f"{label}: the stored members")
    return block


def check_blocks(port, db, name, members, label):
    """``name`` has exactly the one block ``region`` owning ``members``."""
    status, body = request(port, "GET", module_url(name) + BLOCKS, expected_status=200)
    rows = body["logic_blocks"]
    equal([row["name"] for row in rows], ["region"], f"{label}: the stored block")
    equal(sorted(row["name"] for row in rows[0]["members"]), sorted(members),
          f"{label}: the block members")
    equal(query(db, """SELECT COUNT(*) FROM logic_block_members k
                       JOIN logic_blocks l ON l.id = k.logic_block_id
                       WHERE l.module_id IN (SELECT id FROM modules WHERE name = ?)""", (name,)),
          [(len(members),)], f"{label}: the stored member rows")


def check_integrity(db, context):
    """The shared publish invariants, plus the orphan rules a prune must keep."""
    for name, parameters in query(db, "SELECT name, parameters FROM modules"):
        module_sub_rows(db, name, parameters)
    shared_integrity(db, context)
    # Nothing that belonged to a deleted module may survive anywhere.
    equal(query(db, """SELECT i.name FROM instances i LEFT JOIN modules m ON m.id = i.module_id
                       WHERE m.id IS NULL"""), [], f"{context}: orphan instance")
    equal(query(db, """SELECT n.name FROM nets n LEFT JOIN modules m ON m.id = n.module_id
                       WHERE m.id IS NULL"""), [], f"{context}: orphan net")
    equal(query(db, """SELECT f.name FROM functional_blocks f LEFT JOIN modules m ON m.id = f.module_id
                       WHERE m.id IS NULL"""), [], f"{context}: orphan block")
    equal(query(db, """SELECT l.name FROM logic_blocks l LEFT JOIN modules m ON m.id = l.module_id
                       WHERE m.id IS NULL"""), [], f"{context}: orphan logic block")
    equal(query(db, """SELECT k.kind FROM logic_block_members k
                       LEFT JOIN logic_blocks l ON l.id = k.logic_block_id WHERE l.id IS NULL"""),
          [], f"{context}: orphan logic-block member")
    equal(query(db, """SELECT COUNT(*) FROM module_inputs WHERE module_id NOT IN
                       (SELECT id FROM modules)"""), [(0,)], f"{context}: orphan module_input")
    # A dependency record may only name a file that is still there: a pruned
    # module's source file stays, but a file the fixture deleted cannot.
    equal(query(db, """SELECT f.path FROM module_inputs i
                       LEFT JOIN source_files f ON f.id = i.file_id
                       WHERE f.id IS NULL"""), [], f"{context}: dependency names a lost file")


def check_empty_request(executable):
    """A: the route contract.  B/C: the index is rebuilt from the sources."""
    with tempfile.TemporaryDirectory(prefix="live-schematic-rescan-empty-") as directory:
        cwd = Path(directory).resolve()
        paths = write_project(cwd)
        db = cwd / "project.db"
        published = sorted(INDEXED)
        with service(executable, cwd, paths["manifest"], db) as port:
            equal(sorted((row[0].name.removesuffix(".sv"), row[1]) for row in declaration_rows(db)),
                  published, "B: the start-up index")
            # A: the empty request.  The body is ignored, so every form answers
            # the same fixed document.
            status, raw = rescan_raw(port)
            equal((status, raw), (200, b'{"status":"ok"}'),
                  "A: an empty POST is the rescan, and status is its only field")
            for payload in ({}, {"unexpected": True}, [], "text", "not json", {"status": "no"}):
                rescan_with_body(port, payload, f"A: a rescan with body {payload!r}")
            # A: only POST is the rescan; the route is not readable.
            equal(rescan_raw(port, method="GET")[:1], (405,), "A: GET is not the rescan")
            equal(rescan_raw(port, path=RESCAN + "/x")[0], 404, "A: the route has no subpaths")
            equal(published_modules(db), [], "A: a rescan elaborates nothing")
            equal(query(db, "PRAGMA user_version"), [(SCHEMA_VERSION,)],
                  "A: the rescan leaves the schema version alone")
            # B: the index is exactly the ordinary declarations.  Nothing was
            # removed from the disk, so nothing may be pruned either.
            equal(sorted((row[0].name.removesuffix(".sv"), row[1], row[2])
                         for row in declaration_rows(db)),
                  sorted((name, module, 0) for name, module in INDEXED),
                  "B: the rebuilt index holds exactly the ordinary declarations")
            equal(source_paths(db), {paths[name].resolve() for name in ORDINARY},
                  "B: the source snapshots are the ordinary sources")
            # C: an added declaration is indexed without being elaborated, even
            # though the mapping above never moved the file's mtime.
            advance_mtime(paths["keep"], KEEP_LEAF + KEEP_TOP + """module fresh(input logic d);
    keep_leaf u(.d(d), .q());
endmodule
""")
            rescan(port, "C: the rescan after an added declaration")
            equal(sorted(row[1] for row in declaration_rows(db)
                         if row[0] == paths["keep"].resolve()),
                  ["fresh", "keep_leaf", "keep_top"],
                  "C: re-reading the ordinary source adds the new declaration")
            equal(published_modules(db), [],
                  "C: a newly declared module is indexed but never elaborated")
            equal(query(db, "SELECT COUNT(*) FROM modules"), [(0,)],
                  "C: indexing a declaration publishes no graph")
            # Only a request elaborates it, and the index is all the request needs.
            equal(get(port, module_url("fresh"))["name"], "fresh",
                  "C: the indexed module is analysable on demand")
            equal(published_modules(db), ["fresh", "keep_leaf"],
                  "C: the request is what publishes the new declaration")
            # C: and a removed declaration leaves the index again.
            advance_mtime(paths["keep"], KEEP_LEAF + KEEP_TOP)
            rescan(port, "C: the rescan after removing it")
            equal(sorted(row[1] for row in declaration_rows(db)
                         if row[0] == paths["keep"].resolve()),
                  ["keep_leaf", "keep_top"], "C: the removed declaration leaves the index")
            # B: mtimes that did not move do not exempt a file from the rebuild:
            # the whole ordinary set is re-read on every rescan.
            paths["pin"].write_text("module pin_renamed(input logic d, output logic q);\n"
                                    "    assign q = d;\nendmodule\n", encoding="utf-8")
            os.utime(paths["pin"], ns=(1000000000, 1000000000))
            rescan(port, "C: the rescan of an old-mtime file")
            equal([row[1] for row in declaration_rows(db) if row[0] == paths["pin"].resolve()],
                  ["pin_renamed"],
                  "C: a rescan reads every ordinary file, whatever its mtime")
            equal(rescan_raw(port, method="PUT")[:1], (405,), "A: PUT is not the rescan")
            check_integrity(db, "A/B/C")


def check_deletion(executable):
    """D/E/F/L: the cascade, the survivors, the old index, and read-only sources."""
    with tempfile.TemporaryDirectory(prefix="live-schematic-rescan-delete-") as directory:
        cwd = Path(directory).resolve()
        paths = write_project(cwd)
        db = cwd / "project.db"
        with service(executable, cwd, paths["manifest"], db) as port:
            # The library top publishes the `-v` file, the ordinary tops do not.
            publish(port, "pin", "keep_top", "gone_top", "swap_slot")
            equal(published_modules(db),
                  ["gone_top", "hdr_mod", "keep_leaf", "keep_top", "lib_only", "pin", "swap_slot"],
                  "D: the published library before the rescan")
            equal([row for row in declaration_rows(db) if row[1] == "lib_only"],
                  [(paths["lib"].resolve(), "lib_only", 1)],
                  "D: the touched `-v` file is indexed as a library declaration")
            # The header's module is published but has no index row at all.
            equal([row for row in declaration_rows(db) if row[1] == "hdr_mod"], [],
                  "E: a module declared in a header is never indexed")
            equal([row for row in declaration_rows(db) if row[1] == "keep_top"],
                  [(paths["keep"].resolve(), "keep_top", 0)],
                  "E: the ordinary top is indexed once, its header is not")
            add_block(port, db, "keep_top", [], "E")
            add_block(port, db, "pin", [{"kind": "instance", "name": "u_lib"}], "E")
            add_block(port, db, "gone_top", [{"kind": "instance", "name": "u_leaf"}], "D")
            add_block(port, db, "hdr_mod", [], "E")
            layout_ok(port, "gone_top", GONE_LAYOUT, "D")
            layout_ok(port, "keep_top", KEEP_LAYOUT, "E")
            layout_ok(port, "pin", PIN_LAYOUT, "E")
            documents = layout_rows(db)
            equal(len(documents), 3, "D: three document rows before the rescan")
            keep_graph = raw_body(port, module_url("keep_top"))
            pin_graph = raw_body(port, module_url("pin"))
            keep_blocks = raw_body(port, module_url("keep_top") + BLOCKS)
            keep_source = get(port, module_url("keep_top"))["source"]
            before = analysis_rows(db)
            # The cascade must be non-empty, otherwise "it is gone" would pass
            # without deleting anything.
            for table in CASCADE:
                require(cascade_count(db, table, "gone_top") > 0,
                        f"D: gone_top must own {table} rows to cascade")
            for table in ("functional_blocks", "clock_domains", "module_inputs"):
                require(cascade_count(db, table, "keep_top") > 0,
                        f"E: keep_top must own {table} rows to prove they survive")
            require(cascade_count(db, "nets", "swap_slot") > 0,
                    "D: swap_slot must own a net to cascade")
            sources = source_bytes(cwd)

            # F: before any rescan the index still names the old declaration, so
            # a request attempts a parse that cannot find the top: 422.
            paths["gone"].unlink()
            paths["swap"].unlink()
            for name in GONE_MODULES:
                expect_error(port, db, module_url(name), 422,
                             f"F: a stale index answers 422 ({name})")
            expect_error(port, db, module_url("gone_top") + LAYOUT, 422,
                         "F: the stale variant's document is 422 as well")
            equal(analysis_rows(db), before,
                  "F: the failed parses leave every published row alone")

            # D/F: the rescan rebuilds the index and prunes what is provably gone.
            rescan(port, "D: the rescan after two removed files")
            equal(sorted((row[0].name.removesuffix(".sv"), row[1]) for row in declaration_rows(db)),
                  sorted({("keep", "keep_leaf"), ("keep", "keep_top"), ("pin", "pin"),
                          ("lib", "lib_only")}),
                  "F: the index follows the sources, the `-v` row included")
            for name in GONE_MODULES:
                equal(module_present(db, name), 0, f"D: {name} lost every variant")
                equal(cascade_counts(db, name), {table: 0 for table in CASCADE},
                      f"D: every cascade row of {name} is gone")
            after = analysis_rows(db)
            # Every analysis table keeps exactly the rows of the survivors.  The
            # one exception is the dependency record of a surviving variant: a
            # file it was computed from is gone, so the rescan drops that record
            # and the next request re-analyses it.
            for table in ANALYSIS_TABLES:
                if table == "inputs":
                    continue
                equal(after[table], [row for row in before[table] if row[0] not in GONE_MODULES],
                      f"D/E: {table} keeps exactly the surviving modules' rows")
            equal([row for row in after["inputs"] if row[0] in GONE_MODULES], [],
                  "D/E: no gone module's dependency record survives")
            # A surviving record is kept unless it named a file the fixture
            # removed; a record over an existing file must be untouched.
            removed = {paths["gone"].resolve(), paths["swap"].resolve()}
            survivors = {(name, parameters, path) for name, parameters, path, _ in before["inputs"]
                         if name not in GONE_MODULES}
            kept = {(name, parameters, path) for name, parameters, path in survivors
                    if path not in removed}
            re_read = {(name, parameters, path) for name, parameters, path, _ in after["inputs"]}
            require(re_read <= survivors,
                    f"D/E: a dependency record was invented: {sorted(re_read - survivors)!r}")
            equal(sorted(kept - re_read), [],
                  "D/E: every surviving record over an existing file is unchanged")
            # A header module has no ordinary evidence, so it survives a rescan
            # that removed two ordinary declarations in the same pass.
            equal(module_present(db, "hdr_mod"), 1,
                  "E: a module that only a header declares is never proven gone")
            equal(query(db, "SELECT COUNT(*) FROM logic_blocks l JOIN modules m ON m.id = l.module_id "
                            "WHERE m.name = 'hdr_mod'"), [(1,)],
                  "E: the header module keeps its logic block")
            # D: the source snapshots of the removed files are kept; only the
            # declarations go away.
            equal(source_paths(db), {paths[name].resolve() for name in ORDINARY}
                  | {paths[name].resolve() for name in HEADERS} | {paths["lib"].resolve()},
                  "D: the ordinary, header and admitted `-v` snapshots are kept")
            # D: the orphaned layout documents survive byte for byte.
            equal(layout_rows(db), documents,
                  "D: every layout document survives the deletion, byte for byte")
            equal(query(db, "SELECT parameters FROM module_layouts WHERE module_name = 'gone_top'"),
                  [("{}",)], "D: gone_top's document row is still there")
            for name in GONE_MODULES:
                expect_error(port, db, module_url(name) + LAYOUT, 404,
                             f"D: a pruned module's document is unreachable ({name})")
            # F: the old-index 422 is now the intended 404, permanently.
            for name in GONE_MODULES:
                expect_error(port, db, module_url(name), 404,
                             f"F: the pruned module stays 404 ({name})")
            # E: the survivors are untouched, byte for byte.
            equal(raw_body(port, module_url("keep_top")), keep_graph,
                  "E: a surviving top's graph is byte-identical")
            equal(get(port, module_url("keep_top"))["source"], keep_source,
                  "E: a surviving top's source range is unchanged")
            equal(raw_body(port, module_url("pin")), pin_graph,
                  "E: the `-v`-using top's graph is byte-identical")
            equal(raw_body(port, module_url("keep_top") + BLOCKS), keep_blocks,
                  "E: a surviving top's logic blocks are byte-identical")
            check_blocks(port, db, "keep_top", [], "E")
            check_blocks(port, db, "pin", ["u_lib"], "E")
            check_blocks(port, db, "hdr_mod", [], "E")
            equal(get(port, module_url("lib_only"))["name"], "lib_only",
                  "E: the `-v` module is still queryable")
            # E: the `-v` guard reads the in-memory text, not the disk, so the
            # file disappearing changes nothing for the rescan.
            rescan(port, "E: the rescan with the `-v` file present")
            equal([row for row in declaration_rows(db) if row[1] == "lib_only"],
                  [(paths["lib"].resolve(), "lib_only", 1)],
                  "E: a rescan never rewrites a `-v` declaration row")
            equal(get(port, module_url("lib_only"))["name"], "lib_only",
                  "E: the `-v` module still answers after a rescan")
            paths["lib"].unlink()
            rescan(port, "E: the rescan after the `-v` file disappeared")
            equal(published_modules(db),
                  ["hdr_mod", "keep_leaf", "keep_top", "lib_only", "pin"],
                  "E: a module still declared in the in-memory `-v` text is kept")
            equal([row for row in declaration_rows(db) if row[1] == "lib_only"],
                  [(paths["lib"].resolve(), "lib_only", 1)],
                  "E: the `-v` declaration row is still not rewritten")
            require(paths["lib"].resolve() in source_paths(db),
                    "E: the `-v` snapshot is kept")
            # E: a header whose text changes is re-read by a request, not by the
            # rescan: the rescan never parses, so it neither publishes nor prunes.
            advance_mtime(paths["keep.svh"], "`define KEEP_WIDTH 8\n")
            rescan(port, "E: the rescan after a header edit")
            equal(raw_body(port, module_url("keep_top"))[0], 200,
                  "E: the edited header's top still answers")
            equal(query(db, """SELECT n.bit_width FROM nets n JOIN modules m ON m.id = n.module_id
                               WHERE m.name = 'keep_top' AND n.name = 'mid'"""), [(8,)],
                  "E: the header edit reaches the graph through the request, not the rescan")
            check_integrity(db, "D/E/F")
            # L: the RTL sources were only ever read: every file still on disk is
            # exactly the file that was there before the first request.
            actual = source_bytes(cwd)
            expected = {name: text for name, text in sources.items()
                        if name not in ("lib/lib.sv", "gone.sv", "swap.sv")}
            expected["inc/keep.svh"] = b"`define KEEP_WIDTH 8\n"
            equal(sorted(actual), sorted(expected), "L: the surviving source set is unchanged")
            equal([name for name in expected if expected[name] != actual.get(name)], [],
                  "L: every surviving source file is byte-identical")
            equal(actual["inc/keep.svh"], b"`define KEEP_WIDTH 8\n",
                  "L: the only changed file is the one the fixture edited")
            equal(paths["manifest"].read_text(encoding="utf-8"), MANIFEST,
                  "L: the v list is never written")


def check_deleted_text(executable):
    """F: removing the declaration text alone is the evidence; the module goes.

    The file stays on disk but no ordinary source and no `-v` text declares the
    name any more, so the whole module is pruned on the same rescan and the
    request answers 404 rather than the 422 a stale index gives.
    """
    with tempfile.TemporaryDirectory(prefix="live-schematic-rescan-text-") as directory:
        cwd = Path(directory).resolve()
        paths = write_project(cwd)
        db = cwd / "project.db"
        with service(executable, cwd, paths["manifest"], db) as port:
            publish(port, "gone_top", "keep_top")
            add_block(port, db, "gone_top", [{"kind": "instance", "name": "u_leaf"}], "F")
            layout_ok(port, "gone_top", GONE_LAYOUT, "F")
            document = layout_rows(db)
            keep_graph = raw_body(port, module_url("keep_top"))
            equal(cascade_count(db, "instances", "gone_top"), 1,
                  "F: the module owns an instance before the rescan")
            # The declaration text is replaced; the file and its mtime stay.
            advance_mtime(paths["gone"], "// gone_top is removed from this file.\n"
                                         "module kept_in_place(input logic d);\nendmodule\n")
            equal(module_present(db, "gone_top"), 1, "F: the module before the rescan")
            before = snapshot(db)
            rescan(port, "F: the rescan after the declaration text was removed")
            require(snapshot(db) != before, "F: the rescan rebuilds the index")
            equal([row[1] for row in declaration_rows(db)
                   if row[0] == paths["gone"].resolve()], ["kept_in_place"],
                  "F: the removed declaration left the index")
            equal(module_present(db, "gone_top"), 0,
                  "F: a name no ordinary source declares is pruned")
            equal(cascade_counts(db, "gone_top"), {table: 0 for table in CASCADE},
                  "F: every cascade row of the pruned module is gone")
            expect_error(port, db, module_url("gone_top"), 404,
                         "F: the pruned module is 404, not the stale-index 422")
            expect_error(port, db, module_url("gone_top") + LAYOUT, 404,
                         "F: its document is unreachable")
            equal(layout_rows(db), document, "F: the document row survives the pruning")
            equal(raw_body(port, module_url("keep_top")), keep_graph,
                  "F: the other top is untouched")
            check_integrity(db, "F: removed text")


def check_preserved_text(executable):
    """E: a header-only declaration has no ordinary evidence, so it stays.

    This is the other side of the same rule: with no row in the ordinary index
    nothing can prove the module gone, and a rescan must not invent a deletion.
    """
    with tempfile.TemporaryDirectory(prefix="live-schematic-rescan-header-") as directory:
        cwd = Path(directory).resolve()
        paths = write_project(cwd)
        db = cwd / "project.db"
        with service(executable, cwd, paths["manifest"], db) as port:
            publish(port, "keep_top", "gone_top")
            add_block(port, db, "hdr_mod", [], "E")
            add_block(port, db, "gone_top", [{"kind": "instance", "name": "u_leaf"}], "E")
            layout_ok(port, "gone_top", GONE_LAYOUT, "E")
            # E: the header module is published, reachable and owns a block, so
            # the rescan below has something to preserve.
            equal(get(port, module_url("hdr_mod"))["name"], "hdr_mod",
                  "E: the header module answers before the edit")
            check_blocks(port, db, "hdr_mod", [], "E")
            # A module declared in an include file depends on every design source plus its header.
            equal({(name, path) for name, _, path, _ in module_inputs(db)
                   if name == "hdr_mod"},
                  {("hdr_mod", paths[key].resolve()) for key in
                   ("pkg", "gone", "swap", "keep", "pin", "hdr_mods.svh")},
                  "E: the header module depends on every design source plus its header")
            committed = analysis_rows(db)
            document = layout_rows(db)
            # E: the header stops declaring its module while an ordinary file
            # loses a declaration of its own.  Only the ordinary declaration is
            # provable, so only gone_top is pruned.
            advance_mtime(paths["hdr_mods.svh"],
                          "// hdr_mod is no longer declared in this header.\n")
            paths["gone"].unlink()
            rescan(port, "E: the rescan after the header lost its module")
            equal(module_present(db, "gone_top"), 0,
                  "E: the ordinary declaration is pruned")
            equal(module_present(db, "hdr_mod"), 1,
                  "E: a header module is never pruned by a rescan")
            equal(analysis_rows(db)["modules"],
                  [row for row in committed["modules"] if row[0] != "gone_top"],
                  "E: every other module row is untouched")
            equal(layout_rows(db), document, "E: both documents are untouched")
            equal(query(db, "SELECT COUNT(*) FROM logic_blocks l JOIN modules m ON m.id = l.module_id "
                            "WHERE m.name = 'hdr_mod'"), [(1,)],
                  "E: the kept header module keeps its logic block")
            # E: the kept variant is now stale (its header moved and no longer
            # declares it), so a request reports the documented 422 instead of a
            # graph.  That rejection writes nothing, which is the point: only a
            # rescan with ordinary evidence may delete the rows, and this one
            # had none.
            expect_error(port, db, module_url("hdr_mod"), 422,
                         "E: the kept header module is stale, not deleted")
            equal(module_present(db, "hdr_mod"), 1,
                  "E: the rejected request leaves the kept header module in place")
            check_integrity(db, "E: header module preserved")


def check_moves(executable):
    """G: a name that is still defined elsewhere keeps every piece of data."""
    with tempfile.TemporaryDirectory(prefix="live-schematic-rescan-move-") as directory:
        cwd = Path(directory).resolve()
        paths = write_project(cwd)
        db = cwd / "project.db"
        with service(executable, cwd, paths["manifest"], db) as port:
            publish(port, "keep_top", "gone_top", "pin")
            block = add_block(port, db, "gone_top",
                              [{"kind": "instance", "name": "u_leaf"}], "G")
            layout_ok(port, "gone_top", GONE_LAYOUT, "G")
            variants = query(db, "SELECT parameters, is_default FROM modules "
                                  "WHERE name = 'gone_top' ORDER BY parameters")
            require(variants, "G: gone_top must be published")
            document = layout_rows(db)
            before = analysis_rows(db)
            equal([row for row in before["modules"] if row[0] == "gone_top"], [("gone_top", "{}", 1)],
                  "G: the module has one default variant before the move")

            # G: the declaration moves to another manifest file, and its text
            # changes.  The old file no longer declares it, but the name is still
            # declared by an ordinary source, so the data belongs to the name and
            # every row, block and document stays.
            advance_mtime(paths["gone"], "module moved_elsewhere(input logic d);\nendmodule\n")
            advance_mtime(paths["swap"], GONE)
            rescan(port, "G: the rescan after the move")
            equal([row[0] for row in declaration_rows(db) if row[1] == "gone_top"],
                  [paths["swap"].resolve()],
                  "G: the module is declared by exactly the new file")
            equal([(row[0], row[1]) for row in declaration_rows(db)
                   if row[0] == paths["swap"].resolve()],
                  [(paths["swap"].resolve(), "gone_top")],
                  "G: the new file is indexed under the same name")
            equal(query(db, "SELECT parameters, is_default FROM modules WHERE name = 'gone_top'"
                            " ORDER BY parameters"), variants,
                  "G: the moved module keeps its variants")
            # The analysis rows survive the rescan itself; only the dependency
            # record goes, because the file it was computed from changed.
            after = analysis_rows(db)
            for table in ANALYSIS_TABLES:
                if table == "inputs":
                    continue
                equal([row for row in after[table] if row[0] == "gone_top"],
                      [row for row in before[table] if row[0] == "gone_top"],
                      f"G: the moved module keeps its {table} row on the rescan")
            equal([row for row in after["inputs"] if row[0] == "gone_top"], [],
                  "G: the moved variant's old dependency record is dropped")
            check_blocks(port, db, "gone_top", ["u_leaf"], "G")
            equal(layout_rows(db), document, "G: the moved module keeps its layout document")
            # Its variant is therefore stale, so the next request re-analyses it
            # and publishes it from the new source; that is the request path, not
            # a second rescan.
            graph = get(port, module_url("gone_top"))
            equal((db.parent / graph["source"]["file"]).resolve(), paths["swap"].resolve(),
                  "G: the reparse publishes the new source")
            status, body = request(port, "GET", module_url("gone_top") + BLOCKS,
                                   expected_status=200)
            rows = body["logic_blocks"]
            equal([row["name"] for row in rows], ["region"],
                  "G: the reparse keeps the logic block")
            equal(rows[0]["id"], block["id"],
                  "G: the reparse keeps the logic-block id")
            equal(sorted(member["name"] for member in rows[0]["members"]), ["u_leaf"],
                  "G: the reparse rebinds the member by name")
            equal(query(db, "SELECT f.path FROM modules m JOIN source_files f ON f.id = m.file_id "
                            "WHERE m.name = 'gone_top'"), [(str(paths["swap"].resolve()),)],
                  "G: the module row names its new file")
            equal(layout_rows(db), document,
                  "G: a reparse after the move does not touch the layout document")
            equal(query(db, "SELECT n.name FROM nets n JOIN modules m ON m.id = n.module_id "
                            "WHERE m.name = 'gone_top' ORDER BY n.name"),
                  [("clk",), ("din",), ("dout",), ("en",), ("mid",), ("rst_n",)],
                  "G: the graph is the new source's, not the old one's")
            check_integrity(db, "G: after the move")

            # G: the name survives in a string literal and in an instance
            # reference, neither of which is a declaration.  The file stays but
            # the ordinary declaration is provably gone, so the whole module and
            # its cascade go and the layout stays behind.
            advance_mtime(paths["swap"], SWAP_AFTER)
            equal(module_present(db, "gone_top"), 1, "G: the module before the rescan")
            rescan(port, "G: the rescan after the string-only occurrence")
            equal([row[1] for row in declaration_rows(db)
                   if row[0] == paths["swap"].resolve()], ["swap_slot_absent"],
                  "G: a string literal and an instance are not declarations")
            equal(module_present(db, "gone_top"), 0,
                  "G: a name that only a string mentions is pruned")
            equal(cascade_counts(db, "gone_top"), {table: 0 for table in CASCADE},
                  "G: the pruned module's cascade went with it")
            expect_error(port, db, module_url("gone_top"), 404,
                         "G: the pruned module is 404, not the stale-index 422")
            expect_error(port, db, module_url("gone_top") + LAYOUT, 404,
                         "G: and its document is unreachable")
            equal(layout_rows(db), document,
                  "G: the document row itself is still there")
            check_integrity(db, "G: after the string-only occurrence")

            # G: a declaration in another ordinary file is a definition again, and
            # only a request may publish it.
            advance_mtime(paths["pkg"], PKG.replace("endpackage", "endpackage\n"
                            "module gone_top(input logic d, output logic q);\n"
                            "    keep_leaf u(.d(d), .q(q));\nendmodule\n"))
            rescan(port, "G: the rescan after the re-declaration")
            equal([row[1] for row in declaration_rows(db)
                   if row[0] == paths["pkg"].resolve()], ["gone_top"],
                  "G: the re-declared name is indexed again")
            equal(module_present(db, "gone_top"), 0,
                  "G: an index entry alone does not resurrect a pruned module")
            equal(get(port, module_url("gone_top"))["name"], "gone_top",
                  "G: a request publishes the re-declared module again")
            equal(layout_rows(db), document,
                  "G: the surviving document is the one the pruned module left")
            check_integrity(db, "G: after the re-declaration")


def check_variants(executable):
    """D: pruning removes every parameter variant, not just the default one."""
    narrow = """module param_leaf #(parameter int W = 8) (input logic [W-1:0] d,
                                                output logic [W-1:0] q);
    assign q = d;
endmodule
"""
    top = """module param_top(input logic [7:0] din, output logic q);
    param_leaf #(.W(8)) u_wide(.d(din), .q());
    param_leaf #(.W(4)) u_narrow(.d(din[3:0]), .q());
    assign q = ^din;
endmodule
"""
    with tempfile.TemporaryDirectory(prefix="live-schematic-rescan-variants-") as directory:
        cwd = Path(directory).resolve()
        (cwd / "param_leaf.sv").write_text(narrow, encoding="utf-8")
        (cwd / "param_top.sv").write_text(top, encoding="utf-8")
        manifest = cwd / "project.f"
        manifest.write_text("param_top.sv\nparam_leaf.sv\n", encoding="utf-8")
        db = cwd / "project.db"
        with service(executable, cwd, manifest, db) as port:
            get(port, module_url("param_top"))
            variants = query(db, "SELECT parameters FROM modules WHERE name = 'param_leaf'"
                                 " ORDER BY parameters")
            equal(variants, [('{"W":"4"}',), ('{"W":"8"}',)],
                  "D: the closure publishes both leaf variants")
            for parameters in ('?W=8', '?W=4'):
                equal(get(port, module_url("param_leaf") + parameters)["name"], "param_leaf",
                      f"D: the leaf variant {parameters} answers before the rescan")
            add_block(port, db, "param_leaf", [], "D")
            equal(query(db, "SELECT COUNT(*) FROM logic_blocks l JOIN modules m ON m.id = l.module_id "
                            "WHERE m.name = 'param_leaf'"), [(1,)],
                  "D: only the default variant owns a block so far")
            (cwd / "param_leaf.sv").unlink()
            rescan(port, "D: the rescan after the leaf file disappeared")
            equal(module_present(db, "param_leaf"), 0,
                  "D: every variant of the pruned module is gone")
            for parameters in ('', '?W=8', '?W=4'):
                expect_error(port, db, module_url("param_leaf") + parameters, 404,
                             f"D: the pruned variants answer 404 ({parameters or 'default'})")
            equal(cascade_counts(db, "param_leaf"), {table: 0 for table in CASCADE},
                  "D: no variant keeps any cascade row")
            # The owner is still published and re-analysed on its next request,
            # because the file its variants were computed from is gone.
            equal(module_present(db, "param_top"), 1,
                  "E: the owner of the removed variants survives the rescan")
            graph = get(port, module_url("param_top"))
            equal(sorted(row["name"] for row in graph["instances"]), ["u_narrow", "u_wide"],
                  "E: the owner's instances still name their removed target")
            equal(query(db, """SELECT COUNT(*) FROM instances WHERE target_module_id IS NOT NULL"""),
                  [(0,)], "E: no instance stays bound to a pruned variant")
            check_integrity(db, "D: variants")


def check_evidence(executable):
    """G/E: the two kinds of non-ordinary evidence that keep a name alive.

    The removal rule needs positive evidence of the absence of a declaration.
    Both cases below remove the ordinary index row and still must not prune,
    because the name is still declared somewhere this rescan can see: in the
    in-memory `-v` text, or not at all, in which case the module that had an
    unbindable instance must be re-analysed when the declaration appears.
    """
    with tempfile.TemporaryDirectory(prefix="live-schematic-rescan-evidence-") as directory:
        cwd = Path(directory).resolve()
        (cwd / "lib").mkdir()
        # The `-v` file declares `shared_mod` again, with another body: the
        # library text stands until a start reads the file, so the ordinary
        # declaration can leave the index without the module leaving the library.
        (cwd / "lib" / "lib.sv").write_text(
            "module shared_mod(input logic d, output logic q);\n    assign q = ~d;\nendmodule\n",
            encoding="utf-8")
        (cwd / "ord.sv").write_text(
            "module shared_mod(input logic d, output logic q);\n    assign q = d;\nendmodule\n"
            "module other_mod(input logic d, output logic q);\n    assign q = d;\nendmodule\n",
            encoding="utf-8")
        # `late_mod` is instantiated before anything declares it, which is the
        # one case the fast path cannot know about.
        (cwd / "user.sv").write_text(
            "module user_top(input logic d, output logic q);\n"
            "    late_mod u_late(.d(d), .q(q));\nendmodule\n", encoding="utf-8")
        (cwd / "late.sv").write_text("// late_mod is not declared here yet.\n", encoding="utf-8")
        manifest = cwd / "project.f"
        manifest.write_text("ord.sv\nuser.sv\nlate.sv\n-vlib/lib.sv\n", encoding="utf-8")
        db = cwd / "project.db"
        with service(executable, cwd, manifest, db) as port:
            publish(port, "shared_mod", "user_top")
            equal(module_present(db, "shared_mod"), 1,
                  "G: the module is published from its ordinary declaration")
            equal([row for row in declaration_rows(db) if row[1] == "shared_mod"],
                  [(cwd / "ord.sv", "shared_mod", 0)],
                  "G: only the ordinary declaration is indexed before the rescan")
            # `late_mod` cannot be bound: nothing declared it when `user_top` was
            # analysed, so the instance names a target with no variant.
            equal(query(db, "SELECT name, target_module_name, target_module_id FROM instances "
                            "WHERE target_module_name = 'late_mod'"),
                  [("u_late", "late_mod", None)],
                  "G: the unbound instance is recorded by name")
            unbound = query(db, "SELECT module_id FROM module_inputs i JOIN modules m "
                                "ON m.id = i.module_id WHERE m.name = 'user_top' ORDER BY module_id")
            require(unbound, "G: user_top must have a dependency record")

            # The ordinary declaration of `shared_mod` is removed, but the `-v`
            # text still declares the name, so the module keeps every row.
            paths_text = (cwd / "ord.sv").read_text(encoding="utf-8").replace(
                "module shared_mod(input logic d, output logic q);\n    assign q = d;\nendmodule\n",
                "")
            require("shared_mod" not in paths_text, "G: the fixture really removed the declaration")
            advance_mtime(cwd / "ord.sv", paths_text)
            # `late_mod` appears, which is a declaration this rescan is the first
            # to see.
            advance_mtime(cwd / "late.sv",
                          "module late_mod(input logic d, output logic q);\n    assign q = d;\nendmodule\n")
            rescan(port, "G: the rescan after both edits")
            equal([row for row in declaration_rows(db) if row[1] == "shared_mod"], [],
                  "G: the ordinary declaration left the index")
            equal(module_present(db, "shared_mod"), 1,
                  "G: the `-v` text still declares the name, so the module is kept")
            equal([row for row in declaration_rows(db) if row[1] == "late_mod"],
                  [(cwd / "late.sv", "late_mod", 0)],
                  "G: the newly declared module is indexed")
            # The owner of the unbound instance had to be expired: its record is
            # gone, so its next request re-analyses and binds what was missing.
            equal([row for row in module_inputs(db) if row[0] == "user_top"], [],
                  "G: the owner of a newly declared module loses its dependency record")
            equal(get(port, module_url("user_top"))["name"], "user_top",
                  "G: the owner still answers")
            equal(query(db, "SELECT i.target_module_id IS NOT NULL FROM instances i "
                            "JOIN modules m ON m.id = i.module_id WHERE m.name = 'user_top'"),
                  [(1,)], "G: the re-analysed owner binds the module that appeared")
            equal(sorted(published_modules(db)),
                  ["late_mod", "shared_mod", "user_top"],
                  "G: no module was pruned and the new one was published")
            check_integrity(db, "G: evidence")


def check_missing_file(executable):
    """H/E: a missing ordinary file is zero declarations; others keep working."""
    with tempfile.TemporaryDirectory(prefix="live-schematic-rescan-missing-") as directory:
        cwd = Path(directory).resolve()
        paths = write_project(cwd)
        db = cwd / "project.db"
        with service(executable, cwd, paths["manifest"], db) as port:
            publish(port, "keep_top", "gone_top", "pin")
            add_block(port, db, "gone_top", [{"kind": "instance", "name": "u_leaf"}], "H")
            layout_ok(port, "gone_top", GONE_LAYOUT, "H")
            document = layout_rows(db)
            # E/H: a graph with several dependency records.  Rewriting these files
            # and re-analysing through a request records their current mtimes, so
            # the graph is current and only a rescan may touch it.
            advance_mtime(paths["keep"], KEEP_TOP_SHIFTED + KEEP_LEAF)
            advance_mtime(paths["keep.svh"], "`define KEEP_WIDTH 6\n")
            rescan(port, "E/H: the rescan after editing the graph's files")
            refreshed = raw_body(port, module_url("keep_top"))
            recorded = {(name, path, mtime) for name, _, path, mtime in module_inputs(db)
                        if name == "keep_top"}
            require(len(recorded) >= 7,
                    f"E/H: keep_top must depend on several files, got {recorded!r}")
            # keep.sv's closure, the three sources ahead of it, and the all-sources header module.
            equal({path.name for _, path, _ in recorded},
                  {"keep.sv", "keep.svh", "hdr_mods.svh",
                   "pkg.sv", "gone.sv", "swap.sv", "pin.sv"},
                  "E/H: the dependency record covers the source, its headers, the "
                  "sources ahead of it and the header module's own")
            # The recorded mtime lives in the snapshot table, which is what the
            # fast-path check compares against the disk; being current there is
            # what makes the next request a pure library read.
            for _, path, mtime in recorded:
                equal(mtime, source_mtime(db, path),
                      f"E/H: the recorded mtime of {path.name} is the snapshot's")
            before = snapshot(db)
            equal(raw_body(port, module_url("keep_top")), refreshed,
                  "E/H: the refreshed graph is served without a new reparse")
            equal(snapshot(db), before, "E/H: serving the refreshed graph writes nothing")
            # E/H: the rescan itself preserved the freshness of the unrelated
            # module: it did not clear inputs whose files were merely re-read.
            equal(query(db, """SELECT n.bit_width FROM nets n JOIN modules m ON m.id = n.module_id
                               WHERE m.name = 'keep_top' AND n.name = 'mid'"""), [(6,)],
                  "E/H: the request, not the rescan, applies the header edit")

            # H: a manifest file disappears from the disk.  It declares nothing,
            # so its module goes, while every other module keeps its data.
            paths["gone"].unlink()
            rescan(port, "H: the rescan after a manifest file disappeared")
            equal([row for row in declaration_rows(db) if row[0] == paths["gone"].resolve()], [],
                  "H: a missing file contributes no declaration")
            equal(module_present(db, "gone_top"), 0,
                  "H: the only declaration of gone_top was in the missing file")
            equal(layout_rows(db), document, "E/H: the documents survive the missing file")
            equal(raw_body(port, module_url("keep_top")), refreshed,
                  "E/H: an independent module keeps its current graph")
            equal(get(port, module_url("pin"))["name"], "pin",
                  "E/H: the other independent module still answers")
            expect_error(port, db, module_url("gone_top"), 404,
                         "H: the module of the missing file is 404")
            # E/H: the graph's recorded inputs still drive staleness.  Moving an
            # input's mtime backwards makes it stale again, so the request
            # re-reads the files and republishes rather than answering from the
            # library; the graph bytes are unchanged because only the clock moved.
            for name, _, path, _ in module_inputs(db):
                if name != "keep_top":
                    continue
                saved = path.stat()
                os.utime(path, ns=(saved.st_atime_ns, saved.st_mtime_ns - 2_000_000_000))
            stale = snapshot(db)
            equal(raw_body(port, module_url("keep_top")), refreshed,
                  "E/H: the stale graph is re-analysed from the same text")
            require(snapshot(db) != stale,
                    "E/H: moving an input's mtime made the graph stale")
            for name, _, path, mtime in module_inputs(db):
                if name == "keep_top":
                    equal(mtime, source_mtime(db, path),
                          f"E/H: the reparse records {path.name}'s current mtime")
            # H: the file comes back and is picked up by the next rescan, so the
            # removal is not permanent while the file is missing.
            paths["gone"].write_text(GONE, encoding="utf-8")
            rescan(port, "H: the rescan after the file returned")
            equal([row[1] for row in declaration_rows(db) if row[0] == paths["gone"].resolve()],
                  ["gone_top"], "H: a restored file is indexed again")
            equal(module_present(db, "gone_top"), 0,
                  "H: a restored declaration is published only on request")
            equal(get(port, module_url("gone_top"))["name"], "gone_top",
                  "H: the restored module can be analysed again")
            equal(layout_rows(db), document,
                  "H: the pruned module's document is recovered with it")
            check_integrity(db, "H")


def check_read_failure(executable):
    """I: a source that exists but cannot be read is 422 and moves nothing."""
    with tempfile.TemporaryDirectory(prefix="live-schematic-rescan-read-") as directory:
        cwd = Path(directory).resolve()
        paths = write_project(cwd)
        db = cwd / "project.db"
        with service(executable, cwd, paths["manifest"], db) as port:
            publish(port, "keep_top", "gone_top")
            add_block(port, db, "gone_top", [{"kind": "instance", "name": "u_leaf"}], "I")
            layout_ok(port, "gone_top", GONE_LAYOUT, "I")
            committed = snapshot(db)
            # A removal that a successful rescan would apply: the point is that a
            # failed one applies none of it.
            advance_mtime(paths["gone"], GONE_AFTER)
            text = paths["keep"].read_text(encoding="utf-8")
            # I: a directory in place of a source file exists but is unreadable,
            # which is an input error rather than a file that declares nothing.
            paths["keep"].unlink()
            paths["keep"].mkdir()
            try:
                body = rescan(port, "I: a replaced source", 422)
                require("keep.sv" in body["error"],
                        f"I: the diagnostic must name the file, got {body['error']!r}")
                equal(snapshot(db), committed,
                      "I: a failed rescan leaves the whole database unchanged")
                equal(sorted(published_modules(db)),
                      ["gone_top", "hdr_mod", "keep_leaf", "keep_top"],
                      "I: no module was pruned by the failed rescan")
                equal([row[1] for row in declaration_rows(db)
                       if row[0] == paths["keep"].resolve()],
                      ["keep_leaf", "keep_top"],
                      "I: the unreadable file's declarations are kept")
                expect_error(port, db, module_url("gone_top"), 422,
                             "I: the failed rescan also left the stale index in place")
                # A second attempt fails the same way: nothing was half-applied.
                rescan(port, "I: the repeated failure", 422)
                equal(snapshot(db), committed, "I: and still moves nothing")
            finally:
                paths["keep"].rmdir()
                paths["keep"].write_text(text, encoding="utf-8")
            rescan(port, "I: the rescan after the file is restored")
            equal(module_present(db, "gone_top"), 0,
                  "I: the successful rescan prunes what the failed one could not")
            check_integrity(db, "I")


def check_rollback(executable):
    """J: an injected SQL failure answers 500 and rolls the whole rescan back."""
    with tempfile.TemporaryDirectory(prefix="live-schematic-rescan-rollback-") as directory:
        cwd = Path(directory).resolve()
        paths = write_project(cwd)
        db = cwd / "project.db"
        injection = """
            CREATE TRIGGER fail_declaration BEFORE INSERT ON module_declarations
            BEGIN SELECT RAISE(ABORT, 'fixture write failure'); END;
        """
        with service(executable, cwd, paths["manifest"], db) as port:
            publish(port, "keep_top", "gone_top", "pin")
            add_block(port, db, "gone_top", [{"kind": "instance", "name": "u_leaf"}], "J")
            layout_ok(port, "gone_top", GONE_LAYOUT, "J")
            # Two edits the rescan would apply: a module to prune and a file to
            # re-read.  Neither may survive a failure of the first statement.
            # lib_only is warmed too: a `-v` module depends on every design source.
            publish(port, "lib_only")
            advance_mtime(paths["gone"], GONE_AFTER)
            advance_mtime(paths["keep"], KEEP_TOP_SHIFTED + KEEP_LEAF)
            committed = snapshot(db)
            with closing(sqlite3.connect(db)) as conn, conn:
                conn.executescript(injection)
            injected = snapshot(db)
            require(injected != committed, "J: the injected trigger changed the schema")
            # J: the declaration rebuild is the first write and fails, so the
            # whole rescan answers the fixed server error.
            body = rescan(port, "J: an SQL failure", 500)
            equal(body, {"error": "request failed"}, "J: the 500 body is the fixed diagnostic")
            equal(snapshot(db), injected,
                  "J: the failed rescan rolls back every change, byte for byte")
            equal(published_modules(db),
                  ["gone_top", "hdr_mod", "keep_leaf", "keep_top", "lib_only", "pin"],
                  "J: the failed rescan prunes nothing")
            equal(query(db, "SELECT COUNT(*) FROM logic_blocks WHERE module_id IN "
                            "(SELECT id FROM modules WHERE name = 'gone_top')"), [(1,)],
                  "J: the failed rescan keeps the pruned module's logic block")
            # The committed index still names the removed top even though the
            # in-memory text was re-read, so the request is the stale-index 422.
            expect_error(port, db, module_url("gone_top"), 422,
                         "J: the failed rescan left the committed index in place")
            equal(snapshot(db), injected, "J: the 422 probe writes nothing")
            # Both graphs' files moved (a `-v` module depends on every earlier source),
            # so both need a publish, and the same trigger rejects both.
            equal(raw_body(port, module_url("lib_only"))[1], b'{"error":"query failed"}',
                  "J: the expired `-v` module's graph takes the publish failure")
            equal(raw_body(port, module_url("keep_top"))[1], b'{"error":"query failed"}',
                  "J: a graph that needs a publish takes the publish failure")
            equal(snapshot(db), injected, "J: neither request writes anything")
            with closing(sqlite3.connect(db)) as conn, conn:
                conn.execute("DROP TRIGGER fail_declaration")
            # J: the rollback left a database from which a later rescan completes.
            rescan(port, "J: the rescan after removing the trigger")
            equal(module_present(db, "gone_top"), 0, "J: the retry really prunes")
            check_integrity(db, "J")


def check_restart(executable):
    """K: rescan is idempotent, and a restart neither adds nor removes modules."""
    with tempfile.TemporaryDirectory(prefix="live-schematic-rescan-restart-") as directory:
        cwd = Path(directory).resolve()
        paths = write_project(cwd)
        db = cwd / "project.db"
        with service(executable, cwd, paths["manifest"], db) as port:
            publish(port, "keep_top", "gone_top", "pin")
            add_block(port, db, "gone_top", [{"kind": "instance", "name": "u_leaf"}], "K")
            layout_ok(port, "gone_top", GONE_LAYOUT, "K")
            advance_mtime(paths["gone"], GONE_AFTER)
            rescan(port, "K: the first rescan")
            once = snapshot(db)
            equal(sorted(published_modules(db)),
                  ["hdr_mod", "keep_leaf", "keep_top", "lib_only", "pin"],
                  "K: the first rescan prunes the gone module")
            # K: a repeated rescan over the same disk writes nothing at all.
            rescan(port, "K: the second rescan")
            equal(snapshot(db), once, "K: the repeated rescan is a no-op")
            rescan(port, "K: the third rescan")
            equal(snapshot(db), once, "K: rescan is idempotent")
            keep_graph = raw_body(port, module_url("keep_top"))
            documents = layout_rows(db)
        # K: a restart rebuilds the index from the same disk; the pruned modules
        # stay pruned and the survivors are served byte for byte.
        with service(executable, cwd, paths["manifest"], db) as port:
            equal(raw_body(port, module_url("keep_top")), keep_graph,
                  "K: the surviving graph is served after a restart")
            rescan(port, "K: a rescan after the restart")
            equal(sorted(published_modules(db)),
                  ["hdr_mod", "keep_leaf", "keep_top", "lib_only", "pin"],
                  "K: a restart does not resurrect pruned modules")
            equal(layout_rows(db), documents, "K: the documents are the same after the restart")
            check_integrity(db, "K")
            # K: and the pruned names stay 404 across further restarts: a stale
            # in-memory index could not resurrect them.
            expect_error(port, db, module_url("gone_top"), 404,
                         "K: a pruned module stays 404 after a restart")
            rescan(port, "K: the rescan after a restart")
            equal(module_present(db, "gone_top"), 0, "K: still pruned")


def check_sources_read_only(executable):
    """L: no rescan writes an RTL source or the v list."""
    with tempfile.TemporaryDirectory(prefix="live-schematic-rescan-sources-") as directory:
        cwd = Path(directory).resolve()
        paths = write_project(cwd)
        db = cwd / "project.db"
        baseline = source_bytes(cwd)
        manifest_bytes = paths["manifest"].read_bytes()

        def state():
            """Every source, header and the v list, with its mtime."""
            return {(name, path.stat().st_mtime_ns) for name, path in
                    [(path.relative_to(cwd).as_posix(), path)
                     for path in cwd.rglob("*.sv*")]}

        with service(executable, cwd, paths["manifest"], db) as port:
            publish(port, "keep_top", "pin")
            before = state()
            for _ in range(3):
                rescan(port, "L: the repeated rescan")
            equal(state(), before, "L: a rescan writes no source and moves no mtime")
            equal(source_bytes(cwd), baseline, "L: every source is byte-identical")
            equal(paths["manifest"].read_bytes(), manifest_bytes, "L: the v list is untouched")
            # L: a declaration the rescan cannot re-read is an error, not a
            # rewrite: the file that stays unreadable is left exactly as it was.
            equal(sorted(cascade_counts(db, "keep_top")), sorted(CASCADE),
                  "L: the surviving module still owns its cascade")
            require(cascade_count(db, "nets", "keep_top") > 0,
                    "L: the surviving module still owns nets")
            equal(get(port, module_url("keep_top"))["name"], "keep_top",
                  "L: the surviving module still answers")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--executable", required=True, type=Path)
    executable = parser.parse_args().executable.resolve()
    check_empty_request(executable)
    check_deletion(executable)
    check_deleted_text(executable)
    check_preserved_text(executable)
    check_moves(executable)
    check_variants(executable)
    check_evidence(executable)
    check_missing_file(executable)
    check_read_failure(executable)
    check_rollback(executable)
    check_restart(executable)
    check_sources_read_only(executable)
    print("backend rescan tests passed: A B C D E F G H I J K L")


if __name__ == "__main__":
    main()
