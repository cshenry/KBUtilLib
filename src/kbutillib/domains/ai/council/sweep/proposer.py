"""Run one proposer seat over a set of items, recording everything.

This is the engine both phases of the sweep share.  It deliberately does NOT
go through the council's queue/worker path, and that is a considered choice
rather than a shortcut:

* The queue validator refuses a config whose queue spans two accounts, which
  is how a new profile takes down every existing council (measured by session
  92eb129d on 2026-12-07: adding a Gemini profile broke ``argo-chair``).  An
  inline runner has no queues to validate.
* A scoped ``run --job`` claims only ``free_capacity * batch_size`` rows, so a
  handful of claimable out-of-scope rows sorting ahead can starve it forever
  while the run exits 0 at "queued 0.0%".  An inline runner claims nothing.
* The smoke's whole purpose is to find out which models are usable at all.  A
  model that fails here must produce a DIAGNOSIS, not a parked job.

What it records per call is what Phase 1 is for: schema compliance, context
fit, refusals, timeouts, tokens and latency.  Spend is computed from ACTUAL
token usage and checked against a hard ceiling BEFORE each call, so a run
stops rather than discovers afterwards that it went over.
"""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from ..types import CouncilTask, MenuEntry as CouncilMenuEntry
from .ids import normalise_set
from .menus import ItemMenu

#: Blended $/Mtok fitted from seven November runs (DESIGN section 0).  Blended
#: because ARGO's own billing was fitted that way; input and output are not
#: separable from the figures we have.  A model absent here is treated as FREE,
#: which is correct for ALCF and codex and must never be assumed for Anthropic
#: -- :func:`run_seat` refuses an unpriced ARGO seat rather than billing it 0.
BLENDED_USD_PER_MTOK = {
    # MEASURED: fitted exactly from seven November runs (DESIGN section 0).
    "claudesonnet5": 4.24,
    "claudeopus5": 8.42,
    # NOT MEASURED. Priced at the nearest measured model of the same tier, and
    # deliberately on the HIGH side: these feed a pre-flight ceiling check, so
    # an underestimate silently permits an overspend while an overestimate only
    # stops the run early. opus-4.5 takes opus-5's price; haiku takes SONNET's
    # (haiku is cheaper than sonnet in every published tier, so this is an
    # upper bound, not a guess at the true figure).
    "claudeopus45": 8.42,
    "claudehaiku45": 4.24,
    "claudehaiku55": 4.24,
}

#: Endpoint kinds whose calls cost real money in this study.
BILLED_KINDS = ("argo", "anthropic")


@dataclass
class CallRecord:
    """One proposer call, as measured."""

    item_id: str
    query_type: str
    seat: str
    model: str
    endpoint: str
    ok: bool
    status: str
    selected: Tuple[str, ...] = ()
    ranked: Tuple[str, ...] = ()
    prompt_chars: int = 0
    tokens_in: Optional[int] = None
    tokens_out: Optional[int] = None
    tokens_total: Optional[int] = None
    elapsed_s: float = 0.0
    finish_reason: Optional[str] = None
    truncated: bool = False
    schema_enforced: Optional[bool] = None
    schema_ok: bool = False
    declined: bool = False
    off_menu: Tuple[str, ...] = ()
    usd: float = 0.0
    error: Optional[str] = None
    #: The provider's parsed answer, VERBATIM.  Kept because a critic/meta
    #: replay must reconstruct the proposer's ballot -- picks with their
    #: confidence and rationale -- and the selected-id set alone cannot: a
    #: reviewer shown only ids sees a different question than the one the live
    #: council's reviewer saw.
    parsed: Optional[Dict[str, Any]] = None

    def as_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        for k in ("selected", "ranked", "off_menu"):
            d[k] = list(d[k])
        return d


class SpendCeiling(RuntimeError):
    """Raised when the next call would cross the run's spend ceiling."""


@dataclass
class Spend:
    """Running spend, checked before every billed call."""

    ceiling_usd: float
    spent_usd: float = 0.0
    calls: int = 0
    #: Worst-case cost of one call, used for the pre-flight check.  Sized from
    #: the measured November maximum (reaction items, ~11k tokens/call) rather
    #: than a typical call: a ceiling that can be crossed by one unusually
    #: large item is not a ceiling.
    worst_case_tokens: int = 12000

    def would_exceed(self, usd_per_mtok: float) -> bool:
        projected = self.worst_case_tokens / 1e6 * usd_per_mtok
        return (self.spent_usd + projected) > self.ceiling_usd

    def add(self, tokens_total: Optional[int], usd_per_mtok: float) -> float:
        usd = ((tokens_total or 0) / 1e6) * usd_per_mtok
        self.spent_usd += usd
        self.calls += 1
        return usd


#: Token-count key names differ by provider and the difference is silent: an
#: OpenAI-compatible endpoint (which is what ALCF is) reports
#: ``prompt_tokens``/``completion_tokens``, Anthropic reports
#: ``input_tokens``/``output_tokens``.  Reading only one convention reports
#: ``None`` tokens for every call on the other -- measured against ALCF
#: gpt-oss-120b on 2026-12-07, which returned 2,614/321 under the names this
#: code was not reading.  A spend check fed by that silence bills nothing.
_IN_KEYS = ("input_tokens", "prompt_tokens", "promptTokens")
_OUT_KEYS = ("output_tokens", "completion_tokens", "completionTokens")
_TOTAL_KEYS = ("total_tokens", "totalTokens")


def _first(usage, keys):
    for k in keys:
        v = usage.get(k)
        if v is not None:
            try:
                return int(v)
            except (TypeError, ValueError):
                continue
    return None


def _usage_tokens(usage):
    """``(in, out, total)`` from any provider's usage dict."""
    usage = dict(usage or {})
    tin = _first(usage, _IN_KEYS)
    tout = _first(usage, _OUT_KEYS)
    ttot = _first(usage, _TOTAL_KEYS)
    if ttot is None and (tin is not None or tout is not None):
        ttot = (tin or 0) + (tout or 0)
    return tin, tout, ttot


def _council_menu(menu: ItemMenu, k: Optional[int]) -> List[CouncilMenuEntry]:
    rows = menu.entries if k is None else menu.entries[:k]
    return [
        CouncilMenuEntry(
            id=e.id,
            label=e.label,
            description=e.description,
            rank=e.rank,
            score=e.score,
            metadata=dict(e.metadata),
        )
        for e in rows
    ]


def build_task(spec: Any, menu: ItemMenu, *, k: Optional[int] = None) -> CouncilTask:
    """A :class:`CouncilTask` for one item, with the menu cut to *k*.

    The evidence keys a spec wants differ by query type (``ec_map`` uses
    ``description``/``source``; ``reaction_pickup`` adds ``ec`` and
    ``gene_id``), so every key the spec declares is supplied and the rest are
    left absent rather than filled with a plausible blank.
    """
    fields = set(getattr(spec, "evidence_fields", ()) or ())
    fields.add(getattr(spec, "entity_field", "description") or "description")
    evidence: Dict[str, Any] = {}
    for f in fields:
        if f in ("description", "text"):
            evidence[f] = menu.query_string
        elif f == "source":
            evidence[f] = "RAST role (EC/TC stripped)"
        elif f == "gene_id":
            evidence[f] = menu.item_id
        elif f == "ec":
            # The pilots are EC-stripped on purpose; an empty string is the
            # honest value and is what the EC-leak arm varies.
            evidence[f] = ""
        else:
            evidence[f] = ""
    return CouncilTask(item_id=menu.item_id, evidence=evidence, menu=_council_menu(menu, k))


def extract_ids(spec: Any, parsed: Mapping[str, Any], query_type: str) -> Tuple[Tuple[str, ...], bool]:
    """``(ids_in_order, schema_shaped_ok)`` from a parsed proposer answer.

    Uses the spec's own ``postprocess``/``id_field`` so a change to a query
    spec cannot silently stop being read.  Order is preserved because the
    ranked-output arm needs it, and a single-answer arm simply has length 1.
    """
    if not isinstance(parsed, Mapping):
        return (), False
    try:
        generic = spec.postprocess("proposer", parsed)
    except Exception:
        generic = dict(parsed)
    id_field = getattr(spec, "id_field", "id") or "id"
    out: List[str] = []
    picked = generic.get("picked")
    if picked is None:
        picked = parsed.get("picked")
    if isinstance(picked, list):
        for row in picked:
            if isinstance(row, Mapping):
                v = row.get(id_field) or row.get("id")
                if v:
                    out.append(str(v))
            elif isinstance(row, str):
                out.append(row)
    ids = normalise_set(out, query_type)
    # Preserve order while deduping on the normalised form.
    seen = set()
    ordered: List[str] = []
    for raw in out:
        n = normalise_set([raw], query_type)
        for v in n:
            if v not in seen:
                seen.add(v)
                ordered.append(v)
    return tuple(ordered), bool(ids) or "picked" in (generic or parsed)


async def run_seat(
    *,
    spec: Any,
    seat_name: str,
    model: str,
    endpoint_name: str,
    endpoint: Mapping[str, Any],
    api_type: str,
    menus: Sequence[ItemMenu],
    query_type: str,
    k: Optional[int] = 25,
    max_output_tokens: int = 1500,
    timeout_s: float = 180.0,
    concurrency: int = 4,
    spend: Optional[Spend] = None,
    temperature: Optional[float] = 0.0,
) -> Tuple[List[CallRecord], Dict[str, Any]]:
    """Run *model* as proposer over *menus*, returning records and a summary."""
    from ...llm import LLMRequest, acomplete

    billed = api_type in BILLED_KINDS
    price = BLENDED_USD_PER_MTOK.get(model)
    if billed and price is None:
        raise ValueError(
            f"seat {seat_name!r} is on a billed endpoint ({api_type}) but model "
            f"{model!r} has no entry in BLENDED_USD_PER_MTOK. Refusing to run "
            "it: an unpriced billed seat would be recorded as costing $0 and "
            "the budget check would be a lie."
        )
    price = price or 0.0
    schema = spec.answer_schema("proposer")
    sem = asyncio.Semaphore(max(1, concurrency))
    records: List[CallRecord] = []
    stopped: Optional[str] = None

    async def one(menu: ItemMenu) -> Optional[CallRecord]:
        nonlocal stopped
        if stopped:
            return None
        task = build_task(spec, menu, k=k)
        try:
            system, user = spec.render("proposer", task, {})
        except Exception as exc:
            return CallRecord(
                item_id=menu.item_id, query_type=query_type, seat=seat_name,
                model=model, endpoint=endpoint_name, ok=False,
                status="render_error", error=f"{type(exc).__name__}: {exc}"[:300],
            )
        if billed and spend is not None and spend.would_exceed(price):
            stopped = (
                f"spend ceiling ${spend.ceiling_usd:.2f} would be crossed "
                f"(spent ${spend.spent_usd:.4f})"
            )
            return None
        async with sem:
            if stopped:
                return None
            req = LLMRequest(
                model=model, system=system, user=user, json_schema=schema,
                max_output_tokens=max_output_tokens, temperature=temperature,
                timeout_s=timeout_s, trace_id=f"smoke:{seat_name}:{query_type}:{menu.item_id}",
            )
            t0 = time.time()
            try:
                res = await acomplete(req, api_type=api_type, endpoint=dict(endpoint))
            except Exception as exc:
                return CallRecord(
                    item_id=menu.item_id, query_type=query_type, seat=seat_name,
                    model=model, endpoint=endpoint_name, ok=False, status="exception",
                    prompt_chars=len(system) + len(user),
                    elapsed_s=round(time.time() - t0, 3),
                    error=f"{type(exc).__name__}: {exc}"[:300],
                )
        tin, tout, ttot = _usage_tokens(res.usage)
        usd = 0.0
        if billed and spend is not None:
            usd = spend.add(ttot, price)
        ids, shaped = extract_ids(spec, res.parsed or {}, query_type)
        menu_ids = frozenset(menu.ids(k))
        off = tuple(i for i in ids if menu_ids and i not in menu_ids)
        return CallRecord(
            item_id=menu.item_id, query_type=query_type, seat=seat_name, model=model,
            endpoint=endpoint_name, ok=bool(res.ok),
            status="ok" if res.ok else (res.error.kind if res.error else "not_ok"),
            selected=ids, ranked=ids, prompt_chars=len(system) + len(user),
            tokens_in=tin, tokens_out=tout, tokens_total=ttot,
            elapsed_s=round(res.elapsed_s or (time.time() - t0), 3),
            finish_reason=res.finish_reason, truncated=bool(res.truncated),
            schema_enforced=res.schema_enforced, schema_ok=bool(res.ok and shaped),
            declined=bool(res.ok and not ids), off_menu=off, usd=round(usd, 6),
            parsed=(dict(res.parsed) if isinstance(res.parsed, Mapping) else None),
            error=(f"{res.error.kind}: {res.error.message}"[:300] if res.error else None),
        )

    results = await asyncio.gather(*(one(m) for m in menus))
    records = [r for r in results if r is not None]
    n = len(records)
    oks = [r for r in records if r.ok]
    summary = {
        "seat": seat_name, "model": model, "endpoint": endpoint_name,
        "api_type": api_type, "query_type": query_type, "k": k,
        "n_requested": len(menus), "n_run": n,
        "n_ok": len(oks),
        "n_schema_ok": sum(1 for r in records if r.schema_ok),
        "n_declined": sum(1 for r in oks if r.declined),
        "n_truncated": sum(1 for r in records if r.truncated),
        "n_off_menu_calls": sum(1 for r in records if r.off_menu),
        "errors": sorted({r.status for r in records if not r.ok}),
        "schema_compliance": (sum(1 for r in records if r.schema_ok) / n) if n else None,
        "median_prompt_chars": (
            sorted(r.prompt_chars for r in records)[n // 2] if n else None
        ),
        "median_tokens_total": (
            sorted(r.tokens_total or 0 for r in records)[n // 2] if n else None
        ),
        "median_latency_s": (sorted(r.elapsed_s for r in records)[n // 2] if n else None),
        "usd": round(sum(r.usd for r in records), 6),
        "stopped": stopped,
    }
    return records, summary
