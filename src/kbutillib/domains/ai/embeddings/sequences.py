"""SequenceSet parsing and per-model sequence preparation."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from .translate import SequenceSkip, TranslationTable, _translate_codons, _validate_table, cds_codons

Modality = Literal["protein", "dna"]
_PROTEIN_ALPHABET = frozenset("ACDEFGHIKLMNPQRSTVWYXBZUO")


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key {key!r}")
        result[key] = value
    return result


def _reject_json_constant(value):
    raise ValueError(f"invalid JSON constant {value}")


def read_json(path: Path):
    return json.loads(
        path.read_bytes().decode("utf-8"),
        object_pairs_hook=_unique_object,
        parse_constant=_reject_json_constant,
    )


def validate_ids(ids) -> None:
    seen = set()
    for identifier in ids:
        if not isinstance(identifier, str) or not identifier.strip() or any(
            delimiter in identifier for delimiter in ("\r", "\n")
        ):
            raise ValueError("ids must be non-blank, CR/LF-free strings")
        if identifier in seen:
            raise ValueError(f"duplicate ids: {identifier!r}")
        seen.add(identifier)


def validate_sequence_map(sequences: Mapping[str, str]) -> None:
    if not isinstance(sequences, Mapping) or not sequences:
        raise ValueError("sequences must be a non-empty map")
    validate_ids(sequences)
    if any(not isinstance(value, str) for value in sequences.values()):
        raise ValueError("sequence values must be strings")


@dataclass(frozen=True)
class SequenceSet:
    modality: Modality
    sequences: dict[str, str]

    @classmethod
    def open(cls, path: str | Path) -> SequenceSet:
        value = read_json(Path(path))
        if not isinstance(value, dict):
            raise ValueError("SequenceSet must be an object")
        version = value.get("schema_version")
        if type(version) is not int or version != 1:
            raise ValueError("SequenceSet schema_version must be 1")
        modality = value.get("modality")
        if modality not in ("protein", "dna"):
            raise ValueError("SequenceSet modality must be protein or dna")
        sequences = value.get("sequences")
        validate_sequence_map(sequences)
        return cls(modality, sequences)


@dataclass(frozen=True)
class PreparedSequence:
    text: str
    model_input: Literal["protein", "codons", "translated_protein"]
    original: int
    used: int

    @property
    def truncated(self) -> dict[str, int] | None:
        if self.used < self.original:
            return {"original": self.original, "used": self.used}
        return None


def prepare_sequence(
    sequence: str,
    *,
    modality: Modality,
    max_units: int,
    codon_mode: bool = False,
    translation_table: TranslationTable = 11,
) -> PreparedSequence:
    """Normalise and truncate, raising SequenceSkip for per-row defects."""
    _validate_table(translation_table)
    if type(max_units) is not int or max_units < 1:
        raise ValueError("max_units must be a positive integer")
    if modality == "dna":
        codons = cds_codons(sequence, translation_table=translation_table)
        original = len(codons)
        used = min(original, max_units)
        if codon_mode:
            return PreparedSequence(" ".join(codons[:used]), "codons", original, used)
        protein = _translate_codons(codons, translation_table)
        return PreparedSequence(protein[:used], "translated_protein", original, used)
    if modality != "protein" or codon_mode:
        raise ValueError("codon mode requires DNA and modality must be protein or dna")
    protein = "".join(sequence.split()).upper().removesuffix("*")
    if set(protein) - _PROTEIN_ALPHABET:
        raise SequenceSkip("invalid_protein_alphabet")
    if not protein:
        raise SequenceSkip("empty")
    return PreparedSequence(protein[:max_units], "protein", len(protein), min(len(protein), max_units))
