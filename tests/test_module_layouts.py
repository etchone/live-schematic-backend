#!/usr/bin/env python3
"""Exercise the module-variant layout document API.

A layout is one opaque whole-canvas document per module variant, stored in
``module_layouts`` keyed by ``(module_name, parameters)`` with no foreign key to
the analysis tables.  The API reads the document through ``GET
/api/modules/<name>/layout`` and through the top-level ``layout`` field of
``GET /api/modules/<name>``, and replaces it wholesale through ``PUT
/api/modules/<name>/layout``.

Every assertion compares concrete values: the decoded document from both read
paths, the raw ``module_layouts`` rows, the parsed graph around the document,
the RTL and v-list bytes plus mtimes, or the complete SQLite dump before and
after a rejected request.  The point of the node is the core check: a parameter
variant that disappears when its instance is deleted keeps its document in the
table, and reads back verbatim once the instance returns.

The size checks cover the whole-document path end to end: a document of at
least 1 MiB is stored and served back through both read paths and through the
SQLite text, while a body over the provisional 16 MiB request limit is rejected
with 413 before any row can move.

Run directly or under CTest; ``test_module_layouts`` registers it.
"""
from __future__ import annotations

import argparse
from contextlib import closing
import hashlib
from http.client import HTTPConnection
import json
from pathlib import Path
import sqlite3
import tempfile
from urllib.parse import quote, urlencode

from test_logic_blocks import request
from test_reparse import advance_mtime, restart
from test_startup_query import (SCHEMA_VERSION, equal, get, named, require, service,
                                snapshot, warm)


GRAPH = "/api/modules/"

LEAF = """module leaf #(
    parameter int W = 8
) (
    input logic [W-1:0] a,
    output logic [W-1:0] b
);
    assign b = a;
endmodule
"""
# ``u_wide`` elaborates the default W=8 leaf variant.  ``u_narrow``'s parameter
# override is the instance the core check deletes, which retires the W=4 variant
# without touching any other variant.
TOP = """module top(input logic clk, input logic [1:0] in, output logic [1:0] out);
    logic [1:0] mid;
    leaf u_wide(.a(mid), .b());
    leaf #(.W(4)) u_narrow();
    always_ff @(posedge clk) mid[0] <= in[0];
    assign out = mid;
endmodule
"""
NARROW_INSTANCE = "    leaf #(.W(4)) u_narrow();\n"
require(NARROW_INSTANCE in TOP, "the core fixture must instantiate the W=4 leaf")
TOP_WITHOUT_NARROW = TOP.replace(NARROW_INSTANCE, "")
require(TOP_WITHOUT_NARROW != TOP, "the core fixture must be able to retire the W=4 instance")

TOP_INSTANCES = {"u_wide", "u_narrow"}
DEFAULT_LEAF = {"W": "8"}
NARROW_LEAF = {"W": "4"}
TOP_JSON = "{}"
NARROW_JSON = '{"W":"4"}'
DEFAULT_JSON = '{"W":"8"}'

# A document with every JSON shape the backend must not interpret: nested
# objects, arrays of unlike element types, numbers, booleans, null, Unicode in
# keys and values, and empty containers.
DOCUMENT = {
    "version": 3,
    "canvas": {"zoom": 0.75, "offset": [-120, 64], "grid": {"major": 16, "minor": 4}},
    "nodes": [
        {"id": "u_wide", "at": [10, 20], "size": {"w": 90.5, "h": 44}, "pinned": True},
        {"id": "u_narrow", "at": [-3, 0], "size": None, "tags": ["async", "reset_n", None]},
    ],
    "wires": [{"from": ["u_wide", "b"], "to": {"instance": "u_narrow", "port": "a"},
               "points": [[0, 0], [12.5, -7], [12.5, 40]]}],
    "labels": {"title": "顶层画布 · <&> \"quoted\" \n tab\t", "键": ["值", ""]},
    "empty_object": {},
    "empty_array": [],
    "integer": -987654321,
    "boolean": False,
    "null": None,
}
REPLACEMENT = {"kind": "replacement", "nodes": [], "note": "the old fields must not survive"}
THIRD = {"version": "one", "arrays": [[], {}, [{}]], "unicode": "布局"}
WHITE_SPACE_DOCUMENT = {"  spaced  ": {"inner": "\tvalue\n"}, "": {"empty key": 1}}

MIB = 1024 * 1024
# The provisional whole-request ceiling.  Pistache may reject an over-limit body
# before the route runs, so the tests below check the status and a nonempty
# diagnostic only, not the JSON error shape that routed 4xx responses use.
REQUEST_LIMIT = 16 * MIB
# The normal-path fixture is one 1 MiB string member, so its JSON encoding is
# comfortably over 1 MiB while staying cheap to send, store, and compare.
LARGE_DOCUMENT = {
    "version": 4,
    "payload": "0123456789abcdef" * (MIB // 16),
    "nodes": [{"id": "u_wide", "at": [10, 20]}],
    "title": "大文档",
}


def url(name, parameters=None, suffix=""):
    text = GRAPH + quote(name, safe="") + suffix
    if parameters:
        text += "?" + urlencode(parameters)
    return text


def layout_url(name, parameters=None):
    return url(name, parameters, "/layout")


def query(db, statement, args=()):
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        return conn.execute(statement, args).fetchall()


def stored_rows(db):
    """Every module_layouts row as (module, parameters, parsed document)."""
    rows = query(db, "SELECT module_name, parameters, layout_json FROM module_layouts "
                     "ORDER BY module_name, parameters")
    return [(module, parameters, json.loads(text)) for module, parameters, text in rows]


def stored_documents(db):
    """{(module, parameters): document} for the whole table."""
    return {(module, parameters): document for module, parameters, document in stored_rows(db)}


def stored_parameters(db, module, parameters):
    """The exact canonical parameters text that a variant's document row uses."""
    rows = query(db, "SELECT parameters FROM modules WHERE name = ? AND parameters = ?",
                 (module, parameters))
    equal(len(rows), 1, f"{module} {parameters} publishes exactly one variant row")
    return rows[0][0]


def expect_version(db):
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        equal(conn.execute("PRAGMA user_version").fetchone(), (SCHEMA_VERSION,),
              "SQLite schema version")
        equal(conn.execute("PRAGMA foreign_key_check").fetchall(), [], "SQLite foreign keys")
        columns = {row[1]: row for row in conn.execute("PRAGMA table_info(module_layouts)")}
        equal(set(columns), {"module_name", "parameters", "layout_json", "updated_at"},
              "module_layouts columns")
        equal([columns[name][3] for name in ("module_name", "parameters", "layout_json",
                                             "updated_at")], [1, 1, 1, 1],
              "every module_layouts column is NOT NULL")
        equal(columns["layout_json"][2].upper(), "TEXT", "module_layouts.layout_json type")
        equal(columns["updated_at"][2].upper(), "INTEGER", "module_layouts.updated_at type")
        for table in ("instances", "nets", "logic_blocks"):
            equal([row[1] for row in conn.execute(f"PRAGMA table_info({table})") if
                   row[1] == "layout_json"], [],
                  f"{table} no longer stores a per-object layout column")


def read_layout(port, name, parameters=None):
    """GET the dedicated layout endpoint; returns (status, decoded body)."""
    return request(port, "GET", layout_url(name, parameters))


def read_document(port, name, parameters=None):
    """The 200 body of the dedicated endpoint, which may legitimately be null."""
    status, data = read_layout(port, name, parameters)
    equal(status, 200, f"GET {layout_url(name, parameters)} status ({data!r})")
    return data


def module_layout(port, name, parameters=None):
    """The top-level document inside the module graph response."""
    return get(port, url(name, parameters))["layout"]


def put_layout(port, name, parameters, body):
    """PUT one document; returns (status, decoded body).

    ``json.dumps(None)`` is the four-byte text ``"null"``, so a Python ``None``
    reaches the backend as the JSON document clear, not as an empty body.
    """
    return request(port, "PUT", layout_url(name, parameters), json.dumps(body))


def put_ok(port, name, parameters, document):
    status, data = put_layout(port, name, parameters, document)
    equal(status, 200, f"PUT {layout_url(name, parameters)} must succeed ({data!r})")
    # A successful write never echoes the document back.
    equal(data, {"status": "ok"}, f"PUT {layout_url(name, parameters)} response body")
    return data


def put_text(port, name, parameters, text):
    """PUT the exact request text; returns (status, raw response bytes).

    An over-limit body can be refused by Pistache before the route runs, and
    that response is plain text, so it cannot go through ``request`` which
    insists on a JSON object.
    """
    with closing(HTTPConnection("127.0.0.1", port, timeout=60)) as conn:
        conn.request("PUT", layout_url(name, parameters), body=text,
                     headers={"Content-Type": "application/json"})
        response = conn.getresponse()
        return response.status, response.read()


def rejection_diagnostic(raw, context):
    """Require a nonempty diagnostic, accepting either plain text or JSON.

    A routed error answers ``{"error": "..."}``; a parser-level rejection is
    plain text such as ``Request exceeded maximum buffer size``.  Both satisfy
    the contract as long as the body actually says something.
    """
    require(raw, f"{context}: the rejection must carry a diagnostic body")
    text = raw.decode("utf-8", errors="replace").strip()
    require(text, f"{context}: the rejection diagnostic is blank")
    try:
        decoded = json.loads(raw)
    except json.JSONDecodeError:
        return text
    if isinstance(decoded, dict) and "error" in decoded:
        require(isinstance(decoded["error"], str) and decoded["error"].strip(),
                f"{context}: missing JSON error diagnostic in {decoded!r}")
        return decoded["error"]
    require(decoded not in (None, "", [], {}),
            f"{context}: the JSON rejection body is empty: {decoded!r}")
    return text


def expect_rejected(port, db, name, parameters, body, status, label):
    """Every rejected write: status, a nonempty diagnostic, and no stored change."""
    before = snapshot(db)
    before_rows = stored_rows(db)
    actual, data = put_layout(port, name, parameters, body)
    equal(actual, status, f"{label}: PUT {layout_url(name, parameters)} status ({data!r})")
    require(isinstance(data, dict), f"{label}: error response must be an object, got {data!r}")
    equal(set(data), {"error"}, f"{label}: error response shape")
    require(isinstance(data["error"], str) and data["error"].strip(),
            f"{label}: missing error diagnostic in {data!r}")
    equal(stored_rows(db), before_rows, f"{label}: every module_layouts row is unchanged")
    equal(snapshot(db), before, f"{label}: the whole database snapshot is unchanged")
    return data


def expect_not_found_read(port, db, name, parameters, context):
    """A read of a missing module or variant: 404, diagnostic, no database change."""
    before = snapshot(db)
    status, data = read_layout(port, name, parameters)
    equal(status, 404, f"{context}: GET {layout_url(name, parameters)} status ({data!r})")
    require(isinstance(data, dict), f"{context}: error response must be an object, got {data!r}")
    equal(set(data), {"error"}, f"{context}: error response shape")
    require(isinstance(data["error"], str) and data["error"].strip(),
            f"{context}: missing error diagnostic in {data!r}")
    equal(snapshot(db), before, f"{context}: the database snapshot is unchanged")
    return data


def source_state(paths):
    return {str(path): (hashlib.sha256(path.read_bytes()).hexdigest(), path.stat().st_mtime_ns)
            for path in paths}


def variants(db, name):
    return [row[0] for row in query(db, "SELECT parameters FROM modules WHERE name = ? ORDER BY id",
                                    (name,))]


def analysis_state(db):
    """The parsed graph the layout API must never touch."""
    return {
        "modules": query(db, "SELECT id, name, parameters, is_default, start_line, end_line "
                             "FROM modules ORDER BY id"),
        "instances": query(db, "SELECT module_id, name, target_module_name, target_parameters, "
                               "start_line, end_line FROM instances ORDER BY id"),
        "nets": query(db, "SELECT module_id, name, data_type, bit_width FROM nets ORDER BY id"),
        "logic_blocks": query(db, "SELECT module_id, name FROM logic_blocks ORDER BY id"),
        "source_files": query(db, "SELECT path, mtime FROM source_files ORDER BY id"),
    }


def check_schema(db):
    """Contract storage structure: version 9, the new tables, the removed columns."""
    expect_version(db)
    equal(variants(db, "leaf"), [NARROW_JSON, DEFAULT_JSON],
          "the fixture publishes the W=4 then the default W=8 leaf variant")
    equal(stored_rows(db), [], "a fresh database has no layout document at all")
    equal(query(db, "SELECT COUNT(*) FROM module_layouts"), [(0,)],
          "module_layouts starts empty")


def check_initial(port, db):
    """Contract read: no document is the normal state and reads as 200 null."""
    check_schema(db)
    # Fail fast if the fixture lacks the objects the checks below write about.
    graph = get(port, url("top"))
    instances = named(graph["instances"], "top instances")
    equal(set(instances), TOP_INSTANCES, "fixture top instance names")
    equal(instances["u_wide"]["parameters"], DEFAULT_LEAF, "u_wide instantiates the default leaf")
    equal(instances["u_narrow"]["parameters"], NARROW_LEAF, "u_narrow instantiates the W=4 leaf")

    # The dedicated endpoint answers null with 200, not 404: the module exists.
    equal(read_document(port, "top"), None, "the default top variant starts without a document")
    equal(read_document(port, "leaf"), None, "the default leaf variant starts without a document")
    equal(read_document(port, "leaf", NARROW_LEAF), None,
          "the W=4 leaf variant starts without a document")
    # The graph read agrees: layout is null, and it is present as a key.
    require("layout" in graph, "the module graph must carry a layout field")
    equal(graph["layout"], None, "the default top graph layout starts null")
    equal(module_layout(port, "leaf", NARROW_LEAF), None,
          "the W=4 leaf graph layout starts null")
    # Reads never write anything.
    equal(stored_rows(db), [], "reading layouts stores no row")
    # The per-object layout fields are gone from the graph payload, not just null.
    for name, row in instances.items():
        equal(set(row), {"name", "target", "parameters", "source"}, f"{name} instance fields")
    for name, row in named(graph["nets"], "top nets").items():
        equal(set(row), {"name", "data_type", "bit_width", "endpoints", "source"},
              f"{name} net fields")
    expect_version(db)


def check_round_trip(port, db):
    """Contract read/write: the opaque document comes back unaltered from both paths."""
    put_ok(port, "top", None, DOCUMENT)
    # The dedicated endpoint returns the document itself as the body.
    equal(read_document(port, "top"), DOCUMENT, "GET layout returns the written document")
    # The graph embeds the same document in its layout field.
    equal(module_layout(port, "top"), DOCUMENT, "the graph layout field returns the document")
    equal(get(port, url("top"))["layout"], DOCUMENT, "top graph layout after the write")
    # The write is stored verbatim as one row keyed by the module variant.
    top_parameters = stored_parameters(db, "top", TOP_JSON)
    equal((top_parameters, ), ("{}",), "top's canonical parameters text")
    equal(stored_documents(db), {("top", "{}"): DOCUMENT},
          "the whole module_layouts table after the top write")
    # A document that holds an empty object, an empty array, and an explicit
    # null keeps them: the backend neither prunes nor normalizes any member.
    equal(read_document(port, "top")["empty_object"], {}, "the empty object survives")
    equal(read_document(port, "top")["empty_array"], [], "the empty array survives")
    require("null" in read_document(port, "top"), "the explicit null member survives")
    equal(read_document(port, "top")["labels"]["title"], DOCUMENT["labels"]["title"],
          "the Unicode label round-trips byte for byte")
    # Writing top never writes any leaf variant.
    equal(read_document(port, "leaf"), None, "the default leaf variant still has no document")
    equal(read_document(port, "leaf", NARROW_LEAF), None,
          "the W=4 leaf variant still has no document")

    # A second document with awkward keys of its own.
    put_ok(port, "top", None, WHITE_SPACE_DOCUMENT)
    equal(read_document(port, "top"), WHITE_SPACE_DOCUMENT,
          "keys are neither trimmed nor reordered")
    equal(module_layout(port, "top"), WHITE_SPACE_DOCUMENT,
          "the graph layout matches the awkward-key document")
    put_ok(port, "top", None, DOCUMENT)

    # The row's text decodes to the document and holds every written key.
    raw = query(db, "SELECT layout_json, updated_at FROM module_layouts "
                    "WHERE module_name = 'top' AND parameters = '{}'")
    equal(len(raw), 1, "top has exactly one document row")
    decoded = json.loads(raw[0][0])
    equal(decoded, DOCUMENT, "the stored JSON text decodes to the written document")
    equal(sorted(decoded), sorted(DOCUMENT), "the backend drops no document key")
    require(type(decoded["integer"]) is int and type(decoded["boolean"]) is bool,
            "integer and boolean members keep their JSON types")
    require(isinstance(decoded["nodes"], list) and isinstance(decoded["canvas"], dict),
            "arrays and objects stay distinct")
    require(type(raw[0][1]) is int, "updated_at is a Unix-seconds integer")


def check_replace(port, db):
    """Contract write: a PUT replaces the document, it never merges."""
    put_ok(port, "top", None, DOCUMENT)
    equal(read_document(port, "top"), DOCUMENT, "the document before the replacement")
    same_seconds = query(db, "SELECT updated_at FROM module_layouts WHERE module_name = 'top'")
    put_ok(port, "top", None, REPLACEMENT)
    equal(read_document(port, "top"), REPLACEMENT, "GET layout returns the replacement")
    equal(module_layout(port, "top"), REPLACEMENT, "the graph layout returns the replacement")
    require("canvas" not in read_document(port, "top"),
            "a field of the replaced document must not survive")
    equal(sorted(read_document(port, "top")), sorted(REPLACEMENT),
          "the replaced document holds exactly the new document's keys")
    equal(stored_documents(db), {("top", "{}"): REPLACEMENT},
          "the stored document is replaced, not merged")
    equal(query(db, "SELECT COUNT(*) FROM module_layouts"), [(1,)],
          "the replacement keeps exactly one row")
    equal(query(db, "SELECT updated_at FROM module_layouts WHERE module_name = 'top'")
          [0][0] >= same_seconds[0][0], True, "updated_at never moves backwards")
    # An object with no members is a valid (empty) document, not a clear.
    put_ok(port, "top", None, {})
    equal(read_document(port, "top"), {}, "an empty object is stored as an empty document")
    require(read_document(port, "top") is not None, "an empty object is not the same as null")
    equal(stored_documents(db), {("top", "{}"): {}}, "the empty document is stored as a row")
    # Restore a non-empty document for the checks that follow.
    put_ok(port, "top", None, DOCUMENT)
    equal(read_document(port, "top"), DOCUMENT, "the document is back before the next check")


def check_clear(port, db):
    """Contract write: a null body clears the document and deletes its row."""
    put_ok(port, "top", None, DOCUMENT)
    equal(stored_documents(db), {("top", "{}"): DOCUMENT}, "the document before the clear")
    put_ok(port, "top", None, None)
    equal(read_document(port, "top"), None, "GET layout returns null after a null write")
    equal(module_layout(port, "top"), None, "the graph layout returns null after a null write")
    equal(query(db, "SELECT module_name, parameters, layout_json FROM module_layouts"),
          [], "the cleared document row is deleted, not nulled")
    equal(query(db, "SELECT COUNT(*) FROM module_layouts WHERE module_name = 'top'"), [(0,)],
          "no top document row survives the clear")
    # Clearing an already-cleared variant stays a success and changes nothing.
    before = snapshot(db)
    put_ok(port, "top", None, None)
    equal(snapshot(db), before, "clearing an already-cleared document changes nothing")
    equal(read_document(port, "top"), None, "the second clear still reads null")
    # A clear of one variant never removes another variant's row.
    put_ok(port, "leaf", NARROW_LEAF, THIRD)
    put_ok(port, "top", None, None)
    equal(read_document(port, "leaf", NARROW_LEAF), THIRD,
          "clearing top keeps the W=4 leaf document")
    equal(stored_documents(db), {("leaf", NARROW_JSON): THIRD},
          "only the cleared row is deleted")
    put_ok(port, "leaf", NARROW_LEAF, None)
    equal(stored_documents(db), {}, "the W=4 variant clears back to an empty table")


def check_variants(port, db):
    """Contract semantics: each parameter variant owns an independent document."""
    put_ok(port, "leaf", None, DEFAULT_LEAF_DOCUMENT)
    put_ok(port, "leaf", NARROW_LEAF, NARROW_LEAF_DOCUMENT)
    equal(read_document(port, "leaf"), DEFAULT_LEAF_DOCUMENT,
          "the default leaf variant reads its own document")
    equal(read_document(port, "leaf", DEFAULT_LEAF), DEFAULT_LEAF_DOCUMENT,
          "the explicitly queried default variant reads the same document")
    equal(read_document(port, "leaf", NARROW_LEAF), NARROW_LEAF_DOCUMENT,
          "the W=4 leaf variant reads its own document")
    equal(module_layout(port, "leaf"), DEFAULT_LEAF_DOCUMENT,
          "the default leaf graph carries its own document")
    equal(module_layout(port, "leaf", NARROW_LEAF), NARROW_LEAF_DOCUMENT,
          "the W=4 leaf graph carries its own document")
    # The rows are keyed by the canonical parameters text of each variant.
    default_parameters = stored_parameters(db, "leaf", DEFAULT_JSON)
    narrow_parameters = stored_parameters(db, "leaf", NARROW_JSON)
    equal((default_parameters, narrow_parameters), (DEFAULT_JSON, NARROW_JSON),
          "the leaf variant parameter texts")
    equal(stored_documents(db), {("leaf", DEFAULT_JSON): DEFAULT_LEAF_DOCUMENT,
                                 ("leaf", NARROW_JSON): NARROW_LEAF_DOCUMENT},
          "each variant stores exactly its own document")
    # Replacing one variant leaves the other byte-identical.
    put_ok(port, "leaf", NARROW_LEAF, THIRD)
    equal(read_document(port, "leaf"), DEFAULT_LEAF_DOCUMENT,
          "a W=4 write does not touch the default document")
    equal(read_document(port, "leaf", NARROW_LEAF), THIRD,
          "the W=4 write replaces only the W=4 document")
    equal(stored_documents(db), {("leaf", DEFAULT_JSON): DEFAULT_LEAF_DOCUMENT,
                                 ("leaf", NARROW_JSON): THIRD},
          "the table after the W=4 replacement")
    # A clear of one variant leaves the other.
    put_ok(port, "leaf", NARROW_LEAF, None)
    equal(read_document(port, "leaf"), DEFAULT_LEAF_DOCUMENT,
          "clearing W=4 keeps the default document")
    equal(stored_documents(db), {("leaf", DEFAULT_JSON): DEFAULT_LEAF_DOCUMENT},
          "only the W=4 row was deleted")
    # A different module's document is independent too.
    put_ok(port, "top", None, DOCUMENT)
    equal(read_document(port, "leaf"), DEFAULT_LEAF_DOCUMENT,
          "a top write does not touch the leaf document")
    equal(read_document(port, "top"), DOCUMENT, "top reads its own document")
    # A variant that was never given a document still reads null while its
    # sibling has one.
    equal(read_document(port, "leaf", NARROW_LEAF), None,
          "a variant without a document reads null next to a variant with one")
    put_ok(port, "top", None, None)
    put_ok(port, "leaf", None, None)
    equal(stored_documents(db), {}, "the table is empty before the next check")


DEFAULT_LEAF_DOCUMENT = {"variant": "default", "shapes": [{"w": 8}]}
NARROW_LEAF_DOCUMENT = {"variant": "narrow", "shapes": [{"w": 4}, {"w": 4}]}


def write_documents(port, db):
    """Write the three fixture documents and return the table they produce."""
    put_ok(port, "top", None, DOCUMENT)
    put_ok(port, "leaf", None, DEFAULT_LEAF_DOCUMENT)
    put_ok(port, "leaf", NARROW_LEAF, NARROW_LEAF_DOCUMENT)
    rows = stored_rows(db)
    equal(len(rows), 3, "three documents before the next check")
    return rows


def check_restart_keeps(port, db, before_rows, before_analysis):
    """Contract semantics: a publish never reads, rewrites, or drops a document."""
    equal(stored_rows(db), before_rows, "a restart leaves every document row unchanged")
    equal(read_document(port, "top"), DOCUMENT, "the top document is unchanged by the restart")
    equal(read_document(port, "leaf"), DEFAULT_LEAF_DOCUMENT,
          "the default leaf document is unchanged by the restart")
    equal(read_document(port, "leaf", NARROW_LEAF), NARROW_LEAF_DOCUMENT,
          "the W=4 leaf document is unchanged by the restart")
    # The restart republished the same analysis (same disk), so no analysed row
    # moved; the layout table is simply not part of it.  Row ids of a replaced
    # module may legitimately change, so the comparison is by content.
    equal(analysis_state(db), before_analysis, "the restart republishes the same analysis")


def write_retirement_documents(port, db):
    """Write the three fixture documents and return the expected table."""
    equal(variants(db, "leaf"), [NARROW_JSON, DEFAULT_JSON],
          "the fixture publishes exactly the W=4 and W=8 leaf variants")
    put_ok(port, "leaf", None, DEFAULT_LEAF_DOCUMENT)
    put_ok(port, "leaf", NARROW_LEAF, NARROW_LEAF_DOCUMENT)
    put_ok(port, "top", None, DOCUMENT)
    before = stored_rows(db)
    equal(before, [("leaf", NARROW_JSON, NARROW_LEAF_DOCUMENT),
                   ("leaf", DEFAULT_JSON, DEFAULT_LEAF_DOCUMENT),
                   ("top", TOP_JSON, DOCUMENT)], "the documents before the deletion")
    equal(read_document(port, "leaf", NARROW_LEAF), NARROW_LEAF_DOCUMENT,
          "the W=4 document reads before the instance is deleted")
    return before


def check_variant_survives_deletion(port, db, before):
    """Deleting the W=4 instance retires the variant, not its data: reads 404,
    while its module row and stored document stay until a rescan; the reachable
    variants keep their documents.
    """
    equal(sorted(named(get(port, url("top"))["instances"], "instances")), ["u_wide"],
          "only the W=8 instance remains after the deletion")
    equal(variants(db, "leaf"), [NARROW_JSON, DEFAULT_JSON],
          "the retired W=4 leaf variant keeps its module row")
    equal(stored_rows(db), before,
          "the documents after the deletion are exactly the earlier table")
    # The first retired read re-analyses and rewrites reached rows; later ones write nothing.
    status, body = request(port, "GET", layout_url("leaf", NARROW_LEAF))
    equal(status, 404, f"the retired W=4 document read status ({body!r})")
    require(isinstance(body, dict) and isinstance(body.get("error"), str)
            and "module variant not found" in body["error"],
            f"the retired variant's 404 must say why, got {body!r}")
    body = expect_not_found_read(port, db, "leaf", NARROW_LEAF,
                                 "the retired W=4 document read again")
    before_snapshot = snapshot(db)
    status, data = request(port, "GET", url("leaf", NARROW_LEAF))
    equal(status, 404, f"the retired W=4 graph read status ({data!r})")
    require(isinstance(data, dict) and isinstance(data.get("error"), str)
            and data["error"].strip(),
            f"the retired W=4 graph read must carry a diagnostic, got {data!r}")
    equal(snapshot(db), before_snapshot,
          "the retired W=4 graph read writes nothing")
    equal(read_document(port, "leaf"), DEFAULT_LEAF_DOCUMENT,
          "the default variant re-elaborates on its direct read and keeps its document")
    equal(read_document(port, "top"), DOCUMENT, "the top document is unchanged")
    retired_rows(db)


def retired_rows(db):
    """Both leaf document rows are present with their exact content."""
    rows = query(db, "SELECT parameters, layout_json, typeof(updated_at) "
                     "FROM module_layouts WHERE module_name = 'leaf'")
    equal([(parameters, json.loads(text), kind) for parameters, text, kind in rows],
          [(NARROW_JSON, NARROW_LEAF_DOCUMENT, "integer"),
           (DEFAULT_JSON, DEFAULT_LEAF_DOCUMENT, "integer")],
          "both leaf document rows are present with exact content and integer timestamp")


def clear_documents(port, db):
    put_ok(port, "top", None, None)
    put_ok(port, "leaf", None, None)
    put_ok(port, "leaf", NARROW_LEAF, None)
    equal(stored_rows(db), [], "the table is empty before the error checks")


def check_errors(port, db):
    """Contract write/read errors: status, diagnostic, and no stored change."""
    put_ok(port, "top", None, DOCUMENT)
    put_ok(port, "leaf", NARROW_LEAF, NARROW_LEAF_DOCUMENT)
    baseline = stored_rows(db)
    equal(baseline, [("leaf", NARROW_JSON, NARROW_LEAF_DOCUMENT), ("top", TOP_JSON, DOCUMENT)],
          "the documents before the rejected requests")

    # A body that is neither a JSON object nor null is a client error.
    for body in ([1, 2], [], ["layout"], "string", "", 3, 0, 12.5, True, False):
        expect_rejected(port, db, "top", None, body, 400,
                        f"body {body!r} is neither an object nor null")
    # Malformed JSON text is never a document either.
    for body in ("{", "[", "]", "not json", "{'single': 'quotes'}"):
        expect_rejected(port, db, "top", None, body, 400, f"malformed body {body!r}")

    # An unknown module is 404 even when the body is a valid object or null.
    for body in ({}, DOCUMENT, None):
        expect_rejected(port, db, "absent", None, body, 404,
                        f"unknown module with body {body!r}")
        expect_not_found_read(port, db, "absent", None, "unknown module layout read")

    # An unknown parameter name is a client error, exactly as for the GET.
    for parameters in ({"Z": "1"}, {"W": "4"}):
        expect_rejected(port, db, "top", parameters, DOCUMENT, 400,
                        f"top has no {sorted(parameters)} parameter")
    expect_rejected(port, db, "leaf", {"Z": "1"}, NARROW_LEAF_DOCUMENT, 400,
                    "unknown parameter name on an existing variant")
    expect_rejected(port, db, "leaf", {"Z": "1"}, None, 400,
                    "unknown parameter name with a clearing body")
    status, data = request(port, "GET", layout_url("top", {"Z": "1"}))
    equal(status, 400, f"GET with an unknown parameter name is 400 too ({data!r})")
    require(isinstance(data.get("error"), str) and data["error"].strip(),
            f"the unknown parameter read has a diagnostic: {data!r}")

    # A parameter mapping that matches no published variant is 404, and so is
    # one that matches several variants at once.
    for parameters, status in (({"W": "2"}, 404), ({"W": "64"}, 404), ({"W": "04"}, 404)):
        expect_rejected(port, db, "leaf", parameters, NARROW_LEAF_DOCUMENT, status,
                        f"leaf has no {sorted(parameters.items())} variant")
        expect_not_found_read(port, db, "leaf", parameters,
                              f"unpublished leaf variant {sorted(parameters.items())}")

    # A rejected write next to a variant that does exist is still all-or-nothing:
    # the surviving document is not touched by the rejected request.
    equal(stored_rows(db), baseline, "the rejected requests leave every document unchanged")
    equal(read_document(port, "top"), DOCUMENT, "top still reads its document after the errors")
    equal(read_document(port, "leaf", NARROW_LEAF), NARROW_LEAF_DOCUMENT,
          "W=4 still reads its document after the errors")
    put_ok(port, "top", None, None)
    put_ok(port, "leaf", NARROW_LEAF, None)
    equal(stored_rows(db), [], "the table is empty before the size checks")


def check_large_document(port, db):
    """Contract size: a >=1 MiB document round-trips; an over-limit body is 413.

    The over-limit baseline is a database that already holds the large document,
    so "unchanged" covers a real wide row rather than an empty table.  The
    oversized body is about 16 MiB, which is the provisional request ceiling plus
    a few thousand bytes; the normal-path body stays near 1 MiB to keep the test
    cheap.
    """
    equal(stored_rows(db), [], "the large-document check starts from no document")
    document_text = json.dumps(LARGE_DOCUMENT)
    document_bytes = len(document_text.encode("utf-8"))
    require(document_bytes >= MIB,
            f"the large fixture must encode to at least 1 MiB, got {document_bytes} bytes")
    put_ok(port, "top", None, LARGE_DOCUMENT)
    # Both read paths return the entire document, not a truncated or normalized one.
    equal(read_document(port, "top"), LARGE_DOCUMENT,
          "GET layout returns the large document")
    equal(module_layout(port, "top"), LARGE_DOCUMENT,
          "the graph layout returns the large document")
    # The dedicated row's text is the same document and is itself at least 1 MiB.
    rows = query(db, "SELECT layout_json FROM module_layouts "
                     "WHERE module_name = 'top' AND parameters = ?", (TOP_JSON,))
    equal(len(rows), 1, "the large document is exactly one row")
    stored_text = rows[0][0]
    stored_bytes = len(stored_text.encode("utf-8"))
    require(stored_bytes >= MIB,
            f"the stored layout text is only {stored_bytes} bytes")
    equal(json.loads(stored_text), LARGE_DOCUMENT,
          "the stored SQLite text decodes to the large document")
    equal(stored_documents(db), {("top", TOP_JSON): LARGE_DOCUMENT},
          "the whole layout table holds exactly the large document")

    before_rows = stored_rows(db)
    before = snapshot(db)
    over_limit = '{"pad":"' + "x" * (REQUEST_LIMIT + 4096) + '"}'
    require(len(over_limit.encode("utf-8")) > REQUEST_LIMIT,
            "the over-limit fixture must exceed the request ceiling")
    status, raw = put_text(port, "top", None, over_limit)
    equal(status, 413, f"an over-limit layout body must be rejected ({raw[:200]!r})")
    rejection_diagnostic(raw, "the over-limit layout write")
    # A body Pistache rejects before routing must not reach the service: the
    # complete dump and every layout row stay exactly as they were.
    equal(stored_rows(db), before_rows, "an over-limit write changes no layout row")
    equal(snapshot(db), before, "an over-limit write changes no database row")
    # The large document is still served from both paths after the rejection.
    equal(read_document(port, "top"), LARGE_DOCUMENT,
          "the large document survives the over-limit write")
    equal(module_layout(port, "top"), LARGE_DOCUMENT,
          "the graph layout survives the over-limit write")
    equal(stored_documents(db), {("top", TOP_JSON): LARGE_DOCUMENT},
          "the layout table is still exactly the large document")
    put_ok(port, "top", None, None)
    equal(stored_rows(db), [], "the large-document check leaves the table empty")


def check_payload_untouched(port, db, sources):
    """Contract QR-04: a document write touches no analysis row and no file."""
    equal(stored_rows(db), [], "the payload check starts from no document")
    before_graph = get(port, url("top"))
    before_leaf = get(port, url("leaf", NARROW_LEAF))
    before_analysis = analysis_state(db)
    before_sources = source_state(sources)
    before_schema = query(db, "SELECT type, name, sql FROM sqlite_master ORDER BY name")

    put_ok(port, "top", None, DOCUMENT)
    put_ok(port, "leaf", NARROW_LEAF, NARROW_LEAF_DOCUMENT)

    after_graph = get(port, url("top"))
    equal({key: value for key, value in after_graph.items() if key != "layout"},
          {key: value for key, value in before_graph.items() if key != "layout"},
          "a document write changes no graph field except layout")
    equal(after_graph["layout"], DOCUMENT, "the only graph field a write changes is layout")
    equal({key: value for key, value in get(port, url("leaf", NARROW_LEAF)).items()
           if key != "layout"},
          {key: value for key, value in before_leaf.items() if key != "layout"},
          "a variant document write changes no other variant graph field")
    # The parsed columns, the file index, and the schema are untouched.
    equal(analysis_state(db), before_analysis,
          "a document write changes no analysed instance, net, module, or file row")
    equal(query(db, "SELECT type, name, sql FROM sqlite_master ORDER BY name"), before_schema,
          "a document write changes no schema object")
    # QR-04: the RTL sources and the v list are neither rewritten nor touched.
    equal(source_state(sources), before_sources,
          "a document write leaves every source, header, and the v list untouched")
    # The table now holds exactly the two documents written above, and the
    # read paths agree with the raw rows.
    equal(stored_rows(db), [("leaf", NARROW_JSON, NARROW_LEAF_DOCUMENT),
                            ("top", TOP_JSON, DOCUMENT)],
          "the payload check leaves exactly its two documents")
    equal(read_document(port, "top"), DOCUMENT, "top reads its document back at the end")
    equal(read_document(port, "leaf", NARROW_LEAF), NARROW_LEAF_DOCUMENT,
          "the W=4 variant reads its document back at the end")


def test_module_layouts(executable):
    with tempfile.TemporaryDirectory(prefix="live-schematic-module-layouts-") as directory:
        cwd = Path(directory).resolve()
        top, leaf = cwd / "top.sv", cwd / "leaf.sv"
        top.write_text(TOP, encoding="utf-8")
        leaf.write_text(LEAF, encoding="utf-8")
        manifest = cwd / "project.f"
        manifest.write_text("top.sv\nleaf.sv\n", encoding="utf-8")
        db = cwd / "layouts.db"
        sources = [top, leaf, manifest]
        untouched = source_state([leaf, manifest])
        with service(executable, cwd, manifest, db) as port:
            # Start-up publishes nothing, so the two module variants and their
            # documents are reached by requesting `top` first.
            warm(port, "top")
            check_initial(port, db)
            check_round_trip(port, db)
            check_replace(port, db)
            check_clear(port, db)
            check_variants(port, db)
            before_rows = write_documents(port, db)
            before_analysis = analysis_state(db)

        # A restart plus a request over the unchanged disk must leave every
        # document row and every analysed row exactly as they were.
        restart(executable, cwd, manifest, db,
                lambda port: (warm(port, "top"),
                              check_restart_keeps(port, db, before_rows, before_analysis)))
        # A second restart is still a no-op for layouts, updated_at included.
        restart(executable, cwd, manifest, db,
                lambda port: (warm(port, "top"),
                              equal(stored_rows(db), before_rows,
                                    "a second request leaves the documents unchanged")))
        # The documents survive a delete that changes a graph and a restart.
        with service(executable, cwd, manifest, db) as port:
            warm(port, "top")
            deleted = write_retirement_documents(port, db)
        advance_mtime(top, TOP_WITHOUT_NARROW)
        restart(executable, cwd, manifest, db,
                lambda port: (warm(port, "top"),
                              check_variant_survives_deletion(port, db, deleted)))
        advance_mtime(top, TOP)
        restart(executable, cwd, manifest, db,
                lambda port: (warm(port, "top"),
                              equal(stored_rows(db), deleted,
                                    "restoring the source leaves the table unchanged")))
        with service(executable, cwd, manifest, db) as port:
            warm(port, "top")
            clear_documents(port, db)
            check_errors(port, db)
            check_large_document(port, db)
            check_payload_untouched(port, db, sources)
            expect_version(db)
        require(db.is_file(), "the layout API calls did not create the database")
        # The fixture edited top.sv for the retirement check; nothing else moved.
        equal(source_state([leaf, manifest]), untouched,
              "the layout API never touches leaf.sv or the v list")
        equal(leaf.read_text(encoding="utf-8"), LEAF, "leaf.sv is never rewritten")
        equal(manifest.read_text(encoding="utf-8"), "top.sv\nleaf.sv\n",
              "the v list is never rewritten")
        equal(top.read_text(encoding="utf-8"), TOP,
              "the fixture restored top.sv exactly")
        # The last write of the payload check is still there: nothing was lost
        # and no rejected request left anything else behind.
        equal(stored_rows(db), [("leaf", NARROW_JSON, NARROW_LEAF_DOCUMENT),
                                ("top", TOP_JSON, DOCUMENT)],
              "the final table holds exactly the two documents the last check wrote")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--executable", required=True, type=Path)
    executable = parser.parse_args().executable.resolve()
    test_module_layouts(executable)
    print("backend module layout document tests passed")


if __name__ == "__main__":
    main()
