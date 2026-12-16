"""Namespace normalisation for the three query types of the tuning sweep.

Every id in this study arrives in more than one spelling, and each mismatch
silently scores a correct answer as wrong.  All three were MEASURED on the
frozen pilots on 2026-12-07, not anticipated:

* **EC.**  ``candidates-current.tsv`` keys the retrieval universe on
  ``candidate_id = "EC:1.1.1.1"``, while the pilot gold column and
  ``build_ec_menus_v2.py``'s menu ids are BARE (``1.1.1.1``).  Checking the
  300 tuning golds against the unstripped universe reports **0 of 300
  present**; stripping the prefix reports **300 of 300**.  A scorer that
  skipped this step would have reported 0% accuracy for every arm and every
  model, and the failure looks exactly like a bad prompt.
* **GO.**  Terms carry ``alt_ids``, so two spellings of one term are one
  answer.  Resolution is to the canonical ``go_id``.
* **Reactions.**  ModelSEED template entries carry a compartment suffix
  (``rxn01975_c``); menus and gold are keyed on the bare id.

The functions are total and side-effect free: an id that matches no known
shape is returned stripped but otherwise untouched, because silently dropping
an unrecognised id would turn a menu defect into a scoring defect.
"""

from __future__ import annotations

import re
from typing import Iterable, Mapping, Optional

#: A full or partial EC, with or without an ``EC:`` prefix.  Partial numbers
#: (``1.1.1.-``) are in scope: ``ec_map@3`` puts roll-ups on the menu, so a
#: partial is a legitimate answer and must normalise rather than be discarded.
_EC = re.compile(r"^(?:EC:)?\s*([1-7])\.(\d+|-)\.(\d+|-)\.(n?\d+|-)$", re.I)

_GO = re.compile(r"^(?:GO[:_])?\s*(\d{7})$", re.I)

#: ModelSEED-style reaction id plus an optional single-letter compartment.
#: The prefix is NOT constrained to ``rxn``: the frozen pilots also carry
#: ``rxa45615`` and ``sul00003``, and a pattern that only accepted ``rxn``
#: would normalise those two to themselves by accident rather than by rule.
_RXN = re.compile(r"^([a-z]{3}\d{5,})(?:_([a-z]\d?))?$", re.I)


def ec_id(value: object) -> str:
    """``"EC:1.1.1.1"`` / ``"1.1.1.1"`` -> ``"1.1.1.1"``."""
    text = str(value or "").strip()
    m = _EC.match(text)
    if not m:
        return text.removeprefix("EC:").removeprefix("ec:").strip()
    return ".".join(m.groups())


def go_id(value: object) -> str:
    """``"GO:0048472"`` / ``"0048472"`` -> ``"GO:0048472"``."""
    text = str(value or "").strip()
    m = _GO.match(text)
    return f"GO:{m.group(1)}" if m else text


def rxn_id(value: object) -> str:
    """``"rxn01975_c"`` -> ``"rxn01975"``."""
    text = str(value or "").strip()
    m = _RXN.match(text)
    return m.group(1).lower() if m else text


#: ``query_type -> normaliser``.  The keys are the query-type names the sweep
#: uses end to end, so a caller never has to branch on the type itself.
NORMALISERS = {"ec": ec_id, "go": go_id, "rxn": rxn_id}


def normalise(value: object, query_type: str) -> str:
    """Normalise one id under *query_type*."""
    try:
        fn = NORMALISERS[query_type]
    except KeyError:
        raise ValueError(
            f"unknown query_type {query_type!r}; expected one of "
            f"{sorted(NORMALISERS)}"
        ) from None
    return fn(value)


def normalise_set(
    values: Optional[Iterable[object]], query_type: str
) -> frozenset:
    """Normalise an iterable of ids, dropping blanks.

    Blanks are dropped rather than kept as ``""`` because an empty selected
    set is how a DECLINE is represented downstream, and a set holding one
    empty string would read as an answer.
    """
    if not values:
        return frozenset()
    out = {normalise(v, query_type) for v in values}
    return frozenset(v for v in out if v)


def canonical_go(value: object, alt_to_canonical: Mapping[str, str]) -> str:
    """Normalise a GO id and then resolve an ``alt_id`` to its canonical term."""
    gid = go_id(value)
    return alt_to_canonical.get(gid, gid)
