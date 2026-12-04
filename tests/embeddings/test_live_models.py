import os
from pathlib import Path

import pytest

from kbutillib.domains.ai.embeddings import MODEL_REGISTRY, compute_embeddings

pytestmark = [
    pytest.mark.embedding_model,
    pytest.mark.skipif(
        os.environ.get("EMBEDDING_LIVE_TESTS") != "1" or not os.environ.get("KBDL_EMBEDDING_MODEL_CACHE"),
        reason="requires EMBEDDING_LIVE_TESTS=1 and a staged public model cache",
    ),
]


@pytest.mark.parametrize("key, width", [("esm2_8m", 320), ("prott5", 1024), ("esmc_300m", 960)])
def test_open_model_width(key, width, monkeypatch, tmp_path):
    import tempfile

    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    sequences = {"a": "ACDEFGHIK", "b": "LMNPQRST", "c": "VWYACDEFG"}
    result = compute_embeddings(
        sequences, models=[key], modality="protein",
        cache_dir=os.environ["KBDL_EMBEDDING_MODEL_CACHE"],
    )
    assert result.ids == tuple(sequences)
    assert result.vectors(key).shape == (3, width)
    assert result.manifest["models"][key]["n_embedded"] == 3


def test_horizyn_matches_kbdl_cpu_fp32(monkeypatch, tmp_path):
    pytest.importorskip("kbdl_service", reason="kbdl_service is not importable in this interpreter")
    import tempfile

    import numpy as np
    from kbdl_service.job_types.horizyn import _load_model

    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    sequences = {
        str(i): protein for i, protein in enumerate((
            "ACDEFGHIK", "LMNPQRST", "VWYACDEFG", "MKWVTFISLLFLFSSAYS",
            "MKTAYIAKQRQISFVK", "GAVLILKKKG", "MNNIRRVAIL", "GSHSMRYFFT",
        ))
    }
    root = Path(os.environ["KBDL_EMBEDDING_MODEL_CACHE"])
    checkpoint = root / "artifacts" / "horizyn-1" / MODEL_REGISTRY["horizyn1"].checkpoint
    result = compute_embeddings(
        sequences, models=["prott5", "horizyn1"], modality="protein", cache_dir=str(root), device="cpu",
    )
    reference = _load_model(checkpoint).encode_targets(result.vectors("prott5").copy())
    actual = result.vectors("horizyn1")
    assert actual.shape == (8, 512)
    assert np.max(np.abs(actual - reference)) == 0.0
