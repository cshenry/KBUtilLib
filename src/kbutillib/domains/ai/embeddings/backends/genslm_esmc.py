"""Offline GenSLM-ESMC loading and modality-specific forward calls."""

import ctypes
import json
import os
import sys
from pathlib import Path

from ..guards import PrivateCacheGuard, sha256_file
from ..registry import verify_staging

_CORE_PATTERN = Path("/proc/sys/kernel/core_pattern")
_PR_GET_DUMPABLE = 3


class PrivateModelError(PermissionError):
    """A path-free refusal whose fields can be forwarded by the private child."""

    def __init__(self, spec, category, reason):
        self.details = {
            "category": category, "model_key": spec.key,
            "revision": spec.revision, "runtime": spec.runtime,
        }
        super().__init__(f"{spec.key} @ {spec.revision}: {reason}")


def _read_core_pattern():
    return _CORE_PATTERN.read_text(encoding="utf-8")


def _get_core_limit():
    import resource

    return resource.getrlimit(resource.RLIMIT_CORE)


def _get_dumpable():
    return ctypes.CDLL(None).prctl(_PR_GET_DUMPABLE, 0, 0, 0, 0)


def _check_crash_policy(spec):
    try:
        if sys.platform != "linux":
            reason = "private model loading requires Linux crash controls"
        elif _get_core_limit() != (0, 0):
            reason = "RLIMIT_CORE must be (0, 0)"
        elif _get_dumpable() != 0:
            reason = "process dumpability could not be verified as disabled"
        elif not (pattern := _read_core_pattern().strip()) or pattern.startswith("|"):
            reason = "core_pattern must be a file pattern"
        else:
            return
    except (OSError, ValueError, AttributeError):
        reason = "could not verify the process crash policy"
    raise PrivateModelError(spec, "crash_policy", reason)


def _check_auto_map(snapshot, spec):
    path = snapshot / "config.json"
    if not path.exists():
        return
    config = json.loads(path.read_bytes())
    if config.get("configuration_files"):
        raise PermissionError("configuration redirects are refused")
    entries = config.get("auto_map", {})
    # The tokenizer uses Transformers' built-in ESM implementation.
    for key in ("AutoConfig", "AutoModel"):
        entry = entries.get(key)
        if entry is None:
            continue
        module, separator, cls = entry.partition(".")
        if (
            not separator or not module.isidentifier() or not cls.isidentifier()
            or module + ".py" not in (spec.code_sha256 or {})
        ):
            raise PermissionError("auto class references unpinned code")


def _check_module_cache(guard, modules, spec):
    # Transformers 4.50 reuses existing dynamic-module copies even if the
    # source in the hub was verified. Check the copies and package initializers.
    directory = modules
    for part in ("", "transformers_modules", *spec.checkpoint.split("/"), spec.revision):
        directory = directory / part
        if not directory.exists() and not directory.is_symlink():
            return
        if directory.is_symlink() or not guard.check(directory).is_dir():
            raise PermissionError("invalid dynamic module directory")
        for member in directory.iterdir():
            if member.is_symlink() or member.suffix == ".pyc" or member.name == "__pycache__":
                raise PermissionError("unverified dynamic module cache entry")
            if member.name == "__init__.py":
                if guard.check(member).stat().st_size != 0 or not member.is_file():
                    raise PermissionError("unverified dynamic module initializer")
            elif directory.name == spec.revision:
                expected = (spec.code_sha256 or {}).get(member.name)
                if not expected or not guard.check(member).is_file() or sha256_file(member) != expected:
                    raise PermissionError("unverified dynamic module copy")


def verify(spec, private_cache_dir):
    """Verify the curated process and pinned staging before importing ML packages."""
    if os.environ.get("KBDL_EMBEDDING_CHILD") != "1" or private_cache_dir is None:
        raise PrivateModelError(spec, "private_child", "serve_only; use run_compute_embeddings with private_cache_dir")
    modules = os.environ.get("HF_MODULES_CACHE")
    if not modules:
        raise PrivateModelError(spec, "module_cache", "HF_MODULES_CACHE is required")
    _check_crash_policy(spec)
    if (
        "HF_TOKEN" in os.environ
        or os.environ.get("HF_HUB_OFFLINE") != "1"
        or os.environ.get("TRANSFORMERS_OFFLINE") != "1"
    ):
        raise PrivateModelError(spec, "private_child", "private model loading requires a token-free offline environment")
    try:
        guard = PrivateCacheGuard(private_cache_dir)
        guard.check(Path.cwd())
    except (OSError, RuntimeError, ValueError):
        raise PrivateModelError(spec, "private_cache", "private root or working directory verification failed") from None
    try:
        verified = guard.check(modules)
        if verified == guard.root or not Path(modules).is_absolute():
            raise PermissionError("expected an absolute path inside the private root")
        _check_module_cache(guard, verified, spec)
    except (OSError, RuntimeError, ValueError):
        raise PrivateModelError(spec, "module_cache", "HF_MODULES_CACHE verification failed") from None
    try:
        snapshot = verify_staging(spec, private_cache_dir=guard.root)
        _check_auto_map(snapshot, spec)
    except (OSError, RuntimeError, ValueError, AttributeError):
        raise PrivateModelError(spec, "staging", "pinned private snapshot verification failed") from None
    return str(guard.root / "hf-hub")


def load(spec, *, checkpoint, revision, cache_dir, device, dtype):
    if (checkpoint, revision) != (spec.checkpoint, spec.revision):
        raise PrivateModelError(spec, "staging", "private checkpoint override refused")

    if cache_dir is None:
        raise PrivateModelError(spec, "private_cache", "private hub is required")
    verified_hub = verify(spec, Path(cache_dir).parent)
    if cache_dir != verified_hub:
        raise PrivateModelError(spec, "private_cache", "unverified hub location")

    from transformers import AutoModel, AutoTokenizer
    from transformers.utils.hub import HF_MODULES_CACHE

    if HF_MODULES_CACHE != os.environ.get("HF_MODULES_CACHE"):
        raise PrivateModelError(spec, "module_cache", "set HF_MODULES_CACHE before importing transformers")
    options = dict(
        revision=revision, cache_dir=cache_dir, local_files_only=True, trust_remote_code=True,
    )
    # A source digest does not authenticate an existing Python bytecode cache.
    previous = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        tokenizer = AutoTokenizer.from_pretrained(checkpoint, tokenizer_type="esm", padding_side="right", **options)
        model = AutoModel.from_pretrained(checkpoint, torch_dtype=dtype, use_safetensors=True, **options)
        return tokenizer, model.to(device).eval()
    except Exception:
        raise PrivateModelError(spec, "model_load", "private model load failed") from None
    finally:
        sys.dont_write_bytecode = previous


def forward(model, encoded, device, mode):
    prefix = "codon" if mode == "codon" else "aminoacid"
    return model(**{
        f"{prefix}_{key}": encoded[key].to(device) for key in ("input_ids", "attention_mask")
    })
