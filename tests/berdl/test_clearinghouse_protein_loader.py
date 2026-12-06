"""lw-5: the W3 protein-and-function loader.

``fixtures/protein_loader/poplar_docs.json`` holds documents COPIED from the
poplar source smoke record (see its ``_provenance``); documents marked
SYNTHETIC are built to reach a branch the record's sample did not (a stop-listed
bakta product, a quarantined KO). The BERDL tables are not in the smoke record,
so their fake takes its columns from the 2026-11-21 measurement note
(``protein(protein_id, hash, description, evidence_for_existence, length,
sequence)``, ``functional_annotation_rast(protein_hash, functional_annotation)``).

The fakes are STRICT: they refuse what the real source would refuse (an unknown
collection or table, a filter that is not a read by ``_id``, an unindexed
enumeration, an undeclared column), so a wrong-table or wrong-filter query fails
here instead of passing silently. Expected rows are written by hand with
hashlib, never through the loader.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
import zlib
from pathlib import Path

import pytest

from kbutillib.domains.kbase.berdl import clearinghouse_ontology_wave as ow
from kbutillib.domains.kbase.berdl import clearinghouse_protein_loader as pl
from kbutillib.domains.kbase.berdl import clearinghouse_schema as schema

from .test_clearinghouse_links import WRITE_NS, _cap, _isolated, _MiniLake  # noqa: F401

FIX = Path(__file__).parent / "fixtures" / "protein_loader"
W1_FIX = Path(__file__).parent / "fixtures" / "ontology_wave"
KO_SHA = hashlib.sha256((W1_FIX / "ko_list_slice.tsv").read_bytes()).hexdigest()


def H(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# -- the poplar fixtures -----------------------------------------------------

_RAW = json.loads((FIX / "poplar_docs.json").read_text(encoding="utf-8"))
SEQ = {k: _RAW["seq_protein"][k]["sequence"] for k in ("@A", "@B", "@C", "@D")}
PID = {k: H(s) for k, s in SEQ.items()}  # the protein hash == the Mongo _id
A, B, C, D = (PID[k] for k in ("@A", "@B", "@C", "@D"))


def _resolve(value):
    if isinstance(value, str) and value in PID:
        return PID[value]
    if isinstance(value, dict):
        return {k: _resolve(v) for k, v in value.items() if k not in ("_note", "sequence")}
    if isinstance(value, list):
        return [_resolve(v) for v in value]
    return value


def mongo_docs() -> dict[str, dict[str, dict]]:
    out: dict[str, dict[str, dict]] = {}
    for collection in pl.MONGO_COLLECTIONS:
        out[collection] = {}
        for key, doc in _RAW[collection].items():
            resolved = _resolve(doc)
            if collection == pl.SEQ_PROTEIN:
                resolved["z_seq"] = zlib.compress(doc["sequence"].encode("ascii"))
            out[collection][PID[key]] = resolved
    return out


def test_the_record_s_own_42_residue_sequence_hashes_to_the_record_s_own_id():
    # Real-data anchor: 7d63c3e9... is the third seq_protein example of the smoke record.
    assert C == "7d63c3e9299545371856c2bc1e3ff42936872ac10b2f21a99179130f54fbacd0"


# -- strict fakes ------------------------------------------------------------


class StrictMongo:
    """In-memory Mongo that refuses what the real server would not serve well."""

    def __init__(self, docs=None, *, extra_returned=None, count_override=None):
        self.docs = copy.deepcopy(docs if docs is not None else mongo_docs())
        self.calls: list[dict] = []
        self.extra_returned = extra_returned or {}
        self.count_override = count_override

    def _coll(self, collection):
        if collection not in self.docs:
            raise AssertionError(f"unknown collection {collection!r}")
        return self.docs[collection]

    def document_count(self, collection):
        n = len(self._coll(collection))
        return n if self.count_override is None else self.count_override

    def find(self, collection, filter, *, projection=None, hint=None, sort=None):
        docs = self._coll(collection)
        self.calls.append({"collection": collection, "filter": copy.deepcopy(filter), "projection": projection,
                           "hint": hint, "sort": sort})
        if filter == {}:
            # The only unfiltered read allowed: the covered, hinted, sorted _id enumeration.
            assert projection == {"_id": 1}, "an unfiltered read must be a covered {_id: 1} projection"
            assert hint == "_id_", "an unfiltered read must hint the _id index"
            assert list(sort or ()) == [("_id", 1)], "an unfiltered read must be sorted by _id"
            return iter([{"_id": i} for i in sorted(docs)])
        if set(filter) != {"_id"} or not (
            isinstance(filter["_id"], dict) and set(filter["_id"]) == {"$in"} and isinstance(filter["_id"]["$in"], list)
        ):
            raise AssertionError(f"only _id point reads are allowed (only _id is indexed); got filter {filter!r}")
        assert projection is None and hint is None and sort is None
        found = [copy.deepcopy(docs[i]) for i in filter["_id"]["$in"] if i in docs]
        found.extend(copy.deepcopy(d) for d in self.extra_returned.get(collection, ()))
        return iter(found)

    def point_read_ids(self, collection):
        return [i for c in self.calls if c["collection"] == collection and c["filter"] != {} for i in c["filter"]["_id"]["$in"]]


CDM_TABLES = {
    "kbase.genomes.functional_annotation_rast": ("protein_hash", "functional_annotation"),
    "kbase.genomes.protein": ("protein_id", "hash", "description", "evidence_for_existence", "length", "sequence"),
}

X_SEQ = "MSTNPKPQRKTKRNTNRRPQDVKFPGG"  # SYNTHETIC CDM-only protein
Y_SEQ = "MAAAAAAAAAAK"  # SYNTHETIC: its CDM row will carry a different sequence
X, Y, Z = H(X_SEQ), H(Y_SEQ), H("MZZZZZZZZZZK")


def cdm_data():
    return {
        "kbase.genomes.functional_annotation_rast": [
            {"protein_hash": A, "functional_annotation": "Glycerate kinase (EC 2.7.1.31)"},
            {"protein_hash": B, "functional_annotation": "hypothetical protein"},
            {"protein_hash": B, "functional_annotation": None},
            {"protein_hash": C, "functional_annotation": "Sulfate permease"},
            {"protein_hash": X, "functional_annotation": "Nucleocapsid protein"},
            {"protein_hash": Y, "functional_annotation": "Some enzyme"},
            {"protein_hash": Z, "functional_annotation": "Orphan call"},
        ],
        "kbase.genomes.protein": [
            {"protein_id": "CDM:prot-xxxx", "hash": X, "description": None, "evidence_for_existence": None,
             "length": len(X_SEQ), "sequence": X_SEQ},
            {"protein_id": "CDM:prot-yyyy", "hash": Y, "description": None, "evidence_for_existence": None,
             "length": 3, "sequence": "MAK"},
        ],
    }


class StrictBerdl:
    _SQL = re.compile(r"^SELECT (?P<cols>[a-z_, ]+) FROM (?P<table>[\w.]+) WHERE (?P<col>\w+) IN \((?P<vals>[^)]*)\)$")

    def __init__(self, data=None, *, stray=None):
        self.data = data if data is not None else cdm_data()
        self.queries: list[str] = []
        self.stray = stray or {}

    def __call__(self, sql):
        self.queries.append(sql)
        m = self._SQL.match(" ".join(sql.split()))
        if not m:
            raise AssertionError(f"only SELECT ... WHERE <col> IN (...) point queries are allowed: {sql!r}")
        table = m["table"]
        if table not in CDM_TABLES:
            raise AssertionError(f"unknown table {table!r}")
        cols = [c.strip() for c in m["cols"].split(",")]
        for col in cols + [m["col"]]:
            if col not in CDM_TABLES[table]:
                raise AssertionError(f"undeclared column {col!r} of {table}")
        vals = set(re.findall(r"'([^']*)'", m["vals"]))
        rows = [r for r in self.data.get(table, []) if r[m["col"]] in vals] + list(self.stray.get(table, ()))
        return [{c: r[c] for c in cols} for r in rows]


# -- W1's persisted map ------------------------------------------------------


def w1_result():
    entries = ow.load_ko_file(W1_FIX / "ko_list_slice.tsv", KO_SHA)
    return ow.build_ontology_wave([], snapshot_id="4242424242", ko_entries=entries, ko_sha256=KO_SHA)


@pytest.fixture()
def ko_map(tmp_path):
    path = ow.write_term_function_map(w1_result().term_function_map, tmp_path / "term_function_map.tsv")
    return pl.load_ko_function_map(path)


# -- helpers -----------------------------------------------------------------

EXPORT_ID = "seq-protein-ids-" + "ab" * 32


def build(mongo=None, berdl=None, ko=None, ids=None, **kw):
    mongo = mongo or StrictMongo()
    return pl.build_shard(
        ids if ids is not None else sorted([A, B, C, D]),
        mongo,
        berdl or StrictBerdl(),
        ko,
        export_id=kw.pop("export_id", EXPORT_ID),
        **kw,
    )


def link(subject, obj, method, link_key="", **meta):
    return {
        "subject_hash": subject,
        "object_hash": obj,
        "relation": "annotated_as",
        "method_name": method,
        "link_key": link_key,
        "metadata": json.dumps(meta, sort_keys=True, separators=(",", ":")),
    }


F_VITK = H("vitamin k epoxide reductase family protein")
F_PHAGE = H("phage protein")
F_MCP = H("methyl-accepting chemotaxis protein")
F_GLYC = H("glycerate kinase (ec 2.7.1.31)")
F_ANTI = H("antigen")
F_SULF = H("sulfate permease")
F_ADH = H("alcohol dehydrogenase")
F_BDH = H("(r,r)-butanediol dehydrogenase / meso-butanediol dehydrogenase / diacetyl reductase")
F_NUC = H("nucleocapsid protein")


def keyed(rows, *cols):
    return sorted(tuple(r[c] for c in cols) for r in rows)


# ============================================================================
# the frozen membership export
# ============================================================================


def test_export_is_a_covered_hinted_sorted_id_enumeration_with_checksummed_shards(tmp_path):
    mongo = StrictMongo()
    export = pl.freeze_membership_export(mongo, tmp_path / "x", shard_size=3)
    assert [c["collection"] for c in mongo.calls] == [pl.SEQ_PROTEIN]
    call = mongo.calls[0]
    assert (call["filter"], call["projection"], call["hint"], list(call["sort"])) == (
        {}, {"_id": 1}, "_id_", [("_id", 1)])
    ordered = sorted([A, B, C, D])
    assert export.total == 4 and [s.count for s in export.shards] == [3, 1]
    assert export.read_ids(0) == ordered[:3] and export.read_ids(1) == ordered[3:]
    for ref in export.shards:
        assert ref.sha256 == hashlib.sha256((tmp_path / "x" / ref.file).read_bytes()).hexdigest()
    manifest = json.loads((tmp_path / "x" / pl.EXPORT_MANIFEST).read_text())
    assert manifest["document_count"] == 4 == manifest["total_ids"]
    assert pl.load_export(tmp_path / "x").export_id == export.export_id


def test_export_total_must_reconcile_with_the_document_count(tmp_path):
    with pytest.raises(pl.ExportError, match="collection reports 5 documents"):
        pl.freeze_membership_export(StrictMongo(count_override=5), tmp_path / "x")
    assert not (tmp_path / "x" / pl.EXPORT_MANIFEST).exists()
    with pytest.raises(pl.ExportError, match="no export.json"):
        pl.load_export(tmp_path / "x")


def test_export_refuses_an_unsorted_or_malformed_enumeration_and_a_used_directory(tmp_path):
    class Unsorted(StrictMongo):
        def find(self, collection, filter, **kw):
            if filter == {}:
                return iter([{"_id": B}, {"_id": A}] if B > A else [{"_id": A}, {"_id": B}])
            return super().find(collection, filter, **kw)

    with pytest.raises(pl.ExportError, match="not sorted/unique"):
        pl.freeze_membership_export(Unsorted(), tmp_path / "u")

    class Bad(StrictMongo):
        def find(self, collection, filter, **kw):
            return iter([{"_id": "XYZ"}]) if filter == {} else super().find(collection, filter, **kw)

    with pytest.raises(pl.ExportError, match="64 lowercase hex"):
        pl.freeze_membership_export(Bad(), tmp_path / "b")
    (tmp_path / "used").mkdir()
    (tmp_path / "used" / "f").write_text("x")
    with pytest.raises(pl.ExportError, match="not empty"):
        pl.freeze_membership_export(StrictMongo(), tmp_path / "used")


def test_a_tampered_export_shard_or_manifest_is_refused(tmp_path):
    export = pl.freeze_membership_export(StrictMongo(), tmp_path / "x", shard_size=2)
    shard = tmp_path / "x" / export.shards[0].file
    shard.write_text(shard.read_text().replace(A, "0" * 64))
    with pytest.raises(pl.ExportError, match="does not match its recorded sha256"):
        pl.load_export(tmp_path / "x").read_ids(0)
    manifest = tmp_path / "x" / pl.EXPORT_MANIFEST
    data = json.loads(manifest.read_text())
    data["shards"][1]["sha256"] = "0" * 64
    manifest.write_text(json.dumps(data))
    with pytest.raises(pl.ExportError, match="export_id does not match"):
        pl.load_export(tmp_path / "x")


def test_the_strict_fakes_refuse_what_the_real_sources_would():
    mongo = StrictMongo()
    with pytest.raises(AssertionError, match="unknown collection"):
        mongo.find("seq_protein_bakta_v2", {"_id": {"$in": [A]}})
    with pytest.raises(AssertionError, match="only _id point reads"):
        mongo.find(pl.SEQ_PROTEIN_BAKTA, {"product": "Phage protein"})
    with pytest.raises(AssertionError, match="covered"):
        mongo.find(pl.SEQ_PROTEIN, {})
    berdl = StrictBerdl()
    with pytest.raises(AssertionError, match="unknown table"):
        berdl("SELECT hash FROM kbase.genomes.contig WHERE hash IN ('a')")
    with pytest.raises(AssertionError, match="undeclared column"):
        berdl("SELECT hash, nope FROM kbase.genomes.protein WHERE hash IN ('a')")
    with pytest.raises(AssertionError, match="point queries"):
        berdl("SELECT * FROM kbase.genomes.protein")


# ============================================================================
# the five sources -> expected rows, by hand
# ============================================================================


def test_all_five_sources_emit_the_hand_written_rows(ko_map):
    r = build(ko=ko_map)
    # protein entity + content (D is SYNTHETIC but valid)
    assert keyed(r.entity_rows["protein"], "entity_hash", "entity_type", "standardizer_version") == sorted(
        (h, "protein", "2.0") for h in (A, B, C, D))
    content = {row["entity_hash"]: row for row in r.content_rows["protein"]}
    assert content[C] == {"entity_hash": C, "sequence": SEQ["@C"], "seq_length": 42, "standardizer_version": "2.0"}
    assert content[A]["sequence"] == SEQ["@A"] and content[A]["seq_length"] == 60
    # aliases
    assert keyed(r.alias_rows, "entity_hash", "alias_source", "alias_id") == sorted([
        (A, "cdm_protein", "CDM:prot-69ab7f0c-21fd-4912-8645-131f01264ed4"),
        (A, "protein_md5", "9401c7a8c67f125499ead134fc92454f"),
        (A, "uniref90", "UniRef90_A0A959WCA0"),
        (A, "uniref50", "UniRef50_A0A538LTF6"),
        (A, "uniparc", "UPI001DE48718"),
        (B, "cdm_protein", "CDM:prot-ed1499c9-e287-41b1-9307-c5731de38ee8"),
        (B, "protein_md5", "606e5ed56fdbe9788e359289cbc42b39"),
        (B, "uniref90", "UniRef90_UPI0025F83A62"),
        (B, "uniref50", "UniRef50_A0A2U1BC22"),
        (C, "cdm_protein", "CDM:prot-9a88bbbd-f2db-419d-80e5-b72045f5e4df"),
        (C, "protein_md5", "709ee94dc306a84321066bdbccaba05a"),
        (C, "uniref90", "UniRef90_W8Y5Q6"),
        (C, "uniref50", "UniRef50_A0A0G8F3K7"),
        (D, "protein_md5", "ffffffffffffffffffffffffffffffff"),
    ])
    # functions: created in the same shard as their first link (KO texts are W1's)
    assert keyed(r.content_rows["function"], "entity_hash", "definition") == sorted([
        (F_VITK, "Vitamin K epoxide reductase family protein"),
        (F_PHAGE, "Phage protein"),
        (F_MCP, "Methyl-accepting chemotaxis protein"),
        (F_GLYC, "Glycerate kinase (EC 2.7.1.31)"),
        (F_ANTI, "Antigen"),
        (F_SULF, "Sulfate permease"),
    ])
    # protein_x_function
    got = sorted((l["subject_hash"], l["object_hash"], l["method_name"], l["link_key"], l["metadata"])
                 for l in r.links["protein_x_function"])
    want = sorted(
        (l["subject_hash"], l["object_hash"], l["method_name"], l["link_key"], l["metadata"])
        for l in [
            link(A, F_VITK, pl.M_BAKTA), link(B, F_PHAGE, pl.M_BAKTA), link(C, F_MCP, pl.M_BAKTA),
            link(A, F_GLYC, pl.M_RAST2), link(B, F_ANTI, pl.M_RAST2), link(C, F_SULF, pl.M_RAST2),
            link(C, F_ADH, pl.M_KOFAM, "KO:K00001", ko_id="KO:K00001"),
            link(C, F_BDH, pl.M_KOFAM, "KO:K00004", ko_id="KO:K00004"),
            link(A, F_GLYC, pl.M_CDM_RAST), link(C, F_SULF, pl.M_CDM_RAST),
        ]
    )
    assert got == want


def test_methods_are_the_four_unknown_version_unknown_parameter_rows():
    methods = pl.method_rows(EXPORT_ID)
    assert [m["method_name"] for m in methods] == [
        "bakta@unknown/filipe-mongo-seq-protein-bakta",
        "rast-kmer-v2@unknown/filipe-mongo-protein-to-rast2",
        "kofamscan@unknown/filipe-mongo-seq-protein-kofam2",
        "rast@unknown/cdm-functional-annotation-rast",
    ]
    unknown = '{"parameter_status":"unknown"}'
    for m in methods:
        assert m["algorithm_version"] == "unknown" and m["parameters_json"] == unknown
        assert m["parameter_set_hash"] == H(unknown)
        assert m["source_dataset"] == EXPORT_ID
        assert not re.search(r"\d{3,}|\b\d+ (rows|documents|proteins|links)", m["description"]), "a method description never carries run counts"
        assert schema.METHOD_NAME_PATTERN.match(m["method_name"])
    assert [m["algorithm"] for m in methods] == ["bakta", "rast-kmer-v2", "kofamscan", "rast"]


def test_stop_listed_and_null_entries_are_skipped_and_counted(ko_map):
    r = build(ko=ko_map)
    counts = r.report["counts"]
    # D: bakta 'hypothetical protein' (stop-listed), no rast2 function, KO:K00243 quarantined by W1.
    assert counts["bakta_function_stoplisted"] == 1
    assert counts["rast2_function_null"] == 1
    assert counts["kofam_ko_quarantined"] == 1
    # A: kos null; B: K12285 is not in W1's map.
    assert counts["kofam_kos_null"] == 1
    assert counts["kofam_ko_missing_from_map"] == 1
    # CDM-RAST for B: one stop-listed text, one null annotation.
    assert counts["cdm_rast_function_stoplisted"] == 1 and counts["cdm_rast_function_null"] == 1
    assert (counts["bakta_links"], counts["rast2_links"], counts["kofam_links"], counts["cdm_rast_links"]) == (3, 3, 2, 2)
    assert not any(l["subject_hash"] == D for l in r.links["protein_x_function"])
    assert not any(row["definition"].lower() in schema.FUNCTION_STOPLIST for row in r.content_rows["function"])
    # a family name is loaded
    mongo = StrictMongo()
    mongo.docs[pl.SEQ_PROTEIN_BAKTA][A]["product"] = "DUF1234 domain-containing protein"
    r2 = build(mongo=mongo, ko=ko_map)
    assert H("duf1234 domain-containing protein") in {row["entity_hash"] for row in r2.entity_rows["function"]}


def test_a_bifunctional_rast2_call_is_one_function_text(ko_map):
    mongo = StrictMongo()
    mongo.docs[pl.PROTEIN_TO_RAST2][B]["function"] = "Enzyme alpha / Enzyme beta"
    r = build(mongo=mongo, ko=ko_map)
    hashes = {l["object_hash"] for l in r.links["protein_x_function"] if l["subject_hash"] == B and l["method_name"] == pl.M_RAST2}
    assert hashes == {H("enzyme alpha / enzyme beta")}


def test_two_kos_sharing_one_text_keep_two_links_keyed_by_the_ko_curie(ko_map):
    first = ko_map.lookup("K00001")
    patched = dict(ko_map.rows)
    key = pl.standardize("ontology_term", "KO:K00004")
    patched[key] = dict(patched[key], function_entity_hash=first["function_entity_hash"])
    r = build(ko=pl.KoFunctionMap(patched, "0" * 64))
    kofam = [l for l in r.links["protein_x_function"] if l["method_name"] == pl.M_KOFAM]
    assert sorted(l["link_key"] for l in kofam) == ["KO:K00001", "KO:K00004"]
    assert {l["object_hash"] for l in kofam} == {F_ADH}


# ============================================================================
# KO text comes from W1's persisted map
# ============================================================================


def test_ko_function_text_is_identical_to_what_the_w1_loader_produces(ko_map):
    w1 = w1_result()
    w1_text = {row["entity_hash"]: row["definition"] for row in w1.content_rows["function"]}
    r = build(ko=ko_map)
    kofam = {l["link_key"]: l["object_hash"] for l in r.links["protein_x_function"] if l["method_name"] == pl.M_KOFAM}
    # W1's own definition links: KO term -> function under ontology-definition@2026-11-24/kegg-ko
    w1_links = {
        row["object_hash"]: row["subject_hash"]
        for row in w1.links[schema.FUNCTION_X_ONTOLOGY_TERM]
        if row["method_name"] == "ontology-definition@2026-11-24/kegg-ko"
    }
    for ko in ("K00001", "K00004"):
        assert kofam[f"KO:{ko}"] == w1_links[H(f"KO:{ko}")]
        assert kofam[f"KO:{ko}"] in w1_text
    assert w1_text[kofam["KO:K00001"]] == "alcohol dehydrogenase"
    # the quarantined KO is quarantined in W1 too and writes nothing here
    assert [row["status"] for row in w1.term_function_map if row["term_curie"] == "KO:K00243"] == ["quarantined"]
    assert not any(l["link_key"] == "KO:K00243" for l in r.links["protein_x_function"])


def test_the_object_hash_is_read_from_the_map_not_recomputed_from_ko_text(ko_map):
    marker = "e" * 64
    patched = dict(ko_map.rows)
    key = pl.standardize("ontology_term", "KO:K00001")
    patched[key] = dict(patched[key], function_entity_hash=marker)
    r = build(ko=pl.KoFunctionMap(patched, "0" * 64))
    assert any(l["link_key"] == "KO:K00001" and l["object_hash"] == marker for l in r.links["protein_x_function"])


def test_the_loader_has_no_ko_definition_parser():
    names = set(dir(pl))
    assert not names & {"ko_function_text", "parse_ko_lines", "load_ko_file", "KoEntry"}
    source = Path(pl.__file__).read_text(encoding="utf-8")
    assert "ko_function_text(" not in source and "parse_ko_lines(" not in source


def test_a_ko_marked_no_text_or_malformed_writes_nothing_and_is_counted(ko_map):
    patched = dict(ko_map.rows)
    key = pl.standardize("ontology_term", "KO:K00004")
    patched[key] = dict(patched[key], status="no_text", function_entity_hash="")
    mongo = StrictMongo()
    mongo.docs[pl.SEQ_PROTEIN_KOFAM2][C]["kos"] = ["K00004", "bogus", "K00001", "K00001"]
    r = build(mongo=mongo, ko=pl.KoFunctionMap(patched, "0" * 64))
    counts = r.report["counts"]
    assert counts["kofam_ko_no_text"] == 1 and counts["kofam_ko_malformed"] == 1
    assert counts["kofam_links"] == 2 and counts["collapsed_identical_links"] == 1  # the repeated K00001
    assert [l["link_key"] for l in r.links["protein_x_function"] if l["method_name"] == pl.M_KOFAM] == ["KO:K00001"]


def test_load_ko_function_map_checks_the_header(tmp_path):
    bad = tmp_path / "m.tsv"
    bad.write_text("a\tb\n1\t2\n")
    with pytest.raises(pl.ProteinLoadError, match="not a W1 term_function_map"):
        pl.load_ko_function_map(bad)


# ============================================================================
# CDM RAST
# ============================================================================


def test_cdm_rast_creates_hash_verified_proteins_before_their_links(ko_map):
    r = build(ko=ko_map, extra_cdm_hashes=[X, Y, Z])
    created = {row["entity_hash"] for row in r.entity_rows["protein"]}
    assert X in created and Y not in created and Z not in created
    content = {row["entity_hash"]: row for row in r.content_rows["protein"]}
    assert content[X]["sequence"] == X_SEQ and content[X]["seq_length"] == len(X_SEQ)
    assert (X, "cdm_protein", "CDM:prot-xxxx") in {(a["entity_hash"], a["alias_source"], a["alias_id"]) for a in r.alias_rows}
    cdm_links = {(l["subject_hash"], l["object_hash"]) for l in r.links["protein_x_function"] if l["method_name"] == pl.M_CDM_RAST}
    assert (X, F_NUC) in cdm_links
    # every link's protein exists as an entity in the same shard: no orphan
    assert {l["subject_hash"] for l in r.links["protein_x_function"]} <= created
    counts, excluded = r.report["counts"], r.report["excluded"]
    assert counts["cdm_rast_proteins_created"] == 1
    assert counts["cdm_sequence_hash_mismatch"] == 1 and excluded[Y] == "cdm_sequence_does_not_hash_to_protein_hash"
    assert excluded[Z] == "no_kbase_genomes_protein_row" and counts["cdm_protein_missing"] == 1
    assert counts["cdm_rast_rows_without_entity"] == 2
    assert not any(l["subject_hash"] in (Y, Z) for l in r.links["protein_x_function"])


def test_cdm_rast_does_not_recreate_an_entity_the_shard_already_has(ko_map):
    berdl = StrictBerdl()
    r = build(ko=ko_map, berdl=berdl)
    assert all("kbase.genomes.protein" not in q for q in berdl.queries)
    assert r.report["counts"]["cdm_rast_proteins_created"] == 0


def test_berdl_returning_an_unrequested_hash_is_refused(ko_map):
    berdl = StrictBerdl(stray={"kbase.genomes.functional_annotation_rast": [
        {"protein_hash": "f" * 64, "functional_annotation": "Intruder"}]})
    with pytest.raises(pl.ProteinLoadError, match="was not requested"):
        build(ko=ko_map, berdl=berdl)


# ============================================================================
# access discipline and accounting
# ============================================================================


def test_documents_are_read_only_by_id_and_only_for_the_shard(tmp_path, ko_map):
    mongo = StrictMongo()
    mongo.docs[pl.SEQ_PROTEIN_BAKTA]["9" * 64] = {"_id": "9" * 64, "product": "Outside the export"}
    mongo.docs[pl.SEQ_PROTEIN_CDM]["9" * 64] = {"_id": "9" * 64, "cdm_id": "CDM:prot-outside"}
    # an export that was frozen before the stray ids existed
    clean = StrictMongo()
    export = pl.freeze_membership_export(clean, tmp_path / "x", shard_size=2)
    ledger = pl.ProteinLoadLedger(tmp_path / "ledger.json", export.export_id)
    sunk = []
    pl.run_protein_load(export, mongo, StrictBerdl(), ko_map, sunk.append, ledger, read_batch=2)
    in_export = set(export.read_ids(0)) | set(export.read_ids(1))
    for collection in pl.MONGO_COLLECTIONS:
        assert set(mongo.point_read_ids(collection)) == in_export, collection
    assert all(c["filter"] != {} for c in mongo.calls), "the loader never enumerates after the export"
    assert all(set(c["filter"]) == {"_id"} for c in mongo.calls)
    assert not any("outside" in json.dumps(s.alias_rows) + json.dumps(s.content_rows) for s in sunk)


def test_an_exported_id_with_no_seq_protein_document_is_not_accounted_for(ko_map):
    ghost = "1" * 64
    with pytest.raises(pl.ShardIncompleteError, match="no seq_protein document"):
        build(ko=ko_map, ids=sorted([A, ghost]))


def test_a_source_returning_an_unrequested_document_is_refused(ko_map):
    mongo = StrictMongo(extra_returned={pl.SEQ_PROTEIN_BAKTA: [{"_id": "2" * 64, "product": "Smuggled"}]})
    with pytest.raises(pl.ShardIncompleteError, match="not requested"):
        build(mongo=mongo, ko=ko_map)


def test_a_sequence_that_does_not_hash_to_its_id_is_reported_and_excluded_with_its_rows(ko_map):
    mongo = StrictMongo()
    mongo.docs[pl.SEQ_PROTEIN][B]["z_seq"] = zlib.compress(b"MNOTTHERIGHTSEQUENCE")
    r = build(mongo=mongo, ko=ko_map)
    assert r.report["excluded"] == {B: "sequence_does_not_hash_to_id"}
    assert B not in {row["entity_hash"] for row in r.entity_rows["protein"]}
    assert not any(l["subject_hash"] == B for l in r.links["protein_x_function"])
    assert not any(a["entity_hash"] == B for a in r.alias_rows)
    mongo.docs[pl.SEQ_PROTEIN][A]["z_seq"] = b"not zlib"
    r2 = build(mongo=mongo, ko=ko_map)
    assert r2.report["excluded"][A] == "z_seq_not_zlib_ascii"
    assert r2.report["counts"]["ids_expected"] == 4 and r2.report["counts"]["ids_excluded"] == 2


def test_the_trailing_stop_is_not_part_of_the_hash(ko_map):
    mongo = StrictMongo()
    mongo.docs[pl.SEQ_PROTEIN][C]["z_seq"] = zlib.compress((SEQ["@C"] + "*").encode("ascii"))
    r = build(mongo=mongo, ko=ko_map)
    assert C in {row["entity_hash"] for row in r.entity_rows["protein"]}
    assert {row["entity_hash"]: row for row in r.content_rows["protein"]}[C]["sequence"] == SEQ["@C"]


def test_every_emitted_link_and_method_passes_lw1_validation(ko_map):
    from kbutillib.domains.kbase.berdl import clearinghouse_links as cl

    r = build(ko=ko_map)
    out = cl.validate_link_rows(schema.PROTEIN_X_FUNCTION, r.links["protein_x_function"])
    assert out["rows"] == r.links["protein_x_function"] and out["collapsed_identical"] == 0
    cl.validate_method_rows(r.methods)


def test_no_relationship_is_written_into_a_result_table(ko_map):
    r = build(ko=ko_map)
    assert set(r.entity_rows) == {"protein", "function"} and set(r.content_rows) == {"protein", "function"}
    assert set(r.links) == {schema.PROTEIN_X_FUNCTION}
    assert not hasattr(r, "result_rows")


# ============================================================================
# resume, ledger, and the real capability
# ============================================================================


class _ParamLake(_MiniLake):
    """_MiniLake plus the ``?``-parameter hash lookups behind ``known`` / ``content``."""

    def query(self, sql, *, params=None, engine=None, **kwargs):
        flat = " ".join(sql.split())
        m = re.match(r"SELECT (entity_hash|\*) FROM \S+?\.(\w+)\s+WHERE entity_hash IN \(([?, ]+)\)$", flat.replace("`", "").replace('"', ""))
        if not m:
            return super().query(sql, params=params, engine=engine, **kwargs)
        self.queries.append(sql)
        wanted = set(params or ())
        out = [r for r in self.rows.get(m.group(2), []) if r["entity_hash"] in wanted]
        return [{"entity_hash": r["entity_hash"]} if m.group(1) == "entity_hash" else dict(r) for r in out]


def _lake_with_w1_entities():
    w1 = w1_result()
    rows = {}
    for etype in ("function", "ontology_term"):
        rows[f"{etype}_entity"] = [
            dict(e, observed_at="2026-11-27T00:00:00Z", ingest_batch_id="W1") for e in w1.entity_rows[etype]
        ]
    return _ParamLake(rows=rows)


def _setup(tmp_path, shard_size=2):
    mongo = StrictMongo()
    export = pl.freeze_membership_export(mongo, tmp_path / "x", shard_size=shard_size)
    return mongo, export


def _lake_counts(lake):
    return {t: len(rs) for t, rs in lake.rows.items()}


def test_resume_after_an_interrupted_shard_leaves_no_duplicates(tmp_path, ko_map):
    mongo, export = _setup(tmp_path)
    lake = _lake_with_w1_entities()
    inner = pl.CapabilitySink(_cap(lake))

    class Crash(RuntimeError):
        pass

    calls = []

    def flaky(rows):
        calls.append(rows.shard_index)
        if rows.shard_index == 1 and calls.count(1) == 1:
            raise Crash("interrupted mid-shard")
        inner(rows)

    ledger = pl.ProteinLoadLedger(tmp_path / "ledger.json", export.export_id)
    with pytest.raises(Crash):
        pl.run_protein_load(export, mongo, StrictBerdl(), ko_map, flaky, ledger)
    assert sorted(ledger.completed) == ["0"], "shard 1 must not be checkpointed"
    reread = pl.ProteinLoadLedger(tmp_path / "ledger.json", export.export_id)
    assert sorted(reread.completed) == ["0"]
    first = _lake_counts(lake)

    report = pl.run_protein_load(export, mongo, StrictBerdl(), ko_map, flaky, reread)
    assert report["shards_skipped"] == [0] and report["shards_done"] == [1]
    after_resume = _lake_counts(lake)

    # a from-scratch single pass in a second lake must hold exactly the same rows
    lake2 = _lake_with_w1_entities()
    ledger2 = pl.ProteinLoadLedger(tmp_path / "ledger2.json", export.export_id)
    pl.run_protein_load(export, mongo, StrictBerdl(), ko_map, pl.CapabilitySink(_cap(lake2)), ledger2)
    assert after_resume == _lake_counts(lake2)
    assert after_resume["protein_x_function"] == 10  # bakta 3 + rast2 3 + kofam 2 + cdm-rast 2
    for table, rows in lake.rows.items():
        keys = [json.dumps(r, sort_keys=True, default=str) for r in rows if "observed_at" in r]
        stripped = [json.dumps({k: v for k, v in r.items() if k not in ("observed_at", "ingest_batch_id")}, sort_keys=True)
                    for r in rows]
        assert len(stripped) == len(set(stripped)), f"duplicate rows in {table}"
        assert keys is not None
    assert first["protein_x_function"] < after_resume["protein_x_function"]


def test_a_shard_sunk_but_not_checkpointed_is_resunk_without_duplicates(tmp_path, ko_map):
    mongo, export = _setup(tmp_path, shard_size=10)
    lake = _lake_with_w1_entities()
    sink = pl.CapabilitySink(_cap(lake))
    ledger = pl.ProteinLoadLedger(tmp_path / "ledger.json", export.export_id)

    def die_before_checkpoint(rows):
        raise RuntimeError("process died after the lake write")

    real_record = ledger.record
    ledger.record = die_before_checkpoint  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="died"):
        pl.run_protein_load(export, mongo, StrictBerdl(), ko_map, sink, ledger)
    written = _lake_counts(lake)
    assert ledger.completed == {}
    ledger.record = real_record  # type: ignore[method-assign]
    pl.run_protein_load(export, mongo, StrictBerdl(), ko_map, sink, ledger)
    assert _lake_counts(lake) == written
    assert sorted(ledger.completed) == ["0"]


def test_the_ledger_records_run_counts_and_is_bound_to_one_export(tmp_path, ko_map):
    mongo, export = _setup(tmp_path)
    ledger = pl.ProteinLoadLedger(tmp_path / "ledger.json", export.export_id)
    report = pl.run_protein_load(export, mongo, StrictBerdl(), ko_map, lambda rows: None, ledger)
    assert report["totals"]["kofam_ko_quarantined"] == 1 and report["totals"]["bakta_function_stoplisted"] == 1
    assert report["ko_map_sha256"] == ko_map.sha256
    entry = json.loads((tmp_path / "ledger.json").read_text())["completed"]["0"]
    assert entry["shard_sha256"] == export.shards[0].sha256 and entry["ids"] == 2
    with pytest.raises(pl.LedgerMismatchError, match="belongs to export"):
        pl.ProteinLoadLedger(tmp_path / "ledger.json", "seq-protein-ids-other")
    # a re-run of a finished export reads nothing
    mongo.calls.clear()
    again = pl.run_protein_load(export, mongo, StrictBerdl(), ko_map, lambda rows: None,
                                pl.ProteinLoadLedger(tmp_path / "ledger.json", export.export_id))
    assert again["shards_done"] == [] and mongo.calls == []


def test_an_incomplete_shard_is_not_sunk_or_checkpointed(tmp_path, ko_map):
    mongo, export = _setup(tmp_path, shard_size=10)
    del mongo.docs[pl.SEQ_PROTEIN][B]
    sunk = []
    ledger = pl.ProteinLoadLedger(tmp_path / "ledger.json", export.export_id)
    with pytest.raises(pl.ShardIncompleteError):
        pl.run_protein_load(export, mongo, StrictBerdl(), ko_map, sunk.append, ledger)
    assert sunk == [] and ledger.completed == {}


def test_register_methods_entities_aliases_links_land_through_the_real_capability(tmp_path, ko_map):
    mongo, export = _setup(tmp_path, shard_size=10)
    lake = _lake_with_w1_entities()
    ledger = pl.ProteinLoadLedger(tmp_path / "ledger.json", export.export_id)
    pl.run_protein_load(export, mongo, StrictBerdl(), ko_map, pl.CapabilitySink(_cap(lake)), ledger)
    counts = _lake_counts(lake)
    assert counts["method"] == 4
    assert counts["protein_entity"] == 4 and counts["protein_content"] == 4
    assert counts["protein_alias"] == 14 and counts["protein_x_function"] == 10
    assert {r["method_name"] for r in lake.rows["protein_x_function"]} == {pl.M_BAKTA, pl.M_RAST2, pl.M_KOFAM, pl.M_CDM_RAST}


def test_pymongo_adapter_passes_the_covered_enumeration_through():
    seen = {}

    class Cursor:
        def __init__(self, docs):
            self.docs = docs

        def hint(self, h):
            seen["hint"] = h
            return self

        def sort(self, s):
            seen["sort"] = s
            return self

        def __iter__(self):
            return iter(self.docs)

    class Coll:
        def find(self, filter, projection=None):
            seen["find"] = (filter, projection)
            return Cursor([{"_id": A}])

        def estimated_document_count(self):
            return 7

    reader = pl.PymongoReader({"seq_protein": Coll()})
    assert reader.document_count("seq_protein") == 7
    docs = list(reader.find("seq_protein", {}, projection={"_id": 1}, hint="_id_", sort=[("_id", 1)]))
    assert docs == [{"_id": A}]
    assert seen == {"find": ({}, {"_id": 1}), "hint": "_id_", "sort": [("_id", 1)]}
