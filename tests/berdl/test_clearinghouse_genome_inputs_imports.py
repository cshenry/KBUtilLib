"""lw-15 F3: the two lazy ``KBDLServiceUtils`` imports in genome_inputs resolve.

Both imports sit inside function bodies, so importing the module never ran them
and a wrong relative-import depth (``..external`` instead of ``...external``)
shipped unnoticed. These tests EXECUTE each import line, by calling the
function with no ``client=`` and a stand-in module registered under the one
name that is correct: ``kbutillib.domains.external.kbdl_service_utils``.
"""

from __future__ import annotations

import sys
import types

import pytest

from kbutillib.domains.kbase.berdl import clearinghouse_genome_inputs as gi

_REAL_NAME = "kbutillib.domains.external.kbdl_service_utils"
_WRONG_NAME = "kbutillib.domains.kbase.external.kbdl_service_utils"


class _FakeClient:
    constructed = 0

    def __init__(self) -> None:
        type(self).constructed += 1

    def download_object(self, object_id, target):  # pragma: no cover - not reached
        raise AssertionError("no ids were asked for")

    def get_job_result(self, job_id):  # pragma: no cover - not reached
        raise AssertionError("no jobs were asked for")


@pytest.fixture()
def fake_service_module(monkeypatch):
    module = types.ModuleType(_REAL_NAME)
    module.KBDLServiceUtils = _FakeClient
    monkeypatch.setitem(sys.modules, _REAL_NAME, module)
    monkeypatch.delitem(sys.modules, _WRONG_NAME, raising=False)
    _FakeClient.constructed = 0
    return module


def test_the_real_module_exists_and_the_wrong_one_does_not():
    import importlib

    assert importlib.util.find_spec(_REAL_NAME) is not None
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module(_WRONG_NAME)


def test_fetch_genome_objects_resolves_its_client_import(fake_service_module, tmp_path):
    assert gi.fetch_genome_objects([], tmp_path) == {}
    assert _FakeClient.constructed == 1


def test_live_results_for_prefix_resolves_its_client_import(fake_service_module, tmp_path):
    ledger = tmp_path / "ledger.jsonl"
    ledger.write_text(
        '{"job_type": "KBDLGenomeAnnotation", "locus_prefix": "P", "job_id": "j1"}\n',
        encoding="utf-8",
    )

    class _Client(_FakeClient):
        def get_job_result(self, job_id):
            return {"job": job_id}

    fake_service_module.KBDLServiceUtils = _Client
    assert gi.live_results_for_prefix("P", ledger_path=ledger) == [("j1", {"job": "j1"})]
