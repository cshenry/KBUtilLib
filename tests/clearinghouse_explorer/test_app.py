"""Offline route, section, and KIND contract coverage for the explorer."""

import json
from pathlib import Path
from urllib.parse import quote

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient
from click.testing import CliRunner

from kbutillib.arc_context import APP_ID as MODELS_ID
from kbutillib.clearinghouse_explorer import APP_ID, APP_US, app, kind_manifest
from kbutillib.domains.kbase.berdl import clearinghouse_schema as schema
from kbutillib.domains.kbase.berdl.clearinghouse_reader import ScanBudgetExceeded
from kbutillib.interfaces.cli.kind import kind_cmd

from fake_capability import FakeCapability, FIXTURE


def captured(table):
    return json.loads((FIXTURE / "clean" / f"{table}.json").read_text())


@pytest.fixture
def explorer(tmp_path):
    capability = FakeCapability()
    web = app.build_app(capability=capability, state_path=tmp_path / "state.sqlite",
                        root_path="/apps/explorer/")
    with TestClient(web) as client:
        yield client, capability
    capability.close()


def test_pages_and_api_twins(explorer):
    client, capability = explorer
    assert client.get("/health").status_code == 200
    assert not capability.calls
    assert client.get("/apps/explorer/static/explorer.js").status_code == 200
    assert client.get("/apps/explorer/api/").status_code == 200

    method = quote(captured("method")[0]["method_name"], safe="")
    parameter = captured("parameter_set")[0]["parameter_set_hash"]
    entities = [
        (kind, captured(f"{kind}_entity")[0]["entity_hash"])
        for kind in schema.ENTITY_TYPES
    ]
    paths = [
        "/", "/methods", f"/method/{method}", "/parameter-sets",
        f"/parameter-set/{parameter}", "/table/genome_entity", "/batch/fixture",
        "/integrity", "/check/inventory", f"/search?q={entities[0][1]}",
    ]
    for kind, digest in entities:
        paths.extend((f"/entity/{kind}/{digest}", f"/frag/entity/{kind}/{digest}/content"))
    genome = dict(entities)["genome"]
    paths.extend((
        f"/edges/{schema.GENE_X_GENOME}/{genome}?direction=in",
        "/frag/table/genome_entity/schema", "/frag/table/genome_entity/overview",
        "/frag/table/genome_x_genome/partitions", "/frag/batch/genome_entity/fixture",
        f"/frag/method/{schema.PROTEIN_X_FUNCTION}/batches/{method}",
    ))
    for path in paths:
        html = client.get(path)
        api = client.get("/api" + path)
        assert html.status_code == api.status_code == 200, path
        assert html.headers["content-type"].startswith("text/html"), path
        if path.startswith(("/frag/", "/edges/")):
            assert set(api.json()) >= {"status", "rows", "cursor", "plan", "error"}
            if "genome_x_genome/partitions" not in path:
                assert api.json()["error"] is None, (path, api.json())
            else:
                assert api.json()["status"] == "error"
                assert api.json()["error"]["http_status"] == 503

    html = client.get(f"/entity/genome/{genome}").text
    assert f'/apps/explorer/frag/entity/genome/{genome}/content' in html
    assert '/apps/explorer/static/explorer.js' in html
    assert f'/apps/explorer/frag/search?q={genome}' in client.get(f"/search?q={genome}").text
    assert f'/apps/explorer/entity/genome/{genome}' in client.get(f"/frag/search?q={genome}").text


def test_unknown_and_cross_type_hashes(explorer):
    client, _ = explorer
    path = f"/entity/gene/{'0' * 64}"
    response = client.get(path)
    assert response.status_code == 404
    assert all(f"{kind}_entity" in response.text for kind in schema.ENTITY_TYPES)
    genome = captured("genome_entity")[0]["entity_hash"]
    response = client.get(f"/api/entity/gene/{genome}")
    assert response.status_code == 404
    assert any(probe["status"] == "found" and probe["route"].endswith(f"/genome/{genome}")
               for probe in response.json()["probes"])


def test_genome_grid_uses_numeric_ordinals(explorer):
    client, _ = explorer
    digest = captured("genome_entity")[0]["entity_hash"]
    path = f"/frag/entity/genome/{digest}/genes"
    data = client.get("/api" + path).json()
    assert data["status"] == "ok", data
    gene_ids = [row["gene_id"] for row in data["rows"]]
    assert gene_ids.index(f"KBDL:{digest[:16]}.1.2") < gene_ids.index(f"KBDL:{digest[:16]}.1.10")
    assert data["methods"]
    assert client.get(path).status_code == 200


def test_budget_refusal_is_section_local(explorer, monkeypatch):
    client, _ = explorer
    digest = captured("genome_entity")[0]["entity_hash"]
    path = f"/frag/entity/genome/{digest}/aliases"

    def refuse(*args, **kwargs):
        raise ScanBudgetExceeded("genome_alias", 3_000_000_000, 1_000_000_000, "scan-budget")

    monkeypatch.setattr(app.ClearinghouseReader, "aliases", refuse)
    response = client.get(path)
    assert response.status_code == 200
    assert "this lookup would scan 3 GB of genome_alias; budget 1 GB; run it in-pod or as a check" in response.text
    assert client.get("/api" + path).json()["status"] == "refused"
    assert client.get(f"/entity/genome/{digest}").status_code == 200


@pytest.mark.parametrize("code,status", [(401, "auth"), (403, "forbidden")])
def test_transport_failure_is_distinct_from_404(explorer, monkeypatch, code, status):
    client, capability = explorer
    monkeypatch.setattr(capability, "query", lambda *a, **kw: {
        "success": False, "status_code": code, "error": "Permission check failed",
    })
    digest = captured("genome_entity")[0]["entity_hash"]
    route = f"/entity/genome/{digest}"
    assert client.get(route).status_code == 200
    assert schema.CLEARINGHOUSE_NAMESPACE in client.get(route).text
    assert client.get("/api" + route).json()["primary"]["status"] == status


def test_manifest_round_trip_and_union(tmp_path, monkeypatch):
    assert APP_US == APP_ID.replace("-", "_")
    upstream = tmp_path / "king" / "plugins"
    upstream.mkdir(parents=True)
    (upstream / "upstream.json").write_text("{}")
    monkeypatch.setenv("KING_ROOT", str(tmp_path))
    monkeypatch.setenv("KING_PLUGINS_DIR", str(tmp_path / "union"))
    result = kind_manifest.register_manifest()
    path = Path(result["manifest_path"])
    assert path == tmp_path / "union" / kind_manifest.manifest_filename()
    assert json.loads(path.read_text()) == kind_manifest.build_manifest()
    manifest = json.loads(path.read_text())
    assert type(manifest["contract_version"]) is int
    assert manifest["launch"] == {
        "cmd": [APP_ID, "serve", "--port", "{port}", "--root-path", "{proxy_path}"],
        "ready_probe": {"path": "/health", "timeout_s": 45},
    }
    assert (path.parent / "upstream.json").is_symlink()
    assert not (upstream / path.name).exists()
    assert kind_manifest.register_manifest()["linked_upstream"] == []


@pytest.mark.parametrize("version", [None, "", "1"])
def test_no_king_starts_with_no_plugins_or_proxy_env(tmp_path, monkeypatch, version):
    import uvicorn

    for key in ("KING_CONTRACT_VERSION", "FORWARDED_ALLOW_IPS", "UVICORN_PROXY_HEADERS"):
        monkeypatch.delenv(key, raising=False)
    if version is not None:
        monkeypatch.setenv("KING_CONTRACT_VERSION", version)
    plugins = tmp_path / "plugins"
    monkeypatch.setenv("KING_PLUGINS_DIR", str(plugins))
    monkeypatch.setenv("CLEARINGHOUSE_EXPLORER_STATE_PATH", str(tmp_path / "state.sqlite"))

    def serve(web, **kwargs):
        assert kwargs == {"host": "127.0.0.1", "port": 8222, "proxy_headers": False}
        assert web.root_path == "/apps/explorer"
        assert "FORWARDED_ALLOW_IPS" not in app.os.environ
        assert "UVICORN_PROXY_HEADERS" not in app.os.environ
        with TestClient(web) as client:
            assert client.get("/health").status_code == 200

    monkeypatch.setattr(uvicorn, "run", serve)
    app.main(["serve", "--port", "8222", "--root-path", "/apps/explorer/", "--no-king"])
    assert not plugins.exists()


@pytest.mark.parametrize("argv,env,expected", [
    ([], None, 30), (["--timeout-s", "120"], None, 120.0), ([], "90", 90.0),
    (["--timeout-s", "45"], "90", 45.0),
])
def test_serve_passes_section_deadline(monkeypatch, tmp_path, argv, env, expected):
    import uvicorn

    monkeypatch.setenv("KING_CONTRACT_VERSION", "1")
    monkeypatch.setenv("CLEARINGHOUSE_EXPLORER_STATE_PATH", str(tmp_path / "state.sqlite"))
    if env is None:
        monkeypatch.delenv("CLEARINGHOUSE_EXPLORER_TIMEOUT_S", raising=False)
    else:
        monkeypatch.setenv("CLEARINGHOUSE_EXPLORER_TIMEOUT_S", env)
    seen = {}
    monkeypatch.setattr(app, "build_app", lambda **kwargs: seen.update(kwargs) or "app")
    monkeypatch.setattr(uvicorn, "run", lambda web, **kwargs: None)
    app.main(["serve", "--port", "8222", "--no-king", *argv])
    assert seen["timeout_s"] == expected


@pytest.mark.parametrize("value", ["0", "-5", "inf", "nan", "soon"])
def test_serve_rejects_bad_deadline(monkeypatch, value):
    monkeypatch.setenv("KING_CONTRACT_VERSION", "1")
    with pytest.raises(SystemExit) as failure:
        app.main(["serve", "--port", "8222", "--no-king", "--timeout-s", value])
    assert failure.value.code == 2


@pytest.mark.parametrize("version,code", [("nonnumeric", 2), ("0", 3), ("2", 3)])
def test_contract_gate_exits_before_registration(monkeypatch, tmp_path, capsys, version, code):
    monkeypatch.setenv("KING_CONTRACT_VERSION", version)
    plugins = tmp_path / "plugins"
    monkeypatch.setenv("KING_PLUGINS_DIR", str(plugins))
    with pytest.raises(SystemExit) as failure:
        app.main(["serve", "--port", "8222"])
    assert failure.value.code == code
    stderr = capsys.readouterr().err
    assert version in stderr
    if code == 3:
        assert "1" in stderr
    assert not plugins.exists()


def test_kind_install_manifest_selection(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("KING_ROOT", str(home))
    stack = tmp_path / "stack"
    (stack / "king" / "scripts").mkdir(parents=True)
    (stack / "king" / "scripts" / "serve.sh").write_text("#!/bin/sh\nexit 0\n")
    monkeypatch.setenv("KING_STACK_DIR", str(stack))
    runner = CliRunner()
    for options, expected in (
        ([], {MODELS_ID, APP_ID}),
        (["--app", APP_ID], {APP_ID}),
    ):
        directory = tmp_path / ("one" if options else "all")
        result = runner.invoke(kind_cmd, ["install", "--apps-dir", str(directory), *options])
        assert result.exit_code == 0, (result.output, result.exception)
        assert {p.stem for p in (directory / "plugins").glob("*.json")} == expected


def test_confirmed_miss_reports_incomplete_cross_type_probe(explorer, monkeypatch):
    client, capability = explorer
    digest = captured("genome_entity")[0]["entity_hash"]
    query = capability.query

    def deny_protein(sql, **kwargs):
        if '"protein_entity$refs"' in sql:
            return {"success": False, "status_code": 403, "error": "Access denied"}
        return query(sql, **kwargs)

    monkeypatch.setattr(capability, "query", deny_protein)
    path = f"/entity/gene/{digest}"
    response = client.get(path)
    assert response.status_code == 404
    assert "Probe did not complete" in response.text
    probes = {probe["table"]: probe for probe in client.get("/api" + path).json()["probes"]}
    assert probes["genome_entity"]["status"] == "found"
    assert probes["protein_entity"]["status"] == "forbidden"


def test_scan_job_records_result_in_shared_state(explorer, tmp_path):
    from time import monotonic, sleep

    from kbutillib.clearinghouse_explorer.state import State

    client, capability = explorer
    response = client.post("/api/checks/hash-format/run")
    assert response.status_code == 202
    path = f"/api/jobs/{response.json()['job_id']}"
    deadline = monotonic() + 5
    while monotonic() < deadline:
        job = client.get(path).json()
        if job["status"] in {"complete", "error"}:
            break
        sleep(.01)
    assert job["status"] == "complete"
    assert job["result"]["status"] == "skipped"
    assert "Spark check in-pod" in job["result"]["summary"]
    assert not capability.calls
    state = State(tmp_path / "state.sqlite")
    assert state.latest_result("hash-format").status == "skipped"
    assert client.get("/api/check/hash-format").json()["primary"]["rows"][0]["status"] == "skipped"


def test_in_pod_scan_job_uses_fresh_spark_even_within_budget(tmp_path, monkeypatch):
    from kbutillib.clearinghouse_explorer.state import CheckJobs, State

    capability = FakeCapability(locus="in_pod")
    reader = app.ClearinghouseReader(capability)
    query = capability.query
    sessions, queries = [], []

    class SparkParent:
        def newSession(self):
            session = object()
            sessions.append(session)
            return session

    def routed(sql, **kwargs):
        if '"genome_x_genome$files"' in sql and sql.startswith("SELECT count(*)"):
            return [{"file_count": 0, "record_count": None, "file_size_in_bytes": None}]
        if kwargs.get("engine") == "spark":
            queries.append(kwargs["spark_session"])
            sql = sql.replace("`", "")
        return query(sql, **kwargs)

    monkeypatch.setattr(capability, "spark_session", SparkParent, raising=False)
    monkeypatch.setattr(capability, "query", routed)
    state = State(tmp_path / "state.sqlite", spark_jobs=True)
    jobs = CheckJobs(state, max_workers=1)
    try:
        job = jobs.start("symmetric-order", reader)
    finally:
        jobs.close()
    try:
        result = jobs.poll(job)["result"]
        assert result["status"] == "pass", result
        assert result["engine"] == "spark"
        assert len(sessions) == 1
        assert queries and all(session is sessions[0] for session in queries)
        assert state.run("symmetric-order", reader).status == "pass"
        assert len(sessions) == 2
        assert state.latest_result("symmetric-order").engine == "spark"
    finally:
        capability.close()
