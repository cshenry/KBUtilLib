import hashlib
import sys
from dataclasses import replace
from types import SimpleNamespace

import numpy as np
import pytest

from kbutillib.domains.ai.embeddings import MODEL_REGISTRY, compute_embeddings, driver
from kbutillib.domains.ai.embeddings.backends import esmc, genslm_esmc, hf_encoder

torch = pytest.importorskip("torch")
transformers = pytest.importorskip("transformers")


@pytest.fixture
def fake(monkeypatch, tmp_path):
    monkeypatch.setattr(driver, "_RESIDENT", None)
    monkeypatch.setattr(driver.tempfile, "tempdir", str(tmp_path))
    monkeypatch.delenv("KBDL_EMBEDDING_MODEL_CACHE", raising=False)
    monkeypatch.delenv("KBDL_EMBEDDING_CHILD", raising=False)
    monkeypatch.delenv("HF_MODULES_CACHE", raising=False)
    monkeypatch.delenv("KBDL_EMBEDDING_TORCH_THREADS", raising=False)
    state = SimpleNamespace(loads=[], batches=[], fail_above=None, nonfinite=False, width=2)
    for key in ("esm2_8m", "esm2_35m", "prott5", "esmc_300m"):
        spec = replace(MODEL_REGISTRY[key], embedding_dim=2, requires={})
        monkeypatch.setitem(MODEL_REGISTRY, key, spec)

    def load(spec, **options):
        state.loads.append((spec.key, options))

        def tokenize(texts, **kwargs):
            state.batches.append(texts)
            length = max(len(text.replace(" ", "")) for text in texts) + len(spec.specials["protein"])
            positions = torch.arange(length).repeat(len(texts), 1)
            return {"input_ids": positions, "attention_mask": torch.ones_like(positions)}

        def forward(input_ids, attention_mask, output_hidden_states):
            if state.fail_above is not None and len(input_ids) > state.fail_above:
                raise torch.cuda.OutOfMemoryError("synthetic OOM")
            positions = input_ids.to(torch.float16).unsqueeze(-1).expand(-1, -1, state.width)
            if state.nonfinite:
                positions = positions * float("nan")
            return SimpleNamespace(
                hidden_states=tuple(positions + i * 10 for i in range(spec.n_layers + 1))
                if output_hidden_states else None,
                last_hidden_state=positions + 1000,
            )

        return tokenize, forward

    for family in ("hf_encoder", "esmc"):
        monkeypatch.setitem(driver._LOADERS, family, load)
    return state


def test_position_dependent_pooling_and_truncation(fake, monkeypatch):
    spec = MODEL_REGISTRY["esm2_8m"]
    monkeypatch.setitem(MODEL_REGISTRY, spec.key, replace(spec, max_units={"protein": 3}))
    result = compute_embeddings(
        {"long": " a C d u O b z* ", "short": "A", "empty": "", "invalid": "??"},
        models=["esm2_8m", "prott5"], modality="protein", device="cpu",
        max_residues=6, layers={"prott5": 1},
    )
    assert result.ids == ("long", "short", "empty", "invalid")
    np.testing.assert_array_equal(result.get("esm2_8m", "long"), [62, 62])
    np.testing.assert_array_equal(result.get("esm2_8m", "short"), [61, 61])
    np.testing.assert_array_equal(result.get("prott5", "long"), [12.5, 12.5])
    np.testing.assert_array_equal(result.get("prott5", "short"), [10, 10])
    assert result.vectors("prott5").dtype == np.float32
    assert np.isnan(result.vectors("prott5")[2:]).all()
    esm, t5 = (result.manifest["models"][key] for key in ("esm2_8m", "prott5"))
    assert esm["truncated"] == {"long": {"original": 7, "used": 3}}
    assert t5["truncated"] == {"long": {"original": 7, "used": 6}}
    assert esm["skipped"] == {"empty": "empty", "invalid": "invalid_protein_alphabet"}
    assert t5["layer_block"] == 1 and t5["layer_selector"] == "hidden_states"
    assert fake.batches == [["ACD", "A"], ["A C D X X X", "A"]]


@pytest.mark.parametrize("table, expected", [(1, "V A"), (11, "M A")])
def test_dna_translation(fake, table, expected):
    result = compute_embeddings(
        {"ok": "gug GCU UAA", "stop": "ATGTAAGCT", "length": "AA", "empty": ""},
        models=["prott5"], modality="dna", device="cpu", translation_table=table,
    )
    model = result.manifest["models"]["prott5"]
    assert model["model_input"] == "translated_protein"
    assert model["translation_table"] == table
    assert model["skipped"] == {"stop": "internal_stop", "length": "invalid_dna_length", "empty": "empty"}
    assert fake.batches == [[expected]]


def test_all_skips_do_not_load(fake):
    result = compute_embeddings({"blank": " "}, models=["esm2_8m"], modality="protein", device="cpu")
    assert result.manifest["models"]["esm2_8m"]["skipped"] == {"blank": "empty"}
    assert fake.loads == []


def test_layer_accessor_both_conventions(fake, monkeypatch):
    spec = MODEL_REGISTRY["esm2_8m"]
    monkeypatch.setitem(MODEL_REGISTRY, spec.key, replace(spec, hidden_state_offset=-1))
    result = compute_embeddings(
        {"id": "ACD"}, models=[spec.key], modality="protein", device="cpu", layers={spec.key: 2},
    )
    np.testing.assert_array_equal(result.get(spec.key, "id"), [12, 12])


def test_esmc_layer_selection(fake):
    key = "esmc_300m"
    options = dict(models=[key], modality="protein", device="cpu")
    result = compute_embeddings({"id": "ACD"}, **options)
    np.testing.assert_array_equal(result.get(key, "id"), [292, 292])
    result = compute_embeddings({"id": "ACD"}, layers={key: "final"}, **options)
    np.testing.assert_array_equal(result.get(key, "id"), [1002, 1002])
    metadata = result.manifest["models"][key]
    assert (metadata["layer_block"], metadata["layer_selector"]) == (None, "last_hidden_state")
    with pytest.raises(ValueError, match="1..29"):
        compute_embeddings({"id": "ACD"}, layers={key: 30}, **options)
    assert len(fake.loads) == 1


def test_lru_capacity_one(fake):
    def compute(keys):
        return compute_embeddings({"id": "A"}, models=keys, modality="protein", device="cpu")

    compute(["esm2_8m", "esm2_8m"])
    compute(["esm2_8m", "esm2_35m"])
    compute(["esm2_35m", "esm2_8m"])
    assert [key for key, _ in fake.loads] == ["esm2_8m", "esm2_35m", "esm2_8m"]


def test_row_budget_counts_specials(fake, monkeypatch):
    spec = MODEL_REGISTRY["esm2_8m"]
    monkeypatch.setitem(MODEL_REGISTRY, spec.key, replace(spec, max_batch_units=6))
    options = dict(models=[spec.key], modality="protein", device="cpu")
    compute_embeddings({"a": "AC", "b": "AC", "c": "A"}, max_batch_units=10, **options)
    assert fake.batches == [["AC"], ["AC"], ["A"]]
    with pytest.raises(ValueError, match="needs 4 tokens"):
        compute_embeddings({"a": "AC"}, max_batch_units=3, **options)


@pytest.mark.parametrize("fail_above", [0, 1])
def test_oom_backoff_and_single_sequence_failure(fake, fail_above):
    fake.fail_above = fail_above
    options = dict(models=["esm2_8m"], modality="protein", device="cpu")
    sequences = {"a": "AC", "b": "AC", "c": "A", "d": "A"}
    if fail_above == 0:
        with pytest.raises(torch.cuda.OutOfMemoryError, match="synthetic OOM"):
            compute_embeddings(sequences, **options)
        assert list(map(len, fake.batches)) == [4, 2, 1]
    else:
        result = compute_embeddings(sequences, **options)
        assert list(map(len, fake.batches)) == [4, 2, 1, 1, 2, 1, 1]
        assert result.manifest["models"]["esm2_8m"]["n_embedded"] == 4


def test_runtime_refusal_precedes_every_load(fake, monkeypatch):
    spec = MODEL_REGISTRY["esmc_300m"]
    monkeypatch.setitem(MODEL_REGISTRY, spec.key, replace(spec, requires={"transformers": "==0"}))
    with pytest.raises(RuntimeError, match="esmc_300m.*transformers==0.*runtime esmc"):
        compute_embeddings({"id": "A"}, models=["esm2_8m", spec.key], modality="protein")
    assert fake.loads == []


def test_public_root_inventory_and_hub_path(fake, monkeypatch, tmp_path):
    spec = MODEL_REGISTRY["esm2_8m"]
    monkeypatch.setitem(MODEL_REGISTRY, spec.key, replace(spec, required_files={"config.json": 2}))
    root = tmp_path / "public"
    hub = root / "hf-hub"
    repo = "models--" + spec.checkpoint.replace("/", "--")
    snapshot = hub / repo / "snapshots" / spec.revision
    options = dict(models=[spec.key], modality="protein", cache_dir=str(root), device="cpu")
    with pytest.raises(FileNotFoundError, match="ensure --models esm2_8m --cache-dir"):
        compute_embeddings({"id": "A"}, **options)
    assert fake.loads == []
    snapshot.mkdir(parents=True)
    (snapshot / "config.json").write_text("{}")
    compute_embeddings({"id": "A"}, **options)
    assert fake.loads[0][1]["cache_dir"] == str(hub)


def test_private_guard_precedes_every_load(fake, monkeypatch, tmp_path):
    options = dict(models=["esm2_8m", "genslm_esmc_300m"], modality="protein")
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    modules = private / "modules"
    modules.mkdir(mode=0o700)
    monkeypatch.setenv("HF_MODULES_CACHE", str(modules))
    with pytest.raises(PermissionError, match="run_compute_embeddings"):
        compute_embeddings({"id": "A"}, private_cache_dir=str(private), **options)
    monkeypatch.setenv("KBDL_EMBEDDING_CHILD", "1")
    with pytest.raises(PermissionError, match="run_compute_embeddings"):
        compute_embeddings({"id": "A"}, cache_dir=str(private), **options)
    monkeypatch.delenv("HF_MODULES_CACHE")
    with pytest.raises(genslm_esmc.PrivateModelError, match="HF_MODULES_CACHE"):
        compute_embeddings({"id": "A"}, private_cache_dir=str(private), **options)
    assert fake.loads == []


def test_explicit_threads_and_visible_device(fake, monkeypatch):
    monkeypatch.setattr(torch.cuda, "is_available", lambda: True)
    monkeypatch.setattr(torch.cuda, "device_count", lambda: 2)
    monkeypatch.setattr(torch.cuda, "mem_get_info", lambda index: ([1, 3][index], 5))
    assert str(driver._device(torch, None)) == "cuda:1"
    assert str(driver._device(torch, "cuda:0")) == "cuda:0"
    with pytest.raises(ValueError, match="visible CUDA devices"):
        driver._device(torch, "cuda:2")
    threads = []
    monkeypatch.setattr(torch, "set_num_threads", threads.append)
    monkeypatch.setenv("KBDL_EMBEDDING_TORCH_THREADS", "2")
    compute_embeddings({"id": "A"}, models=["esm2_8m"], modality="protein", device="cpu")
    assert threads == [2]
    assert fake.loads[0][1]["device"] == torch.device("cpu")


def test_override_only_prott5_and_fingerprints_weights(fake, tmp_path):
    options = dict(modality="protein", device="cpu", checkpoint_override=str(tmp_path))
    for models in (["esm2_8m"], ["prott5", "esm2_8m"]):
        with pytest.raises(ValueError, match="exactly one distinct model, prott5"):
            compute_embeddings({"id": "A"}, models=models, **options)
    assert fake.loads == []
    (tmp_path / "config.json").write_text("{}")
    weights = tmp_path / "model.safetensors"
    weights.write_bytes(b"synthetic")
    first = compute_embeddings({"id": "A"}, models=["prott5", "prott5"], **options)
    compute_embeddings({"id": "A"}, models=["prott5"], **options)
    weights.write_bytes(b"changed")
    second = compute_embeddings({"id": "A"}, models=["prott5"], **options)
    first_model = first.manifest["models"]["prott5"]
    assert first_model["checkpoint"] == MODEL_REGISTRY["prott5"].checkpoint
    assert first_model["revision"] != second.manifest["models"]["prott5"]["revision"]
    assert len(fake.loads) == 2


def test_real_output_width_and_finiteness(fake):
    key = "esm2_8m"
    options = dict(models=[key], modality="protein", device="cpu")
    fake.width = 3
    with pytest.raises(ValueError, match=f"{key}.*expected embedding_dim 2, got 3"):
        compute_embeddings({"id": "A"}, **options)
    fake.width = 2
    fake.nonfinite = True
    with pytest.raises(ValueError, match=f"{key}.*'first'.*transformers {transformers.__version__}"):
        compute_embeddings({"skip": "", "first": "A", "second": "C"}, **options)


@pytest.fixture
def fake_horizyn(fake, monkeypatch, tmp_path):
    prott5 = replace(MODEL_REGISTRY["prott5"], required_files={})
    monkeypatch.setitem(MODEL_REGISTRY, "prott5", prott5)
    spec = MODEL_REGISTRY["horizyn1"]
    artifacts = tmp_path / "artifacts"
    checkpoint = artifacts / "horizyn-1" / spec.checkpoint
    checkpoint.parent.mkdir(parents=True)
    content = b"synthetic checkpoint"
    checkpoint.write_bytes(content)
    digest = hashlib.sha256(content).hexdigest()
    monkeypatch.setitem(MODEL_REGISTRY, spec.key, replace(
        spec, revision=digest, required_files={spec.checkpoint: len(content)}, requires={},
    ))
    state = SimpleNamespace(
        options=dict(modality="protein", cache_dir=str(tmp_path / "public"),
                     artifacts_dir=str(artifacts), device="cpu"),
        checkpoint=checkpoint, digest=digest, loads=[], batches=[], width=512,
    )

    class Encoder(torch.nn.Module):
        def forward(self, inputs):
            assert not torch.is_grad_enabled()
            assert not self.training
            assert inputs.device.type == "cpu" and inputs.dtype == torch.float32
            assert torch.isfinite(inputs).all()
            state.batches.append(inputs.clone())
            # Deliberately return unnormalised vectors to catch added normalisation.
            return inputs[:, :1].expand(-1, state.width) * 2

    class Checkpoint(torch.nn.Module):
        def __init__(self):
            super().__init__()
            self.hparams = {"embedding_dim": 512}
            self.model = torch.nn.Module()
            self.model.target_encoder = Encoder()

        @classmethod
        def load_from_checkpoint(cls, path, *, map_location):
            assert driver._RESIDENT is None
            assert path == str(checkpoint) and map_location == "cpu"
            state.loads.append(path)
            return cls()

    monkeypatch.setitem(sys.modules, "horizyn", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "horizyn.lightning_module",
                        SimpleNamespace(HorizynLitModule=Checkpoint))
    return state


@pytest.mark.parametrize("models", [["horizyn1"], ["horizyn1", "prott5"]])
def test_horizyn_composition_and_manifest(fake_horizyn, models):
    state = fake_horizyn
    sequences = {"a": "ACD", "empty": "", "b": "C", "invalid": "?"}
    result = compute_embeddings(sequences, models=models, max_residues=2, **state.options)
    assert set(result.manifest["models"]) == set(models)
    assert result.ids == tuple(sequences)
    np.testing.assert_array_equal(result.get("horizyn1", "a"), np.full(512, 481))
    np.testing.assert_array_equal(result.get("horizyn1", "b"), np.full(512, 480))
    assert np.isnan(result.vectors("horizyn1")[[1, 3]]).all()
    metadata = result.manifest["models"]["horizyn1"]
    assert metadata["skipped"] == {"empty": "empty", "invalid": "invalid_protein_alphabet"}
    assert metadata["truncated"] == {"a": {"original": 3, "used": 2}}
    assert metadata["native_normalised"] is True
    assert metadata["layer_block"] is None and metadata["layer_selector"] == "target_encoder"
    assert metadata["stages"] == {
        "prott5": {"revision": MODEL_REGISTRY["prott5"].revision, "layer": 24, "layer_block": 24,
                   "layer_selector": "hidden_states", "compute_dtype": "float32"},
        "target_encoder": {"sha256": state.digest, "compute_dtype": "float32"},
    }
    if "prott5" in models:
        np.testing.assert_array_equal(state.batches[0], result.vectors("prott5")[[0, 2]])
        assert metadata["skipped"] == result.manifest["models"]["prott5"]["skipped"]


def test_horizyn_batches_and_all_skipped(fake_horizyn):
    state = fake_horizyn
    options = dict(models=["horizyn1"], **state.options)
    result = compute_embeddings({"empty": ""}, **options)
    assert np.isnan(result.vectors("horizyn1")).all()
    assert not state.loads
    sequences = {str(i): "A" for i in range(4098)}
    sequences["4096"] = ""
    result = compute_embeddings(sequences, **options)
    assert [len(batch) for batch in state.batches] == [4096, 1]
    assert np.isnan(result.vectors("horizyn1")[4096]).all()
    assert np.isfinite(result.vectors("horizyn1")[4097]).all()


def test_horizyn_refuses_layer_and_bad_digest_before_loading(fake_horizyn, fake):
    state = fake_horizyn
    options = dict(models=["horizyn1"], **state.options)
    with pytest.raises(ValueError, match="does not accept a layer override"):
        compute_embeddings({"a": "A"}, layers={"horizyn1": "final"}, **options)
    state.checkpoint.write_bytes(b"z" * state.checkpoint.stat().st_size)
    with pytest.raises(PermissionError, match="artifact SHA-256 mismatch"):
        compute_embeddings({"a": "A"}, **options)
    assert not state.loads and not fake.loads


def test_horizyn_refuses_wrong_target_width(fake_horizyn):
    state = fake_horizyn
    state.width = 511
    with pytest.raises(ValueError, match=r"expected target encoder output shape \(1, 512\)"):
        compute_embeddings({"a": "A"}, models=["horizyn1"], **state.options)


@pytest.mark.parametrize("key, backend, tokenizer_class", [
    ("esm2_8m", hf_encoder, "EsmTokenizer"),
    ("prott5", hf_encoder, "T5Tokenizer"),
    ("esmc_300m", esmc, "EsmcTokenizer"),
])
def test_explicit_offline_loader(key, backend, tokenizer_class, monkeypatch, tmp_path):
    from sys import modules

    spec = MODEL_REGISTRY[key]
    calls = {}

    class Model:
        def to(self, device):
            self.device = device
            return self

        def eval(self):
            self.evaluated = True
            return self

    def record(name, value):
        def from_pretrained(checkpoint, **kwargs):
            calls[name] = checkpoint, kwargs
            return value

        return SimpleNamespace(from_pretrained=from_pretrained)

    monkeypatch.setitem(modules, "transformers", SimpleNamespace(**{
        spec.model_class: record("model", Model()),
        tokenizer_class: record("tokenizer", object()),
    }))
    hub = str(tmp_path / "hf-hub")
    _, model = backend.load(
        spec, checkpoint=spec.checkpoint, revision=spec.revision, cache_dir=hub,
        device="cpu", dtype=torch.float32,
    )
    assert model.device == "cpu" and model.evaluated
    for checkpoint, options in calls.values():
        assert checkpoint == spec.checkpoint
        assert options["local_files_only"] is True
        assert options["revision"] == spec.revision
        assert options["cache_dir"] == hub
        if backend is esmc:
            assert options["trust_remote_code"] is False
