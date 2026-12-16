"""Critic and meta replay: re-run reviewers on FROZEN proposer ballots.

The sweep compares candidate critics and metas against each other.  Running a
fresh council per candidate would confound the reviewer with the proposers'
sampling noise, so the design's replay pass holds the proposer ballots fixed
and varies only the reviewer.

BYTE-IDENTICAL INPUTS, GUARANTEED BY CONSTRUCTION RATHER THAN BY COMPARISON.

The requirement is that every reviewer sees exactly the same prompt.  The
tempting implementation re-renders the prompt for each reviewer and then checks
the renders agree -- but that only detects a divergence after paying for it,
and it cannot detect one that is identical on the items you checked.  So this
module renders ONCE per item, hashes the rendered pair, and hands the SAME two
strings to every reviewer.  :attr:`ReplayItem.prompt_sha256` travels into every
record, so a later reader can prove which exact prompt produced a verdict, and
:func:`assert_shared_inputs` refuses a result set whose records disagree.

A corollary worth stating: a reviewer's own model name must NOT appear in its
prompt, or the inputs stop being identical by definition.  The design's R5
configuration (names hidden vs shown) is therefore a property of the BALLOTS
being replayed, not of the reviewer seat, and :func:`build_ballots` takes
``hide_seat_names`` for exactly that arm.

WHY BALLOTS COME FROM ``CallRecord.parsed`` AND NOT FROM THE SELECTED IDS.

A reviewer is shown each proposer's picks WITH their confidence and stated
reason.  Reconstructing a ballot from the id set alone would show the reviewer
a strictly easier question than the live council's reviewer saw, and the replay
would then predict a live run it does not actually model.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .ids import normalise_set
from .menus import ItemMenu
from .proposer import CallRecord, Spend, build_task, _usage_tokens

#: Placeholder used when seat identities are hidden (design arm R5).
BLIND_SEAT = "proposer_{}"


def build_ballots(
    spec: Any,
    records: Sequence[CallRecord],
    *,
    hide_seat_names: bool = False,
) -> List[Dict[str, Any]]:
    """Reconstruct the reviewer-visible ballots for ONE item.

    *records* are the proposer calls for that item, one per seat, in a stable
    order.  Ordering is by seat name so the rendered prompt is deterministic:
    dict/iteration order would otherwise make the prompt hash depend on which
    seat happened to answer first.
    """
    out: List[Dict[str, Any]] = []
    for n, rec in enumerate(sorted(records, key=lambda r: r.seat), start=1):
        parsed = rec.parsed or {}
        try:
            generic = spec.postprocess("proposer", parsed) if parsed else {}
        except Exception:
            generic = dict(parsed)
        picks = []
        for pick in (generic.get("picked") or parsed.get("picked") or ()):
            if not isinstance(pick, Mapping):
                continue
            pid = pick.get(getattr(spec, "id_field", "id")) or pick.get("id") or ""
            if not pid:
                continue
            picks.append(
                {
                    "id": str(pid),
                    "confidence": pick.get("confidence", "?"),
                    "why": pick.get("why", "") or "",
                }
            )
        out.append(
            {
                "seat": BLIND_SEAT.format(n) if hide_seat_names else rec.seat,
                "status": "ok" if rec.ok else (rec.status or "error"),
                "picks": picks,
                "error": None if rec.ok else {"kind": rec.status, "message": rec.error or ""},
            }
        )
    return out


def votes_from_ballots(ballots: Sequence[Mapping[str, Any]]) -> Dict[str, int]:
    """``{id: how many seats picked it}``, counting each seat at most once."""
    counter: Counter = Counter()
    for b in ballots:
        if b.get("status") != "ok":
            continue
        for pid in {str(p.get("id")) for p in (b.get("picks") or ()) if p.get("id")}:
            counter[pid] += 1
    return dict(counter)


def majority_vote(
    ballots: Sequence[Mapping[str, Any]], *, threshold: Optional[int] = None
) -> Tuple[str, ...]:
    """The no-LLM aggregation baseline (design arm F5).

    Default threshold is a strict majority of the seats that answered, which is
    the honest reading of "majority": with three proposers one agreeing seat is
    not a majority.  This is free and the meta seat has to beat it.
    """
    answered = [b for b in ballots if b.get("status") == "ok"]
    if not answered:
        return ()
    need = threshold if threshold is not None else (len(answered) // 2) + 1
    votes = votes_from_ballots(answered)
    return tuple(sorted(pid for pid, n in votes.items() if n >= need))


def prompt_digest(system: str, user: str) -> str:
    """sha256 over the exact rendered pair, with an explicit separator.

    The separator matters: without it, moving text from the end of the system
    prompt to the start of the user prompt would not change the digest, and
    those are different prompts.
    """
    h = hashlib.sha256()
    h.update(system.encode("utf8"))
    h.update(b"\x00--kbu-prompt-boundary--\x00")
    h.update(user.encode("utf8"))
    return h.hexdigest()


@dataclass(frozen=True)
class ReplayItem:
    """One item's frozen reviewer input: rendered once, reused by every seat."""

    item_id: str
    query_type: str
    role: str
    system: str
    user: str
    prompt_sha256: str
    ballots: Tuple[Mapping[str, Any], ...]
    votes: Mapping[str, int]
    menu_k: Optional[int]

    def identity(self) -> Dict[str, Any]:
        return {
            "item_id": self.item_id,
            "query_type": self.query_type,
            "role": self.role,
            "prompt_sha256": self.prompt_sha256,
            "n_ballots": len(self.ballots),
            "n_voted_ids": len(self.votes),
            "menu_k": self.menu_k,
        }


def freeze_inputs(
    spec: Any,
    role: str,
    menus: Mapping[str, ItemMenu],
    proposer_records: Mapping[str, Sequence[CallRecord]],
    *,
    query_type: str,
    k: Optional[int] = 25,
    hide_seat_names: bool = False,
    critic_payloads: Optional[Mapping[str, Any]] = None,
) -> List[ReplayItem]:
    """Render each item's reviewer prompt ONCE.

    *proposer_records* is ``{item_id: [CallRecord, ...]}``.  *critic_payloads*
    is required for ``role="meta"`` when the spec's meta prompt shows the
    critic's output -- the design's F4 arm (meta sees ballots only vs ballots
    plus critic) is expressed by passing it or omitting it.
    """
    if role not in ("critic", "meta"):
        raise ValueError(f"replay covers critic and meta, not {role!r}")
    out: List[ReplayItem] = []
    for item_id in sorted(proposer_records):
        menu = menus.get(item_id)
        if menu is None:
            continue
        ballots = build_ballots(spec, proposer_records[item_id], hide_seat_names=hide_seat_names)
        votes = votes_from_ballots(ballots)
        context: Dict[str, Any] = {"votes": votes, "ballots": ballots}
        if role == "meta" and critic_payloads is not None:
            context["critic"] = critic_payloads.get(item_id)
        task = build_task(spec, menu, k=k)
        system, user = spec.render(role, task, context)
        out.append(
            ReplayItem(
                item_id=item_id, query_type=query_type, role=role,
                system=system, user=user, prompt_sha256=prompt_digest(system, user),
                ballots=tuple(ballots), votes=votes, menu_k=k,
            )
        )
    return out


@dataclass
class ReplayRecord:
    """One reviewer call on one frozen input."""

    item_id: str
    query_type: str
    role: str
    seat: str
    model: str
    prompt_sha256: str
    ok: bool
    status: str
    selected: Tuple[str, ...] = ()
    tokens_in: Optional[int] = None
    tokens_out: Optional[int] = None
    tokens_total: Optional[int] = None
    elapsed_s: float = 0.0
    usd: float = 0.0
    parsed: Optional[Dict[str, Any]] = None
    error: Optional[str] = None

    def as_dict(self) -> Dict[str, Any]:
        d = dict(self.__dict__)
        d["selected"] = list(self.selected)
        return d


def assert_shared_inputs(records: Sequence[ReplayRecord]) -> Dict[str, Any]:
    """Refuse a result set whose reviewers did not see identical prompts.

    Grouped by item: two reviewers must agree on an item's prompt digest.  This
    is a belt-and-braces check on top of render-once -- it catches a caller who
    assembled records from two different freeze passes, which is precisely how
    a replay comparison silently stops being paired.
    """
    by_item: Dict[Tuple[str, str, str], set] = {}
    for r in records:
        by_item.setdefault((r.query_type, r.role, r.item_id), set()).add(r.prompt_sha256)
    bad = {"/".join(k): sorted(v) for k, v in by_item.items() if len(v) > 1}
    if bad:
        raise RuntimeError(
            "replay reviewers did not see byte-identical inputs on "
            f"{len(bad)} item(s); first: {sorted(bad)[:3]}. A replay comparison "
            "is only valid when every reviewer saw the same prompt."
        )
    return {"items": len(by_item), "digests": len({d for v in by_item.values() for d in v})}


async def replay_seat(
    *,
    spec: Any,
    role: str,
    seat_name: str,
    model: str,
    api_type: str,
    endpoint: Mapping[str, Any],
    items: Sequence[ReplayItem],
    max_output_tokens: int = 1500,
    timeout_s: float = 240.0,
    concurrency: int = 4,
    spend: Optional[Spend] = None,
    temperature: Optional[float] = 0.0,
) -> Tuple[List[ReplayRecord], Dict[str, Any]]:
    """Run one reviewer seat over the frozen inputs."""
    from ...llm import LLMRequest, acomplete

    from .proposer import BILLED_KINDS, BLENDED_USD_PER_MTOK, extract_ids

    billed = api_type in BILLED_KINDS
    price = BLENDED_USD_PER_MTOK.get(model)
    if billed and price is None:
        raise ValueError(
            f"reviewer seat {seat_name!r} is billed ({api_type}) but {model!r} "
            "has no price entry; refusing to record it as free"
        )
    price = price or 0.0
    schema = spec.answer_schema(role)
    sem = asyncio.Semaphore(max(1, concurrency))
    stopped: Optional[str] = None

    async def one(it: ReplayItem) -> Optional[ReplayRecord]:
        nonlocal stopped
        if stopped:
            return None
        if billed and spend is not None and spend.would_exceed(price):
            stopped = f"spend ceiling ${spend.ceiling_usd:.2f} would be crossed"
            return None
        async with sem:
            if stopped:
                return None
            req = LLMRequest(
                model=model, system=it.system, user=it.user, json_schema=schema,
                max_output_tokens=max_output_tokens, temperature=temperature,
                timeout_s=timeout_s,
                trace_id=f"replay:{role}:{seat_name}:{it.item_id}",
            )
            t0 = time.time()
            try:
                res = await acomplete(req, api_type=api_type, endpoint=dict(endpoint))
            except Exception as exc:
                return ReplayRecord(
                    item_id=it.item_id, query_type=it.query_type, role=role,
                    seat=seat_name, model=model, prompt_sha256=it.prompt_sha256,
                    ok=False, status="exception", elapsed_s=round(time.time() - t0, 3),
                    error=f"{type(exc).__name__}: {exc}"[:300],
                )
        tin, tout, ttot = _usage_tokens(res.usage)
        usd = spend.add(ttot, price) if (billed and spend is not None) else 0.0
        ids, _ = extract_ids(spec, res.parsed or {}, it.query_type)
        return ReplayRecord(
            item_id=it.item_id, query_type=it.query_type, role=role, seat=seat_name,
            model=model, prompt_sha256=it.prompt_sha256, ok=bool(res.ok),
            status="ok" if res.ok else (res.error.kind if res.error else "not_ok"),
            selected=ids, tokens_in=tin, tokens_out=tout, tokens_total=ttot,
            elapsed_s=round(res.elapsed_s or 0.0, 3), usd=round(usd, 6),
            parsed=(dict(res.parsed) if isinstance(res.parsed, Mapping) else None),
            error=(f"{res.error.kind}: {res.error.message}"[:300] if res.error else None),
        )

    results = await asyncio.gather(*(one(i) for i in items))
    records = [r for r in results if r is not None]
    n = len(records)
    return records, {
        "seat": seat_name, "model": model, "role": role, "api_type": api_type,
        "n_requested": len(items), "n_run": n,
        "n_ok": sum(1 for r in records if r.ok),
        "errors": sorted({r.status for r in records if not r.ok}),
        "median_tokens_total": (sorted(r.tokens_total or 0 for r in records)[n // 2] if n else None),
        "median_latency_s": (sorted(r.elapsed_s for r in records)[n // 2] if n else None),
        "usd": round(sum(r.usd for r in records), 6),
        "distinct_prompt_digests": len({r.prompt_sha256 for r in records}),
        "stopped": stopped,
    }
