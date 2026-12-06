"""lw-4: the W2 council re-home.

``fixtures/council_rehome/function_result_slice.json`` is REAL data: nine
``function_result`` rows (and the four parameter sets they name) read
read-only from ``kbaseincubator.clearinghouse`` on 2026-11-27 -- one per
payload variant: kbu-council ``ok`` (single term, three terms with a null
confidence, retried with split votes), kbu-council ``unresolved``, council
(three terms by meta, retried, unanimous single, ``no_candidate_matched``,
``contentless``) and an ontomap-go-text-union retrieval abstention. Expected
rows are written out BY HAND (hashes via hashlib). Cases marked SYNTHETIC are
built here because the lake holds no such payload (no real payload carries a
fractional number).
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
from pathlib import Path

import pytest

from kbutillib.domains.kbase.berdl import clearinghouse_council_rehome as ch
from kbutillib.domains.kbase.berdl import clearinghouse_links as cl
from kbutillib.domains.kbase.berdl import clearinghouse_schema as schema

from .test_clearinghouse_links import WRITE_NS, _cap, _isolated, _MiniLake  # noqa: F401

FIX = Path(__file__).parent / "fixtures" / "council_rehome" / "function_result_slice.json"
SNAP = "7777777777"
ONT_SNAP = "8888888888"

PSH_KBU_OK = "26db0ded2266b750d8ff646863265512f6ff95d51be571662f42e44e14781a25"
PSH_KBU_UNRES = "6605fc8ed7f814c8ce359ccae213e464b48f99a431075bb07628bf40f97257ca"
PSH_COUNCIL = "9508c3247131da7457302259511f00a7a789263b88a73e085361ad44f4d4b390"
PSH_ONTOMAP = "cb6ffa3b62d067f38eb765d3ea60e5945f734c0b3a1701b619704f1ce885b15d"

M_KBU_OK = f"go-council@4/kbu-council-{PSH_KBU_OK}"
M_KBU_UNRES = f"go-council@4/kbu-council-{PSH_KBU_UNRES}"
M_COUNCIL = f"go-council@4/council-{PSH_COUNCIL}"
M_ONTOMAP = f"ontomap-go-text-union@1.0.0/ontomap-{PSH_ONTOMAP}"

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*@[A-Za-z0-9._+-]+/[a-z0-9][a-z0-9._-]*$")


def H(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def fixture():
    return json.loads(FIX.read_text(encoding="utf-8"))


def rows_by_case():
    return {r["_case"]: {k: v for k, v in r.items() if k != "_case"} for r in fixture()["rows"]}


def all_rows():
    return [{k: v for k, v in r.items() if k != "_case"} for r in fixture()["rows"]]


GO_IDS = [
    "GO:0004514", "GO:0015415", "GO:0016887", "GO:0005524", "GO:0016937", "GO:0050660",
    "GO:0008983", "GO:0000156", "GO:0008984", "GO:0001217", "GO:0004134",
]


def term_hashes(ids=GO_IDS):
    return {H(i) for i in ids}  # ontology_term entity hash == sha256 of the standardized CURIE


def build(rows=None, ids=GO_IDS, snapshot=SNAP):
    return ch.build_council_rehome(
        all_rows() if rows is None else rows,
        parameter_sets=fixture()["parameter_sets"],
        go_term_hashes=term_hashes(ids),
        snapshot_id=snapshot,
    )


def links_of(result, case):
    fh = rows_by_case()[case]["entity_hash"]
    return [l for l in result.links if l["subject_hash"] == fh]


# -- hand-written expected rows ----------------------------------------------


def test_kbu_single_term_row_is_the_hand_written_one():
    row = rows_by_case()["kbu_ok_single"]
    payload_text = row["payload"]
    # the stored payload is already canonical JSON (sorted keys, compact)
    assert payload_text == json.dumps(json.loads(payload_text), sort_keys=True, separators=(",", ":"))
    expected = {
        "subject_hash": "0008c2674384f6045b95933a208de465a772d221d167f70d05fbc86a67d208ee",
        "object_hash": H("GO:0004514"),
        "relation": "maps_to",
        "method_name": M_KBU_OK,
        "link_key": hashlib.sha256(payload_text.encode()).hexdigest(),
        "metadata": '{"basis":"inferred","evidence":' + payload_text + "}",
    }
    assert links_of(build(), "kbu_ok_single") == [expected]
    assert json.loads(expected["metadata"])["evidence"]["assigned"] == [{"confidence": "high", "go_id": "GO:0004514"}]


def test_kbu_three_terms_one_row_each_null_confidence_and_votes_preserved():
    got = links_of(build(), "kbu_ok_multi_null_conf")
    assert sorted(l["object_hash"] for l in got) == sorted(H(i) for i in ("GO:0015415", "GO:0016887", "GO:0005524"))
    payload = json.loads(rows_by_case()["kbu_ok_multi_null_conf"]["payload"])
    for l in got:
        meta = json.loads(l["metadata"])
        assert meta["basis"] == "inferred"
        assert meta["evidence"] == payload  # verbatim, nulls and nesting intact
        assert meta["evidence"]["assigned"][1] == {"confidence": None, "go_id": "GO:0016887"}
        assert meta["evidence"]["votes"] == {"GO:0005524": 2, "GO:0015415": 3}
        assert l["relation"] == "maps_to" and l["method_name"] == M_KBU_OK
    # one payload -> one link_key shared by its three links
    assert len({l["link_key"] for l in got}) == 1
    assert got[0]["link_key"] == H(rows_by_case()["kbu_ok_multi_null_conf"]["payload"])


def test_kbu_retried_split_votes_names_only_the_assigned_term():
    got = links_of(build(), "kbu_ok_retried_split_votes")
    assert [l["object_hash"] for l in got] == [H("GO:0016937")]  # GO:0050660 got a vote but was not assigned
    assert json.loads(got[0]["metadata"])["evidence"]["votes"] == {"GO:0016937": 2, "GO:0050660": 1}
    assert json.loads(got[0]["metadata"])["evidence"]["retried"] is True


def test_council_go_ids_shape_three_terms_by_meta():
    got = links_of(build(), "council_meta_three_terms")
    assert [l["object_hash"] for l in got] == [H("GO:0008983"), H("GO:0000156"), H("GO:0008984")]
    payload = json.loads(rows_by_case()["council_meta_three_terms"]["payload"])
    for l in got:
        assert l["method_name"] == M_COUNCIL
        evidence = json.loads(l["metadata"])["evidence"]
        assert evidence == payload
        assert evidence["go_confidences"] == ["high", "high", "high"]
        assert evidence["council"]["store_id"] == "poplar/council-1"
        assert [r["seat_name"] for r in evidence["route_fingerprints"]][0] == "proposer_1"


def test_council_single_and_retried_rows():
    r = build()
    one = links_of(r, "council_unanimous_single")
    assert [l["object_hash"] for l in one] == [H("GO:0004134")]
    retried = links_of(r, "council_retried")
    assert [l["object_hash"] for l in retried] == [H("GO:0001217")]
    assert json.loads(retried[0]["metadata"])["evidence"]["retried"] is True


def test_rows_with_no_go_term_emit_nothing_and_are_counted():
    r = build()
    for case in ("kbu_unresolved", "council_no_candidate_matched", "council_contentless", "ontomap_abstained"):
        assert links_of(r, case) == [], case
    rep = r.report
    assert rep["items_read"] == 10 and rep["items_without_go"] == 4 and rep["items_with_links"] == 6
    assert rep["items_all_go_skipped"] == 0 and rep["items_malformed"] == 0
    # items vs rows reported separately: 6 items -> 1+3+1+3+1+1 = 10 link rows
    assert rep["link_rows"] == len(r.links) == 10
    assert rep["go_mentions"] == 10 and rep["go_mentions_skipped"] == 0


def test_every_link_is_basis_inferred_maps_to_function_x_ontology_term():
    for l in build().links:
        meta = json.loads(l["metadata"])
        assert set(l) == {"subject_hash", "object_hash", "relation", "method_name", "link_key", "metadata"}
        assert l["relation"] == "maps_to" and meta["basis"] == "inferred" and meta["evidence"]
        assert re.fullmatch(r"[0-9a-f]{64}", l["link_key"])
        assert l["metadata"] == cl.canonical_metadata(meta)


# -- lossless evidence --------------------------------------------------------


def test_synthetic_fractional_numbers_are_lossless_decimal_strings():
    """SYNTHETIC: no payload in the lake carries a float."""
    base = rows_by_case()["kbu_ok_single"]
    text = (
        '{"assigned":[{"confidence":0.85,"go_id":"GO:0004514"}],'
        '"scores":{"a":[0.1234567890123456789012345,1.0,-2.50,1e-05],"n":7},'
        '"status":"ok","votes":{"GO:0004514":3}}'
    )
    row = dict(base, payload=text)
    out = build([row])
    assert len(out.links) == 1
    meta = json.loads(out.links[0]["metadata"])
    ev = meta["evidence"]
    assert ev["assigned"][0]["confidence"] == "0.85"
    assert ev["scores"]["a"] == ["0.1234567890123456789012345", "1.0", "-2.50", "1e-05"]
    assert ev["scores"]["n"] == 7 and ev["votes"] == {"GO:0004514": 3}
    assert not any(isinstance(x, float) for x in json.loads(out.links[0]["metadata"]).values())
    # link_key is the digest of the canonical payload with decimals as strings
    canon = '{"assigned":[{"confidence":"0.85","go_id":"GO:0004514"}],"scores":{"a":["0.1234567890123456789012345","1.0","-2.50","1e-05"],"n":7},"status":"ok","votes":{"GO:0004514":3}}'
    assert out.links[0]["link_key"] == H(canon)


def test_parse_payload_refuses_nan_and_duplicate_keys():
    with pytest.raises(ValueError):
        ch.parse_payload('{"a":NaN}')
    with pytest.raises(ValueError):
        ch.parse_payload('{"a":1,"a":2}')


# -- several observations of one pair are all kept ------------------------------


def test_two_observations_of_one_pair_are_both_kept_and_identical_ones_collapse():
    base = rows_by_case()["kbu_ok_single"]
    second = dict(base, payload=base["payload"].replace('"retried":false', '"retried":true'))
    assert second["payload"] != base["payload"]
    out = build([base, second, copy.deepcopy(base)])
    assert len(out.links) == 2 and len({l["link_key"] for l in out.links}) == 2
    assert out.report["collapsed_identical"] == 1


# -- methods ------------------------------------------------------------------


def test_one_method_per_source_and_full_parameter_set_hash():
    r = build()
    by = {m["method_name"]: m for m in r.methods}
    assert set(by) == {M_KBU_OK, M_KBU_UNRES, M_COUNCIL, M_ONTOMAP}
    for name, m in by.items():
        assert NAME_RE.fullmatch(name) and len(name) <= 128
        assert name.endswith(m["parameter_set_hash"]) and len(m["parameter_set_hash"]) == 64
        assert m["algorithm"] in ("kbu-council/go_mf@4", "council/go_mf@4", "ontomap-go-text-union/1.0.0")
        assert m["algorithm"] in m["description"]  # raw source string unchanged
        assert f"source={m['algorithm']} " in m["source_dataset"] and m["source_dataset"].endswith(f"snapshot_id={SNAP}")
        assert m["parameters_json"] == fixture()["parameter_sets"][m["parameter_set_hash"]]
    assert by[M_KBU_OK]["algorithm"] == "kbu-council/go_mf@4" and by[M_KBU_OK]["algorithm_version"] == "4"
    assert by[M_COUNCIL]["algorithm"] == "council/go_mf@4"
    assert by[M_ONTOMAP]["algorithm"] == "ontomap-go-text-union/1.0.0" and by[M_ONTOMAP]["algorithm_version"] == "1.0.0"
    # the registry rows come back too
    assert {x["parameter_set_hash"] for x in r.registry_rows} == {PSH_KBU_OK, PSH_KBU_UNRES, PSH_COUNCIL, PSH_ONTOMAP}


def test_method_name_mapping_table():
    assert ch.method_name_for("kbu-council/go_mf@4", PSH_KBU_OK) == M_KBU_OK
    assert ch.method_name_for("council/go_mf@4", PSH_COUNCIL) == M_COUNCIL
    assert ch.method_name_for("ontomap-go-text-union/1.0.0", PSH_ONTOMAP) == M_ONTOMAP
    for source in ch.COUNCIL_SOURCES:
        assert NAME_RE.fullmatch(ch.method_name_for(source, "a" * 64))
    with pytest.raises(ch.CouncilRehomeError):
        ch.method_name_for("council/go_mf@4", "abc")
    with pytest.raises(ch.CouncilRehomeError):
        ch.method_name_for("kbu-council/go_mf@5", "a" * 64)


def test_every_link_method_has_a_method_row_and_methods_validate():
    r = build()
    cl.validate_method_rows(r.methods)
    assert {l["method_name"] for l in r.links} <= {m["method_name"] for m in r.methods}


def test_missing_parameter_set_is_refused_not_guessed():
    params = fixture()["parameter_sets"]
    del params[PSH_COUNCIL]
    with pytest.raises(ch.MissingParameterSetError):
        ch.build_council_rehome(all_rows(), parameter_sets=params, go_term_hashes=term_hashes(), snapshot_id=SNAP)


def test_registry_text_that_does_not_hash_to_its_key_is_refused():
    params = fixture()["parameter_sets"]
    params[PSH_COUNCIL] = '{"query":"go_mf@4"}'
    with pytest.raises(ch.CouncilRehomeError, match="does not hash"):
        ch.build_council_rehome(all_rows(), parameter_sets=params, go_term_hashes=term_hashes(), snapshot_id=SNAP)


@pytest.mark.parametrize("snap", ["", "abc", "12 34", "1; DROP TABLE x"])
def test_snapshot_id_must_be_explicit_digits(snap):
    with pytest.raises(ch.CouncilRehomeError):
        build(snapshot=snap)


# -- unloaded GO terms ----------------------------------------------------------


def test_go_id_without_an_ontology_term_entity_is_reported_and_skipped():
    inventory = [i for i in GO_IDS if i != "GO:0008984"]
    r = build(ids=inventory)
    got = links_of(r, "council_meta_three_terms")
    assert [l["object_hash"] for l in got] == [H("GO:0008983"), H("GO:0000156")]
    assert H("GO:0008984") not in {l["object_hash"] for l in r.links}
    assert r.report["skipped_go_ids"] == {"GO:0008984": 1}
    assert r.report["distinct_skipped_go_ids"] == 1 and r.report["go_mentions_skipped"] == 1
    assert r.report["link_rows"] == 9 and r.report["go_mentions"] == 10
    # reconciliation: mentions = emitted + skipped
    assert r.report["go_mentions"] == r.report["link_rows"] + r.report["go_mentions_skipped"]


def test_a_row_whose_every_go_id_is_unloaded_is_counted_as_all_skipped():
    r = build(ids=[i for i in GO_IDS if i != "GO:0004514"])
    assert links_of(r, "kbu_ok_single") == []
    assert r.report["items_all_go_skipped"] == 1 and r.report["items_without_go"] == 4
    assert r.report["skipped_go_ids"] == {"GO:0004514": 1}
    assert r.report["items_with_links"] == 5


def test_go_ids_are_standardized_before_the_inventory_lookup():
    """SYNTHETIC: a lowercase / padded GO id still finds its loaded term."""
    base = rows_by_case()["kbu_ok_single"]
    text = base["payload"].replace("GO:0004514", " go:0004514 ")
    out = build([dict(base, payload=text)])
    assert [l["object_hash"] for l in out.links] == [H("GO:0004514")]


# -- malformed payloads ----------------------------------------------------------


def test_malformed_rows_are_reported_not_fatal():
    base = rows_by_case()["kbu_ok_single"]
    bad = [
        dict(base, payload="{not json"),
        dict(base, payload='{"status":"ok"}'),  # no 'assigned'
        dict(base, entity_hash="XYZ"),
        dict(base, payload='{"assigned":[{"confidence":"high"}]}'),
        base,
    ]
    out = build(bad)
    assert out.report["items_read"] == 5 and out.report["items_malformed"] == 4 and len(out.links) == 1
    assert len(out.report["malformed"]) == 4


def test_unknown_source_or_mismatched_result_type_raises():
    base = rows_by_case()["kbu_ok_single"]
    with pytest.raises(ch.CouncilRehomeError, match="unknown council source"):
        build([dict(base, source="something/else@1")])
    with pytest.raises(ch.CouncilRehomeError, match="result_type"):
        build([dict(base, result_type="go_molecular_function")])


# -- register_links ----------------------------------------------------------------


def test_every_emitted_link_passes_register_links_validation():
    r = build()
    lake = _MiniLake(
        rows={
            "function_entity": [
                {"entity_hash": h, "observed_at": "2026-11-27T00:00:00Z", "ingest_batch_id": "PRE"}
                for h in sorted({l["subject_hash"] for l in r.links})
            ],
            "ontology_term_entity": [
                {"entity_hash": h, "observed_at": "2026-11-27T00:00:00Z", "ingest_batch_id": "PRE"}
                for h in sorted(term_hashes())
            ],
        }
    )
    cap = _cap(lake)
    out = cap.register_links(schema.FUNCTION_X_ONTOLOGY_TERM, copy.deepcopy(r.links), methods=r.methods)
    assert out["written"] == len(r.links) and out["already_present"] == 0
    again = cap.register_links(schema.FUNCTION_X_ONTOLOGY_TERM, copy.deepcopy(r.links), methods=r.methods)
    assert again["written"] == 0 and again["already_present"] == len(r.links)
    # and directly through lw-1's validators
    checked = cl.validate_link_rows(schema.FUNCTION_X_ONTOLOGY_TERM, r.links)
    assert checked["rows"] == r.links and checked["collapsed_identical"] == 0


# -- read-only ----------------------------------------------------------------------


def _fake_query_fn(log):
    data = fixture()

    def query(sql):
        log.append(sql)
        if "function_result" in sql:
            assert f"VERSION AS OF {SNAP}" in sql
            m = re.search(r"result_type = '([^']+)' AND source = '([^']+)'", sql)
            return [
                {k: v for k, v in r.items() if k != "_case"}
                for r in data["rows"]
                if (r["result_type"], r["source"]) == m.groups()
            ]
        if "parameter_set" in sql:
            asked = set(re.findall(r"'([0-9a-f]{64})'", sql))
            return [
                {"parameter_set_hash": h, "canonical_json": j}
                for h, j in data["parameter_sets"].items()
                if h in asked
            ]
        if "ontology_term_content" in sql:
            assert f"VERSION AS OF {ONT_SNAP}" in sql
            return [{"entity_hash": h} for h in sorted(term_hashes())]
        raise AssertionError(sql)

    return query


def test_run_issues_select_only_and_matches_the_pure_build():
    log: list[str] = []
    r = ch.run_council_rehome(_fake_query_fn(log), snapshot_id=SNAP, ontology_snapshot_id=ONT_SNAP)
    assert len(log) == 3 + 1 + 1  # three sources, the registry, the GO inventory
    for sql in log:
        assert sql.lstrip().upper().startswith("SELECT"), sql
        assert not re.search(r"\b(INSERT|UPDATE|DELETE|MERGE|DROP|TRUNCATE|ALTER|CREATE|OVERWRITE)\b", sql, re.I), sql
    expected = build()
    assert r.links == expected.links and r.methods == expected.methods
    assert r.report["snapshot_id"] == SNAP
    assert r.report["ontology_term_content_snapshot_id"] == ONT_SNAP


@pytest.mark.parametrize("snap", ["", "latest", "12a", "-5", "1; DROP TABLE x", None])
def test_ontology_snapshot_id_must_be_explicit_digits(snap):
    with pytest.raises(ValueError):
        ch.fetch_go_term_hashes(lambda sql: pytest.fail("must not query"), snap)
    with pytest.raises(ValueError):
        ch.run_council_rehome(_fake_query_fn([]), snapshot_id=SNAP, ontology_snapshot_id=snap)


def test_ontology_snapshot_id_is_required():
    with pytest.raises(TypeError):
        ch.run_council_rehome(_fake_query_fn([]), snapshot_id=SNAP)  # type: ignore[call-arg]


_SQL_RE = re.compile(
    r"^SELECT\s+(?P<select>.+?)\s+FROM\s+(?P<table>\S+)"
    r"(?:\s+VERSION AS OF\s+\d+)?(?:\s+WHERE\s+(?P<where>.+?))?(?:\s+ORDER BY\s+(?P<order>.+))?$",
    re.I | re.S,
)


def _declared_columns(table: str) -> set[str]:
    """Columns of ``<ns>.<table>`` as the schema module declares them."""
    ns, _, name = table.rpartition(".")
    assert ns == schema.CLEARINGHOUSE_NAMESPACE, table
    if name == schema.PARAMETER_SET_TABLE:
        return {c for c, _t in schema.parameter_set_columns()}
    for et in schema.ENTITY_TYPES:
        for kind in ("entity", "content", "result", "alias"):
            if name == schema.table_name(et, kind):
                return {c for c, _t in schema.table_columns(et, kind)}
    raise AssertionError(f"{table} is not a declared clearinghouse table")


def test_every_issued_sql_column_exists_in_its_declared_table():
    """Catches selecting/filtering a column the table does not have (the
    ``term_id``-from-``ontology_term_entity`` defect a fake query_fn cannot see)."""
    log: list[str] = []
    ch.run_council_rehome(_fake_query_fn(log), snapshot_id=SNAP, ontology_snapshot_id=ONT_SNAP)
    assert len(log) == 5
    tables = set()
    for sql in log:
        m = _SQL_RE.match(" ".join(sql.split()))
        assert m, sql
        declared = _declared_columns(m["table"])
        tables.add(m["table"].rpartition(".")[2])
        cols = [c.strip() for c in m["select"].split(",")]
        cols += re.findall(r"\b([a-z_][a-z0-9_]*)\s*(?:=|LIKE|IN)\b", m["where"] or "", re.I)
        cols += [c.strip() for c in (m["order"] or "").split(",") if c.strip()]
        assert cols
        for c in cols:
            assert c in declared, f"{c!r} is not a column of {m['table']}: {sql}"
    assert tables == {
        schema.table_name("function", "result"),
        schema.PARAMETER_SET_TABLE,
        schema.table_name("ontology_term", "content"),
    }


def test_build_does_not_modify_its_input_and_module_has_no_write_path():
    rows = all_rows()
    before = copy.deepcopy(rows)
    build(rows)
    assert rows == before
    src = Path(ch.__file__).read_text(encoding="utf-8")
    code = "\n".join(l for l in src.splitlines() if not l.lstrip().startswith(("#", '"', "``")))
    for word in ("register_links(", "register_methods(", ".load(", "INSERT INTO", "DELETE FROM", "OVERWRITE", "write_text", "open("):
        assert word not in code, word
    # the module neither takes nor builds a writer; function_result is only ever read
    assert "function_result" in ch.FUNCTION_RESULT_TABLE
