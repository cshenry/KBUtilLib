"""The dict-of-dicts biochemistry adapter and the MSBiochemUtils/Impl consolidation.

modelseedpy's flat-TSV loader (``from_local_old``) returns ``compounds`` and
``reactions`` as ``{id: {column: value}}`` dicts.  Every index in
ms_biochem_utils iterated them as objects and crashed with
``AttributeError: 'str' object has no attribute 'is_obsolete'``.  These tests
pin the crash, then show the load-time adapter makes every index and search
run on that shape.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from tests.conftest import require_model_stack

require_model_stack()

from cobra.core.dictlist import DictList  # noqa: E402

from kbutillib.domains.biochem import ms_biochem_utils as mbu  # noqa: E402
from tests.fixtures.dict_biochem import make_dict_biochem  # noqa: E402

pytestmark = pytest.mark.kbu_model

_ENV = SimpleNamespace(get_config=lambda *a, **k: None, get_data_path=lambda *a, **k: None)


@pytest.fixture
def biochem(monkeypatch):
    """MSBiochemUtilsImpl whose database load returns the dict-of-dicts fixture."""
    monkeypatch.setattr(mbu, "load_modelseed_biochem", lambda path: make_dict_biochem())
    obj = mbu.MSBiochemUtilsImpl(_ENV, modelseed_db_path="/not/used")
    assert obj.available, obj.unavailable_reason
    return obj


def test_unadapted_dict_of_dicts_reproduces_the_crash(biochem):
    biochem._biochem_db = make_dict_biochem()
    biochem._identifier_hash = None
    with pytest.raises(AttributeError, match="is_obsolete"):
        biochem.identifier_hash


def test_adapter_runs_once_at_load(biochem):
    db = biochem.biochem_db
    assert isinstance(db, mbu.AdaptedBiochemDB)
    assert isinstance(db.compounds, DictList) and isinstance(db.reactions, DictList)
    assert mbu.adapt_biochem_db(db) is db
    # attributes the adapter does not model are forwarded to the wrapped object
    assert db.compound_aliases["cpd00002"] == {"MetaCyc": {"ATP"}}


def test_dictlist_shape_passes_through_unchanged():
    db = SimpleNamespace(compounds=DictList(), reactions=DictList())
    assert not mbu.is_dict_of_dicts_biochem(db)
    assert mbu.adapt_biochem_db(db) is db


def test_adapted_compound_fields(biochem):
    db = biochem.biochem_db
    water = db.compounds.get_by_id("cpd00001")
    assert water.name == "H2O" and water.formula == "H2O" and water.charge == 0
    assert water.is_obsolete is False
    assert "Water" in water.names  # from the 'Name:' alias block
    assert water.annotation["BiGG"] == {"h2o"}
    assert "InChIKey" not in water.annotation  # NaN cells are dropped
    assert db.compounds.get_by_id("cpd00002").annotation["MetaCyc"] == {"ATP"}  # compound_aliases merged
    assert db.compounds.get_by_id("cpd99999").is_obsolete is True


def test_adapted_reaction_fields(biochem):
    db = biochem.biochem_db
    pyk = db.reactions.get_by_id("rxn00148")
    assert {m.id: c for m, c in pyk.metabolites.items()} == {
        "cpd00002_0": -1, "cpd00020_0": -1, "cpd00008_0": 1, "cpd00061_0": 1, "cpd00067_0": 1}
    assert (pyk.lower_bound, pyk.upper_bound) == (-1000, 0)
    assert pyk.annotation["ec-code"] == {"2.7.1.40"}
    assert pyk.annotation["BiGG"] == {"PYK"}
    assert pyk.annotation["MetaCyc"] == {"PEPDEPHOS-RXN"}  # reaction_aliases merged
    assert "pyruvate kinase" in pyk.names
    assert "cpd00002_0" in pyk.build_reaction_string()
    assert "ATP" in pyk.build_reaction_string(use_metabolite_names=True)
    twin = db.reactions.get_by_id("rxn20509")
    assert twin.is_obsolete is True and twin.linked_reactions == ["rxn00148"]
    assert biochem.reaction_directionality_from_bounds(pyk) == "reverse"


def test_every_index_builds_on_the_adapted_shape(biochem):
    ids = biochem.identifier_hash
    assert set(ids["atp"]["ids"]) == {"cpd00002"}
    assert all("cpd99999" not in v["ids"] for v in ids.values())  # obsolete compounds skipped
    rxn_ids = biochem.rxn_identifier_hash
    assert "rxn00148" in rxn_ids["pyk"]["ids"]
    assert "rxn00148" in rxn_ids["2.7.1.40"]["ids"]
    assert "rxn00148" in rxn_ids["2.7.1"]["ids"]
    assert "rxn20509" not in rxn_ids.get("pyk2", {"ids": []})["ids"]  # obsolete reactions skipped
    stoich = biochem.rxn_stoichiometry_hash
    assert stoich["rxn_hash"]["rxn00248"]["metabolite_hash"]["cpd00130"] == -1
    assert stoich["proton_stoichiometry"]["rxn00248"] == 1
    assert biochem.element_hashes["cpd_elements"]["cpd00130"] == {"C": 4, "H": 4, "O": 5}
    assert biochem.structure_hash == {}


def test_searches_run_on_the_adapted_shape(biochem):
    cpd_hits = biochem.search_compounds(query_identifiers=["mal__L"], query_formula="C4H4O5")
    assert "cpd00130" in cpd_hits
    assert cpd_hits["cpd00130"]["formula_hits"]
    rxn_hits = biochem.search_reactions(query_identifiers=["PYK"], query_ec=["2.7.1.40"], cpd_hits={})
    assert "rxn00148" in rxn_hits
    assert rxn_hits["rxn00148"]["score"] >= 18
    assert biochem.get_reaction_by_id("rxn00148").id == "rxn00148"
    assert biochem.get_compound_by_id("nope") is None


def test_impl_and_legacy_share_one_definition():
    shared = ["identifier_hash", "rxn_identifier_hash", "rxn_stoichiometry_hash", "structure_hash",
              "element_hashes", "_standardize_string", "search_reactions", "check_reaction_balance",
              "can_fix_with_protons", "normalize_compound_name", "_ensure_database_available"]
    for name in shared:
        assert mbu.MSBiochemUtilsImpl.__dict__[name] is mbu.MSBiochemUtils.__dict__[name], name
    # deliberately distinct: the composition class uses the canonical model_helpers._parse_id
    assert mbu.MSBiochemUtilsImpl.__dict__["_parse_id"] is not mbu.MSBiochemUtils.__dict__["_parse_id"]
