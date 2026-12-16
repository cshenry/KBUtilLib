"""The frozen pilot sets, and the lock that keeps the test set frozen.

Three files were frozen on 2026-12-07 under
``gold/pilots-v0/`` with their sha256 recorded in ``MANIFEST.json``:

====================  =====  =============================================
file                      n  role
====================  =====  =============================================
``tuning_300.tsv``      300  the tuning pilot; every arm answers these
``test_500.tsv``        500  FROZEN -- finalists only, once, later
``hard_rxn_100.tsv``    100  reaction-only add-on, no EC route
====================  =====  =============================================

WHY ``test_500`` IS GUARDED IN CODE AND NOT ONLY IN THE INSTRUCTIONS.

"No tuning loop may read it" is a property of every future caller, and a rule
that lives only in a document is enforced by whoever remembers it.  The loader
therefore REFUSES the test set unless the caller passes
``unlock_frozen_test=True`` *and* a written reason, which lands in the returned
:class:`Pilot` and so in anything that records it.  The guard is cheap and it
makes an accidental read impossible rather than merely discouraged -- a
distinction that matters because a leak is undetectable after the fact: scores
on a contaminated test set look entirely normal.

The hashes are verified on every load, not once at freeze time, because the
files live on a Dropbox-synced path that four machines write to.
"""

from __future__ import annotations

import csv
import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Mapping, Optional, Sequence, Tuple

from .ids import ec_id, go_id, normalise_set

PILOTS_DIR = Path(
    "/home/chenry/Dropbox/Science/runs/ontology-harmonization/gold/pilots-v0"
)

TUNING = "tuning_300.tsv"
FROZEN_TEST = "test_500.tsv"
HARD_RXN = "hard_rxn_100.tsv"

#: The three query types, and which pilot files carry gold for each.
QUERY_TYPES = ("ec", "go", "rxn")


class FrozenTestLeak(RuntimeError):
    """Raised when something tries to read the frozen test set unguarded."""


@dataclass(frozen=True)
class GoldItem:
    """One pilot item: the query it poses and the gold for each query type."""

    item_id: str
    query_string: str
    gold: Mapping[str, frozenset]
    meta: Mapping[str, str] = field(default_factory=dict)

    def gold_for(self, query_type: str) -> frozenset:
        return self.gold.get(query_type, frozenset())

    def has(self, query_type: str) -> bool:
        return bool(self.gold.get(query_type))


@dataclass(frozen=True)
class Pilot:
    """A loaded pilot file, with the hash it was verified against."""

    name: str
    path: Path
    sha256: str
    items: Tuple[GoldItem, ...]
    unlocked_reason: str = ""

    def __len__(self) -> int:
        return len(self.items)

    @property
    def by_id(self) -> Dict[str, GoldItem]:
        return {i.item_id: i for i in self.items}

    def with_gold(self, query_type: str) -> Tuple[GoldItem, ...]:
        """Only the items that carry gold for *query_type*.

        ``hard_rxn_100`` carries reaction gold and no EC or GO, so an ``ec``
        caller must get an empty tuple rather than 100 items with empty gold:
        an item with no gold is not a zero score, it is not a measurement.
        """
        return tuple(i for i in self.items if i.has(query_type))

    def identity(self) -> Dict[str, object]:
        return {
            "name": self.name,
            "path": str(self.path),
            "sha256": self.sha256,
            "n": len(self.items),
            "unlocked_reason": self.unlocked_reason,
        }


def sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def manifest(pilots_dir: Path = PILOTS_DIR) -> Dict[str, object]:
    return json.loads((Path(pilots_dir) / "MANIFEST.json").read_text())


def _rows(path: Path) -> Sequence[Mapping[str, str]]:
    with open(path, encoding="utf8", newline="") as fh:
        return tuple(csv.DictReader(fh, delimiter="\t"))


def _gold_of(row: Mapping[str, str]) -> Dict[str, frozenset]:
    """Read whichever gold columns this pilot file carries.

    ``hard_rxn_100`` has no ``gold_ec``/``gold_go`` columns at all, so the keys
    are built from what is present rather than from a fixed list.
    """
    gold: Dict[str, frozenset] = {}
    if row.get("gold_ec"):
        gold["ec"] = frozenset({ec_id(row["gold_ec"])})
    if row.get("gold_go"):
        gold["go"] = frozenset({go_id(row["gold_go"])})
    if row.get("gold_reactions"):
        gold["rxn"] = normalise_set(row["gold_reactions"].split(","), "rxn")
    return gold


#: Columns that are gold or the query itself; everything else is strata meta.
_NOT_META = {"item_id", "query_string", "gold_ec", "gold_go", "gold_reactions"}


def load_pilot(
    name: str,
    *,
    pilots_dir: Path = PILOTS_DIR,
    unlock_frozen_test: bool = False,
    reason: str = "",
) -> Pilot:
    """Load and hash-verify one pilot file.

    Raises :class:`FrozenTestLeak` for :data:`FROZEN_TEST` unless both
    *unlock_frozen_test* and a non-empty *reason* are given.
    """
    pilots_dir = Path(pilots_dir)
    if name == FROZEN_TEST and not (unlock_frozen_test and reason.strip()):
        raise FrozenTestLeak(
            f"{name} is the FROZEN test set: no tuning loop may read it, and "
            "no one may look at scores on it. Only the finalists run on it, "
            "once. To read it you must pass unlock_frozen_test=True AND a "
            "written reason, which is recorded in the returned Pilot."
        )

    path = pilots_dir / name
    declared = (
        (manifest(pilots_dir).get("files") or {}).get(name) or {}
    ).get("sha256")
    actual = sha256_of(path)
    if declared and declared != actual:
        raise RuntimeError(
            f"{path} does not match MANIFEST.json: declared {declared}, "
            f"actual {actual}. The frozen pilots have changed under us; "
            "refusing to score against an unknown set."
        )

    items = tuple(
        GoldItem(
            item_id=str(r["item_id"]),
            query_string=str(r["query_string"]),
            gold=_gold_of(r),
            meta={k: v for k, v in r.items() if k not in _NOT_META},
        )
        for r in _rows(path)
    )
    return Pilot(
        name=name,
        path=path,
        sha256=actual,
        items=items,
        unlocked_reason=reason.strip() if name == FROZEN_TEST else "",
    )


def load_tuning(pilots_dir: Path = PILOTS_DIR) -> Pilot:
    """The 300-item tuning pilot."""
    return load_pilot(TUNING, pilots_dir=pilots_dir)


def load_hard_rxn(pilots_dir: Path = PILOTS_DIR) -> Pilot:
    """The 100-item reaction-only add-on."""
    return load_pilot(HARD_RXN, pilots_dir=pilots_dir)


def sweep_items(
    query_type: str, pilots_dir: Path = PILOTS_DIR
) -> Tuple[GoldItem, ...]:
    """Every item this sweep asks *query_type* of.

    ``ec`` and ``go`` are the 300 tuning items.  ``rxn`` is those 300 PLUS the
    100 hard add-on, which is the whole reason the add-on exists: the reaction
    council must not be tuned only on easy EC-bearing strings.
    """
    tuning = load_tuning(pilots_dir).with_gold(query_type)
    if query_type != "rxn":
        return tuning
    return tuning + load_hard_rxn(pilots_dir).with_gold("rxn")
