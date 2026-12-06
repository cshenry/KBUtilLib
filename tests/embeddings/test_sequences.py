import json

import pytest

from kbutillib.domains.ai.embeddings.sequences import SequenceSet, prepare_sequence
from kbutillib.domains.ai.embeddings.translate import SequenceSkip, translate_dna


@pytest.mark.parametrize(("dna", "table", "protein"), [
    (" gUg\n gtg uaa ", 11, "MV"),
    ("GTGGTGTAA", 1, "VV"),
    ("CTGCTG", 1, "ML"),
    ("GCTGTA", 11, "AV"),
    *[(codon + "GCT", 11, "MA") for codon in ("TTG", "CTG", "ATT", "ATC", "ATA")],
])
def test_translation(dna, table, protein):
    assert translate_dna(dna, translation_table=table) == protein


@pytest.mark.parametrize(("dna", "reason"), [
    ("ATGTAGTAA", "internal_stop"),
    ("ATGTAAATG", "internal_stop"),
    ("ATGT", "invalid_dna_length"),
    ("ATN", "invalid_dna_alphabet"),
    ("TAA", "empty"),
    ("\t \n", "empty"),
])
@pytest.mark.parametrize("codon_mode", [True, False])
def test_dna_skips_precede_truncation(dna, reason, codon_mode):
    with pytest.raises(SequenceSkip, match=f"^{reason}$"):
        prepare_sequence(dna, modality="dna", max_units=1, codon_mode=codon_mode)


@pytest.mark.parametrize(("modality", "value", "codon_mode", "text", "model_input"), [
    ("protein", " \tAC xbzUo* ", False, "AC", "protein"),
    ("dna", "GUg AGC AAG\nUAA", False, "MS", "translated_protein"),
    ("dna", "GUg AGC AAG\nUAA", True, "GTG AGC", "codons"),
])
def test_prepare_sequence(modality, value, codon_mode, text, model_input):
    result = prepare_sequence(value, modality=modality, codon_mode=codon_mode, max_units=2)
    assert (result.text, result.model_input) == (text, model_input)
    assert result.truncated == {"original": 7 if modality == "protein" else 3, "used": 2}


@pytest.mark.parametrize(("value", "reason"), [(" ", "empty"), ("M*Q", "invalid_protein_alphabet"),
                                               ("AJ", "invalid_protein_alphabet")])
def test_protein_skips(value, reason):
    with pytest.raises(SequenceSkip, match=reason):
        prepare_sequence(value, modality="protein", max_units=1)


def test_sequence_set_accepts_defects_for_per_model_processing(tmp_path):
    path = tmp_path / "input.json"
    sequences = {" row ": "", "bad": "X", "internal": "TAATGA"}
    path.write_text(json.dumps({"schema_version": 1, "modality": "dna", "sequences": sequences}))
    parsed = SequenceSet.open(path)
    assert parsed.modality == "dna"
    assert parsed.sequences == sequences
    assert list(parsed.sequences) == list(sequences)


@pytest.mark.parametrize("document", [
    "[]",
    '{"modality":"dna","sequences":{"x":"ATG"}}',
    '{"schema_version":true,"modality":"dna","sequences":{"x":"ATG"}}',
    '{"schema_version":2,"modality":"dna","sequences":{"x":"ATG"}}',
    '{"schema_version":1,"modality":"rna","sequences":{"x":"ATG"}}',
    '{"schema_version":1,"modality":"dna"}',
    '{"schema_version":1,"modality":"dna","sequences":{}}',
    '{"schema_version":1,"modality":"dna","sequences":{"x":null}}',
    '{"schema_version":1,"modality":"dna","sequences":{"x":"A","x":"B"}}',
    '{"schema_version":1,"modality":"dna","sequences":{" ":"ATG"}}',
    r'{"schema_version":1,"modality":"dna","sequences":{"x\r":"ATG"}}',
    r'{"schema_version":1,"modality":"dna","sequences":{"x\n":"ATG"}}',
])
def test_sequence_set_refuses_structural_defects(document, tmp_path):
    path = tmp_path / "input.json"
    path.write_text(document)
    with pytest.raises(ValueError):
        SequenceSet.open(path)
