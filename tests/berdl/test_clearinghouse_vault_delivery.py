"""lw-17: the W3a vault shard transform, against REAL rows copied from the vault.

Every annotation payload is a row of ``fixtures/vault_shard/vault-fixture-rows.json``
(see tests/berdl/vault_shard_fixture.py for the two named adaptations). The W1
term map is test-authored (its KO/COG texts are the pinned KEGG/COG definitions).
Expected values are computed here from the PRD rules, not by the module.
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from pathlib import Path

import pyarrow.parquet as pq
import pytest
from click.testing import CliRunner

from kbutillib.cli import main
from kbutillib.domains.identity import parameter_set_hash
from kbutillib.domains.identity.standardizers import entity_hash, standardize
from kbutillib.domains.kbase.berdl import clearinghouse_delivery as cd
from kbutillib.domains.kbase.berdl import clearinghouse_genome_loader as gl
from kbutillib.domains.kbase.berdl import clearinghouse_ingest as ci
from kbutillib.domains.kbase.berdl import clearinghouse_links as cl
from kbutillib.domains.kbase.berdl import clearinghouse_schema as schema
from kbutillib.domains.kbase.berdl import clearinghouse_vault_delivery as vd
from kbutillib.domains.kbase.berdl.clearinghouse_ontology_wave import TERM_FUNCTION_MAP_COLUMNS

from tests.berdl import vault_shard_fixture as fx

OBSERVED_AT = "2026-12-05T00:00:00Z"


def fh(text: str) -> str:
    return entity_hash("function", text)


# -- the test-authored W1 map ---------------------------------------------------

#: curie -> (text, status). KO/COG texts: KEGG ko list 2026-11-24 and NCBI cog-24.def.tab.
TERMS = {
    "KO:K14742": ("tRNA threonylcarbamoyladenosine biosynthesis protein TsaB", "loaded"),
    "KO:K09667": ("protein O-GlcNAc transferase", "loaded"),  # best_ko of kofam row 0, NOT in its hits
    "KO:K03350": ("anaphase-promoting complex subunit 3", "loaded"),
    "KO:K24929": ("tetratricopeptide repeat protein 6", "loaded"),
    "KO:K02020": ("molybdate transport system substrate-binding protein", "loaded"),
    "KO:K22003": ("aconitate Delta-isomerase", "loaded"),  # best_ko of kofam row 10, NOT in its hits
    "KO:K01117": ("sphingomyelin phosphodiesterase", "loaded"),
    "KO:K02759": ("cellobiose PTS system EIIA component", "quarantined"),
    "COG:COG1214": ("tRNA A37 threonylcarbamoyladenosine modification protein TsaB", "loaded"),
    "COG:COG3568": ("Metal-dependent hydrolase, endonuclease/exonuclease/phosphatase family", "loaded"),
    "EC:3.1.4.12": ("sphingomyelin phosphodiesterase", "loaded"),
    "GO:0004767": ("sphingomyelin phosphodiesterase activity", "loaded"),
    "GO:0005576": ("extracellular region", "loaded"),
    "GO:0006814": ("sodium ion transport", "loaded"),
}


def write_term_map(path: Path, terms=TERMS) -> Path:
    lines = ["\t".join(TERM_FUNCTION_MAP_COLUMNS)]
    for curie, (text, status) in sorted(terms.items()):
        loaded = status == "loaded"
        lines.append("\t".join([curie, "definition", standardize("function", text), fh(text) if loaded else "", status]))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


# -- the vault under test ----------------------------------------------------------

K_NONE = fx.kofam_fixture(15)  # hits=[], best_ko=K14742 (the no-KO row; best_ko is set)
K_MANY = fx.kofam_fixture(0)  # 35 hits, best_ko=K09667 not among them
K_ONE = fx.kofam_fixture(10)  # 1 hit K02020, best_ko=K22003, rank 2
K_QUAR = fx.kofam_fixture(7)  # 1 hit K02759 (quarantined in the map)
B_TSAB = fx.bakta_fixture(4)
B_SPH = fx.bakta_fixture(2)
B_HYPO = fx.bakta_fixture(0)  # 'hypothetical protein', ec 7.2.4.2 + 3 GO ids
B_CAP_H = fx.bakta_fixture(1)  # 'Hypothetical protein' with hypothetical=NULL
R_BIFUNC = fx.rast_starting("Precorrin-2 C(20)")
R_NULL = fx.rast_fixture(function=None)
R_HYPO = fx.rast_fixture(function="hypothetical protein")
R_TRP = fx.rast_starting("Tryptophan 2,3")
R_ORPHAN = fx.rast_starting("Biotin carboxylase")  # re-keyed to a hash that is not in proteins/


def main_vault(root: Path, proteins=(fx.P_A, fx.P_B, fx.P_C, fx.P_D), **kw) -> Path:
    A, B, C, D = (p["hash"] for p in (fx.P_A, fx.P_B, fx.P_C, fx.P_D))
    not_in_proteins = fx.bakta_fixture(12)["hash"]  # '00000005...' a real vault hash that is not a fixture protein
    return fx.build_vault(
        root,
        proteins=proteins,
        rast=[
            fx.rekey(R_BIFUNC, A),
            fx.rekey(R_NULL, B),
            fx.rekey(R_HYPO, C),
            fx.rekey(R_TRP, D),
            fx.rekey(R_ORPHAN, not_in_proteins),
        ],
        bakta=[fx.rekey(B_TSAB, A), fx.rekey(B_SPH, B), fx.rekey(B_HYPO, C), fx.rekey(B_CAP_H, D)],
        kofam=[
            fx.rekey(K_NONE, A),
            fx.rekey(K_MANY, B),
            fx.rekey(K_ONE, C),
            fx.rekey(K_QUAR, D),
            fx.kofam_fixture(3),  # a real hash (00005a50...) that is not in proteins/
            fx.rekey(fx.kofam_fixture(9), "gene_9"),  # the vault's non-hash key form
        ],
        **kw,
    )


@pytest.fixture()
def term_map(tmp_path):
    return write_term_map(tmp_path / "term_function_map.tsv")


def run(vault: Path, tmp_path: Path, term_map: Path, prefix="00", name="out", **kw):
    out = tmp_path / name
    report = vd.transform_vault_shard(vault, prefix, term_map, out, observed_at=OBSERVED_AT, **kw)
    return report, out


def read_rows(out: Path, table: str) -> list[dict]:
    manifest = cd.read_delivery(out)
    rows: list[dict] = []
    for batch in manifest["batches"]:
        if batch["table"] == table:
            rows.extend(pq.read_table(out / batch["file"]).to_pylist())
    return rows


@pytest.fixture()
def shard00(tmp_path, term_map):
    vault = main_vault(tmp_path / "vault")
    report, out = run(vault, tmp_path, term_map)
    return report, out, vault


def links(out: Path, method: str | None = None):
    rows = read_rows(out, schema.PROTEIN_X_FUNCTION)
    return [r for r in rows if method is None or r["method_name"] == method]


def of(rows, subject: str):
    return [r for r in rows if r["subject_hash"] == subject]


A, B, C, D = (p["hash"] for p in (fx.P_A, fx.P_B, fx.P_C, fx.P_D))


# -- proteins ---------------------------------------------------------------------------


def test_protein_entity_and_content_rows_sorted_with_seq_length_from_size(shard00):
    _report, out, _ = shard00
    entities = read_rows(out, "protein_entity")
    contents = read_rows(out, "protein_content")
    assert [r["entity_hash"] for r in entities] == sorted([A, B, C])  # prefix 00 only, sorted
    assert [r["entity_hash"] for r in contents] == sorted([A, B, C])
    by_hash = {p["hash"]: p for p in (fx.P_A, fx.P_B, fx.P_C)}
    for row in contents:
        src = by_hash[row["entity_hash"]]
        assert row["sequence"] == src["sequence"]
        assert row["seq_length"] == str(src["size"])
        assert row["standardizer_version"] == "2.0"
        # the sequence hashes to its key, and equals KBUtilLib's protein entity_hash
        assert hashlib.sha256(row["sequence"].encode()).hexdigest() == row["entity_hash"]
        assert entity_hash("protein", row["sequence"]) == row["entity_hash"]
    assert {r["entity_type"] for r in entities} == {"protein"}


def corrupted(protein) -> dict:
    """``protein`` with its last residue changed: the stored hash no longer matches."""
    bad = dict(fx.protein_row(protein))
    bad["sequence"] = bad["sequence"][:-1] + ("W" if bad["sequence"][-1] != "W" else "Y")
    return bad


def test_a_corrupted_protein_is_quarantined_with_its_aliases_and_links(tmp_path, term_map):
    clean_report, clean = run(main_vault(tmp_path / "clean"), tmp_path, term_map, name="clean-out")
    bad = corrupted(fx.P_B)
    report, out = run(main_vault(tmp_path / "v", proteins=[fx.P_A, bad, fx.P_C, fx.P_D]), tmp_path, term_map)

    assert report["quarantined_proteins"] == [
        {
            "hash": B,
            "reason": "sequence_hash_mismatch",
            "sequence_sha256": hashlib.sha256(bad["sequence"].encode()).hexdigest(),
            "entity_hash": entity_hash("protein", bad["sequence"]),
            "size": bad["size"],
            "sequence_length": len(bad["sequence"]),
        }
    ]
    assert json.loads((out / vd.SHARD_MANIFEST).read_text()) == report
    cd.validate_delivery(out)
    # B is gone from every table; A and C are exactly what the clean vault gives
    assert any(r["subject_hash"] == B for r in links(clean)) and any(
        r["entity_hash"] == B for r in read_rows(clean, "protein_alias")
    )
    drop = {"ingest_batch_id"}

    def without_b(root, table, key):
        return [{k: v for k, v in r.items() if k not in drop} for r in read_rows(root, table) if r[key] != B]

    for table, key in (
        ("protein_entity", "entity_hash"),
        ("protein_content", "entity_hash"),
        ("protein_alias", "entity_hash"),
        (schema.PROTEIN_X_FUNCTION, "subject_hash"),
    ):
        rows = read_rows(out, table)
        assert not any(r[key] == B for r in rows), table
        assert without_b(out, table, key) == without_b(clean, table, key), table
    # a function only B linked to is not written; every link still resolves
    texts = {r["entity_hash"] for r in read_rows(out, "function_entity")}
    assert {r["object_hash"] for r in links(out)} == texts

    c, k = report["counts"], clean_report["counts"]
    assert c["proteins_quarantined_hash_mismatch"] == 1
    assert c["proteins_rows_in_prefix"] == report["rows_per_table"]["protein_entity"] + 1 == 3
    for stack in ("rast", "bakta", "kofam"):  # B's annotation rows are not mistaken for strays
        assert c[f"{stack}_dropped_protein_quarantined"] == 1
        assert c.get(f"{stack}_dropped_hash_not_in_proteins", 0) == k.get(f"{stack}_dropped_hash_not_in_proteins", 0)


def test_a_clean_shard_reports_no_quarantine(shard00):
    report, _out, _ = shard00
    assert report["quarantined_proteins"] == []
    assert not any("quarantined" in reason and "function_text" not in reason for reason in report["counts"])


def test_more_than_the_limit_refuses_the_shard_and_states_the_full_count(tmp_path, term_map):
    vault = fx.build_vault(tmp_path / "v", proteins=[corrupted(fx.P_A), corrupted(fx.P_B), corrupted(fx.P_C)])
    with pytest.raises(vd.VaultShardError, match=r"3 protein\(s\).*does not equal the vault hash, over the limit of 1"):
        run(vault, tmp_path, term_map, max_quarantined=1)
    assert not (tmp_path / "out" / cd.DELIVERY_FILE).exists()
    with pytest.raises(vd.VaultShardError, match="over the limit of 2"):
        run(vault, tmp_path, term_map, name="two", max_quarantined=2)
    report, _ = run(vault, tmp_path, term_map, name="three", max_quarantined=3)  # exactly at the limit loads
    assert [q["hash"] for q in report["quarantined_proteins"]] == sorted([A, B, C])


def test_a_repeated_bad_row_is_one_quarantined_protein(tmp_path, term_map):
    # read order C, A, A: the list is sorted by hash, and the repeat does not use up the limit
    bad = [corrupted(fx.P_C), corrupted(fx.P_A), corrupted(fx.P_A)]
    bad.sort(key=lambda r: r["hash"], reverse=True)
    vault = fx.build_vault(tmp_path / "v", proteins=bad)
    report, _ = run(vault, tmp_path, term_map, max_quarantined=2)
    assert [q["hash"] for q in report["quarantined_proteins"]] == sorted([A, C])
    assert report["counts"]["proteins_quarantined_hash_mismatch"] == 2
    assert report["counts"]["proteins_duplicate_identical_dropped"] == 1


def test_a_zero_limit_refuses_on_the_first_mismatch(tmp_path, term_map):
    vault = fx.build_vault(tmp_path / "v", proteins=[corrupted(fx.P_A), fx.P_B])
    with pytest.raises(vd.VaultShardError, match=A):
        run(vault, tmp_path, term_map, max_quarantined=0)
    with pytest.raises(vd.VaultShardError, match="max_quarantined"):
        run(vault, tmp_path, term_map, name="neg", max_quarantined=-1)


def test_a_bad_row_beside_a_good_row_of_the_same_hash_keeps_the_good_one(tmp_path, term_map):
    vault = fx.build_vault(
        tmp_path / "v", proteins=[corrupted(fx.P_A), fx.P_A], rast=[fx.rekey(R_BIFUNC, A), fx.rekey(R_ORPHAN, C)]
    )
    report, out = run(vault, tmp_path, term_map)
    assert [r["sequence"] for r in read_rows(out, "protein_content")] == [fx.protein_row(fx.P_A)["sequence"]]
    assert [q["hash"] for q in report["quarantined_proteins"]] == [A]
    assert of(links(out, vd.M_RAST), A)
    # C's row is a stray, not a quarantined protein's
    assert report["counts"]["rast_dropped_hash_not_in_proteins"] == 1
    assert "rast_dropped_protein_quarantined" not in report["counts"]


def test_a_sequence_whose_raw_hash_matches_but_is_not_the_standardized_form_is_quarantined(tmp_path, term_map):
    # derived from a real row: lower-cased, re-hashed raw. sha256(stored) == hash, but KBUtilLib's
    # protein entity_hash would be another value, so the clearinghouse key would not match its content.
    low = dict(fx.protein_row(fx.P_A))
    low["sequence"] = low["sequence"].lower()
    low["hash"] = hashlib.sha256(low["sequence"].encode()).hexdigest()
    assert entity_hash("protein", low["sequence"]) != low["hash"]
    vault = fx.build_vault(tmp_path / "v", proteins=[low])
    report, out = run(vault, tmp_path, term_map, prefix=low["hash"][:2])
    (q,) = report["quarantined_proteins"]
    assert (q["hash"], q["reason"], q["entity_hash"]) == (low["hash"], "not_standardized_form", A)
    assert read_rows(out, "protein_entity") == []


def test_a_corrupted_stored_hash_is_quarantined_with_the_hash_it_should_have(tmp_path, term_map):
    bad = dict(fx.protein_row(fx.P_A))
    bad["hash"] = "000002d3" + bad["hash"][8:]
    vault = fx.build_vault(tmp_path / "v", proteins=[bad])
    report, _ = run(vault, tmp_path, term_map)
    (q,) = report["quarantined_proteins"]
    assert (q["hash"], q["sequence_sha256"]) == (bad["hash"], A)


def test_a_fixture_protein_with_a_truncated_sequence_cannot_load(tmp_path, term_map):
    # fixture sequences are cut to 60 residues; this real row (157 aa) therefore fails the hash check
    vault = fx.build_vault(tmp_path / "v", proteins=[fx.P_TRUNCATED])
    report, out = run(vault, tmp_path, term_map, prefix=fx.P_TRUNCATED["hash"][:2])
    assert read_rows(out, "protein_entity") == []
    assert report["quarantined_proteins"][0]["size"] != report["quarantined_proteins"][0]["sequence_length"]


def test_prefix_selects_only_its_proteins(tmp_path, term_map):
    vault = main_vault(tmp_path / "vault")
    report, out = run(vault, tmp_path, term_map, prefix="06")
    assert [r["entity_hash"] for r in read_rows(out, "protein_entity")] == [D]
    assert report["counts"]["proteins_rows_in_prefix"] == 1
    # the rast/bakta/kofam rows of the 00 proteins belong to shard 00, not this one
    assert {r["subject_hash"] for r in links(out)} <= {D}


def test_an_empty_shard_is_a_valid_delivery(tmp_path, term_map):
    vault = main_vault(tmp_path / "vault")
    report, out = run(vault, tmp_path, term_map, prefix="7e")
    assert report["rows_per_table"]["protein_entity"] == 0
    cd.validate_delivery(out)


# -- RAST ------------------------------------------------------------------------------------


def test_rast_bifunctional_call_is_one_verbatim_text(shard00):
    _r, out, _ = shard00
    rast = of(links(out, vd.M_RAST), A)
    assert len(rast) == 1  # NOT split on ' / '
    text = R_BIFUNC["function"]
    assert " / " in text
    assert rast[0]["object_hash"] == fh(text)
    assert rast[0]["link_key"] == "" and rast[0]["metadata"] == "{}" and rast[0]["relation"] == "annotated_as"
    content = {r["entity_hash"]: r["definition"] for r in read_rows(out, "function_content")}
    assert content[fh(text)] == text  # display text is the verbatim RAST function


def test_rast_null_function_writes_nothing_and_stoplisted_is_skipped(shard00):
    report, out, _ = shard00
    assert of(links(out, vd.M_RAST), B) == []  # null function
    assert of(links(out, vd.M_RAST), C) == []  # 'hypothetical protein'
    counts = report["counts"]
    assert counts["rast_function_null"] == 1
    assert counts["rast_function_stoplisted"] == 1
    assert counts["rast_links"] == 1


def test_rast_rows_without_a_protein_are_dropped_and_counted(shard00):
    report, out, _ = shard00
    assert report["counts"]["rast_dropped_hash_not_in_proteins"] == 1
    assert fh(R_ORPHAN["function"]) not in {r["entity_hash"] for r in read_rows(out, "function_entity")}


def test_every_rast_row_of_a_protein_free_shard_is_dropped(tmp_path, term_map):
    # the real rast rows keep their own hashes (9506...): shard 95 has no proteins
    rows = [r for r in fx.ROWS["rast"] if r["hash"].startswith("95")]
    vault = fx.build_vault(tmp_path / "v", proteins=[fx.P_A], rast=rows)
    report, out = run(vault, tmp_path, term_map, prefix="95")
    assert report["counts"]["rast_dropped_hash_not_in_proteins"] == len(rows)
    assert report["rows_per_table"]["protein_x_function"] == 0
    cd.validate_delivery(out)


# -- Bakta ------------------------------------------------------------------------------------


def test_bakta_product_links_and_the_hypothetical_rows(shard00):
    report, out, _ = shard00
    bakta = links(out, vd.M_BAKTA)
    product_links = [r for r in bakta if r["link_key"] == ""]
    assert {r["subject_hash"]: r["object_hash"] for r in product_links} == {
        A: fh(B_TSAB["product"]),
        B: fh(B_SPH["product"]),
    }
    assert of(product_links, C) == []  # 'hypothetical protein'
    assert report["counts"]["bakta_product_stoplisted"] == 1  # shard 00: only C's row; D (capital H) is shard 06


def test_padded_text_is_stripped_for_display_and_the_hash_is_unchanged(tmp_path, term_map):
    padded = "  " + B_TSAB["product"] + " \t"
    rast = fx.rekey(R_BIFUNC, A, function="\n" + R_BIFUNC["function"] + "  ")
    vault = fx.build_vault(
        tmp_path / "v", proteins=[fx.P_A], bakta=[fx.rekey(B_TSAB, A, product=padded)], rast=[rast]
    )
    _r, out = run(vault, tmp_path, term_map)
    content = {r["entity_hash"]: r["definition"] for r in read_rows(out, "function_content")}
    for text in (B_TSAB["product"], R_BIFUNC["function"]):
        assert fh(text) == fh(" " + text + "  ")  # the hash is the standardizer's, padding or not
        assert content[fh(text)] == text  # display text is stripped
    assert {r["object_hash"] for r in of(links(out), A)} >= {fh(B_TSAB["product"]), fh(R_BIFUNC["function"])}


def test_bakta_capital_h_hypothetical_row_is_stoplisted_case_insensitively(tmp_path, term_map):
    vault = main_vault(tmp_path / "vault")
    report, out = run(vault, tmp_path, term_map, prefix="06")
    assert B_CAP_H["product"] == "Hypothetical protein" and B_CAP_H["hypothetical"] is None
    assert [r for r in links(out, vd.M_BAKTA) if r["link_key"] == ""] == []
    assert report["counts"]["bakta_product_stoplisted"] == 1


def test_bakta_term_links_use_the_term_curie_and_the_by_definition_text(shard00):
    report, out, _ = shard00
    sph = of(links(out, vd.M_BAKTA), B)
    by_key = {r["link_key"]: r for r in sph}
    # GO, EC, KO and COG terms of the sphingomyelinase row, from W1's map
    assert set(by_key) == {"", "KO:K01117", "COG:COG3568", "EC:3.1.4.12", "GO:0004767", "GO:0005576"}
    for curie in set(by_key) - {""}:
        text = TERMS[curie][0]
        assert by_key[curie]["object_hash"] == fh(text)
        assert json.loads(by_key[curie]["metadata"]) == {"term_id": curie}
    # the KO and the EC point at the same function text under different link_keys
    assert by_key["KO:K01117"]["object_hash"] == by_key["EC:3.1.4.12"]["object_hash"]
    assert B_SPH["psc"]["go_ids"] == ["GO:0004767", "GO:0005576", "GO:0031640"]
    counts = report["counts"]
    assert counts["bakta_term_absent_from_map:go"] == 3  # GO:0031640 (B) + GO:0008948, GO:0015081 (C)
    assert counts["bakta_term_absent_from_map:ec"] == 1  # 7.2.4.2 (C)
    assert counts["bakta_term_links:go"] == 3 and counts["bakta_term_links:ko"] == 1
    assert counts["bakta_term_links:cog"] == 2 and counts["bakta_term_links:ec"] == 1
    # a stop-listed product still yields its term links (C: GO:0006814 is in the map)
    assert [(r["link_key"]) for r in of(links(out, vd.M_BAKTA), C)] == ["GO:0006814"]


def test_bakta_rows_of_another_version_write_nothing(tmp_path, term_map):
    other = fx.rekey(B_SPH, B, bakta_version="1.9.3")
    other_db = fx.rekey(B_TSAB, A, db_version="5.1")
    other_type = fx.rekey(B_HYPO, C, db_type="light")
    vault = fx.build_vault(
        tmp_path / "v", proteins=[fx.P_A, fx.P_B, fx.P_C], bakta=[other, other_db, other_type]
    )
    report, out = run(vault, tmp_path, term_map)
    assert links(out) == []
    assert read_rows(out, "protein_alias") == []  # aliases of such a row are not written either
    assert report["counts"]["bakta_dropped_version_mismatch"] == 3


def test_bakta_aliases_come_from_psc_pscc_and_ups_and_only_when_present(shard00):
    _r, out, _ = shard00
    aliases = {(r["entity_hash"], r["alias_source"]): r["alias_id"] for r in read_rows(out, "protein_alias")}
    assert aliases == {
        (A, "uniref90"): "UniRef90_O25691",
        (A, "uniref50"): "UniRef50_O25691",
        (A, "uniparc"): "UPI001E37D67F",
        (B, "uniref90"): "UniRef90_P11889",
        (B, "uniref50"): "UniRef50_P11889",
        (C, "uniref90"): "UniRef90_A0A6H9Y611",  # pscc is null: no uniref50, ups null: no uniparc
    }
    assert "protein_md5" not in {r["alias_source"] for r in read_rows(out, "protein_alias")}
    for row in read_rows(out, "protein_alias"):
        assert row["entity_type"] == "protein" and row["observation"] == "present"


def test_uniref50_is_read_from_pscc_not_psc(tmp_path, term_map):
    row = fx.rekey(B_TSAB, A)
    row["psc"] = {**row["psc"], "uniref50_id": "UniRef50_FROM_PSC"}
    vault = fx.build_vault(tmp_path / "v", proteins=[fx.P_A], bakta=[row])
    _r, out = run(vault, tmp_path, term_map)
    aliases = {r["alias_source"]: r["alias_id"] for r in read_rows(out, "protein_alias")}
    assert aliases["uniref50"] == B_TSAB["pscc"]["uniref50_id"]


def test_an_alias_source_missing_from_the_vocabulary_stops_the_run(tmp_path, term_map, monkeypatch):
    vault = main_vault(tmp_path / "vault")
    monkeypatch.setattr(vd, "_ALIAS_SOURCES", ("uniref90", "uniref50", "uniref_nonexistent"))
    with pytest.raises(vd.VaultShardError, match="not in the clearinghouse alias vocabulary"):
        run(vault, tmp_path, term_map)


# -- KofamScan ---------------------------------------------------------------------------------


def test_kofam_writes_one_link_per_hits_element_and_never_best_ko(shard00):
    report, out, _ = shard00
    kofam = links(out, vd.M_KOFAM)
    many = of(kofam, B)
    hit_kos = [h["ko"] for h in K_MANY["hits"]]
    assert len(hit_kos) == 35 and K_MANY["best_ko"] == "K09667" and "K09667" not in hit_kos
    assert min(h["rank"] for h in K_MANY["hits"]) > 1  # no rank-1 element at all
    expected = sorted(f"KO:{k}" for k in hit_kos if f"KO:{k}" in TERMS and TERMS[f"KO:{k}"][1] == "loaded")
    assert expected == ["KO:K03350", "KO:K24929"]
    assert sorted(r["link_key"] for r in many) == expected  # several links, from hits[]
    for row in many:
        assert json.loads(row["metadata"]) == {"term_id": row["link_key"], "ko_id": row["link_key"]}
        assert row["object_hash"] == fh(TERMS[row["link_key"]][0])
    # best_ko (K09667 / K22003 / K14742) is in the map and is NEVER linked
    linked = {r["link_key"] for r in kofam}
    assert not linked & {"KO:K09667", "KO:K22003", "KO:K14742"}
    assert report["counts"]["kofam_term_absent_from_map:ko"] == 33  # 35 hits - 2 mapped


def test_kofam_row_whose_only_hit_is_not_rank_one_still_links_it(shard00):
    _r, out, _ = shard00
    assert K_ONE["hits"][0]["rank"] == 2 and K_ONE["best_ko"] == "K22003"
    assert [r["link_key"] for r in of(links(out, vd.M_KOFAM), C)] == ["KO:K02020"]


def test_kofam_row_without_a_ko_writes_nothing_even_when_best_ko_is_set(shard00):
    report, out, _ = shard00
    assert K_NONE["hits"] == [] and K_NONE["best_ko"] == "K14742" and K_NONE["n_hits"] == 1
    assert of(links(out, vd.M_KOFAM), A) == []
    assert report["counts"]["kofam_no_ko"] == 1


def test_kofam_quarantined_ko_writes_nothing_and_is_counted(tmp_path, term_map):
    vault = main_vault(tmp_path / "vault")
    report, out = run(vault, tmp_path, term_map, prefix="06")
    assert of(links(out, vd.M_KOFAM), D) == []
    assert report["counts"]["kofam_term_function_text_quarantined:ko"] == 1


def test_kofam_non_hex_key_is_dropped_and_counted_once_across_shards(tmp_path, term_map):
    vault = main_vault(tmp_path / "vault")
    reports = {p: run(vault, tmp_path, term_map, prefix=p, name=f"o{p}")[0] for p in ("00", "06", "ff")}
    dropped = {p: r["counts"].get("kofam_non_hex_key_dropped", 0) for p, r in reports.items()}
    assert dropped == {"00": 0, "06": 0, "ff": 1}  # 'gene_N' keys sort after every hash: shard ff owns them
    assert sum(r["counts"].get("kofam_dropped_hash_not_in_proteins", 0) for r in reports.values()) == 1


def test_kofam_hash_without_a_protein_is_dropped_and_counted(shard00):
    report, out, _ = shard00
    assert report["counts"]["kofam_dropped_hash_not_in_proteins"] == 1
    assert {r["subject_hash"] for r in read_rows(out, schema.PROTEIN_X_FUNCTION)} <= {A, B, C}


# -- functions, methods -------------------------------------------------------------------------


def test_function_rows_are_the_distinct_loadable_texts_sorted(shard00):
    _r, out, _ = shard00
    entities = read_rows(out, "function_entity")
    contents = read_rows(out, "function_content")
    hashes = [r["entity_hash"] for r in entities]
    assert hashes == sorted(hashes) == [r["entity_hash"] for r in contents]
    assert len(hashes) == len(set(hashes))
    linked = {r["object_hash"] for r in links(out)}
    assert set(hashes) == linked  # every linked function has a row, and nothing else has
    for row in contents:
        assert fh(row["definition"]) == row["entity_hash"]
        assert not schema.is_stoplisted_function(row["definition"])
    assert fh("hypothetical protein") not in set(hashes)
    assert {r["entity_type"] for r in entities} == {"function"}


def test_the_three_vault_methods_and_their_digests(shard00):
    report, out, vault = shard00
    methods = {r["method_name"]: r for r in read_rows(out, "method")}
    assert set(methods) == {vd.M_RAST, vd.M_BAKTA, vd.M_KOFAM}
    assert vd.M_RAST == "rast_api@2018-0531/funcfinder-vault"
    assert vd.M_BAKTA == "bakta@1.11.4/funcfinder-vault"
    assert vd.M_KOFAM == "kofamscan@unknown/funcfinder-vault"

    def digest(stack: str) -> str:
        lines = ""
        for path in sorted((vault / stack).glob("proteins_*.parquet")):
            lines += f"{path.name}\t{path.stat().st_size}\t{pq.ParquetFile(path).metadata.num_rows}\n"
        return hashlib.sha256(lines.encode()).hexdigest()

    assert methods[vd.M_RAST]["source_dataset"] == f"funcfinder-vault:rast@{digest('rast')}"
    assert methods[vd.M_BAKTA]["source_dataset"] == f"funcfinder-vault:bakta@{digest('bakta')}"
    assert methods[vd.M_KOFAM]["source_dataset"] == f"funcfinder-vault:kofam_stack@{digest('kofam_stack')}"
    assert methods[vd.M_BAKTA]["parameters_json"] == '{"db_type":"full","db_version":"6.0","parameter_status":"unknown"}'
    assert methods[vd.M_KOFAM]["parameters_json"] == '{"parameter_status":"unknown"}'
    assert methods[vd.M_RAST]["parameters_json"] == '{"parameter_status":"unknown"}'
    assert methods[vd.M_BAKTA]["algorithm_version"] == "1.11.4"
    assert methods[vd.M_KOFAM]["algorithm_version"] == "unknown"
    assert methods[vd.M_RAST]["algorithm_version"] == "2018-0531"
    for m in methods.values():
        assert m["parameter_set_hash"] == parameter_set_hash(json.loads(m["parameters_json"]))
    # every link cites a delivered method; the parameter registry resolves
    assert {r["method_name"] for r in links(out)} <= set(methods)
    assert {r["parameter_set_hash"] for r in read_rows(out, "parameter_set")} == {
        m["parameter_set_hash"] for m in methods.values()
    }
    assert report["vault_stacks"]["bakta"]["digest"] == digest("bakta")


def test_the_digest_changes_when_a_stack_file_changes(tmp_path, term_map):
    v1 = main_vault(tmp_path / "v1")
    v2 = main_vault(tmp_path / "v2", row_group_size=2)  # same rows, different file bytes
    r1, _ = run(v1, tmp_path, term_map, name="o1")
    r2, _ = run(v2, tmp_path, term_map, name="o2")
    assert r1["vault_stacks"]["rast"]["digest"] != r2["vault_stacks"]["rast"]["digest"]


# -- the delivery contract, determinism, ordering ----------------------------------------------------


def test_the_output_validates_as_an_lw1_delivery(shard00):
    report, out, _ = shard00
    manifest = cd.validate_delivery(out)
    assert manifest["producer"] == vd.PRODUCER and manifest["standardizer_version"] == "2.0"
    tables = {b["table"] for b in manifest["batches"]}
    assert tables == {
        "parameter_set", "method", "function_entity", "function_content",
        "protein_entity", "protein_content", "protein_alias", "protein_x_function",
    }
    # the manifest's per-batch rows agree with the shard report
    for table, count in report["rows_per_table"].items():
        assert count == sum(b["rows"] for b in manifest["batches"] if b["table"] == table)
    # the delivery bridges to the shard-run inventory the consumer reads
    assert cd.write_run_inventory(out).is_file()


def test_the_streamed_content_digest_equals_the_contract_digest(shard00):
    _r, out, _ = shard00
    for table in vd._TABLE_ORDER:
        rows = read_rows(out, table)
        assert vd._content_sha256(rows) == cd.content_sha256(rows)
    assert vd._content_sha256([]) == cd.content_sha256([])
    one = [{"a": "é", "b": None}]
    assert vd._content_sha256(one) == cd.content_sha256(one)


def test_the_shard_equals_what_build_delivery_makes_of_the_same_rows(shard00, tmp_path):
    _r, out, _ = shard00
    manifest = cd.read_delivery(out)
    order = list(vd._TABLE_ORDER)
    rebuilt = cd.build_delivery(
        tmp_path / "rebuilt",
        [(t, read_rows(out, t)) for t in order],
        producer=vd.PRODUCER,
        observed_at=OBSERVED_AT,
        standardizer_version="2.0",
    )
    assert rebuilt["delivery_id"] == manifest["delivery_id"]
    assert [(b["table"], b["batch_id"], b["content_sha256"], b["hash_min"], b["hash_max"]) for b in rebuilt["batches"]] == [
        (b["table"], b["batch_id"], b["content_sha256"], b["hash_min"], b["hash_max"]) for b in manifest["batches"]
    ]


def test_every_table_is_sorted_by_its_fill_only_key(shard00):
    _r, out, _ = shard00
    for table in vd._TABLE_ORDER:
        keys = ci.key_columns_for_table(table)
        rows = read_rows(out, table)
        sort_keys = [tuple(str(r[c]) for c in keys) for r in rows]
        assert sort_keys == sorted(sort_keys), table
        assert len(set(sort_keys)) == len(sort_keys), f"{table} has duplicate fill-only keys"


def _tree(root: Path) -> dict[str, bytes]:
    return {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


def test_two_runs_over_the_same_input_are_byte_identical(tmp_path, term_map):
    vault = main_vault(tmp_path / "vault")
    _r1, out1 = run(vault, tmp_path, term_map, name="one")
    _r2, out2 = run(vault, tmp_path, term_map, name="two")
    t1, t2 = _tree(out1), _tree(out2)
    assert t1.keys() == t2.keys() and len(t1) >= 10
    assert all(t1[k] == t2[k] for k in t1)


def test_small_batches_split_a_table_and_still_validate(tmp_path, term_map):
    vault = main_vault(tmp_path / "vault")
    _a, whole = run(vault, tmp_path, term_map, name="whole")
    _b, split = run(vault, tmp_path, term_map, name="split", batch_proteins=1)
    manifest = cd.validate_delivery(split)
    assert sum(1 for b in manifest["batches"] if b["table"] == "protein_entity") == 3
    for table in vd._TABLE_ORDER:
        strip = lambda rows: [{k: v for k, v in r.items() if k != "ingest_batch_id"} for r in rows]  # noqa: E731
        assert strip(read_rows(split, table)) == strip(read_rows(whole, table)), table


def test_the_shard_manifest_reconciles(shard00):
    report, out, vault = shard00
    on_disk = json.loads((out / vd.SHARD_MANIFEST).read_text())
    assert on_disk == report
    assert report["prefix"] == "00" and report["stoplist_version"] == 1
    for rel, info in report["files"].items():
        assert ci.file_sha256(out / rel) == info["sha256"]
    assert report["vault_stacks"]["rast"]["footer_total_rows"] == pq.ParquetFile(vault / "rast" / "proteins_00000.parquet").metadata.num_rows
    c = report["counts"]
    # rast: every row in the prefix is kept, null, stop-listed, or dropped
    assert c["rast_rows_in_prefix"] == c["rast_links"] + c["rast_function_null"] + c["rast_function_stoplisted"] + c["rast_dropped_hash_not_in_proteins"]
    assert report["rows_per_table"]["protein_entity"] == c["proteins_rows_in_prefix"] == 3
    json.dumps(report)  # no floats, plain JSON


# -- reading the vault: footer selection and the output directory --------------------------------


def test_row_groups_are_selected_from_footer_min_max(tmp_path):
    rows = [fx.rekey(R_TRP, f"{p}{'0' * 62}") for p in ("00", "3a", "7e", "c4", "ff")]
    vault = fx.build_vault(tmp_path / "v", proteins=[fx.P_A], rast=rows, row_group_size=1)
    md = pq.ParquetFile(vault / "rast" / "proteins_00000.parquet").metadata
    assert md.num_row_groups == 5
    assert vd._row_groups_for_prefix(md, "3a") == [1]
    assert vd._row_groups_for_prefix(md, "00") == [0]
    assert vd._row_groups_for_prefix(md, "ff") == [4]
    assert vd._row_groups_for_prefix(md, "50") == []


def test_a_file_spanning_the_whole_range_is_read_for_every_prefix(tmp_path):
    rows = [fx.rekey(R_TRP, f"{p}{'0' * 62}") for p in ("00", "ff")]
    vault = fx.build_vault(tmp_path / "v", proteins=[fx.P_A], rast=rows)  # ONE row group spans 00..ff
    md = pq.ParquetFile(vault / "rast" / "proteins_00000.parquet").metadata
    for prefix in ("00", "3a", "c4", "ff"):
        assert vd._row_groups_for_prefix(md, prefix) == [0]


def test_the_last_shard_also_takes_row_groups_made_only_of_non_hex_keys():
    class Stats:
        has_min_max = True
        min, max = "gene_1", "gene_9"

    class Col:
        path_in_schema = "hash"
        statistics = Stats()

    class RG:
        num_columns = 1

        def column(self, _j):
            return Col()

    class MD:
        num_row_groups = 1

        def row_group(self, _i):
            return RG()

    assert vd._row_groups_for_prefix(MD(), "ff") == [0]
    assert vd._row_groups_for_prefix(MD(), "a0") == []


def test_ownership_of_a_key():
    assert vd._owner_of("ab" + "0" * 62) == "ab"
    assert vd._owner_of("gene_9") == "ff"
    assert vd._owner_of("AB00") == "ff"
    assert vd._owner_of(None) == "ff"


def test_the_output_directory_must_be_empty_and_the_prefix_valid(tmp_path, term_map):
    vault = main_vault(tmp_path / "vault")
    busy = tmp_path / "busy"
    busy.mkdir()
    (busy / "x").write_text("x")
    with pytest.raises(vd.VaultShardError, match="not empty"):
        vd.transform_vault_shard(vault, "00", term_map, busy, observed_at=OBSERVED_AT)
    for bad in ("0", "000", "0G", "AA", ""):
        with pytest.raises(vd.VaultShardError, match="two lowercase hex"):
            vd.transform_vault_shard(vault, bad, term_map, tmp_path / "p", observed_at=OBSERVED_AT)
    with pytest.raises(vd.VaultShardError, match="observed_at"):
        vd.transform_vault_shard(vault, "00", term_map, tmp_path / "q", observed_at="yesterday")


def test_a_term_map_with_the_wrong_header_is_refused(tmp_path):
    vault = main_vault(tmp_path / "vault")
    bad = tmp_path / "bad.tsv"
    bad.write_text("a\tb\n1\t2\n")
    with pytest.raises(vd.VaultShardError, match="header"):
        vd.transform_vault_shard(vault, "00", bad, tmp_path / "o", observed_at=OBSERVED_AT)


def test_the_curie_form_is_the_one_w_seed_uses():
    tm = vd._TermMap({})
    for kind, value in (("ko", "K00001"), ("cog", "COG0187"), ("ec", "5.6.2.2"), ("go", "GO:0003677")):
        assert tm.curie(kind, value) == standardize("ontology_term", gl._term_curie(kind, value))
    assert tm.curie("ko", "K00001") == "KO:K00001"


# -- the CLI ---------------------------------------------------------------------------------------------


def test_the_cli_verb_writes_a_shard_and_reports_it(tmp_path, term_map):
    vault = main_vault(tmp_path / "vault")
    out = tmp_path / "cli-out"
    result = CliRunner().invoke(
        main,
        [
            "clearinghouse", "vault-shard", "--prefix", "00", "--term-map", str(term_map),
            "--out", str(out), "--vault-root", str(vault), "--observed-at", OBSERVED_AT, "--json",
        ],
    )
    assert result.exit_code == 0, result.output
    envelope = json.loads(result.stdout)
    assert envelope["verb"] == "vault-shard"
    assert envelope["data"]["prefix"] == "00"
    assert envelope["data"]["rows_per_table"]["protein_entity"] == 3
    cd.validate_delivery(out)
    assert (out / vd.SHARD_MANIFEST).is_file()


def test_the_cli_verb_warns_about_a_quarantined_protein_and_refuses_over_the_limit(tmp_path, term_map):
    vault = fx.build_vault(tmp_path / "v", proteins=[corrupted(fx.P_A), fx.P_B])

    def invoke(out: str, *extra: str):
        return CliRunner().invoke(
            main,
            [
                "clearinghouse", "vault-shard", "--prefix", "00", "--term-map", str(term_map),
                "--out", str(tmp_path / out), "--vault-root", str(vault), "--observed-at", OBSERVED_AT, *extra,
            ],
        )

    ok = invoke("o", "--json")
    assert ok.exit_code == 0, ok.output
    envelope = json.loads(ok.stdout)
    assert [q["hash"] for q in envelope["data"]["quarantined_proteins"]] == [A]
    assert len(envelope["warnings"]) == 1 and A in envelope["warnings"][0]
    refused = invoke("o2", "--max-quarantined", "0")
    assert refused.exit_code != 0
    assert "vault hash" in refused.output
