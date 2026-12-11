"""Standard and bacterial CDS translation without a model or Biopython."""

from itertools import product
from typing import Literal

TranslationTable = Literal[1, 11]

# Both tables use these amino acids for internal codons in T, C, A, G order.
_CODONS = dict(zip(
    map("".join, product("TCAG", repeat=3)),
    "FFLLSSSSYY**CC*WLLLLPPPPHHQQRRRRIIIMTTTTNNKKSSRRVVVVAAAADDEEGGGG",
))
_STARTS = {
    1: frozenset({"ATG", "TTG", "CTG"}),
    11: frozenset({"ATG", "GTG", "TTG", "CTG", "ATT", "ATC", "ATA"}),
}


class SequenceSkip(ValueError):
    """A sequence-level defect that can be recorded in the result manifest."""


def _validate_table(table: TranslationTable) -> None:
    if type(table) is not int or table not in _STARTS:
        raise ValueError("translation_table must be 1 or 11")


def cds_codons(sequence: str, *, translation_table: TranslationTable = 11) -> tuple[str, ...]:
    """Validate a CDS and return its codons after removing one terminal stop."""
    _validate_table(translation_table)
    dna = "".join(sequence.split()).upper().replace("U", "T")
    if set(dna) - set("ACGT"):
        raise SequenceSkip("invalid_dna_alphabet")
    if len(dna) % 3:
        raise SequenceSkip("invalid_dna_length")
    codons = tuple(dna[i:i + 3] for i in range(0, len(dna), 3))
    if codons and _CODONS[codons[-1]] == "*":
        codons = codons[:-1]
    if any(_CODONS[codon] == "*" for codon in codons):
        raise SequenceSkip("internal_stop")
    if not codons:
        raise SequenceSkip("empty")
    return codons


def _translate_codons(codons: tuple[str, ...], table: TranslationTable) -> str:
    first = "M" if codons[0] in _STARTS[table] else _CODONS[codons[0]]
    return first + "".join(_CODONS[codon] for codon in codons[1:])


def translate_dna(
    sequence: str, *, translation_table: TranslationTable = 11, cds: bool = True,
) -> str:
    """Translate DNA, applying CDS initiation and stop rules by default.

    Use `cds=False` for a literal codon translation, including stop codons.
    """
    if not cds:
        _validate_table(translation_table)
        dna = "".join(sequence.split()).upper().replace("U", "T")
        if not dna or len(dna) % 3:
            raise SequenceSkip("invalid_dna_length")
        try:
            return "".join(_CODONS[dna[i:i + 3]] for i in range(0, len(dna), 3))
        except KeyError as exc:
            raise SequenceSkip("invalid_dna_alphabet") from exc
    return _translate_codons(
        cds_codons(sequence, translation_table=translation_table), translation_table
    )
