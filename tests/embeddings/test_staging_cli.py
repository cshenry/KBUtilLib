from dataclasses import replace
import hashlib
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

from kbutillib.domains.ai.embeddings import MODEL_REGISTRY, ensure_models_downloaded
from kbutillib.domains.ai.embeddings.__main__ import main


def test_stage_public_and_private_then_verify_offline(monkeypatch, tmp_path):
    public = tmp_path / "public"
    private = tmp_path / "private"
    calls = []
    keys = ("esm2_8m", "genslm_esmc_300m")
    for key in keys:
        row = MODEL_REGISTRY[key]
        monkeypatch.setitem(MODEL_REGISTRY, key, replace(
            row, required_files={"synthetic": 1}, code_sha256={},
        ))

    def download(repo_id, *, revision, cache_dir):
        root = Path(cache_dir)
        repo = root / ("models--" + repo_id.replace("/", "--"))
        snapshot = repo / "snapshots" / revision
        snapshot.mkdir(parents=True)
        (snapshot / "synthetic").write_text("x")
        calls.append(root)
        if root.parent == private:
            assert snapshot.stat().st_mode & 0o777 == 0o700
            assert (snapshot / "synthetic").stat().st_mode & 0o777 == 0o600

    monkeypatch.setitem(sys.modules, "huggingface_hub", SimpleNamespace(snapshot_download=download))
    monkeypatch.setenv("HF_TOKEN", "synthetic-parent-credential")
    roots = dict(cache_dir=public, private_cache_dir=private)
    reports = ensure_models_downloaded(keys, **roots)
    assert tuple(reports) == keys
    assert calls == [public / "hf-hub", private / "hf-hub"]
    command = ["ensure", "--models", ",".join(keys), "--cache-dir", str(public),
               "--private-cache-dir", str(private), "--verify-only"]
    prior = {path: path.stat().st_mtime_ns for path in tmp_path.rglob("*")}
    assert main(command) == 0
    assert prior == {path: path.stat().st_mtime_ns for path in tmp_path.rglob("*")}
    next(private.rglob("synthetic")).unlink()
    assert main(command) == 1
    assert len(calls) == 2


def test_horizyn_artifact_verifies_sha_without_download(monkeypatch, tmp_path):
    root = tmp_path / "horizyn-1"
    root.mkdir()
    row = MODEL_REGISTRY["horizyn1"]
    payload = b"synthetic artifact"
    artifact = root / row.checkpoint
    artifact.write_bytes(payload)
    monkeypatch.setitem(MODEL_REGISTRY, row.key, replace(
        row, depends_on=(), required_files={row.checkpoint: len(payload)},
        revision=hashlib.sha256(payload).hexdigest(),
    ))
    monkeypatch.setitem(sys.modules, "huggingface_hub", None)
    options = dict(cache_dir=tmp_path / "cache", artifacts_dir=tmp_path)
    assert "horizyn1" in ensure_models_downloaded(["horizyn1"], **options)
    artifact.write_bytes(b"x" * len(payload))
    with pytest.raises(RuntimeError, match="staging failed"):
        ensure_models_downloaded(["horizyn1"], **options)


def test_list_includes_availability_and_ensure_command(capsys):
    assert main(["list"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert any(line.startswith("esm2_8m\thf_encoder\tscience\topen\t320\tunavailable:")
               and "ensure --models esm2_8m --cache-dir ROOT" in line for line in lines)
