"""Native KBase app cells for app runs KBUtilLib submitted (or adopted).

The audit cells in :mod:`kb_narrative_audit` record a run as markdown. This
module renders the same ledger record as a **native Narrative app cell**: the
code cell the Narrative interface itself saves when a user runs an app, so a
scripted run appears in the Narrative as a finished app (parameters, job
status, results/report tab) that can be inspected, copied and re-run.

The cell structure mirrors what the Narrative saves (``metadata.kbase.type =
"app"`` + ``metadata.kbase.appCell``; for apps with an output widget, a
following ``type = "output"`` cell). Output-widget parameters are mapped from
the job result with the same rules as the Narrative's own
``biokbase.narrative.app_util.map_outputs_from_state``; widgets named
``no-display`` / ``text-only`` get no output cell, as in the interface.

Everything is built from data already in hand when a job is terminal: the
ledger record (EE2 state, result, parameters, pinned commit) and the NMS spec.
Nothing is invented: a value that cannot be derived is left out.

Cells this module writes carry ``metadata.kbase.kbutillib.job_id`` so a
re-render replaces them in place; app cells the interface made for the same
job are never touched or duplicated.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from email.utils import format_datetime
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from ...kb_job_utils.state import JobRecord, JobState

#: Namespace for deterministic cell ids (same job -> same cell id on re-render).
_CELL_NS = uuid.UUID("8f0c2d4e-6a43-4a8e-9b1e-6b7a1f5c0d21")

#: EE2 job-state keys the Narrative keeps in ``exec.jobState`` (``job_input`` is not kept).
_JOB_STATE_KEYS = (
    "batch_id", "batch_job", "child_jobs", "created", "error", "errormsg", "finished",
    "job_id", "job_output", "queued", "retry_count", "retry_ids", "running", "status",
    "terminated_code", "updated", "wsid",
)

#: Output widgets the Narrative never makes an output cell for.
_NO_OUTPUT_CELL = ("no-display", "text-only")


# ── identification ───────────────────────────────────────────────────────


def cell_job_id(cell: dict) -> Optional[str]:
    """The job id an app cell (any author) is bound to, else ``None``."""
    app = (((cell.get("metadata") or {}).get("kbase") or {}).get("appCell")) or {}
    ex = app.get("exec") or {}
    return ((ex.get("jobState") or {}).get("job_id")) or ((ex.get("launchState") or {}).get("job_id"))


def is_kbutillib_cell(cell: dict) -> bool:
    """True for an app or output cell written by this module."""
    return bool((((cell.get("metadata") or {}).get("kbase") or {}).get("kbutillib") or {}).get("job_id"))


# ── parameter + output mapping ───────────────────────────────────────────


def ui_params_from_service(spec: dict, service_params: Any) -> Dict[str, Any]:
    """Invert the spec's ``kb_service_input_mapping``: app-cell (UI) params from
    the service params actually sent. System variables (workspace, ...) are not
    UI params and are skipped."""
    svc = service_params[0] if isinstance(service_params, list) and service_params else service_params
    if not isinstance(svc, dict):
        return {}
    ui: Dict[str, Any] = {}
    for m in (spec.get("behavior") or {}).get("kb_service_input_mapping", []):
        name, target = m.get("input_parameter"), m.get("target_property")
        if name and target and target in svc:
            ui[name] = svc[target]
    return ui


def _result_sub_path(result: Any, path: List[str]) -> Any:
    """Same walk as the Narrative's ``get_result_sub_path``."""
    node = result
    for step in path:
        if isinstance(node, list):
            try:
                node = node[int(step)]
            except (ValueError, IndexError):
                return None
        elif isinstance(node, dict):
            node = node.get(step)
        else:
            return None
    return node


def output_widget_info(
    spec: dict, job_state: dict, ui_params: dict, workspace_name: Optional[str], tag: str
) -> Optional[dict]:
    """``exec.outputWidgetInfo`` exactly as the Narrative's
    ``map_outputs_from_state`` builds it. ``None`` unless the job completed."""
    if job_state.get("status") != "completed":
        return None
    behavior = spec.get("behavior") or {}
    mapping = behavior.get("kb_service_output_mapping", behavior.get("output_mapping", []))
    result = (job_state.get("job_output") or {}).get("result")
    params: Any = {}
    for out in mapping:
        if "narrative_system_variable" in out:
            var = out["narrative_system_variable"]
            value = workspace_name if var == "workspace" else (job_state.get("wsid") if var == "workspace_id" else None)
        elif "constant_value" in out:
            value = out["constant_value"]
        elif "input_parameter" in out:
            value = ui_params.get(out["input_parameter"])
        elif "service_method_output_path" in out:
            value = _result_sub_path(result, out["service_method_output_path"])
        else:
            value = None
        if out.get("target_property") is not None:
            params[out["target_property"]] = value
        else:
            params = value
    name = (spec.get("widgets") or {}).get("output") or "kbaseDefaultNarrativeOutput"
    if name == "null":
        name = "kbaseDefaultNarrativeOutput"
    return {"name": name, "params": params, "tag": tag}


# ── cell rendering ───────────────────────────────────────────────────────


def _ms_to_dt(ms: Any) -> Optional[datetime]:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc) if isinstance(ms, (int, float)) else None


def _fsm(status: str) -> dict:
    if status == "completed":
        return {"currentState": {"mode": "success"}}
    if status == "terminated":
        return {"currentState": {"mode": "canceled"}}
    return {"currentState": {"mode": "error", "stage": "runtime"}}


def _source(app_id: str, ui_params: dict, tag: str, version: Optional[str], cell_id: str, run_id: str) -> str:
    body = json.dumps(ui_params, indent=4, sort_keys=False).replace("\n", "\n    ")
    ver = f'    version="{version}",\n' if version else ""
    return (
        "from biokbase.narrative.jobs.appmanager import AppManager\n"
        f'AppManager().run_app(\n    "{app_id}",\n    {body},\n    tag="{tag}",\n{ver}'
        f'    cell_id="{cell_id}",\n    run_id="{run_id}"\n)'
    )


def render_app_cells_for_record(
    record: JobRecord,
    spec: dict,
    *,
    workspace_name: Optional[str] = None,
    output_upa: Optional[str] = None,
    tag: str = "release",
) -> List[dict]:
    """The native app cell (and, when the app has an output widget, its output
    cell) for one terminal *record*.

    Args:
        record: A terminal ledger record whose ``ee2_raw`` is EE2's ``check_job``.
        spec: The NMS method spec of the app, with ``full_info`` when available.
        workspace_name: The workspace NAME (the ``workspace`` system variable).
        output_upa: The object the output widget shows (``dataCell.upas.id``).
        tag: Release tag the app was resolved against.
    """
    run_params = record.params if isinstance(record.params, dict) else {}
    app_id = str(run_params.get("app_id") or "")
    raw = record.ee2_raw or {}
    job_state = {k: raw[k] for k in _JOB_STATE_KEYS if k in raw}
    job_state.setdefault("job_id", record.job_id)
    job_state.setdefault("status", record.state.value)
    job_input = raw.get("job_input") or {}
    ui_params = (record.meta or {}).get("ui_params") or ui_params_from_service(
        spec, job_input.get("params", run_params.get("params"))
    )

    info = spec.get("info") or {}
    full_info = spec.get("full_info") or {}
    version = info.get("ver") or full_info.get("ver")
    commit = run_params.get("service_ver") or job_input.get("service_ver") or info.get("git_commit_hash")

    cell_id = str(uuid.uuid5(_CELL_NS, f"app:{record.job_id}"))
    run_id = str(uuid.uuid5(_CELL_NS, f"run:{record.job_id}"))
    created = _ms_to_dt(raw.get("created")) or record.created_at
    finished = _ms_to_dt(raw.get("finished")) or record.updated_at
    owi = output_widget_info(spec, job_state, ui_params, workspace_name, tag)

    out_cell: Optional[dict] = None
    by_job: Dict[str, Any] = {}
    if owi is not None:
        if owi["name"] in _NO_OUTPUT_CELL:
            by_job[record.job_id] = {"cell": {"created": False}}
        else:
            out_id = str(uuid.uuid5(_CELL_NS, f"output:{record.job_id}"))
            by_job[record.job_id] = {"cell": {"created": True, "id": out_id}}
            out_cell = _render_output_cell(record, owi, out_id, cell_id, info, finished, output_upa)
        by_job[record.job_id].update(createdAt=format_datetime(finished, usegmt=True), params=ui_params)

    exec_: Dict[str, Any] = {
        "jobState": job_state,
        "jobs": {"byId": {record.job_id: job_state}},
        "launchState": {
            "cell_id": cell_id,
            "event": "launched_job",
            "event_at": created.isoformat().replace("+00:00", "Z"),
            "job_id": record.job_id,
            "run_id": run_id,
        },
    }
    if owi is not None:
        exec_["outputWidgetInfo"] = owi

    app_cell = {
        "cell_type": "code",
        "execution_count": None,
        "metadata": {
            "kbase": {
                "type": "app",
                "attributes": {
                    "id": cell_id,
                    "title": info.get("name") or app_id,
                    "subtitle": info.get("subtitle", ""),
                    "info": {"label": "more...", "url": f"/#appcatalog/app/{app_id}/{tag}"},
                    "created": format_datetime(created, usegmt=True),
                    "lastLoaded": format_datetime(finished, usegmt=True),
                    "status": "new",
                },
                "appCell": {
                    "app": {"id": app_id, "tag": tag, "version": version, "gitCommitHash": commit, "spec": spec},
                    "params": ui_params,
                    "paramDisplay": {},
                    "exec": exec_,
                    "fsm": _fsm(job_state["status"]),
                    "output": {"byJob": by_job},
                    "user-settings": {"showCodeInputArea": False},
                },
                "kbutillib": {"job_id": record.job_id, "kind": "app"},
            }
        },
        "outputs": [],
        "source": _source(app_id, ui_params, tag, version, cell_id, run_id),
    }
    return [app_cell] + ([out_cell] if out_cell else [])


def _render_output_cell(
    record: JobRecord, owi: dict, cell_id: str, parent_id: str, info: dict,
    finished: datetime, output_upa: Optional[str],
) -> dict:
    title = f"Output from {info.get('name') or owi['name']}"
    meta: Dict[str, Any] = {
        "type": "output",
        "attributes": {
            "id": cell_id,
            "title": title,
            "icon": "arrow-right",
            "created": format_datetime(finished, usegmt=True),
            "lastLoaded": format_datetime(finished, usegmt=True),
            "status": "new",
        },
        "outputCell": {
            "jobId": record.job_id,
            "parentCellId": parent_id,
            "widget": owi,
            "user-settings": {"showCodeInputArea": False},
        },
        "kbutillib": {"job_id": record.job_id, "kind": "output"},
    }
    if output_upa:
        meta["dataCell"] = {"upas": {"id": output_upa}}
    widget_args = {
        "upas": {"id": output_upa} if output_upa else {},
        "data": owi["params"],
        "type": "method",
        "widget": owi["name"],
        "cellId": cell_id,
        "title": "",
        "time": int(finished.timestamp() * 1000),
    }
    div = f"kb-vis-{cell_id}"
    js = (
        f"\n        element.html(\"<div id='{div}' class='kb-vis-area'></div>\");\n"
        "        require(['kbaseNarrativeOutputCell'], function(KBaseNarrativeOutputCell) {\n"
        f"            var w = new KBaseNarrativeOutputCell($('#{div}'), {json.dumps(widget_args)});\n"
        "        });\n        "
    )
    params_src = json.dumps(owi["params"], indent=4).replace("\n", "\n    ")
    return {
        "cell_type": "code",
        "execution_count": None,
        "metadata": {"kbase": meta},
        "outputs": [{
            "data": {"application/javascript": js, "text/plain": "<IPython.core.display.Javascript object>"},
            "execution_count": None,
            "metadata": {},
            "output_type": "execute_result",
        }],
        "source": (
            "from biokbase.narrative.widgetmanager import WidgetManager\n"
            f'WidgetManager().show_output_widget(\n    "{owi["name"]}",\n    {params_src},\n'
            f'    tag="{owi["tag"]}",\n    cell_id="{cell_id}"\n)'
        ),
    }


def render_app_cells(
    records: Iterable[JobRecord],
    get_spec: Callable[[str, str], dict],
    *,
    skip_job_ids: Iterable[str] = (),
    workspace_name: Optional[str] = None,
    resolve_output_upa: Optional[Callable[[dict], Optional[str]]] = None,
) -> List[dict]:
    """App (+ output) cells for every terminal record with an ``app_id``, oldest
    first by EE2 submit time. Jobs in *skip_job_ids* (already shown by an app
    cell the interface made) are skipped, so nothing is duplicated."""
    skip = set(skip_job_ids)
    todo: List[Tuple[float, JobRecord]] = []
    for r in records:
        app_id = (r.params or {}).get("app_id") if isinstance(r.params, dict) else None
        if not r.state.is_terminal or not app_id or r.job_id in skip:
            continue
        created = (r.ee2_raw or {}).get("created")
        todo.append((float(created) if isinstance(created, (int, float)) else r.created_at.timestamp() * 1000, r))
    todo.sort(key=lambda t: (t[0], t[1].job_id))
    cells: List[dict] = []
    for _, r in todo:
        tag = (r.meta or {}).get("tag") or "release"
        spec = get_spec(r.params["app_id"], tag)
        state = {k: (r.ee2_raw or {}).get(k) for k in ("status", "job_output", "wsid")}
        state["status"] = state["status"] or r.state.value
        ui = (r.meta or {}).get("ui_params") or ui_params_from_service(
            spec, ((r.ee2_raw or {}).get("job_input") or {}).get("params", r.params.get("params"))
        )
        owi = output_widget_info(spec, state, ui, workspace_name, tag)
        upa = resolve_output_upa(owi["params"]) if (owi and resolve_output_upa and isinstance(owi.get("params"), dict)) else None
        cells.extend(render_app_cells_for_record(r, spec, workspace_name=workspace_name, output_upa=upa, tag=tag))
    return cells
