"""Reconstructed models carry source, source_id and type (they were saved as "")."""
import inspect

import pytest

from kbutillib.domains.modeling import ms_reconstruction_utils as mru
from kbutillib.domains.modeling.ms_reconstruction_utils import (
    MODEL_SOURCE,
    MODEL_TYPE,
    set_reconstruction_fields,
)


class _Model:
    """Stand-in with FBAModel's three properties, which read "" when unset."""

    source = source_id = model_type = ""


def test_fields_are_filled():
    m = set_reconstruction_fields(_Model(), "Ecoli.mdl")
    assert (m.source, m.source_id, m.model_type) == (MODEL_SOURCE, "Ecoli.mdl", MODEL_TYPE)


def test_values_already_set_are_kept():
    m = _Model()
    m.source, m.source_id, m.model_type = "KBase Central Store", "iJO1366", "Curated"
    set_reconstruction_fields(m, "Ecoli.mdl")
    assert (m.source, m.source_id, m.model_type) == ("KBase Central Store", "iJO1366", "Curated")


def test_build_metabolic_models_calls_it():
    src = inspect.getsource(mru.MSReconstructionUtils.build_metabolic_models)
    assert "set_reconstruction_fields(mdlutl.model, gid + suffix)" in src


def test_real_fbamodel_built_like_build_metabolic_models():
    FBAModel = pytest.importorskip("cobrakbase.core.kbasefba").FBAModel
    m = FBAModel({"id": "Ecoli", "name": "Escherichia coli"})
    assert (m.source, m.source_id, m.model_type) == ("", "", "")   # the bug: all empty
    set_reconstruction_fields(m, "Ecoli.mdl")
    assert (m.source, m.source_id, m.model_type) == (MODEL_SOURCE, "Ecoli.mdl", MODEL_TYPE)
