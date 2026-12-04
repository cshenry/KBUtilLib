"""Compatibility coverage for the legacy ProtT5 entry point."""

import os
import re
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from kbutillib.domains.ai.embeddings import driver
from kbutillib.domains.ai.embeddings.request import EmbeddingRequest
from kbutillib.domains.ai.prott5_utils import EMBEDDING_DIM, ProtT5Utils


@pytest.fixture
def options():
    return dict(device="cpu", config_file=False, token_file=None, kbase_token_file=None)


def test_legacy_mapping_and_shared_override_cache(monkeypatch, tmp_path, options):
    torch = pytest.importorskip("torch")
    monkeypatch.setattr(driver, "_RESIDENT", None)
    monkeypatch.setattr(driver, "_check_runtime", lambda spec: None)
    loads, batches = [], []
    checkpoint = tmp_path / "checkpoint"
    checkpoint.mkdir()
    config = checkpoint / "config.json"
    config.write_text("{}")
    (checkpoint / "pytorch_model.bin").write_bytes(b"synthetic")

    def encode(texts, **kwargs):
        batches.append(texts)
        width = 1 + max(len(text.split()) for text in texts)
        positions = torch.arange(width).expand(len(texts), -1)
        return {"input_ids": positions, "attention_mask": torch.ones_like(positions)}

    def forward(input_ids, attention_mask):
        hidden = input_ids.float().unsqueeze(-1).expand(-1, -1, EMBEDDING_DIM)
        return SimpleNamespace(last_hidden_state=hidden)

    def load(spec, **kwargs):
        loads.append(kwargs)
        return SimpleNamespace(batch_encode_plus=encode), forward

    monkeypatch.setitem(driver._LOADERS, "hf_encoder", load)
    util = ProtT5Utils(
        checkpoint, max_residues=3, max_batch_residues=2, cache_dir=tmp_path / "cache", **options,
    )
    assert util.embed_proteins({}) == {}
    assert loads == []

    rows = util.embed_proteins({"": " \n ", "invalid\nid": " m?* ", "oversize": "UZOB"})
    assert list(rows) == ["", "invalid\nid", "oversize"]
    assert batches == [[""], ["M ? *"], ["X X X"]]
    assert util.truncated_ids == ["oversize"]
    assert rows[""].dtype == np.float32
    np.testing.assert_array_equal(rows[""], np.zeros(EMBEDDING_DIM, dtype=np.float32))
    np.testing.assert_array_equal(rows["invalid\nid"], np.ones(EMBEDDING_DIM, dtype=np.float32))

    util.embed_proteins({"short": "M"})
    assert util.truncated_ids == []
    assert len(loads) == 1
    assert loads[0]["checkpoint"] == str(checkpoint)
    assert loads[0]["cache_dir"] == str(tmp_path / "cache" / "hf-hub")
    config.write_text('{"changed": true}')
    util.embed_proteins({"short": "M"})
    assert len(loads) == 2
    assert loads[0]["revision"] != loads[1]["revision"]

    with pytest.raises(AttributeError):
        util.embed_proteins({"non-string": None})


def test_runner_request_cannot_supply_a_checkpoint_override():
    request = dict(
        schema_version=1, ids=["one"], sequences=["MKV"], models=["prott5"], modality="protein",
    )
    assert EmbeddingRequest.from_dict(request).models == ("prott5",)
    with pytest.raises(TypeError, match="checkpoint_override"):
        EmbeddingRequest.from_dict(dict(request, checkpoint_override="/caller/checkpoint"))


def _pre_shim_vectors(torch, transformers, checkpoint, sequences, max_residues, budget):
    """Reproduce the pre-shim CPU loading, preparation and inference."""
    tokenizer = transformers.T5Tokenizer.from_pretrained(checkpoint, do_lower_case=False)
    model = transformers.T5EncoderModel.from_pretrained(checkpoint).float().to("cpu").eval()
    batches = []
    batch, count = [], 0
    for sequence in sequences.values():
        cleaned = re.sub(r"\s+", "", sequence.upper().strip())[:max_residues]
        cleaned = re.sub(r"[UZOB]", "X", cleaned)
        if batch and count + len(cleaned) > budget:
            batches.append(batch)
            batch, count = [], 0
        batch.append(" ".join(cleaned))
        count += len(cleaned)
    batches.append(batch)

    vectors = []
    for batch in batches:
        encoded = tokenizer.batch_encode_plus(
            batch, add_special_tokens=True, padding="longest", return_tensors="pt",
        )
        with torch.no_grad():
            hidden = model(input_ids=encoded["input_ids"], attention_mask=encoded["attention_mask"]).last_hidden_state
        for row, text in zip(hidden, batch, strict=True):
            vectors.append(row[:len(text.split())].mean(dim=0).detach().cpu().float().numpy())
    return np.stack(vectors)


@pytest.mark.prott5_model
@pytest.mark.slow
def test_cpu_fp32_matches_pre_shim_bitwise(options):
    checkpoint = os.environ.get("PROTT5_TEST_CHECKPOINT")
    if checkpoint is None:
        pytest.skip("Set PROTT5_TEST_CHECKPOINT to a local ProtT5 snapshot")
    assert Path(checkpoint).is_dir()
    torch = pytest.importorskip("torch")
    transformers = pytest.importorskip("transformers")

    proteins = {
        "one": "MKV",
        "two": "m aL\nUZOB",
        "three": "M" + "AKLVGST" * 20,
        "four": "ACDEFGHIKLMNPQRSTVWY",
        "five": "MSDKIIHLTDDSFDTD",
        "six": "MTEEYKLVVVGAGGVGKSAL",
        "seven": "MKFLKFSLLTAVLLSVVFAFSS",
        "eight": "MAMAPRKKIGYSAPRQT",
    }
    max_residues, budget = 48, 55
    previous_threads = torch.get_num_threads()
    try:
        torch.set_num_threads(4)
        expected = _pre_shim_vectors(torch, transformers, checkpoint, proteins, max_residues, budget)
        util = ProtT5Utils(checkpoint, max_residues=max_residues, max_batch_residues=budget, **options)
        actual = util.embed_proteins(proteins)
    finally:
        torch.set_num_threads(previous_threads)

    assert util.truncated_ids == ["three"]
    assert list(actual) == list(proteins)
    matrix = np.stack(list(actual.values()))
    assert matrix.shape == (8, EMBEDDING_DIM)
    assert matrix.dtype == np.float32
    assert np.array_equal(matrix.view(np.uint32), expected.view(np.uint32))
