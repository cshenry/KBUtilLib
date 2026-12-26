"""lw-17: W3a stage 1 -- transform ONE hash-prefix shard of Filipe Liu's FuncFinder vault.

Runs on poplar. Reads the vault's Parquet stacks (``proteins/``, ``rast/``,
``bakta/``, ``kofam_stack/``) with pyarrow and writes ONE two-hex hash-prefix
shard as an lw-1 PREHASHED DELIVERY (:mod:`clearinghouse_delivery`): every row
already in clearinghouse shape and SORTED by its fill-only key. Nothing is
written to the lake and no network or BERDL access is made.

SCOPE (PRD ``clearinghouse-link-waves-v1``, W3 detail, Q29-Q34). Every hash in
``proteins/`` loads, except a protein quarantined because its sequence does not
hash to it. ``rast/`` rows whose hash is not in ``proteins/`` and
``kofam_stack`` keys that are not 64 lowercase hex are DROPPED AND COUNTED.

TABLES (each sorted by its fill-only key; see :func:`clearinghouse_ingest.key_columns_for_table`)

* ``protein_entity`` / ``protein_content``: one per ``proteins/`` hash, sequence
  inline, ``seq_length`` from ``size``. The sha256 of EVERY sequence is
  recomputed (it must equal the vault hash AND KBUtilLib's protein
  ``entity_hash``). A protein that fails is QUARANTINED: no entity, content,
  alias or link row is written for it, and ``vault-shard.json``
  ``quarantined_proteins`` names it. More than ``max_quarantined`` of them
  (default :data:`DEFAULT_MAX_QUARANTINED`) fails the whole shard, because that
  many is a broken stack and not a stray row.
* ``protein_alias``: ``uniref90`` <- ``psc.uniref90_id``, ``uniref50`` <-
  ``pscc.uniref50_id``, ``uniparc`` <- ``ups.uniparc_id``, only when present. No
  ``protein_md5`` (Q30). The three source names are checked against the alias
  vocabulary before anything is read; an unknown name stops the run.
* ``function_entity`` / ``function_content``: each distinct function text the
  shard links to, through the function standardizer, after stop-list v1.
* ``protein_x_function`` (relation ``annotated_as``):
    - RAST ``function`` VERBATIM, never split (a bifunctional ``A / B`` is ONE
      text); a null function writes nothing. Method :data:`M_RAST`.
    - Bakta ``product`` unless stop-listed, plus the Q23 term links from
      ``psc.go_ids`` / ``psc.ec_ids`` / ``psc.kegg_orthology_id`` /
      ``psc.cog_id`` to each term's by-definition function text (W1's persisted
      term map, read by the same reader W-seed uses), ``link_key`` and
      ``metadata.term_id`` the term CURIE. Method :data:`M_BAKTA`. A row whose
      ``bakta_version`` / ``db_version`` / ``db_type`` differ from
      1.11.4 / 6.0 / full writes NOTHING (links and aliases) and is counted.
    - KofamScan: ONE ROW PER ELEMENT of ``hits[]``. ``best_ko`` and
      ``hits[rank=1]`` are never read. ``link_key`` and ``metadata.ko_id`` are
      the KO CURIE (``KO:K00001``, the form the W1 map and W-seed use). A KO
      absent from the map, or quarantined / without text there, writes nothing
      and is counted. Method :data:`M_KOFAM`.
* ``method`` / ``parameter_set``: the three vault methods, ``source_dataset`` =
  ``funcfinder-vault:<stack>@<digest>`` where ``digest`` is the sha256 of the
  stack's sorted ``<file name>\\t<size>\\t<row count>\\n`` lines over its
  ``proteins_*.parquet`` files (:func:`stack_inventory`).

SELECTION BY FOOTER. A row group is read only when its footer min/max of
``hash`` can contain the prefix. ``proteins_00030`` and ``rast/`` files
00000-00029 span the whole range, so they are always read; every other file is
a sorted block and only its overlapping row groups are.

COUNTS ARE ADDITIVE ACROSS THE 256 SHARDS. Every row is owned by exactly one
shard: a 64-hex key by its first two characters; a non-hex key by its first two
characters when they are lowercase hex, else by shard ``ff`` (the last one,
where the ``gene_N`` keys sort).

MEMORY. The shard is held COLUMNAR: each stack's rows for the prefix are Arrow
tables (read by row group, ``ParquetFile.iter_batches``, 65,536 rows at a time,
filtered to the prefix as they stream) plus a sort permutation and the 64-byte
sorted hash column, so sorting copies no sequence. Python rows (entity,
content, alias, link) exist only for one slice of ``batch_proteins`` hashes at a
time and are written and dropped; the content digest is streamed. MEASURED on
this transform with a synthetic vault (every protein annotated by all three
tools, ~9 links per protein, i.e. denser than the real vault): 200,000 proteins
-> +485 MB resident after the reads (about 2.4 KB per protein, 1.1 KB of it live
Arrow data) and a 1.54 GB peak with ``batch_proteins=50_000`` (1.16 GB at
25,000). Scaled linearly to a real shard (~5.6M proteins, ~0.8 KB of live Arrow
data each, ~4 links each): about 10-11 GB resident plus ~1 GB for a slice, so
about 12 GB peak -- inside 16 GB, but an EXTRAPOLATION (no poplar access from
here, nothing near 5.6M proteins was run). Watch the first real shard's peak
RSS; ``--batch-proteins`` (default 50,000) trades slice memory for file count.

DETERMINISM. Same inputs and the same ``observed_at`` give byte-identical files:
files are read in sorted name order, rows sorted by key, batches derived from
content digests, and the manifest carries no clock, host or duration.

``validate_delivery`` loads a whole delivery into Python lists, so it is run by
the tests and on small shards, not on a production shard.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Iterator, Mapping, Sequence

from ...identity import canonical_parameter_set, parameter_set_hash
from ...identity.standardizers import STANDARDIZER_VERSION, entity_hash, standardize
from . import clearinghouse_delivery as cd
from . import clearinghouse_ingest as ci
from . import clearinghouse_links as cl
from . import clearinghouse_schema as schema
from .clearinghouse_genome_inputs import GenomeInputError, read_term_function_map
from .clearinghouse_genome_loader import _term_curie

try:  # duckdb is optional and unused by the transform; kept import-guarded for operators
    import duckdb as _duckdb  # noqa: F401  # pragma: no cover
except Exception:  # pragma: no cover - absence is the normal case
    _duckdb = None

__all__ = [
    "DEFAULT_VAULT_ROOT",
    "M_RAST",
    "M_BAKTA",
    "M_KOFAM",
    "BAKTA_VERSIONS",
    "DEFAULT_MAX_QUARANTINED",
    "PRODUCER",
    "SHARD_MANIFEST",
    "VaultShardError",
    "StackInventory",
    "stack_inventory",
    "method_rows",
    "transform_vault_shard",
]

DEFAULT_VAULT_ROOT = "/scratch1/fliu/hub_scratch/fliu/data/vault/annotation_quality"
PRODUCER = "kbutillib-clearinghouse-vault-shard/1"
SHARD_MANIFEST = "vault-shard.json"
SHARD_MANIFEST_FORMAT = "funcfinder-vault-shard/1"

M_RAST = "rast_api@2018-0531/funcfinder-vault"
M_BAKTA = "bakta@1.11.4/funcfinder-vault"
M_KOFAM = "kofamscan@unknown/funcfinder-vault"

#: The one Bakta version combination the Bakta method names (Q34).
BAKTA_VERSIONS = ("1.11.4", "6.0", "full")

#: Proteins one shard may quarantine for a hash mismatch before it is refused.
DEFAULT_MAX_QUARANTINED = 10

_UNKNOWN_PARAMETERS = {"parameter_status": "unknown"}
_BAKTA_PARAMETERS = {"db_type": "full", "db_version": "6.0", "parameter_status": "unknown"}

#: method_name -> (algorithm, algorithm_version, parameters, vault stack, description).
#: The descriptions are STATIC: run counts never go in a method row.
_METHOD_SPECS: dict[str, tuple[str, str, dict[str, str], str, str]] = {
    M_RAST: (
        "rast_api",
        "2018-0531",
        _UNKNOWN_PARAMETERS,
        "rast",
        "RAST 'function' text of the FuncFinder vault rast/ stack, read verbatim by protein hash "
        "(a bifunctional 'A / B' call is one function text, never split); a null function and "
        "stop-listed texts are not loaded.",
    ),
    M_BAKTA: (
        "bakta",
        "1.11.4",
        _BAKTA_PARAMETERS,
        "bakta",
        "Bakta 1.11.4 (database 6.0, full) 'product' text of the FuncFinder vault bakta/ stack, plus "
        "the by-definition function text of each GO, EC, KO and COG term Bakta assigned, with the "
        "term CURIE as link_key; stop-listed products and terms absent from the term map are not "
        "loaded; rows of any other Bakta/database version are not loaded.",
    ),
    M_KOFAM: (
        "kofamscan",
        "unknown",
        _UNKNOWN_PARAMETERS,
        "kofam_stack",
        "KofamScan KO assignments of the FuncFinder vault kofam_stack/ stack: one link per element of "
        "hits[] (the threshold-passing KOs; never best_ko, never the rank-1 hit) to the function text "
        "of the KO from the persisted term map, with the KO CURIE as link_key and metadata.ko_id; "
        "quarantined or unmapped KOs are not loaded.",
    ),
}

#: Alias source -> where the vault holds it. Names must be in the alias vocabulary.
_ALIAS_SOURCES = ("uniref90", "uniref50", "uniparc")

_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_HEX2 = frozenset("0123456789abcdef")
_OBSERVED_AT = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
_PREFIX = re.compile(r"^[0-9a-f]{2}$")
_READ_BATCH_ROWS = 65536
_STACK_FILE_GLOB = "proteins_*.parquet"
DEFAULT_BATCH_PROTEINS = 50_000

#: Row-emission order of the tables; the manifest follows the delivery contract's
#: dependency order (:data:`clearinghouse_delivery.STAGES`) and uses this only as a
#: stable tie-break within a stage.
_TABLE_ORDER = (
    schema.PARAMETER_SET_TABLE,
    schema.METHOD_TABLE,
    "function_entity",
    "function_content",
    "protein_entity",
    "protein_content",
    "protein_alias",
    schema.PROTEIN_X_FUNCTION,
)


class VaultShardError(RuntimeError):
    """The shard cannot be produced; nothing in the output directory is a valid delivery."""


# -- the vault: stack inventories and footer selection ----------------------


@dataclass
class StackInventory:
    """One vault stack: its Parquet files, footer totals and digest."""

    stack: str
    files: list[Path]
    entries: list[tuple[str, int, int]]  # (file name, size bytes, footer rows), sorted by name
    metadata: dict[str, Any]  # file name -> pyarrow FileMetaData
    digest: str
    total_rows: int

    def source_dataset(self) -> str:
        return f"funcfinder-vault:{self.stack}@{self.digest}"


def stack_inventory(vault_root: str | Path, stack: str) -> StackInventory:
    """Read the footers of ``<vault_root>/<stack>/proteins_*.parquet``.

    ``digest`` = sha256 of ``"<name>\\t<size>\\t<rows>\\n"`` for each file sorted
    by name (the vault has no snapshot id, so the footers pin the stack).
    """
    import pyarrow.parquet as pq  # noqa: PLC0415

    directory = Path(vault_root) / stack
    if not directory.is_dir():
        raise VaultShardError(f"{directory} is not a directory (vault stack {stack!r} missing)")
    files = sorted(directory.glob(_STACK_FILE_GLOB), key=lambda p: p.name)
    if not files:
        raise VaultShardError(f"{directory} holds no {_STACK_FILE_GLOB} files")
    entries: list[tuple[str, int, int]] = []
    metadata: dict[str, Any] = {}
    for path in files:
        md = pq.ParquetFile(path).metadata
        metadata[path.name] = md
        entries.append((path.name, path.stat().st_size, int(md.num_rows)))
    digest = hashlib.sha256(
        "".join(f"{n}\t{s}\t{r}\n" for n, s, r in entries).encode("utf-8")
    ).hexdigest()
    return StackInventory(stack, files, entries, metadata, digest, sum(r for _n, _s, r in entries))


def _hash_column_index(md: Any) -> int:
    rg = md.row_group(0) if md.num_row_groups else None
    if rg is None:
        return -1
    for j in range(rg.num_columns):
        if rg.column(j).path_in_schema == "hash":
            return j
    raise VaultShardError("a vault file has no top-level 'hash' column")


def _row_groups_for_prefix(md: Any, prefix: str) -> list[int]:
    """Row groups whose footer min/max of ``hash`` can hold ``prefix``.

    Compared on the first two characters (monotone, so a truncated footer
    statistic stays safe). The last shard, ``ff``, also takes every group whose
    max is at or beyond ``ff`` regardless of its min: that is where the
    non-hex keys (``gene_N``) sort. A group with no usable statistics is read.
    """
    if not md.num_row_groups:
        return []
    column = _hash_column_index(md)
    groups: list[int] = []
    for i in range(md.num_row_groups):
        stats = md.row_group(i).column(column).statistics
        if stats is None or not stats.has_min_max:
            groups.append(i)
            continue
        lo, hi = str(stats.min)[:2], str(stats.max)[:2]
        if hi >= prefix and (lo <= prefix or prefix == "ff"):
            groups.append(i)
    return groups


def _owner_of(key: str | None) -> str:
    """The shard that owns ``key``: its first two chars if lowercase hex, else ``ff``."""
    if key is not None:
        head = key[:2]
        if len(head) == 2 and head[0] in _HEX2 and head[1] in _HEX2:
            return head
    return "ff"


def _iter_owned(
    inv: StackInventory, prefix: str, columns: Sequence[str]
) -> Iterator[tuple[str, Any, list[str]]]:
    """Stream ``(file name, filtered table, non-hex keys owned by this shard)``.

    The table holds only the rows whose ``hash`` is 64 lowercase hex starting
    with ``prefix``; the third item lists keys that are NOT 64 lowercase hex and
    that this shard owns (to be dropped and counted by the caller).
    """
    import pyarrow as pa  # noqa: PLC0415
    import pyarrow.compute as pc  # noqa: PLC0415
    import pyarrow.parquet as pq  # noqa: PLC0415

    for path in inv.files:
        groups = _row_groups_for_prefix(inv.metadata[path.name], prefix)
        if not groups:
            continue
        pf = pq.ParquetFile(path)
        for batch in pf.iter_batches(batch_size=_READ_BATCH_ROWS, row_groups=groups, columns=list(columns)):
            table = pa.Table.from_batches([batch])
            keys = table.column("hash")
            is_hex = pc.fill_null(pc.match_substring_regex(keys, _HEX64.pattern), False)
            mine = pc.and_(is_hex, pc.fill_null(pc.starts_with(keys, pattern=prefix), False))
            bad = table.filter(pc.invert(is_hex)).column("hash").to_pylist() if not pc.all(is_hex).as_py() else []
            owned_bad = [k for k in bad if _owner_of(k) == prefix]
            yield path.name, table.filter(mine), owned_bad


# -- methods -----------------------------------------------------------------


def method_rows(inventories: Mapping[str, StackInventory]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """``(method rows, parameter_set registry rows)``, validated by lw-1's rules."""
    rows = []
    for name, (algorithm, version, params, stack, description) in _METHOD_SPECS.items():
        rows.append(
            {
                "method_name": name,
                "algorithm": algorithm,
                "algorithm_version": version,
                "parameters_json": canonical_parameter_set(dict(params)),
                "parameter_set_hash": parameter_set_hash(dict(params)),
                "source_dataset": inventories[stack].source_dataset(),
                "description": description,
            }
        )
    methods, registry = cl.validate_method_rows(rows)
    return methods, registry


# -- the term map (W1) -------------------------------------------------------

_TERM_KINDS = ("go", "ec", "ko", "cog")


class _TermMap:
    """W1's persisted term -> function-text map, with a per-value CURIE cache."""

    def __init__(self, rows: Mapping[str, Mapping[str, str]]) -> None:
        self.rows = rows
        self._curie: dict[tuple[str, str], str | None] = {}

    def curie(self, kind: str, value: str) -> str | None:
        key = (kind, value)
        if key not in self._curie:
            try:
                self._curie[key] = standardize("ontology_term", _term_curie(kind, value))
            except (ValueError, TypeError):
                self._curie[key] = None
        return self._curie[key]


# -- the shard state ----------------------------------------------------------


@dataclass
class _Shard:
    """One shard's inputs, held COLUMNAR (Arrow) and sorted by hash.

    Python objects are made only for the slice of proteins being written, so the
    resident cost is the Arrow buffers (~1x the data) and not a Python object
    per value.
    """

    prefix: str
    counts: Counter = field(default_factory=Counter)
    proteins: Any = None  # table(hash, sequence, size), sorted, one row per hash
    rast: Any = None  # table(hash, function), sorted; in proteins/, non-null function
    bakta: Any = None  # table(hash, product, psc, pscc, ups), sorted; in proteins/, version ok
    kofam: Any = None  # table(hash, hits), sorted; in proteins/, hits non-empty
    function_display: dict[str, str] = field(default_factory=dict)  # function hash -> display text
    text_info: dict[str, tuple[str, str | None]] = field(default_factory=dict)
    quarantined: list[dict[str, Any]] = field(default_factory=list)  # proteins that do not hash to their key


def _function_of_text(shard: _Shard, text: str) -> tuple[str, str | None]:
    """``(status, function_hash)`` of a free-text function, cached per distinct text.

    status: ``ok`` (loadable), ``empty`` (blank after standardization) or
    ``stoplisted`` (stop-list v1).
    """
    info = shard.text_info.get(text)
    if info is None:
        std = standardize("function", text)
        if not std:
            info = ("empty", None)
        elif std in schema.FUNCTION_STOPLIST:
            info = ("stoplisted", None)
        else:
            info = ("ok", entity_hash("function", text))
        shard.text_info[text] = info
    return info


def _remember_display(shard: _Shard, fh: str, text: str) -> None:
    prior = shard.function_display.get(fh)
    if prior is None or text < prior:
        shard.function_display[fh] = text


class _Sorted:
    """A table in read order plus the permutation that sorts it by ``hash``.

    Sorting never copies the (large) value columns: only the 64-byte hash column
    is materialised in sorted order (for binary search), and :meth:`rows` takes a
    slice's rows through the permutation. Resident cost ~ the table + 72 B/row.
    """

    def __init__(self, table: Any) -> None:
        import pyarrow.compute as pc  # noqa: PLC0415

        self.table = table
        self.num_rows = table.num_rows
        self.order = pc.sort_indices(table, sort_keys=[("hash", "ascending")])
        self.hashes = table.column("hash").take(self.order).combine_chunks() if self.num_rows else None

    def rows(self, start: int, stop: int) -> Any:
        return self.table.take(self.order.slice(start, stop - start))

    def slice_between(self, lo: str, hi: str) -> Any:
        """The rows with ``lo <= hash <= hi`` (binary search on the sorted hashes), or None."""
        if not self.num_rows:
            return None
        n = self.num_rows

        def first_not_below(bound: str, strict: bool) -> int:
            a, b = 0, n
            while a < b:
                mid = (a + b) // 2
                value = self.hashes[mid].as_py()
                if value < bound or (strict and value == bound):
                    a = mid + 1
                else:
                    b = mid
            return a

        start, stop = first_not_below(lo, False), first_not_below(hi, True)
        return self.rows(start, stop) if stop > start else None


def _concat(tables: list[Any], columns: Sequence[str], types: Mapping[str, Any]) -> Any:
    import pyarrow as pa  # noqa: PLC0415

    if tables:
        return pa.concat_tables(tables)
    return pa.table({c: pa.array([], type=types[c]) for c in columns})


def _members(table: Any, hashes: Any) -> Any:
    """``table`` rows whose ``hash`` is in ``hashes`` (one Arrow array), plus the dropped count."""
    import pyarrow.compute as pc  # noqa: PLC0415

    if table.num_rows == 0:
        return table, 0
    keep = pc.is_in(table.column("hash"), value_set=hashes)
    kept = table.filter(keep)
    return kept, table.num_rows - kept.num_rows


def _drop_unowned(table: Any, shard: _Shard, stack: str) -> Any:
    """``table`` without the rows whose protein is not loaded, counting the quarantined ones apart."""
    import pyarrow as pa  # noqa: PLC0415
    import pyarrow.compute as pc  # noqa: PLC0415

    hash_type = table.schema.field("hash").type
    kept, dropped = _members(table, _protein_hashes(shard).cast(hash_type))
    quarantined = 0
    if dropped and shard.quarantined:
        bad = pa.array(sorted({q["hash"] for q in shard.quarantined}), type=hash_type)

        def rows_of_bad(t: Any) -> int:
            return pc.sum(pc.is_in(t.column("hash"), value_set=bad).cast(pa.int64())).as_py() or 0

        # a hash that ALSO has a good proteins/ row is loaded: its rows were kept, not dropped
        quarantined = rows_of_bad(table) - rows_of_bad(kept)
    shard.counts[f"{stack}_dropped_protein_quarantined"] += quarantined
    shard.counts[f"{stack}_dropped_hash_not_in_proteins"] += dropped - quarantined
    return kept


# -- stage 1: proteins ---------------------------------------------------------


def _read_proteins(inv: StackInventory, shard: _Shard, max_quarantined: int) -> None:
    import pyarrow as pa  # noqa: PLC0415
    import pyarrow.compute as pc  # noqa: PLC0415

    kept: list[Any] = []
    for _name, table, bad in _iter_owned(inv, shard.prefix, ("hash", "sequence", "size")):
        if bad:
            raise VaultShardError(
                f"proteins/ holds {len(bad)} key(s) that are not 64 lowercase hex in shard {shard.prefix} "
                f"(first {bad[0]!r}); the vault's protein keys are sha256 hex"
            )
        hashes = table.column("hash").to_pylist()
        seqs = table.column("sequence").to_pylist()
        sizes = table.column("size").to_pylist()
        shard.counts["proteins_rows_in_prefix"] += len(hashes)
        good = [True] * len(hashes)
        for i, (h, seq, size) in enumerate(zip(hashes, seqs, sizes)):
            if not isinstance(seq, str) or not seq:
                raise VaultShardError(f"protein {h}: empty or null sequence")
            if size is None:
                raise VaultShardError(f"protein {h}: null size, so seq_length cannot be written")
            # The key is plain sha256 of the stored sequence (the vault stores the normalized form), and
            # KBUtilLib's protein entity_hash must agree, or the entity key would not match its content.
            actual, keyed = hashlib.sha256(seq.encode("utf-8")).hexdigest(), entity_hash("protein", seq)
            if actual != h or keyed != h:
                good[i] = False
                if any(q["hash"] == h and q["sequence_sha256"] == actual for q in shard.quarantined):
                    shard.counts["proteins_duplicate_identical_dropped"] += 1  # one protein, not two, for the limit
                    continue
                shard.counts["proteins_quarantined_hash_mismatch"] += 1
                if len(shard.quarantined) < max(max_quarantined, 1):  # past the limit only the count matters
                    shard.quarantined.append(
                        {
                            "hash": h,
                            "reason": "sequence_hash_mismatch" if actual != h else "not_standardized_form",
                            "sequence_sha256": actual,
                            "entity_hash": keyed,
                            "size": int(size),
                            "sequence_length": len(seq),
                        }
                    )
                continue
            if int(size) != len(seq):
                shard.counts["proteins_size_differs_from_sequence_length"] += 1
        if not all(good):
            table = table.filter(pa.array(good))
        if table.num_rows:
            kept.append(table)
    # Judged after the whole shard is read, so the refusal states how many there really are.
    mismatched = shard.counts["proteins_quarantined_hash_mismatch"]
    if mismatched > max_quarantined:
        raise VaultShardError(
            f"shard {shard.prefix}: {mismatched} protein(s) whose stored sequence's sha256 (or KBUtilLib's protein "
            f"entity_hash) does not equal the vault hash, over the limit of {max_quarantined}; the shard is refused "
            f"(first: {', '.join(q['hash'] for q in shard.quarantined[:3])})"
        )
    shard.quarantined.sort(key=lambda q: (q["hash"], q["sequence_sha256"]))
    table = _concat(kept, ("hash", "sequence", "size"), {"hash": pa.string(), "sequence": pa.string(), "size": pa.int32()})
    ordered = _Sorted(table)
    if ordered.num_rows > 1:  # one row per hash: identical repeats are dropped, a differing repeat is fatal
        keys = ordered.hashes
        same = pc.equal(keys.slice(1), keys.slice(0, len(keys) - 1))
        if pc.any(same).as_py():
            drop = [i + 1 for i, flag in enumerate(same.to_pylist()) if flag]
            rows = ordered.rows(0, ordered.num_rows)
            seq = rows.column("sequence")
            for i in drop:
                if seq[i].as_py() != seq[i - 1].as_py():
                    raise VaultShardError(f"protein {keys[i].as_py()}: two different sequences under one hash")
            shard.counts["proteins_duplicate_identical_dropped"] += len(drop)
            mask = [True] * rows.num_rows
            for i in drop:
                mask[i] = False
            ordered = _Sorted(rows.filter(pa.array(mask)))
            del rows
    shard.proteins = ordered


def _between(ordered: Any, lo: str, hi: str) -> Any:
    return None if ordered is None else ordered.slice_between(lo, hi)


def _protein_hashes(shard: _Shard) -> Any:
    return shard.proteins.table.column("hash").combine_chunks()


# -- stage 2: RAST ---------------------------------------------------------------


def _read_rast(inv: StackInventory, shard: _Shard) -> None:
    import pyarrow as pa  # noqa: PLC0415
    import pyarrow.compute as pc  # noqa: PLC0415

    kept: list[Any] = []
    for _name, table, bad in _iter_owned(inv, shard.prefix, ("hash", "function")):
        shard.counts["rast_non_hex_key_dropped"] += len(bad)
        shard.counts["rast_rows_in_prefix"] += table.num_rows
        if table.num_rows:
            kept.append(table)
    table = _concat(kept, ("hash", "function"), {"hash": pa.large_string(), "function": pa.large_string()})
    table = _drop_unowned(table, shard, "rast")
    null = pc.is_null(table.column("function"))
    shard.counts["rast_function_null"] += pc.sum(null.cast(pa.int64())).as_py() or 0
    shard.rast = _Sorted(table.filter(pc.invert(null)))


# -- stage 3: Bakta ----------------------------------------------------------------

_BAKTA_COLUMNS = (
    "hash",
    "product",
    "psc.uniref90_id",
    "psc.go_ids",
    "psc.ec_ids",
    "psc.kegg_orthology_id",
    "psc.cog_id",
    "pscc.uniref50_id",
    "ups.uniparc_id",
    "bakta_version",
    "db_version",
    "db_type",
)


def _clean(value: Any) -> str | None:
    return value if isinstance(value, str) and value.strip() else None


def _read_bakta(inv: StackInventory, shard: _Shard) -> None:
    import pyarrow as pa  # noqa: PLC0415
    import pyarrow.compute as pc  # noqa: PLC0415

    kept: list[Any] = []
    for _name, table, bad in _iter_owned(inv, shard.prefix, _BAKTA_COLUMNS):
        shard.counts["bakta_non_hex_key_dropped"] += len(bad)
        shard.counts["bakta_rows_in_prefix"] += table.num_rows
        if table.num_rows:
            kept.append(table)
    if not kept:
        shard.bakta = None
        return
    table = pa.concat_tables(kept)
    table = _drop_unowned(table, shard, "bakta")
    want = BAKTA_VERSIONS
    ok = pc.and_(
        pc.and_(pc.equal(table.column("bakta_version"), want[0]), pc.equal(table.column("db_version"), want[1])),
        pc.equal(table.column("db_type"), want[2]),
    )
    ok = pc.fill_null(ok, False)
    shard.counts["bakta_dropped_version_mismatch"] += table.num_rows - (pc.sum(ok.cast(pa.int64())).as_py() or 0)
    shard.bakta = _Sorted(table.filter(ok).drop_columns(["bakta_version", "db_version", "db_type"]))


def _bakta_records(table: Any, shard: _Shard) -> dict[str, tuple]:
    """``hash -> record`` for the rows of one slice; two different rows for one hash are fatal."""
    out: dict[str, tuple] = {}
    if table is None or table.num_rows == 0:
        return out
    hashes = table.column("hash").to_pylist()
    products = table.column("product").to_pylist()
    psc = table.column("psc").to_pylist()
    pscc = table.column("pscc").to_pylist()
    ups = table.column("ups").to_pylist()
    for h, product, psc_row, pscc_row, ups_row in zip(hashes, products, psc, pscc, ups):
        psc_row = psc_row or {}
        record = (
            _clean(product),
            _clean(psc_row.get("uniref90_id")),
            _clean((pscc_row or {}).get("uniref50_id")),
            _clean((ups_row or {}).get("uniparc_id")),
            tuple(psc_row.get("go_ids") or ()),
            tuple(psc_row.get("ec_ids") or ()),
            _clean(psc_row.get("kegg_orthology_id")),
            _clean(psc_row.get("cog_id")),
        )
        prior = out.get(h)
        if prior is None:
            out[h] = record
        elif prior == record:
            shard.counts["bakta_duplicate_identical_dropped"] += 1
        else:
            raise VaultShardError(f"bakta/ holds two different rows for hash {h}")
    return out


# -- stage 4: KofamScan --------------------------------------------------------------


def _read_kofam(inv: StackInventory, shard: _Shard) -> None:
    import pyarrow as pa  # noqa: PLC0415
    import pyarrow.compute as pc  # noqa: PLC0415

    # hits[] only: best_ko, best_score, second_score and n_hits are NEVER read.
    kept: list[Any] = []
    for _name, table, bad in _iter_owned(inv, shard.prefix, ("hash", "hits")):
        shard.counts["kofam_non_hex_key_dropped"] += len(bad)
        shard.counts["kofam_rows_in_prefix"] += table.num_rows
        if table.num_rows:
            kept.append(table)
    if not kept:
        shard.kofam = None
        return
    table = pa.concat_tables(kept)
    table = _drop_unowned(table, shard, "kofam")
    null = pc.is_null(table.column("hits"))
    shard.counts["kofam_hits_null"] += pc.sum(null.cast(pa.int64())).as_py() or 0
    table = table.filter(pc.invert(null))
    empty = pc.equal(pc.list_value_length(table.column("hits")), 0)
    shard.counts["kofam_no_ko"] += pc.sum(empty.cast(pa.int64())).as_py() or 0
    shard.kofam = _Sorted(table.filter(pc.invert(empty)))


def _kofam_records(table: Any) -> dict[str, tuple[str, ...]]:
    out: dict[str, tuple[str, ...]] = {}
    if table is None or table.num_rows == 0:
        return out
    for h, row_hits in zip(table.column("hash").to_pylist(), table.column("hits").to_pylist()):
        kos = tuple(sorted({e["ko"] for e in row_hits if isinstance(e, Mapping) and isinstance(e.get("ko"), str)}))
        prior = out.get(h)
        if prior is not None and prior != kos:
            raise VaultShardError(f"kofam_stack/ holds two different rows for hash {h}")
        out[h] = kos
    return out


def _rast_records(table: Any, shard: _Shard) -> dict[str, tuple[str, ...]]:
    out: dict[str, list[str]] = {}
    if table is None or table.num_rows == 0:
        return {}
    for h, text in zip(table.column("hash").to_pylist(), table.column("function").to_pylist()):
        texts = out.setdefault(h, [])
        if text in texts:
            shard.counts["rast_duplicate_identical_dropped"] += 1
        else:
            if texts:
                shard.counts["rast_duplicate_hash_distinct_function"] += 1
            texts.append(text)
    return {h: tuple(sorted(t)) for h, t in out.items()}


# -- row generation ---------------------------------------------------------------------

_KO = re.compile(r"^K\d{5}$")


def _term_target(term_map: _TermMap, shard: _Shard, kind: str, value: str, where: str) -> tuple[str, str] | None:
    """``(curie, function_hash)`` for a term, or None after counting why not."""
    curie = term_map.curie(kind, value)
    row = term_map.rows.get(curie) if curie else None
    if row is None:
        shard.counts[f"{where}_term_absent_from_map:{kind}"] += 1
        return None
    status = row.get("status")
    fh = row.get("function_entity_hash")
    if status != "loaded" or not fh:
        shard.counts[f"{where}_term_function_text_{status or 'unusable'}:{kind}"] += 1
        return None
    _remember_display(shard, fh, row["standardized_text"])
    return curie, fh


def _link(subject: str, obj: str, method: str, link_key: str, metadata: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "subject_hash": subject,
        "object_hash": obj,
        "relation": "annotated_as",
        "method_name": method,
        "link_key": link_key,
        "metadata": cl.canonical_metadata(dict(metadata)),
    }


def _links_for(
    h: str,
    rast: tuple[str, ...],
    bakta: tuple | None,
    kofam: tuple[str, ...],
    shard: _Shard,
    term_map: _TermMap,
) -> list[dict[str, Any]]:
    out: dict[tuple[str, str, str], dict[str, Any]] = {}

    def add(obj: str, method: str, link_key: str, metadata: Mapping[str, Any]) -> None:
        out.setdefault((obj, method, link_key), _link(h, obj, method, link_key, metadata))

    def text_link(text: str, method: str, prefix: str, links_counter: str) -> None:
        status, fh = _function_of_text(shard, text)
        if status != "ok":
            shard.counts[f"{prefix}_{status}"] += 1
            return
        _remember_display(shard, fh, text.strip())
        shard.counts[links_counter] += 1
        add(fh, method, "", {})

    for text in rast:  # verbatim, never split: 'A / B' is ONE text
        text_link(text, M_RAST, "rast_function", "rast_links")

    if bakta is not None:
        product, _u90, _u50, _upi, go_ids, ec_ids, ko, cog = bakta
        if product is None:
            shard.counts["bakta_product_null"] += 1
        else:
            text_link(product, M_BAKTA, "bakta_product", "bakta_product_links")
        for kind, values in (("go", go_ids), ("ec", ec_ids), ("ko", (ko,) if ko else ()), ("cog", (cog,) if cog else ())):
            for value in values:
                if not isinstance(value, str) or not value.strip():
                    continue
                target = _term_target(term_map, shard, kind, value, "bakta")
                if target is None:
                    continue
                curie, fh = target
                shard.counts[f"bakta_term_links:{kind}"] += 1
                add(fh, M_BAKTA, curie, {"term_id": curie})

    for ko in kofam:  # one link per element of hits[]
        if not _KO.match(ko):
            shard.counts["kofam_ko_malformed"] += 1
            continue
        target = _term_target(term_map, shard, "ko", ko, "kofam")
        if target is None:
            continue
        curie, fh = target
        shard.counts["kofam_links"] += 1
        add(fh, M_KOFAM, curie, {"term_id": curie, "ko_id": curie})
    return list(out.values())


def _aliases_for(h: str, bakta: tuple | None, shard: _Shard) -> list[dict[str, str]]:
    if bakta is None:
        return []
    rows = []
    for source, value in zip(_ALIAS_SOURCES, (bakta[1], bakta[2], bakta[3])):
        if value is not None:
            rows.append(
                {"entity_hash": h, "entity_type": "protein", "alias_source": source, "alias_id": value, "observation": "present"}
            )
            shard.counts[f"alias_{source}"] += 1
    return rows


# -- the writer --------------------------------------------------------------------------


def _content_sha256(rows: Sequence[Mapping[str, Any]]) -> str:
    """:func:`clearinghouse_delivery.content_sha256`, streamed row by row.

    The canonical text is one JSON list, i.e. ``[`` + comma-joined row objects +
    ``]``, so feeding the hash piecewise gives the same digest without ever
    holding the whole text (the tests assert the equality).
    """
    digest = hashlib.sha256(b"[")
    first = True
    for row in rows:
        if not first:
            digest.update(b",")
        first = False
        digest.update(
            json.dumps(
                {k: v for k, v in sorted(row.items()) if k != "ingest_batch_id"},
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
            ).encode("utf-8")
        )
    digest.update(b"]")
    return digest.hexdigest()


class _DeliveryWriter:
    """Writes sorted batches as they are produced; assembles ``delivery.json`` last."""

    def __init__(self, root: Path, observed_at: str) -> None:
        self.root = root
        self.observed_at = observed_at
        self.entries: list[tuple[str, int, dict[str, Any]]] = []  # (table, sequence, entry)
        self.rows: Counter = Counter()

    def write(self, table: str, rows: Sequence[Mapping[str, Any]]) -> None:
        import pyarrow as pa  # noqa: PLC0415
        import pyarrow.parquet as pq  # noqa: PLC0415

        names = [c for c, _t in cd.expected_columns(table)]
        key_columns = ci.key_columns_for_table(table)
        prepared = []
        for row in rows:
            full = {c: row.get(c) for c in names}
            if full.get("observed_at") is None:
                full["observed_at"] = self.observed_at
            prepared.append(full)
        prepared.sort(key=lambda r: tuple(str(r[c]) for c in key_columns))
        digest = _content_sha256(prepared)
        batch_id = cd.batch_id_for(table, digest)
        for row in prepared:
            row["ingest_batch_id"] = batch_id
        directory = self.root / table
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{batch_id}.parquet"
        columns = {c: [row[c] for row in prepared] for c in names}
        pq.write_table(
            pa.Table.from_pydict(columns, schema=pa.schema([(c, pa.string()) for c in names])), path
        )
        key_column = ci.range_column_for_table(table)
        keys = [str(r[key_column]) for r in prepared]
        entry: dict[str, Any] = {
            "stage": cd.stage_of_table(table),
            "table": table,
            "batch_id": batch_id,
            "file": f"{table}/{path.name}",
            "rows": len(prepared),
            "bytes": path.stat().st_size,
            "sha256": ci.file_sha256(path),
            "content_sha256": digest,
            "key_column": key_column,
            "hash_min": keys[0] if keys else None,
            "hash_max": keys[-1] if keys else None,
        }
        if table in schema.JOIN_TABLES:
            entry["method_names"] = sorted({r["method_name"] for r in prepared})
        self.entries.append((table, len(self.entries), entry))
        self.rows[table] += len(prepared)

    def finish(self, standardizer_version: str) -> dict[str, Any]:
        stage_rank = {name: i for i, name in enumerate(cd.STAGES)}
        ordered = sorted(
            self.entries,
            key=lambda item: (
                stage_rank[cd.stage_of_table(item[0])],
                ci.load_rank(item[0]),
                _TABLE_ORDER.index(item[0]),
                item[1],
            ),
        )
        batches = []
        schemas: dict[str, list[list[str]]] = {}
        for position, (table, _seq, entry) in enumerate(ordered):
            batches.append({"order": position, **entry})
            schemas[table] = [[c, t] for c, t in cd.expected_columns(table)]
        delivery_id = cd.ulid_from_digest(
            hashlib.sha256("\0".join(b["content_sha256"] for b in batches).encode("utf-8")).digest()
        )
        manifest = {
            "delivery_schema_version": cd.DELIVERY_SCHEMA_VERSION,
            "delivery_id": delivery_id,
            "producer": PRODUCER,
            "observed_at": self.observed_at,
            "standardizer_version": standardizer_version,
            "stage_order": list(cd.STAGES),
            "schemas": schemas,
            "batches": batches,
        }
        (self.root / cd.DELIVERY_FILE).write_text(
            json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        return manifest


# -- the entry point ------------------------------------------------------------------------


def _check_alias_vocabulary() -> None:
    for source in _ALIAS_SOURCES:
        try:
            schema.validate_alias("protein", "0" * 64, source, "probe", "present")
        except ValueError as exc:
            raise VaultShardError(
                f"alias source {source!r} is not in the clearinghouse alias vocabulary for proteins ({exc}); "
                "stopping instead of inventing one"
            ) from exc


def transform_vault_shard(
    vault_root: str | Path,
    prefix: str,
    term_map_path: str | Path,
    out_dir: str | Path,
    *,
    observed_at: str,
    batch_proteins: int = DEFAULT_BATCH_PROTEINS,
    max_quarantined: int = DEFAULT_MAX_QUARANTINED,
) -> dict[str, Any]:
    """Transform shard ``prefix`` of the vault into a delivery under ``out_dir``.

    Returns the shard report (also written to ``<out_dir>/vault-shard.json``,
    LAST, so a directory without it is an incomplete shard). Raises
    :class:`VaultShardError` on any integrity failure; ``out_dir`` must not
    already hold files. Up to ``max_quarantined`` proteins whose sequence does
    not hash to their key are left out and listed in ``quarantined_proteins``;
    one more refuses the shard (0 refuses on the first).
    """
    if not _PREFIX.match(prefix or ""):
        raise VaultShardError(f"prefix {prefix!r} must be two lowercase hex characters ('00'..'ff')")
    if not _OBSERVED_AT.match(observed_at or ""):
        raise VaultShardError(f"observed_at {observed_at!r} must look like 2026-12-05T00:00:00Z")
    if batch_proteins < 1:
        raise VaultShardError("batch_proteins must be >= 1")
    if max_quarantined < 0:
        raise VaultShardError("max_quarantined must be >= 0")
    out = Path(out_dir)
    if out.exists() and any(out.iterdir()):
        raise VaultShardError(f"{out} is not empty; a shard is written once into a fresh directory")
    _check_alias_vocabulary()
    try:
        term_rows = read_term_function_map(term_map_path)
    except GenomeInputError as exc:
        raise VaultShardError(str(exc)) from exc
    term_map = _TermMap(term_rows)
    term_map_sha256 = hashlib.sha256(Path(term_map_path).read_bytes()).hexdigest()

    inventories = {stack: stack_inventory(vault_root, stack) for stack in ("proteins", "rast", "bakta", "kofam_stack")}
    methods, registry = method_rows(inventories)

    shard = _Shard(prefix)
    _read_proteins(inventories["proteins"], shard, max_quarantined)
    _read_rast(inventories["rast"], shard)
    _read_bakta(inventories["bakta"], shard)
    _read_kofam(inventories["kofam_stack"], shard)

    out.mkdir(parents=True, exist_ok=True)
    writer = _DeliveryWriter(out, observed_at)
    writer.write(schema.PARAMETER_SET_TABLE, registry)
    writer.write(schema.METHOD_TABLE, methods)

    emitted = Counter()
    total = shard.proteins.num_rows
    for start in range(0, total, batch_proteins):
        chunk = shard.proteins.rows(start, min(start + batch_proteins, total))
        hashes = chunk.column("hash").to_pylist()
        sequences = chunk.column("sequence").to_pylist()
        sizes = chunk.column("size").to_pylist()
        lo, hi = hashes[0], hashes[-1]
        rast = _rast_records(_between(shard.rast, lo, hi), shard)
        bakta = _bakta_records(_between(shard.bakta, lo, hi), shard)
        kofam = _kofam_records(_between(shard.kofam, lo, hi))
        entity_rows, content_rows, alias_rows, link_rows = [], [], [], []
        for h, sequence, size in zip(hashes, sequences, sizes):
            entity_rows.append({"entity_hash": h, "entity_type": "protein", "standardizer_version": STANDARDIZER_VERSION})
            content_rows.append(
                {"entity_hash": h, "sequence": sequence, "seq_length": str(size), "standardizer_version": STANDARDIZER_VERSION}
            )
            record = bakta.get(h)
            alias_rows.extend(_aliases_for(h, record, shard))
            link_rows.extend(_links_for(h, rast.get(h, ()), record, kofam.get(h, ()), shard, term_map))
        del rast, bakta, kofam, hashes, sequences, sizes, chunk
        checked = cl.validate_link_rows(schema.PROTEIN_X_FUNCTION, link_rows)
        for table, rows in (
            ("protein_entity", entity_rows),
            ("protein_content", content_rows),
            ("protein_alias", alias_rows),
            (schema.PROTEIN_X_FUNCTION, checked["rows"]),
        ):
            if rows:
                writer.write(table, rows)
        emitted["collapsed_identical_links"] += checked["collapsed_identical"]
        del entity_rows, content_rows, alias_rows, link_rows, checked

    function_hashes = sorted(shard.function_display)
    for start in range(0, len(function_hashes), batch_proteins):
        chunk = function_hashes[start : start + batch_proteins]
        writer.write(
            "function_entity",
            [{"entity_hash": fh, "entity_type": "function", "standardizer_version": STANDARDIZER_VERSION} for fh in chunk],
        )
        writer.write(
            "function_content",
            [
                {"entity_hash": fh, "definition": shard.function_display[fh], "standardizer_version": STANDARDIZER_VERSION}
                for fh in chunk
            ],
        )
    for table in _TABLE_ORDER:  # a table with no rows still gets one (empty) batch, as build_delivery does
        if writer.rows[table] == 0 and not any(t == table for t, _s, _e in writer.entries):
            writer.write(table, [])
    manifest = writer.finish(STANDARDIZER_VERSION)

    counts = dict(sorted((shard.counts + emitted).items()))
    report = {
        "format": SHARD_MANIFEST_FORMAT,
        "prefix": prefix,
        "observed_at": observed_at,
        "vault_root": str(vault_root),
        "delivery_id": manifest["delivery_id"],
        "stoplist_version": schema.STOPLIST_VERSION,
        "standardizer_version": STANDARDIZER_VERSION,
        "term_map_sha256": term_map_sha256,
        "term_map_terms": len(term_rows),
        "rows_per_table": {t: writer.rows[t] for t in _TABLE_ORDER},
        "counts": counts,
        "quarantined_proteins": shard.quarantined,
        "files": {b["file"]: {"sha256": b["sha256"], "rows": b["rows"], "bytes": b["bytes"]} for b in manifest["batches"]},
        "vault_stacks": {
            stack: {
                "digest": inv.digest,
                "source_dataset": inv.source_dataset(),
                "files": len(inv.entries),
                "footer_total_rows": inv.total_rows,
            }
            for stack, inv in sorted(inventories.items())
        },
    }
    (out / SHARD_MANIFEST).write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return report
