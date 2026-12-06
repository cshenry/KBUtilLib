"""Adapter: ``kbaseincubator.genome_clearhouse.skani_distances`` -> ``genome_x_genome``.

SOURCE SHAPE (recorded live 2026-11-28, ``tests/berdl/fixtures/skani_distances_live.json``):
columns ``genome_id, source_catalog, kbdl_object_id, db_name, db_object_id,
n_hits, top_hit, top_ani, distances, run_at``. ``kbdl_object_id`` names the
CATALOG object, not the genome, so it is never used to identify a genome.
``distances`` is a serialized JSON string in one of three shapes:

* flat ``{"<hit name>": <distance>}`` (distance = 1 - ANI/100),
* nested ``{"<db ref>": {"genome_id": "<hit name>", "distance": d, "database": ref}}``
  (``n_hits`` is 0 on such rows, so ``n_hits`` is not trusted),
* ``"{}"``.

The table records NO alignment fractions. The ``genome_x_genome`` contract
makes ``af_query``/``af_reference`` optional (both or neither), so the adapter
never invents them: it takes them from a hit object that carries
``af_query``/``af_reference`` or from the caller's ``alignment_fractions``
callable; when neither supplies them it still EMITS the row, without the
fraction keys, and counts it (``rows_without_alignment_fraction``).

Endpoints resolve ONLY through versioned aliases (``resolver.resolve``, the
latest-observation semantics) and only unambiguously, and must exist in
``genome_entity`` (``resolver.known``). Counts are reported for every
unresolved, ambiguous, absent-entity and self-hit case.
"""

from __future__ import annotations

import hashlib
import json
import re
from decimal import Decimal
from typing import Any, Callable, Mapping, Sequence

from ...identity import parameter_set_hash
from . import clearinghouse_links as cl
from .clearinghouse_capability import AliasAmbiguousError

__all__ = ["SKANI_TABLE", "adapt_skani_rows", "parse_distances", "candidate_alias"]

SKANI_TABLE = "kbaseincubator.genome_clearhouse.skani_distances"
_NCBI = re.compile(r"^(GC[AF]_[0-9]+\.[0-9]+)(?:_genomic)?(?:\.fna)?$")
_BVBRC = re.compile(r"^[0-9]+\.[0-9]+$")
_LABEL = re.compile(r"[^a-z0-9._-]+")


def parse_distances(text: Any) -> list[dict[str, Any]]:
    """The hits of one ``distances`` string as ``{hit, distance, raw}`` dicts."""
    if text is None or text == "":
        return []
    data = json.loads(text) if isinstance(text, str) else text
    if not isinstance(data, dict):
        raise ValueError(f"distances must be a JSON object, got {type(data).__name__}")
    hits = []
    for key, value in data.items():
        if isinstance(value, Mapping):
            hits.append({"hit": value.get("genome_id"), "distance": value.get("distance"), "raw": value})
        else:
            hits.append({"hit": key, "distance": value, "raw": None})
    return hits


def candidate_alias(name: str, *, source_catalog: str | None = None) -> tuple[str, str] | None:
    """``(alias_source, alias_id)`` a name can be looked up by, else ``None``."""
    m = _NCBI.match(name or "")
    if m:
        return "ncbi_assembly", m.group(1)
    if source_catalog == "BVBRC" and _BVBRC.match(name or ""):
        return "bvbrc_genome", name
    return None


def _dec(value: Any) -> Decimal:
    return Decimal(repr(value)) if isinstance(value, float) else Decimal(str(value))


def _fmt(d: Decimal) -> str:
    text = format(d.normalize(), "f")
    return text


def _ani(distance: Any) -> str:
    d = _dec(distance).quantize(Decimal("0.000001"))
    return _fmt((Decimal(1) - d) * 100)


def _label(db_name: str) -> str:
    return _LABEL.sub("-", db_name.lower()).strip("-.") or "unknown"


def adapt_skani_rows(
    rows: Sequence[Mapping[str, Any]],
    resolver: Any,
    *,
    run_metadata: Mapping[str, Any] | None = None,
    alignment_fractions: Callable[[str, str, Mapping[str, Any]], tuple[str, str] | None] | None = None,
) -> dict[str, Any]:
    """Turn source rows into ``genome_x_genome`` link rows plus their methods.

    ``resolver`` needs ``resolve(alias_source, alias_id, entity_type="genome")``
    and ``known("genome", hashes)`` (a :class:`ClearinghouseCapability`).
    ``run_metadata`` may carry ``skani_version``, ``run_id``, ``snapshot_id``
    and ``parameters`` (a mapping); otherwise the version is ``'unknown'``,
    the run id is the row's ``run_at``, parameters are
    ``{"parameter_status": "unknown"}`` and the source is pinned by the sha256
    of the input rows. ``alignment_fractions(query_id, hit_id, row)`` returns
    ``(af_query, af_reference)`` as decimal strings, relative to the QUERY and
    the HIT, or ``None``.

    Returns ``{"table", "rows", "methods", "counts"}``; ``rows`` pass
    :func:`clearinghouse_links.validate_link_rows`.
    """
    meta = dict(run_metadata or {})
    version = str(meta.get("skani_version") or "unknown")
    params = meta.get("parameters") or {"parameter_status": "unknown"}
    pinned = str(meta.get("snapshot_id") or hashlib.sha256(
        json.dumps(list(rows), sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest())
    counts = {k: 0 for k in (
        "source_rows", "hits", "emitted_observations", "unresolved_query", "unresolved_hit",
        "ambiguous", "entity_missing", "self_hits", "rows_without_alignment_fraction",
        "empty_rows", "collapsed_reciprocal")}
    cache: dict[tuple[str, str], str | None] = {}

    def resolve(name: str, catalog: str | None) -> str | None | bool:
        cand = candidate_alias(name, source_catalog=catalog)
        if cand is None:
            return None
        if cand in cache:
            return cache[cand]
        try:
            h = resolver.resolve(cand[0], cand[1], entity_type="genome")
        except AliasAmbiguousError:
            cache[cand] = False  # type: ignore[assignment]
            return False
        if h is not None and h not in set(resolver.known("genome", [h])):
            cache[cand] = "absent"  # type: ignore[assignment]
            return "absent"
        cache[cand] = h
        return h

    obs: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    used_methods: dict[str, dict[str, Any]] = {}
    for row in rows:
        counts["source_rows"] += 1
        hits = parse_distances(row.get("distances"))
        if not hits:
            counts["empty_rows"] += 1
            continue
        method = f"skani@{version}/{_label(str(row['db_name']))}"
        for hit in hits:
            counts["hits"] += 1
            q = resolve(str(row["genome_id"]), row.get("source_catalog"))
            h = resolve(str(hit["hit"]), row.get("source_catalog")) if hit["hit"] else None
            bad = False
            for who, val, key in (("query", q, "unresolved_query"), ("hit", h, "unresolved_hit")):
                if val is None:
                    counts[key] += 1
                    bad = True
                elif val is False:
                    counts["ambiguous"] += 1
                    bad = True
                elif val == "absent":
                    counts["entity_missing"] += 1
                    bad = True
            if bad:
                continue
            if q == h:
                counts["self_hits"] += 1
                continue
            if isinstance(hit["raw"], Mapping) and "af_query" in hit["raw"] and "af_reference" in hit["raw"]:
                af = (str(hit["raw"]["af_query"]), str(hit["raw"]["af_reference"]))
            elif alignment_fractions is not None:
                af = alignment_fractions(str(row["genome_id"]), str(hit["hit"]), row)
            else:
                af = None
            swapped = q > h
            subject, obj = (h, q) if swapped else (q, h)
            measure = {"ani": _ani(hit["distance"])}
            if af is None:
                counts["rows_without_alignment_fraction"] += 1
            else:
                af_q, af_r = (af[1], af[0]) if swapped else af  # fractions follow the endpoints
                measure.update({"af_query": af_q, "af_reference": af_r})
            run_id = str(meta.get("run_id") or row.get("run_at"))
            obs_id = f"{row['genome_id']}>{hit['hit']}"
            obs.setdefault((method, subject, obj), []).append({
                "measure": measure, "orientation": "reversed" if swapped else "forward",
                "link_key": f"{run_id}:{obs_id}", "obs_id": obs_id})
            used_methods.setdefault(method, {
                "method_name": method, "algorithm": "skani", "algorithm_version": version,
                "parameters_json": cl.canonical_metadata(params),
                "parameter_set_hash": parameter_set_hash(params),
                "source_dataset": pinned,
                "description": f"skani ANI against {row['db_name']} ({SKANI_TABLE}).",
            })
    out_rows: list[dict[str, Any]] = []
    for (method, subject, obj), items in sorted(obs.items()):
        items.sort(key=lambda o: o["link_key"])
        distinct = {json.dumps(o["measure"], sort_keys=True) for o in items}
        picked = [items[0]] if len(distinct) == 1 else items
        counts["collapsed_reciprocal"] += len(items) - len(picked)
        for o in picked:
            out_rows.append({
                "subject_hash": subject, "object_hash": obj, "relation": "ani", "method_name": method,
                "link_key": "" if len(distinct) == 1 else o["link_key"],
                "metadata": cl.canonical_metadata({**o["measure"], "original_orientation": o["orientation"]}),
            })
    counts["emitted_observations"] = len(out_rows)
    methods, _reg = cl.validate_method_rows(list(used_methods.values()))
    checked = cl.validate_link_rows("genome_x_genome", out_rows)
    counts["self_hits"] += checked["skipped_self_pairs"]
    return {"table": "genome_x_genome", "rows": checked["rows"], "methods": methods, "counts": counts}
