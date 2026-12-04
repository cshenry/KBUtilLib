import os

import pytest

from kbutillib.domains.ai.embeddings import compute_embeddings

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
