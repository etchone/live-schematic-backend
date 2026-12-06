#!/usr/bin/env python3
"""Exercise synchronous reset and enable recognition of clocked blocks.

Every case owns one module of one fixture file and asserts the complete block
shape: its clock domain ``(clock, edge, reset, reset_kind, reset_edge)``, its
``enables`` as an ordered list, and its whole ``(net, role)`` access multiset.
A reset or an enable left in ``reads`` therefore fails, and so does a control
input dropped from ``reads`` without being recognized.  Each negative case
asserts both halves: the condition is *not* a reset and *not* an enable, and the
signal is still an ordinary read.  Clocked modules also carry a calibrated
positive control, so a backend that stopped recognizing controls entirely
cannot pass the negative cases by accident.
"""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile

from test_startup_query import equal, get, require, service


# One module per behavior; `// block: <label>` markers bind a source line to the
# expected per-block shape in EXPECTED, so a fixture edit that shifts a block
# fails at the marker instead of silently comparing the wrong block.
SYNC = """module sync_reset_forge(
    input logic clk,
    input logic rst_n,
    input logic d,
    output logic q1,
    output logic q2,
    output logic q3
);
    // block: forge_multi
    always_ff @(posedge clk) begin
        if (!rst_n) begin
            q1 <= 1'b0;
            q2 <= 5'b0;
            q3 <= '0;
        end else begin
            q1 <= d;
            q2 <= d;
            q3 <= d;
        end
    end
endmodule
"""

# One target, no begin/end: an un-negated input condition and a one-line else.
SINGLE = """module sync_reset_single(
    input logic clk,
    input logic rst_n,
    input logic d,
    output logic q
);
    // block: single_reset
    always_ff @(posedge clk)
        if (rst_n) q <= 1'b0;
        else q <= d;
endmodule
"""

# The asynchronous reset shape that must not change, and the same reset signal
# used synchronously in another block of the same module.
BOTH = """module sync_reset_both(
    input logic clk,
    input logic rst_n,
    input logic d,
    output logic q_async,
    output logic q_sync
);
    // block: both_async
    always_ff @(posedge clk or negedge rst_n) begin
        if (!rst_n) q_async <= 1'b0;
        else q_async <= d;
    end

    // block: both_sync
    always_ff @(posedge clk) begin
        if (!rst_n) q_sync <= 1'b0;
        else q_sync <= d;
    end
endmodule
"""

# Enable position A: the first statement of the reset's else branch.  The second
# block nests a second enable inside the first one's guarded statement.
ENABLE = """module sync_reset_enable(
    input logic clk,
    input logic rst_n,
    input logic en,
    input logic en2,
    input logic d,
    output logic q,
    output logic r
);
    // block: enable_else_if
    always_ff @(posedge clk) begin
        if (!rst_n) q <= 1'b0;
        else if (en) q <= d;
    end

    // block: enable_nested
    always_ff @(posedge clk) begin
        if (!rst_n) r <= 1'b0;
        else begin
            r <= 1'b1;
            if (en) if (en2) r <= d;
        end
    end
endmodule
"""

# Enable position B: no reset anywhere, the clocked body opens with a condition.
ENABLE_ONLY = """module sync_reset_enable_only(
    input logic clk,
    input logic en,
    input logic d,
    output logic q
);
    // block: enable_only
    always @(posedge clk) if (en) q <= d;
endmodule
"""

# Negative cases on both the reset and the enable side.  `mode` is the
# calibrated positive control: an input port in front of constant stores is a
# control, so the negative cases do not pass merely because nothing is
# recognized.  An internal register, a two-signal condition, and assigned data
# are never controls.
NEGATIVE = """module sync_reset_negative(
    input logic clk,
    input logic mode,
    input logic cfg,
    input logic a,
    input logic b,
    input logic x,
    input logic d,
    output logic q_internal,
    output logic q_mixed,
    output logic q_mux,
    output logic q_and,
    output logic y_control,
    output logic y_internal,
    output logic y_two_signal
);
    logic busy;

    // block: negative_internal
    always_ff @(posedge clk) begin
        if (busy) q_internal <= 1'b0;
        else q_internal <= d;
    end

    // block: negative_mixed
    always_ff @(posedge clk) begin
        if (mode) begin
            q_mixed <= 1'b0;
            q_mixed <= cfg;
        end else begin
            q_mixed <= d;
        end
    end

    // block: negative_select
    always_ff @(posedge clk) begin
        if (mode) q_mux <= d;
        else q_mux <= cfg;
    end

    // block: negative_two_signal
    always_ff @(posedge clk) begin
        if (a && b) q_and <= d;
    end

    // block: negative_enable_control
    always_ff @(posedge clk) begin
        if (mode) y_control <= 1'b1;
    end

    // block: negative_enable_internal
    always_ff @(posedge clk) begin
        if (busy) y_internal <= x;
    end

    // block: negative_enable_two_signal
    always_ff @(posedge clk) begin
        if (a && b) y_two_signal <= x;
    end
endmodule
"""

# Combinational blocks never carry a clock domain or an enable, not even when
# the always body opens with a condition.
COMB = """module sync_reset_comb(
    input logic mode,
    input logic a,
    input logic b,
    output logic y,
    output logic q
);
    // block: comb_always
    always @(*) begin
        if (mode) y = a;
        else y = b;
    end

    // block: comb_assign
    assign q = a & b;
endmodule
"""

# 13. The storage contract: enables live in their own table, ordered by ordinal,
# and duplicates are collapsed.
STORED = """module sync_reset_stored(
    input logic clk,
    input logic rst_n,
    input logic en,
    input logic d,
    output logic q
);
    // block: stored_duplicate
    always_ff @(posedge clk) begin
        if (!rst_n) q <= 1'b0;
        else if (en) if (en) q <= d;
    end
endmodule
"""

# 11. The combinational assign case, in a module that also has a clocked block:
# the clocked block proves clock domains are still published in that module.
MIXED_KIND = """module sync_reset_mixed(
    input logic clk,
    input logic en,
    input logic d,
    output logic q,
    output logic y
);
    // block: mixed_clocked
    always_ff @(posedge clk) q <= d;

    // block: mixed_assign
    assign y = en & d;
endmodule
"""

FIXTURE = "sync_reset.sv"
FIXTURES = {FIXTURE: SYNC + SINGLE + BOTH + ENABLE + ENABLE_ONLY + NEGATIVE + COMB
            + STORED + MIXED_KIND}
MODULE_URL = "/api/modules/"
MODULE_FIELDS = {"name", "parameters", "source", "ports", "instances", "nets",
                 "blocks", "domains", "logic_blocks", "layout"}
DOMAIN_FIELDS = {"id", "clock", "edge", "reset", "reset_kind", "reset_edge"}
BLOCK_FIELDS = {"name", "kind", "source", "domain_id", "enables", "accesses"}

# (clock, edge, reset, reset_kind, reset_edge) of a clock domain.
SYNC_DOMAIN = ("clk", "posedge", "rst_n", "sync", None)
ASYNC_DOMAIN = ("clk", "posedge", "rst_n", "async", "negedge")
CLOCK_DOMAIN = ("clk", "posedge", None, None, None)


def fixture_lines():
    return FIXTURES[FIXTURE].splitlines()


def marker(label):
    """The one-based line of the `// block: <label>` marker in the fixture."""
    matches = [number for number, line in enumerate(fixture_lines(), 1)
               if line.strip() == f"// block: {label}"]
    equal(len(matches), 1, f"fixture block marker {label!r}")
    return matches[0]


def module_bounds(module):
    lines = fixture_lines()
    starts = [number for number, line in enumerate(lines, 1) if line.startswith(f"module {module}(")]
    equal(len(starts), 1, f"fixture module {module}")
    start = starts[0]
    end = next(number for number in range(start + 1, len(lines) + 1)
               if lines[number - 1] == "endmodule")
    return start, end


def get_graph(port, module):
    graph = get(port, MODULE_URL + module)
    equal(graph["name"], module, f"{module}: queried module name")
    equal(set(graph), MODULE_FIELDS, f"{module}: module response fields")
    require(isinstance(graph["blocks"], list), f"{module}: blocks must be an array")
    names = [block["name"] for block in graph["blocks"]]
    equal(len(names), len(set(names)), f"{module}: functional block names are unique")
    domains = {}
    for row in graph["domains"]:
        equal(set(row), DOMAIN_FIELDS, f"{module}: clock domain fields")
        require(row["id"] not in domains, f"{module}: duplicate clock domain {row['id']!r}")
        domains[row["id"]] = (row["clock"], row["edge"], row["reset"],
                              row["reset_kind"], row["reset_edge"])
    return graph, domains


def block_at(graph, module, label):
    """The one functional block whose source range starts on the marker's next line."""
    start = marker(label) + 1
    matches = [row for row in graph["blocks"] if row["source"]["start_line"] == start]
    equal(len(matches), 1,
          f"{module}: one functional block starting on line {start} (marker {label!r})")
    block = matches[0]
    equal(set(block), BLOCK_FIELDS, f"{module} {label}: functional block fields")
    require(isinstance(block["source"].get("end_line"), int),
            f"{module} {label}: block end line must be an integer")
    require(block["source"]["end_line"] >= start,
            f"{module} {label}: block end line must not precede its start")
    require(isinstance(block["name"], str) and block["name"],
            f"{module} {label}: block name must be a nonempty string")
    return block


def labelled_blocks(graph, module):
    """{label: block} for every block of the module, matched by marker."""
    start, end = module_bounds(module)
    labels = []
    for line in fixture_lines():
        if line.strip().startswith("// block: "):
            label = line.strip()[len("// block: "):]
            if start < marker(label) < end:
                labels.append(label)
    return {label: block_at(graph, module, label) for label in labels}


def accesses(block, context):
    rows = block["accesses"]
    require(isinstance(rows, list), f"{context}: accesses must be an array")
    for row in rows:
        require(isinstance(row, dict), f"{context}: access must be an object")
        equal(set(row), {"net", "role"}, f"{context}: access fields")
        require(isinstance(row["net"], str) and row["net"],
                f"{context}: access net must be a nonempty string")
        require(row["role"] in ("read", "write"), f"{context}: access role {row['role']!r}")
    return rows


def check_domain(graph, block, expected, context):
    domain_id = block["domain_id"]
    if expected is None:
        require(domain_id is None, f"{context}: expected no clock domain, got {domain_id!r}")
        return
    require(isinstance(domain_id, str) and domain_id, f"{context}: missing clock domain id")
    by_id = {row["id"]: row for row in graph["domains"]}
    require(domain_id in by_id, f"{context}: unknown clock domain {domain_id!r}")
    equal((by_id[domain_id]["clock"], by_id[domain_id]["edge"], by_id[domain_id]["reset"],
           by_id[domain_id]["reset_kind"], by_id[domain_id]["reset_edge"]),
          expected, f"{context}: clock domain")
    # The contract id format: clock:edge without a reset, clock:edge:reset:edge
    # for an asynchronous reset, and clock:edge:reset:sync for a synchronous one.
    clock, edge, reset, kind, reset_edge = expected
    suffix = [] if reset is None else [reset, reset_edge if kind == "async" else kind]
    equal(domain_id, ":".join([clock, edge, *suffix]), f"{context}: clock domain id format")


def check_block(graph, block, context, domain, enables, reads, writes):
    """The complete shape of one block: domain, ordered enables, access multiset."""
    check_domain(graph, block, domain, context)
    # List equality asserts both the set and the source order of the enables.
    require(isinstance(block["enables"], list), f"{context}: enables must be an array")
    for name in block["enables"]:
        require(isinstance(name, str) and name, f"{context}: enables must hold net names")
    equal(block["enables"], list(enables), f"{context}: enables")
    actual = Counter((row["net"], row["role"]) for row in accesses(block, context))
    # Every write target is a tuple, so a multi-target block cannot silently
    # iterate its write list as characters.
    require(isinstance(writes, tuple) and all(isinstance(net, str) for net in writes),
            f"{context}: writes must be a tuple of net names")
    expected = Counter([(net, "read") for net in reads] + [(net, "write") for net in writes])
    equal(actual, expected, f"{context}: read/write accesses")
    # Each control input must be in neither list: not as a read either.
    for net in list(enables) + ([domain[2]] if domain and domain[2] else []):
        require((net, "read") not in actual, f"{context}: control input {net!r} is a data read")


# (module, label) -> (domain, enables, reads, writes).  The expectation table is
# exhaustive: a block with no row fails, and so does a row with no block.
EXPECTED = {
    # 1. Multi-target sync reset: three targets, every if-branch assignment a
    #    constant.  rst_n is neither an enable nor a read.
    ("sync_reset_forge", "forge_multi"): (SYNC_DOMAIN, (), ("d",), ("q1", "q2", "q3")),
    # 2. Single-target sync reset with an un-negated input condition.
    ("sync_reset_single", "single_reset"): (SYNC_DOMAIN, (), ("d",), ("q",)),
    # 3. The async reset keeps its edge and its identifier.
    ("sync_reset_both", "both_async"): (ASYNC_DOMAIN, (), ("d",), ("q_async",)),
    # 4. The same signal used synchronously is a second, different domain.
    ("sync_reset_both", "both_sync"): (SYNC_DOMAIN, (), ("d",), ("q_sync",)),
    # 5. Reset plus enable, position A.
    ("sync_reset_enable", "enable_else_if"): (SYNC_DOMAIN, ("en",), ("d",), ("q",)),
    # 13. Two nested enables in source order, not declaration order.
    ("sync_reset_enable", "enable_nested"): (SYNC_DOMAIN, ("en", "en2"), ("d",), ("r",)),
    # 6. Enable without a reset, position B; the domain stays clock-only.
    ("sync_reset_enable_only", "enable_only"): (CLOCK_DOMAIN, ("en",), ("d",), ("q",)),
    # 7. An internal register in front of constant stores is never a reset.
    ("sync_reset_negative", "negative_internal"): (CLOCK_DOMAIN, (), ("busy", "d"), ("q_internal",)),
    # 8. One non-constant assignment voids the whole if branch: it is not a
    #    reset even though q_mixed is assigned a literal first.  §三位置B then
    #    sees the same single input condition as 9, so mode is an enable.
    ("sync_reset_negative", "negative_mixed"):
        (CLOCK_DOMAIN, ("mode",), ("cfg", "d"), ("q_mixed",)),
    # 9. A data select: both branches assign data.  `mode` is a bare single
    #    input, so in the no-reset sense it is an enable; both data nets stay.
    ("sync_reset_negative", "negative_select"): (CLOCK_DOMAIN, ("mode",), ("d", "cfg"), ("q_mux",)),
    # 10. `a && b` is neither a reset nor an enable, in both positions.
    ("sync_reset_negative", "negative_two_signal"): (CLOCK_DOMAIN, (), ("a", "b", "d"), ("q_and",)),
    ("sync_reset_negative", "negative_enable_two_signal"):
        (CLOCK_DOMAIN, (), ("a", "b", "x"), ("y_two_signal",)),
    # The calibrated positive control of position B: an input port in front of
    # constant stores. 9 has no else, so contract 二 clause 7 makes it a sync
    # reset; position B never gets to look at it.
    ("sync_reset_negative", "negative_enable_control"):
        (("clk", "posedge", "mode", "sync", None), (), (), ("y_control",)),
    # 7 (enable side): an internal register is never an enable either.
    ("sync_reset_negative", "negative_enable_internal"):
        (CLOCK_DOMAIN, (), ("busy", "x"), ("y_internal",)),
    # 11. Combinational blocks: no domain, no enables.
    ("sync_reset_comb", "comb_always"): (None, (), ("mode", "a", "b"), ("y",)),
    ("sync_reset_comb", "comb_assign"): (None, (), ("a", "b"), ("q",)),
    ("sync_reset_mixed", "mixed_clocked"): (CLOCK_DOMAIN, (), ("d",), ("q",)),
    ("sync_reset_mixed", "mixed_assign"): (None, (), ("en", "d"), ("y",)),
    # 13. A repeated enable collapses to one entry.
    ("sync_reset_stored", "stored_duplicate"): (SYNC_DOMAIN, ("en",), ("d",), ("q",)),
}
MODULES = ("sync_reset_forge", "sync_reset_single", "sync_reset_both", "sync_reset_enable",
           "sync_reset_enable_only", "sync_reset_negative", "sync_reset_comb",
           "sync_reset_mixed", "sync_reset_stored")


def check_module(port, module):
    graph, domains = get_graph(port, module)
    labelled = labelled_blocks(graph, module)
    expected = {label: shape for (owner, label), shape in EXPECTED.items() if owner == module}
    equal(sorted(labelled), sorted(expected),
          f"{module}: every functional block is covered by the expectation table")
    for label, shape in expected.items():
        check_block(graph, labelled[label], f"{module} {label}", *shape)
    # The published domains are exactly the ones used by blocks: the enable does
    # not add a domain and the sync reset does not reuse the async one.
    used = {domains[block["domain_id"]] for block in graph["blocks"]
            if block["domain_id"] is not None}
    equal(Counter(domains.values()), Counter({domain: 1 for domain in used}),
          f"{module}: published clock domains are exactly the used ones")
    return graph, domains


def check_both_domains(port):
    """4. One reset signal in two roles is two clock domains, not one merged."""
    _, domains = get_graph(port, "sync_reset_both")
    equal(sorted(domains), ["clk:posedge:rst_n:negedge", "clk:posedge:rst_n:sync"],
          "sync_reset_both: one domain per reset kind of rst_n")
    equal(domains["clk:posedge:rst_n:sync"], SYNC_DOMAIN, "sync_reset_both sync domain")
    equal(domains["clk:posedge:rst_n:negedge"], ASYNC_DOMAIN, "sync_reset_both async domain")
    # 12. The sync domain reports no polarity: the edge is null and the id is
    # not spelled like an async one.
    equal(domains["clk:posedge:rst_n:sync"][4], None,
          "sync_reset_both: a sync reset has a null reset_edge")


def check_negative_module(port):
    """7-10. No negative case became a reset.

    The only reset in the module is the calibrated positive control
    (`if (mode) y_control <= 1'b1;`, contract 二 clauses 1-7), which proves the
    module's conditions are examinable; every negative case stays clock-only.
    """
    graph, domains = get_graph(port, "sync_reset_negative")
    equal(sorted(domains), ["clk:posedge", "clk:posedge:mode:sync"],
          "sync_reset_negative: only the calibrated control creates a sync reset")
    equal(domains["clk:posedge:mode:sync"], ("clk", "posedge", "mode", "sync", None),
          "sync_reset_negative: the calibrated control reset")
    reset_blocks = [block["name"] for block in graph["blocks"]
                    if block["domain_id"] == "clk:posedge:mode:sync"]
    equal(reset_blocks, [block_at(graph, "sync_reset_negative", "negative_enable_control")["name"]],
          "sync_reset_negative: exactly one block uses the sync reset domain")


def check_comb_module(port):
    """11. A combinational module publishes no clock domain at all."""
    graph, domains = get_graph(port, "sync_reset_comb")
    equal(graph["domains"], [], "sync_reset_comb: combinational module has no clock domain")
    equal(domains, {}, "sync_reset_comb: no parsed clock domains")


def scalar(db, statement, args=()):
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        return conn.execute(statement, args).fetchall()


def check_persistence(db):
    """3/4/12/13. What SQLite stores for the reset kind and the enables."""
    equal(scalar(db,
                 "SELECT d.id,d.clock,d.edge,d.reset,d.reset_kind,d.reset_edge FROM clock_domains d "
                 "JOIN modules m ON m.id = d.module_id WHERE m.name = ? ORDER BY d.id",
                 ("sync_reset_both",)),
          [("clk:posedge:rst_n:negedge", "clk", "posedge", "rst_n", "async", "negedge"),
           ("clk:posedge:rst_n:sync", "clk", "posedge", "rst_n", "sync", None)],
          "sync_reset_both: stored clock domain reset kinds")
    equal(scalar(db,
                 "SELECT d.reset,d.reset_kind,d.reset_edge FROM clock_domains d "
                 "JOIN modules m ON m.id = d.module_id WHERE m.name = ?", ("sync_reset_enable_only",)),
          [(None, None, None)], "sync_reset_enable_only: a clock-only domain stores nulls")
    # Both blocks of sync_reset_enable have enables, so the rows are scoped to
    # the nested block by its source line rather than by module alone.
    nested = marker("enable_nested") + 1
    equal(scalar(db,
                 "SELECT b.name,e.ordinal,n.name FROM block_enables e "
                 "JOIN functional_blocks b ON b.id = e.block_id "
                 "JOIN nets n ON n.id = e.net_id JOIN modules m ON m.id = b.module_id "
                 "WHERE m.name = ? AND b.start_line = ? ORDER BY e.ordinal",
                 ("sync_reset_enable", nested)),
          [(scalar(db, "SELECT name FROM functional_blocks WHERE module_id = "
                       "(SELECT id FROM modules WHERE name = ?) AND start_line = ?",
                       ("sync_reset_enable", nested))[0][0], 0, "en"),
           (scalar(db, "SELECT name FROM functional_blocks WHERE module_id = "
                       "(SELECT id FROM modules WHERE name = ?) AND start_line = ?",
                       ("sync_reset_enable", nested))[0][0], 1, "en2")],
          "sync_reset_enable: stored enable rows keep the source order")
    # The else-if block stores its single enable with ordinal 0.
    equal(scalar(db,
                 "SELECT e.ordinal,n.name FROM block_enables e "
                 "JOIN functional_blocks b ON b.id = e.block_id "
                 "JOIN nets n ON n.id = e.net_id JOIN modules m ON m.id = b.module_id "
                 "WHERE m.name = ? AND b.start_line = ? ORDER BY e.ordinal",
                 ("sync_reset_enable", marker("enable_else_if") + 1)),
          [(0, "en")], "sync_reset_enable: the else-if block stores one enable")
    # A repeated enable is stored once, and the reset itself is never an enable.
    equal(scalar(db,
                 "SELECT n.name FROM block_enables e JOIN nets n ON n.id = e.net_id "
                 "JOIN functional_blocks b ON b.id = e.block_id "
                 "JOIN modules m ON m.id = b.module_id WHERE m.name = ? "
                 "ORDER BY n.name", ("sync_reset_stored",)),
          [("en",)], "sync_reset_stored: a repeated enable is stored once")
    equal(scalar(db,
                 "SELECT COUNT(*) FROM block_enables e JOIN functional_blocks b ON b.id = e.block_id "
                 "JOIN modules m ON m.id = b.module_id WHERE m.name = ?", ("sync_reset_forge",)),
          [(0,)], "a multi-target sync reset stores no enable rows")
    # No control input may be stored as an access either.
    equal(scalar(db,
                 "SELECT COUNT(*) FROM block_accesses a "
                 "JOIN functional_blocks b ON b.id = a.block_id "
                 "JOIN nets n ON n.id = a.net_id JOIN modules m ON m.id = b.module_id "
                 "WHERE m.name = ? AND n.name IN ('rst_n','en')", ("sync_reset_stored",)),
          [(0,)], "sync_reset_stored: no control input is stored as a read or write")


def test_sync_reset(executable):
    with tempfile.TemporaryDirectory(prefix="live-schematic-sync-reset-") as directory:
        cwd = Path(directory).resolve()
        for name, text in FIXTURES.items():
            (cwd / name).write_text(text, encoding="utf-8")
        manifest = cwd / "sync_reset.f"
        manifest.write_text("".join(f"{name}\n" for name in FIXTURES), encoding="utf-8")
        db = cwd / "sync_reset.db"
        with service(executable, cwd, manifest, db) as port:
            for module in MODULES:
                check_module(port, module)
            check_both_domains(port)
            check_negative_module(port)
            check_comb_module(port)
            check_persistence(db)
        require(db.is_file(), "the sync reset analysis did not create the database")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--executable", required=True, type=Path)
    test_sync_reset(parser.parse_args().executable.resolve())
    print("backend sync reset and enable tests passed")


if __name__ == "__main__":
    main()
