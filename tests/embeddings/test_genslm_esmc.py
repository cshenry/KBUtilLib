import hashlib
from dataclasses import replace
from types import SimpleNamespace

import numpy as np
import pytest

from kbutillib.domains.ai.embeddings import (
    MODEL_REGISTRY,
    compute_embeddings,
    driver,
    guards,
    registry,
)
from kbutillib.domains.ai.embeddings.backends import genslm_esmc

KEY = "genslm_esmc_300m"


@pytest.fixture
def staged(monkeypatch, tmp_path):
    root = tmp_path / "private"
    modules = root / "modules"
    modules.mkdir(parents=True)
    contents = b"# synthetic\n"
    config = b'{"auto_map":{"AutoModel":"synthetic.Class","AutoModelForExtra":"ignored.Class"}}'
    spec = replace(
        MODEL_REGISTRY[KEY], embedding_dim=2,
        required_files={"synthetic.py": len(contents), "config.json": len(config)},
        code_sha256={"synthetic.py": hashlib.sha256(contents).hexdigest()},
    )
    repo = "models--" + spec.checkpoint.replace("/", "--")
    directory = root / "hf-hub" / repo
    snapshot = directory / "snapshots" / spec.revision
    snapshot.mkdir(parents=True)
    blobs = directory / "blobs"
    blobs.mkdir()
    source = blobs / "synthetic"
    source.write_bytes(contents)
    source.chmod(0o600)
    (snapshot / "synthetic.py").symlink_to(source)
    (snapshot / "config.json").write_bytes(config)
    (snapshot / "config.json").chmod(0o600)
    for path in (root, *(p for p in root.rglob("*") if p.is_dir())):
        path.chmod(0o700)

    state = SimpleNamespace(root=root, modules=modules, source=source, snapshot=snapshot, filesystem="xfs")

    def guard(path):
        return guards.PrivateCacheGuard(
            path, mount_reader=lambda: f"45 21 8:1 / / rw - {state.filesystem} /dev/fake rw"
        )

    monkeypatch.setattr(registry, "PrivateCacheGuard", guard)
    monkeypatch.setattr(genslm_esmc, "PrivateCacheGuard", guard)
    monkeypatch.setattr(genslm_esmc, "_get_core_limit", lambda: (0, 0))
    monkeypatch.setattr(genslm_esmc, "_get_dumpable", lambda: 0)
    pattern = tmp_path / "core_pattern"
    pattern.write_text("core\n")
    monkeypatch.setattr(genslm_esmc, "_CORE_PATTERN", pattern)
    monkeypatch.setattr(driver.tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(driver, "_RESIDENT", None)
    monkeypatch.setitem(MODEL_REGISTRY, KEY, spec)
    monkeypatch.chdir(root)
    monkeypatch.setenv("KBDL_EMBEDDING_CHILD", "1")
    monkeypatch.setenv("HF_MODULES_CACHE", str(modules))
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    monkeypatch.setenv("TRANSFORMERS_OFFLINE", "1")
    monkeypatch.delenv("HF_TOKEN", raising=False)
    return state


@pytest.mark.parametrize(("modality", "sequence", "expected_text", "model_input", "prefix", "mean"), [
    ("protein", " mAdF ", "MAD", "protein", "aminoacid", 12),
    ("dna", " aug GCU GAU UUC UAA ", "ATG GCT GAT", "codons", "codon", 112),
])
def test_private_driver(staged, monkeypatch, modality, sequence, expected_text, model_input, prefix, mean):
    torch = pytest.importorskip("torch")
    transformers = pytest.importorskip("transformers")
    monkeypatch.setattr(transformers.utils.hub, "HF_MODULES_CACHE", str(staged.modules))
    monkeypatch.setattr(driver, "_check_runtime", lambda _: None)
    spec = MODEL_REGISTRY[KEY]
    options = dict(
        revision=spec.revision, cache_dir=str(staged.root / "hf-hub"),
        local_files_only=True, trust_remote_code=True,
    )
    calls = []

    def tokenize(texts, *, padding, return_tensors):
        assert texts == [expected_text]
        assert padding and return_tensors == "pt"
        positions = torch.arange(5)[None, :]
        return {"input_ids": positions, "attention_mask": torch.ones_like(positions),
                "token_type_ids": positions}

    class Model:
        def to(self, device):
            assert device.type == "cpu"
            return self

        def eval(self):
            return self

        def __call__(self, **kwargs):
            assert set(kwargs) == {f"{prefix}_input_ids", f"{prefix}_attention_mask"}
            positions = kwargs[f"{prefix}_input_ids"]
            offset = 100 if prefix == "codon" else 0
            values = positions.to(torch.float16).unsqueeze(-1).expand(-1, -1, 2)
            return SimpleNamespace(hidden_states=tuple(values + offset + n * 10 for n in range(spec.n_layers)))

    def tokenizer_load(repo, **kwargs):
        assert repo == spec.checkpoint
        assert kwargs == dict(options, tokenizer_type="esm", padding_side="right")
        calls.append("tokenizer")
        return tokenize

    def model_load(repo, **kwargs):
        assert repo == spec.checkpoint
        assert kwargs == dict(options, torch_dtype=torch.float32, use_safetensors=True)
        calls.append("model")
        return Model()

    monkeypatch.setattr(transformers, "AutoModel", SimpleNamespace(from_pretrained=model_load))
    monkeypatch.setattr(transformers, "AutoTokenizer", SimpleNamespace(from_pretrained=tokenizer_load))
    sequences = {"sample": sequence}
    if modality == "dna":
        sequences["stop"] = "ATGTAAGCT"
    result = compute_embeddings(
        sequences, models=[KEY], modality=modality, device="cpu",
        private_cache_dir=str(staged.root), layers={KEY: 2}, max_residues=3,
    )
    metadata = result.manifest["models"][KEY]
    assert result.manifest["visibility"] == "private"
    assert metadata["model_input"] == model_input
    assert metadata["truncated"] == {"sample": {"original": 4, "used": 3}}
    assert metadata["skipped"] == ({"stop": "internal_stop"} if modality == "dna" else {})
    np.testing.assert_array_equal(result.get(KEY, "sample"), [mean, mean])
    assert result.vectors(KEY).dtype == np.float32
    assert calls == ["tokenizer", "model"]


@pytest.mark.parametrize(("defect", "category"), [
    ("core_limit", "crash_policy"),
    ("dumpable", "crash_policy"),
    ("piped_pattern", "crash_policy"),
    ("missing_pattern", "crash_policy"),
    ("working_directory", "private_cache"),
    ("mode", "private_cache"),
    ("dropbox", "private_cache"),
    ("nfs", "private_cache"),
    ("module_escape", "module_cache"),
    ("module_initializer", "module_cache"),
    ("module_copy", "module_cache"),
    ("unpinned_auto_class", "staging"),
    ("digest", "staging"),
    ("inventory", "staging"),
    ("blob_escape", "staging"),
])
def test_refuses_before_runtime_or_load(staged, monkeypatch, tmp_path, defect, category):
    if defect == "core_limit":
        monkeypatch.setattr(genslm_esmc, "_get_core_limit", lambda: (0, 1))
    elif defect == "dumpable":
        monkeypatch.setattr(genslm_esmc, "_get_dumpable", lambda: 1)
    elif defect == "piped_pattern":
        genslm_esmc._CORE_PATTERN.write_text(" |handler\n")
    elif defect == "missing_pattern":
        monkeypatch.setattr(genslm_esmc, "_CORE_PATTERN", tmp_path / "missing")
    elif defect == "working_directory":
        monkeypatch.chdir(tmp_path)
    elif defect == "mode":
        staged.root.chmod(0o750)
    elif defect == "dropbox":
        dropbox = tmp_path / "Dropbox"
        dropbox.mkdir(mode=0o700)
        staged.root.rename(dropbox / "private")
        staged.root = dropbox / "private"
        monkeypatch.setenv("HF_MODULES_CACHE", str(staged.root / "modules"))
        monkeypatch.setattr(guards, "DENIED_PRIVATE_LOCATIONS", (dropbox,))
    elif defect == "nfs":
        staged.filesystem = "nfs4"
    elif defect == "module_escape":
        alias = staged.root / "alias"
        alias.symlink_to(tmp_path)
        monkeypatch.setenv("HF_MODULES_CACHE", str(alias))
    elif defect == "module_initializer":
        (staged.modules / "__init__.py").write_text("# unverified")
    elif defect == "module_copy":
        spec = MODEL_REGISTRY[KEY]
        directory = staged.modules / "transformers_modules" / spec.checkpoint / spec.revision
        directory.mkdir(parents=True)
        for path in staged.modules.rglob("*"):
            path.chmod(0o700)
        copied = directory / "synthetic.py"
        copied.write_bytes(b"# modified!\n")
        copied.chmod(0o600)
    elif defect == "unpinned_auto_class":
        config = staged.snapshot / "config.json"
        config.write_bytes(config.read_bytes().replace(b"synthetic.Class", b"unpinned_.Class"))
    elif defect == "digest":
        staged.source.write_bytes(b"# modified!\n")
    elif defect == "inventory":
        (staged.snapshot / "extra.py").touch()
    else:
        member = staged.snapshot / "synthetic.py"
        member.unlink()
        member.symlink_to(tmp_path)

    def unexpected(_):
        pytest.fail("runtime check reached before private verification")

    monkeypatch.setattr(driver, "_check_runtime", unexpected)
    with pytest.raises(genslm_esmc.PrivateModelError) as caught:
        compute_embeddings({"id": "A"}, models=[KEY], modality="protein", private_cache_dir=str(staged.root))
    spec = MODEL_REGISTRY[KEY]
    assert caught.value.details == {
        "category": category, "model_key": KEY, "revision": spec.revision, "runtime": spec.runtime,
    }
    assert str(tmp_path) not in str(caught.value)


def test_transformers_5_refused(staged, monkeypatch):
    version = driver.version
    monkeypatch.setattr(driver, "version", lambda package: "5.16.0" if package == "transformers" else version(package))
    with pytest.raises(RuntimeError, match=r"requires transformers>=4\.50,<4\.51"):
        compute_embeddings({"id": "A"}, models=[KEY], modality="protein", private_cache_dir=str(staged.root))
