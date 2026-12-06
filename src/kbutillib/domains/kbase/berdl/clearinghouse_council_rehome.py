"""lw-4: the W2 re-home of the GO-council results onto ``function_x_ontology_term``.

Reads the council rows ALREADY in ``function_result`` and PRODUCES ROWS: one
``method`` row per distinct ``(source, parameter_set_hash)`` and one
``function_x_ontology_term`` link per ``(function, GO term, method, payload)``
with ``relation = 'maps_to'`` and ``metadata.basis = 'inferred'``. Nothing is
written to the lake and nothing is deleted or rewritten: the source rows stay
exactly where they are (:func:`fetch_council_rows` and
:func:`fetch_go_term_hashes` issue ``SELECT`` only; a test pins that). A caller
hands :attr:`CouncilRehomeResult.methods` / ``links`` to ``register_methods`` /
``register_links``. Every row is run through lw-1's
:func:`~kbutillib.domains.kbase.berdl.clearinghouse_links.validate_method_rows`
and ``validate_link_rows`` before :func:`build_council_rehome` returns; the
rules are not re-implemented here.

THE RULE: no relationship between two entities is written into a
``<type>_result`` payload. The payloads read here are the historical ones; the
relationship they carry is re-stated as a link row.

THE THREE PAYLOAD SHAPES (read from the lake 2026-11-27; the writers of the two
``go_council_mapping`` shapes are not in this repo, the third is
``council_publish`` / ``function-to-go-council.toml``):

``go_council_mapping`` / ``kbu-council/go_mf@4``
    ``assigned`` is a list of ``{"go_id": "GO:...", "confidence": "high"|null}``;
    siblings ``votes`` ({GO id: count}), ``decided_by``, ``final_confidence``,
    ``n_valid_proposers``, ``retried``, ``status`` ('ok' | 'unresolved'),
    ``council`` ({entity_hash, item_id, job_id}), and for an unresolved item
    ``attempts`` / ``failed_calls``.
``go_council_mapping`` / ``ontomap-go-text-union/1.0.0``
    The same ``assigned`` list; siblings ``stage``, ``status``
    ('abstained'), ``abstain_detail``, ``decline_reason``, ``n_candidates``,
    ``votes``, ``council`` (null). All 760 rows measured are retrieval
    abstentions with ``assigned == []``; the extractor still reads ``assigned``.
``go_molecular_function`` / ``council/go_mf@4``
    ``go_ids`` is a list of GO ids and ``go_confidences`` is positionally
    aligned with it; siblings ``function_text``, ``decided_by``,
    ``final_confidence``, ``decline_reason``, ``no_functional_content``,
    ``n_valid_proposers``, ``retried``, ``roster_fingerprint``,
    ``route_fingerprints``, ``council`` ({item_id, job_id, store_id} or null).

EVIDENCE. ``metadata.evidence`` is the payload itself, parsed so that every
fractional number is kept as its original decimal TEXT (a string; never a
float) and every key, nesting level, ``null`` and integer is preserved. Rows
whose payload names no GO term (abstentions, unresolved items, ``go_ids == []``)
carry no mapping and emit no link; they are counted.

link_key is the sha256 hex of the canonical JSON of that same payload, so two
observations of one (function, GO term) pair under one method that differ at
all are both kept.

METHOD NAMES. lw-1's pattern ``<algorithm>@<version>/<label>`` forbids '/' and
'@' inside the algorithm and version parts, so the raw sources (which contain
both) cannot be method names. The names are derived, and each carries the FULL
64-hex ``parameter_set_hash`` of the source row's slot:

====================================  ===================================================
raw source                            method_name
====================================  ===================================================
``kbu-council/go_mf@4``               ``go-council@4/kbu-council-<parameter_set_hash>``
``council/go_mf@4``                   ``go-council@4/council-<parameter_set_hash>``
``ontomap-go-text-union/1.0.0``       ``ontomap-go-text-union@1.0.0/ontomap-<parameter_set_hash>``
====================================  ===================================================

The RAW source string is kept unchanged in the method row's ``algorithm``,
``source_dataset`` and ``description``. ``source_dataset`` also names the
``function_result`` snapshot id the rows were read at.

MISSING GO TERMS. The GO ``ontology_term`` entities are loaded by W1
(lw-3). A GO id whose entity hash is not in the supplied inventory gets NO
link; it is listed, with how many times it was named, in
``report['skipped_go_ids']``.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Collection, Iterable, Mapping

from ...identity import canonical_parameter_set, parameter_set_hash
from ...identity.standardizers import entity_hash, standardize
from . import clearinghouse_links as cl
from . import clearinghouse_schema as schema
from .clearinghouse_ontology_wave import QueryFn

__all__ = [
    "COUNCIL_SOURCES",
    "RELATION",
    "BASIS",
    "FUNCTION_RESULT_TABLE",
    "ONTOLOGY_TERM_CONTENT_TABLE",
    "PARAMETER_SET_REGISTRY_TABLE",
    "CouncilRehomeError",
    "MissingParameterSetError",
    "CouncilRehomeResult",
    "method_name_for",
    "parse_payload",
    "extract_go_ids",
    "build_council_rehome",
    "fetch_council_rows",
    "fetch_parameter_sets",
    "fetch_go_term_hashes",
    "run_council_rehome",
]

RELATION = "maps_to"
BASIS = "inferred"

_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_SNAPSHOT_ID = re.compile(r"^[0-9]+$")

_NS = schema.CLEARINGHOUSE_NAMESPACE
FUNCTION_RESULT_TABLE = f"{_NS}.{schema.table_name('function', 'result')}"
# term_id lives ONLY in ontology_term_content (the entity table carries hash/type/provenance).
ONTOLOGY_TERM_CONTENT_TABLE = f"{_NS}.{schema.table_name('ontology_term', 'content')}"
PARAMETER_SET_REGISTRY_TABLE = f"{_NS}.{schema.PARAMETER_SET_TABLE}"

#: Editable. raw source -> what is read and how its method is named.
#: ``extractor`` is ``assigned`` (list of {go_id, confidence}) or ``go_ids``
#: (list aligned with ``go_confidences``).
COUNCIL_SOURCES: dict[str, dict[str, str]] = {
    "kbu-council/go_mf@4": {
        "result_type": "go_council_mapping",
        "algorithm_prefix": "go-council",
        "version": "4",
        "slug": "kbu-council",
        "extractor": "assigned",
    },
    "council/go_mf@4": {
        "result_type": "go_molecular_function",
        "algorithm_prefix": "go-council",
        "version": "4",
        "slug": "council",
        "extractor": "go_ids",
    },
    "ontomap-go-text-union/1.0.0": {
        "result_type": "go_council_mapping",
        "algorithm_prefix": "ontomap-go-text-union",
        "version": "1.0.0",
        "slug": "ontomap",
        "extractor": "assigned",
    },
}


class CouncilRehomeError(ValueError):
    """The re-home cannot proceed."""


class MissingParameterSetError(CouncilRehomeError):
    """A source row's parameter_set_hash has no registry entry."""


def method_name_for(source: str, parameter_set_hash_hex: str) -> str:
    """The lw-1-conforming method name of ``(source, parameter_set_hash)``."""
    spec = COUNCIL_SOURCES.get(source)
    if spec is None:
        raise CouncilRehomeError(f"unknown council source {source!r}; expected one of {sorted(COUNCIL_SOURCES)}")
    if not _HEX64.match(parameter_set_hash_hex or ""):
        raise CouncilRehomeError(f"parameter_set_hash {parameter_set_hash_hex!r} is not 64 lowercase hex")
    return f"{spec['algorithm_prefix']}@{spec['version']}/{spec['slug']}-{parameter_set_hash_hex}"


# -- payloads ----------------------------------------------------------------


def parse_payload(text: str) -> Any:
    """Parse a payload keeping fractional numbers LOSSLESSLY as decimal strings.

    Every float token is kept as its original text (a ``str``); integers stay
    integers; key order is irrelevant (canonical JSON sorts). Duplicate keys,
    NaN and Infinity are refused.
    """

    def _pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for key, value in pairs:
            if key in out:
                raise ValueError(f"duplicate key {key!r}")
            out[key] = value
        return out

    def _constant(token: str) -> Any:
        raise ValueError(f"{token} is not allowed")

    return json.loads(text, object_pairs_hook=_pairs, parse_float=str, parse_constant=_constant)


def extract_go_ids(payload: Mapping[str, Any], extractor: str) -> list[str]:
    """The GO ids a parsed payload maps its function to, in payload order.

    Raises:
        CouncilRehomeError: the list field is absent or malformed.
    """
    if extractor == "assigned":
        items = payload.get("assigned")
        if not isinstance(items, list):
            raise CouncilRehomeError("payload has no 'assigned' list")
        ids = []
        for item in items:
            go_id = item.get("go_id") if isinstance(item, Mapping) else item
            if not isinstance(go_id, str) or not go_id.strip():
                raise CouncilRehomeError(f"'assigned' entry without a go_id: {item!r}")
            ids.append(go_id)
        return ids
    if extractor == "go_ids":
        items = payload.get("go_ids")
        if not isinstance(items, list) or not all(isinstance(i, str) and i.strip() for i in items):
            raise CouncilRehomeError("payload has no 'go_ids' list of strings")
        return list(items)
    raise CouncilRehomeError(f"unknown extractor {extractor!r}")


# -- building ----------------------------------------------------------------


@dataclass
class CouncilRehomeResult:
    """Everything produced. Nothing here has been written anywhere."""

    snapshot_id: str
    #: ``method`` rows (no observed_at / ingest_batch_id), validated.
    methods: list[dict[str, Any]]
    #: ``function_x_ontology_term`` rows (metadata as canonical JSON text), validated.
    links: list[dict[str, Any]]
    #: parameter-set registry rows the methods imply (already in the lake for
    #: these sources; offered so a caller can register a missing one).
    registry_rows: list[dict[str, Any]]
    report: dict[str, Any] = field(default_factory=dict)


def _method_row(source: str, psh: str, canonical_json: str, snapshot_id: str) -> dict[str, Any]:
    spec = COUNCIL_SOURCES[source]
    return {
        "method_name": method_name_for(source, psh),
        "algorithm": source,
        "algorithm_version": spec["version"],
        "parameters_json": canonical_json,
        "parameter_set_hash": psh,
        "source_dataset": f"function_result source={source} snapshot_id={snapshot_id}",
        "description": (
            f"GO molecular-function mappings re-homed from function_result rows "
            f"of source {source} (result_type {spec['result_type']}); inferred "
            f"maps_to links, one per GO term named by the payload."
        ),
    }


def build_council_rehome(
    function_result_rows: Iterable[Mapping[str, Any]],
    *,
    parameter_sets: Mapping[str, str],
    go_term_hashes: Collection[str],
    snapshot_id: str,
) -> CouncilRehomeResult:
    """Turn council ``function_result`` rows into methods and links. Pure.

    Args:
        function_result_rows: rows with ``entity_hash``, ``result_type``,
            ``source``, ``parameter_set_hash`` and ``payload`` (JSON text).
            They are never modified.
        parameter_sets: ``parameter_set_hash -> canonical_json`` (the registry).
        go_term_hashes: entity hashes of the ``ontology_term`` entities that
            exist (W1). A GO id outside it is reported and skipped.
        snapshot_id: the ``function_result`` Iceberg snapshot the rows were
            read at (digits); bound into ``source_dataset``.

    Raises:
        CouncilRehomeError: bad snapshot id, an unknown source, a
            result_type that does not belong to its source.
        MissingParameterSetError: a slot's hash has no registry entry.
        LinkRefusedError: lw-1 refused a produced row (a bug here).
    """
    if not _SNAPSHOT_ID.match(str(snapshot_id)):
        raise CouncilRehomeError(f"snapshot_id {snapshot_id!r} must be an explicit Iceberg snapshot id (digits)")
    snapshot_id = str(snapshot_id)
    known_terms = set(go_term_hashes)

    groups: dict[tuple[str, str], dict[str, Any]] = {}
    links: list[dict[str, Any]] = []
    skipped_go: Counter[str] = Counter()
    malformed: list[dict[str, str]] = []
    rows_read = 0

    for row in function_result_rows:
        rows_read += 1
        source = row.get("source")
        spec = COUNCIL_SOURCES.get(source)
        if spec is None:
            raise CouncilRehomeError(f"row {rows_read - 1}: unknown council source {source!r}")
        if row.get("result_type") != spec["result_type"]:
            raise CouncilRehomeError(
                f"row {rows_read - 1}: source {source!r} is read as result_type "
                f"{spec['result_type']!r}, got {row.get('result_type')!r}"
            )
        psh = row.get("parameter_set_hash")
        key = (source, psh)
        if key not in groups:
            if psh not in parameter_sets:
                raise MissingParameterSetError(
                    f"no parameter_set registry entry for parameter_set_hash {psh!r} (source {source!r})"
                )
            groups[key] = {
                "rows": 0, "rows_with_go": 0, "rows_without_go": 0, "rows_all_skipped": 0, "malformed": 0,
                "go_mentions": 0, "go_skipped": 0, "link_rows": 0,
            }
        stats = groups[key]
        stats["rows"] += 1
        fhash = row.get("entity_hash")
        try:
            if not isinstance(fhash, str) or not _HEX64.match(fhash):
                raise CouncilRehomeError("entity_hash is not 64 lowercase hex")
            payload = parse_payload(row["payload"])
            if not isinstance(payload, dict) or not payload:
                raise CouncilRehomeError("payload is not a non-empty JSON object")
            go_ids = extract_go_ids(payload, spec["extractor"])
        except (CouncilRehomeError, ValueError, KeyError, TypeError) as exc:
            stats["malformed"] += 1
            malformed.append({"entity_hash": str(fhash), "source": str(source), "reason": str(exc)[:200]})
            continue
        if not go_ids:
            stats["rows_without_go"] += 1
            continue
        link_key = cl.canonical_json_sha256(payload)
        metadata = cl.canonical_metadata({"basis": BASIS, "evidence": payload})
        method = method_name_for(source, psh)
        emitted = 0
        for go_id in go_ids:
            stats["go_mentions"] += 1
            std = standardize("ontology_term", go_id)
            thash = entity_hash("ontology_term", std)
            if thash not in known_terms:
                stats["go_skipped"] += 1
                skipped_go[std] += 1
                continue
            links.append(
                {
                    "subject_hash": fhash,
                    "object_hash": thash,
                    "relation": RELATION,
                    "method_name": method,
                    "link_key": link_key,
                    "metadata": metadata,
                }
            )
            emitted += 1
        if emitted:
            stats["rows_with_go"] += 1
        else:
            stats["rows_all_skipped"] += 1

    methods_in = []
    for (source, psh), _stats in sorted(groups.items()):
        canonical = canonical_parameter_set(json.loads(parameter_sets[psh]))
        if parameter_set_hash(json.loads(parameter_sets[psh])) != psh:
            raise CouncilRehomeError(
                f"registry canonical_json for {psh!r} does not hash to it; refusing to build a method on it"
            )
        methods_in.append(_method_row(source, psh, canonical, snapshot_id))
    methods, registry_rows = cl.validate_method_rows(methods_in)
    checked = cl.validate_link_rows(schema.FUNCTION_X_ONTOLOGY_TERM, links)
    link_rows = checked["rows"]

    per_method: dict[str, dict[str, Any]] = {}
    for (source, psh), stats in sorted(groups.items()):
        name = method_name_for(source, psh)
        stats = dict(stats)
        stats["link_rows"] = sum(1 for r in link_rows if r["method_name"] == name)
        stats["source"] = source
        stats["parameter_set_hash"] = psh
        per_method[name] = stats
    report = {
        "snapshot_id": snapshot_id,
        # ITEMS = function_result rows (functions x slots); ROWS = emitted links.
        "items_read": rows_read,
        "items_with_links": sum(s["rows_with_go"] for s in per_method.values()),
        "items_without_go": sum(s["rows_without_go"] for s in per_method.values()),
        "items_all_go_skipped": sum(s["rows_all_skipped"] for s in per_method.values()),
        "items_malformed": sum(s["malformed"] for s in per_method.values()),
        "link_rows": len(link_rows),
        "collapsed_identical": checked["collapsed_identical"],
        "go_mentions": sum(s["go_mentions"] for s in per_method.values()),
        "go_mentions_skipped": sum(s["go_skipped"] for s in per_method.values()),
        "distinct_skipped_go_ids": len(skipped_go),
        "skipped_go_ids": dict(sorted(skipped_go.items())),
        "malformed": malformed,
        "methods": per_method,
    }
    return CouncilRehomeResult(
        snapshot_id=snapshot_id, methods=methods, links=link_rows, registry_rows=registry_rows, report=report
    )


# -- reading the lake (SELECT only) -----------------------------------------


def fetch_council_rows(query_fn: QueryFn, snapshot_id: str) -> list[dict[str, Any]]:
    """Read every council ``function_result`` row AS OF ``snapshot_id``. SELECT only."""
    if not _SNAPSHOT_ID.match(str(snapshot_id)):
        raise ValueError(f"snapshot_id {snapshot_id!r} must be an explicit Iceberg snapshot id (digits)")
    rows: list[dict[str, Any]] = []
    for source, spec in COUNCIL_SOURCES.items():
        sql = (
            "SELECT entity_hash, entity_type, result_type, source, parameter_set_hash, "
            "result_type_version, payload, observed_at "
            f"FROM {FUNCTION_RESULT_TABLE} VERSION AS OF {int(snapshot_id)} "
            f"WHERE result_type = '{spec['result_type']}' AND source = '{source}' "
            "ORDER BY entity_hash, parameter_set_hash, observed_at"
        )
        rows.extend(query_fn(sql))
    return rows


def fetch_parameter_sets(query_fn: QueryFn, hashes: Iterable[str]) -> dict[str, str]:
    """``parameter_set_hash -> canonical_json`` for the given hashes. SELECT only."""
    wanted = sorted({h for h in hashes if _HEX64.match(h)})
    if not wanted:
        return {}
    listed = ", ".join(f"'{h}'" for h in wanted)
    sql = (
        f"SELECT parameter_set_hash, canonical_json FROM {PARAMETER_SET_REGISTRY_TABLE} "
        f"WHERE parameter_set_hash IN ({listed})"
    )
    return {r["parameter_set_hash"]: r["canonical_json"] for r in query_fn(sql)}


def fetch_go_term_hashes(query_fn: QueryFn, ontology_snapshot_id: str) -> set[str]:
    """Entity hashes of the loaded GO terms, AS OF ``ontology_snapshot_id``. SELECT only.

    Reads ``ontology_term_content`` (the table that has ``term_id``), pinned to
    an explicit Iceberg snapshot id exactly like :func:`fetch_council_rows`.
    """
    if not _SNAPSHOT_ID.match(str(ontology_snapshot_id)):
        raise ValueError(
            f"ontology_snapshot_id {ontology_snapshot_id!r} must be an explicit Iceberg snapshot id (digits)"
        )
    sql = (
        f"SELECT entity_hash FROM {ONTOLOGY_TERM_CONTENT_TABLE} VERSION AS OF {int(ontology_snapshot_id)} "
        "WHERE term_id LIKE 'GO:%'"
    )
    return {r["entity_hash"] for r in query_fn(sql)}


def run_council_rehome(
    query_fn: QueryFn, *, snapshot_id: str, ontology_snapshot_id: str
) -> CouncilRehomeResult:
    """Read the council rows, their parameter sets and the GO inventory; build rows.

    ``snapshot_id`` is the ``function_result`` snapshot to read (resolve it
    where metadata tables are readable; the BERDL MCP SQL endpoint refuses
    them). ``ontology_snapshot_id`` is the ``ontology_term_content`` snapshot
    the GO inventory is read at; it is recorded in the report. Nothing is written.
    """
    rows = fetch_council_rows(query_fn, snapshot_id)
    params = fetch_parameter_sets(query_fn, (r.get("parameter_set_hash", "") for r in rows))
    terms = fetch_go_term_hashes(query_fn, ontology_snapshot_id)
    result = build_council_rehome(rows, parameter_sets=params, go_term_hashes=terms, snapshot_id=snapshot_id)
    result.report["ontology_term_content_snapshot_id"] = str(ontology_snapshot_id)
    return result
