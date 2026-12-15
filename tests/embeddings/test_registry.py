import hashlib
import json
import math
import subprocess
import sys
from dataclasses import FrozenInstanceError, replace
from pathlib import Path

import pytest

from kbutillib.domains.ai.embeddings import (
    MODEL_REGISTRY,
    guards,
    registry,
    resolve_layer,
    spec_status,
)

_RESEARCH = Path(__file__).resolve().parents[2] / "agent-io/research"


def test_package_import_is_lazy():
    subprocess.run(
        [sys.executable, "-c",
         "import sys; import kbutillib.domains.ai.embeddings;"
         " assert not {'torch', 'transformers'}.intersection(sys.modules)"],
        check=True,
    )


def test_pins_inventory_reserves_and_accessors():
    staging = json.loads((_RESEARCH / "embedding-v2-staging-record.json").read_text())
    smoke = json.loads((_RESEARCH / "embedding-v2-smoke.json").read_text())
    assert set(MODEL_REGISTRY) == set(staging["rows"]) | {"horizyn1"}
    assert not registry.BLOCKED_MODELS
    private = {"genslm_esmc_300m", "genslm_esmc_600m", "genslm_esmc_6b"}
    expected_reserves = {
        "esm2_8m": 5, "esm2_35m": 5, "esm2_150m": 6, "esm2_650m": 12, "esm2_3b": 26,
        "esm2_15b": 34, "esmc_300m": 6, "esmc_600m": 7, "esmc_6b": 29, "prott5": 10,
        "horizyn1": 5,
    }
    peak = smoke["genslm_esmc_6b_gpu"]["peak_bytes"]["peak_bytes_at_recommended"] / 2**30
    expected_reserves.update(
        genslm_esmc_6b=math.ceil(peak) + 1,
        genslm_esmc_300m=math.ceil(1.26 + (peak - 23.77) * 30 * 960 / (80 * 2560) + 1),
        genslm_esmc_600m=math.ceil(2.16 + (peak - 23.77) * 36 * 1152 / (80 * 2560) + 1),
    )
    for key, spec in MODEL_REGISTRY.items():
        measured = smoke["rows"][key]
        assert spec.embedding_dim == measured["width"]
        assert spec.revision == (staging["horizyn1"]["sha256"] if key == "horizyn1"
                                 else staging["rows"][key]["revision"])
        assert spec.required_files == {item["name"]: item["bytes"] for item in measured["files"]}
        assert spec.trust_remote_code == (key in private)
        assert spec.compute_dtype_cpu == "fp32"
        assert type(spec.reserve_gib) is int and spec.reserve_gib == expected_reserves[key]
        assert spec.reserve_gib > 0
        if key in private:
            assert spec.code_sha256 == smoke["genslm_esmc"]["code_sha256"][key.rsplit("_", 1)[1]]
            assert spec.compute_dtype_gpu == "bf16"
            assert spec.reserve_basis == "fp32 smoke peak, conservative for bf16"
            assert spec.hidden_state_index(1) == 0
            assert spec.max_units == {"protein": 2046, "codon": 1022}
            assert spec.max_batch_units == smoke["genslm_esmc_6b_gpu"]["recommended_max_batch_units_under_40GiB"]
        elif key != "horizyn1":
            assert spec.hidden_state_index(1) == 1
    assert MODEL_REGISTRY["horizyn1"].artifact_md5 == staging["horizyn1"]["md5"]
    assert MODEL_REGISTRY["prott5"].revision == staging["prott5_identity_attestation"]["revision"]
    with pytest.raises(FrozenInstanceError):
        MODEL_REGISTRY["prott5"].revision = "changed"


_FORMULA_BASIS = "GPU dtype weights + 3 GiB activations + 1 GiB context"


def test_live_acceptance_gpu_peaks():
    evidence = json.loads(Path(registry.__file__).with_name("registry_evidence.json").read_text())
    assert evidence["live_acceptance_gpu_peaks"]["peaks_gib"] == {
        "esm2_8m": 0.750, "esm2_35m": 0.925, "esm2_150m": 1.580,
        "esm2_650m": 3.948, "esm2_3b": 13.706, "esm2_15b": 32.057,
        "esmc_300m": 1.880, "esmc_600m": 3.031, "esmc_6b": 27.659,
        "prott5": 8.571, "genslm_esmc_300m": 1.131, "genslm_esmc_600m": 1.793,
        "genslm_esmc_6b": 15.177,
    }


def test_public_reserve_basis():
    measured_basis = (
        "measured GPU peak + 1 GiB (live acceptance r2, default batch); "
        "exceeds weights + 3 GiB activations + 1 GiB context"
    )
    for key, spec in MODEL_REGISTRY.items():
        if spec.distribution == "open":
            expected = measured_basis if key in {"esm2_15b", "esmc_6b", "prott5"} else _FORMULA_BASIS
            assert spec.reserve_basis == expected, key


def test_reserves_without_live_acceptance():
    evidence = json.loads(Path(registry.__file__).with_name("registry_evidence.json").read_text())
    del evidence["live_acceptance_gpu_peaks"]
    rows, blocked = registry._build_registry(evidence)
    assert not blocked
    assert {key: spec.reserve_gib for key, spec in rows.items()} == {
        "esm2_8m": 5, "esm2_35m": 5, "esm2_150m": 6, "esm2_650m": 12, "esm2_3b": 26,
        "esm2_15b": 33, "esmc_300m": 6, "esmc_600m": 7, "esmc_6b": 28, "prott5": 7,
        "horizyn1": 5, "genslm_esmc_300m": 4, "genslm_esmc_600m": 5, "genslm_esmc_6b": 32,
    }
    for key, spec in rows.items():
        if spec.distribution == "open":
            assert spec.reserve_basis == _FORMULA_BASIS, key


def test_tied_peak_keeps_formula_and_private_peak_is_ignored():
    evidence = json.loads(Path(registry.__file__).with_name("registry_evidence.json").read_text())
    peaks = evidence["live_acceptance_gpu_peaks"]["peaks_gib"]
    peaks["prott5"] = 6.0
    peaks["genslm_esmc_6b"] = 40.0
    rows, _ = registry._build_registry(evidence)
    assert rows["prott5"].reserve_gib == 7
    assert rows["prott5"].reserve_basis == _FORMULA_BASIS
    assert rows["genslm_esmc_6b"] == MODEL_REGISTRY["genslm_esmc_6b"]


@pytest.mark.parametrize(("key", "mode", "start", "limit"), [
    ("esm2_8m", "protein", 1, 1022),
    ("esmc_6b", "protein", 1, 2046),
    ("genslm_esmc_600m", "protein", 1, 2046),
    ("genslm_esmc_600m", "codon", 1, 1022),
    ("prott5", "protein", 0, 5000),
    ("horizyn1", "protein", 0, 5000),
])
def test_spans_and_limits(key, mode, start, limit):
    spec = MODEL_REGISTRY[key]
    assert spec.max_units[mode] == limit
    assert list(range(6))[spec.biological_span(mode, 3)] == list(range(start, start + 3))


@pytest.mark.parametrize("key", ["esm2_150m", "prott5", "genslm_esmc_6b"])
def test_final_alias(key):
    assert resolve_layer(key, "final") == resolve_layer(key, MODEL_REGISTRY[key].n_layers)
    for value in (True, 0, "penultimate", MODEL_REGISTRY[key].n_layers + 1):
        with pytest.raises(ValueError):
            resolve_layer(key, value)


def test_esmc_and_horizyn_layer_resolution():
    assert resolve_layer("esmc_300m", "final") == (None, "last_hidden_state")
    assert resolve_layer("esmc_300m") == resolve_layer("esmc_300m", 29) == (29, "hidden_states")
    with pytest.raises(ValueError):
        resolve_layer("esmc_300m", 30)
    assert MODEL_REGISTRY["esmc_300m"].requires["transformers"] == "==5.16.0"
    assert resolve_layer("horizyn1") == (None, "target_encoder")
    with pytest.raises(ValueError):
        resolve_layer("horizyn1", "final")


@pytest.mark.parametrize(("key", "change", "reason"), [
    ("esm2_8m", "revision", "revision not observed"),
    ("esm2_8m", "failed", "smoke gate: non-finite"),
    ("genslm_esmc_300m", "code_sha256", "code_sha256 not measured"),
    ("horizyn1", "attestation", "prott5 identity not attested"),
    ("horizyn1", "attestation_revision", "prott5 identity not attested"),
])
def test_registry_blocks_missing_evidence(key, change, reason):
    evidence = json.loads(Path(registry.__file__).with_name("registry_evidence.json").read_text())
    if change == "attestation":
        del evidence["prott5_identity_attestation"]
    elif change == "attestation_revision":
        evidence["prott5_identity_attestation"]["revision"] = "0" * 40
    elif change == "failed":
        evidence["rows"][key]["smoke"]["status"] = "non-finite"
    else:
        del evidence["rows"][key][change]
    available, blocked = registry._build_registry(evidence)
    assert key not in available
    assert blocked[key] == reason


def _mount_text(kind, point="/"):
    return f"45 21 8:1 / {point} rw,relatime - {kind} /dev/fake rw\n"


def _stage(root, spec, content, *, mode):
    snapshot = root / "hf-hub" / ("models--" + spec.checkpoint.replace("/", "--"))
    snapshot = snapshot / "snapshots" / spec.revision
    snapshot.mkdir(parents=True)
    for name, payload in content.items():
        file = snapshot / name
        file.write_bytes(payload)
        file.chmod(0o600)
    for path in (root, *[path for path in root.rglob("*") if path.is_dir()]):
        path.chmod(mode)
    return snapshot


def test_four_status_states_and_public_permissions(tmp_path, monkeypatch):
    key = "esm2_8m"
    spec = replace(MODEL_REGISTRY[key], required_files={"config.json": 2})
    monkeypatch.setitem(MODEL_REGISTRY, key, spec)
    monkeypatch.setitem(registry.BLOCKED_MODELS, "blocked", "revision not observed")
    assert spec_status("blocked") == registry.SpecStatus(False, reason="revision not observed")
    unknown = spec_status("unknown")
    assert not unknown.loadable and "unknown embedding model" in unknown.reason
    root = tmp_path / "public"
    pending = spec_status(key, cache_dir=root)
    assert not pending.loadable and pending.missing_prerequisite == "staging"
    assert f"python -m kbutillib.domains.ai.embeddings ensure --models {key}" in pending.reason
    snapshot = _stage(root, spec, {"config.json": b"{}"}, mode=0o755)
    assert spec_status(key, cache_dir=root) == registry.SpecStatus(True)
    (snapshot / "config.json").write_bytes(b"x")
    assert not spec_status(key, cache_dir=root).loadable


def test_private_root_and_hashes(tmp_path, monkeypatch):
    key = "genslm_esmc_300m"
    content = {"synthetic.py": b"# synthetic\n"}
    spec = replace(MODEL_REGISTRY[key], required_files={k: len(v) for k, v in content.items()},
                   code_sha256={k: hashlib.sha256(v).hexdigest() for k, v in content.items()})
    monkeypatch.setitem(MODEL_REGISTRY, key, spec)
    monkeypatch.setattr(registry, "PrivateCacheGuard",
                        lambda path: guards.PrivateCacheGuard(path, mount_reader=lambda: _mount_text("xfs")))
    public, private = tmp_path / "public", tmp_path / "private"
    _stage(public, spec, content, mode=0o755)
    missing = spec_status(key, cache_dir=public)
    assert not missing.loadable and "KBDL_EMBEDDING_PRIVATE_CACHE" in missing.reason
    assert not spec_status(key, cache_dir=public, private_cache_dir=private).loadable
    snapshot = _stage(private, spec, content, mode=0o700)
    assert spec_status(key, cache_dir=public, private_cache_dir=private).loadable
    (snapshot / "synthetic.py").write_bytes(b"# modified!\n")
    with pytest.raises(PermissionError, match="SHA-256 mismatch"):
        registry.verify_staging(spec, private_cache_dir=private)
    assert not spec_status(key, private_cache_dir=private).loadable
    (snapshot / "extra.py").touch()
    with pytest.raises(PermissionError, match="inventory"):
        registry.verify_staging(spec, private_cache_dir=private)


@pytest.mark.parametrize("mode", [0o700, 0o750])
def test_private_permissions_and_resolved_blobs(tmp_path, mode):
    root = tmp_path / "private"
    root.mkdir(mode=0o700)
    blobs = root / "blobs"
    blobs.mkdir(mode=mode)
    file = blobs / "payload"
    file.write_text("synthetic")
    file.chmod(0o600)
    alias = root / "alias"
    alias.symlink_to(file)
    guard = guards.PrivateCacheGuard(root, mount_reader=lambda: _mount_text("xfs"))
    if mode == 0o700:
        assert guard.check(alias) == file
        file.chmod(0o640)
        with pytest.raises(PermissionError, match="payload: mode 0640"):
            guard.check(alias)
    else:
        with pytest.raises(PermissionError, match="blobs: mode [02]750"):
            guard.check(alias)
    assert blobs.stat().st_mode & 0o777 == mode
    root.chmod(0o750)
    with pytest.raises(PermissionError, match="private: mode [02]750"):
        guards.PrivateCacheGuard(root, mount_reader=lambda: _mount_text("xfs"))


def test_private_owner_and_escape(tmp_path, monkeypatch):
    root = tmp_path / "private"
    root.mkdir(mode=0o700)
    outside = tmp_path / "outside"
    outside.touch(mode=0o600)
    alias = root / "alias"
    alias.symlink_to(outside)
    mount_reader = lambda: _mount_text("xfs")
    with pytest.raises(PermissionError, match="resolves outside"):
        guards.PrivateCacheGuard(root, mount_reader=mount_reader).check(alias)
    monkeypatch.setattr(guards.os, "getuid", lambda: root.stat().st_uid + 1)
    with pytest.raises(PermissionError, match="mode [02]700, uid"):
        guards.PrivateCacheGuard(root, mount_reader=mount_reader)


@pytest.mark.parametrize("kind", ["nfs", "nfs4", "cifs", "smb3", "9p", "ceph", "lustre", "gpfs", "fuse.sshfs"])
def test_network_mount_refused(tmp_path, kind):
    root = tmp_path / "private space"
    root.mkdir(mode=0o700)
    mountpoint = str(root).replace(" ", r"\040")
    mount_reader = lambda: _mount_text("xfs") + _mount_text(kind, mountpoint)
    with pytest.raises(PermissionError, match="filesystem"):
        guards.PrivateCacheGuard(root, mount_reader=mount_reader)


def test_denied_locations_and_non_linux(tmp_path, monkeypatch):
    dropbox = tmp_path / "Dropbox"
    monkeypatch.setattr(guards, "DENIED_PRIVATE_LOCATIONS", (dropbox, tmp_path / "mnt/homes"))
    for root in (dropbox / "private", tmp_path / "lakehouse/private", tmp_path / "mnt/homes/private"):
        root.mkdir(mode=0o700, parents=True)
        with pytest.raises(PermissionError, match="location is denied"):
            guards.PrivateCacheGuard(root, mount_reader=lambda: _mount_text("xfs"))
    monkeypatch.setattr(guards.sys, "platform", "darwin")
    with pytest.raises(PermissionError, match="requires Linux"):
        guards.PrivateCacheGuard(tmp_path, mount_reader=lambda: _mount_text("xfs"))


def test_horizyn_checks_explicit_artifacts_and_prott5(tmp_path, monkeypatch):
    dependency = replace(MODEL_REGISTRY["prott5"], required_files={"config.json": 2})
    monkeypatch.setitem(MODEL_REGISTRY, "prott5", dependency)
    contents = b"synthetic"
    spec = replace(MODEL_REGISTRY["horizyn1"], checkpoint="synthetic",
                   revision=hashlib.sha256(contents).hexdigest(),
                   required_files={"synthetic": len(contents)})
    monkeypatch.setitem(MODEL_REGISTRY, "horizyn1", spec)
    public = tmp_path / "public"
    artifacts = tmp_path / "separate"
    artifact = artifacts / "horizyn-1/synthetic"
    artifact.parent.mkdir(parents=True)
    artifact.write_bytes(contents)
    assert "depends on prott5" in spec_status("horizyn1", cache_dir=public, artifacts_dir=artifacts).reason
    _stage(public, dependency, {"config.json": b"{}"}, mode=0o755)
    assert not spec_status("horizyn1", cache_dir=public).loadable
    assert spec_status("horizyn1", cache_dir=public, artifacts_dir=artifacts).loadable
    artifact.write_bytes(b"synth3tic")
    assert "SHA-256 mismatch" in spec_status("horizyn1", cache_dir=public, artifacts_dir=artifacts).reason
