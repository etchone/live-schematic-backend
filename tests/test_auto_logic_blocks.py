#!/usr/bin/env python3
"""Exercise automatic logic blocks created on the first publish of a variant.

The rules are the shared contract in docs/AUTO_LOGIC_BLOCKS_DESIGN.md:

* top-level adjacent ``assign`` statements (separated only by blank lines or
  comments) and adjacent same-type ``always*`` blocks form one automatic block;
* every generate scope is grouped bottom-up: two or more members become a
  block, one member is promoted, an empty scope produces nothing;
* the name is ``<scope path> @ <file basename>:<start>-<end>`` with the line
  range taken from the leaf elements in the chosen file;
* automatic blocks are created only in the first-publish transaction of a new
  ``(module name, parameters)`` variant, are ordinary rows afterwards, and are
  never recreated when an existing variant is reparsed.

Every assertion compares the complete block list, parent links, member
multisets, stored SQLite rows, HTTP status/body and snapshots, so a missing
block, a merged scope, a wrong line range, a leaked member, a recreated block
or a partial publish transaction fails the test.
"""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3
import tempfile
from urllib.parse import urlencode

from test_logic_blocks import (ZERO_ORPHANS, assert_member_integrity, block_list,
                               dangling_logic_refs, delete_block, expect_error,
                               member_counter, orphan_counts, patch_block, put_members,
                               query)
from test_reparse import advance_mtime, restart
from test_startup_query import (equal, get, module_url, named, require, service, snapshot,
                                warm)


MEMBER_NAMES = """
SELECT b.name, m.kind, CASE m.kind
    WHEN 'instance' THEN (SELECT name FROM instances WHERE id = m.member_id)
    WHEN 'block' THEN (SELECT name FROM functional_blocks WHERE id = m.member_id)
    WHEN 'logic_block' THEN (SELECT name FROM logic_blocks WHERE id = m.member_id)
END
FROM logic_block_members m JOIN logic_blocks b ON b.id = m.logic_block_id
"""
PARENT_NAMES = """
SELECT c.name, p.name
FROM logic_block_members m
JOIN logic_blocks c ON c.id = m.member_id
JOIN logic_blocks p ON p.id = m.logic_block_id
WHERE m.kind = 'logic_block' AND c.module_id = ?
"""

LEAF = """module leaf(input logic a, output logic b);
    assign b = a;
endmodule
"""


def canonical(parameters):
    return json.dumps(parameters, sort_keys=True, separators=(",", ":"))


def variant_url(module, parameters=None):
    url = module_url(module)
    if parameters:
        url += "?" + urlencode(parameters)
    return url


def line_of(text, needle):
    matches = [number for number, line in enumerate(text.splitlines(), 1) if needle in line]
    equal(len(matches), 1, f"fixture line containing {needle!r}")
    return matches[0]


def write_project(cwd, files, manifest_lines):
    paths = {}
    for name, text in files.items():
        path = cwd / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        paths[name] = path
    manifest = cwd / "project.f"
    manifest.write_text("".join(f"{line}\n" for line in manifest_lines), encoding="utf-8")
    return paths, manifest


def variant_id(db, module, parameters=None):
    if parameters is None:
        rows = query(db, "SELECT id FROM modules WHERE name = ? AND is_default = 1", (module,))
        label = "default"
    else:
        rows = query(db, "SELECT id FROM modules WHERE name = ? AND parameters = ?",
                     (module, canonical(parameters)))
        label = canonical(parameters)
    equal(len(rows), 1, f"{module} {label} module variant row")
    return rows[0][0]


def stored_member_map(db, module, parameters=None):
    module_id = variant_id(db, module, parameters)
    result = {}
    for block, kind, name in query(db, MEMBER_NAMES + " WHERE b.module_id = ?", (module_id,)):
        result.setdefault(block, Counter())[(kind, name)] += 1
    return result


def stored_parent_map(db, module, parameters=None):
    module_id = variant_id(db, module, parameters)
    return dict(query(db, PARENT_NAMES, (module_id,)))


def block_state(port, module, parameters=None):
    """Complete {name: (parent name, member multiset)} as served by the REST API."""
    rows = block_list(port, module, parameters)
    by_id = {row["id"]: row["name"] for row in rows}
    state = {}
    for row in rows:
        parent = None
        if row["parent_id"] is not None:
            require(row["parent_id"] in by_id,
                    f"{module} {row['name']} parent id {row['parent_id']} is not listed")
            parent = by_id[row["parent_id"]]
        state[row["name"]] = (parent, member_counter(row))
    return rows, state


def assert_state(port, module, parameters, expected, context):
    rows, state = block_state(port, module, parameters)
    equal(state, expected, f"{context}: complete logic-block state")
    return rows


def check_variant_blocks(port, db, module, parameters=None, context=""):
    """REST list, SQLite rows, parent links and global integrity agree exactly."""
    rows, state = block_state(port, module, parameters)
    label = f"{context}: {module}"
    if parameters is not None:
        label += f" {canonical(parameters)}"
    equal(stored_member_map(db, module, parameters),
          {row["name"]: member_counter(row) for row in rows},
          f"{label} stored members match the REST list")
    expected_parents = {name: parent for name, (parent, _) in state.items() if parent is not None}
    equal(stored_parent_map(db, module, parameters), expected_parents,
          f"{label} stored parents match the REST parent links")
    equal(get(port, variant_url(module, parameters))["logic_blocks"], rows,
          f"{label} module graph logic_blocks")
    equal(orphan_counts(db), ZERO_ORPHANS, f"{label} leaves no orphans")
    assert_member_integrity(db, label)
    return rows, state


def functional_blocks(port, module, parameters=None):
    graph = get(port, variant_url(module, parameters))
    return graph, named(graph["blocks"], f"{module} functional blocks")


def block_name_at(port, module, kind, line, parameters=None):
    _, blocks = functional_blocks(port, module, parameters)
    matches = [name for name, row in blocks.items()
               if row["kind"] == kind and row["source"]["start_line"] == line]
    require(len(matches) == 1,
            f"{module}: expected one {kind} block starting at line {line}, got {matches!r}")
    return matches[0]


def ordered_functional_names(db, module, kind, parameters=None):
    module_id = variant_id(db, module, parameters)
    return [row[0] for row in query(db, """
        SELECT name FROM functional_blocks WHERE module_id = ? AND kind = ? ORDER BY id
    """, (module_id, kind))]


def auto_name(scope, filename, start, end):
    return f"{scope} @ {filename}:{start}-{end}"


def require_every_block_has_at_least_two_members(rows, context):
    for row in rows:
        require(len(row["members"]) >= 2,
                f"{context}: automatic block {row['name']!r} has fewer than two members: {row!r}")


# ---------------------------------------------------------------------------
# Top-level adjacent elements
# ---------------------------------------------------------------------------

ASSIGN_LINES = """module assign_lines(input logic a, output logic y, output logic z,
                             output logic w, output logic v);
    // comment before the first assign
    assign y = a;
    assign z = a;

    // comment separator
    assign w = a;
    /*
     * assign fake = a;
     * always_ff @(posedge a) fake <= a;
     */
    assign v = a;
    // comment after the last assign
endmodule
"""
ASSIGN_SAME_LINE = """module assign_same_line(input logic a, output logic y, output logic z);
    assign y = a; assign z = a;
endmodule
"""
ASSIGN_SINGLE = """module assign_single(input logic a, output logic y);
    assign y = a;
endmodule
"""
ASSIGN_BREAK_DECL = """module assign_break_decl(input logic a, output logic y, output logic z, output logic w);
    assign y = a;
    logic dummy;
    assign z = a;
    assign w = a;
endmodule
"""
ASSIGN_BREAK_STMT = """module assign_break_stmt(input logic clk, input logic a,
                                 output logic y, output logic z);
    logic q;
    assign y = a;
    always_ff @(posedge clk) q <= a;
    assign z = a;
endmodule
"""
ASSIGN_BREAK_PREPROC = """module assign_break_preproc(input logic a, output logic y, output logic z);
    assign y = a;
`define ASSIGN_GAP 1
    assign z = a;
endmodule
"""


def test_adjacent_assigns(executable):
    with tempfile.TemporaryDirectory(prefix="live-schematic-auto-assign-") as directory:
        cwd = Path(directory).resolve()
        files = {
            "assign_lines.sv": ASSIGN_LINES,
            "assign_same_line.sv": ASSIGN_SAME_LINE,
            "assign_single.sv": ASSIGN_SINGLE,
            "assign_break_decl.sv": ASSIGN_BREAK_DECL,
            "assign_break_stmt.sv": ASSIGN_BREAK_STMT,
            "assign_break_preproc.sv": ASSIGN_BREAK_PREPROC,
        }
        _, manifest = write_project(cwd, files, list(files))
        db = cwd / "auto.db"
        with service(executable, cwd, manifest, db) as port:
            for module in files:
                get(port, variant_url(module.removesuffix(".sv")))

            # Consecutive lines, a blank line, a // line and a multi-line
            # /* ... */ block comment are all allowed between assignments.
            start = line_of(ASSIGN_LINES, "assign y = a;")
            end = line_of(ASSIGN_LINES, "assign v = a;")
            _, blocks = functional_blocks(port, "assign_lines")
            equal(Counter(row["kind"] for row in blocks.values()), Counter({"assign": 4}),
                  "comments do not create functional blocks")
            assign_names = [name for name, row in blocks.items() if row["kind"] == "assign"]
            expected = {
                auto_name("assign_lines", "assign_lines.sv", start, end):
                    (None, Counter({("block", name): 1 for name in assign_names})),
            }
            rows = assert_state(port, "assign_lines", None, expected, "comment-separated assigns")
            require_every_block_has_at_least_two_members(rows, "comment-separated assigns")
            check_variant_blocks(port, db, "assign_lines", None, "comment-separated assigns")

            # Two assignments on one line are adjacent too.
            line = line_of(ASSIGN_SAME_LINE, "assign y = a; assign z = a;")
            _, blocks = functional_blocks(port, "assign_same_line")
            equal(Counter(row["kind"] for row in blocks.values()), Counter({"assign": 2}),
                  "same-line assigns publish two functional blocks")
            expected = {
                auto_name("assign_same_line", "assign_same_line.sv", line, line):
                    (None, Counter({("block", name): 1 for name in blocks})),
            }
            assert_state(port, "assign_same_line", None, expected, "same-line assigns")
            check_variant_blocks(port, db, "assign_same_line", None, "same-line assigns")

            # A single assignment does not create an automatic block.
            _, blocks = functional_blocks(port, "assign_single")
            equal(Counter(row["kind"] for row in blocks.values()), Counter({"assign": 1}),
                  "the single-assign fixture publishes one functional block")
            assert_state(port, "assign_single", None, {}, "single assign")
            check_variant_blocks(port, db, "assign_single", None, "single assign")

            # A declaration line breaks the group: the lone first assign stays
            # unowned and the last two form their own block.
            y_line = line_of(ASSIGN_BREAK_DECL, "assign y = a;")
            z_line = line_of(ASSIGN_BREAK_DECL, "assign z = a;")
            w_line = line_of(ASSIGN_BREAK_DECL, "assign w = a;")
            _, blocks = functional_blocks(port, "assign_break_decl")
            equal(Counter(row["kind"] for row in blocks.values()), Counter({"assign": 3}),
                  "the declaration-break fixture publishes three assigns")
            y_name = block_name_at(port, "assign_break_decl", "assign", y_line)
            z_name = block_name_at(port, "assign_break_decl", "assign", z_line)
            w_name = block_name_at(port, "assign_break_decl", "assign", w_line)
            expected = {
                auto_name("assign_break_decl", "assign_break_decl.sv", z_line, w_line):
                    (None, Counter({("block", z_name): 1, ("block", w_name): 1})),
            }
            assert_state(port, "assign_break_decl", None, expected, "declaration breaks assigns")
            check_variant_blocks(port, db, "assign_break_decl", None, "declaration breaks")

            # A statement line also breaks the group: each assign is alone.
            _, blocks = functional_blocks(port, "assign_break_stmt")
            equal(Counter(row["kind"] for row in blocks.values()),
                  Counter({"assign": 2, "always_ff": 1}),
                  "the statement-break fixture publishes two assigns and one process")
            assert_state(port, "assign_break_stmt", None, {}, "statement breaks assigns")
            check_variant_blocks(port, db, "assign_break_stmt", None, "statement breaks")

            # A preprocessor line is neither blank nor a comment: it breaks.
            _, blocks = functional_blocks(port, "assign_break_preproc")
            equal(Counter(row["kind"] for row in blocks.values()), Counter({"assign": 2}),
                  "the preprocessor-break fixture publishes two assigns")
            assert_state(port, "assign_break_preproc", None, {}, "preprocessor breaks assigns")
            check_variant_blocks(port, db, "assign_break_preproc", None, "preprocessor breaks")
        require(db.is_file(), "adjacent-assign checks did not create the database")


ALWAYS_FF_PAIR = """module always_ff_pair(input logic clk, input logic d,
                               output logic q, output logic r);
    always_ff @(posedge clk) begin
        q <= d;
    end
    always_ff @(posedge clk) begin
        r <= d;
    end
endmodule
"""
ALWAYS_COMB_PAIR = """module always_comb_pair(input logic a, output logic y, output logic z);
    always_comb y = a;
    always_comb z = a;
endmodule
"""
ALWAYS_LATCH_PAIR = """module always_latch_pair(input logic en, input logic d,
                                  output logic q, output logic r);
    always_latch if (en) q <= d;
    always_latch if (en) r <= d;
endmodule
"""
ALWAYS_PAIR = """module always_pair(input logic clk, input logic d, output logic q, output logic r);
    always @(posedge clk) q <= d;
    always @(posedge clk) r <= d;
endmodule
"""
ALWAYS_SAME_LINE = """module always_same_line(input logic a, output logic y, output logic z);
    always_comb y = a; always_comb z = a;
endmodule
"""
ALWAYS_BLANK_BREAK = """module always_blank_break(input logic clk, input logic d,
                                      output logic q, output logic r);
    always_ff @(posedge clk) q <= d;

    always_ff @(posedge clk) r <= d;
endmodule
"""
ALWAYS_COMMENT_BREAK = """module always_comment_break(input logic clk, input logic d,
                                        output logic q, output logic r);
    always_ff @(posedge clk) q <= d;
    // a comment line breaks adjacent always blocks
    always_ff @(posedge clk) r <= d;
endmodule
"""
ALWAYS_BLOCK_COMMENT_BREAK = """module always_block_comment_break(input logic clk, input logic d,
                                              output logic q, output logic r);
    always_ff @(posedge clk) q <= d;
    /* a block comment breaks adjacent always blocks */
    always_ff @(posedge clk) r <= d;
endmodule
"""
ALWAYS_MIXED_TYPES = """module always_mixed_types(input logic clk, input logic en, input logic a,
                                    output logic y, output logic q, output logic r,
                                    output logic s);
    always_ff @(posedge clk) q <= a;
    always_comb y = a;
    always_latch if (en) r <= a;
    always @(*) s = a;
endmodule
"""
ALWAYS_SINGLE = """module always_single(input logic clk, input logic d, output logic q);
    always_ff @(posedge clk) q <= d;
endmodule
"""


def test_adjacent_always(executable):
    with tempfile.TemporaryDirectory(prefix="live-schematic-auto-always-") as directory:
        cwd = Path(directory).resolve()
        files = {
            "always_ff_pair.sv": ALWAYS_FF_PAIR,
            "always_comb_pair.sv": ALWAYS_COMB_PAIR,
            "always_latch_pair.sv": ALWAYS_LATCH_PAIR,
            "always_pair.sv": ALWAYS_PAIR,
            "always_same_line.sv": ALWAYS_SAME_LINE,
            "always_blank_break.sv": ALWAYS_BLANK_BREAK,
            "always_comment_break.sv": ALWAYS_COMMENT_BREAK,
            "always_block_comment_break.sv": ALWAYS_BLOCK_COMMENT_BREAK,
            "always_mixed_types.sv": ALWAYS_MIXED_TYPES,
            "always_single.sv": ALWAYS_SINGLE,
        }
        _, manifest = write_project(cwd, files, list(files))
        db = cwd / "auto.db"
        with service(executable, cwd, manifest, db) as port:
            for module in files:
                get(port, variant_url(module.removesuffix(".sv")))

            # Multi-line same-type blocks are adjacent when the next starts on
            # the line after the previous ends.
            q_line = line_of(ALWAYS_FF_PAIR, "q <= d;")
            r_line = line_of(ALWAYS_FF_PAIR, "r <= d;")
            start, end = q_line - 1, r_line + 1
            _, blocks = functional_blocks(port, "always_ff_pair")
            equal(Counter(row["kind"] for row in blocks.values()),
                  Counter({"always_ff": 2}), "the always_ff pair publishes two processes")
            expected = {
                auto_name("always_ff_pair", "always_ff_pair.sv", start, end):
                    (None, Counter({("block", name): 1 for name in blocks})),
            }
            rows = assert_state(port, "always_ff_pair", None, expected, "always_ff pair")
            require_every_block_has_at_least_two_members(rows, "always_ff pair")
            check_variant_blocks(port, db, "always_ff_pair", None, "always_ff pair")

            for module, filename, kind, first, second in (
                ("always_comb_pair", "always_comb_pair.sv", "always_comb",
                 "always_comb y = a;", "always_comb z = a;"),
                ("always_latch_pair", "always_latch_pair.sv", "always_latch",
                 "always_latch if (en) q <= d;", "always_latch if (en) r <= d;"),
                ("always_pair", "always_pair.sv", "always",
                 "always @(posedge clk) q <= d;", "always @(posedge clk) r <= d;"),
            ):
                start = line_of(files[filename], first)
                end = line_of(files[filename], second)
                _, blocks = functional_blocks(port, module)
                equal(Counter(row["kind"] for row in blocks.values()),
                      Counter({kind: 2}), f"the {kind} pair publishes two {kind} processes")
                expected = {
                    auto_name(module, filename, start, end):
                        (None, Counter({("block", name): 1 for name in blocks})),
                }
                assert_state(port, module, None, expected, f"{kind} pair")
                check_variant_blocks(port, db, module, None, f"{kind} pair")

            # Two same-type blocks starting on the same line are adjacent.
            line = line_of(ALWAYS_SAME_LINE, "always_comb y = a;")
            _, blocks = functional_blocks(port, "always_same_line")
            equal(Counter(row["kind"] for row in blocks.values()),
                  Counter({"always_comb": 2}), "same-line always_comb pair")
            expected = {
                auto_name("always_same_line", "always_same_line.sv", line, line):
                    (None, Counter({("block", name): 1 for name in blocks})),
            }
            assert_state(port, "always_same_line", None, expected, "same-line always pair")
            check_variant_blocks(port, db, "always_same_line", None, "same-line always pair")

            # Blank lines, line comments and block comments all break the group.
            for module, filename, count in (
                ("always_blank_break", "always_blank_break.sv", 2),
                ("always_comment_break", "always_comment_break.sv", 2),
                ("always_block_comment_break", "always_block_comment_break.sv", 2),
                ("always_mixed_types", "always_mixed_types.sv", 4),
                ("always_single", "always_single.sv", 1),
            ):
                _, blocks = functional_blocks(port, module)
                equal(sum(1 for row in blocks.values()
                          if row["kind"].startswith("always")), count,
                      f"{module}: functional always blocks")
                assert_state(port, module, None, {}, f"{module} does not group")
                check_variant_blocks(port, db, module, None, f"{module} does not group")
        require(db.is_file(), "adjacent-always checks did not create the database")


# ---------------------------------------------------------------------------
# Generate scopes
# ---------------------------------------------------------------------------

COND_MULTI = """module cond_multi(input logic a, output logic y);
    if (1) begin : active
        leaf u_a(.a(a), .b(y));
        leaf u_b(.a(a), .b());
    end
endmodule
"""
COND_SINGLE = """module cond_single(input logic a, output logic y);
    if (1) begin : only
        leaf u_a(.a(a), .b(y));
    end
endmodule
"""
COND_NESTED = """module cond_nested(input logic a, output logic y);
    if (1) begin : outer
        if (1) begin : inner
            leaf u_a(.a(a), .b(y));
            leaf u_b(.a(a), .b());
        end
    end
endmodule
"""
COND_NESTED_MIXED = """module cond_nested_mixed(input logic a, output logic y);
    if (1) begin : outer
        leaf u_before(.a(a), .b(y));
        if (1) begin : inner
            leaf u_a(.a(a), .b(y));
            leaf u_b(.a(a), .b());
        end
        leaf u_after(.a(a), .b());
    end
endmodule
"""
COND_BOUNDARY = """module cond_boundary(input logic a, output logic y);
    if (1) begin : left leaf u_a(.a(a), .b(y)); leaf u_b(.a(a), .b()); end if (1) begin : right leaf u_c(.a(a), .b(y)); leaf u_d(.a(a), .b()); end
endmodule
"""
GEN_MIXED = """module gen_mixed(input logic a, output logic y, output logic q);
    if (1) begin : mix
        leaf u(.a(a), .b(y));
        assign q = a;
    end
endmodule
"""
SCOPE_BOUNDARY = """module scope_boundary(input logic a, output logic y,
                                    output logic z, output logic w);
    if (1) begin : branch assign y = a; end assign z = a; assign w = a;
endmodule
"""


def test_generate_conditional(executable):
    with tempfile.TemporaryDirectory(prefix="live-schematic-auto-cond-") as directory:
        cwd = Path(directory).resolve()
        files = {
            "leaf.sv": LEAF,
            "cond_multi.sv": COND_MULTI,
            "cond_single.sv": COND_SINGLE,
            "cond_nested.sv": COND_NESTED,
            "cond_nested_mixed.sv": COND_NESTED_MIXED,
            "cond_boundary.sv": COND_BOUNDARY,
            "gen_mixed.sv": GEN_MIXED,
            "scope_boundary.sv": SCOPE_BOUNDARY,
        }
        _, manifest = write_project(cwd, files, list(files))
        db = cwd / "auto.db"
        with service(executable, cwd, manifest, db) as port:
            for module in files:
                get(port, variant_url(module.removesuffix(".sv")))

            # A multi-element branch becomes one block.
            start = line_of(COND_MULTI, "leaf u_a(")
            end = line_of(COND_MULTI, "leaf u_b(")
            expected = {
                auto_name("active", "cond_multi.sv", start, end):
                    (None, Counter({("instance", "active.u_a"): 1,
                                    ("instance", "active.u_b"): 1})),
            }
            rows = assert_state(port, "cond_multi", None, expected, "conditional branch")
            require_every_block_has_at_least_two_members(rows, "conditional branch")
            check_variant_blocks(port, db, "cond_multi", None, "conditional branch")

            # A single element is promoted and creates no block.
            graph, blocks = functional_blocks(port, "cond_single")
            equal(blocks, {}, "the single-element branch has no functional block")
            equal(set(named(graph["instances"], "cond_single instances")), {"only.u_a"},
                  "the single instance is still published")
            assert_state(port, "cond_single", None, {}, "single-element branch")
            check_variant_blocks(port, db, "cond_single", None, "single-element branch")

            # A nested scope with one child block promotes that block: only the
            # inner block exists and it has no parent wrapper.
            start = line_of(COND_NESTED, "leaf u_a(")
            end = line_of(COND_NESTED, "leaf u_b(")
            inner = auto_name("outer.inner", "cond_nested.sv", start, end)
            expected = {
                inner: (None, Counter({("instance", "outer.inner.u_a"): 1,
                                       ("instance", "outer.inner.u_b"): 1})),
            }
            assert_state(port, "cond_nested", None, expected, "nested single child")
            check_variant_blocks(port, db, "cond_nested", None, "nested single child")

            # Nested child block plus direct sibling elements: the child result
            # replaces its declaration position in the outer member sequence.
            before_line = line_of(COND_NESTED_MIXED, "leaf u_before(")
            inner_start = line_of(COND_NESTED_MIXED, "leaf u_a(")
            inner_end = line_of(COND_NESTED_MIXED, "leaf u_b(")
            after_line = line_of(COND_NESTED_MIXED, "leaf u_after(")
            inner = auto_name("outer.inner", "cond_nested_mixed.sv", inner_start, inner_end)
            outer = auto_name("outer", "cond_nested_mixed.sv", before_line, after_line)
            expected = {
                inner: (outer, Counter({("instance", "outer.inner.u_a"): 1,
                                        ("instance", "outer.inner.u_b"): 1})),
                outer: (None, Counter({("instance", "outer.u_before"): 1,
                                       ("logic_block", inner): 1,
                                       ("instance", "outer.u_after"): 1})),
            }
            rows = assert_state(port, "cond_nested_mixed", None, expected, "nested mixed")
            require_every_block_has_at_least_two_members(rows, "nested mixed")
            check_variant_blocks(port, db, "cond_nested_mixed", None, "nested mixed")

            # Two sibling branches on the same source line stay separate: scope
            # membership, not source line equality, decides grouping.
            line = line_of(COND_BOUNDARY, "if (1) begin : left")
            left = auto_name("left", "cond_boundary.sv", line, line)
            right = auto_name("right", "cond_boundary.sv", line, line)
            require(left != right, "the two branches must have distinct names")
            expected = {
                left: (None, Counter({("instance", "left.u_a"): 1,
                                      ("instance", "left.u_b"): 1})),
                right: (None, Counter({("instance", "right.u_c"): 1,
                                       ("instance", "right.u_d"): 1})),
            }
            assert_state(port, "cond_boundary", None, expected, "same-line branches")
            check_variant_blocks(port, db, "cond_boundary", None, "same-line branches")

            # A generate scope can own both an instance and a functional block.
            leaf_line = line_of(GEN_MIXED, "leaf u(")
            assign_line = line_of(GEN_MIXED, "assign q = a;")
            assign_name = block_name_at(port, "gen_mixed", "assign", assign_line)
            expected = {
                auto_name("mix", "gen_mixed.sv", leaf_line, assign_line):
                    (None, Counter({("instance", "mix.u"): 1,
                                    ("block", assign_name): 1})),
            }
            assert_state(port, "gen_mixed", None, expected, "mixed generate members")
            check_variant_blocks(port, db, "gen_mixed", None, "mixed generate members")

            # Top-level adjacent grouping never crosses a generate scope: the
            # branch's single assign is promoted but not merged with the two
            # directly declared top-level assigns on the same source line.
            line = line_of(SCOPE_BOUNDARY, "if (1) begin : branch")
            ordered = ordered_functional_names(db, "scope_boundary", "assign")
            equal(len(ordered), 3, "the scope-boundary fixture publishes three assigns")
            expected = {
                auto_name("scope_boundary", "scope_boundary.sv", line, line):
                    (None, Counter({("block", ordered[1]): 1,
                                    ("block", ordered[2]): 1})),
            }
            assert_state(port, "scope_boundary", None, expected,
                         "top-level grouping stays in the module scope")
            check_variant_blocks(port, db, "scope_boundary", None,
                                 "top-level grouping stays in the module scope")
        require(db.is_file(), "generate-condition checks did not create the database")


LOOP_CHILDREN = """module loop_children(input logic a, output logic y);
    for (genvar i = 0; i < 2; i++) begin : lanes
        leaf u_a(.a(a), .b(y));
        leaf u_b(.a(a), .b());
    end
endmodule
"""
LOOP_SINGLE_ITERS = """module loop_single_iters(input logic a, output logic [1:0] y);
    for (genvar i = 0; i < 2; i++) begin : pts
        leaf u(.a(a), .b(y[i]));
    end
endmodule
"""
LOOP_ONE = """module loop_one(input logic a, output logic y);
    for (genvar i = 0; i < 1; i++) begin : only
        leaf u_a(.a(a), .b(y));
        leaf u_b(.a(a), .b());
    end
endmodule
"""
LOOP_ONE_SINGLE = """module loop_one_single(input logic a, output logic y);
    for (genvar i = 0; i < 1; i++) begin : once
        leaf u(.a(a), .b(y));
    end
endmodule
"""
LOOP_NESTED = """module loop_nested(input logic a, output logic y);
    for (genvar i = 0; i < 2; i++) begin : outer
        for (genvar j = 0; j < 2; j++) begin : inner
            leaf u_a(.a(a), .b(y));
            leaf u_b(.a(a), .b());
        end
    end
endmodule
"""
LOOP_MIXED = """module loop_mixed(input logic a, output logic [1:0] y);
    for (genvar i = 0; i < 2; i++) begin : pts
        if (i == 0) begin : multi
            leaf u_a(.a(a), .b(y[0]));
            leaf u_b(.a(a), .b(y[1]));
        end else begin : single
            leaf u_c(.a(a), .b(y[0]));
        end
    end
endmodule
"""


def test_generate_for(executable):
    with tempfile.TemporaryDirectory(prefix="live-schematic-auto-for-") as directory:
        cwd = Path(directory).resolve()
        files = {
            "leaf.sv": LEAF,
            "loop_children.sv": LOOP_CHILDREN,
            "loop_single_iters.sv": LOOP_SINGLE_ITERS,
            "loop_one.sv": LOOP_ONE,
            "loop_one_single.sv": LOOP_ONE_SINGLE,
            "loop_nested.sv": LOOP_NESTED,
            "loop_mixed.sv": LOOP_MIXED,
        }
        _, manifest = write_project(cwd, files, list(files))
        db = cwd / "auto.db"
        with service(executable, cwd, manifest, db) as port:
            for module in files:
                get(port, variant_url(module.removesuffix(".sv")))

            # Every iteration forms its own child block; the outer loop block
            # owns the two child blocks.
            start = line_of(LOOP_CHILDREN, "leaf u_a(")
            end = line_of(LOOP_CHILDREN, "leaf u_b(")
            outer = auto_name("lanes", "loop_children.sv", start, end)
            child0 = auto_name("lanes[0]", "loop_children.sv", start, end)
            child1 = auto_name("lanes[1]", "loop_children.sv", start, end)
            expected = {
                child0: (outer, Counter({("instance", "lanes[0].u_a"): 1,
                                         ("instance", "lanes[0].u_b"): 1})),
                child1: (outer, Counter({("instance", "lanes[1].u_a"): 1,
                                         ("instance", "lanes[1].u_b"): 1})),
                outer: (None, Counter({("logic_block", child0): 1,
                                       ("logic_block", child1): 1})),
            }
            rows = assert_state(port, "loop_children", None, expected, "loop child blocks")
            require_every_block_has_at_least_two_members(rows, "loop child blocks")
            check_variant_blocks(port, db, "loop_children", None, "loop child blocks")

            # Single-element iterations are promoted into the outer loop block.
            line = line_of(LOOP_SINGLE_ITERS, "leaf u(")
            expected = {
                auto_name("pts", "loop_single_iters.sv", line, line):
                    (None, Counter({("instance", "pts[0].u"): 1,
                                    ("instance", "pts[1].u"): 1})),
            }
            assert_state(port, "loop_single_iters", None, expected,
                         "single-element iterations aggregate")
            check_variant_blocks(port, db, "loop_single_iters", None,
                                 "single-element iterations aggregate")

            # One iteration containing a multi-element body yields only the
            # iteration block: no redundant outer wrapper.
            start = line_of(LOOP_ONE, "leaf u_a(")
            end = line_of(LOOP_ONE, "leaf u_b(")
            expected = {
                auto_name("only[0]", "loop_one.sv", start, end):
                    (None, Counter({("instance", "only[0].u_a"): 1,
                                    ("instance", "only[0].u_b"): 1})),
            }
            assert_state(port, "loop_one", None, expected, "single-iteration loop")
            check_variant_blocks(port, db, "loop_one", None, "single-iteration loop")

            # One iteration with one element creates nothing at all.
            graph, _ = functional_blocks(port, "loop_one_single")
            equal(set(named(graph["instances"], "loop_one_single instances")),
                  {"once[0].u"}, "the single-iteration instance is published")
            assert_state(port, "loop_one_single", None, {}, "single-element loop")
            check_variant_blocks(port, db, "loop_one_single", None, "single-element loop")

            # Nested loops aggregate bottom-up at every level.
            start = line_of(LOOP_NESTED, "leaf u_a(")
            end = line_of(LOOP_NESTED, "leaf u_b(")
            inner = {i: auto_name(f"outer[{i}].inner", "loop_nested.sv", start, end)
                     for i in range(2)}
            outer_name = auto_name("outer", "loop_nested.sv", start, end)
            expected = {
                outer_name: (None, Counter({("logic_block", inner[0]): 1,
                                            ("logic_block", inner[1]): 1})),
            }
            for i in range(2):
                iteration_blocks = {
                    j: auto_name(f"outer[{i}].inner[{j}]", "loop_nested.sv", start, end)
                    for j in range(2)
                }
                expected[inner[i]] = (outer_name, Counter(
                    {("logic_block", iteration_blocks[j]): 1 for j in range(2)}))
                for j in range(2):
                    expected[iteration_blocks[j]] = (inner[i], Counter({
                        ("instance", f"outer[{i}].inner[{j}].u_a"): 1,
                        ("instance", f"outer[{i}].inner[{j}].u_b"): 1,
                    }))
            rows = assert_state(port, "loop_nested", None, expected, "nested loops")
            equal(len(rows), 7, "nested-loop block count")
            require_every_block_has_at_least_two_members(rows, "nested loops")
            check_variant_blocks(port, db, "loop_nested", None, "nested loops")

            # A loop mixes a promoted iteration child block with a promoted
            # single-element iteration: the outer block owns both kinds.
            start = line_of(LOOP_MIXED, "leaf u_a(")
            child_end = line_of(LOOP_MIXED, "leaf u_b(")
            single_line = line_of(LOOP_MIXED, "leaf u_c(")
            multi = auto_name("pts[0].multi", "loop_mixed.sv", start, child_end)
            outer = auto_name("pts", "loop_mixed.sv", start, single_line)
            expected = {
                multi: (outer, Counter({("instance", "pts[0].multi.u_a"): 1,
                                        ("instance", "pts[0].multi.u_b"): 1})),
                outer: (None, Counter({("logic_block", multi): 1,
                                       ("instance", "pts[1].single.u_c"): 1})),
            }
            assert_state(port, "loop_mixed", None, expected, "mixed loop aggregation")
            check_variant_blocks(port, db, "loop_mixed", None, "mixed loop aggregation")
        require(db.is_file(), "generate-for checks did not create the database")


# ---------------------------------------------------------------------------
# Names
# ---------------------------------------------------------------------------

# A generate scope and a top-level adjacent group can produce the same base
# name: both use scope path ``g``, file ``dup_collision.sv`` and line 2.  The
# generate block is created first, so the top-level group takes the `` #2``
# suffix deterministically.
DUP_COLLISION = """module g(input logic a, output logic y, output logic z);
    for (genvar i = 0; i < 2; i++) begin : g leaf u(.a(a), .b()); end assign y = a; assign z = a;
endmodule
"""
UNNAMED_GEN = """module unnamed_gen(input logic a, output logic y);
    if (1) begin
        leaf u_a(.a(a), .b(y));
        leaf u_b(.a(a), .b());
    end
endmodule
"""
HEADER_MODS = """module header_mod(input logic a, output logic y);
    if (1) begin : active
        leaf u_a(.a(a), .b(y));
        leaf u_b(.a(a), .b());
    end
endmodule
"""
HEADER_TOP = """`include "hdr_mods.svh"
module header_top(input logic a, output logic y);
    header_mod u_mod(.a(a), .y(y));
endmodule
"""
TOP_GROUP = """module top_group(input logic a, output logic y, output logic z);
    assign y = a;
    assign z = a;
endmodule
"""


def test_naming(executable):
    with tempfile.TemporaryDirectory(prefix="live-schematic-auto-names-") as directory:
        cwd = Path(directory).resolve()
        files = {
            "leaf.sv": LEAF,
            "dup_collision.sv": DUP_COLLISION,
            "unnamed_gen.sv": UNNAMED_GEN,
            "inc/hdr_mods.svh": HEADER_MODS,
            "header_top.sv": HEADER_TOP,
            "top_group.sv": TOP_GROUP,
        }
        _, manifest = write_project(
            cwd, files,
            ["+incdir+inc", "leaf.sv", "dup_collision.sv", "unnamed_gen.sv", "header_top.sv",
             "top_group.sv"])
        db = cwd / "auto.db"
        with service(executable, cwd, manifest, db) as port:
            for name in ("g", "unnamed_gen", "header_top", "top_group"):
                get(port, variant_url(name))

            # The generate block and the top-level assign group collide on the
            # base name; each gets its complete membership and a unique name.
            line = line_of(DUP_COLLISION, "for (genvar")
            ordered = ordered_functional_names(db, "g", "assign")
            equal(len(ordered), 2, "the bumping fixture publishes two assigns")
            base = auto_name("g", "dup_collision.sv", line, line)
            expected = {
                base: (None, Counter({("instance", "g[0].u"): 1,
                                      ("instance", "g[1].u"): 1})),
                f"{base} #2": (None, Counter({("block", ordered[0]): 1,
                                              ("block", ordered[1]): 1})),
            }
            rows = assert_state(port, "g", None, expected, "duplicate names")
            equal(sorted(row["name"] for row in rows), sorted([base, f"{base} #2"]),
                  "duplicate names are made unique in creation order")
            check_variant_blocks(port, db, "g", None, "duplicate names")

            # An unnamed generate uses the Slang-generated path; the name still
            # follows the instance prefix and the leaf line range.
            graph, _ = functional_blocks(port, "unnamed_gen")
            instances = named(graph["instances"], "unnamed_gen instances")
            matches = [name for name in instances if name.endswith(".u_a")]
            equal(len(matches), 1, "the unnamed generate instance prefix")
            prefix = matches[0].removesuffix(".u_a")
            require(re.fullmatch(r"genblk\d+", prefix),
                    f"the unnamed generate path is Slang-generated, got {prefix!r}")
            start = line_of(UNNAMED_GEN, "leaf u_a(")
            end = line_of(UNNAMED_GEN, "leaf u_b(")
            expected = {
                auto_name(prefix, "unnamed_gen.sv", start, end):
                    (None, Counter({("instance", f"{prefix}.u_a"): 1,
                                    ("instance", f"{prefix}.u_b"): 1})),
            }
            assert_state(port, "unnamed_gen", None, expected, "unnamed generate")
            check_variant_blocks(port, db, "unnamed_gen", None, "unnamed generate")

            # A module declared in an included header names its automatic
            # block after that header's basename and line range.  The generate
            # header and end lines are excluded; only the leaf instance lines
            # are in the range.  (A header cannot mix module-item leaves into
            # another module: headers are parsed as their own design units.)
            start = line_of(HEADER_MODS, "leaf u_a(")
            end = line_of(HEADER_MODS, "leaf u_b(")
            expected = {
                auto_name("active", "hdr_mods.svh", start, end):
                    (None, Counter({("instance", "active.u_a"): 1,
                                    ("instance", "active.u_b"): 1})),
            }
            assert_state(port, "header_mod", None, expected,
                         "header file basename and leaf line range")
            check_variant_blocks(port, db, "header_mod", None,
                                 "header file basename and leaf line range")

            # A top-level adjacent group is named after the module.
            start = line_of(TOP_GROUP, "assign y = a;")
            end = line_of(TOP_GROUP, "assign z = a;")
            _, blocks = functional_blocks(port, "top_group")
            expected = {
                auto_name("top_group", "top_group.sv", start, end):
                    (None, Counter({("block", name): 1 for name in blocks})),
            }
            assert_state(port, "top_group", None, expected, "top-level module name")
            check_variant_blocks(port, db, "top_group", None, "top-level module name")
        require(db.is_file(), "naming checks did not create the database")


# ---------------------------------------------------------------------------
# First-publish semantics
# ---------------------------------------------------------------------------

REUSE = """module reuse(input logic a, output logic y, output logic z);
    logic mid;
    assign mid = a;
    assign y = mid;
    assign z = mid;
    for (genvar i = 0; i < 2; i++) begin : lanes
        leaf u_a(.a(a), .b(y));
        leaf u_b(.a(a), .b(z));
    end
endmodule
"""


def test_first_publish_semantics(executable):
    """Reparse keeps ids, names and user edits; deleted blocks stay deleted."""
    with tempfile.TemporaryDirectory(prefix="live-schematic-auto-reparse-") as directory:
        cwd = Path(directory).resolve()
        files = {"leaf.sv": LEAF, "reuse.sv": REUSE}
        paths, manifest = write_project(cwd, files, ["leaf.sv", "reuse.sv"])
        source = paths["reuse.sv"]
        db = cwd / "auto.db"
        assign_start = line_of(REUSE, "assign mid = a;")
        assign_end = line_of(REUSE, "assign z = mid;")
        loop_start = line_of(REUSE, "leaf u_a(")
        loop_end = line_of(REUSE, "leaf u_b(")
        assign_auto = auto_name("reuse", "reuse.sv", assign_start, assign_end)
        lanes_outer = auto_name("lanes", "reuse.sv", loop_start, loop_end)
        lanes0 = auto_name("lanes[0]", "reuse.sv", loop_start, loop_end)
        lanes1 = auto_name("lanes[1]", "reuse.sv", loop_start, loop_end)

        with service(executable, cwd, manifest, db) as port:
            warm(port, "reuse")
            assign_names = ordered_functional_names(db, "reuse", "assign")
            equal(len(assign_names), 3, "the fixture publishes three assign blocks")
            initial = {
                assign_auto: (None, Counter({("block", name): 1 for name in assign_names})),
                lanes0: (lanes_outer, Counter({("instance", "lanes[0].u_a"): 1,
                                               ("instance", "lanes[0].u_b"): 1})),
                lanes1: (lanes_outer, Counter({("instance", "lanes[1].u_a"): 1,
                                               ("instance", "lanes[1].u_b"): 1})),
                lanes_outer: (None, Counter({("logic_block", lanes0): 1,
                                             ("logic_block", lanes1): 1})),
            }
            rows = assert_state(port, "reuse", None, initial, "first publish")
            require_every_block_has_at_least_two_members(rows, "first publish")
            ids = {row["name"]: row["id"] for row in rows}
            require(len(set(ids.values())) == len(ids), "first-publish block ids are distinct")
            # The leaf module has one assign and no automatic block.
            assert_state(port, "leaf", None, {}, "leaf has no automatic block")
            check_variant_blocks(port, db, "reuse", None, "first publish")
            check_variant_blocks(port, db, "leaf", None, "first publish")

            # Automatic blocks are ordinary logic blocks: rename one and keep
            # only one of its members, delete a child auto block.
            patch_block(port, "reuse", ids[assign_auto], {"name": "custom_assigns"})
            put_members(port, "reuse", ids[assign_auto],
                        [{"kind": "block", "name": assign_names[0]}])
            delete_block(port, "reuse", ids[lanes0])
            equal(dangling_logic_refs(db, ids[lanes0]), 0,
                  "deleting an automatic child block leaves no references")

            edited = {
                "custom_assigns": (None, Counter({("block", assign_names[0]): 1})),
                lanes1: (lanes_outer, Counter({("instance", "lanes[1].u_a"): 1,
                                               ("instance", "lanes[1].u_b"): 1})),
                lanes_outer: (None, Counter({("logic_block", lanes1): 1,
                                             ("instance", "lanes[0].u_a"): 1,
                                             ("instance", "lanes[0].u_b"): 1})),
            }
            rows = assert_state(port, "reuse", None, edited, "after user edits")
            edited_ids = {row["name"]: row["id"] for row in rows}
            equal(edited_ids["custom_assigns"], ids[assign_auto],
                  "renaming an automatic block keeps its id")
            equal(edited_ids[lanes_outer], ids[lanes_outer],
                  "deleting a sibling automatic block keeps the outer id")
            equal(edited_ids[lanes1], ids[lanes1], "the surviving child keeps its id")
            require(lanes0 not in edited_ids, "the deleted automatic block stays deleted")
            check_variant_blocks(port, db, "reuse", None, "after user edits")

        # A republish after a source-range shift keeps every saved id and name,
        # re-resolves the remaining members, and does not recreate the deleted
        # automatic block or regroup the edited one.
        shifted = "// Shift every source range by one line.\n" + REUSE
        advance_mtime(source, shifted)

        def after_shift(port):
            warm(port, "reuse")
            rows = assert_state(port, "reuse", None, edited, "after shifted reparse")
            after_ids = {row["name"]: row["id"] for row in rows}
            equal(after_ids, edited_ids, "the shifted reparse keeps every id and name")
            graph, blocks = functional_blocks(port, "reuse")
            lines = sorted(row["source"]["start_line"] for row in blocks.values()
                           if row["kind"] == "assign")
            equal(lines, [assign_start + 1, assign_start + 2, assign_start + 3],
                  "the shifted reparse really republished the assign source ranges")
            check_variant_blocks(port, db, "reuse", None, "after shifted reparse")

        restart(executable, cwd, manifest, db, after_shift)

        # A pure mtime change (same content) also reparses the existing variant
        # without touching the logic blocks.
        previous = {
            path: mtime for name, _, path, mtime in query(db, """
                SELECT m.name, m.parameters, f.path, i.mtime FROM module_inputs i
                JOIN modules m ON m.id = i.module_id
                JOIN source_files f ON f.id = i.file_id
                WHERE m.name = 'reuse'
            """)
        }
        advance_mtime(source, shifted)

        def after_touch(port):
            warm(port, "reuse")
            rows = assert_state(port, "reuse", None, edited, "after mtime-only reparse")
            equal({row["name"]: row["id"] for row in rows}, edited_ids,
                  "an mtime-only reparse keeps every id and name")
            recorded = {
                path: mtime for name, _, path, mtime in query(db, """
                    SELECT m.name, m.parameters, f.path, i.mtime FROM module_inputs i
                    JOIN modules m ON m.id = i.module_id
                    JOIN source_files f ON f.id = i.file_id
                    WHERE m.name = 'reuse'
                """)
            }
            stored_mtime = query(db, "SELECT mtime FROM source_files WHERE path = ?",
                                 (str(source.resolve()),))
            equal(len(stored_mtime), 1, "the source keeps one snapshot row")
            equal(recorded.get(str(source.resolve())), stored_mtime[0][0],
                  "the mtime-only reparse records the source's current mtime")
            require(recorded.get(str(source.resolve())) != previous.get(str(source.resolve())),
                    "the mtime-only reparse really moved the recorded mtime")
            check_variant_blocks(port, db, "reuse", None, "after mtime-only reparse")

        restart(executable, cwd, manifest, db, after_touch)
        require(db.is_file(), "first-publish checks did not create the database")


WIPED = """module wiped(input logic a, output logic y, output logic z);
    assign y = a;
    assign z = a;
endmodule
"""


def test_existing_variant_no_recreation(executable):
    """A variant whose logic blocks were all deleted is not regrouped."""
    with tempfile.TemporaryDirectory(prefix="live-schematic-auto-wiped-") as directory:
        cwd = Path(directory).resolve()
        files = {"wiped.sv": WIPED}
        paths, manifest = write_project(cwd, files, ["wiped.sv"])
        source = paths["wiped.sv"]
        db = cwd / "auto.db"
        start = line_of(WIPED, "assign y = a;")
        end = line_of(WIPED, "assign z = a;")
        auto = auto_name("wiped", "wiped.sv", start, end)

        with service(executable, cwd, manifest, db) as port:
            warm(port, "wiped")
            assign_names = ordered_functional_names(db, "wiped", "assign")
            expected = {auto: (None, Counter({("block", name): 1 for name in assign_names}))}
            rows = assert_state(port, "wiped", None, expected, "fresh variant")
            delete_block(port, "wiped", rows[0]["id"])
            check_variant_blocks(port, db, "wiped", None, "all blocks deleted")
            equal(block_list(port, "wiped"), [], "the variant keeps no logic block")
            module_id = variant_id(db, "wiped")
            equal(query(db, "SELECT COUNT(*) FROM logic_blocks WHERE module_id = ?",
                        (module_id,)), [(0,)], "the variant stores no logic block row")
            equal(query(db, "SELECT COUNT(*) FROM logic_block_members k "
                            "JOIN logic_blocks l ON l.id = k.logic_block_id "
                            "WHERE l.module_id = ?", (module_id,)), [(0,)],
                  "the variant stores no logic-block member row")

        def still_wiped(port, label):
            warm(port, "wiped")
            rows = check_variant_blocks(port, db, "wiped", None, label)[0]
            equal(rows, [], f"{label}: the deleted automatic block is not recreated")
            graph = get(port, variant_url("wiped"))
            equal(set(named(graph["blocks"], f"{label} functional blocks")),
                  set(assign_names), "the functional blocks themselves survive")

        # Restart over the unchanged disk.
        restart(executable, cwd, manifest, db, lambda port: still_wiped(port, "restart"))
        # A real same-content reparse triggered by a new mtime.
        advance_mtime(source, WIPED)
        restart(executable, cwd, manifest, db,
                lambda port: still_wiped(port, "mtime-only reparse"))
        # A content change that shifts every source range.
        shifted = "// Shift every source range.\n" + WIPED
        advance_mtime(source, shifted)

        def shifted_check(port):
            still_wiped(port, "content reparse")
            graph = get(port, variant_url("wiped"))
            blocks = named(graph["blocks"], "wiped functional blocks")
            equal(sorted(row["source"]["start_line"] for row in blocks.values()),
                  [start + 1, end + 1],
                  "the content reparse really republished the shifted source ranges")

        restart(executable, cwd, manifest, db, shifted_check)
        require(db.is_file(), "no-recreation checks did not create the database")


UNIT = """module unit #(
    parameter int N = 2
) (
    input logic a,
    output logic y
);
    for (genvar i = 0; i < N; i++) begin : lanes
        leaf u(.a(a), .b(y));
    end
endmodule
"""
TOP_PARAM = """module top(input logic a, output logic y);
    unit u_def(.a(a), .y(y));
    unit #(.N(3)) u_three(.a(a), .y(y));
endmodule
"""
TOP_PARAM_WIDE = """module top(input logic a, output logic y);
    unit u_def(.a(a), .y(y));
    unit #(.N(3)) u_three(.a(a), .y(y));
    unit #(.N(1)) u_one(.a(a), .y(y));
    unit #(.N(4)) u_four(.a(a), .y(y));
endmodule
"""


def test_parameter_variant_isolation(executable):
    """Each parameter variant owns its automatic blocks; new variants get new ones."""
    with tempfile.TemporaryDirectory(prefix="live-schematic-auto-params-") as directory:
        cwd = Path(directory).resolve()
        files = {"leaf.sv": LEAF, "unit.sv": UNIT, "top.sv": TOP_PARAM}
        paths, manifest = write_project(cwd, files, ["leaf.sv", "unit.sv", "top.sv"])
        source = paths["top.sv"]
        db = cwd / "auto.db"
        line = line_of(UNIT, "leaf u(")
        auto = auto_name("lanes", "unit.sv", line, line)
        three_parameters = {"N": "3"}

        def unit_state(members):
            return {auto: (None, Counter({("instance", name): 1 for name in members}))}

        with service(executable, cwd, manifest, db) as port:
            warm(port, "top")
            equal(query(db, "SELECT parameters FROM modules WHERE name = 'unit' "
                            "ORDER BY parameters"),
                  [('{"N":"2"}',), ('{"N":"3"}',)], "the closure publishes two unit variants")
            assert_state(port, "top", None, {}, "top has no automatic block")
            assert_state(port, "leaf", None, {}, "leaf has no automatic block")
            default_rows = assert_state(
                port, "unit", None, unit_state(["lanes[0].u", "lanes[1].u"]),
                "default unit variant")
            three_rows = assert_state(
                port, "unit", three_parameters,
                unit_state(["lanes[0].u", "lanes[1].u", "lanes[2].u"]),
                "N=3 unit variant")
            equal(default_rows[0]["name"], auto, "the default variant block name")
            equal(three_rows[0]["name"], auto, "the N=3 variant block name")
            require(default_rows[0]["id"] != three_rows[0]["id"],
                    "the same block name in two variants uses distinct ids")
            default_id = default_rows[0]["id"]
            three_id = three_rows[0]["id"]
            check_variant_blocks(port, db, "unit", None, "default unit variant")
            check_variant_blocks(port, db, "unit", three_parameters, "N=3 unit variant")

            patch_block(port, "unit", default_id, {"name": "custom_lanes"})
            delete_block(port, "unit", three_id, three_parameters)
            renamed = {"custom_lanes": (None, Counter({("instance", "lanes[0].u"): 1,
                                                       ("instance", "lanes[1].u"): 1}))}
            assert_state(port, "unit", None, renamed, "renamed default variant")
            assert_state(port, "unit", three_parameters, {}, "deleted N=3 block")
            check_variant_blocks(port, db, "unit", None, "renamed default variant")
            check_variant_blocks(port, db, "unit", three_parameters, "deleted N=3 block")

        # The same disk on restart keeps each variant's own state.
        def unchanged(port):
            warm(port, "top")
            rows = assert_state(port, "unit", None, renamed, "restart default variant")
            equal(rows[0]["id"], default_id, "restart keeps the renamed default block id")
            assert_state(port, "unit", three_parameters, {}, "restart N=3 variant")
            check_variant_blocks(port, db, "unit", None, "restart default variant")
            check_variant_blocks(port, db, "unit", three_parameters, "restart N=3 variant")

        restart(executable, cwd, manifest, db, unchanged)

        # Editing the top adds two brand-new variants: N=1 has no automatic
        # block (one iteration, one element), N=4 gets a fresh block whose id
        # is isolated from every earlier variant.
        advance_mtime(source, TOP_PARAM_WIDE)

        def widened(port):
            warm(port, "top")
            equal(query(db, "SELECT parameters FROM modules WHERE name = 'unit' "
                            "ORDER BY parameters"),
                  [('{"N":"1"}',), ('{"N":"2"}',), ('{"N":"3"}',), ('{"N":"4"}',)],
                  "the edited top publishes the new unit variants")
            rows = assert_state(port, "unit", None, renamed,
                                "existing default variant after top edit")
            equal(rows[0]["id"], default_id,
                  "the existing variant keeps its renamed block id across the top edit")
            assert_state(port, "unit", three_parameters, {},
                         "the deleted N=3 block stays deleted")
            assert_state(port, "unit", {"N": "1"}, {}, "the N=1 variant has no block")
            four_rows = assert_state(
                port, "unit", {"N": "4"},
                unit_state(["lanes[0].u", "lanes[1].u", "lanes[2].u", "lanes[3].u"]),
                "the fresh N=4 variant")
            require(four_rows[0]["id"] not in (default_id, three_id),
                    "the fresh variant's block gets a new id")
            require(four_rows[0]["name"] == auto,
                    "the fresh variant's block uses the variant-local name")
            for parameters in (None, {"N": "1"}, {"N": "3"}, {"N": "4"}):
                check_variant_blocks(port, db, "unit", parameters,
                                     f"variant {parameters or 'default'}")
            assert_state(port, "top", None, {}, "top still has no automatic block")
            check_variant_blocks(port, db, "top", None, "top after edit")

        restart(executable, cwd, manifest, db, widened)
        require(db.is_file(), "parameter-variant checks did not create the database")


# ---------------------------------------------------------------------------
# Publish failure rollback
# ---------------------------------------------------------------------------

BLOCKS_A = """module blocks_a(input logic a, output logic y, output logic z);
    assign y = a;
    assign z = a;
endmodule
"""
LOOP_B = """module loop_b(input logic a, output logic y);
    for (genvar i = 0; i < 2; i++) begin : lanes
        leaf u(.a(a), .b(y));
    end
endmodule
"""
LOOP_C = """module loop_c(input logic a, output logic y);
    for (genvar i = 0; i < 2; i++) begin : cells
        leaf u(.a(a), .b(y));
    end
endmodule
"""


def install_trigger(db, name, table):
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute(f"""
            CREATE TRIGGER {name} BEFORE INSERT ON {table}
            BEGIN
                SELECT RAISE(ABORT, 'fixture auto logic block write failure');
            END
        """)


def drop_trigger(db, name):
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute(f"DROP TRIGGER {name}")


def test_publish_failure_rollback(executable):
    """A failing automatic-block write rolls back the whole first publish."""
    with tempfile.TemporaryDirectory(prefix="live-schematic-auto-rollback-") as directory:
        cwd = Path(directory).resolve()
        files = {
            "leaf.sv": LEAF,
            "blocks_a.sv": BLOCKS_A,
            "loop_b.sv": LOOP_B,
        }
        _, manifest = write_project(cwd, files, list(files))
        db = cwd / "auto.db"
        loop_b_line = line_of(LOOP_B, "leaf u(")
        loop_b_name = auto_name("lanes", "loop_b.sv", loop_b_line, loop_b_line)
        blocks_a_start = line_of(BLOCKS_A, "assign y = a;")
        blocks_a_end = line_of(BLOCKS_A, "assign z = a;")
        blocks_a_name = auto_name("blocks_a", "blocks_a.sv", blocks_a_start, blocks_a_end)

        # Seed one published module so the failed publishes below have
        # committed state they must not damage.
        with service(executable, cwd, manifest, db) as port:
            warm(port, "loop_b")
            seed_expected = {
                loop_b_name: (None, Counter({("instance", "lanes[0].u"): 1,
                                             ("instance", "lanes[1].u"): 1})),
            }
            assert_state(port, "loop_b", None, seed_expected, "seed publish")

        # Failure while inserting the automatic block row itself.
        install_trigger(db, "fail_auto_block", "logic_blocks")
        try:
            with service(executable, cwd, manifest, db) as port:
                before = snapshot(db)
                body = expect_error(port, db, "GET", variant_url("blocks_a"), None, 500,
                                    "automatic logic-block insert failure")
                equal(body, {"error": "query failed"},
                      "the automatic-block write failure uses the fixed 500 body")
                equal(snapshot(db), before,
                      "a failed automatic-block insert rolls the whole publish back")
                equal(query(db, "SELECT COUNT(*) FROM modules WHERE name = 'blocks_a'"), [(0,)],
                      "the failed first publish leaves no module variant row")
                equal(query(db, "SELECT COUNT(*) FROM logic_blocks l "
                                "JOIN modules m ON m.id = l.module_id "
                                "WHERE m.name = 'blocks_a'"), [(0,)],
                      "the failed first publish leaves no automatic block row")
                assert_state(port, "loop_b", None, seed_expected,
                             "existing auto block after failed publish")
        finally:
            drop_trigger(db, "fail_auto_block")

        with service(executable, cwd, manifest, db) as port:
            warm(port, "blocks_a")
            assign_names = ordered_functional_names(db, "blocks_a", "assign")
            expected = {
                blocks_a_name: (None, Counter({("block", name): 1 for name in assign_names})),
            }
            assert_state(port, "blocks_a", None, expected, "retry after logic_blocks failure")
            assert_state(port, "loop_b", None, seed_expected,
                         "seed module after the logic_blocks retry")
            check_variant_blocks(port, db, "blocks_a", None, "retry after logic_blocks failure")
            check_variant_blocks(port, db, "loop_b", None, "seed module")

        require(db.is_file(), "logic_blocks rollback check did not create the database")

    # A second, clean database isolates the member-row failure: there are no
    # saved logic blocks whose rebinding could trigger it first, so the error
    # can only come from inserting an automatic block's members.  The block row
    # inserted earlier in the same transaction must roll back with the publish.
    with tempfile.TemporaryDirectory(prefix="live-schematic-auto-member-rollback-") as directory:
        cwd = Path(directory).resolve()
        files = {"leaf.sv": LEAF, "loop_c.sv": LOOP_C}
        _, manifest = write_project(cwd, files, list(files))
        db = cwd / "auto.db"
        loop_c_line = line_of(LOOP_C, "leaf u(")
        loop_c_name = auto_name("cells", "loop_c.sv", loop_c_line, loop_c_line)

        # Create the schema with an empty start, then install the trigger.
        with service(executable, cwd, manifest, db):
            equal(query(db, "SELECT COUNT(*) FROM modules"), [(0,)],
                  "the clean rollback fixture publishes nothing at start-up")
        install_trigger(db, "fail_auto_member", "logic_block_members")
        try:
            with service(executable, cwd, manifest, db) as port:
                before = snapshot(db)
                body = expect_error(port, db, "GET", variant_url("loop_c"), None, 500,
                                    "automatic logic-block member insert failure")
                equal(body, {"error": "query failed"},
                      "the automatic-member write failure uses the fixed 500 body")
                equal(snapshot(db), before,
                      "a failed automatic-member insert rolls the whole publish back")
                equal(query(db, "SELECT COUNT(*) FROM modules WHERE name = 'loop_c'"), [(0,)],
                      "the member failure leaves no module variant row")
                equal(query(db, "SELECT COUNT(*) FROM logic_blocks l "
                                "JOIN modules m ON m.id = l.module_id "
                                "WHERE m.name = 'loop_c'"), [(0,)],
                      "the member failure rolls back the automatic block row")
                equal(query(db, "SELECT COUNT(*) FROM instances i JOIN modules m "
                                "ON m.id = i.module_id WHERE m.name = 'loop_c'"), [(0,)],
                      "the member failure rolls back the analysed instance rows")
        finally:
            drop_trigger(db, "fail_auto_member")

        with service(executable, cwd, manifest, db) as port:
            warm(port, "loop_c")
            expected = {
                loop_c_name: (None, Counter({("instance", "cells[0].u"): 1,
                                             ("instance", "cells[1].u"): 1})),
            }
            assert_state(port, "loop_c", None, expected, "retry after member failure")
            check_variant_blocks(port, db, "loop_c", None, "retry after member failure")
        require(db.is_file(), "rollback checks did not create the database")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--executable", required=True, type=Path)
    executable = parser.parse_args().executable.resolve()
    test_adjacent_assigns(executable)
    test_adjacent_always(executable)
    test_generate_conditional(executable)
    test_generate_for(executable)
    test_naming(executable)
    test_first_publish_semantics(executable)
    test_existing_variant_no_recreation(executable)
    test_parameter_variant_isolation(executable)
    test_publish_failure_rollback(executable)
    print("backend automatic logic block tests passed")


if __name__ == "__main__":
    main()
