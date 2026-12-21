#!/usr/bin/env python3
"""Guard the whole-object view of packed structs, and only that view.

Member-level struct support is deferred (STRUCT_TYPES_DESIGN.md), so this node
adds no behaviour: the checks pin what the existing whole-object modelling
already does, and they are written to fail if a later member-level change makes
a struct disappear, changes its width, or splits its accesses.

    A  port and net types and widths of packed structs                check_leaf
    B  member writes and reads stay whole-object accesses             check_top
    C  a struct port carries its type and width across modules        check_leaf
    D  struct types follow the source on an on-demand reparse         check_reparse
    D  a struct type in a header republishes when the header changes    check_header
    E  nested, local and unpacked structs at the whole-object level   check_nested
    F  no member-level view is published                              every check

The fixture follows STRUCT_TYPES_DESIGN.md section 1, whose manual probe this
regression turns into an executable check: `pkg::payload_t` is `{logic [7:0]
data, logic valid}`, so it is 9 bits wide, `in_pkt.data` and `in_pkt.valid` are
one read of `in_pkt`, and `reg_pkt.data` and `reg_pkt.valid` are one write of
`reg_pkt`.
"""
from __future__ import annotations

import argparse
from collections import Counter
import json
import os
from pathlib import Path
import tempfile

from test_startup_query import (check_source, equal, get, module_inputs, module_url, named,
                                query, raw_body, require, service)

GRAPH = "/api/modules/"
# The width every payload_t object must report: 8 data bits plus the valid bit.
PAYLOAD_BITS = 9
# The same struct after the header gains `logic [2:0] meta`: three more bits.
WIDE_BITS = 12
PAYLOAD_TYPE = "sys_pkg::payload_t"

PKG = """package sys_pkg;
    typedef struct packed {
        logic [7:0] data;
        logic       valid;
    } payload_t;
    typedef struct packed {
        logic [1:0] lane;
        payload_t   body;
    } frame_t;
endpackage
"""
# The port is a struct, so both its net and its port row carry the type name and
# the whole width. Every write and read below selects members, and each one is
# published as an access to the whole object.
LEAF = """module leaf (
    input  sys_pkg::payload_t in_pkt,
    output sys_pkg::payload_t out_pkt
);
    sys_pkg::payload_t mid;
    assign out_pkt.data  = mid.data;
    assign out_pkt.valid = mid.valid;
    assign mid = in_pkt;
endmodule
"""
TOP = """module top (
    input  logic [PAYLOAD_BITS-1:0] din,
    output logic [PAYLOAD_BITS-1:0] dout
);
    sys_pkg::payload_t a, b;
    assign a.data  = din[7:0];
    assign a.valid = din[8];
    assign b = a;
    leaf u_leaf(.in_pkt(b), .out_pkt());
    assign dout = {b.valid, b.data};
endmodule
""".replace("PAYLOAD_BITS", str(PAYLOAD_BITS))
# A clocked block writes the members of one struct from the members of another.
# The reset and the clock are control, so neither is a data access.
FLOW = """module flow (
    input  logic clk,
    input  logic rst_n,
    input  sys_pkg::payload_t in_a,
    output sys_pkg::payload_t out_b
);
    sys_pkg::payload_t r;
    always_ff @(posedge clk or negedge rst_n) begin
        if (!rst_n) begin
            r.data  <= '0;
            r.valid <= 1'b0;
        end else begin
            r.data  <= in_a.data;
            r.valid <= in_a.valid;
        end
    end
    assign out_b = r;
endmodule
"""
# A struct defined inside the module, a nested packed struct and an unpacked one.
NESTED = """module nested(input logic [1:0] lane, input logic [7:0] din, output logic [7:0] dout);
    typedef struct packed {
        logic [1:0] lo;
        logic [7:0] hi;
    } pair_t;
    typedef struct packed {
        logic [3:0] a;
        pair_t      b;
    } deep_t;
    typedef struct {
        logic [7:0] head;
        logic [7:0] tail;
    } loose_t;
    sys_pkg::frame_t frame;
    pair_t pair;
    deep_t deep;
    loose_t loose;
    assign frame.lane = lane;
    assign pair = {din[7:4], din[3:0]};
    assign deep.b  = pair;
    assign deep.a  = din[7:4];
    assign loose.head = din;
    assign dout = pair.lo ? din : 8'h00;
endmodule
"""
SOURCES = {"pkg.sv": PKG, "leaf.sv": LEAF, "top.sv": TOP, "flow.sv": FLOW, "nested.sv": NESTED}
MANIFEST = ["pkg.sv", "leaf.sv", "top.sv", "flow.sv", "nested.sv"]


def write_project(cwd, sources=SOURCES):
    for name, text in sources.items():
        (cwd / name).write_text(text, encoding="utf-8")
    manifest = cwd / "project.f"
    manifest.write_text("".join(f"{name}\n" for name in sources), encoding="utf-8")
    return manifest


def nets_of(graph, context):
    return named(graph["nets"], f"{context} nets")


def ports_of(graph, context):
    return named(graph["ports"], f"{context} ports")


def check_net(row, data_type, bit_width, context):
    equal(row["data_type"], data_type, f"{context} data_type")
    equal(row["bit_width"], bit_width, f"{context} bit_width")


def accesses_of(graph, context):
    """{block name: (reads, writes)} of one module graph."""
    result = {}
    for block in graph["blocks"]:
        reads = {row["net"] for row in block["accesses"] if row["role"] == "read"}
        writes = {row["net"] for row in block["accesses"] if row["role"] == "write"}
        result[block["name"]] = (reads, writes)
    return result


def block_at(graph, line, context):
    """The block whose source starts on ``line``."""
    found = [block for block in graph["blocks"] if block["source"]["start_line"] == line]
    equal(len(found), 1, f"{context}: exactly one block starts on line {line}")
    return found[0]


def check_no_member_view(graph, context):
    """F: the response is the whole-object shape; no struct or member is published."""
    equal(set(graph), {"name", "parameters", "source", "ports", "instances", "nets", "blocks",
                       "domains", "logic_blocks", "layout"},
          f"{context}: the graph fields, without a struct member view")
    for row in graph["nets"]:
        equal(set(row), {"name", "data_type", "bit_width", "endpoints", "source"},
              f"{context}: net fields")
        require("members" not in row and "fields" not in row,
                f"{context}: net {row['name']} must not expand into members")
    for row in graph["ports"]:
        equal(set(row), {"name", "direction", "bit_width", "source"},
              f"{context}: port fields")
    for block in graph["blocks"]:
        equal(set(block), {"name", "kind", "source", "domain_id", "enables", "accesses"},
              f"{context}: block fields")
        for access in block["accesses"]:
            equal(set(access), {"net", "role"},
                  f"{context}: an access names a whole net, not a member")
    for instance in graph["instances"]:
        equal(set(instance), {"name", "target", "parameters", "source"},
              f"{context}: instance fields")


def check_leaf(executable):
    """A/C: the struct type and the whole width, on the port and on every net."""
    with tempfile.TemporaryDirectory(prefix="live-schematic-struct-leaf-") as directory:
        cwd = Path(directory).resolve()
        manifest = write_project(cwd)
        db = cwd / "project.db"
        with service(executable, cwd, manifest, db) as port:
            graph = get(port, module_url("leaf"))
            check_no_member_view(graph, "A: leaf")
            equal(graph["name"], "leaf", "A: the requested module")
            ports = ports_of(graph, "A: leaf")
            equal({name: row["direction"] for name, row in ports.items()},
                  {"in_pkt": "input", "out_pkt": "output"}, "A: the struct port directions")
            for name in ("in_pkt", "out_pkt"):
                equal(ports[name]["bit_width"], PAYLOAD_BITS, f"A: port {name} width")
            nets = nets_of(graph, "A: leaf")
            equal(set(nets), {"in_pkt", "out_pkt", "mid"}, "A: every struct object is a net")
            # The input port is declared as a net, so the text carries the net
            # keyword; the internal variable and the output port do not.
            check_net(nets["in_pkt"], "wire " + PAYLOAD_TYPE, PAYLOAD_BITS,
                      "A: the input struct port")
            check_net(nets["out_pkt"], PAYLOAD_TYPE, PAYLOAD_BITS, "A: the output struct port")
            check_net(nets["mid"], PAYLOAD_TYPE, PAYLOAD_BITS, "A: the internal struct")
            # C: the module's source is the leaf file, and the database stores
            # exactly the width the response reports.
            check_source(graph["source"], db, cwd / "leaf.sv", 1, 9, "A: leaf source")
            equal(query(db, "SELECT n.name, n.data_type, n.bit_width FROM nets n "
                            "JOIN modules m ON m.id = n.module_id WHERE m.name = 'leaf' "
                            "ORDER BY n.name"),
                  [("in_pkt", "wire " + PAYLOAD_TYPE, PAYLOAD_BITS),
                   ("mid", PAYLOAD_TYPE, PAYLOAD_BITS),
                   ("out_pkt", PAYLOAD_TYPE, PAYLOAD_BITS)],
                  "A: the stored struct types and widths")
            # B: selecting members on both sides is one access per object.
            equal(accesses_of(graph, "B: leaf"),
                  {block_at(graph, 6, "B: leaf")["name"]: ({"mid"}, {"out_pkt"}),
                   block_at(graph, 7, "B: leaf")["name"]: ({"mid"}, {"out_pkt"}),
                   block_at(graph, 8, "B: leaf")["name"]: ({"in_pkt"}, {"mid"})},
                  "B: member selection is a whole-object read and write")
            # The two member writes of `out_pkt` are two blocks, not one member
            # each: the access count per block is one write and one read.
            counts = Counter((row["net"], row["role"])
                             for block in graph["blocks"] for row in block["accesses"])
            equal(counts, Counter({("mid", "read"): 2, ("out_pkt", "write"): 2,
                                   ("in_pkt", "read"): 1, ("mid", "write"): 1}),
                  "B: no member-level access row is published")


def check_top(executable):
    """B/C: the instance carries the struct port, and member writes are whole."""
    with tempfile.TemporaryDirectory(prefix="live-schematic-struct-top-") as directory:
        cwd = Path(directory).resolve()
        manifest = write_project(cwd)
        db = cwd / "project.db"
        with service(executable, cwd, manifest, db) as port:
            graph = get(port, module_url("top"))
            check_no_member_view(graph, "B: top")
            nets = nets_of(graph, "B: top")
            equal(set(nets), {"din", "dout", "a", "b"}, "B: top's nets")
            for name in ("a", "b"):
                check_net(nets[name], PAYLOAD_TYPE, PAYLOAD_BITS, f"B: net {name}")
            check_net(nets["din"], "wire logic[8:0]", PAYLOAD_BITS, "B: the flat input")
            check_net(nets["dout"], "logic[8:0]", PAYLOAD_BITS, "B: the flat output")
            # C: the instance connection is a whole struct net on the struct port.
            equal(nets["b"]["endpoints"],
                  [{"instance": "u_leaf", "port": "in_pkt", "role": "consumer"}],
                  "C: the struct net feeds the struct port")
            equal(nets["a"]["endpoints"], [], "C: the member-driven struct has no endpoint")
            instances = named(graph["instances"], "B: top instances")
            equal(set(instances), {"u_leaf"}, "B: the instance set")
            equal(instances["u_leaf"]["target"], "leaf", "B: the instance target")
            # B: `a.data` and `a.valid` are one write of `a`; `{b.valid, b.data}`
            # is one read of `b`.
            equal(accesses_of(graph, "B: top"),
                  {block_at(graph, 6, "B: top")["name"]: ({"din"}, {"a"}),
                   block_at(graph, 7, "B: top")["name"]: ({"din"}, {"a"}),
                   block_at(graph, 8, "B: top")["name"]: ({"a"}, {"b"}),
                   block_at(graph, 10, "B: top")["name"]: ({"b"}, {"dout"})},
                  "B: packed member selections stay whole-object accesses")
            # C: the sibling module, requested independently, agrees on the type.
            leaf = get(port, module_url("leaf"))
            # The leaf's input port is declared as a net, so its text carries the
            # net keyword; the type name is the same, which is what `endswith`
            # below compares. The top's own variable has no keyword.
            equal(nets_of(leaf, "C: leaf")["in_pkt"]["data_type"], "wire " + PAYLOAD_TYPE,
                  "C: the struct port's type text")
            require(nets_of(graph, "C: top")["b"]["data_type"].endswith(PAYLOAD_TYPE),
                    "C: the connected net names the same type text")
            equal(nets_of(leaf, "C: leaf")["in_pkt"]["bit_width"],
                  nets_of(graph, "C: top")["b"]["bit_width"],
                  "C: and one width")


def check_flow(executable):
    """B: a clocked block writes and reads struct objects as wholes."""
    with tempfile.TemporaryDirectory(prefix="live-schematic-struct-flow-") as directory:
        cwd = Path(directory).resolve()
        manifest = write_project(cwd)
        db = cwd / "project.db"
        with service(executable, cwd, manifest, db) as port:
            graph = get(port, module_url("flow"))
            check_no_member_view(graph, "B: flow")
            nets = nets_of(graph, "B: flow")
            for name in ("in_a", "out_b", "r"):
                check_net(nets[name], "wire " + PAYLOAD_TYPE if name == "in_a" else PAYLOAD_TYPE,
                          PAYLOAD_BITS, f"B: flow net {name}")
            clocked = block_at(graph, 8, "B: flow")
            equal(clocked["kind"], "always_ff", "B: the clocked block kind")
            equal(({row["net"] for row in clocked["accesses"] if row["role"] == "read"},
                   {row["net"] for row in clocked["accesses"] if row["role"] == "write"}),
                  ({"in_a"}, {"r"}),
                  "B: member writes of r from member reads of in_a are one read and one write")
            equal(sorted(row["net"] for row in clocked["accesses"]),
                  ["in_a", "r"], "B: the clock and reset are control, not data")
            equal(clocked["enables"], [], "B: no enable in a reset-protected block")
            equal(clocked["domain_id"], "clk:posedge:rst_n:negedge",
                  "B: the struct block belongs to the reset domain")
            equal(accesses_of(graph, "B: flow")[block_at(graph, 17, "B: flow")["name"]],
                  ({"r"}, {"out_b"}), "B: the whole struct crosses the output port")


def check_reparse(executable):
    """D: an on-demand reparse rebuilds the struct view with the rest of the graph."""
    narrow = """module leaf (
    input  logic [3:0] in_flat,
    output logic [3:0] out_flat
);
    assign out_flat = in_flat;
endmodule
"""
    wide = """module leaf (
    input  sys_pkg::payload_t in_pkt,
    sys_pkg::payload_t extra,
    output sys_pkg::payload_t out_pkt
);
    sys_pkg::payload_t mid;
    assign out_pkt.data  = mid.data;
    assign out_pkt.valid = mid.valid;
    assign mid = in_pkt;
endmodule
"""
    with tempfile.TemporaryDirectory(prefix="live-schematic-struct-reparse-") as directory:
        cwd = Path(directory).resolve()
        # Start with a flat leaf so the first graph carries no struct at all.
        sources = dict(SOURCES, **{"leaf.sv": narrow})
        manifest = write_project(cwd, sources)
        db = cwd / "project.db"
        with service(executable, cwd, manifest, db) as port:
            flat = get(port, module_url("leaf"))
            equal({name: row["bit_width"] for name, row in nets_of(flat, "D: flat").items()},
                  {"in_flat": 4, "out_flat": 4}, "D: the first graph has flat ports only")
            require(not any(PAYLOAD_TYPE in row["data_type"] for row in flat["nets"]),
                    "D: the first graph publishes no struct type")
            first = raw_body(port, module_url("leaf"))
            # D: the file becomes a struct module. The mtime moves forward, so
            # the per-request staleness check reparses it: no rescan is involved.
            (cwd / "leaf.sv").write_text(wide, encoding="utf-8")
            stat = (cwd / "leaf.sv").stat()
            os.utime(cwd / "leaf.sv", ns=(stat.st_atime_ns, stat.st_mtime_ns + 2_000_000_000))
            refreshed = get(port, module_url("leaf"))
            require(raw_body(port, module_url("leaf")) != first,
                    "D: the reparse really produced another graph")
            nets = nets_of(refreshed, "D: struct leaf")
            equal(set(nets), {"in_pkt", "extra", "out_pkt", "mid"},
                  "D: the struct view replaced the flat one, with no residue")
            for name, row in nets.items():
                equal(row["bit_width"], PAYLOAD_BITS, f"D: net {name} width after the reparse")
                require(row["data_type"] in (PAYLOAD_TYPE, "wire " + PAYLOAD_TYPE),
                        f"D: net {name} type after the reparse: {row['data_type']!r}")
            equal({name: row["direction"] for name, row in ports_of(refreshed, "D").items()},
                  {"in_pkt": "input", "extra": "input", "out_pkt": "output"},
                  "D: the struct ports after the reparse")
            equal(query(db, "SELECT n.name, n.bit_width FROM nets n JOIN modules m "
                            "ON m.id = n.module_id WHERE m.name = 'leaf' ORDER BY n.name"),
                  [("extra", PAYLOAD_BITS), ("in_pkt", PAYLOAD_BITS), ("mid", PAYLOAD_BITS),
                   ("out_pkt", PAYLOAD_BITS)],
                  "D: the stored widths are the reparse's")
            equal(query(db, "SELECT n.name FROM nets n JOIN modules m ON m.id = n.module_id "
                            "WHERE m.name = 'leaf' AND n.name IN ('in_flat', 'out_flat')"), [],
                  "D: the flat nets of the old source are gone")
            equal(accesses_of(refreshed, "D: struct leaf"),
                  {block_at(refreshed, 7, "D")["name"]: ({"mid"}, {"out_pkt"}),
                   block_at(refreshed, 8, "D")["name"]: ({"mid"}, {"out_pkt"}),
                   block_at(refreshed, 9, "D")["name"]: ({"in_pkt"}, {"mid"})},
                  "D: the member writes are the reparsed ones")
            # D: a second edit, back to flat, must leave no struct behind either.
            (cwd / "leaf.sv").write_text(narrow, encoding="utf-8")
            stat = (cwd / "leaf.sv").stat()
            os.utime(cwd / "leaf.sv", ns=(stat.st_atime_ns, stat.st_mtime_ns + 4_000_000_000))
            back = get(port, module_url("leaf"))
            equal(set(nets_of(back, "D: flat again")), {"in_flat", "out_flat"},
                  "D: the struct nets are gone with their source")
            # The untouched sibling module still answers with its struct view.
            equal(nets_of(get(port, module_url("flow")), "D: flow")["r"]["bit_width"],
                  PAYLOAD_BITS, "D: an unrelated struct module is unaffected")


def check_header(executable):
    """D: a struct type that lives in a header republishes when the header moves.

    The type is not in the module's own file, so a graph that only watched its
    own source would keep the old width for ever.  The header is part of the
    variant's dependency record, which is what makes the change visible.
    """
    header = """`ifndef SYS_TYPES_SVH
`define SYS_TYPES_SVH
package sys_pkg;
    typedef struct packed {
        logic [7:0] data;
        logic       valid;
    } payload_t;
endpackage
`endif
"""
    # The same two modules as above, but the package arrives through `include`.
    leaf = """`include "types.svh"
module leaf (
    input  sys_pkg::payload_t in_pkt,
    output sys_pkg::payload_t out_pkt
);
    sys_pkg::payload_t mid;
    assign out_pkt.data  = mid.data;
    assign out_pkt.valid = mid.valid;
    assign mid = in_pkt;
endmodule
"""
    top = """`include "types.svh"
module top (
    input  logic [PAYLOAD_BITS-1:0] din,
    output logic [PAYLOAD_BITS-1:0] dout
);
    sys_pkg::payload_t a, b;
    assign a.data  = din[7:0];
    assign a.valid = din[8];
    assign b = a;
    leaf u_leaf(.in_pkt(b), .out_pkt());
    assign dout = {b.valid, b.data};
endmodule
""".replace("PAYLOAD_BITS", str(PAYLOAD_BITS))
    wide_header = header.replace("logic       valid;",
                                 "logic [2:0] meta;\n        logic       valid;")
    require(wide_header != header, "D: the widened header must differ from the original")
    with tempfile.TemporaryDirectory(prefix="live-schematic-struct-header-") as directory:
        cwd = Path(directory).resolve()
        (cwd / "inc").mkdir()
        (cwd / "inc" / "types.svh").write_text(header, encoding="utf-8")
        (cwd / "leaf.sv").write_text(leaf, encoding="utf-8")
        (cwd / "top.sv").write_text(top, encoding="utf-8")
        manifest = cwd / "project.f"
        manifest.write_text("+incdir+inc\nleaf.sv\ntop.sv\n", encoding="utf-8")
        db = cwd / "project.db"
        with service(executable, cwd, manifest, db) as port:
            graph = get(port, module_url("leaf"))
            equal(query(db, "SELECT n.name, n.bit_width FROM nets n JOIN modules m "
                            "ON m.id = n.module_id WHERE m.name = 'leaf' ORDER BY n.name"),
                  [("in_pkt", PAYLOAD_BITS), ("mid", PAYLOAD_BITS), ("out_pkt", PAYLOAD_BITS)],
                  "D: the struct width the helper header gives")
            # The header is a dependency of both variants, recorded as a source
            # snapshot.  Without that record the change below would be invisible.
            # `top` is published explicitly first, so its own record exists.
            get(port, module_url("top"))
            equal(sorted((name, path.name) for name, _, path, _ in module_inputs(db)
                         if name in ("leaf", "top")),
                  [("leaf", "leaf.sv"), ("leaf", "types.svh"),
                   ("top", "leaf.sv"), ("top", "top.sv"), ("top", "types.svh")],
                  "D: the header is a recorded dependency of every variant that includes it")
            top_before = raw_body(port, module_url("top"))
            # D: only the header moves, by a forward mtime; both the module that
            # includes it directly and the parent that reaches it through a child
            # must republish the new width.
            (cwd / "inc" / "types.svh").write_text(wide_header, encoding="utf-8")
            stat = (cwd / "inc" / "types.svh").stat()
            os.utime(cwd / "inc" / "types.svh",
                     ns=(stat.st_atime_ns, stat.st_mtime_ns + 2_000_000_000))
            refreshed = get(port, module_url("leaf"))
            for name, row in nets_of(refreshed, "D: the header edit").items():
                check_net(row, row["data_type"], WIDE_BITS, f"D: leaf net {name} after the edit")
            equal({name: row["bit_width"] for name, row in
                   ports_of(refreshed, "D: leaf").items()},
                  {"in_pkt": WIDE_BITS, "out_pkt": WIDE_BITS},
                  "D: the ports carry the new width")
            require(raw_body(port, module_url("top")) != top_before,
                    "D: the parent that includes the same header republished too")
            equal({name: row["bit_width"] for name, row in nets_of(
                get(port, module_url("top")), "D: top").items() if name in ("a", "b")},
                  {"a": WIDE_BITS, "b": WIDE_BITS},
                  "D: the parent's struct objects follow the header")
            equal(query(db, "SELECT n.name, n.bit_width FROM nets n JOIN modules m "
                            "ON m.id = n.module_id WHERE m.name = 'leaf' ORDER BY n.name"),
                  [("in_pkt", WIDE_BITS), ("mid", WIDE_BITS), ("out_pkt", WIDE_BITS)],
                  "D: the stored widths are the header's new ones")
            equal(query(db, "SELECT COUNT(*) FROM nets n JOIN modules m ON m.id = n.module_id "
                            "WHERE m.name = 'leaf'"), [(3,)],
                  "D: the republish replaced the nets instead of adding to them")
            check_no_member_view(refreshed, "D: after the header edit")


def check_nested(executable):
    """E: nested, module-local and unpacked structs are whole objects."""
    with tempfile.TemporaryDirectory(prefix="live-schematic-struct-nested-") as directory:
        cwd = Path(directory).resolve()
        manifest = write_project(cwd)
        db = cwd / "project.db"
        with service(executable, cwd, manifest, db) as port:
            graph = get(port, module_url("nested"))
            check_no_member_view(graph, "E: nested")
            nets = nets_of(graph, "E: nested")
            equal(set(nets), {"lane", "din", "dout", "frame", "pair", "deep", "loose"},
                  "E: the struct objects of nested")
            check_net(nets["frame"], "sys_pkg::frame_t", 11, "E: a package nested struct")
            check_net(nets["pair"], "nested.pair_t", 10, "E: a module-local struct")
            check_net(nets["deep"], "nested.deep_t", 14, "E: nested members add up")
            # E: an unpacked struct has no bit layout, so the backend reports zero,
            # which the storage layer turns into a null width. It is not a member
            # view and it does not invent a width.
            equal(nets["loose"]["data_type"], "nested.loose_t", "E: the unpacked struct type")
            require(nets["loose"]["bit_width"] in (None, 0),
                    f"E: an unpacked struct must report no width, got {nets['loose']['bit_width']!r}")
            equal(query(db, "SELECT bit_width FROM nets n JOIN modules m ON m.id = n.module_id "
                            "WHERE m.name = 'nested' AND n.name = 'loose'"), [(None,)],
                  "E: an unknown width is stored as NULL, not as a number")
            status, raw = raw_body(port, module_url("nested"))
            equal(status, 200, "E: the nested graph status")
            decoded = json.loads(raw)
            equal(decoded, graph, "E: the raw graph is the decoded graph")
            # Logic-block records legitimately carry a "members" key (the
            # adjacent assigns of this fixture form an automatic block), so the
            # no-struct-member-view check excludes only that section.
            outside_blocks = {key: value for key, value in decoded.items()
                              if key != "logic_blocks"}
            require(b"members" not in json.dumps(outside_blocks, separators=(",", ":")).encode(),
                    "E: no member list is published for any struct")
            for row in decoded["logic_blocks"]:
                equal(set(row), {"id", "name", "parent_id", "members"},
                      "E: logic-block member lists are the only members key in the graph")
            # E: selecting nested members is a whole-object access as well.
            accesses = accesses_of(graph, "E: nested")
            equal(accesses[block_at(graph, 18, "E: nested")["name"]], ({"lane"}, {"frame"}),
                  "E: `frame.lane` writes the whole frame")
            equal(accesses[block_at(graph, 19, "E: nested")["name"]], ({"din"}, {"pair"}),
                  "E: a whole assignment writes the struct object")
            equal(accesses[block_at(graph, 20, "E: nested")["name"]], ({"pair"}, {"deep"}),
                  "E: `deep.b = pair` reads pair and writes deep, not a member")
            equal(accesses[block_at(graph, 21, "E: nested")["name"]], ({"din"}, {"deep"}),
                  "E: `deep.a` writes the whole deep struct")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--executable", required=True, type=Path)
    executable = parser.parse_args().executable.resolve()
    check_leaf(executable)
    check_top(executable)
    check_flow(executable)
    check_reparse(executable)
    check_header(executable)
    check_nested(executable)
    print("backend packed struct tests passed: A B C D E F")


if __name__ == "__main__":
    main()
