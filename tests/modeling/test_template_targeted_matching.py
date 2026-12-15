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
    template = make_template(["rxn00249", "rxn00148"])
    result = matcher.match_model_reactions_to_template(_mdh_model(), template)
    rec = result["reactions"]["MDH"]
    assert "rxn00248" in rec["exact_db_matches"]
    assert rec["exact_db_in_template"] == []
    top = rec["candidates"][0]
    assert top["template_reaction_id"] == "rxn00249_c"
    assert top["match_class"] == "template_alternative" and not top["is_exact_db_match"]
    assert any("cofactor variant NAD(P)H" in r for r in top["reasons"])
    assert top["components"]["equation"] == pytest.approx(0.875)  # 2 exact + 2 cofactor swaps of 4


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
    assert {"match_class", "is_exact_db_match", "equation_score", "reasons"} <= set(df.columns)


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
