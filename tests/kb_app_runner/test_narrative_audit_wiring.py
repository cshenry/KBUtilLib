"""Offline regression tests for the Narrative-provenance wiring (runs in CI).

tests/kbase/ is skipped unless KBASE_LIVE_TESTS=1 (its directory name is a pytest
keyword), so the mocked provenance suite there never ran in CI. These three checks
live here so CI catches the regressions they guard:

1. append_app_run_audit's JobStore import resolves after the domains/ reorg;
2. a legacy KBWSUtils works as AppRunner's ``ws`` (it delegates to KBWSUtilsImpl);
3. audit_callback renders from the runner's OWN ledger, not the default one.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from kbutillib.kb_job_utils.state import JobRecord, JobState
from kbutillib.kb_job_utils.store import JobStore


def _impl(fake_ws):
    from kbutillib.core.shared_env_utils import SharedEnvUtils
    from kbutillib.domains.kbase.kb_ws_utils import KBWSUtilsImpl

    env = MagicMock(spec=SharedEnvUtils)
    env.get_token.return_value = "fake-token"
    with patch("kbutillib.domains.kbase.kb_ws_utils.Workspace", return_value=fake_ws), \
            patch("kbutillib.domains.kbase.kb_ws_utils.HandleService"):
        return KBWSUtilsImpl(env)


def test_append_app_run_audit_renders_from_a_ledger(tmp_path):
    store = JobStore(db_path=tmp_path / "ledger.db")
    store.upsert(JobRecord(job_id="job-1", method="mod.run", state=JobState.COMPLETED, workspace_id=42,
                           params={"app_id": "mod/run", "params": [{}]}))
    fake_ws = MagicMock()
    fake_ws.get_objects2.return_value = {"data": [{
        "info": [7, "Narrative.1", "KBaseNarrative.Narrative-4.0", "", 3, "u", 42, "", "", 0, {}],
        "data": {"cells": [{"cell_type": "markdown", "source": "intro", "metadata": {}}], "metadata": {}}}]}
    fake_ws.save_objects.return_value = [[7, "Narrative.1", "KBaseNarrative.Narrative-4.0", "", 4, "u", 42]]
    impl = _impl(fake_ws)
    with patch.object(impl, "ws_get_objects", side_effect=lambda a: fake_ws.get_objects2(a)), \
            patch.object(impl, "ws_client", return_value=fake_ws):
        ref = impl.append_app_run_audit("42/7", 42, job_store=store)   # raised ModuleNotFoundError before
    assert ref == "42/7/4"
    cells = fake_ws.save_objects.call_args[0][0]["objects"][0]["data"]["cells"]
    assert cells[0]["source"] == "intro"
    assert any("job-1" in c["source"] and c["metadata"]["kbase"]["audit"] for c in cells[1:])


def test_legacy_kbwsutils_delegates_narrative_methods():
    from kbutillib.domains.kbase.kb_ws_utils import KBWSUtils

    for name in ("find_narrative_in_workspace", "create_narrative", "resolve_narrative", "append_app_run_audit"):
        assert callable(getattr(KBWSUtils, name, None)), name
    legacy = KBWSUtils.__new__(KBWSUtils)      # no token or network needed to check the delegation
    impl = MagicMock()
    legacy._narrative_impl_obj = impl
    legacy.resolve_narrative(5, "5/1")
    impl.resolve_narrative.assert_called_once_with(5, "5/1")
    legacy.append_app_run_audit("5/1", 5, job_store="S")
    impl.append_app_run_audit.assert_called_once_with("5/1", 5, job_store="S")


def test_audit_callback_renders_from_the_runners_own_ledger(tmp_path):
    from kbutillib.kb_app_runner.monitor import JobHandle, JobReport
    from kbutillib.kb_app_runner.nms import NMSSpecCache
    from kbutillib.kb_app_runner.runner import AppRunner

    jobs = MagicMock()
    jobs.store = JobStore(db_path=tmp_path / "entry-ledger.db")
    ws = MagicMock()
    runner = AppRunner(ws=ws, nms_cache=NMSSpecCache(), job_store=jobs)
    handle = JobHandle(job_id="j", app_id="m/a", wsid=9, meta={"narrative_ref": "9/1"})
    runner.audit_callback()(JobReport(handle=handle, state="completed", result={}))
    ws.append_app_run_audit.assert_called_once_with("9/1", 9, job_store=jobs.store)


def test_narrative_service_client_import_resolves():
    """create_narrative's client import was also left on a path the domains/ reorg removed."""
    impl = _impl(MagicMock())
    impl.kb_version = "prod"
    with patch("kbutillib.installed_clients.NarrativeServiceClient.NarrativeService") as ns:
        impl._narrative_service_client()
    ns.assert_called_once()


def test_create_narrative_accepts_the_live_struct_reply_and_legacy_tuples():
    """The live NarrativeService returns workspaceInfo/narrativeInfo as dicts; create_narrative
    raised KeyError: 0 after the Narrative had already been created."""
    impl = _impl(MagicMock())
    impl._narrative_service = MagicMock()
    impl._narrative_service.create_new_narrative.return_value = {
        "workspaceInfo": {"id": 280591, "name": "u:narrative_1"},
        "narrativeInfo": {"id": 1, "name": "Narrative.1", "version": 1, "wsid": 280591}}
    assert impl.create_narrative("t") == "280591/1"
    impl._narrative_service.create_new_narrative.return_value = {
        "workspaceInfo": [77, "u:n"], "narrativeInfo": [3, "Narrative.3", "T", "", 1, "u", 77]}
    assert impl.create_narrative("t") == "77/3"


def test_audit_cell_shows_ee2_job_times_not_ledger_bookkeeping_times():
    from datetime import datetime, timezone
    from kbutillib.domains.kbase.kb_narrative_audit import render_app_run_cell_markdown

    rec = JobRecord(job_id="j", method="m.run", state=JobState.COMPLETED,
                    ee2_raw={"created": 1797264860000, "finished": 1797264941000})
    md = render_app_run_cell_markdown(rec)
    assert f"**Submitted:** {datetime.fromtimestamp(1797264860, tz=timezone.utc).isoformat()}" in md
    assert f"**Finished:** {datetime.fromtimestamp(1797264941, tz=timezone.utc).isoformat()}" in md
    bare = render_app_run_cell_markdown(JobRecord(job_id="k", method="m.run", state=JobState.COMPLETED))
    assert "**Submitted:**" in bare and "**Finished:**" in bare      # falls back to ledger times


def test_output_upas_come_from_the_job_output_not_its_inputs():
    from kbutillib.domains.kbase.kb_narrative_audit import extract_output_upas

    raw = {"job_input": {"params": [{"genome_refs": ["1/3/1"], "gapfilling_media_list": ["262/473/2"]}]},
           "job_output": {"result": [{"report_ref": "1/7/1"}]}}
    assert extract_output_upas(raw) == ["1/7/1"]
    assert extract_output_upas({"result": [{"report_ref": "1/7/1"}], "job_input": {"x": "1/3/1"}}) == ["1/7/1"]


def test_audit_cells_follow_submit_order_even_after_a_refresh():
    from kbutillib.domains.kbase.kb_narrative_audit import render_audit_cells

    first = JobRecord(job_id="a-rast", method="RAST.run", state=JobState.COMPLETED, ee2_raw={"created": 1000})
    second = JobRecord(job_id="b-build", method="MS.build", state=JobState.COMPLETED, ee2_raw={"created": 2000})
    from datetime import datetime, timezone
    first.updated_at = datetime.now(timezone.utc)           # refreshed last: must not move it after `second`
    cells = render_audit_cells([second, first])
    assert "a-rast" in cells[0]["source"] and "b-build" in cells[1]["source"]
