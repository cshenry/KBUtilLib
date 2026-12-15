"""Template-targeted reaction matching (ModelStandardizationUtils.match_model_reactions_to_template).

Fixture chemistry (tests/fixtures/dict_biochem.py):

* rxn00248  malate + NAD   <=> oaa + NADH + H+   (the exact database match for MDH)
* rxn90248  malate + NAD   <=> oaa + NADH        (same core, no H+)
* rxn00249  malate + NADP  <=> oaa + NADPH + H+  (cofactor variant)

The template decides which of these a model may use.  The matcher must rank
template reactions, flag which one is the exact database match, and never let
that flag alone exclude an equivalent template alternative.
"""
from __future__ import annotations

import copy

import pytest

from tests.conftest import require_model_stack

require_model_stack()

import cobra  # noqa: E402

from kbutillib.domains.biochem import ms_biochem_utils as mbu  # noqa: E402
from kbutillib.domains.modeling.model_standardization_utils import (  # noqa: E402
    TEMPLATE_MATCH_SCORING,
    ModelStandardizationUtils,
)
from tests.fixtures.dict_biochem import make_dict_biochem, make_template  # noqa: E402

pytestmark = pytest.mark.kbu_model


@pytest.fixture
def matcher(monkeypatch):
    """ModelStandardizationUtils on its own (no KBModelUtils mix-in) over the dict-of-dicts fixture."""
    monkeypatch.setattr(mbu, "load_modelseed_biochem", lambda path: make_dict_biochem())
    return ModelStandardizationUtils(config_file=False, token_file=None, kbase_token_file=None,
                                     modelseed_db_path="/not/used")


def _met(mid, name, seed, comp="c"):
    met = cobra.Metabolite(mid, name=name, compartment=comp)
    # cobra JSON models carry annotations as LISTS; the matcher used to read only sets
    met.annotation = {"seed.compound": [seed]}
    return met


def _mdh_model(ec="1.1.1.37", name="Malate dehydrogenase"):
    model = cobra.Model("toy")
    m = {k: _met(*v) for k, v in {
        "mal": ("mal__L_c", "L-Malate", "cpd00130"),
        "nad": ("nad_c", "NAD", "cpd00003"),
        "nadh": ("nadh_c", "NADH", "cpd00004"),
        "oaa": ("oaa_c", "Oxaloacetate", "cpd00032"),
        "h": ("h_c", "H+", "cpd00067"),
    }.items()}
    rxn = cobra.Reaction("MDH", name=name, lower_bound=-1000, upper_bound=1000)
    rxn.add_metabolites({m["mal"]: -1, m["nad"]: -1, m["nadh"]: 1, m["oaa"]: 1, m["h"]: 1})
    rxn.annotation = {"bigg.reaction": ["MDH"], "ec-code": [ec]}
    model.add_reactions([rxn])
    return model


def _candidates(result, rid="MDH"):
    return result["reactions"][rid]["candidates"]


def test_template_alternative_when_exact_match_is_not_in_template(matcher):
    # template-only list (include_offtemplate=False): the NADP enzyme is the best template reaction
    template = make_template(["rxn00249", "rxn00148"])
    result = matcher.match_model_reactions_to_template(_mdh_model(), template, include_offtemplate=False)
    rec = result["reactions"]["MDH"]
    assert "rxn00248" in rec["exact_db_matches"]
    assert rec["exact_db_in_template"] == []
    assert all(c["in_template"] for c in rec["candidates"])
    top = rec["candidates"][0]
    assert top["template_reaction_id"] == "rxn00249_c"
    assert top["match_class"] == "template_alternative" and not top["is_exact_db_match"]
    assert any("cofactor variant NAD(P)H" in r for r in top["reasons"])
    assert top["components"]["equation"] == pytest.approx(0.875)  # 2 exact + 2 cofactor swaps of 4


def test_offtemplate_exact_match_is_listed_and_wins_when_clearly_better(matcher):
    # Default: the exact database match rxn00248 is NOT in the template but is still ranked,
    # flagged off-template and penalised -- and it is clearly better than the NADP enzyme,
    # so the list says "no template equivalent" instead of mapping MDH onto rxn00249.
    template = make_template(["rxn00249", "rxn00148"])
    penalty = TEMPLATE_MATCH_SCORING["offtemplate_reaction_penalty"]
    for hide in (False, True):
        cands = _candidates(matcher.match_model_reactions_to_template(
            _mdh_model(), template, hide_reaction_xrefs=hide))
        top = cands[0]
        assert top["reaction_id"] == "rxn00248" and top["template_reaction_id"] is None
        assert top["in_template"] is False
        assert top["match_class"] == "offtemplate_exact_db_match"
        assert top["penalty"] == penalty and top["score"] == pytest.approx(top["raw_score"] - penalty)
        assert any(r.startswith("not in the template") for r in top["reasons"])
        # rxn90248 (same chemistry without the proton) is also an off-template exact match;
        # the best template reaction follows them, still in the list
        assert [c["reaction_id"] for c in cands] == ["rxn00248", "rxn90248", "rxn00249_c"]
        assert cands[2]["in_template"] is True and cands[2]["match_class"] == "template_alternative"


def test_offtemplate_penalty_keeps_a_template_equivalent_first(matcher):
    # rxn90248 (in the template) is the same chemistry as the off-template exact match rxn00248
    # apart from the proton.  Off-template advantage = 0.5 (H+ balance) < penalty 2.0, so the
    # template equivalent ranks first; with the penalty set to 0 the off-template reaction wins.
    template = make_template(["rxn90248", "rxn00249"])
    scoring = copy.deepcopy(TEMPLATE_MATCH_SCORING)
    scoring["weights"]["name"] = 0.0  # the model name matches only rxn00248's synonym
    cands = _candidates(matcher.match_model_reactions_to_template(
        _mdh_model(), template, hide_reaction_xrefs=True, scoring=scoring))
    assert cands[0]["reaction_id"] == "rxn90248_c" and cands[0]["in_template"]
    off = next(c for c in cands if c["reaction_id"] == "rxn00248")
    assert off["raw_score"] - cands[0]["raw_score"] == pytest.approx(0.5)
    scoring["offtemplate_reaction_penalty"] = 0.0
    cands = _candidates(matcher.match_model_reactions_to_template(
        _mdh_model(), template, hide_reaction_xrefs=True, scoring=scoring))
    assert cands[0]["reaction_id"] == "rxn00248" and not cands[0]["in_template"]


def test_obsolete_reactions_are_not_offtemplate_candidates(matcher):
    # PYK's database matches are rxn00148 and its obsolete twin rxn20509; with neither in the
    # template only the live one may appear as an off-template candidate.
    model = cobra.Model("toy")
    m = {k: _met(*v) for k, v in {
        "atp": ("atp_c", "ATP", "cpd00002"), "pyr": ("pyr_c", "Pyruvate", "cpd00020"),
        "adp": ("adp_c", "ADP", "cpd00008"), "pep": ("pep_c", "Phosphoenolpyruvate", "cpd00061"),
        "h": ("h_c", "H+", "cpd00067")}.items()}
    rxn = cobra.Reaction("PYK", name="Pyruvate kinase", lower_bound=0, upper_bound=1000)
    rxn.add_metabolites({m["adp"]: -1, m["pep"]: -1, m["h"]: -1, m["atp"]: 1, m["pyr"]: 1})
    rxn.annotation = {"bigg.reaction": ["PYK"], "ec-code": ["2.7.1.40"]}
    model.add_reactions([rxn])
    rec = matcher.match_model_reactions_to_template(model, make_template(["rxn00249"]))["reactions"]["PYK"]
    ids = [c["reaction_id"] for c in rec["candidates"]]
    assert "rxn00148" in ids and "rxn20509" not in ids


def test_exact_match_and_alternatives_are_ranked_together(matcher):
    template = make_template(["rxn00248", "rxn90248", "rxn00249"])
    cands = _candidates(matcher.match_model_reactions_to_template(_mdh_model(), template))
    by_id = {c["template_reaction_id"]: c for c in cands}
    assert set(by_id) >= {"rxn00248_c", "rxn90248_c", "rxn00249_c"}
    assert cands[0]["template_reaction_id"] == "rxn00248_c"
    assert cands[0]["match_class"] == "exact_db_match"
    assert any(r.startswith("alias MDH") for r in cands[0]["reasons"])
    # same core chemistry, no H+: still an exact database match (net H+ is ignored) but ranked
    # below the identically balanced one, with the H+ difference stated
    assert by_id["rxn90248_c"]["is_exact_db_match"]
    assert any(r.startswith("H+ differs") for r in by_id["rxn90248_c"]["reasons"])
    # the cofactor variant is present, flagged as an alternative
    assert by_id["rxn00249_c"]["match_class"] == "template_alternative"
    assert [c["rank"] for c in cands] == list(range(1, len(cands) + 1))


def test_exact_database_match_does_not_automatically_win(matcher):
    # Aliases hidden; the model's EC and name belong to the NADP enzyme while its equation is
    # written with NAD.  The template alternative carries more total evidence than the exact
    # match (exact: 10 eq + 1 H+ + 1 H2O + 1 exact + 2 third-level EC = 15; alternative:
    # 8.75 eq + 1 + 1 + 4 full EC + 2 name = 16.75) and must outrank it.
    template = make_template(["rxn00248", "rxn00249"])
    cands = _candidates(matcher.match_model_reactions_to_template(
        _mdh_model(ec="1.1.1.82", name="malate dehydrogenase (NADP+)"), template,
        hide_reaction_xrefs=True))
    assert cands[0]["template_reaction_id"] == "rxn00249_c"
    assert cands[1]["template_reaction_id"] == "rxn00248_c" and cands[1]["is_exact_db_match"]


def test_scoring_weights_are_live(matcher):
    template = make_template(["rxn00248", "rxn00249"])
    scoring = copy.deepcopy(TEMPLATE_MATCH_SCORING)
    scoring["weights"]["ec"] = 0.0
    scoring["weights"]["name"] = 0.0
    cands = _candidates(matcher.match_model_reactions_to_template(
        _mdh_model(ec="1.1.1.82", name="malate dehydrogenase (NADP+)"), template,
        hide_reaction_xrefs=True, scoring=scoring))
    assert cands[0]["template_reaction_id"] == "rxn00248_c"


def test_hidden_xrefs_remove_identifier_evidence(matcher):
    template = make_template(["rxn00248", "rxn00249"])
    full = _candidates(matcher.match_model_reactions_to_template(_mdh_model(), template))
    hidden = _candidates(matcher.match_model_reactions_to_template(
        _mdh_model(), template, hide_reaction_xrefs=True))
    assert full[0]["components"]["identifier"] == 1.0
    assert all(c["components"]["identifier"] == 0.0 for c in hidden)
    assert hidden[0]["template_reaction_id"] == "rxn00248_c"  # chemistry alone still finds it


def test_top_k_and_dataframe(matcher):
    template = make_template(["rxn00248", "rxn90248", "rxn00249", "rxn00148"])
    result = matcher.match_model_reactions_to_template(_mdh_model(), template, top_k=2)
    assert len(_candidates(result)) == 2
    df = result["df"]
    assert list(df["rank"]) == [1, 2]
    assert {"match_class", "is_exact_db_match", "equation_score", "reasons",
            "in_template", "raw_score", "penalty"} <= set(df.columns)


def test_compound_matching_reads_list_annotations(matcher):
    model = cobra.Model("toy")
    met = cobra.Metabolite("xyz_c", name="unknown thing", compartment="c")
    met.annotation = {"seed.compound": ["cpd00130"]}
    model.add_metabolites([met])
    hits = matcher.match_model_compounds_to_db(model, make_template(["rxn00248"]),
                                               create_dataframe=False, filter_based_on_template=False)
    assert "cpd00130" in hits["matches"]["xyz_c"]


def test_compound_offtemplate_fallback_is_optional(matcher):
    template = make_template(["rxn00148"])  # no malate in this template
    model = _mdh_model()
    kept = matcher.match_model_compounds_to_db(model, template, create_dataframe=False)
    dropped = matcher.match_model_compounds_to_db(model, template, create_dataframe=False,
                                                  keep_offtemplate_hits=False)
    assert "cpd00130" in kept["matches"]["mal__L_c"]  # historical keep-everything fallback
    assert dropped["matches"]["mal__L_c"] == {}


def test_offtemplate_compound_hits_are_kept_with_a_penalty(matcher):
    template = make_template(["rxn00148"])  # no malate in this template
    hits = matcher.match_model_compounds_to_db(_mdh_model(), template, offtemplate_penalty=5.0)
    mal = hits["matches"]["mal__L_c"]["cpd00130"]  # kept although filter_based_on_template=True
    assert mal["in_template"] is False
    assert mal["adjusted_score"] == mal["score"] - 5.0
    assert {"hit in template", "adjusted score"} <= set(hits["df"].columns)


def test_compound_candidates_rank_offtemplate_hits_with_the_penalty():
    rank = ModelStandardizationUtils._compound_candidates
    hits = {"cpdA": {"score": 20, "identifier_hits": {"x": 1}},   # off-template
            "cpdB": {"score": 18, "identifier_hits": {"y": 1}}}   # in the template
    assert rank(hits, True, {"cpdB"}, 5.0) == ["cpdB", "cpdA"]   # 15 vs 18: template first
    hits["cpdA"]["score"] = 30                                     # one more identifier hit
    assert rank(hits, True, {"cpdB"}, 5.0) == ["cpdA", "cpdB"]   # 25 vs 18: kept and first
    assert rank(hits, True) == ["cpdA", "cpdB"]                    # no template: plain score


def _pi_diffusion_model():
    model = cobra.Model("toy")
    pi_e, pi_c = _met("pi_e", "Phosphate", "cpd00009", "e"), _met("pi_c", "Phosphate", "cpd00009")
    rxn = cobra.Reaction("PIt", name="Phosphate transport", lower_bound=-1000, upper_bound=1000)
    rxn.add_metabolites({pi_e: -1, pi_c: 1})
    model.add_reactions([rxn])
    return model


def test_charge_balanced_transporters_are_preferred_over_diffusion(matcher):
    # The model writes phosphate (-2) as diffusion.  All three template transporters have the
    # same core; charge balance ranks them 2 H+ (moves 0) > 1 H+ (moves -1) > diffusion (moves -2),
    # although diffusion is the exact database match (17 vs 15.5 + 4 * 0.5 = 17.5).
    template = make_template(["rxn90009", "rxn05312", "rxn90010"])
    cands = _candidates(matcher.match_model_reactions_to_template(
        _pi_diffusion_model(), template, hide_reaction_xrefs=True), "PIt")
    by_id = {c["reaction_id"]: c for c in cands}
    assert by_id["rxn90010_c"]["components"]["charge_balance"] == pytest.approx(1.0)
    assert by_id["rxn05312_c"]["components"]["charge_balance"] == pytest.approx(0.5)
    assert by_id["rxn90009_c"]["components"]["charge_balance"] == pytest.approx(0.0)
    assert [c["reaction_id"] for c in cands[:3]] == ["rxn90010_c", "rxn05312_c", "rxn90009_c"]
    assert any(r.startswith("charge-balanced transport") for r in cands[0]["reasons"])
    assert any(r.startswith("charged species moved without charge balance")
               for r in by_id["rxn90009_c"]["reasons"])


def test_charge_balanced_template_transporter_beats_offtemplate_diffusion(matcher):
    # Diffusion is the exact database match but is off the template; the 1-H+ symporter in the
    # template wins by 2.5 (penalty 2 + charge credit 4 * 0.5 against exact 1 + H+ balance 0.5) ...
    template = make_template(["rxn05312"])
    cands = _candidates(matcher.match_model_reactions_to_template(
        _pi_diffusion_model(), template, hide_reaction_xrefs=True), "PIt")
    assert cands[0]["reaction_id"] == "rxn05312_c"
    off = next(c for c in cands if c["reaction_id"] == "rxn90009")
    assert off["match_class"] == "offtemplate_exact_db_match"
    assert cands[0]["score"] - off["score"] == pytest.approx(2.5)
    # ... and with the charge weight at 0 the gap is just penalty - (exact + H+ balance) = 0.5
    scoring = copy.deepcopy(TEMPLATE_MATCH_SCORING)
    scoring["weights"]["charge_balance"] = 0.0
    cands = _candidates(matcher.match_model_reactions_to_template(
        _pi_diffusion_model(), template, hide_reaction_xrefs=True, scoring=scoring), "PIt")
    off = next(c for c in cands if c["reaction_id"] == "rxn90009")
    assert cands[0]["score"] - off["score"] == pytest.approx(0.5)


def test_charge_balance_does_not_apply_to_neutral_or_coupled_reactions():
    from kbutillib.domains.modeling.model_standardization_utils import transport_charge_balance
    charge = {"cpd00067": 1, "cpd00009": -2, "cpd00035": 0, "cpd00002": -3, "cpd00008": -2}.get
    # neutral species (alanine) moved: rule does not apply
    assert transport_charge_balance({}, {"cpd00035": 1, "cpd00067": 1}, charge)[0] is None
    # coupled to chemistry (ATP -> ADP, an ABC transporter): rule does not apply
    assert transport_charge_balance({"cpd00002": -1, "cpd00008": 1}, {"cpd00009": 1}, charge)[0] is None
    # not a transport
    assert transport_charge_balance({"cpd00009": 1}, {}, charge)[0] is None
    # Na+/H+-style antiport of two charged species with net 0
    assert transport_charge_balance({}, {"cpd00067": 1, "cpd00009": 0.5}, charge)[0] == 1.0


def test_charge_balance_is_not_scored_when_the_model_states_its_coupling(matcher):
    # The model co-transports phosphate with 1 H+.  It is not diffusion, so charge balance is not
    # scored: the exact 1-H+ symporter stays first rather than losing to the 2-H+ one.
    model = cobra.Model("toy")
    pi_e, pi_c = _met("pi_e", "Phosphate", "cpd00009", "e"), _met("pi_c", "Phosphate", "cpd00009")
    h_e, h_c = _met("h_e", "H+", "cpd00067", "e"), _met("h_c", "H+", "cpd00067")
    rxn = cobra.Reaction("PIt2", name="Phosphate transport", lower_bound=-1000, upper_bound=1000)
    rxn.add_metabolites({pi_e: -1, h_e: -1, pi_c: 1, h_c: 1})
    model.add_reactions([rxn])
    cands = _candidates(matcher.match_model_reactions_to_template(
        model, make_template(["rxn05312", "rxn90010", "rxn90009"]), hide_reaction_xrefs=True), "PIt2")
    assert all(c["components"]["charge_balance"] is None for c in cands)
    assert cands[0]["reaction_id"] == "rxn05312_c" and cands[0]["is_exact_db_match"]


def test_charge_balance_is_not_scored_for_outer_membrane_steps(matcher):
    model = cobra.Model("toy")
    pi_e, pi_p = _met("pi_e", "Phosphate", "cpd00009", "e"), _met("pi_p", "Phosphate", "cpd00009", "p")
    rxn = cobra.Reaction("PItex", name="Phosphate transport (outer membrane)", lower_bound=-1000, upper_bound=1000)
    rxn.add_metabolites({pi_e: -1, pi_p: 1})
    model.add_reactions([rxn])
    cands = _candidates(matcher.match_model_reactions_to_template(
        model, make_template(["rxn90009", "rxn90010"]), hide_reaction_xrefs=True), "PItex")
    assert all(c["components"]["charge_balance"] is None for c in cands)
    assert cands[0]["reaction_id"] == "rxn90009_c"  # diffusion stays first across the outer membrane
