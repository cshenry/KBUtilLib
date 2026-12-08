"""The prompt-screen arms, declared in one place.

Section 4 of the design proposes ~18 priority-1 and priority-2 arms, each
varying ONE factor against a fixed base.  Declaring them here rather than in a
driver script is what makes the screen table reproducible: an arm is a name, a
base deviation, and the two transforms that realise it.

THE ARMS SPLIT IN TWO, AND THE SPLIT IS NOT COSMETIC.

* **Item-side** arms change what the model is SHOWN -- menu size, entry
  format, whether gold is injected, whether the EC is left in the query
  string.  They are realised by transforming the already-built menus, which
  costs no retrieval: the base menus were built at k_max=50 precisely so the
  size arms are exact truncations of one pass.
* **Spec-side** arms change what the model is ASKED -- decline policy, output
  shape, few-shot, curation guideline.  They are realised by overlaying the
  query spec's role prompts and answer schema.

Keeping them apart matters because an item-side arm can reuse one spec across
all three query types while a spec-side arm cannot reuse one item set, and
conflating them is how a "single factor" arm quietly varies two.

ONE ARM IS NOT A MODEL CALL AT ALL.  ``vote-baseline`` (F5) is computed from
ballots already paid for, and it is the number every meta seat has to beat.
Running it as a seat would spend tokens to measure arithmetic.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from .ids import ec_id
from .menus import BASE_K, ItemMenu, MenuEntry, truncate

#: The fixed base every arm is a single deviation from (design section 4).
BASE = {
    "k": BASE_K,                 # 25
    "entry_format": "label+definition",
    "decline": "calibrated",
    "output": "single",
    "few_shot": 0,
    "guideline": False,
    "oracle": False,
    "ec_in_query": False,
    "spec": {"ec": "ec_map@2", "go": "go_mf@4", "rxn": "reaction_pickup@2"},
}


# ---------------------------------------------------------------------------
# item-side transforms
# ---------------------------------------------------------------------------


def inject_gold(menu: ItemMenu, k: Optional[int]) -> ItemMenu:
    """The ORACLE menu (arm B5): ensure every gold id is on the menu.

    Gold already present is left where the retriever put it; anything missing
    is appended with a metadata origin of ``oracle`` so it can never be
    mistaken for a retrieval hit in a later analysis.  Appended rather than
    inserted at the top: putting the answer first would measure position bias
    rather than selection.

    This arm exists to separate retrieval failure from selection failure, and
    on the reaction half it is the most informative arm in the screen --
    measured retriever recall@25 there is 0.318, so a closed-menu reaction arm
    cannot score above it however good the prompt is.
    """
    entries = list(menu.entries if k is None else menu.entries[:k])
    present = {e.id for e in entries}
    missing = [g for g in sorted(menu.gold) if g not in present]
    for g in missing:
        entries.append(
            MenuEntry(
                id=g, label="(gold, injected)", description=None,
                rank=len(entries) + 1, score=None,
                metadata={"origin": "oracle"},
            )
        )
    return ItemMenu(
        item_id=menu.item_id, query_type=menu.query_type,
        query_string=menu.query_string, entries=tuple(entries), gold=menu.gold,
    )


def strip_definitions(menu: ItemMenu, k: Optional[int]) -> ItemMenu:
    """Entry format ``label`` only -- drop the definition/equation text."""
    rows = menu.entries if k is None else menu.entries[:k]
    return ItemMenu(
        item_id=menu.item_id, query_type=menu.query_type,
        query_string=menu.query_string, gold=menu.gold,
        entries=tuple(
            MenuEntry(id=e.id, label=e.label, description=None, rank=e.rank,
                      score=e.score, metadata=dict(e.metadata))
            for e in rows
        ),
    )


def reaction_equation_plus_ec(menu: ItemMenu, k: Optional[int]) -> ItemMenu:
    """Reaction entry format ``equation + EC`` (arm B2).

    The base shows the named-compound equation; this appends the candidate's
    EC where CONCORDIA supplied one.  An entry with no EC is unchanged rather
    than annotated "(no EC)", which would itself be a signal.
    """
    rows = menu.entries if k is None else menu.entries[:k]
    out = []
    for e in rows:
        ec = (e.metadata or {}).get("ec") or ""
        desc = e.description or ""
        if ec:
            desc = f"{desc}  [EC {ec}]" if desc else f"[EC {ec}]"
        out.append(
            MenuEntry(id=e.id, label=e.label, description=desc or None, rank=e.rank,
                      score=e.score, metadata=dict(e.metadata))
        )
    return ItemMenu(
        item_id=menu.item_id, query_type=menu.query_type,
        query_string=menu.query_string, entries=tuple(out), gold=menu.gold,
    )


def restore_ec_in_query(menu: ItemMenu, k: Optional[int], role_name: str = "") -> ItemMenu:
    """The EC-LEAK measurement (arm D2).

    The pilots' ``query_string`` is EC/TC-stripped; this puts the EC back, in
    the ``(EC n.n.n.n)`` form RAST writes, to measure how much November's
    results were inflated by the annotation naming its own answer.  It is a
    ONE-OFF measurement for the paper, not a candidate configuration, and it
    is only meaningful for the ``ec`` query type.

    The EC restored is the GOLD, which is what the unstripped role string
    contained -- so this arm is an upper bound on the leak, and must be
    reported as such rather than as an achievable accuracy.
    """
    if menu.query_type != "ec" or not menu.gold:
        return truncate(menu, k) if k is not None else menu
    ec = sorted(menu.gold)[0]
    q = f"{menu.query_string} (EC {ec_id(ec)})"
    rows = menu.entries if k is None else menu.entries[:k]
    return ItemMenu(
        item_id=menu.item_id, query_type=menu.query_type, query_string=q,
        entries=tuple(rows), gold=menu.gold,
    )


# ---------------------------------------------------------------------------
# spec-side overlays
# ---------------------------------------------------------------------------

DECLINE_TEXT = {
    "strict": (
        "\n\nDECLINE POLICY -- STRICT. Answer ONLY when the annotation "
        "unambiguously supports the assignment. If there is any real doubt, "
        "return an empty selection. A wrong assignment is worse than none."
    ),
    "calibrated": (
        "\n\nDECLINE POLICY -- CALIBRATED. Give your best supported answer "
        "together with an honest confidence. Decline only when the annotation "
        "carries no usable functional content at all."
    ),
    "forced": (
        "\n\nDECLINE POLICY -- FORCED CHOICE. You must select at least one "
        "entry. Declining is not permitted; if uncertain, choose the most "
        "defensible candidate and mark your confidence low."
    ),
}

GUIDELINE_TEXT = (
    "\n\nCURATION GUIDELINE. Apply these conventions:\n"
    "  - Assign the most specific term the annotation actually supports; a "
    "parent is preferable to a wrong leaf.\n"
    "  - A named SUBUNIT of a complex contributes to the complex's activity; "
    "do not assign the whole complex's function to one subunit.\n"
    "  - A TRANSPORTER moves a substrate and is not thereby an enzyme acting "
    "on it; transport is its own activity.\n"
    "  - 'Putative', 'probable' and 'family' qualifiers lower confidence; "
    "they do not change which term applies.\n"
    "  - Domain-of-unknown-function and hypothetical annotations carry no "
    "functional content."
)


def overlay_decline(spec_map: Dict[str, Any], level: str) -> Dict[str, Any]:
    """Append a decline policy to every role's system prompt."""
    if level not in DECLINE_TEXT:
        raise ValueError(f"unknown decline level {level!r}")
    out = copy.deepcopy(spec_map)
    for role in (out.get("roles") or {}):
        sysmsg = out["roles"][role].get("system") or ""
        out["roles"][role]["system"] = sysmsg + DECLINE_TEXT[level]
    return out


def overlay_guideline(spec_map: Dict[str, Any]) -> Dict[str, Any]:
    out = copy.deepcopy(spec_map)
    roles = out.get("roles") or {}
    if "proposer" in roles:
        roles["proposer"]["system"] = (roles["proposer"].get("system") or "") + GUIDELINE_TEXT
    return out


def overlay_ranked(spec_map: Dict[str, Any], n: int = 5) -> Dict[str, Any]:
    """Output shape RANKED top-*n* (arm C4).

    Changes the instruction AND the schema's ``maxItems``: asking for a ranked
    list while the schema caps the array at one would produce a schema-clean
    answer that silently discards the ranking, which is the same class of
    failure as ``ec_map@3``'s roll-ups needing a real menu entry rather than
    only permission in the prompt.
    """
    out = copy.deepcopy(spec_map)
    roles = out.get("roles") or {}
    prop = roles.get("proposer")
    if not prop:
        return out
    prop["system"] = (prop.get("system") or "") + (
        f"\n\nOUTPUT SHAPE -- RANKED. Return up to {n} candidates ORDERED "
        "most to least likely, best first. The order is part of your answer."
    )
    schema = prop.get("schema") or {}
    picked = ((schema.get("properties") or {}).get("picked") or {})
    if picked:
        picked["maxItems"] = n
        picked["minItems"] = 0
    return out


def overlay_few_shot(spec_map: Dict[str, Any], examples: Sequence[str]) -> Dict[str, Any]:
    """Few-shot (arm E1). Examples MUST come from tuning items only.

    The caller supplies rendered example text; this module will not read the
    pilots itself, so there is exactly one place -- the driver -- where the
    "tuning only, never test" rule has to hold, and :mod:`.gold` refuses the
    test set in code anyway.
    """
    out = copy.deepcopy(spec_map)
    roles = out.get("roles") or {}
    prop = roles.get("proposer")
    if not prop or not examples:
        return out
    block = "\n\nWORKED EXAMPLES (from tuning items):\n" + "\n".join(examples)
    prop["system"] = (prop.get("system") or "") + block
    return out


# ---------------------------------------------------------------------------
# the arm registry
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Arm:
    """One screen arm: a single declared deviation from :data:`BASE`."""

    name: str
    priority: int
    factor: str
    deviation: Mapping[str, Any]
    query_types: Tuple[str, ...] = ("ec", "go", "rxn")
    #: ``(menu, k) -> menu``.  ``None`` means "base menus, truncated to k".
    item_transform: Optional[str] = None
    #: ``(spec_map) -> spec_map``.  ``None`` means the base spec.
    spec_transform: Optional[str] = None
    k: Optional[int] = BASE_K
    no_llm: bool = False
    note: str = ""

    def as_dict(self) -> Dict[str, Any]:
        return {
            "arm": self.name, "priority": self.priority, "factor": self.factor,
            "deviation": dict(self.deviation), "query_types": list(self.query_types),
            "k": self.k, "no_llm": self.no_llm, "note": self.note,
        }


#: Priority-1 and priority-2 arms from design section 4.  ~18 arms, each a
#: single deviation from BASE.  ``base`` itself is included as the comparator
#: every other arm is measured against; it is not an extra factor.
ARMS: Tuple[Arm, ...] = (
    Arm("base", 0, "none", {}, note="the comparator; BASE exactly"),
    # --- C2 decline policy, 3 levels (base is calibrated) ---
    Arm("decline-strict", 1, "C2 decline", {"decline": "strict"},
        spec_transform="decline:strict"),
    Arm("decline-forced", 1, "C2 decline", {"decline": "forced"},
        spec_transform="decline:forced"),
    # --- C4 output shape ---
    Arm("output-ranked5", 1, "C4 output shape", {"output": "ranked5"},
        spec_transform="ranked:5",
        note="unlocks recall@k and MRR, the research plan's own metrics"),
    # --- A1/A2 menu size ---
    Arm("menu-none", 1, "A1/A2 menu size", {"k": 0}, k=0,
        spec_transform="open_answer",
        note="ec uses ec_map@1, which IS the no-menu spec"),
    Arm("menu-10", 1, "A2 menu size", {"k": 10}, k=10),
    Arm("menu-50", 1, "A2 menu size", {"k": 50}, k=50),
    # --- B5 oracle ---
    Arm("oracle-menu", 1, "B5 oracle", {"oracle": True},
        item_transform="inject_gold",
        note="separates retrieval failure from selection failure; the key "
             "reaction arm, since retriever recall@25 there is only 0.318"),
    # --- B2 entry format ---
    Arm("entry-label-only", 1, "B2 entry format", {"entry_format": "label"},
        item_transform="strip_definitions"),
    Arm("rxn-equation-plus-ec", 1, "B2 reaction format",
        {"entry_format": "equation+ec"}, query_types=("rxn",),
        item_transform="reaction_equation_plus_ec",
        note="November's reaction menus were called uninterpretable"),
    # --- E1 few-shot ---
    Arm("few-shot-5", 2, "E1 few-shot", {"few_shot": 5},
        spec_transform="few_shot:5",
        note="examples drawn ONLY from tuning items, never test"),
    # --- C1 guideline ---
    Arm("guideline-on", 2, "C1 guideline", {"guideline": True},
        spec_transform="guideline",
        note="subunits and transporters are the known failure classes"),
    # --- F5 free baseline ---
    Arm("vote-baseline", 2, "F5 aggregation", {"aggregation": "majority"},
        no_llm=True,
        note="computed from ballots already paid for; the meta must beat it"),
    # --- D2 leak measurement ---
    Arm("ec-left-in", 2, "D2 EC leak", {"ec_in_query": True},
        query_types=("ec",), item_transform="restore_ec_in_query",
        note="ONE-OFF measurement for the paper and an UPPER BOUND on the "
             "leak, not an achievable accuracy"),
)

ITEM_TRANSFORMS: Mapping[str, Callable[..., ItemMenu]] = {
    "inject_gold": inject_gold,
    "strip_definitions": strip_definitions,
    "reaction_equation_plus_ec": reaction_equation_plus_ec,
    "restore_ec_in_query": restore_ec_in_query,
}


def arm_by_name(name: str) -> Arm:
    for a in ARMS:
        if a.name == name:
            return a
    raise KeyError(f"no arm {name!r}; have {[a.name for a in ARMS]}")


def arm_count() -> Dict[str, int]:
    """How many arm x query-type cells the screen holds."""
    cells = sum(len(a.query_types) for a in ARMS)
    llm_cells = sum(len(a.query_types) for a in ARMS if not a.no_llm)
    return {
        "arms": len(ARMS),
        "cells": cells,
        "llm_cells": llm_cells,
        "free_no_llm_cells": cells - llm_cells,
    }


def apply_item_transform(arm: Arm, menu: ItemMenu) -> ItemMenu:
    """The menu this arm shows for one item."""
    if arm.item_transform is None:
        return truncate(menu, arm.k) if arm.k is not None else menu
    fn = ITEM_TRANSFORMS[arm.item_transform]
    return fn(menu, arm.k)
