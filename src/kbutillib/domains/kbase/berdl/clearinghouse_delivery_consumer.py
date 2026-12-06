"""The W4 delivery CONSUMER: load a prehashed delivery through the register verbs.

Input is a delivery directory (``delivery.json`` plus parquet batches, the
contract in :mod:`clearinghouse_delivery`). The consumer loads it in dependency
order -- methods (with their ``parameter_set`` registry rows), entities,
aliases, links -- through the existing writers: ``_register_methods``,
``register`` (entities), ``register_aliases`` and ``_register_links``. The
underscore variants are the bodies of the public verbs that run INSIDE the
namespace writer lock; this module takes that lock once for the whole delivery
and re-taking it per verb would refuse itself.

PREVALIDATION. Under the lock and BEFORE the first lake write, every file,
key, alias, method and link endpoint is checked against the UNION of the
target's committed rows and the delivery's rows. Any violation refuses the
whole delivery (:class:`DeliveryRefusedError`) with nothing written and no
ledger state created.

RECOVERY. The ledger is bound to ``(namespace, delivery_id, manifest digest)``.
A restart reads the lake, not the ledger, to decide what is missing: each
batch's rows are compared with committed rows by FULL KEY and SEMANTIC
equality (every non-clock column), conflicting rows refuse, and only missing
rows are appended. A changed manifest under the same delivery identity is
refused; a new manifest needs a new ``delivery_id``.

THE RULE: a ``<type>_result`` (or ``_content``) batch is refused outright --
relationships are rows of the seven joining tables, never result payloads.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Mapping, Sequence

from . import clearinghouse_delivery as cd
from . import clearinghouse_ingest as ci
from . import clearinghouse_links as cl
from . import clearinghouse_schema as schema
from .clearinghouse_capability import (
    ClearinghouseCapability,
    ClearinghouseSchemaPreflightError,
    _FQN_PREFIX,
    _in_literal,
    _quote_fqn,
)

__all__ = [
    "DeliveryRefusedError",
    "DeliveryBindingError",
    "manifest_digest",
    "consume_delivery",
]

_CLOCK = ("observed_at", "ingest_batch_id")


class DeliveryRefusedError(cd.DeliveryError):
    """Prevalidation refused the delivery. Nothing has been written."""


class DeliveryBindingError(DeliveryRefusedError):
    """The ledger is bound to another namespace or another manifest."""


def manifest_digest(manifest: Mapping[str, Any]) -> str:
    """sha256 of the canonical JSON of the manifest."""
    return hashlib.sha256(
        json.dumps(manifest, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    ).hexdigest()


def _refuse(message: str) -> DeliveryRefusedError:
    return DeliveryRefusedError(f"{message}. Nothing has been written.")


def _strip(row: Mapping[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in row.items() if k not in _CLOCK}


def _allowed_table(table: str) -> bool:
    if table in (schema.METHOD_TABLE, schema.PARAMETER_SET_TABLE) or table in schema.JOIN_TABLES:
        return True
    return table.endswith("_entity") or table.endswith("_alias")


def _etype(table: str) -> str:
    return table.rsplit("_", 1)[0]


# -- reading the delivery ----------------------------------------------------


def _load(root: Path) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, list[dict[str, Any]]]]:
    """Validate every file and return ``(manifest, batches, rows by table)``."""
    manifest = cd.read_delivery(root)
    for entry in manifest.get("batches", []):
        table = str(entry.get("table"))
        if not _allowed_table(table):
            raise _refuse(
                f"batch table {table!r} is not loadable by a delivery (only method, "
                "parameter_set, <type>_entity, <type>_alias and the seven joining "
                "tables; no relationship is ever written into a result payload)"
            )
    try:
        manifest = cd.validate_delivery(root, union_with_target=True)
    except cd.DeliveryError as exc:
        raise _refuse(f"delivery is invalid: {exc}") from exc
    derived = cd.ulid_from_digest(
        hashlib.sha256(
            "\0".join(e["content_sha256"] for e in manifest["batches"]).encode("utf-8")
        ).digest()
    )
    if manifest.get("delivery_id") != derived:
        raise _refuse(
            f"delivery_id {manifest.get('delivery_id')!r} does not re-derive from the "
            f"batches' content digests ({derived}); a changed manifest requires a new "
            "delivery identity"
        )
    import pyarrow.parquet as pq  # noqa: PLC0415

    tables: dict[str, list[dict[str, Any]]] = {}
    for entry in manifest["batches"]:
        rows = pq.read_table(root / entry["file"]).to_pylist()
        tables.setdefault(entry["table"], []).extend(rows)
    return manifest, manifest["batches"], tables


# -- lake reads ---------------------------------------------------------------


def _fqn(table: str) -> str:
    return _quote_fqn(f"{_FQN_PREFIX}.{table}", "spark")


def _committed(cap: ClearinghouseCapability, table: str, columns: Sequence[str], key: str, values: Sequence[str]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    ordered = sorted(set(values))
    for start in range(0, len(ordered), cap._IN_CHUNK):
        chunk = ordered[start : start + cap._IN_CHUNK]
        out.extend(
            cap._run(
                f"SELECT DISTINCT {', '.join(columns)} FROM {_fqn(table)} WHERE {_in_literal(key, chunk)}",
                params=None,
                engine="spark",
            )
        )
    return out


def _assert_tables(cap: ClearinghouseCapability, tables: Sequence[str], *, write_ns: str) -> None:
    special = [t for t in tables if t in (schema.METHOD_TABLE, schema.PARAMETER_SET_TABLE) or t in schema.JOIN_TABLES]
    if special:
        cap._assert_tables_exist(special, "a delivery", write_ns=write_ns)
    findings = []
    for t in tables:
        if t in special:
            continue
        kind = "entity" if t.endswith("_entity") else "alias"
        expected = schema.column_names(_etype(t), kind)
        live = cap._live_columns(t, write_ns=write_ns)
        if live is None:
            findings.append(f"{t}: table does not exist")
        elif [c for c in expected if c not in live]:
            findings.append(f"{t}: missing column(s) {[c for c in expected if c not in live]}")
    if findings:
        raise ClearinghouseSchemaPreflightError(
            "ClearinghouseCapability refuses to write a delivery: " + "; ".join(findings)
            + ". No load() has been called."
        )


# -- semantic comparison ------------------------------------------------------


def _method_state(cap: ClearinghouseCapability, methods: Sequence[Mapping[str, Any]]) -> tuple[list[dict[str, Any]], list[str]]:
    """``(missing method rows, already-present names)``; conflict refuses."""
    cols = [c for c in schema.method_column_names() if c not in _CLOCK]
    held = {
        str(r["method_name"]): r
        for r in _committed(cap, schema.METHOD_TABLE, cols, "method_name", [m["method_name"] for m in methods])
    }
    missing, present = [], []
    for m in methods:
        h = held.get(m["method_name"])
        if h is None:
            missing.append(dict(m))
            continue
        differing = sorted(c for c in cols if h.get(c) != m.get(c))
        if differing:
            raise _refuse(
                f"method {m['method_name']!r} is committed but {differing} differ "
                "(a new source snapshot gets a new name)"
            )
        present.append(m["method_name"])
    return missing, present


def _entity_state(cap: ClearinghouseCapability, table: str, rows: Sequence[Mapping[str, Any]]) -> tuple[list[dict[str, Any]], set[str]]:
    held = {
        str(r["entity_hash"]): r
        for r in _committed(cap, table, ["entity_hash", "entity_type", "standardizer_version"], "entity_hash", [r["entity_hash"] for r in rows])
    }
    missing = []
    for r in rows:
        h = held.get(r["entity_hash"])
        if h is None:
            missing.append(dict(r))
        elif (h.get("entity_type"), h.get("standardizer_version")) != (r["entity_type"], r["standardizer_version"]):
            raise _refuse(
                f"{table}: entity {r['entity_hash']} is committed with entity_type/"
                f"standardizer_version {(h.get('entity_type'), h.get('standardizer_version'))} "
                f"but the delivery says {(r['entity_type'], r['standardizer_version'])}"
            )
    return missing, set(held)


def _alias_tuples(table: str, rows: Sequence[Mapping[str, Any]]) -> list[tuple[str, str, str, str, str]]:
    try:
        return ClearinghouseCapability._validate_alias_rows(_etype(table), [_strip(r) for r in rows], force_observation="present")
    except ValueError as exc:
        raise DeliveryRefusedError(str(exc)) from exc


def _link_state(cap: ClearinghouseCapability, table: str, rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Rows not committed; a committed key with different metadata refuses."""
    committed = cap._existing_links(table, rows)
    missing = []
    for r in rows:
        held = committed.get(cl.metadata_conflict_key(r))
        if held is None:
            missing.append(r)
        elif held != r["metadata"]:
            raise _refuse(
                f"{table}: key {cl.metadata_conflict_key(r)} is committed with different metadata"
            )
    return missing


# -- prevalidation -------------------------------------------------------------


def _prevalidate(cap: ClearinghouseCapability, manifest: Mapping[str, Any], tables: Mapping[str, list[dict[str, Any]]], *, write_ns: str) -> dict[str, Any]:
    """Validate the whole delivery against delivery-union-target. Writes nothing."""
    _assert_tables(cap, list(tables), write_ns=write_ns)
    plan: dict[str, Any] = {"methods": [], "registry": [], "entities": {}, "aliases": {}, "links": {}}
    # methods + registry
    method_rows = [_strip(r) for r in tables.get(schema.METHOD_TABLE, [])]
    try:
        methods, registry = cl.validate_method_rows(method_rows)
    except cl.LinkRefusedError as exc:
        raise DeliveryRefusedError(str(exc)) from exc
    delivered_reg = {r["parameter_set_hash"]: r["canonical_json"] for r in tables.get(schema.PARAMETER_SET_TABLE, [])}
    if delivered_reg != {r["parameter_set_hash"]: r["canonical_json"] for r in registry}:
        raise _refuse("the delivered parameter_set rows are not exactly the registry rows its methods derive")
    _method_state(cap, methods)  # conflict check
    plan["methods"], plan["registry"] = methods, registry
    # entities
    entity_hashes: dict[str, set[str]] = {}
    for table, rows in tables.items():
        if not table.endswith("_entity"):
            continue
        etype = _etype(table)
        seen = set()
        for i, r in enumerate(rows):
            if r["entity_type"] != etype:
                raise _refuse(f"{table} row {i}: entity_type {r['entity_type']!r} != {etype!r}")
            try:
                schema.encode_entity_hash(r["entity_hash"])
            except ValueError as exc:
                raise _refuse(f"{table} row {i}: {exc}") from exc
            if r["entity_hash"] != r["entity_hash"].lower():
                raise _refuse(f"{table} row {i}: entity_hash must be lowercase hex")
            if r["standardizer_version"] != manifest["standardizer_version"]:
                raise _refuse(f"{table} row {i}: standardizer_version differs from the manifest's")
            if r["entity_hash"] in seen:
                raise _refuse(f"{table} row {i}: duplicate entity_hash in the delivery")
            seen.add(r["entity_hash"])
        missing, _held = _entity_state(cap, table, rows)
        plan["entities"][table] = missing
        entity_hashes.setdefault(etype, set()).update(seen)
    # union membership of an endpoint: delivery rows or committed rows
    def known(etype: str, values: set[str]) -> set[str]:
        have = set(entity_hashes.get(etype, set()))
        rest = sorted(values - have)
        if rest:
            have.update(str(r["entity_hash"]) for r in _committed(cap, f"{etype}_entity", ["entity_hash"], "entity_hash", rest))
        return have

    # aliases
    claims: dict[tuple[str, str], tuple[str, str]] = {}
    for table, rows in tables.items():
        if not table.endswith("_alias"):
            continue
        etype = _etype(table)
        tuples = _alias_tuples(table, rows)
        have = known(etype, {t[1] for t in tuples})
        for t in tuples:
            if t[1] not in have:
                raise _refuse(f"{table}: alias {t[2]}:{t[3]} names entity {t[1]} that neither the delivery nor the target holds")
            if t[2] in schema.INVERTIBLE_ALIAS_SOURCES:
                other = claims.setdefault((t[2], t[3]), (t[0], t[1]))
                if other != (t[0], t[1]):
                    raise _refuse(f"{table}: alias {t[2]}:{t[3]} is claimed by two entities within the delivery")
        for source in sorted({t[2] for t in tuples if t[2] in schema.INVERTIBLE_ALIAS_SOURCES}):
            ids = sorted({t[3] for t in tuples if t[2] == source})
            for live in cap.aliases(etype, None, alias_sources=[source], alias_ids=ids, current_only=True):
                mine = {(t[1]) for t in tuples if t[2] == source and t[3] == live["alias_id"]}
                if live["entity_hash"] not in mine:
                    raise _refuse(f"{table}: alias {source}:{live['alias_id']} is currently held by committed entity {live['entity_hash']}")
        existing = cap._existing_alias_tuples(table, tuples) if tuples else set()
        plan["aliases"][table] = [t for t in dict.fromkeys(tuples) if t not in existing]
    # links
    delivered_methods = {m["method_name"] for m in methods}
    for table in schema.JOIN_TABLES:
        if table not in tables:
            continue
        try:
            checked = cl.validate_link_rows(table, [_strip(r) for r in tables[table]])
        except cl.LinkRefusedError as exc:
            raise DeliveryRefusedError(str(exc)) from exc
        rows = checked["rows"]
        cited = {r["method_name"] for r in rows}
        unknown = sorted(cited - delivered_methods)
        if unknown:
            unknown = sorted(set(unknown) - cap._held_values(schema.METHOD_TABLE, "method_name", unknown))
        if unknown:
            raise _refuse(f"{table}: cites unknown method(s) {unknown} (neither delivered nor committed)")
        stype, otype = schema.JOIN_TABLE_ENDPOINTS[table]
        for column, etype in (("subject_hash", stype), ("object_hash", otype)):
            values = {r[column] for r in rows}
            lost = sorted(values - known(etype, values))
            if lost:
                raise _refuse(f"{table}: {column} {lost[0]} names no {etype} entity in the delivery or the target ({len(lost)} unresolved)")
        plan["links"][table] = (rows, _link_state(cap, table, rows))
    return plan


# -- ledger ------------------------------------------------------------------


def _execution_id(namespace: str, delivery_id: str) -> str:
    return f"delivery-{delivery_id}-{hashlib.sha256(namespace.encode()).hexdigest()[:8]}"


def _bind(namespace: str, manifest: Mapping[str, Any], digest: str) -> tuple[Path, ci.ExecutionLedger]:
    exec_id = _execution_id(namespace, manifest["delivery_id"])
    state_dir = ci.execution_state_dir(exec_id)
    existing = ci.read_execution(state_dir)
    if existing:
        if existing.get("namespace") != namespace:
            raise DeliveryBindingError(
                f"ledger {exec_id} is bound to namespace {existing.get('namespace')!r}, not {namespace!r}. Nothing has been written."
            )
        if existing.get("manifest_sha256") != digest:
            raise DeliveryBindingError(
                f"delivery {manifest['delivery_id']} was loaded from a different manifest "
                f"({existing.get('manifest_sha256')}); a changed manifest requires a new "
                "delivery identity. Nothing has been written."
            )
    else:
        ci.write_execution(
            state_dir,
            {"execution_id": exec_id, "namespace": namespace, "delivery_id": manifest["delivery_id"], "manifest_sha256": digest},
        )
    return state_dir, ci.ExecutionLedger(state_dir)


def _check_binding_only(namespace: str, manifest: Mapping[str, Any], digest: str) -> None:
    existing = ci.read_execution(ci.execution_state_dir(_execution_id(namespace, manifest["delivery_id"])))
    if existing and existing.get("manifest_sha256") != digest:
        raise DeliveryBindingError(
            f"delivery {manifest['delivery_id']} was loaded from a different manifest; a changed "
            "manifest requires a new delivery identity. Nothing has been written."
        )


# -- the consumer --------------------------------------------------------------


def consume_delivery(
    cap: ClearinghouseCapability,
    root: str | Path,
    *,
    tenant: str = schema.TENANT,
    dataset: str = schema.NAMESPACE,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Validate and load a delivery; resumable and fill-only. IN-POD only.

    Returns ``{"delivery_id", "namespace", "manifest_sha256", "dry_run",
    "batches": [per-batch report]}``. A report has ``table``, ``batch_id``,
    ``rows``, ``missing`` (rows the lake lacked at start), ``written`` and
    ``action`` (``committed``, ``skipped`` for a batch the ledger had
    committed and the lake still verifies, or ``would_write``).
    """
    cap._require_in_pod("consume_delivery")
    root = Path(root)
    manifest, batches, tables = _load(root)  # file-level: no lake touched
    digest = manifest_digest(manifest)
    namespace = cap._assert_write_target(dataset=dataset, tenant=tenant)
    if dry_run:
        _check_binding_only(namespace, manifest, digest)
        plan = _prevalidate(cap, manifest, tables, write_ns=namespace)
        return _report(manifest, namespace, digest, True, [
            {"table": b["table"], "batch_id": b["batch_id"], "rows": b["rows"],
             "missing": _missing_count(plan, b["table"]), "written": 0, "action": "would_write"}
            for b in batches
        ])
    lock = cap._writer_lock(tenant=tenant, dataset=dataset)
    try:
        _check_binding_only(namespace, manifest, digest)
        plan = _prevalidate(cap, manifest, tables, write_ns=namespace)  # EVERYTHING checked before the first write
        _state_dir, ledger = _bind(namespace, manifest, digest)
        records = ledger.records()
        reports = []
        for b in batches:
            reports.append(_apply(cap, b, tables, plan, ledger, records.get(b["batch_id"]), namespace, tenant, dataset))
        return _report(manifest, namespace, digest, False, reports)
    finally:
        lock.release()


def _report(manifest, namespace, digest, dry, batches):
    return {"delivery_id": manifest["delivery_id"], "namespace": namespace, "manifest_sha256": digest, "dry_run": dry, "batches": batches}


def _missing_count(plan: Mapping[str, Any], table: str) -> int:
    if table == schema.METHOD_TABLE:
        return len(_method_missing_names(plan))
    if table == schema.PARAMETER_SET_TABLE:
        return len(plan["registry"])
    if table in schema.JOIN_TABLES:
        return len(plan["links"][table][1])
    if table.endswith("_alias"):
        return len(plan["aliases"][table])
    return len(plan["entities"][table])


def _method_missing_names(plan):
    return [m["method_name"] for m in plan["methods"]]


def _apply(cap, batch, tables, plan, ledger, prior, namespace, tenant, dataset) -> dict[str, Any]:
    table, batch_id = batch["table"], batch["batch_id"]
    base = {"batch_id": batch_id, "table": table, "namespace": namespace, "rows": batch["rows"]}
    was_started = bool(prior and prior.get("state") in (ci.LEDGER_STARTED, ci.LEDGER_FAILED))
    committed_before = bool(prior and prior.get("state") == ci.LEDGER_COMMITTED)
    # the lake, not the ledger, decides what is missing (full key + semantic equality)
    missing = _fresh_missing(cap, table, plan, tables, write_ns=namespace)
    if committed_before and not missing:
        return {**base, "missing": 0, "written": 0, "action": "skipped"}
    ledger.append({**base, "state": ci.LEDGER_STARTED, "expected_missing": len(missing), "resumed": was_started or committed_before})
    try:
        _write(cap, table, plan, tables, tenant, dataset)
        left = _fresh_missing(cap, table, plan, tables, write_ns=namespace)
        if left:
            raise cl.LinkRefusedError(f"{table}: {len(left)} row(s) still missing after the write")
    except Exception as exc:
        ledger.append({**base, "state": ci.LEDGER_FAILED, "error": f"{type(exc).__name__}: {exc}"})
        raise
    ledger.append({**base, "state": ci.LEDGER_COMMITTED, "missing": len(missing), "rows_ingested": len(missing), "reconciled": was_started})
    return {**base, "missing": len(missing), "written": len(missing), "action": "committed", "reconciled": was_started}


def _fresh_missing(cap, table, plan, tables, *, write_ns: str) -> list[Any]:
    """Re-read the lake and return this batch's rows it does not yet hold."""
    if table == schema.PARAMETER_SET_TABLE:
        want = [r["parameter_set_hash"] for r in plan["registry"]]
        return sorted(set(want) - cap._registered_parameter_set_hashes(want, write_ns=write_ns))
    if table == schema.METHOD_TABLE:
        return _method_state(cap, plan["methods"])[0]
    if table in schema.JOIN_TABLES:
        return _link_state(cap, table, plan["links"][table][0])
    if table.endswith("_alias"):
        tuples = _alias_tuples(table, tables[table])
        existing = cap._existing_alias_tuples(table, tuples) if tuples else set()
        return [t for t in dict.fromkeys(tuples) if t not in existing]
    return _entity_state(cap, table, tables[table])[0]


def _write(cap, table, plan, tables, tenant, dataset) -> None:
    if table == schema.PARAMETER_SET_TABLE:
        write_ns = cap._assert_write_target(dataset=dataset, tenant=tenant)
        stamp = {r["parameter_set_hash"]: r for r in tables[table]}
        cap._write_parameter_set_registry(
            [dict(stamp[r["parameter_set_hash"]]) for r in plan["registry"]], tenant=tenant, dataset=dataset, write_ns=write_ns
        )
    elif table == schema.METHOD_TABLE:
        cap._register_methods(plan["methods"], tenant=tenant, dataset=dataset)
    elif table in schema.JOIN_TABLES:
        cap._register_links(table, plan["links"][table][0], methods=None, tenant=tenant, dataset=dataset)
    elif table.endswith("_alias"):
        cap.register_aliases(_etype(table), [_strip(r) for r in tables[table]], tenant=tenant, dataset=dataset)
    else:
        missing = _entity_state(cap, table, tables[table])[0]
        if missing:
            cap.register(_etype(table), missing, kind="entity", tenant=tenant, dataset=dataset)
