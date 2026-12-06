"""Builds a tiny FuncFinder-vault directory (Parquet) from the REAL fixture rows.

``fixtures/vault_shard/vault-fixture-rows.json`` holds 100 rows copied verbatim
from Filipe Liu's vault (see the note in ``fixtures/vault_shard/README.md``).
Every annotation payload used by the lw-17 tests is one of those rows. Two
adaptations are unavoidable and are named where they happen:

* the fixture's annotation rows were sampled independently, so only a handful
  share a hash with a fixture protein. :func:`rekey` gives a real annotation row
  the hash of a real fixture protein; the payload is untouched;
* sequences in the fixture are cut to 60 characters. Only the fixture proteins
  whose full length is <= 60 carry their whole sequence, so only those can pass
  the sha256 check; they are the proteins the tests load.

No row is invented.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Mapping, Sequence

import pyarrow as pa
import pyarrow.parquet as pq

FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures" / "vault_shard"
ROWS = json.loads((FIXTURE_DIR / "vault-fixture-rows.json").read_text(encoding="utf-8"))


def _is_complete(row: Mapping[str, Any]) -> bool:
    return hashlib.sha256(row["sequence"].encode()).hexdigest() == row["hash"]


#: The fixture proteins whose stored sequence is complete (hash verifies).
COMPLETE_PROTEINS = {r["hash"][:8]: r for r in ROWS["proteins"] if _is_complete(r)}
P_A = COMPLETE_PROTEINS["000002d2"]  # 58 aa, 'ambiguous'
P_B = COMPLETE_PROTEINS["00069e89"]  # 54 aa, 'other'
P_C = COMPLETE_PROTEINS["00000114"]  # 59 aa, 'basic'
P_D = COMPLETE_PROTEINS["06101e17"]  # 3 aa, 'basic' (prefix 06)
#: A fixture protein whose sequence is cut to 60 of 157 residues: its hash cannot verify.
P_TRUNCATED = ROWS["proteins"][0]

_PROTEIN_SCHEMA = pa.schema(
    [
        ("hash", pa.string()),
        ("sequence", pa.string()),
        ("size", pa.int32()),
        ("kind", pa.string()),
        ("md5", pa.string()),
        ("n_ambiguous", pa.int32()),
        ("n_stop", pa.int32()),
        ("starts_with_m", pa.bool_()),
    ]
)
_RAST_SCHEMA = pa.schema([(c, pa.large_string()) for c in ("hash", "hit_count", "weighted_hit_count", "function", "function_sha256")])
_KOFAM_SCHEMA = pa.schema(
    [
        ("hash", pa.string()),
        ("n_hits", pa.int32()),
        ("best_ko", pa.string()),
        ("best_score", pa.float32()),
        ("second_score", pa.float32()),
        (
            "hits",
            pa.list_(
                pa.struct(
                    [("ko", pa.string()), ("score", pa.float32()), ("evalue", pa.float64()), ("bias", pa.float32()), ("rank", pa.int32())]
                )
            ),
        ),
        ("jobs", pa.list_(pa.string())),
    ]
)
# A projection of the vault's bakta/ schema: every column the transform could touch,
# the nested layout as in the footers (vault-parquet-followup.md section A.2).
_BAKTA_SCHEMA = pa.schema(
    [
        ("hash", pa.string()),
        ("product", pa.string()),
        ("hypothetical", pa.bool_()),
        (
            "psc",
            pa.struct(
                [
                    ("uniref90_id", pa.string()),
                    ("uniref50_id", pa.string()),
                    ("product", pa.string()),
                    ("gene", pa.string()),
                    ("cog_id", pa.string()),
                    ("cog_category", pa.string()),
                    ("kegg_orthology_id", pa.string()),
                    ("ec_ids", pa.list_(pa.string())),
                    ("go_ids", pa.list_(pa.string())),
                ]
            ),
        ),
        ("pscc", pa.struct([("uniref50_id", pa.string()), ("product", pa.string())])),
        ("ups", pa.struct([("uniparc_id", pa.string()), ("uniref100_id", pa.string())])),
        ("bakta_version", pa.string()),
        ("db_version", pa.string()),
        ("db_type", pa.string()),
    ]
)


def rekey(row: Mapping[str, Any], new_hash: str, **overrides: Any) -> dict[str, Any]:
    """A fixture row with another hash (and, for derived cases, named overrides)."""
    out = {k: v for k, v in row.items() if not k.startswith("_")}
    out["hash"] = new_hash
    out.update(overrides)
    return out


def _strip(row: Mapping[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in row.items() if not k.startswith("_")}


def protein_row(row: Mapping[str, Any]) -> dict[str, Any]:
    return _strip(row)


def rast_fixture(**match: Any) -> dict[str, Any]:
    """The first fixture RAST row whose fields equal ``match`` (e.g. ``function=None``)."""
    for row in ROWS["rast"]:
        if all(row.get(k) == v for k, v in match.items()):
            return row
    raise LookupError(match)


def rast_starting(prefix: str) -> dict[str, Any]:
    return next(r for r in ROWS["rast"] if (r["function"] or "").startswith(prefix))


def bakta_fixture(index: int) -> dict[str, Any]:
    return ROWS["bakta"][index]


def kofam_fixture(index: int) -> dict[str, Any]:
    return ROWS["kofam_stack"][index]


def _table(rows: Sequence[Mapping[str, Any]], schema: pa.Schema) -> pa.Table:
    cleaned = []
    for row in rows:
        row = _strip(row)
        cleaned.append({name: row.get(name) for name in schema.names})
    return pa.Table.from_pylist(cleaned, schema=schema)


def _write(path: Path, rows: Sequence[Mapping[str, Any]], schema: pa.Schema, row_group_size: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    ordered = sorted(rows, key=lambda r: r["hash"])
    pq.write_table(_table(ordered, schema), path, row_group_size=row_group_size)


def build_vault(
    root: Path,
    *,
    proteins: Sequence[Mapping[str, Any]],
    rast: Sequence[Mapping[str, Any]] = (),
    bakta: Sequence[Mapping[str, Any]] = (),
    kofam: Sequence[Mapping[str, Any]] = (),
    row_group_size: int | None = None,
) -> Path:
    """Write ``root/{proteins,rast,bakta,kofam_stack}/proteins_00000.parquet``."""
    root = Path(root)
    _write(root / "proteins" / "proteins_00000.parquet", proteins, _PROTEIN_SCHEMA, row_group_size)
    _write(root / "rast" / "proteins_00000.parquet", rast, _RAST_SCHEMA, row_group_size)
    _write(root / "bakta" / "proteins_00000.parquet", bakta, _BAKTA_SCHEMA, row_group_size)
    _write(root / "kofam_stack" / "proteins_00000.parquet", kofam, _KOFAM_SCHEMA, row_group_size)
    return root
