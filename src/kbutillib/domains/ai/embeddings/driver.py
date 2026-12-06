"""In-process sequence embedding through offline encoders."""

from __future__ import annotations

import hashlib
import os
import shutil
import tempfile
from collections.abc import Mapping, Sequence
from contextlib import nullcontext
from datetime import datetime, timezone
from importlib.metadata import version
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING

import numpy as np

from kbutillib import __version__

from .backends import esmc, genslm_esmc, hf_encoder, horizyn
from .guards import sha256_file
from .registry import BLOCKED_MODELS, MODEL_REGISTRY, resolve_layer, spec_status, verify_staging
from .runtime import requirement_error
from .sequences import Modality, prepare_sequence, validate_sequence_map
from .translate import SequenceSkip, TranslationTable, _validate_table

if TYPE_CHECKING:
    from .embedding_set import EmbeddingSet

_LOADERS = {"hf_encoder": hf_encoder.load, "esmc": esmc.load, "genslm_esmc": genslm_esmc.load}
_MODEL_LOCK = Lock()
_RESIDENT = None


def _check_runtime(spec):
    for package, constraint in spec.requires.items():
        error = requirement_error(spec, package, constraint, version)
        if error is not None:
            raise RuntimeError(error)


def _device(torch, requested):
    if requested is not None:
        device = torch.device(requested)
        if device.type != "cuda":
            return device
        count = torch.cuda.device_count()
        index = device.index if device.index is not None else torch.cuda.current_device() if count else 0
        if not 0 <= index < count:
            raise ValueError(f"{requested} is outside the visible CUDA devices")
        return torch.device("cuda", index)
    if not torch.cuda.is_available():
        return torch.device("cpu")
    index = max(range(torch.cuda.device_count()), key=lambda i: torch.cuda.mem_get_info(i)[0])
    return torch.device("cuda", index)


def _override_revision(checkpoint):
    weights = sorted(
        path for path in checkpoint.iterdir()
        if path.is_file() and path.suffix in (".bin", ".safetensors")
    )
    config = checkpoint / "config.json"
    if not weights or not config.is_file():
        raise ValueError("checkpoint_override must contain config.json and model weights")
    indexes = sorted(checkpoint.glob("*.index.json"))
    digest = hashlib.sha256()
    for path in (config, *indexes, *weights):
        digest.update(path.name.encode() + b"\0" + bytes.fromhex(sha256_file(path)))
    return digest.hexdigest()


def _checkpoint_override(path):
    checkpoint = Path(path).resolve(strict=True)
    return str(checkpoint), _override_revision(checkpoint)


def _evict(torch):
    global _RESIDENT
    if _RESIDENT is not None:
        evicted_device = _RESIDENT[0][2]
        _RESIDENT = None
        if evicted_device.type == "cuda":
            torch.cuda.empty_cache()


def _loaded(torch, spec, checkpoint, revision, hub, device, dtype):
    global _RESIDENT
    loader = _LOADERS[spec.family]
    # Compare the full immutable spec as well as the effective load context.
    key = checkpoint, revision, device, dtype, spec, hub, loader
    if _RESIDENT is not None and _RESIDENT[0] != key:
        _evict(torch)
    if _RESIDENT is None:
        loaded = loader(
            spec, checkpoint=checkpoint, revision=revision, cache_dir=hub, device=device, dtype=dtype,
        )
        _RESIDENT = key, loaded
    return _RESIDENT[1]


def _batches(rows, budget, specials):
    batch, tokens = [], 0
    for row in rows:
        cost = row[1].used + specials
        if cost > budget:
            raise ValueError(f"{row[0]!r} needs {cost} tokens, exceeding max_batch_units {budget}")
        if tokens + cost > budget:
            yield batch
            batch, tokens = [], 0
        batch.append(row)
        tokens += cost
    if batch:
        yield batch


def _select_hidden(outputs, spec, block, selector):
    if selector == "last_hidden_state":
        return outputs.last_hidden_state
    return outputs.hidden_states[spec.hidden_state_index(block)]


def _infer(torch, spec, loaded, batch, device, mode, block, selector, *, legacy=False):
    tokenizer, model = loaded
    with torch.no_grad() if torch is not None else nullcontext():
        if legacy:
            texts = [text for _, text in batch]
            lengths = [len(text.split()) for text in texts]
            encoded = tokenizer.batch_encode_plus(
                texts, add_special_tokens=True, padding="longest", return_tensors="pt",
            )
        else:
            texts = [hf_encoder.pre_tokenise(spec, prepared.text) for _, prepared in batch]
            lengths = [prepared.used for _, prepared in batch]
            encoded = tokenizer(texts, padding=True, return_tensors="pt")
        if spec.family == "genslm_esmc":
            outputs = genslm_esmc.forward(model, encoded, device, mode)
        else:
            if legacy:
                inputs = {key: encoded[key].to(device) for key in ("input_ids", "attention_mask")}
            else:
                inputs = {key: tensor.to(device) for key, tensor in encoded.items()}
                inputs["output_hidden_states"] = selector == "hidden_states"
            outputs = model(**inputs)
        hidden = _select_hidden(outputs, spec, block, selector)
        if not legacy and hidden.shape[-1] != spec.embedding_dim:
            raise ValueError(f"{spec.key}: expected embedding_dim {spec.embedding_dim}, got {hidden.shape[-1]}")
        vectors = []
        for i, length in enumerate(lengths):
            if length == 0:  # Legacy empty sequences get a zero vector.
                vectors.append(np.zeros(spec.embedding_dim, dtype=np.float32))
                continue
            residues = hidden[i, spec.biological_span(mode, length)]
            if legacy:
                vector = residues.float().mean(dim=0).detach().cpu().numpy().copy()
            else:
                vector = residues.mean(dim=0, dtype=torch.float32).cpu().numpy()
            vectors.append(vector)
        return vectors


def _infer_with_backoff(torch, spec, loaded, batch, device, mode, block, selector, *, legacy=False):
    try:
        return _infer(torch, spec, loaded, batch, device, mode, block, selector, legacy=legacy)
    except RuntimeError as exc:
        oom = (
            "out of memory" in str(exc).lower() if legacy
            else isinstance(exc, torch.cuda.OutOfMemoryError)
        )
        if not oom or len(batch) == 1:
            raise
    # Leave the exception scope before retrying so its traceback releases tensors.
    if torch is not None and (not legacy or str(device).startswith("cuda")):
        torch.cuda.empty_cache()
    middle = len(batch) // 2
    return (
        _infer_with_backoff(torch, spec, loaded, batch[:middle], device, mode, block, selector, legacy=legacy)
        + _infer_with_backoff(torch, spec, loaded, batch[middle:], device, mode, block, selector, legacy=legacy)
    )


def _compute_legacy_prott5(batches, device, cache_dir, checkpoint_override, model_path, loaded):
    spec = MODEL_REGISTRY["prott5"]
    try:
        import torch
    except ImportError:
        if loaded is None:
            raise
        torch = None
    # The legacy API reads T5EncoderModel.last_hidden_state directly.
    results = {}
    with _MODEL_LOCK:
        if loaded is None:
            _check_runtime(spec)
            if checkpoint_override is not None:
                checkpoint, revision = _checkpoint_override(checkpoint_override)
            elif model_path != spec.checkpoint:
                # The legacy constructor also accepts a custom Hub id.
                checkpoint, revision = model_path, None
            else:
                checkpoint, revision = spec.checkpoint, spec.revision
            root = cache_dir if cache_dir is not None else os.environ.get("KBDL_EMBEDDING_MODEL_CACHE")
            hub = str(Path(root).resolve() / "hf-hub") if root is not None else None
            dtype = torch.float16 if device == "cuda" else torch.float32
            device = _device(torch, device)
            loaded = _loaded(torch, spec, checkpoint, revision, hub, device, dtype)
        for batch in batches:
            vectors = _infer_with_backoff(
                torch, spec, loaded, batch, device, "protein", None, "last_hidden_state", legacy=True,
            )
            results.update((identifier, vector) for (identifier, _), vector in zip(batch, vectors, strict=True))
    return results


def _compute_model(torch, transformers_version, spec, sequences, modality, translation_table,
                   max_residues, max_batch_units, block, selector, hub, device, override,
                   artifact=None):
    if artifact is not None:
        prott5 = MODEL_REGISTRY[spec.depends_on[0]]
        try:
            upstream, intermediate = _compute_model(
                torch, transformers_version, prott5, sequences, modality, translation_table,
                max_residues, max_batch_units, *resolve_layer(prott5.key), hub, device, None,
            )
        finally:
            _evict(torch)
        matrix = horizyn.encode(spec, artifact, intermediate, device, upstream["n_embedded"])
        metadata = dict(
            upstream,
            key=spec.key, family=spec.family, distribution=spec.distribution,
            checkpoint=spec.checkpoint, revision=spec.revision, license=spec.license,
            runtime=spec.runtime, compute_dtype="float32", embedding_dim=spec.embedding_dim,
            layer=block, layer_block=block, layer_selector=selector, pooling="target_encoder",
            native_normalised=spec.native_normalised,
            stages={
                "prott5": {
                    field: upstream[field]
                    for field in ("revision", "layer", "layer_block", "layer_selector", "compute_dtype")
                },
                "target_encoder": {"sha256": spec.revision, "compute_dtype": "float32"},
            },
        )
        return metadata, matrix

    mode = "codon" if modality == "dna" and "codon" in spec.max_units else "protein"
    model_input = (
        "codons" if mode == "codon" else "translated_protein" if modality == "dna" else "protein"
    )
    rows, skipped, truncated = [], {}, {}
    for identifier, sequence in sequences.items():
        try:
            prepared = prepare_sequence(
                sequence, modality=modality, max_units=min(max_residues, spec.max_units[mode]),
                codon_mode=mode == "codon", translation_table=translation_table,
            )
        except SequenceSkip as exc:
            skipped[identifier] = str(exc)
            continue
        rows.append((identifier, prepared))
        if prepared.truncated:
            truncated[identifier] = prepared.truncated

    checkpoint, revision = override or (spec.checkpoint, spec.revision)
    dtype_name = spec.compute_dtype_gpu if device.type == "cuda" else "fp32"
    dtype = {"fp16": torch.float16, "bf16": torch.bfloat16, "fp32": torch.float32}[dtype_name]
    matrix = np.full((len(sequences), spec.embedding_dim), np.nan, dtype=np.float32)
    if rows:
        budget = min(max_batch_units, spec.max_batch_units or max_batch_units)
        batches = list(_batches(rows, budget, len(spec.specials[mode])))
        positions = {identifier: i for i, identifier in enumerate(sequences)}
        loaded = _loaded(torch, spec, checkpoint, revision, hub, device, dtype)
        for batch in batches:
            vectors = _infer_with_backoff(torch, spec, loaded, batch, device, mode, block, selector)
            for (identifier, _), vector in zip(batch, vectors, strict=True):
                if not np.isfinite(vector).all():
                    raise ValueError(
                        f"{spec.key}: non-finite embedding for {identifier!r} "
                        f"with transformers {transformers_version}"
                    )
                matrix[positions[identifier]] = vector

    metadata = {
        "key": spec.key, "family": spec.family, "distribution": spec.distribution,
        "checkpoint": spec.checkpoint, "revision": revision, "license": spec.license,
        "runtime": spec.runtime, "device": str(device), "compute_dtype": str(dtype).removeprefix("torch."),
        "torch_version": str(torch.__version__), "transformers_version": transformers_version,
        "storage_dtype": "float32", "embedding_dim": spec.embedding_dim,
        "layer": "final" if selector == "last_hidden_state" else block,
        "layer_block": block, "layer_selector": selector, "pooling": "mean_biological_tokens",
        "model_input": model_input, "translation_table": translation_table if modality == "dna" else None,
        "native_normalised": spec.native_normalised, "skipped": skipped, "truncated": truncated,
        "n_embedded": len(rows), "n_skipped": len(skipped), "n_truncated": len(truncated),
    }
    return metadata, matrix


def compute_embeddings(
    sequences: Mapping[str, str],
    *,
    models: Sequence[str],
    modality: Modality,
    layers: Mapping[str, int | str] | None = None,
    translation_table: TranslationTable = 11,
    max_residues: int = 5000,
    cache_dir: str | None = None,
    private_cache_dir: str | None = None,
    artifacts_dir: str | None = None,
    device: str | None = None,
    max_batch_units: int = 4096,
    checkpoint_override: str | None = None,
    _out_dir: Path | None = None,
    _source_kind: str = "sequences",
    _prott5_batches=None,
    _prott5_checkpoint=None,
    _prott5_loaded=None,
) -> EmbeddingSet | dict:
    """Compute an opened embedding set in a temporary directory owned by the caller."""
    if _prott5_batches is not None:
        if list(models) != ["prott5"] or modality != "protein":
            raise ValueError("legacy ProtT5 preparation requires only prott5 and protein input")
        return _compute_legacy_prott5(
            _prott5_batches, device, cache_dir, checkpoint_override, _prott5_checkpoint, _prott5_loaded,
        )
    from .embedding_set import EmbeddingSet

    validate_sequence_map(sequences)
    sequences = dict(sequences)
    if modality not in ("protein", "dna"):
        raise ValueError("modality must be protein or dna")
    _validate_table(translation_table)
    for name, value in (("max_residues", max_residues), ("max_batch_units", max_batch_units)):
        if type(value) is not int or value < 1:
            raise ValueError(f"{name} must be a positive integer")
    if isinstance(models, (str, bytes)) or not models or any(not isinstance(key, str) for key in models):
        raise ValueError("models must be a non-empty sequence of keys")
    keys = list(dict.fromkeys(models))
    if checkpoint_override is not None and keys != ["prott5"]:
        raise ValueError("checkpoint_override requires exactly one distinct model, prott5")
    if layers is None:
        layers = {}
    if not isinstance(layers, Mapping) or layers.keys() - set(keys):
        raise ValueError("layers must map requested model keys to layer selectors")
    if any(type(value) not in (int, str) for value in layers.values()):
        raise ValueError("layer selectors must be integers or strings")

    specs = []
    private_hubs = {}
    for key in keys:
        if key in BLOCKED_MODELS:
            raise ValueError(f"{key} is unavailable: {BLOCKED_MODELS[key]}")
        if key not in MODEL_REGISTRY:
            raise ValueError(f"unknown embedding model {key!r}")
        spec = MODEL_REGISTRY[key]
        if spec.distribution == "serve_only":
            private_hubs[key] = genslm_esmc.verify(spec, private_cache_dir)
        if spec.family not in _LOADERS and spec.family != "horizyn":
            raise NotImplementedError(f"{key}: {spec.family} backend is unavailable")
        if modality not in spec.modalities:
            raise ValueError(f"{key} does not accept {modality}")
        specs.append((spec, *resolve_layer(key, layers.get(key))))
        _check_runtime(spec)
        for dependency in spec.depends_on:
            if dependency in BLOCKED_MODELS:
                raise ValueError(f"{key} depends on {dependency}: {BLOCKED_MODELS[dependency]}")
            _check_runtime(MODEL_REGISTRY[dependency])

    import torch
    import transformers

    root = cache_dir if cache_dir is not None else os.environ.get("KBDL_EMBEDDING_MODEL_CACHE")
    hub = str(Path(root).resolve() / "hf-hub") if root is not None else None
    artifacts = {}
    override = None
    if checkpoint_override is not None:
        override = _checkpoint_override(checkpoint_override)
    else:
        for spec, _, _ in specs:
            if spec.key in private_hubs:
                continue
            if spec.family == "horizyn":
                for dependency in spec.depends_on:
                    status = spec_status(dependency, cache_dir=root)
                    if not status.loadable:
                        raise FileNotFoundError(f"{spec.key} depends on {dependency}: {status.reason}")
                artifacts[spec.key] = verify_staging(spec, cache_dir=root, artifacts_dir=artifacts_dir)
            elif root is not None:
                status = spec_status(spec.key, cache_dir=root, artifacts_dir=artifacts_dir)
                if not status.loadable:
                    raise FileNotFoundError(status.reason)

    manifest = {
        "created_at": datetime.now(timezone.utc).isoformat(),
        "modality": modality, "source_kind": _source_kind, "kbutillib_version": __version__, "models": {},
    }
    matrices = {}
    with _MODEL_LOCK:
        selected_device = _device(torch, device)
        torch.set_num_threads(int(os.environ.get("KBDL_EMBEDDING_TORCH_THREADS", "4")))
        for spec, block, selector in specs:
            metadata, matrix = _compute_model(
                torch, transformers.__version__, spec, sequences, modality, translation_table,
                max_residues, max_batch_units, block, selector, private_hubs.get(spec.key, hub),
                selected_device, override, artifacts.get(spec.key),
            )
            manifest["models"][spec.key] = metadata
            matrices[spec.key] = matrix

    if _out_dir is not None:
        return EmbeddingSet.write(_out_dir, manifest, tuple(sequences), matrices)

    directory = Path(tempfile.mkdtemp(prefix="kbutillib-embeddings-"))
    try:
        return EmbeddingSet.write(directory / "set", manifest, tuple(sequences), matrices)
    except BaseException:
        shutil.rmtree(directory, ignore_errors=True)
        raise
