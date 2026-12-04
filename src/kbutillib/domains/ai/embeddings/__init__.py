"""Model metadata and file contracts for sequence embeddings."""

from importlib import import_module

_EXPORTS = {
    "BLOCKED_MODELS": "registry",
    "compute_embeddings": "driver",
    "run_compute_embeddings": "runner",
    "ensure_models_downloaded": "staging",
    "EmbeddingRequest": "request",
    "check_runtime": "runtime",
    "DownloadReport": "staging",
    "EmbeddingModelSpec": "registry",
    "MODEL_REGISTRY": "registry",
    "SpecStatus": "registry",
    "resolve_layer": "registry",
    "spec_status": "registry",
    "EmbeddingSet": "embedding_set",
    "SkippedError": "embedding_set",
    "SequenceSet": "sequences",
}

__all__ = list(_EXPORTS)


def __getattr__(name: str):
    if name not in _EXPORTS:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(f".{_EXPORTS[name]}", __name__), name)
    globals()[name] = value
    return value
