#!/usr/bin/env python3
"""Exercise published parameter variants, variant queries, and layout retention."""
from __future__ import annotations

import argparse
from contextlib import closing
from http.client import HTTPConnection
import json
from pathlib import Path
import re
import sqlite3
import tempfile
from urllib.parse import quote, urlencode

from test_logic_blocks import request
from test_reparse import advance_mtime, restart
from test_signal_analysis import expect_version
from test_startup_query import equal, get, named, raw_get, require, service, snapshot, warm


LEAF = """module leaf #(
    parameter int W = 8,
    parameter int D = W * 2,
    parameter type T = logic [7:0],
    localparam int L = W + 1
) (
    input logic [W-1:0] din,
    output logic [D-1:0] dout,
    input T tin,
    output T tout
);
    assign dout = {D{din[0]}};
    assign tout = tin;
endmodule

module needs #(
    parameter int R
) (
    input logic [R-1:0] rin,
    output logic [R-1:0] rout
);
    assign rout = rin;
endmodule

module multi #(
    parameter int M = 1,
    parameter int K = 0
) (
    input logic [M-1:0] min,
    output logic [M-1:0] mout
);
    assign mout = min;
endmodule
"""
TOP = """module top;
    leaf u_default();
    leaf #(.W(8)) u_explicit();
    leaf #(.W(4)) u_narrow();
    leaf #(.T(logic [3:0])) u_typed();
    needs #(.R(3)) u_required();
    multi #(.M(1)) u_m1();
    multi #(.M(1), .K(2)) u_m2();
    missing_mod u_missing();
endmodule
"""
TOP_NARROW = TOP.replace("leaf #(.W(4)) u_narrow();", "leaf #(.W(2)) u_narrow();")
DEFAULT_PARAMETERS = {"W": "8", "D": "16", "T": "logic[7:0]"}
NARROW_PARAMETERS = {"W": "4", "D": "8", "T": "logic[7:0]"}
TYPED_PARAMETERS = {"W": "8", "D": "16", "T": "logic[3:0]"}
DEFAULT_JSON = '{"D":"16","T":"logic[7:0]","W":"8"}'
NARROW_JSON = '{"D":"8","T":"logic[7:0]","W":"4"}'
TYPED_JSON = '{"D":"16","T":"logic[3:0]","W":"8"}'
W2_JSON = '{"D":"4","T":"logic[7:0]","W":"2"}'
DEFAULT_WIDTHS = {"din": 8, "dout": 16, "tin": 8, "tout": 8}
NARROW_WIDTHS = {"din": 4, "dout": 8, "tin": 8, "tout": 8}
TYPED_WIDTHS = {"din": 8, "dout": 16, "tin": 4, "tout": 4}
MODULE_FIELDS = {"name", "source", "ports", "instances", "nets", "blocks", "domains",
                 "parameters", "logic_blocks"}
INSTANCE_LAYOUT = {"x": 17, "y": 29}
NET_LAYOUT = {"points": [[1, 2], [3, 4]]}
# Written into a non-default variant that the default variant already shares a
# name with.  The two layouts must stay apart across writes and reparses.
NARROW_NET_LAYOUT = {"points": [[8, 9], [10, 11]]}
TYPED_INSTANCE_LAYOUT = {"x": 51, "y": 62}
TYPED_NET_LAYOUT = {"points": [[5, 6], [7, 8]]}


def module_url(name, **parameters):
    url = "/api/modules/" + quote(name, safe="")
    if parameters:
        url += "?" + urlencode(parameters)
    return url


def fetch(port, path):
    with closing(HTTPConnection("127.0.0.1", port, timeout=5)) as conn:
        conn.request("GET", path)
        response = conn.getresponse()
        body = response.read()
        status = response.status
    require(body, f"GET {path} returned an empty body")
    return status, json.loads(body)


def query(db, statement, args=()):
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        return conn.execute(statement, args).fetchall()


def check_module(graph, name, parameters, widths, context):
    missing = MODULE_FIELDS - set(graph)
    require(not missing, f"{context} missing fields {sorted(missing)}")
    equal(graph["name"], name, f"{context} module name")
    equal(graph["parameters"], parameters, f"{context} parameters")
    ports = named(graph["ports"], f"{context} ports")
    missing = set(widths) - set(ports)
    require(not missing, f"{context} missing ports {sorted(missing)}")
    equal({port: ports[port]["bit_width"] for port in widths}, widths, f"{context} port widths")
    return graph


def check_schema(db):
    expect_version(db)
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        for table, column, kind in (
            ("modules", "parameters", "TEXT"),
            ("modules", "is_default", "INTEGER"),
            ("instances", "target_parameters", "TEXT"),
        ):
            info = {row[1]: row for row in conn.execute(f"PRAGMA table_info({table})")}
            require(column in info, f"{table} is missing the {column} column")
            equal(info[column][2].upper(), kind, f"{table}.{column} declared type")
            if column != "is_default":
                equal(info[column][3], 1, f"{table}.{column} NOT NULL")
        unique = set()
        for index in conn.execute("PRAGMA index_list(modules)"):
            if not index[2]:
                continue
            columns = tuple(row[2] for row in conn.execute(f"PRAGMA index_info({index[1]})"))
            if not index[4]:
                unique.add(columns)
        require(("name", "parameters") in unique, "modules lacks UNIQUE(name, parameters)")
        require(("name",) not in unique, "modules still allows only one row per module name")
        target = {row[1]: row for row in conn.execute("PRAGMA table_info(instances)")}
        equal(target["target_parameters"][4], "'{}'",
              "instances.target_parameters default text")
    check_single_default(db)


def check_single_default(db):
    """Probe the one-default rule instead of requiring a particular index shape."""
    statement = """
        INSERT INTO modules(name,parameters,is_default,file_id,start_line,end_line)
        VALUES(?,?,?,?,1,1)
    """
    with closing(sqlite3.connect(db)) as conn:
        row = conn.execute(
            "SELECT name, file_id FROM modules WHERE is_default = 1 LIMIT 1").fetchone()
        require(row is not None, "no default variant is available to probe")
        name, file_id = row
        count = conn.execute("SELECT COUNT(*) FROM modules WHERE name = ?", (name,)).fetchone()
        try:
            try:
                conn.execute(statement, (name, '{"__probe__":"1"}', 1, file_id))
            except sqlite3.IntegrityError:
                pass
            else:
                raise AssertionError(f"modules accepts a second default variant for {name!r}")
            # The rejection above must come from is_default, not from parameters.
            try:
                conn.execute(statement, (name, '{"__probe__":"1"}', 0, file_id))
            except sqlite3.IntegrityError as error:
                raise AssertionError(
                    f"modules rejects a non-default variant with new parameters: {error}") from error
        finally:
            conn.rollback()
        equal(conn.execute("SELECT COUNT(*) FROM modules WHERE name = ?", (name,)).fetchone(),
              count, "duplicate-default probes leave the modules table unchanged")


def variants(db, name):
    rows = query(db, "SELECT parameters, is_default FROM modules WHERE name = ?", (name,))
    return {row[0] for row in rows}, [row[0] for row in rows if row[1]]


def instance_target(db, module, instance):
    rows = query(db, """
        SELECT i.target_parameters,
               (SELECT name FROM modules WHERE id = i.target_module_id),
               (SELECT parameters FROM modules WHERE id = i.target_module_id)
        FROM instances i JOIN modules m ON m.id = i.module_id
        WHERE m.name = ? AND i.name = ?
    """, (module, instance))
    equal(len(rows), 1, f"instance row {module}.{instance}")
    return rows[0]


def expect_failure(port, path, status, db, label):
    """A rejected query: exact status, a diagnostic, and no database movement.

    The status is part of the contract: 404 means the target or the variant is
    not published, 400 means the parameter names or the combination are invalid,
    and 422 means the analysis of an unparsed top could not be performed (a
    module with a required parameter has no default variant to elaborate).
    """
    before = snapshot(db)
    actual, data = fetch(port, path)
    equal(actual, status, f"{label}: GET {path} status ({data!r})")
    require(isinstance(data, dict), f"{label}: error response must be an object, got {data!r}")
    equal(set(data), {"error"}, f"{label}: error response shape")
    require(isinstance(data["error"], str) and data["error"].strip(),
            f"{label}: missing error diagnostic in {data!r}")
    equal(snapshot(db), before, f"{label} preserves the database snapshot")


def check_initial(port, db):
    check_schema(db)
    leaf = check_module(get(port, module_url("leaf")), "leaf", DEFAULT_PARAMETERS,
                        DEFAULT_WIDTHS, "default leaf")
    require("L" not in leaf["parameters"], "localparam L leaked into the default parameters")
    equal(variants(db, "leaf"), ({DEFAULT_JSON, NARROW_JSON, TYPED_JSON}, [DEFAULT_JSON]),
          "leaf published variants and default")
    equal(variants(db, "top"), ({"{}"}, ["{}"]), "parameterless top variant")
    equal(variants(db, "needs"), ({"{\"R\":\"3\"}"}, []),
          "required-parameter module has no default variant")
    equal(variants(db, "missing_mod"), (set(), []), "unbound target is not published")
    equal(instance_target(db, "top", "u_default"), (DEFAULT_JSON, "leaf", DEFAULT_JSON),
          "default instance target")
    equal(instance_target(db, "top", "u_explicit"), (DEFAULT_JSON, "leaf", DEFAULT_JSON),
          "explicit default-valued instance target")
    equal(instance_target(db, "top", "u_narrow"), (NARROW_JSON, "leaf", NARROW_JSON),
          "narrow instance target")
    equal(instance_target(db, "top", "u_typed"), (TYPED_JSON, "leaf", TYPED_JSON),
          "typed instance target")
    equal(instance_target(db, "top", "u_required"), ('{"R":"3"}', "needs", '{"R":"3"}'),
          "required-parameter instance target")
    equal(instance_target(db, "top", "u_missing"), ("{}", None, None),
          "unbound instance target")

    top = get(port, module_url("top"))
    equal(top["parameters"], {}, "top module parameters")
    instances = named(top["instances"], "top instances")
    equal(set(instances), {"u_default", "u_explicit", "u_narrow", "u_typed", "u_required",
                           "u_m1", "u_m2", "u_missing"}, "top instance names")
    equal({name: row["parameters"] for name, row in instances.items()}, {
        "u_default": DEFAULT_PARAMETERS,
        "u_explicit": DEFAULT_PARAMETERS,
        "u_narrow": NARROW_PARAMETERS,
        "u_typed": TYPED_PARAMETERS,
        "u_required": {"R": "3"},
        "u_m1": {"K": "0", "M": "1"},
        "u_m2": {"K": "2", "M": "1"},
        "u_missing": {},
    }, "instance parameter mappings")

    # b) Query the child variant through the parent instance mapping.
    narrow = check_module(get(port, module_url("leaf", **instances["u_narrow"]["parameters"])),
                          "leaf", NARROW_PARAMETERS, NARROW_WIDTHS, "narrow variant")
    equal(narrow["source"], leaf["source"], "parameter variants share the module source")
    # c) Partial mappings constrain only the given names.
    check_module(get(port, module_url("leaf", W="4")), "leaf", NARROW_PARAMETERS,
                 NARROW_WIDTHS, "partial W=4")
    check_module(get(port, module_url("leaf", D="8")), "leaf", NARROW_PARAMETERS,
                 NARROW_WIDTHS, "derived D=8")
    check_module(get(port, module_url("leaf", W="4", T="logic[7:0]")), "leaf", NARROW_PARAMETERS,
                 NARROW_WIDTHS, "partial W and T")
    check_module(get(port, module_url("multi", K="2")), "multi", {"K": "2", "M": "1"},
                 {"min": 1, "mout": 1}, "partial K=2")
    check_module(get(port, module_url("needs", R="3")), "needs", {"R": "3"},
                 {"rin": 3, "rout": 3}, "required-parameter variant")

    # g) A type parameter value from the instance response round-trips URL-encoded.
    type_value = instances["u_typed"]["parameters"]["T"]
    equal(type_value, "logic[3:0]", "typed instance T text")
    typed = check_module(get(port, module_url("leaf", T=type_value)), "leaf", TYPED_PARAMETERS,
                         TYPED_WIDTHS, "type variant round trip")
    equal(typed["source"], leaf["source"], "type variant shares the module source")

    # d) Failure responses are exact and leave the committed database untouched.
    expect_failure(port, module_url("absent"), 404, db, "unknown module")
    expect_failure(port, module_url("absent", W="4"), 404, db, "unknown module with parameters")
    expect_failure(port, module_url("needs"), 422, db, "module without a default variant")
    expect_failure(port, module_url("missing_mod"), 404, db, "unbound target module")
    expect_failure(port, module_url("leaf", W="4", Z="1"), 400, db, "unknown parameter name")
    expect_failure(port, module_url("leaf", L="9"), 400, db, "localparam is not a parameter name")
    expect_failure(port, module_url("leaf", W="16"), 404, db, "uninstantiated parameter value")
    expect_failure(port, module_url("leaf", D="10"), 404, db, "uninstantiated derived value")
    expect_failure(port, module_url("leaf", W="04"), 404, db, "numeric text is not normalized")
    expect_failure(port, "/api/modules/leaf?W=%204", 404, db, "parameter text is not trimmed")
    expect_failure(port, module_url("multi", M="1"), 400, db, "ambiguous partial mapping")
    expect_failure(port, module_url("leaf", T="logic[7:0]"), 400, db, "ambiguous type mapping")


LAYOUT_PATH = "/layout"


def layout_document_url(name, parameters=None):
    """The dedicated layout endpoint of one variant; the query comes last."""
    url_text = "/api/modules/" + quote(name, safe="") + LAYOUT_PATH
    if parameters:
        url_text += "?" + urlencode(parameters)
    return url_text


def set_variant_document(db, module, parameters, document, table="module_layouts"):
    """Store one variant's layout document directly in the fixture database.

    A layout is one opaque document per (module name, parameters) variant.  The
    write bypasses REST only to reach states the API alone cannot create; the
    document text is stored verbatim.
    """
    stored = json.dumps(document)
    with closing(sqlite3.connect(db)) as conn, conn:
        rows = conn.execute("SELECT parameters FROM modules WHERE name = ? AND parameters = ?",
                            (module, parameters)).fetchall()
        equal(len(rows), 1, f"{module} publishes exactly one {parameters} variant")
        conn.execute(
            "INSERT INTO module_layouts(module_name,parameters,layout_json,updated_at) "
            "VALUES(?, ?, ?, strftime('%s','now')) "
            "ON CONFLICT(module_name,parameters) DO UPDATE "
            "SET layout_json = excluded.layout_json",
            (module, parameters, stored))
        equal(conn.execute("SELECT layout_json FROM module_layouts "
                           "WHERE module_name = ? AND parameters = ?",
                           (module, parameters)).fetchone(), (stored,),
              f"the stored {module} {parameters} layout document")


def variant_documents(db, module):
    """{parameter text: document} of every stored variant document of ``module``."""
    rows = query(db, "SELECT parameters, layout_json FROM module_layouts "
                     "WHERE module_name = ? ORDER BY parameters", (module,))
    return {parameters: json.loads(text) for parameters, text in rows}


def context_widths(graph, context):
    """Net din, dout, tin, tout widths the fixture expects for this variant.

    ``D`` is derived from ``W`` and ``T`` is a type parameter, so the two typed
    nets take the width of their type text rather than a fixed number.
    """
    width = graph["parameters"]["W"]
    depth = graph["parameters"]["D"]
    typed = re.fullmatch(r"logic\[(\d+):0\]", graph["parameters"]["T"])
    require(typed is not None, f"{context}: unexpected T parameter text")
    bits = int(typed.group(1)) + 1
    return [int(width), int(depth), bits, bits]


def check_document(port, parameters, document, context):
    """Read one leaf variant's document through both read paths."""
    graph = get(port, module_url("leaf", **parameters))
    equal(graph["parameters"], parameters, f"{context} parameters")
    equal(graph["layout"], document, f"{context} leaf layout document")
    equal(raw_get(port, layout_document_url("leaf", parameters)), (200, document),
          f"{context} leaf layout endpoint document")
    nets = named(graph["nets"], f"{context} nets")
    equal(sorted(nets), ["din", "dout", "tin", "tout"], f"{context} net names")
    equal([net["bit_width"] for _, net in sorted(nets.items())],
          context_widths(graph, context), f"{context} net widths")


def assert_variant_parameters(port, db):
    """The layout checks below read exactly these variants; fail if one is missing."""
    for parameters in (DEFAULT_PARAMETERS, NARROW_PARAMETERS, TYPED_PARAMETERS):
        equal(get(port, module_url("leaf", **parameters))["parameters"], parameters,
              f"the fixture publishes the {parameters} leaf variant")
    equal(get(port, module_url("top"))["parameters"], {}, "the fixture publishes top unparameterized")
    equal(variants(db, "leaf"), ({DEFAULT_JSON, NARROW_JSON, TYPED_JSON}, [DEFAULT_JSON]),
          "the layout fixture publishes the three leaf variants")


def check_rows_unchanged(db, leaf_documents, top_document):
    """The document table is exactly the expected map, keyed by variant."""
    equal(variant_documents(db, "leaf"), leaf_documents,
          "the leaf documents are exactly the ones written")
    equal(variant_documents(db, "top"), {"{}": top_document},
          "the top document is the one written")


def check_layouts(port, db):
    """Layout documents belong to one parameter variant and never leak."""
    # Every assertion below reads the same three leaf variants by name, so
    # prove first that they exist exactly as the fixture constants describe.
    assert_variant_parameters(port, db)
    # The factory database starts without any document; nothing is drawn yet.
    equal(variant_documents(db, "leaf"), {}, "no leaf variant has a document yet")
    equal(variant_documents(db, "top"), {}, "no top variant has a document yet")
    for parameters in (DEFAULT_PARAMETERS, NARROW_PARAMETERS, TYPED_PARAMETERS):
        equal(raw_get(port, layout_document_url("leaf", parameters)),
          (200, None), f"the {parameters} variant reads null, not 404")
    # An empty layout table stays empty: nothing is created from the analysis.
    equal(variant_documents(db, "leaf"), {}, "the layout table starts empty")

    # The core assertion of this node: each variant keeps its own document.
    # Three variants of the same module get three different documents.
    set_variant_document(db, "leaf", DEFAULT_JSON, NET_LAYOUT)
    set_variant_document(db, "leaf", NARROW_JSON, NARROW_NET_LAYOUT)
    set_variant_document(db, "leaf", TYPED_JSON, TYPED_NET_LAYOUT)
    set_variant_document(db, "top", "{}", INSTANCE_LAYOUT)
    expected = {DEFAULT_JSON: NET_LAYOUT, NARROW_JSON: NARROW_NET_LAYOUT,
                TYPED_JSON: TYPED_NET_LAYOUT}
    equal(variant_documents(db, "leaf"), expected,
          "net din holds a different document in the default and the narrow variant")
    check_document(port, DEFAULT_PARAMETERS, NET_LAYOUT, "default layout before the reparse")
    check_document(port, NARROW_PARAMETERS, NARROW_NET_LAYOUT,
                   "narrow layout before the reparse")
    check_document(port, TYPED_PARAMETERS, TYPED_NET_LAYOUT, "typed layout before the reparse")
    equal(variant_documents(db, "top"), {"{}": INSTANCE_LAYOUT},
          "top stores its document in its only variant")

    # A publish never reads, rewrites, or prunes the document table.
    check_rows_unchanged(db, expected, INSTANCE_LAYOUT)

    # Replacing one variant's document leaves the other two alone.
    replacement = {"variant": "default, redrawn"}
    equal(raw_get(port, layout_document_url("leaf", DEFAULT_PARAMETERS)),
          (200, NET_LAYOUT), "the default document before the replacement")
    status, answer = request(port, "PUT", layout_document_url("leaf", DEFAULT_PARAMETERS),
                             replacement)
    equal((status, answer), (200, {"status": "ok"}), "the replacement PUT response")
    check_document(port, DEFAULT_PARAMETERS, replacement, "default layout after the replacement")
    check_document(port, NARROW_PARAMETERS, NARROW_NET_LAYOUT,
                   "narrow layout after the replacement")
    check_document(port, TYPED_PARAMETERS, TYPED_NET_LAYOUT,
                   "typed layout after the replacement")
    equal(variant_documents(db, "leaf"),
          {DEFAULT_JSON: replacement, NARROW_JSON: NARROW_NET_LAYOUT,
           TYPED_JSON: TYPED_NET_LAYOUT},
          "only the default variant's document changed")


def check_after_variant_change(port, db, before_leaf):
    """The narrow instance now binds W=2; documents keep their variants."""
    check_module(get(port, module_url("leaf", W="2")), "leaf",
                 {"W": "2", "D": "4", "T": "logic[7:0]"},
                 {"din": 2, "dout": 4, "tin": 8, "tout": 8}, "new variant")
    equal(get(port, module_url("leaf", W="2"))["source"], before_leaf["source"],
          "the W=2 variant is elaborated from the same module source")
    # Both the W=4 and the W=2 variant exist: an incremental publish replaces
    # the variants it produces and never prunes one it no longer reaches.
    equal(variants(db, "leaf"), ({DEFAULT_JSON, NARROW_JSON, TYPED_JSON, W2_JSON},
                                 [DEFAULT_JSON]),
          "the W=4 variant is kept and the W=2 variant is added")
    equal(instance_target(db, "top", "u_narrow"),
          ('{"D":"4","T":"logic[7:0]","W":"2"}', "leaf",
           '{"D":"4","T":"logic[7:0]","W":"2"}'), "the instance now names the W=2 variant")
    # Every document keeps its own variant, including the W=4 document whose
    # variant the edit no longer instantiates.
    check_document(port, {"W": "2", "D": "4", "T": "logic[7:0]"}, None,
                   "the new variant has no document of its own")
    check_document(port, DEFAULT_PARAMETERS, {"variant": "default, redrawn"},
                   "default layout after the variant change")
    check_document(port, NARROW_PARAMETERS, NARROW_NET_LAYOUT,
                   "W=4 layout after the variant change")
    check_document(port, TYPED_PARAMETERS, TYPED_NET_LAYOUT,
                   "typed layout after the variant change")
    equal(variant_documents(db, "leaf"), {
        DEFAULT_JSON: {"variant": "default, redrawn"},
        NARROW_JSON: NARROW_NET_LAYOUT,
        TYPED_JSON: TYPED_NET_LAYOUT,
    }, "every variant keeps its own document, and the W=2 variant has none")
    equal(variant_documents(db, "top"), {"{}": INSTANCE_LAYOUT},
          "the top document is untouched by the variant change")


def test_parameter_variants(executable):
    with tempfile.TemporaryDirectory(prefix="live-schematic-variants-") as directory:
        cwd = Path(directory).resolve()
        leaf_source = cwd / "leaf.sv"
        top_source = cwd / "top.sv"
        leaf_source.write_text(LEAF, encoding="utf-8")
        top_source.write_text(TOP, encoding="utf-8")
        manifest = cwd / "project.f"
        manifest.write_text("leaf.sv\ntop.sv\n", encoding="utf-8")
        db = cwd / "project.db"
        with service(executable, cwd, manifest, db) as port:
            # Start-up publishes nothing, so `top` is requested first: its closure
            # is what produces the three leaf variants this test is about.
            warm(port, "top")
            check_initial(port, db)
            check_layouts(port, db)
            before_leaf = get(port, module_url("leaf"))

        # A restart followed by a request over the unchanged disk keeps every
        # variant and document.  The request is what publishes; the restart only
        # makes it re-read the disk, which is unchanged here, so the fast path
        # answers and nothing moves.
        restart(executable, cwd, manifest, db, lambda port: (
            warm(port, "top"),
            check_rows_unchanged(
                db,
                {DEFAULT_JSON: {"variant": "default, redrawn"},
                 NARROW_JSON: NARROW_NET_LAYOUT,
                 TYPED_JSON: TYPED_NET_LAYOUT},
                INSTANCE_LAYOUT),
            equal(variants(db, "leaf"),
                  ({DEFAULT_JSON, NARROW_JSON, TYPED_JSON}, [DEFAULT_JSON]),
                  "a request after the restart keeps exactly the published leaf variants")))

        # Changing the instance's parameter publishes a new variant.  Only a
        # request over the edited disk can republish, so the edit and the
        # request are one step.
        advance_mtime(top_source, TOP_NARROW)
        restart(executable, cwd, manifest, db, lambda port: (
            warm(port, "top"),
            check_after_variant_change(port, db, before_leaf)))
        check_schema(db)
        require(db.is_file(), "variant queries did not create the database")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--executable", required=True, type=Path)
    executable = parser.parse_args().executable.resolve()
    test_parameter_variants(executable)
    print("backend parameter variant tests passed")


if __name__ == "__main__":
    main()
