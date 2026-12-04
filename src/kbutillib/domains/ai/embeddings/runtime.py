"""Dependency probes for the interpreter assigned to each registry model."""

from functools import lru_cache
from importlib import import_module
from importlib.metadata import PackageNotFoundError, version
import os
from pathlib import Path
import re
import subprocess

from packaging.specifiers import SpecifierSet

from kbutillib import __version__

from .registry import BLOCKED_MODELS, MODEL_REGISTRY


def interpreter_path(label, value):
    # Keep the original venv path: resolving its Python symlink loses pyvenv.cfg.
    if isinstance(value, str) and value and not any(char in value for char in ("\0", "\n", "\r")):
        path = Path(value)
        if (path.is_absolute() and re.fullmatch(r"(?:python|pypy)(?:[0-9]+(?:\.[0-9]+)*)?", path.name)
                and path.is_file() and os.access(path, os.X_OK)):
            return str(path)
    raise ValueError(f"runtime {label} requires an absolute executable interpreter path")


def dependency_order(models):
    seen = set()

    def visit(key):
        if key in seen:
            return
        if key not in MODEL_REGISTRY:
            raise ValueError(f"unknown embedding model {key!r}")
        if key in BLOCKED_MODELS:
            raise ValueError(f"{key} is unavailable: {BLOCKED_MODELS[key]}")
        seen.add(key)
        spec = MODEL_REGISTRY[key]
        for dependency in spec.depends_on:
            yield from visit(dependency)
        yield spec

    for key in models:
        yield from visit(key)


def requirement_error(spec, package, constraint, lookup):
    try:
        installed = lookup(package)
    except PackageNotFoundError:
        installed = None
    if installed is None or (constraint and installed not in SpecifierSet(constraint)):
        return (f"{spec.key} requires {package}{constraint} (installed: {installed or 'missing'}); "
                f"use runtime {spec.runtime}")
    return None


def runtime_errors(key):
    requirements = set()
    for spec in dependency_order((key,)):
        try:
            import_module(f".backends.{spec.family}", __package__)
        except Exception as exc:
            yield f"{spec.key}: backend import failed ({type(exc).__name__})"
        for package, constraint in spec.requires.items():
            if (package, constraint) in requirements:
                continue
            requirements.add((package, constraint))
            error = requirement_error(spec, package, constraint, version)
            if error is not None:
                yield error


@lru_cache(maxsize=128)
def _probe(interpreter, key, library_version):
    env = {name: os.environ[name] for name in ("PATH", "LANG") if name in os.environ}
    env.update(PYTHONNOUSERSITE="1", HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1")
    result = subprocess.run(
        [interpreter, "-m", __package__, "check-runtime", "--models", key],
        env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        text=True, errors="replace", timeout=60,
    )
    return tuple(result.stdout.splitlines() or ["runtime probe failed"]) if result.returncode else ()


def check_runtime(interpreter, model):
    """Return unmet requirements, cached per interpreter, model and library version."""
    return _probe(interpreter_path(MODEL_REGISTRY[model].runtime, interpreter), model, __version__)
