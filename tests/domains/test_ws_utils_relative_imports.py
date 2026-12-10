"""Regression tests for two misplaced relative imports in
``domains/kbase/kb_ws_utils.py`` and for ``create_narrative``'s response
parsing (found in a live run on 2026-12-10).

They live outside ``tests/kbase/`` on purpose: every test under that folder
inherits the ``kbase`` keyword and is skipped unless KBASE_LIVE_TESTS=1, and CI
ignores tests/kbase/test_kb_narrative_provenance.py outright -- which is how
both bugs shipped. These use fakes only; nothing touches the network.
"""

from __future__ import annotations

import ast
import importlib.util
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from kbutillib.domains.kbase import kb_ws_utils as mod
from kbutillib.domains.kbase.kb_ws_utils import KBWSUtilsImpl


def _impl() -> KBWSUtilsImpl:
    impl = KBWSUtilsImpl.__new__(KBWSUtilsImpl)  # no env, no network
    impl.kb_version = "prod"
    impl._narrative_service = None
    impl.get_token = lambda namespace="kbase": "fake-token"
    return impl


def test_every_relative_import_in_kb_ws_utils_resolves():
    """Resolve each ``from .x``/``from ...x`` import against the real package,
    including the ones made inside functions."""
    tree = ast.parse(Path(mod.__file__).read_text())
    bad = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.level:
            name = "." * node.level + (node.module or "")
            try:
                spec = importlib.util.find_spec(name, package=mod.__package__)
            except ModuleNotFoundError:
                spec = None
            if spec is None:
                bad.append(f"line {node.lineno}: {name}")
    assert bad == []


def test_narrative_service_client_import_path():
    impl = _impl()
    with patch("kbutillib.installed_clients.NarrativeServiceClient.NarrativeService") as cls:
        client = impl._narrative_service_client()
    assert client is cls.return_value


def _created(result):
    impl = _impl()
    impl._narrative_service = MagicMock()
    impl._narrative_service.create_new_narrative.return_value = result
    return impl.create_narrative(title="t")


def test_create_narrative_reads_spec_shaped_mappings():
    """NarrativeService.spec: WorkspaceInfo and ObjectInfo are structures."""
    result = {
        "workspaceInfo": {"id": 280168, "name": "u:narrative_1", "owner": "u", "globalread": "n"},
        "narrativeInfo": {"id": 1, "name": "Narrative.1", "type": "KBaseNarrative.Narrative-4.0",
                          "version": 1, "wsid": 280168, "ref": "280168/1/1"},
    }
    assert _created(result) == "280168/1"


def test_create_narrative_falls_back_to_narrative_wsid():
    result = {"narrativeInfo": {"id": 3, "wsid": 55}}
    assert _created(result) == "55/3"


def test_create_narrative_still_accepts_tuples():
    result = {"workspaceInfo": [1400, "new_ws"],
              "narrativeInfo": [77, "Narrative", "KBaseNarrative.Narrative-4.0", "date", 1, "user", 1400]}
    assert _created(result) == "1400/77"


def test_create_narrative_rejects_unusable_reply():
    with pytest.raises(RuntimeError, match="narrativeInfo"):
        _created({"workspaceInfo": {"id": 1}, "narrativeInfo": {}})
    with pytest.raises(RuntimeError, match="neither workspaceInfo"):
        _created({"narrativeInfo": {"id": 2}})


def test_append_app_run_audit_job_store_import(tmp_path):
    """The audit renderer imports JobStore at call time; with no job_store
    injected it must construct the real one rather than fail to import."""
    impl = _impl()
    impl.ws_get_objects = MagicMock(return_value={"data": [{
        "info": [9, "Narrative.1", "KBaseNarrative.Narrative-4.0", "d", 1, "u", 500],
        "data": {"cells": [{"cell_type": "markdown", "source": "intro", "metadata": {}}],
                 "metadata": {}},
    }]})
    ws = MagicMock()
    ws.save_objects.return_value = [[9, "Narrative.1", "KBaseNarrative.Narrative-4.0", "d", 2, "u", 500]]
    impl.ws_client = lambda: ws
    with patch("kbutillib.kb_job_utils.store.JobStore") as store_cls:
        store_cls.return_value.list_by_workspace.return_value = []
        ref = impl.append_app_run_audit("500/9", 500)
    store_cls.assert_called_once_with()
    assert ref == "500/9/2"
