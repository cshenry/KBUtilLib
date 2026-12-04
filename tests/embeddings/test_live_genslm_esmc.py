import os
import subprocess
import sys
from pathlib import Path

import pytest

# The child discards stdout/stderr, including dependency and model diagnostics.
_CHILD = """
import ctypes
import json
import os
import resource
import sys
from pathlib import Path

category = "crash_policy"
private_error = ()
try:
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    assert resource.getrlimit(resource.RLIMIT_CORE) == (0, 0)
    libc = ctypes.CDLL(None)
    assert libc.prctl(4, 0, 0, 0, 0) == 0
    assert libc.prctl(3, 0, 0, 0, 0) == 0
    pattern = Path("/proc/sys/kernel/core_pattern").read_text().strip()
    assert pattern and not pattern.startswith("|")
    root = Path(sys.argv[1]).resolve(strict=True)
    assert Path.cwd().is_relative_to(root)
    os.umask(0o077)

    category = "model_execution"
    import numpy as np
    from kbutillib.domains.ai.embeddings import compute_embeddings, driver
    from kbutillib.domains.ai.embeddings.backends.genslm_esmc import PrivateModelError
    from kbutillib.domains.ai.embeddings.sequences import prepare_sequence
    from kbutillib.domains.ai.embeddings.translate import translate_dna

    private_error = (PrivateModelError,)
    key = "genslm_esmc_300m"
    cds = {"first": "ATGGCTGAT", "second": "ATGCGTTGCGGT", "third": "ATGCATTCTCAAGTC"}
    proteins = {name: translate_dna(seq) for name, seq in cds.items()}
    for modality, sequences in (("protein", proteins), ("dna", cds)):
        result = compute_embeddings(
            sequences, models=[key], modality=modality, device="cpu", private_cache_dir=str(root),
        )
        assert result.ids == tuple(sequences)
        vectors = result.vectors(key)
        assert vectors.shape == (3, 960) and vectors.dtype == np.float32
        assert np.isfinite(vectors).all()
        model = result.manifest["models"][key]
        assert model["compute_dtype"] == "float32"
        assert model["model_input"] == ("codons" if modality == "dna" else "protein")

    category = "codon_tokenization"
    _, (tokenizer, _) = driver._RESIDENT
    ids = list(range(33, 97))
    codons = tokenizer.convert_ids_to_tokens(ids)
    # The vocabulary stays in memory inside the private child.
    assert tokenizer(" ".join(codons), add_special_tokens=False)["input_ids"] == ids
    for sequence in cds.values():
        prepared = prepare_sequence(sequence, modality="dna", codon_mode=True, max_units=1022)
        encoded = tokenizer(prepared.text, add_special_tokens=False)["input_ids"]
        assert len(encoded) == prepared.used and all(token in ids for token in encoded)
except Exception as exc:
    fallback = dict(category=category, model_key=sys.argv[3], revision=sys.argv[4], runtime=sys.argv[5])
    Path(sys.argv[2]).write_text(json.dumps(exc.details if isinstance(exc, private_error) else fallback))
    sys.exit(1)
"""


@pytest.mark.embedding_model
@pytest.mark.skipif(
    os.environ.get("EMBEDDING_LIVE_TESTS") != "1" or not os.environ.get("KBDL_EMBEDDING_PRIVATE_CACHE"),
    reason="requires EMBEDDING_LIVE_TESTS=1 and a staged private model cache",
)
def test_private_model_cpu_in_curated_child(tmp_path):
    from tempfile import TemporaryDirectory

    import jsonschema

    from kbutillib.domains.ai.embeddings import MODEL_REGISTRY

    spec = MODEL_REGISTRY["genslm_esmc_300m"]
    root = Path(os.environ["KBDL_EMBEDDING_PRIVATE_CACHE"]).resolve()
    source = Path(__file__).resolve().parents[2] / "src"
    dependency_root = Path(jsonschema.__file__).resolve().parent.parent
    error = tmp_path / "error.json"
    with TemporaryDirectory(prefix="test-genslm-", dir=root / "modules") as modules:
        env = {
            "HOME": str(tmp_path),
            "HF_HOME": str(root / "hf-home-empty"),
            "HF_HUB_OFFLINE": "1",
            "TRANSFORMERS_OFFLINE": "1",
            "HF_MODULES_CACHE": modules,
            "KBDL_EMBEDDING_CHILD": "1",
            "PYTHONPATH": os.pathsep.join((str(source), str(dependency_root))),
            "PYTHONNOUSERSITE": "1",
            "TMPDIR": str(tmp_path),
            "PATH": os.environ.get("PATH", os.defpath),
        }
        completed = subprocess.run(
            [sys.executable, "-B", "-c", _CHILD, str(root), str(error), spec.key, spec.revision, spec.runtime],
            cwd=modules, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=500,
        )
    assert completed.returncode == 0, error.read_text() if error.exists() else "private child exited without a report"
