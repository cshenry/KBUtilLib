"""Menu construction for the sweep, from the November retrievers.

THE RETRIEVERS ARE NOT RE-IMPLEMENTED.  All three are loaded off the trees the
November run measured them on, so a menu built here and a menu built then
differ in the item set and in nothing else:

====  ===========================================================  ==========
type  retriever                                                    universe
====  ===========================================================  ==========
ec    Vibhav ``type_1/field_aware_bm25_ec`` ``Index.rank``            6,972
go    Vibhav ``type_1/field_aware_bm25_char`` ``rank_text_prepared``  10,041
rxn   CONCORDIA ``GenericCandidateSource.fetch``                     ModelSEED
====  ===========================================================  ==========

WHY ``K_MAX`` IS 50 AND THE BASE CONFIG IS 25.

The sweep's menu-size arms are k = 0 / 10 / 25 / 50.  BM25 is a total ordering,
so the top 10 of a top-50 ranking IS the top-10 ranking -- the menus nest
exactly.  One retrieval pass at k=50 therefore serves all four arms by
truncation, which saves three passes AND makes the arms strictly nested rather
than merely similar: a k=10 result can never differ from the k=25 result for a
reason other than menu length.  :func:`truncate` is the only sanctioned way to
derive a smaller menu.

WHY EXPLICIT-EC FORCING IS OFF HERE AND WAS ON IN NOVEMBER.

``build_ec_menus_v2.py`` forced an EC written in the function string onto the
menu when the ranker missed it.  That is deliberately NOT done here.  The
pilot query strings are EC- and TC-stripped, so there is nothing to force --
verified: ``extract_ec_terms`` returns empty on them -- and the size of the
advantage that copying conferred is itself a measured arm of this sweep (D2,
the EC-leak measurement).  Building it into the base menus would spend the
measurement before taking it.  The flag exists so the leak arm can turn it on.

RECALL@K IS THE POINT OF THE STATS, NOT A FOOTNOTE.

For every item the gold either is on the menu or is not.  An arm cannot score
above the retriever's recall under a closed menu, so a prompt arm that looks
weak may simply be capped.  :func:`menu_recall` reports the ceiling at every
k, and it is written beside the menus so no later reader has to trust a
remembered number.
"""

from __future__ import annotations

import csv
import hashlib
import importlib.util
import json
import multiprocessing as mp
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from .gold import GoldItem
from .ids import ec_id, go_id, rxn_id

# --- the three retriever trees, off-repo and owned by their authors ---------

EC_STUDY = Path(
    "/scratch/vsetlur/function-ontology-mapping-program/studies/03_function_to_ec"
)
EC_BUILD = "ec-foundation-v1-2026-10-26-explorenz-2026.07-r3"
EC_SOURCE = EC_STUDY / "pipelines/type_1/field_aware_bm25_ec/source.py"
EC_CONFIG = EC_STUDY / "pipelines/type_1/field_aware_bm25_ec/config.json"
EC_CANDIDATES = EC_STUDY / f"data/candidates/{EC_BUILD}/candidates-current.tsv"

GO_PIPELINES = Path(
    "/scratch/vsetlur/function-ontology-mapping-program/studies"
    "/01_function_to_go/pipelines"
)
GO_SOURCE = GO_PIPELINES / "type_1/field_aware_bm25_char/source.py"
GO_CANDIDATES = Path(
    "/home/chenry/Dropbox/Projects/VibhavOntology/program/studies"
    "/01_function_to_go/data/candidate/go-candidates.jsonl"
)

CONCORDIA = Path("/scratch/jplfaria/CONCORDIA-live")
COMPOUNDS_TSV = CONCORDIA / "data/modelseed_compounds.tsv"
TEMPLATE_DIR = Path(
    "/home/chenry/venvs/kbdl/lib/python3.11/site-packages/modelseedpy/data/templates"
)

K_MAX = 50
BASE_K = 25

#: builder key -> SEMANTIC query type. A retriever variant is not a new query
#: type: the gold, the scorer and the arms are all keyed on "rxn". Conflating
#: the two zeroed every gold set on the first v2 build (recall 0.000 with no
#: empty menus) and would also have made inject_gold refuse every item.
BUILDER_QUERY_TYPE = {"ec": "ec", "go": "go", "rxn": "rxn", "rxn_v2": "rxn"}

#: ModelSEED compartment index -> the letter the prompts explain.
COMPARTMENTS = {"0": "c", "1": "e"}


@dataclass(frozen=True)
class MenuEntry:
    id: str
    label: str
    description: Optional[str]
    rank: int
    score: Optional[float]
    metadata: Mapping[str, object] = field(default_factory=dict)

    def as_dict(self) -> Dict[str, object]:
        return {
            "id": self.id,
            "label": self.label,
            "description": self.description,
            "rank": self.rank,
            "score": self.score,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class ItemMenu:
    item_id: str
    query_type: str
    query_string: str
    entries: Tuple[MenuEntry, ...]
    gold: frozenset

    def ids(self, k: Optional[int] = None) -> Tuple[str, ...]:
        rows = self.entries if k is None else self.entries[:k]
        return tuple(e.id for e in rows)

    def gold_on_menu(self, k: Optional[int] = None) -> bool:
        """Is EVERY gold id present in the first *k* entries?

        All, not any: a reaction item whose gold is a set of three is not
        answerable from a menu holding one of them, and scoring it as
        reachable would overstate the retriever ceiling.
        """
        return bool(self.gold) and self.gold <= frozenset(self.ids(k))

    def gold_partly_on_menu(self, k: Optional[int] = None) -> bool:
        return bool(self.gold & frozenset(self.ids(k)))

    def gold_rank(self) -> Optional[int]:
        """1-based rank of the first gold id, or ``None`` if absent."""
        for e in self.entries:
            if e.id in self.gold:
                return e.rank
        return None

    def as_dict(self) -> Dict[str, object]:
        return {
            "item_id": self.item_id,
            "query_type": self.query_type,
            "evidence": {"description": self.query_string, "gene_id": self.item_id},
            "menu": [e.as_dict() for e in self.entries],
        }


def truncate(menu: ItemMenu, k: int) -> ItemMenu:
    """The same menu cut to its first *k* entries (ranks are already 1..N)."""
    return ItemMenu(
        item_id=menu.item_id,
        query_type=menu.query_type,
        query_string=menu.query_string,
        entries=menu.entries[:k],
        gold=menu.gold,
    )


# ---------------------------------------------------------------------------
# retriever loading
# ---------------------------------------------------------------------------


def _load_module(name: str, path: Path, extra_sys_path: Path):
    """Load one of the authors' modules off its own tree.

    The module is placed in ``sys.modules`` BEFORE ``exec_module`` because both
    of Vibhav's modules import themselves by name; November's builders carry
    the same comment and the same ordering.
    """
    sys.path.insert(0, str(extra_sys_path))
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


_EC_IDX = None
_EC_META: Dict[str, Mapping[str, str]] = {}
_GO_IDX = None
_GO_META: Dict[str, Mapping[str, str]] = {}
_RXN_SRC = None
_NAMES: Dict[str, str] = {}
_TEMPLATES: Dict[str, frozenset] = {}


def _ec_rows() -> List[Mapping[str, str]]:
    with open(EC_CANDIDATES, encoding="utf8", newline="") as fh:
        rows = list(csv.DictReader(fh, delimiter="\t"))
    bad = [r for r in rows if r["registry_status"] != "current"]
    if bad:
        raise RuntimeError(
            f"{len(bad)} of {len(rows)} EC candidates are not 'current'; the "
            "November pool was all-current and the comparison assumes it"
        )
    return rows


def init_ec() -> Dict[str, object]:
    global _EC_IDX, _EC_META
    mod = _load_module("ecbm25", EC_SOURCE, EC_SOURCE.parents[2])
    weights = json.loads(EC_CONFIG.read_text())["field_weights"]
    rows = _ec_rows()
    _EC_META = {r["candidate_id"]: r for r in rows}
    _EC_IDX = mod.Index(rows, weights)
    return {
        "retriever": "vibhav/type_1/field_aware_bm25_ec",
        "build_id": EC_BUILD,
        "universe": len(rows),
        "field_weights": weights,
        "release": rows[0].get("release", ""),
    }


def init_go() -> Dict[str, object]:
    global _GO_IDX, _GO_META
    mod = _load_module("fabm", GO_SOURCE, GO_SOURCE.parents[2])
    rows = [json.loads(line) for line in open(GO_CANDIDATES, encoding="utf8") if line.strip()]
    mf = [
        r
        for r in rows
        if r.get("namespace") == "molecular_function" and not r.get("obsolete")
    ]
    _GO_META = {
        r["go_id"]: {
            "name": r.get("name") or "",
            "definition": r.get("definition") or "",
        }
        for r in mf
    }
    _GO_IDX = mod._index(mf)
    return {
        "retriever": "vibhav/type_1/field_aware_bm25_char",
        "universe": len(mf),
        "universe_all_namespaces": len(rows),
        "source_release": mf[0].get("source_release", ""),
        "namespace": "molecular_function",
        "obsolete_excluded": True,
    }


def load_compound_names() -> Dict[str, str]:
    names: Dict[str, str] = {}
    with open(COMPOUNDS_TSV, encoding="utf8", newline="") as fh:
        for row in csv.DictReader(fh, delimiter="\t"):
            cid = (row.get("id") or "").strip()
            name = (row.get("name") or "").strip()
            if cid and name:
                names[cid] = name
    if not names:
        raise RuntimeError(f"{COMPOUNDS_TSV} yielded no compound names")
    return names


def load_template_ids(filename: str) -> frozenset:
    data = json.loads((TEMPLATE_DIR / filename).read_text())
    ids = set()
    for reaction in data.get("reactions") or ():
        rid = str(reaction.get("id") or "")
        if rid:
            ids.add(rid.rsplit("_", 1)[0] if "_" in rid else rid)
    if not ids:
        raise RuntimeError(
            f"{TEMPLATE_DIR / filename} yielded no reaction ids; refusing to "
            "mark every candidate as being in no template"
        )
    return frozenset(ids)


def init_rxn() -> Dict[str, object]:
    global _RXN_SRC, _NAMES, _TEMPLATES
    sys.path.insert(0, str(CONCORDIA))
    from concord.pickup_candidates import GenericCandidateSource

    _RXN_SRC = GenericCandidateSource()
    _NAMES = load_compound_names()
    _TEMPLATES = {
        "core": load_template_ids("template_core.json"),
        "gram_neg": load_template_ids("template_gram_neg.json"),
    }
    return {
        "retriever": "concordia/GenericCandidateSource",
        "source_tree": str(CONCORDIA),
        "compounds": len(_NAMES),
        "template_core": len(_TEMPLATES["core"]),
        "template_gram_neg": len(_TEMPLATES["gram_neg"]),
        "template_union": len(_TEMPLATES["core"] | _TEMPLATES["gram_neg"]),
    }


import re  # noqa: E402  (used only by name_equation, kept beside it)

_COMPOUND = re.compile(r"\b(cpd\d+)\[(\d+)\]")


def name_equation(equation: str) -> str:
    """Rewrite a cpd-id equation in compound NAMES with ``[c]``/``[e]``.

    November's reaction menus showed raw cpd ids and Chris called the result
    "largely uninterpretable"; the named form is the base config here and the
    raw form is not offered at all.  An id with no name is left as the id
    rather than dropped, because a silently shortened equation is worse than
    an ugly one.
    """

    def sub(m: "re.Match") -> str:
        cid, comp = m.group(1), m.group(2)
        return f"{_NAMES.get(cid, cid)}[{COMPARTMENTS.get(comp, comp)}]"

    return _COMPOUND.sub(sub, equation or "")


def template_of(rid: str) -> str:
    core = _TEMPLATES.get("core", frozenset())
    full = _TEMPLATES.get("gram_neg", frozenset())
    if rid in core:
        return "core"
    if rid in full:
        return "gram_neg"
    return "none"


# ---------------------------------------------------------------------------
# per-item menu construction (runs in forked workers)
# ---------------------------------------------------------------------------


def _ec_menu(arg):
    item_id, query, k_max, force_explicit = arg
    import ecbm25  # noqa: F401  (inherited through fork)

    ranked = _EC_IDX.rank(query)
    entries = []
    for pos, r in enumerate(ranked[:k_max], start=1):
        row = _EC_META[r["candidate_id"]]
        entries.append(
            {
                "id": ec_id(row["ec_number"]),
                "label": row["official_name"],
                # The catalysed reaction is the closest thing ENZYME carries to
                # a definition; the systematic name rides in metadata.
                "description": row["reaction"] or None,
                "rank": pos,
                "score": round(float(r["score"]), 6),
                "metadata": {
                    "candidate_id": row["candidate_id"],
                    "bm25_rank": r["rank"],
                    "systematic_name": row["systematic_name"] or None,
                    "other_names": row["other_names"] or None,
                    "origin": "bm25",
                },
            }
        )
    return item_id, entries


def _go_menu(arg):
    item_id, query, k_max, _force = arg
    import fabm

    ranked = fabm.rank_text_prepared(query, _GO_IDX)[:k_max]
    entries = []
    for pos, (gid, score) in enumerate(ranked, start=1):
        meta = _GO_META.get(gid, {})
        entries.append(
            {
                "id": go_id(gid),
                "label": meta.get("name", ""),
                "description": meta.get("definition") or None,
                "rank": pos,
                "score": round(float(score), 6),
                "metadata": {"bm25_rank": pos, "origin": "bm25"},
            }
        )
    return item_id, entries


def _rxn_menu(arg):
    item_id, query, k_max, _force = arg
    cands = _RXN_SRC.fetch(query, "", k_max) or []
    entries = []
    for pos, c in enumerate(cands, start=1):
        entries.append(
            {
                "id": rxn_id(c.rxn_id),
                "label": c.name,
                "description": name_equation(c.equation),
                "rank": pos,
                "score": None if c.fused_score is None else round(float(c.fused_score), 6),
                "metadata": {
                    "ec": c.ec,
                    "equation_cpd_ids": c.equation,
                    "skos": c.skos.value if hasattr(c.skos, "value") else str(c.skos),
                    "template": template_of(rxn_id(c.rxn_id)),
                    "concordia_rank": c.rank,
                    "origin": "concordia",
                },
            }
        )
    return item_id, entries


# ---------------------------------------------------------------------------
# reaction retriever v2: Vibhav's Type 1 selected_hybrid, text_only profile
# ---------------------------------------------------------------------------

#: His reaction study tree. READ-ONLY -- nothing is written into it, and
#: ``sys.dont_write_bytecode`` is set before his module is exec'd so importing
#: it cannot drop a ``__pycache__`` beside his source.
VIBHAV_RXN = Path(
    "/scratch/vsetlur/function-ontology-mapping-program/studies/02_function_to_reaction"
)
RXN_V2_SOURCE = VIBHAV_RXN / "pipelines/type_1/selected_hybrid/source.py"

#: WHY v2 EXISTS. v1 used CONCORDIA's GenericCandidateSource, chosen in
#: November because his reaction ranker then took KEGG KO ids. In this sweep
#: that retriever is crippled three ways: its EC route never fires (the pilot
#: queries are EC-stripped and it is called with ec=""), it ranks token
#: Jaccard against reaction NAMES only, and it searches all of ModelSEED.
#: Measured v1 recall@25 on the full-gold criterion was 0.318.
#:
#: v2 is his Type 1 ``selected_hybrid`` at the ``text_only`` profile:
#: 0.65 * field-aware BM25 (k1=1.2, b=0.75) + 0.35 * character-trigram cosine
#: over 43,774 candidate documents, with deterministic candidate-id tie
#: breaking. The EC bonus in his formula applies ONLY to ``text_plus_ec`` and
#: is therefore never reached here.

_RXN2_MOD = None
_RXN2_DOCS: Optional[List[Mapping[str, object]]] = None
_RXN2_INDEX = None
_RXN2_EC: Dict[str, str] = {}
_RXN2_FALLBACK: Dict[str, Mapping[str, str]] = {}
_RXN2_LOOKUP: Dict[str, Mapping[str, str]] = {}


def _normalise_compartments(text: str) -> str:
    """His ``definition`` writes ``[0]``/``[1]``; CONCORDIA renders ``[c]``/``[e]``.

    Normalised so a fallback entry is visually indistinguishable from a
    CONCORDIA-sourced one.  Measured over 4,000 shared ids: after this
    substitution 89.3% of equations and 97.0% of names are character-identical
    between the two sources, so the fallback is a drop-in.
    """
    return (text or "").replace("[0]", "[c]").replace("[1]", "[e]")


def init_rxn_v2() -> Dict[str, object]:
    """Load his Type 1 text_only retriever and the entry-rendering sources."""
    global _RXN2_MOD, _RXN2_DOCS, _RXN2_INDEX, _RXN2_EC, _RXN2_FALLBACK, _RXN2_LOOKUP
    import gzip
    import re as _re
    import sys as _sys

    _sys.dont_write_bytecode = True  # never write into his tree
    mod = _load_module("selected_hybrid_rxn", RXN_V2_SOURCE, VIBHAV_RXN / "pipelines" / "support")
    cfg = mod.config_load()
    mod.assert_inputs(cfg)  # his own lineage/hash gate; raises if inputs drifted
    docs = mod.load_candidates("text_only")
    index = mod.build_index(docs)
    _RXN2_MOD, _RXN2_DOCS, _RXN2_INDEX = mod, docs, index
    # EC per reaction, computed by HIS candidate_ec() -- display only. It is
    # never an input to text_only ranking, exactly as CONCORDIA's ec was
    # display-only in v1, and it is what the rxn-equation-plus-ec arm appends.
    _RXN2_EC = {d["id"]: "; ".join(d["ec"]) for d in docs}

    # Rendering sources: CONCORDIA's lookup is primary (so v2 entries render
    # exactly as v1's did); his own name/definition is the fallback for the
    # 37% of his universe CONCORDIA does not carry. Leaving those blank would
    # make them differ in KIND from their neighbours, which is the defect that
    # invalidated the first oracle arm.
    from .arms import reaction_lookup

    _RXN2_LOOKUP = dict(reaction_lookup())
    fb: Dict[str, Mapping[str, str]] = {}
    pat_name = _re.compile(r"(?m)^name: (.*)$")
    pat_def = _re.compile(r"(?m)^definition: (.*)$")
    with gzip.open(
        VIBHAV_RXN / "data/candidate/candidate-text-text_only.jsonl.gz", "rt", encoding="utf8"
    ) as fh:
        for line in fh:
            o = json.loads(line)
            t = o["text"]
            mn, md = pat_name.search(t), pat_def.search(t)
            fb[o["candidate_id"]] = {
                "name": (mn.group(1) if mn else ""),
                "equation": _normalise_compartments(md.group(1) if md else ""),
            }
    _RXN2_FALLBACK = fb
    return {
        "retriever": "vibhav/type_1/selected_hybrid",
        "profile": "text_only",
        "source_tree": str(VIBHAV_RXN),
        "universe": len(docs),
        "formula": cfg["formula"],
        "manifest_id": cfg["expected"]["manifest_id"],
        "candidate_hash": cfg["expected"]["candidate_hash"],
        "label_source_primary": "concordia/modelseed_reactions_lookup.json",
        "label_source_fallback": "vibhav candidate-text-text_only (name/definition)",
        "ec_in_retrieval": False,
        "template_filter": False,
    }


def _rxn_v2_menu(arg):
    item_id, query, k_max, _force = arg
    # text ONLY: no EC argument reaches his ranker, and text_only never applies
    # the EC bonus even if one were present.
    q = {
        "query_id": item_id, "profile": "text_only", "text": query,
        "ec": None, "ec_state": "missing", "source": "ours",
        "gold_state": "unknown", "gold_ids": (), "split": "ours",
    }
    ranked = _RXN2_MOD.rank(q, _RXN2_DOCS, _RXN2_INDEX)
    entries = []
    for pos, (cid, score) in enumerate(
        zip(ranked.candidate_ids[:k_max], ranked.scores[:k_max]), start=1
    ):
        row = _RXN2_LOOKUP.get(cid)
        if row:
            label = str(row.get("name") or "")
            desc = name_equation(str(row.get("equation") or ""))
            src = "concordia"
        else:
            fb = _RXN2_FALLBACK.get(cid, {})
            label = str(fb.get("name") or "")
            desc = str(fb.get("equation") or "")
            src = "vibhav"
        entries.append(
            {
                "id": rxn_id(cid),
                "label": label,
                "description": desc or None,
                "rank": pos,
                "score": round(float(score), 6),
                "metadata": {
                    "ec": _RXN2_EC.get(cid, ""),
                    # Blank on EVERY entry: CONCORDIA's match vocabulary has no
                    # Type 1 equivalent, so no entry may carry one.
                    "skos": "",
                    "origin": "type1_text_only",
                    "label_source": src,
                },
            }
        )
    return item_id, entries


_BUILDERS = {
    "ec": (_ec_menu, init_ec),
    "go": (_go_menu, init_go),
    "rxn": (_rxn_menu, init_rxn),
    "rxn_v2": (_rxn_v2_menu, init_rxn_v2),
}


def build_menus(
    query_type: str,
    items: Sequence[GoldItem],
    *,
    k_max: int = K_MAX,
    nproc: int = 8,
    force_explicit_ec: bool = False,
) -> Tuple[List[ItemMenu], Dict[str, object]]:
    """Build menus for *items*, returning them with the retriever's identity.

    *nproc* defaults to 8 rather than November's 16-24: poplar is a shared
    host and was carrying a load average of 549 on 336 cores when this was
    written, and 300-400 query strings do not need more.
    """
    try:
        worker, init = _BUILDERS[query_type]
    except KeyError:
        raise ValueError(f"unknown query_type {query_type!r}") from None

    identity = init()
    semantic = BUILDER_QUERY_TYPE.get(query_type, query_type)
    jobs = [(i.item_id, i.query_string, k_max, force_explicit_ec) for i in items]
    gold_by_id = {i.item_id: i.gold_for(semantic) for i in items}
    query_by_id = {i.item_id: i.query_string for i in items}

    if nproc > 1 and len(jobs) > 1:
        with mp.get_context("fork").Pool(nproc) as pool:
            results = pool.map(worker, jobs, chunksize=8)
    else:
        results = [worker(j) for j in jobs]

    menus = [
        ItemMenu(
            item_id=item_id,
            query_type=semantic,
            query_string=query_by_id[item_id],
            entries=tuple(MenuEntry(**e) for e in entries),
            gold=gold_by_id[item_id],
        )
        for item_id, entries in results
    ]
    identity = {
        **identity,
        "builder": query_type,
        "query_type": semantic,
        "k_max": k_max,
        "base_k": BASE_K,
        "force_explicit_ec": bool(force_explicit_ec),
        "n_items": len(menus),
    }
    return menus, identity


# ---------------------------------------------------------------------------
# recall and writing
# ---------------------------------------------------------------------------


def assert_gold_attached(menus: Sequence[ItemMenu]) -> None:
    """Refuse a menu set with no gold anywhere.

    Recall of exactly 0.000 at every k, with zero empty menus, is not a
    retrieval result -- it is the gold failing to attach. That happened on the
    first v2 build, because the BUILDER key ("rxn_v2") was used as the gold key
    and ``gold_for("rxn_v2")`` returns an empty set. Reporting it as a
    retriever comparison would have been a wrong conclusion about Vibhav's
    retriever, so this is checked before any recall number is written.
    """
    if not menus:
        return
    with_gold = sum(1 for m in menus if m.gold)
    if with_gold == 0:
        raise RuntimeError(
            f"all {len(menus)} menus have an EMPTY gold set, so every recall "
            "number would be 0.000. This is a gold-attachment bug, not a "
            "retrieval result -- check BUILDER_QUERY_TYPE for this builder key."
        )


def menu_recall(menus: Sequence[ItemMenu], ks: Sequence[int] = (10, 25, 50)) -> Dict[str, object]:
    """The retriever ceiling: for each k, the share of items with gold on menu.

    Reported three ways because they answer different questions.  ``full`` is
    the ceiling for an arm that must name the whole gold set; ``any`` is the
    ceiling for partial credit; ``empty_menu`` is a defect count, not a score.
    """
    out: Dict[str, object] = {"n_items": len(menus)}
    for k in ks:
        full = sum(1 for m in menus if m.gold_on_menu(k))
        part = sum(1 for m in menus if m.gold_partly_on_menu(k))
        out[f"recall_at_{k}"] = (full / len(menus)) if menus else None
        out[f"recall_any_at_{k}"] = (part / len(menus)) if menus else None
    ranks = [m.gold_rank() for m in menus]
    present = [r for r in ranks if r]
    out["gold_rank_median"] = (
        sorted(present)[len(present) // 2] if present else None
    )
    out["mrr_retriever"] = (
        sum(1.0 / r for r in present) / len(menus) if menus else None
    )
    out["empty_menu"] = sum(1 for m in menus if not m.entries)
    out["menu_size_median"] = (
        sorted(len(m.entries) for m in menus)[len(menus) // 2] if menus else None
    )
    return out


def write_menus(
    out_dir: Path, query_type: str, menus: Sequence[ItemMenu], identity: Mapping[str, object]
) -> Dict[str, object]:
    """Write ``menus_<type>.jsonl``, its sha256 and its stats."""
    out_dir = Path(out_dir)
    assert_gold_attached(menus)
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"menus_{query_type}.jsonl"
    with open(path, "w", encoding="utf8") as fh:
        for m in menus:
            fh.write(json.dumps(m.as_dict(), sort_keys=True) + "\n")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    (out_dir / f"menus_{query_type}.jsonl.sha256").write_text(
        f"{digest}  {path.name}\n"
    )
    stats = {
        "retriever": dict(identity),
        "recall": menu_recall(menus),
        "sha256": digest,
        "path": str(path),
    }
    (out_dir / f"menus_{query_type}.stats.json").write_text(
        json.dumps(stats, indent=2, sort_keys=True)
    )
    return stats
