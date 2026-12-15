#!/usr/bin/env python3
"""Evaluate ModelStandardizationUtils.match_model_reactions_to_template on a published model.

Runs the template-targeted matcher over a model's metabolic reactions against a
pinned ModelSEED template.  Candidates are the template's reactions plus the
off-template database reactions the searches turn up (penalised by
``offtemplate_reaction_penalty``); modes:

* ``full``   -- every identifier visible (the production setting);
* ``hidden`` -- the reaction's own id and every reaction cross-reference
  (BiGG/KEGG/ModelSEED/MetaNetX/Rhea/BioCyc ...) removed from the query, so
  the BiGG->ModelSEED alias gold cannot leak.  Name, EC and equation remain.
  Compound mapping still uses compound aliases (as the E1 arc did).
* ``hidden_equation_only`` -- hidden, with identifier/EC/name weights zeroed.

Penalty sweep: ``full`` and ``hidden`` are run once more with the reaction
penalty at 0 and top-100 lists, and re-ranked offline for penalties
0/1/2/3/5/10/inf (inf = the template-only list).

Gold: the ModelSEED reactions the database's alias table lists for the
reaction's BiGG id (``Unique_ModelSEED_Reaction_Aliases.txt``, source BiGG).

Two recall definitions at k = 1, 5, 10, 25:

* ``gold``        -- a gold ModelSEED id is in the top k;
* ``gold_or_equiv`` -- a gold id, OR a template reaction equivalent to a gold
  reaction, is in the top k (gold ids count whether or not they are in the
  template).  Equivalent = the template reaction's own
  stoichiometry equals the gold database reaction's with H+ and H2O dropped
  (compartment-collapsed, direction-agnostic, transport included), or the gold
  is linked to it (obsolete twin).

Read-only: reads the model JSON, the ModelSEEDDatabase checkout, the template
(KBase workspace READ, or a cached JSON of it) and optionally the E1 arc's
equation-match TSV for comparison.  No LLM, no network beyond the template
read, no workspace write.

Example::

    python scripts/template_matcher_eval.py \
        --model ~/Dropbox/Projects/ModelSEEDpy/examples/iML1515.json \
        --template-ref NewKBaseModelTemplates/GramNegModelTemplateV6/4 \
        --e1-tsv ~/Dropbox/Science/runs/ontology-modeling-paper/arcs/publishedmodel-template-mapping/build/iML1515-equation-match.tsv \
        --out agent-io/research/2026-12-15-template-targeted-reaction-matcher
"""
from __future__ import annotations

import argparse
import copy
import csv
import json
import os
import random
import time
from collections import Counter
from pathlib import Path

import cobra

from kbutillib.domains.modeling.kb_model_utils import KBModelUtils
from kbutillib.domains.modeling.model_standardization_utils import (
    ModelStandardizationUtils,
    TEMPLATE_MATCH_SCORING,
    _collapse,
    stoichiometry_signature,
)

NONMET = ("EX_", "DM_", "SK_", "BIOMASS")  # the E1 arc's is_metabolic rule
KS = (1, 5, 10, 25)


class Matcher(ModelStandardizationUtils, KBModelUtils):
    """ModelStandardizationUtils + the KBModelUtils helpers (get_template, _parse_rxn_stoichiometry)."""


def load_bigg_gold(db_path: Path) -> dict:
    out: dict = {}
    with (db_path / "Biochemistry/Aliases/Unique_ModelSEED_Reaction_Aliases.txt").open() as fh:
        next(fh)
        for line in fh:
            p = line.rstrip("\n").split("\t")
            if len(p) >= 3 and p[2] == "BiGG":
                out.setdefault(p[1], set()).add(p[0])
    return out


def tolerant_db_signature(rxn) -> tuple | None:
    entries = []
    for met, coef in rxn.metabolites.items():
        base, _, comp = met.id.rpartition("_")
        entries.append((base, comp, coef))
    net, transport, _ = _collapse(entries, {"0"})
    return stoichiometry_signature(net, transport, drop=("cpd00067", "cpd00001"))


def template_equivalents(matcher, tindex, gold: set) -> set:
    """Template reaction ids equivalent to any gold database reaction."""
    tol_sig = tindex.setdefault("_tolerant_sig", {})
    if not tol_sig:
        for tid, info in tindex["reactions"].items():
            sig = stoichiometry_signature(info["net"], info["transport"], drop=("cpd00067", "cpd00001"))
            if sig is not None:
                tol_sig.setdefault(sig, set()).add(tid)
    out = set()
    for g in gold:
        out |= tindex["by_ms_id"].get(g, set())
        db_rxn = matcher.get_reaction_by_id(g)
        if db_rxn is None:
            continue
        sig = tolerant_db_signature(db_rxn)
        if sig is not None:
            out |= tol_sig.get(sig, set())
        for linked in matcher._db_linked_ids(db_rxn):
            out |= tindex["by_ms_id"].get(linked, set())
    return out


def recall(items, run, equivalents):
    rec = {f"{kind}@{k}": 0 for kind in ("gold", "gold_or_equiv") for k in KS}
    zero = 0
    for rid, gold in items:
        cands = run["reactions"][rid]["candidates"]
        if not cands:
            zero += 1
        ms = [c["ms_id"] for c in cands]
        tids = [c["reaction_id"] for c in cands]
        eq = equivalents[rid]
        for k in KS:
            if set(ms[:k]) & gold:
                rec[f"gold@{k}"] += 1
            if set(ms[:k]) & gold or set(tids[:k]) & eq:
                rec[f"gold_or_equiv@{k}"] += 1
    n = len(items)
    out = {m: round(v / n, 3) for m, v in rec.items()} if n else {}
    out["n"] = n
    out["zero_candidate"] = zero
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--model", required=True)
    ap.add_argument("--name", default=None)
    ap.add_argument("--template-ref", default="NewKBaseModelTemplates/GramNegModelTemplateV6/4")
    ap.add_argument("--template-json", default=None,
                    help="cached template JSON (KBase object data); skips the workspace read")
    ap.add_argument("--e1-tsv", default=None, help="E1 arc equation-match TSV, for comparison (read-only)")
    ap.add_argument("--top-k", type=int, default=25)
    ap.add_argument("--seed", type=int, default=37)
    ap.add_argument("--previous-alternatives", default=None,
                    help="template-alternatives-top1.json of the template-only run, to compare picks")
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    name = a.name or Path(a.model).stem

    token_path = Path.home() / ".kbase" / "token"
    token = token_path.read_text().strip() if token_path.exists() else None
    matcher = Matcher(config_file=False, token_file=None, kbase_token_file=None, token=token)
    if a.template_json:
        from modelseedpy.core.mstemplate import MSTemplateBuilder
        template = MSTemplateBuilder.from_dict(json.loads(Path(a.template_json).read_text())).build()
        template_ref = f"{a.template_ref} (cached JSON {a.template_json})"
    else:
        template = matcher.get_template(a.template_ref)
        template_ref = template.info.reference
    print(f"template {template_ref}: id={template.id} reactions={len(template.reactions)}")

    model = cobra.io.load_json_model(a.model)
    metabolic = [r.id for r in model.reactions if not r.id.upper().startswith(NONMET)]
    print(f"{name}: {len(model.reactions)} reactions, {len(metabolic)} metabolic")

    cpd_hits = matcher.match_model_compounds_to_db(
        model, template, create_dataframe=False, filter_based_on_template=False,
        offtemplate_penalty=TEMPLATE_MATCH_SCORING["offtemplate_compound_penalty"])
    # equation-only ablation: identifier, EC and name weights zeroed (and dropped as evidence)
    eq_only = copy.deepcopy(TEMPLATE_MATCH_SCORING)
    for k in ("identifier", "ec", "name"):
        eq_only["weights"][k] = 0.0
    eq_only["evidence_components"] = ["equation"]
    no_penalty = copy.deepcopy(TEMPLATE_MATCH_SCORING)
    no_penalty["offtemplate_reaction_penalty"] = 0.0
    # mode: (hide xrefs, scoring, run db search, top_k, write tsv)
    modes = {"full": (False, None, True, a.top_k, True),
             "hidden": (True, None, True, a.top_k, True),
             "hidden_equation_only": (True, eq_only, False, a.top_k, True),
             "full_penalty0_top100": (False, no_penalty, True, 100, False),
             "hidden_penalty0_top100": (True, no_penalty, True, 100, False)}
    runs, timing = {}, {}
    for mode, (hide, scoring, search, k, write) in modes.items():
        t0 = time.time()
        runs[mode] = matcher.match_model_reactions_to_template(
            model, template, top_k=k, hide_reaction_xrefs=hide, scoring=scoring,
            cpd_match_hits=cpd_hits, reaction_ids=metabolic, run_db_search=search,
            create_dataframe=write)
        timing[mode] = round(time.time() - t0, 1)
        if write:
            runs[mode]["df"].to_csv(out / f"{name}-template-candidates-{mode}.tsv", sep="\t", index=False)
        print(f"{mode}: {timing[mode]}s")
    tindex = matcher.build_template_reaction_index(template)

    gold_alias = load_bigg_gold(Path(matcher.modelseed_db_path))
    gold = {}
    for r in model.reactions:
        if r.id not in runs["full"]["reactions"]:
            continue
        bigg = list(r.annotation.get("bigg.reaction") or []) or [r.id]
        if isinstance(bigg, str):
            bigg = [bigg]
        g = set()
        for b in bigg:
            g |= gold_alias.get(b, set())
        gold[r.id] = g
    equivalents = {rid: template_equivalents(matcher, tindex, g) for rid, g in gold.items()}

    summary = {"model": name, "template": template_ref, "template_internal_id": template.id,
               "n_template_reactions": len(template.reactions), "n_metabolic": len(metabolic),
               "top_k": a.top_k, "seed": a.seed, "timing_s": timing,
               "scoring": TEMPLATE_MATCH_SCORING}

    # coverage and top-1 class, per mode
    for mode, run in runs.items():
        if "top100" in mode:
            continue
        recs = run["reactions"]
        n_any = sum(1 for r in recs.values() if r["candidates"])
        n_chem = sum(1 for r in recs.values()
                     if any((c["components"]["equation"] or 0) > 0 or c["components"]["identifier"] > 0
                            for c in r["candidates"]))
        top1 = Counter()
        for r in recs.values():
            if not r["candidates"]:
                top1["no candidate"] += 1
                continue
            c0 = r["candidates"][0]
            if not c0["in_template"]:
                top1["top-1 is OFF the template: " + ("its exact DB match" if c0["is_exact_db_match"]
                                                       else "a non-exact DB reaction")] += 1
            elif c0["is_exact_db_match"]:
                top1["top-1 is the exact DB match (in template)"] += 1
            elif r["exact_db_in_template"]:
                top1["top-1 is a template alternative; an exact DB match is in the template, ranked lower"] += 1
            elif r["exact_db_matches"]:
                top1["top-1 is a template alternative; the exact DB match is NOT in the template"] += 1
            else:
                top1["top-1 is a template alternative; no exact DB match exists"] += 1
        # reactions whose exact database match exists but is not in the template
        not_in_tmpl = Counter()
        for r in recs.values():
            if r["exact_db_matches"] and not r["exact_db_in_template"]:
                c0 = r["candidates"][0] if r["candidates"] else None
                not_in_tmpl["n"] += 1
                not_in_tmpl["top-1 = off-template exact DB match" if c0 and not c0["in_template"]
                            and c0["is_exact_db_match"] else
                            "top-1 = template alternative" if c0 and c0["in_template"] else
                            "top-1 = other off-template reaction" if c0 else "no candidate"] += 1
                if any(not c["in_template"] and c["is_exact_db_match"] for c in r["candidates"]):
                    not_in_tmpl["off-template exact DB match listed somewhere in top-k"] += 1
        exact_rank = Counter()
        for r in recs.values():
            ranks = [c["rank"] for c in r["candidates"] if c["is_exact_db_match"]]
            if r["exact_db_in_template"]:
                exact_rank["exact in template: listed at rank 1" if ranks and ranks[0] == 1 else
                           "exact in template: listed below rank 1" if ranks else
                           "exact in template: not in top-k"] += 1
        strength = Counter()
        for r in recs.values():
            if r["candidates"] and r["candidates"][0]["in_template"] and not r["candidates"][0]["is_exact_db_match"]:
                eqs = r["candidates"][0]["components"]["equation"]
                strength["equation >= 0.75" if eqs >= 0.75 else "0.5 <= equation < 0.75" if eqs >= 0.5
                         else "equation < 0.5"] += 1
        old_db_top = Counter()
        for r in recs.values():
            if r["db_search_top"]:
                old_db_top["db search top hit in template" if r["db_search_top"][0]["in_template"]
                           else "db search top hit NOT in template"] += 1
            else:
                old_db_top["db search returned nothing"] += 1
        summary[mode] = {"n_reactions": len(recs), "with_any_candidate": n_any,
                         "with_chemistry_or_id_candidate": n_chem,
                         "top1_class": dict(top1), "exact_db_rank": dict(exact_rank),
                         "exact_db_match_not_in_template": dict(not_in_tmpl),
                         "offtemplate_candidates_listed": sum(1 for r in recs.values() for c in r["candidates"]
                                                              if not c["in_template"]),
                         "top1_alternative_equation_strength": dict(strength),
                         "old_db_search_top_hit": dict(old_db_top)}

    # held-out recall (hidden mode) -- universe U1: every metabolic reaction with a BiGG gold
    u1 = [(rid, g) for rid, g in gold.items() if g]
    summary["gold"] = {
        "with_gold": len(u1),
        "gold_in_template": sum(1 for rid, g in u1 if any(x in tindex["by_ms_id"] for x in g)),
        "gold_or_equiv_in_template": sum(1 for rid, g in u1
                                         if any(x in tindex["by_ms_id"] for x in g) or equivalents[rid]),
        # now that off-template reactions are candidates, gold is reachable if it is in the
        # template or is a live (non-obsolete) database reaction
        "gold_reachable": sum(1 for rid, g in u1 if any(
            x in tindex["by_ms_id"] or (matcher.get_reaction_by_id(x) is not None
                                        and not matcher.get_reaction_by_id(x).is_obsolete) for x in g)),
    }
    summary["recall_hidden_all_metabolic"] = recall(u1, runs["hidden"], equivalents)
    summary["recall_full_all_metabolic"] = recall(u1, runs["full"], equivalents)
    summary["recall_hidden_equation_only_all_metabolic"] = recall(u1, runs["hidden_equation_only"], equivalents)
    random.seed(a.seed)
    sample = random.sample(u1, min(300, len(u1)))
    summary["recall_hidden_sample300"] = recall(sample, runs["hidden"], equivalents)

    # universe U2: the E1 arc's held-out set (non-transport, all metabolites mapped, with gold)
    if a.e1_tsv:
        e1 = {}
        with open(a.e1_tsv) as fh:
            for row in csv.DictReader(fh, delimiter="\t"):
                e1[row["source_id"]] = row
        u2 = [(rid, g) for rid, g in u1 if rid in e1 and e1[rid]["transport"] == "0"
              and e1[rid]["n_unmapped_metabolites"] == "0"]
        summary["recall_hidden_e1_universe"] = recall(u2, runs["hidden"], equivalents)
        summary["recall_hidden_equation_only_e1_universe"] = recall(u2, runs["hidden_equation_only"], equivalents)
        summary["recall_hidden_e1_universe_gold_in_template"] = recall(
            [(rid, g) for rid, g in u2 if any(x in tindex["by_ms_id"] for x in g)], runs["hidden"], equivalents)
        # per-class comparison with E1's resolution table
        by_class, disagreements = {}, []
        for rid, row in e1.items():
            if rid not in runs["full"]["reactions"]:
                continue
            rec = runs["full"]["reactions"][rid]
            cls = row["final_class"]
            slot = by_class.setdefault(cls, Counter())
            slot["n"] += 1
            if rec["candidates"]:
                slot["has template candidate"] += 1
                e1_single = row["filtered_tolerant"] or row["eqmatch_tolerant"]
                e1_set = {x for x in e1_single.split(";") if x}
                if e1_set and rec["candidates"][0]["ms_id"] in e1_set:
                    slot["our top-1 is among E1's equation candidates"] += 1
                elif e1_set:
                    slot["E1 candidates in template"] += int(any(x in tindex["by_ms_id"] for x in e1_set))
                    disagreements.append({"model_reaction": rid, "e1_class": cls, "e1_candidates": sorted(e1_set),
                                          "e1_in_template": sorted(x for x in e1_set if x in tindex["by_ms_id"]),
                                          "our_top1": rec["candidates"][0]["reaction_id"],
                                          "our_top1_in_template": rec["candidates"][0]["in_template"],
                                          "our_top1_reasons": rec["candidates"][0]["reasons"]})
                if rec["candidates"][0]["components"]["equation"] >= 0.999:
                    slot["our top-1 has identical core equation"] += 1
        summary["e1_class_comparison_full_mode"] = {k: dict(v) for k, v in by_class.items()}
        (out / f"{name}-e1-disagreements.json").write_text(json.dumps(disagreements, indent=1))

    # examples: template alternatives at top-1 (full mode), preferring an exact DB match that
    # is absent from the template, then one that is present but outranked
    examples = []
    for rid, r in runs["full"]["reactions"].items():
        if not r["candidates"] or not r["candidates"][0]["in_template"] or r["candidates"][0]["is_exact_db_match"]:
            continue
        top = r["candidates"][0]
        kind = ("exact DB match not in template" if r["exact_db_matches"] and not r["exact_db_in_template"]
                else "exact DB match in template but outranked" if r["exact_db_in_template"]
                else "no exact DB match")
        examples.append({"model_reaction": rid, "kind": kind, "model_equation": r["equation"],
                         "exact_db_matches": r["exact_db_matches"][:5],
                         "exact_db_in_template": r["exact_db_in_template"],
                         "gold": sorted(gold.get(rid, ())),
                         "top1": top["reaction_id"], "top1_score": top["score"],
                         "top1_equation": top["equation"], "reasons": top["reasons"]})
    (out / f"{name}-template-alternatives-top1.json").write_text(json.dumps(examples, indent=1))
    summary["n_top1_template_alternative_examples"] = len(examples)

    # off-template reactions ranked first, with the best template reaction they beat
    for mode in ("full", "hidden"):
        off = []
        for rid, r in runs[mode]["reactions"].items():
            if not r["candidates"] or r["candidates"][0]["in_template"]:
                continue
            top = r["candidates"][0]
            best_t = next((c for c in r["candidates"] if c["in_template"]), None)
            off.append({"model_reaction": rid, "model_equation": r["equation"],
                        "gold": sorted(gold.get(rid, ())),
                        "top1": top["reaction_id"], "top1_match_class": top["match_class"],
                        "top1_score": top["score"], "top1_raw_score": top["raw_score"],
                        "top1_equation": top["equation"], "top1_reasons": top["reasons"],
                        "best_template": best_t["reaction_id"] if best_t else None,
                        "best_template_rank": best_t["rank"] if best_t else None,
                        "best_template_score": best_t["score"] if best_t else None,
                        "best_template_equation": best_t["equation"] if best_t else None,
                        "best_template_reasons": best_t["reasons"] if best_t else None,
                        "score_gap": round(top["score"] - best_t["score"], 4) if best_t else None})
        (out / f"{name}-offtemplate-top1-{mode}.json").write_text(json.dumps(off, indent=1))
        gaps = [o["score_gap"] for o in off if o["score_gap"] is not None]
        summary[f"offtemplate_top1_{mode}"] = {
            "n": len(off),
            "no template candidate at all": sum(1 for o in off if o["best_template"] is None),
            "score gap to best template reaction": {
                "< 1": sum(1 for g in gaps if g < 1), "1-3": sum(1 for g in gaps if 1 <= g < 3),
                "3-6": sum(1 for g in gaps if 3 <= g < 6), ">= 6": sum(1 for g in gaps if g >= 6)},
        }

    # penalty sweep: re-rank the penalty-0 top-100 lists
    default_charge_w = TEMPLATE_MATCH_SCORING["weights"]["charge_balance"]

    def rerank(run, penalty, charge_w=default_charge_w):
        out_run = {"reactions": {}}
        for rid, r in run["reactions"].items():
            cands = [c for c in r["candidates"] if c["in_template"] or penalty != float("inf")]
            cands = [dict(c, score=c["raw_score"] - (0 if c["in_template"] else penalty)
                          + (charge_w - default_charge_w) * (c["components"].get("charge_balance") or 0))
                     for c in cands]
            cands.sort(key=lambda c: (-c["score"], not c["in_template"], not c["is_exact_db_match"],
                                      len(c["evidence"]["equation"]["template_extra"]), c["reaction_id"]))
            out_run["reactions"][rid] = dict(r, candidates=cands[:a.top_k])
        return out_run

    penalties = [0.0, 1.0, 2.0, 3.0, 5.0, 10.0, float("inf")]
    prev = {}
    if a.previous_alternatives:
        prev = {e["model_reaction"]: e["top1"] for e in json.loads(Path(a.previous_alternatives).read_text())}
    sweep = {}
    tmpl_only_full = rerank(runs["full_penalty0_top100"], float("inf"))
    for pen in penalties:
        key = "inf (template only)" if pen == float("inf") else f"{pen:g}"
        full_r = rerank(runs["full_penalty0_top100"], pen)
        hid_r = rerank(runs["hidden_penalty0_top100"], pen)
        n_off = sum(1 for r in full_r["reactions"].values() if r["candidates"] and not r["candidates"][0]["in_template"])
        n_off_h = sum(1 for r in hid_r["reactions"].values() if r["candidates"] and not r["candidates"][0]["in_template"])
        entry = {"full: top-1 off-template": n_off, "hidden: top-1 off-template": n_off_h,
                 "hidden recall, all metabolic": recall(u1, hid_r, equivalents)}
        if prev:
            fate = Counter()
            for rid, old in prev.items():
                cands = full_r["reactions"].get(rid, {}).get("candidates") or []
                if not cands:
                    fate["no candidate"] += 1
                elif cands[0]["reaction_id"] == old:
                    fate["same template reaction"] += 1
                elif not cands[0]["in_template"]:
                    fate["replaced by an off-template reaction"] += 1
                else:
                    fate["a different template reaction"] += 1
            entry["previous template-alternative top-1 picks (full)"] = dict(fate)
        sweep[key] = entry
    summary["penalty_sweep"] = sweep

    # charge-balance weight sweep at the default penalty
    pen = TEMPLATE_MATCH_SCORING["offtemplate_reaction_penalty"]

    def charge_class(c):
        v = c["components"].get("charge_balance")
        return ("neutral, coupled or not a transport" if v is None else "charge-balanced" if v >= 0.999
                else "diffusion of a charged species" if v <= 0.001 else "partly balanced")

    csweep, changes = {}, {}
    base = {m: rerank(runs[f"{m}_penalty0_top100"], pen, 0.0) for m in ("full", "hidden")}
    for w in (0.0, 2.0, 4.0, 6.0):
        entry = {}
        for m in ("full", "hidden"):
            rr = rerank(runs[f"{m}_penalty0_top100"], pen, w)
            top = {rid: r["candidates"][0] for rid, r in rr["reactions"].items() if r["candidates"]}
            entry[f"{m}: top-1 charge class"] = dict(Counter(charge_class(c) for c in top.values()))
            entry[f"{m}: top-1 off-template"] = sum(1 for c in top.values() if not c["in_template"])
            diff = [rid for rid, c in top.items()
                    if c["reaction_id"] != base[m]["reactions"][rid]["candidates"][0]["reaction_id"]]
            entry[f"{m}: top-1 differs from weight 0"] = len(diff)
            if m == "hidden":
                entry["hidden recall, all metabolic"] = recall(u1, rr, equivalents)
            if w == default_charge_w:
                changes[m] = []
                for rid in diff:
                    old, new = base[m]["reactions"][rid]["candidates"][0], top[rid]
                    changes[m].append({
                        "model_reaction": rid, "model_equation": rr["reactions"][rid]["equation"],
                        "gold": sorted(gold.get(rid, ())),
                        "weight0_top1": old["reaction_id"], "weight0_in_template": old["in_template"],
                        "weight0_equation": old["equation"], "weight0_charge_class": charge_class(old),
                        "top1": new["reaction_id"], "in_template": new["in_template"],
                        "equation": new["equation"], "charge_class": charge_class(new),
                        "score_gap": next((round(new["score"] - c["score"], 4)
                                           for c in rr["reactions"][rid]["candidates"]
                                           if c["reaction_id"] == old["reaction_id"]), None)})
        csweep[f"{w:g}"] = entry
    summary["charge_weight_sweep"] = csweep
    (out / f"{name}-charge-balance-top1-changes.json").write_text(json.dumps(changes, indent=1))
    if prev:
        # does today's template-only ranking reproduce the committed picks?  (the compound
        # penalty can reorder compound candidates)
        same = sum(1 for rid, old in prev.items()
                   if (tmpl_only_full["reactions"].get(rid, {}).get("candidates") or [{}])[0].get("reaction_id") == old)
        summary["previous_template_alternative_picks"] = {"n": len(prev), "reproduced by template-only rerank": same}
    (out / f"{name}-template-matcher-summary.json").write_text(json.dumps(summary, indent=2, default=str))
    print(json.dumps({k: v for k, v in summary.items() if k != "scoring"}, indent=2, default=str))


if __name__ == "__main__":
    main()
