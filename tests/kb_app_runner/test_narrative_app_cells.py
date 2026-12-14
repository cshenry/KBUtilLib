"""Offline tests for native Narrative app cells (kb_narrative_app_cells).

The specs are trimmed copies of the NMS specs the Narrative interface stored in
real app cells (RAST_SDK/reannotate_microbial_genome 1.9.5, an app with an output
widget; ModelSEEDReconstruction/build_metabolic_models 2.0.0, a ``no-display``
app). Expected structures follow the cells the interface saved for those runs.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from kbutillib.domains.kbase.kb_narrative_app_cells import (
    cell_job_id,
    is_kbutillib_cell,
    output_widget_info,
    render_app_cells,
    render_app_cells_for_record,
    ui_params_from_service,
)
from kbutillib.kb_job_utils.state import JobRecord, JobState
from kbutillib.kb_job_utils.store import JobStore

SPECS = json.loads((Path(__file__).parents[1] / "fixtures" / "nms" / "app_cell_specs_rast_omegga.json").read_text())
WS = "someone:narrative_1"


def _rast_record(job_id="job-rast", status="completed", state=JobState.COMPLETED):
    raw = {
        "job_id": job_id, "status": status, "wsid": 42, "created": 1797266960000, "queued": 1797266960661,
        "running": 1797266964652, "finished": 1797267043339, "retry_count": 0, "retry_ids": [],
        "batch_id": None, "batch_job": False, "child_jobs": [],
        "job_input": {"method": "RAST_SDK.annotate_genome", "service_ver": "7171090d", "wsid": 42,
                      "params": [{"input_genome": "42/2/1", "output_genome": "G.RAST", "workspace": WS,
                                  "call_selenoproteins": 0}]},
        "job_output": {"id": job_id, "version": "1.1", "result": [{
            "id": "G.RAST", "report_name": "G.RAST.report", "report_ref": "42/12/1", "workspace": WS}]},
    }
    if status == "error":
        raw.pop("job_output"); raw["errormsg"] = "boom"
    return JobRecord(job_id=job_id, method="RAST_SDK.annotate_genome", state=state, workspace_id=42,
                     params={"app_id": "RAST_SDK/reannotate_microbial_genome", "service_ver": "7171090d",
                             "params": raw["job_input"]["params"]}, ee2_raw=raw)


def _omegga_record(job_id="job-omegga"):
    raw = {"job_id": job_id, "status": "completed", "wsid": 42, "created": 1797267094000, "finished": 1797267700000,
           "job_input": {"params": [{"workspace": WS, "genome_refs": ["42/3/1"], "gapfilling_media_list": ["262/473/2"]}]},
           "job_output": {"result": [{"report_name": "r", "report_ref": "42/15/1"}]}}
    return JobRecord(job_id=job_id, method="ModelSEEDReconstruction.build_metabolic_models",
                     state=JobState.COMPLETED, workspace_id=42, ee2_raw=raw,
                     params={"app_id": "ModelSEEDReconstruction/build_metabolic_models", "service_ver": "061b8d25",
                             "params": raw["job_input"]["params"]})


def test_ui_params_invert_the_input_mapping_and_skip_system_variables():
    ui = ui_params_from_service(SPECS["omegga"], [{"workspace": WS, "genome_refs": ["42/3/1"], "suffix": ".mdl"}])
    assert ui == {"genome_refs": ["42/3/1"], "suffix": ".mdl"}


def test_output_widget_info_follows_the_narratives_mapping():
    rec = _rast_record()
    owi = output_widget_info(SPECS["rast"], rec.ee2_raw, {"output_genome": "G.RAST"}, WS, "release")
    # same as the cell the interface saved for this app
    assert owi == {"name": "kbaseGenomeView", "tag": "release", "params": {
        "report_name": "G.RAST.report", "report_ref": "42/12/1", "workspace_name": WS, "id": "G.RAST", "ws": WS}}
    assert output_widget_info(SPECS["rast"], {"status": "error"}, {}, WS, "release") is None


def test_app_cell_with_output_widget_gets_a_linked_output_cell():
    cells = render_app_cells_for_record(_rast_record(), SPECS["rast"], workspace_name=WS, output_upa="[42]/11/1")
    assert len(cells) == 2
    app, out = cells
    kb = app["metadata"]["kbase"]
    assert app["cell_type"] == "code" and kb["type"] == "app"
    ac = kb["appCell"]
    assert ac["app"]["id"] == "RAST_SDK/reannotate_microbial_genome" and ac["app"]["gitCommitHash"] == "7171090d"
    assert ac["app"]["version"] == SPECS["rast"]["info"]["ver"] and ac["app"]["spec"] is SPECS["rast"]
    assert ac["params"] == {"input_genome": "42/2/1", "output_genome": "G.RAST", "call_selenoproteins": 0}
    assert ac["fsm"] == {"currentState": {"mode": "success"}}
    assert ac["exec"]["jobState"]["job_id"] == "job-rast" and "job_input" not in ac["exec"]["jobState"]
    assert ac["exec"]["jobs"]["byId"]["job-rast"] == ac["exec"]["jobState"]
    assert ac["exec"]["launchState"]["cell_id"] == kb["attributes"]["id"]
    assert kb["attributes"]["title"] == SPECS["rast"]["info"]["name"]
    # the output cell is the one the app cell points to, so the interface does not create another
    assert ac["output"]["byJob"]["job-rast"]["cell"] == {"created": True, "id": out["metadata"]["kbase"]["attributes"]["id"]}
    ok = out["metadata"]["kbase"]
    assert ok["type"] == "output" and ok["outputCell"]["parentCellId"] == kb["attributes"]["id"]
    assert ok["outputCell"]["widget"]["name"] == "kbaseGenomeView" and ok["dataCell"] == {"upas": {"id": "[42]/11/1"}}
    assert "kbaseNarrativeOutputCell" in out["outputs"][0]["data"]["application/javascript"]
    assert 'AppManager().run_app(\n    "RAST_SDK/reannotate_microbial_genome"' in app["source"]
    assert cell_job_id(app) == "job-rast" and is_kbutillib_cell(app) and is_kbutillib_cell(out)


def test_cells_are_deterministic_so_a_rerender_replaces_rather_than_adds():
    a = render_app_cells_for_record(_rast_record(), SPECS["rast"], workspace_name=WS)
    b = render_app_cells_for_record(_rast_record(), SPECS["rast"], workspace_name=WS)
    assert a == b


def test_no_display_app_gets_no_output_cell():
    [app] = render_app_cells_for_record(_omegga_record(), SPECS["omegga"], workspace_name=WS)
    ac = app["metadata"]["kbase"]["appCell"]
    assert ac["exec"]["outputWidgetInfo"]["name"] == "no-display"
    assert ac["exec"]["outputWidgetInfo"]["params"]["report_ref"] == "42/15/1"
    assert ac["output"]["byJob"]["job-omegga"]["cell"] == {"created": False}


def test_failed_job_renders_an_error_cell_without_output():
    [app] = render_app_cells_for_record(_rast_record(status="error", state=JobState.ERROR), SPECS["rast"])
    ac = app["metadata"]["kbase"]["appCell"]
    assert ac["fsm"]["currentState"]["mode"] == "error"
    assert "outputWidgetInfo" not in ac["exec"] and ac["output"]["byJob"] == {}


def test_render_app_cells_orders_by_submit_time_and_skips_jobs_with_ui_cells():
    spec = lambda app_id, tag: SPECS["rast"] if app_id.startswith("RAST") else SPECS["omegga"]
    cells = render_app_cells([_omegga_record(), _rast_record()], spec, workspace_name=WS)
    assert [cell_job_id(c) for c in cells if c["metadata"]["kbase"]["type"] == "app"] == ["job-rast", "job-omegga"]
    assert [cell_job_id(c) for c in render_app_cells([_omegga_record(), _rast_record()], spec,
                                                     skip_job_ids={"job-rast"})] == ["job-omegga"]


def _impl(fake_ws):
    from kbutillib.core.shared_env_utils import SharedEnvUtils
    from kbutillib.domains.kbase.kb_ws_utils import KBWSUtilsImpl

    env = MagicMock(spec=SharedEnvUtils)
    env.get_token.return_value = "fake-token"
    with patch("kbutillib.domains.kbase.kb_ws_utils.Workspace", return_value=fake_ws), \
            patch("kbutillib.domains.kbase.kb_ws_utils.HandleService"):
        return KBWSUtilsImpl(env)


def _render(tmp_path, cells_in, records, **kw):
    store = JobStore(db_path=tmp_path / "ledger.db")
    for r in records:
        store.upsert(r)
    fake_ws = MagicMock()
    meta = {"name": "My Narrative", "creator": "someone", "method.Old/app/abc": "3", "jupyter.markdown": "9"}
    fake_ws.get_objects2.return_value = {"data": [{
        "info": [1, "Narrative.1", "KBaseNarrative.Narrative-4.0", "", 3, "u", 42, WS, "", 0, meta],
        "data": {"cells": cells_in, "metadata": {}}}]}
    fake_ws.save_objects.return_value = [[1, "Narrative.1", "KBaseNarrative.Narrative-4.0", "", 4, "u", 42]]
    fake_ws.get_object_info3.return_value = {"infos": [[11, "G.RAST", "T", "", 1, "u", 42, WS, "", 0, {}]]}
    impl = _impl(fake_ws)
    spec = lambda app_id, tag: SPECS["rast"] if app_id.startswith("RAST") else SPECS["omegga"]
    with patch.object(impl, "ws_get_objects", side_effect=lambda a: fake_ws.get_objects2(a)), \
            patch.object(impl, "ws_client", return_value=fake_ws):
        impl.append_app_run_audit("42/1", 42, job_store=store, get_spec=spec, **kw)
    saved = fake_ws.save_objects.call_args[0][0]["objects"][0]
    return saved["data"]["cells"], saved["meta"]


def test_append_renders_app_cells_idempotently_and_keeps_narrative_metadata(tmp_path):
    intro = {"cell_type": "markdown", "source": "intro", "metadata": {}}
    note = {"cell_type": "markdown", "source": "user note", "metadata": {}}
    cells, meta = _render(tmp_path, [intro, note], [_rast_record(), _omegga_record()], cells=("audit", "app"))
    kinds = [(c["metadata"].get("kbase") or {}).get("type") or ("audit" if (c["metadata"].get("kbase") or {}).get("audit") else c["source"]) for c in cells]
    assert kinds == ["intro", "audit", "audit", "app", "output", "app", "user note"]
    assert cells[4]["metadata"]["kbase"]["dataCell"] == {"upas": {"id": "[42]/11/1"}}
    # the Narrative's own metadata survives; app counts are recomputed as the Narrative writes them
    assert meta["name"] == "My Narrative" and meta["creator"] == "someone" and "method.Old/app/abc" not in meta
    assert meta["method.RAST_SDK/reannotate_microbial_genome/7171090d"] == "1"
    assert meta["method.ModelSEEDReconstruction/build_metabolic_models/061b8d25"] == "1"
    # re-render over its own output: same cells, nothing duplicated
    again, _ = _render(tmp_path, cells, [_rast_record(), _omegga_record()], cells=("audit", "app"))
    assert again == cells


def test_app_cells_made_in_the_interface_are_kept_and_not_duplicated(tmp_path):
    intro = {"cell_type": "markdown", "source": "intro", "metadata": {}}
    ui_cell = {"cell_type": "code", "source": "ui", "metadata": {"kbase": {"type": "app", "appCell": {
        "exec": {"jobState": {"job_id": "job-rast"}}}}}}
    cells, _ = _render(tmp_path, [intro, ui_cell], [_rast_record(), _omegga_record()], cells="app")
    assert ui_cell in cells
    assert [cell_job_id(c) for c in cells if cell_job_id(c)] == ["job-omegga", "job-rast"]  # ours, then the UI's


def test_audit_only_render_keeps_existing_app_cells(tmp_path):
    intro = {"cell_type": "markdown", "source": "intro", "metadata": {}}
    first, _ = _render(tmp_path, [intro], [_rast_record()], cells="app")
    cells, _ = _render(tmp_path, first, [_rast_record()])           # default: audit only
    assert sum(1 for c in cells if is_kbutillib_cell(c)) == 2        # app + output kept


def test_cells_argument_is_validated(tmp_path):
    with pytest.raises(ValueError):
        _render(tmp_path, [{"cell_type": "markdown", "source": "i", "metadata": {}}], [], cells="widgets")


def test_runner_records_ui_params_and_tag_and_renders_app_cells(tmp_path):
    from kbutillib.kb_app_runner.monitor import JobHandle, JobReport
    from kbutillib.kb_app_runner.runner import AppRunner

    nms = MagicMock()
    nms.get.return_value = MagicMock(narrative_names=lambda: frozenset({"input_genome", "output_genome"}),
                                     method="RAST_SDK.annotate_genome", service_ver="abc", input_mapping=(),
                                     raw=SPECS["rast"])
    jobs = MagicMock()
    jobs.store = JobStore(db_path=tmp_path / "l.db")
    jobs.run_job.return_value = MagicMock(job_id="j1")
    ws = MagicMock()
    ws.resolve_narrative.return_value = "42/1"
    runner = AppRunner(ws=ws, nms_cache=nms, job_store=jobs)
    with patch.object(runner, "_build_params_list", return_value=[{}]), \
            patch.object(runner, "_resolve_ws_name", return_value=WS):
        runner.run_app("RAST_SDK/reannotate_microbial_genome", {"input_genome": "42/2/1", "output_genome": "G"},
                       42, record_narrative_provenance=True, tag="release")
    meta = jobs.run_job.call_args.kwargs["meta"]
    assert meta["ui_params"] == {"input_genome": "42/2/1", "output_genome": "G"} and meta["tag"] == "release"

    handle = JobHandle(job_id="j1", app_id="RAST_SDK/reannotate_microbial_genome", wsid=42, meta={"narrative_ref": "42/1"})
    runner.audit_callback(cells=("audit", "app"))(JobReport(handle=handle, state="completed", result={}))
    ws.append_app_run_audit.assert_called_once_with("42/1", 42, job_store=jobs.store, cells=("audit", "app"),
                                                    get_spec=nms.app_cell_spec)
    with pytest.raises(ValueError):
        runner.audit_callback(cells="nope")
