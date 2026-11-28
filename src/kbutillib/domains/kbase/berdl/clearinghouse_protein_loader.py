"""lw-5: the W3 protein-and-function loader.

Reads Filipe Liu's MongoDB on poplar (database ``database``: ``seq_protein``,
``seq_protein_cdm``, ``seq_protein_bakta``, ``protein_to_rast2``,
``seq_protein_kofam2``) and the CDM's RAST table
(``kbase.genomes.functional_annotation_rast``) and PRODUCES ROWS: ``protein``
entity/content, protein aliases, ``function`` entity/content, ``method`` rows
and ``protein_x_function`` links. It writes NOTHING to the lake by itself; a
*sink* callable (:class:`CapabilitySink` for the real thing) receives each
shard's rows, and a shard is checkpointed in the local ledger only after its
sink call returned.

THE RULE: no relationship between two entities is written into a
``<type>_result`` payload. Every relationship produced here is a
``protein_x_function`` link under a ``method`` row, validated by lw-1's
:func:`~kbutillib.domains.kbase.berdl.clearinghouse_links.validate_link_rows`
and ``validate_method_rows`` before a shard's rows leave :func:`build_shard`.

NO LIVE SOURCE IS ASSUMED. The loader takes two injected readers: a
:class:`MongoReader` (``document_count`` plus ``find``) and a BERDL
``query_fn(sql) -> rows``. :class:`PymongoReader` adapts a pymongo database.

ACCESS PATTERN. Only ``_id`` is indexed in Mongo. The loader therefore does
exactly two kinds of read, and nothing else:

* ONE covered enumeration of the ``seq_protein`` ``_id`` index (projection
  ``{_id: 1}``, hint the ``_id`` index, sorted), frozen into checksummed shards
  with a reconciled total (:func:`freeze_membership_export`); and
* point reads by ``_id`` (``{"_id": {"$in": [...]}}``) in shard order, across
  all five collections.

MEMBERSHIP comes only from the frozen export. ``seq_protein_cdm`` adds the
``cdm_protein`` alias and never decides membership.

SHARDS. A shard is checkpointed only when every expected id is accounted for:
every exported id must have a ``seq_protein`` document (otherwise
:class:`ShardIncompleteError`, nothing sunk, nothing checkpointed); a document
returned for an id that was not asked for is an error too. A ``seq_protein``
document whose sequence does not hash to its ``_id`` (or cannot be decoded) is
reported and EXCLUDED, together with every row the other collections hold for
that id: it is accounted for but yields no entity, so no link may point at it.
For the other collections an absent document is the normal case (a protein is
not in every collection) and is counted, not an error.

IDEMPOTENCE. Every row family is fill-only in the lake, so re-sinking a shard
that was written but not checkpointed (an interrupted run) adds nothing.

KO FUNCTION TEXT is READ from W1's persisted term -> function-text map
(``term_function_map.tsv``, :func:`load_ko_function_map`). It is never
re-parsed here: this module imports nothing that parses a KO definition. A KO
missing from the map writes nothing and is counted; so does one W1 marked
``quarantined`` (stop-listed text) or ``no_text``. The KO's function ENTITY is
W1's, created by the W1 batch, so no function entity row is emitted for a KO
link here (the map carries only the standardized text, not the display text).

Entity and content rows carry no ``observed_at`` / ``ingest_batch_id``: the
write path owns the clock.
"""

from __future__ import annotations

import csv
import hashlib
import json
import os
import re
import zlib
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Mapping, Protocol, Sequence

from ...identity import canonical_parameter_set, parameter_set_hash
from ...identity.standardizers import STANDARDIZER_VERSION, entity_hash, standardize
from . import clearinghouse_links as cl
from . import clearinghouse_schema as schema
from .clearinghouse_ontology_wave import TERM_FUNCTION_MAP_COLUMNS, STATUS_LOADED, STATUS_NO_TEXT, STATUS_QUARANTINED

__all__ = [
    "MONGO_DATABASE",
    "SEQ_PROTEIN",
    "SEQ_PROTEIN_CDM",
    "SEQ_PROTEIN_BAKTA",
    "PROTEIN_TO_RAST2",
    "SEQ_PROTEIN_KOFAM2",
    "MONGO_COLLECTIONS",
    "CDM_RAST_TABLE",
    "CDM_PROTEIN_TABLE",
    "METHOD_SPECS",
    "M_BAKTA",
    "M_RAST2",
    "M_KOFAM",
    "M_CDM_RAST",
    "EXPORT_MANIFEST",
    "ProteinLoadError",
    "ExportError",
    "ShardIncompleteError",
    "LedgerMismatchError",
    "MongoReader",
    "PymongoReader",
    "MembershipExport",
    "KoFunctionMap",
    "ShardRows",
    "ProteinLoadLedger",
    "CapabilitySink",
    "freeze_membership_export",
    "load_export",
    "load_ko_function_map",
    "method_rows",
    "build_shard",
    "run_protein_load",
]

MONGO_DATABASE = "database"
SEQ_PROTEIN = "seq_protein"
SEQ_PROTEIN_CDM = "seq_protein_cdm"
SEQ_PROTEIN_BAKTA = "seq_protein_bakta"
PROTEIN_TO_RAST2 = "protein_to_rast2"
SEQ_PROTEIN_KOFAM2 = "seq_protein_kofam2"
MONGO_COLLECTIONS = (
    SEQ_PROTEIN,
    SEQ_PROTEIN_CDM,
    SEQ_PROTEIN_BAKTA,
    PROTEIN_TO_RAST2,
    SEQ_PROTEIN_KOFAM2,
)

CDM_RAST_TABLE = "kbase.genomes.functional_annotation_rast"
CDM_PROTEIN_TABLE = "kbase.genomes.protein"

M_BAKTA = "bakta@unknown/filipe-mongo-seq-protein-bakta"
M_RAST2 = "rast-kmer-v2@unknown/filipe-mongo-protein-to-rast2"
M_KOFAM = "kofamscan@unknown/filipe-mongo-seq-protein-kofam2"
M_CDM_RAST = "rast@unknown/cdm-functional-annotation-rast"

#: method_name -> (algorithm, static description). NEVER run counts here: those
#: go to the ledger and the run report.
METHOD_SPECS: dict[str, tuple[str, str]] = {
    M_BAKTA: (
        "bakta",
        "Bakta 'product' text of Filipe Liu's MongoDB collection seq_protein_bakta, read by protein hash; "
        "stop-listed texts are not loaded.",
    ),
    M_RAST2: (
        "rast-kmer-v2",
        "RAST k-mer v2 'function' text of Filipe Liu's MongoDB collection protein_to_rast2, read verbatim by protein "
        "hash (a bifunctional 'A / B' call is one function text); stop-listed texts are not loaded.",
    ),
    M_KOFAM: (
        "kofamscan",
        "KofamScan KO assignments of Filipe Liu's MongoDB collection seq_protein_kofam2, linked to the function text "
        "of each KO from the persisted KO function-text map; link_key and metadata.ko_id are the KO CURIE.",
    ),
    M_CDM_RAST: (
        "rast",
        "RAST functional_annotation of the CDM table kbase.genomes.functional_annotation_rast, keyed by protein_hash; "
        "stop-listed texts are not loaded.",
    ),
}

#: ``metadata`` of a KofamScan link; every other method writes ``'{}'``.
_UNKNOWN_PARAMETERS = {"parameter_status": "unknown"}
_ALGORITHM_VERSION = "unknown"

EXPORT_MANIFEST = "export.json"
EXPORT_FORMAT = "seq-protein-id-export/1"
LEDGER_FORMAT = "protein-load-ledger/1"

_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_KO_ID = re.compile(r"^K[0-9]{5}$")


class ProteinLoadError(RuntimeError):
    """Base class for refusals of this loader."""


class ExportError(ProteinLoadError):
    """The frozen membership export could not be built or does not verify."""


class ShardIncompleteError(ProteinLoadError):
    """An expected id is not accounted for; the shard is neither sunk nor checkpointed."""


class LedgerMismatchError(ProteinLoadError):
    """The ledger belongs to another export or a checkpointed shard changed."""


# -- the injected readers ----------------------------------------------------

QueryFn = Callable[[str], list[dict[str, Any]]]


class MongoReader(Protocol):
    """What the loader needs from MongoDB, and nothing more.

    ``find`` is a single-collection read: ``projection``, ``hint`` and ``sort``
    are only used by the one covered ``_id`` enumeration; every document read is
    ``filter = {"_id": {"$in": [...]}}``.
    """

    def document_count(self, collection: str) -> int: ...

    def find(
        self,
        collection: str,
        filter: Mapping[str, Any],
        *,
        projection: Mapping[str, Any] | None = None,
        hint: Any = None,
        sort: Sequence[tuple[str, int]] | None = None,
    ) -> Iterable[Mapping[str, Any]]: ...


class PymongoReader:
    """Adapt a pymongo ``Database`` to :class:`MongoReader`.

    ``document_count`` uses ``estimated_document_count`` (collection metadata):
    a ``count_documents({})`` on a 420M-document collection is a scan.
    """

    def __init__(self, db: Any) -> None:
        self._db = db

    def document_count(self, collection: str) -> int:
        return int(self._db[collection].estimated_document_count())

    def find(self, collection, filter, *, projection=None, hint=None, sort=None):
        cursor = self._db[collection].find(dict(filter), dict(projection) if projection is not None else None)
        if hint is not None:
            cursor = cursor.hint(hint)
        if sort is not None:
            cursor = cursor.sort(list(sort))
        return cursor


# -- the frozen membership export -------------------------------------------

#: The covered enumeration. A covered query needs the projection to exclude
#: everything but ``_id``; the hint pins the index; the sort makes it ordered.
ENUMERATION_PROJECTION = {"_id": 1}
ENUMERATION_HINT = "_id_"
ENUMERATION_SORT = (("_id", 1),)


@dataclass(frozen=True)
class ShardRef:
    index: int
    file: str
    count: int
    sha256: str
    first: str
    last: str


@dataclass(frozen=True)
class MembershipExport:
    """A verified-on-read view of a frozen export directory."""

    directory: Path
    export_id: str
    collection: str
    total: int
    shards: tuple[ShardRef, ...]

    def read_ids(self, index: int) -> list[str]:
        """The ids of one shard; the file's sha256, count and order are re-checked."""
        ref = self.shards[index]
        path = self.directory / ref.file
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != ref.sha256:
            raise ExportError(f"shard {ref.file} does not match its recorded sha256; the export is corrupt")
        ids = data.decode("ascii").splitlines()
        if len(ids) != ref.count:
            raise ExportError(f"shard {ref.file} holds {len(ids)} ids, the manifest says {ref.count}")
        return ids


def _export_id(collection: str, total: int, shard_digests: Sequence[str]) -> str:
    h = hashlib.sha256()
    h.update(f"{EXPORT_FORMAT}\n{collection}\n{total}\n".encode("ascii"))
    for digest in shard_digests:
        h.update(digest.encode("ascii") + b"\n")
    return f"seq-protein-ids-{h.hexdigest()}"


def freeze_membership_export(
    mongo: MongoReader,
    out_dir: str | Path,
    *,
    shard_size: int = 1_000_000,
    collection: str = SEQ_PROTEIN,
) -> MembershipExport:
    """Enumerate every ``_id`` of ``collection`` ONCE, index-only, into shards.

    One covered query (projection ``{_id: 1}``, hint the ``_id`` index, sorted)
    is streamed into ``ids-<n>.txt`` files (one id per line) of ``shard_size``
    ids, each with a sha256. The count of ids written is reconciled against
    ``mongo.document_count(collection)``; the manifest (:data:`EXPORT_MANIFEST`)
    is written LAST and only on success, so an export without a manifest is
    incomplete and is never read. Refuses a non-empty directory, an id that is
    not 64 lowercase hex, and any id not strictly greater than its predecessor.
    """
    if shard_size < 1:
        raise ValueError("shard_size must be >= 1")
    out = Path(out_dir)
    if out.exists() and any(out.iterdir()):
        raise ExportError(f"{out} is not empty; a frozen export is written once and never overwritten")
    out.mkdir(parents=True, exist_ok=True)
    expected = mongo.document_count(collection)

    refs: list[ShardRef] = []
    total = 0
    previous: str | None = None
    buf: list[str] = []

    def flush() -> None:
        if not buf:
            return
        index = len(refs)
        name = f"ids-{index:06d}.txt"
        data = ("\n".join(buf) + "\n").encode("ascii")
        (out / name).write_bytes(data)
        refs.append(ShardRef(index, name, len(buf), hashlib.sha256(data).hexdigest(), buf[0], buf[-1]))
        buf.clear()

    cursor = mongo.find(
        collection,
        {},
        projection=dict(ENUMERATION_PROJECTION),
        hint=ENUMERATION_HINT,
        sort=list(ENUMERATION_SORT),
    )
    for doc in cursor:
        _id = doc.get("_id")
        if not isinstance(_id, str) or not _HEX64.match(_id):
            raise ExportError(f"_id {_id!r} in {collection} is not 64 lowercase hex characters")
        if previous is not None and not _id > previous:
            raise ExportError(f"_id {_id!r} does not follow {previous!r}; the enumeration is not sorted/unique")
        previous = _id
        buf.append(_id)
        total += 1
        if len(buf) >= shard_size:
            flush()
    flush()

    if total != expected:
        raise ExportError(
            f"enumerated {total} ids of {collection} but the collection reports {expected} documents; "
            "no manifest was written, so this export is unusable"
        )
    export_id = _export_id(collection, total, [r.sha256 for r in refs])
    manifest = {
        "format": EXPORT_FORMAT,
        "export_id": export_id,
        "collection": collection,
        "document_count": expected,
        "total_ids": total,
        "shard_size": shard_size,
        "shards": [
            {"index": r.index, "file": r.file, "count": r.count, "sha256": r.sha256, "first": r.first, "last": r.last}
            for r in refs
        ],
    }
    tmp = out / (EXPORT_MANIFEST + ".tmp")
    tmp.write_text(json.dumps(manifest, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, out / EXPORT_MANIFEST)
    return load_export(out)


def load_export(directory: str | Path) -> MembershipExport:
    """Read an export manifest and check its internal consistency.

    Shard FILES are re-checksummed lazily by :meth:`MembershipExport.read_ids`.
    """
    d = Path(directory)
    path = d / EXPORT_MANIFEST
    if not path.is_file():
        raise ExportError(f"{d} has no {EXPORT_MANIFEST}; the export is incomplete or was never frozen")
    manifest = json.loads(path.read_text(encoding="utf-8"))
    if manifest.get("format") != EXPORT_FORMAT:
        raise ExportError(f"unsupported export format {manifest.get('format')!r}")
    shards = tuple(
        ShardRef(s["index"], s["file"], s["count"], s["sha256"], s["first"], s["last"]) for s in manifest["shards"]
    )
    if [s.index for s in shards] != list(range(len(shards))):
        raise ExportError("shard indexes are not 0..n-1")
    total = sum(s.count for s in shards)
    if total != manifest["total_ids"] or total != manifest["document_count"]:
        raise ExportError("manifest total does not reconcile with its shards and the recorded document count")
    expected_id = _export_id(manifest["collection"], total, [s.sha256 for s in shards])
    if manifest["export_id"] != expected_id:
        raise ExportError("export_id does not match its shard checksums")
    return MembershipExport(d, manifest["export_id"], manifest["collection"], total, shards)


# -- W1's persisted KO -> function-text map ---------------------------------


@dataclass(frozen=True)
class KoFunctionMap:
    """Rows of W1's ``term_function_map.tsv`` keyed by standardized term CURIE."""

    rows: Mapping[str, Mapping[str, str]]
    sha256: str

    def lookup(self, ko_id: str) -> Mapping[str, str] | None:
        """The map row of ``K00001`` (via the standardized ``KO:K00001``), or None."""
        return self.rows.get(standardize("ontology_term", f"KO:{ko_id}"))


def load_ko_function_map(path: str | Path) -> KoFunctionMap:
    """Read W1's persisted map. The header must be exactly W1's columns."""
    raw = Path(path).read_bytes()
    text = raw.decode("utf-8")
    reader = csv.reader(text.splitlines(), delimiter="\t")
    header = next(reader, None)
    if tuple(header or ()) != tuple(TERM_FUNCTION_MAP_COLUMNS):
        raise ProteinLoadError(f"{path} is not a W1 term_function_map.tsv (header {header!r})")
    rows: dict[str, dict[str, str]] = {}
    for fields in reader:
        if len(fields) != len(TERM_FUNCTION_MAP_COLUMNS):
            raise ProteinLoadError(f"{path}: malformed row {fields!r}")
        row = dict(zip(TERM_FUNCTION_MAP_COLUMNS, fields))
        prior = rows.get(row["term_curie"])
        if prior is not None and prior != row:
            raise ProteinLoadError(f"{path}: term {row['term_curie']!r} appears twice with different content")
        rows[row["term_curie"]] = row
    return KoFunctionMap(rows, hashlib.sha256(raw).hexdigest())


# -- methods -----------------------------------------------------------------


def method_rows(export_id: str) -> list[dict[str, Any]]:
    """The four ``method`` rows, validated by lw-1's rules.

    ``algorithm_version`` is ``'unknown'`` and the parameters are
    ``{"parameter_status":"unknown"}``: the sources record neither, and that is
    the truth. ``source_dataset`` is the membership export id.
    """
    rows = [
        {
            "method_name": name,
            "algorithm": algorithm,
            "algorithm_version": _ALGORITHM_VERSION,
            "parameters_json": canonical_parameter_set(dict(_UNKNOWN_PARAMETERS)),
            "parameter_set_hash": parameter_set_hash(dict(_UNKNOWN_PARAMETERS)),
            "source_dataset": export_id,
            "description": description,
        }
        for name, (algorithm, description) in METHOD_SPECS.items()
    ]
    validated, _registry = cl.validate_method_rows(rows)
    return validated


# -- one shard ---------------------------------------------------------------


@dataclass
class ShardRows:
    """Everything one shard produced. Nothing here has been written anywhere."""

    shard_index: int
    shard_sha256: str
    expected_ids: int
    entity_rows: dict[str, list[dict[str, Any]]]
    content_rows: dict[str, list[dict[str, Any]]]
    alias_rows: list[dict[str, Any]]
    methods: list[dict[str, Any]]
    links: dict[str, list[dict[str, Any]]]
    report: dict[str, Any] = field(default_factory=dict)

    def row_counts(self) -> dict[str, int]:
        return {
            "protein_entity": len(self.entity_rows["protein"]),
            "protein_content": len(self.content_rows["protein"]),
            "function_entity": len(self.entity_rows["function"]),
            "function_content": len(self.content_rows["function"]),
            "protein_alias": len(self.alias_rows),
            "method": len(self.methods),
            schema.PROTEIN_X_FUNCTION: len(self.links[schema.PROTEIN_X_FUNCTION]),
        }


def _chunks(items: Sequence[str], size: int) -> Iterator[list[str]]:
    for i in range(0, len(items), size):
        yield list(items[i : i + size])


def _read_by_id(mongo: MongoReader, collection: str, ids: Sequence[str]) -> dict[str, Mapping[str, Any]]:
    """Point-read ``ids`` by ``_id``. Anything returned that was not asked for is an error."""
    asked = set(ids)
    out: dict[str, Mapping[str, Any]] = {}
    for doc in mongo.find(collection, {"_id": {"$in": list(ids)}}):
        _id = doc.get("_id")
        if _id not in asked:
            raise ShardIncompleteError(f"{collection} returned _id {_id!r}, which was not requested")
        if _id in out:
            raise ShardIncompleteError(f"{collection} returned _id {_id!r} twice")
        out[_id] = doc
    return out


def _sub(doc: Mapping[str, Any], key: str) -> Mapping[str, Any]:
    value = doc.get(key)
    return value if isinstance(value, Mapping) else {}


def _text_or_none(value: Any) -> str | None:
    return value if isinstance(value, str) else None


class _Collector:
    """Accumulates one shard's rows and counters."""

    def __init__(self) -> None:
        self.counts: Counter[str] = Counter()
        self.protein_entity: dict[str, dict[str, Any]] = {}
        self.protein_content: dict[str, dict[str, Any]] = {}
        self.function_text: dict[str, str] = {}
        self.aliases: dict[tuple[str, str, str], dict[str, Any]] = {}
        self.pxf: list[dict[str, Any]] = []
        self.excluded: dict[str, str] = {}

    def add_protein(self, h: str, sequence: str) -> None:
        std = standardize("protein", sequence)
        self.protein_entity[h] = {"entity_hash": h, "entity_type": "protein", "standardizer_version": STANDARDIZER_VERSION}
        self.protein_content[h] = {
            "entity_hash": h,
            "sequence": std,
            "seq_length": len(std),
            "standardizer_version": STANDARDIZER_VERSION,
        }

    def add_alias(self, h: str, source: str, alias_id: Any) -> None:
        if not isinstance(alias_id, str) or not alias_id.strip():
            return
        schema.validate_alias("protein", h, source, alias_id, "present")
        self.aliases.setdefault((h, source, alias_id), {"entity_hash": h, "alias_source": source, "alias_id": alias_id})

    def link_function(self, h: str, text: Any, method: str, prefix: str) -> None:
        """One protein -> function-text link, with the stop-list and null accounting."""
        if not isinstance(text, str):
            self.counts[f"{prefix}_function_null"] += 1
            return
        if not standardize("function", text):
            self.counts[f"{prefix}_function_empty"] += 1
            return
        if schema.is_stoplisted_function(text):
            self.counts[f"{prefix}_function_stoplisted"] += 1
            return
        fh = entity_hash("function", text)
        prior = self.function_text.get(fh)
        if prior is None or text < prior:
            self.function_text[fh] = text
        self.counts[f"{prefix}_links"] += 1
        self.pxf.append(_link(h, fh, method, "", {}))


def _link(protein: str, function: str, method: str, link_key: str, metadata: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "subject_hash": protein,
        "object_hash": function,
        "relation": "annotated_as",
        "method_name": method,
        "link_key": link_key,
        "metadata": cl.canonical_metadata(dict(metadata)),
    }


def _decode_sequence(doc: Mapping[str, Any]) -> tuple[str | None, str]:
    """``(sequence, reason)``: the decompressed ``z_seq`` or why there is none."""
    z = doc.get("z_seq")
    if not isinstance(z, (bytes, bytearray, memoryview)):
        return None, "z_seq_missing_or_not_binary"
    try:
        return zlib.decompress(bytes(z)).decode("ascii"), ""
    except (zlib.error, UnicodeDecodeError):
        return None, "z_seq_not_zlib_ascii"


def _sql_in(values: Sequence[str]) -> str:
    for v in values:
        if not _HEX64.match(v):
            raise ValueError(f"refusing to inline non-hash value {v!r} into SQL")
    return ", ".join(f"'{v}'" for v in values)


def build_shard(
    ids: Sequence[str],
    mongo: MongoReader,
    query_fn: QueryFn,
    ko_map: KoFunctionMap,
    *,
    export_id: str,
    shard_index: int = 0,
    shard_sha256: str = "",
    read_batch: int = 1000,
    extra_cdm_hashes: Iterable[str] = (),
) -> ShardRows:
    """Read one shard's ids from all sources and build its rows. Pure of writes.

    ``ids`` is the shard of the FROZEN export; nothing else decides membership.
    ``extra_cdm_hashes`` are protein hashes the CALLER knows are in the CDM but
    not in the export; their CDM-RAST links are loaded too, and a protein entity
    is created from ``kbase.genomes.protein`` for each (hash-verified).

    Raises:
        ShardIncompleteError: an exported id has no ``seq_protein`` document, or
            a source returned a document that was not requested.
    """
    ids = list(ids)
    if len(set(ids)) != len(ids):
        raise ShardIncompleteError("the shard lists an id twice")
    for _id in ids:
        if not _HEX64.match(_id):
            raise ShardIncompleteError(f"shard id {_id!r} is not 64 lowercase hex")
    c = _Collector()
    c.counts["ids_expected"] = len(ids)

    for chunk in _chunks(ids, read_batch):
        seq_docs = _read_by_id(mongo, SEQ_PROTEIN, chunk)
        missing = [i for i in chunk if i not in seq_docs]
        if missing:
            raise ShardIncompleteError(
                f"{len(missing)} exported id(s) have no {SEQ_PROTEIN} document (first: {missing[0]}); "
                "the shard is not accounted for and is not checkpointed"
            )
        cdm_docs = _read_by_id(mongo, SEQ_PROTEIN_CDM, chunk)
        bakta_docs = _read_by_id(mongo, SEQ_PROTEIN_BAKTA, chunk)
        rast2_docs = _read_by_id(mongo, PROTEIN_TO_RAST2, chunk)
        kofam_docs = _read_by_id(mongo, SEQ_PROTEIN_KOFAM2, chunk)
        for _id in chunk:
            sequence, reason = _decode_sequence(seq_docs[_id])
            if sequence is None:
                c.excluded[_id] = reason
                continue
            if entity_hash("protein", sequence) != _id:
                c.excluded[_id] = "sequence_does_not_hash_to_id"
                continue
            c.counts["proteins"] += 1
            c.add_protein(_id, sequence)
            if _id in cdm_docs:
                c.counts["cdm_documents"] += 1
                value = cdm_docs[_id].get("cdm_id")
                if isinstance(value, str) and value.strip():
                    c.add_alias(_id, "cdm_protein", value)
                else:
                    c.counts["cdm_id_null"] += 1
            if _id in bakta_docs:
                _bakta(c, _id, bakta_docs[_id])
            if _id in rast2_docs:
                c.counts["rast2_documents"] += 1
                c.link_function(_id, rast2_docs[_id].get("function"), M_RAST2, "rast2")
            if _id in kofam_docs:
                _kofam(c, _id, kofam_docs[_id], ko_map)
    c.counts["ids_excluded"] = len(c.excluded)

    # -- CDM RAST: the shard's own proteins plus any caller-known CDM extras
    cdm_hashes = [i for i in ids if i in c.protein_entity]
    extras = sorted({h for h in extra_cdm_hashes if h not in set(ids)})
    _cdm_rast(c, query_fn, cdm_hashes + extras, read_batch)

    return _finish(c, ids, export_id, shard_index, shard_sha256)


def _bakta(c: _Collector, h: str, doc: Mapping[str, Any]) -> None:
    c.counts["bakta_documents"] += 1
    c.link_function(h, doc.get("product"), M_BAKTA, "bakta")
    md5 = doc.get("aa_hexdigest")
    if isinstance(md5, str) and md5.strip():
        c.add_alias(h, "protein_md5", md5)
    else:
        c.counts["bakta_aa_hexdigest_null"] += 1
    psc, pscc, ups = _sub(doc, "psc"), _sub(doc, "pscc"), _sub(doc, "ups")
    c.add_alias(h, "uniref90", psc.get("uniref90_id"))
    c.add_alias(h, "uniref50", psc.get("uniref50_id"))
    if pscc.get("uniref50_id") != psc.get("uniref50_id"):
        c.add_alias(h, "uniref50", pscc.get("uniref50_id"))
    c.add_alias(h, "uniparc", ups.get("uniparc_id"))


def _kofam(c: _Collector, h: str, doc: Mapping[str, Any], ko_map: KoFunctionMap) -> None:
    c.counts["kofam_documents"] += 1
    kos = doc.get("kos")
    if kos is None:
        c.counts["kofam_kos_null"] += 1
        return
    if not isinstance(kos, (list, tuple)) or not kos:
        c.counts["kofam_kos_empty"] += 1
        return
    for ko in kos:
        if not isinstance(ko, str) or not _KO_ID.match(ko):
            c.counts["kofam_ko_malformed"] += 1
            continue
        entry = ko_map.lookup(ko)
        if entry is None:
            c.counts["kofam_ko_missing_from_map"] += 1
            continue
        status = entry["status"]
        if status == STATUS_QUARANTINED:
            c.counts["kofam_ko_quarantined"] += 1
            continue
        if status == STATUS_NO_TEXT or status != STATUS_LOADED or not _HEX64.match(entry["function_entity_hash"]):
            c.counts["kofam_ko_no_text"] += 1
            continue
        curie = f"KO:{ko}"
        c.counts["kofam_links"] += 1
        c.pxf.append(_link(h, entry["function_entity_hash"], M_KOFAM, curie, {"ko_id": curie}))


def _cdm_rast(c: _Collector, query_fn: QueryFn, hashes: Sequence[str], read_batch: int) -> None:
    for chunk in _chunks(list(hashes), read_batch):
        asked = set(chunk)
        rows = query_fn(
            f"SELECT protein_hash, functional_annotation FROM {CDM_RAST_TABLE} "
            f"WHERE protein_hash IN ({_sql_in(chunk)})"
        )
        by_hash: dict[str, list[Any]] = {}
        for row in rows:
            ph = row.get("protein_hash")
            if ph not in asked:
                raise ProteinLoadError(f"{CDM_RAST_TABLE} returned protein_hash {ph!r}, which was not requested")
            by_hash.setdefault(ph, []).append(row.get("functional_annotation"))
        need = [h for h in by_hash if h not in c.protein_entity]
        created = _create_from_cdm(c, query_fn, need) if need else set()
        for h, texts in sorted(by_hash.items()):
            if h not in c.protein_entity:
                c.counts["cdm_rast_rows_without_entity"] += len(texts)
                continue
            for text in texts:
                c.counts["cdm_rast_rows"] += 1
                c.link_function(h, text, M_CDM_RAST, "cdm_rast")
        c.counts["cdm_rast_proteins_created"] += len(created)


def _create_from_cdm(c: _Collector, query_fn: QueryFn, hashes: Sequence[str]) -> set[str]:
    """Create protein entities from ``kbase.genomes.protein``, hash-verified."""
    asked = set(hashes)
    rows = query_fn(
        f"SELECT protein_id, hash, sequence FROM {CDM_PROTEIN_TABLE} WHERE hash IN ({_sql_in(hashes)})"
    )
    created: set[str] = set()
    seen: set[str] = set()
    for row in rows:
        h = row.get("hash")
        if h not in asked:
            raise ProteinLoadError(f"{CDM_PROTEIN_TABLE} returned hash {h!r}, which was not requested")
        seen.add(h)
        sequence = row.get("sequence")
        if not isinstance(sequence, str) or entity_hash("protein", sequence) != h:
            c.counts["cdm_sequence_hash_mismatch"] += 1
            c.excluded.setdefault(h, "cdm_sequence_does_not_hash_to_protein_hash")
            continue
        if h not in c.protein_entity:
            c.add_protein(h, sequence)
            created.add(h)
        c.add_alias(h, "cdm_protein", row.get("protein_id"))
    for h in sorted(asked - seen):
        c.counts["cdm_protein_missing"] += 1
        c.excluded.setdefault(h, "no_kbase_genomes_protein_row")
    return created


def _finish(c: _Collector, ids: Sequence[str], export_id: str, shard_index: int, shard_sha256: str) -> ShardRows:
    pxf_checked = cl.validate_link_rows(schema.PROTEIN_X_FUNCTION, c.pxf)
    aliases = [c.aliases[k] for k in sorted(c.aliases)]
    entity = {
        "protein": [c.protein_entity[h] for h in sorted(c.protein_entity)],
        "function": [
            {"entity_hash": fh, "entity_type": "function", "standardizer_version": STANDARDIZER_VERSION}
            for fh in sorted(c.function_text)
        ],
    }
    content = {
        "protein": [c.protein_content[h] for h in sorted(c.protein_content)],
        "function": [
            {"entity_hash": fh, "definition": c.function_text[fh], "standardizer_version": STANDARDIZER_VERSION}
            for fh in sorted(c.function_text)
        ],
    }
    counts = dict(sorted(c.counts.items()))
    counts["collapsed_identical_links"] = pxf_checked["collapsed_identical"]
    report = {
        "export_id": export_id,
        "stoplist_version": schema.STOPLIST_VERSION,
        "counts": counts,
        "excluded": dict(sorted(c.excluded.items())),
    }
    return ShardRows(
        shard_index=shard_index,
        shard_sha256=shard_sha256,
        expected_ids=len(ids),
        entity_rows=entity,
        content_rows=content,
        alias_rows=aliases,
        methods=method_rows(export_id),
        links={schema.PROTEIN_X_FUNCTION: pxf_checked["rows"]},
        report=report,
    )


# -- the ledger and the sink -------------------------------------------------


class ProteinLoadLedger:
    """Local JSON checkpoint ledger: one entry per completed shard.

    A shard is recorded only AFTER its sink call returned. The ledger is bound to
    one export id; another export's ledger is refused, and so is a recorded shard
    whose sha256 no longer matches the export.
    """

    def __init__(self, path: str | Path, export_id: str) -> None:
        self.path = Path(path)
        self.export_id = export_id
        self.completed: dict[str, dict[str, Any]] = {}
        if self.path.is_file():
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if data.get("format") != LEDGER_FORMAT or data.get("export_id") != export_id:
                raise LedgerMismatchError(
                    f"{self.path} belongs to export {data.get('export_id')!r}, not {export_id!r}"
                )
            self.completed = dict(data.get("completed", {}))

    def is_done(self, ref: ShardRef) -> bool:
        entry = self.completed.get(str(ref.index))
        if entry is None:
            return False
        if entry["shard_sha256"] != ref.sha256:
            raise LedgerMismatchError(f"shard {ref.index} was checkpointed under a different sha256")
        return True

    def record(self, rows: ShardRows) -> None:
        self.completed[str(rows.shard_index)] = {
            "shard_sha256": rows.shard_sha256,
            "ids": rows.expected_ids,
            "rows": rows.row_counts(),
            "report": rows.report,
        }
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(
            json.dumps(
                {"format": LEDGER_FORMAT, "export_id": self.export_id, "completed": self.completed},
                sort_keys=True,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        os.replace(tmp, self.path)


Sink = Callable[[ShardRows], None]


class CapabilitySink:
    """Write a shard through :class:`ClearinghouseCapability`, in dependency order:
    methods -> entities -> aliases -> links.

    ``register_methods`` / ``register_aliases`` / ``register_links`` are
    fill-only themselves. ``register`` of an entity or content row is a plain
    append, so this sink first drops the rows whose ``entity_hash`` is already in
    ``<type>_entity`` (``known``) or ``<type>_content`` (``content``). That is
    what makes re-sinking a shard that was written but not checkpointed (an
    interrupted run, or a function text two shards share) add nothing.
    """

    def __init__(self, capability: Any) -> None:
        self.cap = capability

    def _unseen(self, etype: str, rows: Sequence[Mapping[str, Any]], kind: str) -> list[Mapping[str, Any]]:
        if not rows:
            return []
        hashes = [r["entity_hash"] for r in rows]
        if kind == "entity":
            present = set(self.cap.known(etype, hashes))
        else:
            present = {r["entity_hash"] for r in self.cap.content(etype, hashes)}
        return [r for r in rows if r["entity_hash"] not in present]

    def __call__(self, rows: ShardRows) -> None:
        cap = self.cap
        cap.register_methods(rows.methods)
        for etype in ("function", "protein"):
            for kind, table in (("entity", rows.entity_rows), ("content", rows.content_rows)):
                fresh = self._unseen(etype, table[etype], kind)
                if fresh:
                    cap.register(etype, fresh, kind=kind)
        if rows.alias_rows:
            cap.register_aliases("protein", rows.alias_rows)
        links = rows.links[schema.PROTEIN_X_FUNCTION]
        if links:
            cap.register_links(schema.PROTEIN_X_FUNCTION, links, methods=rows.methods)


def run_protein_load(
    export: MembershipExport,
    mongo: MongoReader,
    query_fn: QueryFn,
    ko_map: KoFunctionMap,
    sink: Sink,
    ledger: ProteinLoadLedger,
    *,
    shards: Iterable[int] | None = None,
    read_batch: int = 1000,
    extra_cdm_hashes: Callable[[int], Iterable[str]] | None = None,
) -> dict[str, Any]:
    """Point-read the export shard by shard, sink each, checkpoint after the sink.

    Already-checkpointed shards are skipped (resume). A shard that fails leaves
    the ledger untouched for it, so the next run redoes it from the start.
    """
    if ledger.export_id != export.export_id:
        raise LedgerMismatchError("ledger and export disagree on the export id")
    wanted = list(range(len(export.shards))) if shards is None else list(shards)
    done: list[int] = []
    skipped: list[int] = []
    for index in wanted:
        ref = export.shards[index]
        if ledger.is_done(ref):
            skipped.append(index)
            continue
        rows = build_shard(
            export.read_ids(index),
            mongo,
            query_fn,
            ko_map,
            export_id=export.export_id,
            shard_index=index,
            shard_sha256=ref.sha256,
            read_batch=read_batch,
            extra_cdm_hashes=extra_cdm_hashes(index) if extra_cdm_hashes else (),
        )
        sink(rows)
        ledger.record(rows)
        done.append(index)
    return {
        "export_id": export.export_id,
        "shards_done": done,
        "shards_skipped": skipped,
        "ko_map_sha256": ko_map.sha256,
        "totals": _totals(ledger),
    }


def _totals(ledger: ProteinLoadLedger) -> dict[str, int]:
    total: Counter[str] = Counter()
    for entry in ledger.completed.values():
        for k, v in entry["report"]["counts"].items():
            total[k] += v
    return dict(sorted(total.items()))
