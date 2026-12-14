"""Launch models in curated Python runtimes and publish a single aligned set."""

from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import asdict, replace
import json
import os
from pathlib import Path
import resource
import shutil
import subprocess
import tempfile

from .backends import genslm_esmc
from .embedding_set import EmbeddingSet, _staging_directory
from .guards import PrivateCacheGuard
from .registry import MODEL_REGISTRY
from .request import EmbeddingRequest
from .runtime import interpreter_path, check_runtime
from .sequences import read_json

_MODULE = "kbutillib.domains.ai.embeddings"


def _disable_core_limit():
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))


def _private_directory(guard, parent, name):
    path = parent / name
    path.mkdir(mode=0o700, exist_ok=True)
    return _verify_private_directory(guard, path)


def _verify_private_directory(guard, path):
    verified = guard.check(path)
    if path.is_symlink() or not verified.is_dir():
        raise PermissionError("private child directory is required")
    return verified


@contextmanager
def _private_child_directories(spec, guard):
    home = None
    failed = True
    try:
        try:
            modules = _private_directory(guard, guard.root, "modules")
            modules = _private_directory(guard, modules, spec.runtime)
            parent = _private_directory(guard, guard.root, "hf-home")
            home = Path(tempfile.mkdtemp(dir=parent))
            verified_home = _verify_private_directory(guard, home)
        except (OSError, RuntimeError):
            raise genslm_esmc.PrivateModelError(spec, "private_cache", "private child directory refused") from None
        yield modules, verified_home
        failed = False
    finally:
        if home is not None:
            try:
                shutil.rmtree(home)
            except OSError:
                if not failed:
                    raise genslm_esmc.PrivateModelError(
                        spec, "private_cache", "private child directory cleanup failed",
                    ) from None


def _check_core_pattern(spec):
    try:
        pattern = genslm_esmc._read_core_pattern().strip()
    except OSError:
        pattern = ""
    if not pattern or pattern.startswith("|"):
        raise genslm_esmc.PrivateModelError(spec, "crash_policy", "core_pattern must be a file pattern")


def _launch_environment(root, modules, home):
    threads = os.environ.get("KBDL_EMBEDDING_TORCH_THREADS", "4")
    return {
        **{name: os.environ[name] for name in ("PATH", "LANG", "CUDA_VISIBLE_DEVICES") if name in os.environ},
        "HF_HUB_CACHE": str(root / "hf-hub"),
        "HF_HUB_OFFLINE": "1",
        "TRANSFORMERS_OFFLINE": "1",
        "HF_MODULES_CACHE": str(modules),
        "HF_HOME": str(home),
        "OMP_NUM_THREADS": threads,
        "MKL_NUM_THREADS": threads,
        "KBDL_EMBEDDING_TORCH_THREADS": threads,
        "PYTHONNOUSERSITE": "1",
    }


def _failure(spec, part, stderr, cache, private_cache):
    if spec.distribution == "serve_only":
        try:
            error_file = part / "error.json"
            if part.is_symlink() or error_file.is_symlink() or not error_file.is_file():
                raise ValueError("expected a regular error.json")
            error = read_json(error_file)
            category = error["category"]
            if category not in ("crash_policy", "private_child", "private_cache", "module_cache",
                                "staging", "request", "compute"):
                category = "compute"
        except (OSError, ValueError, KeyError, TypeError, RecursionError):
            category = "compute"
        detail = json.dumps(genslm_esmc.PrivateModelError(spec, category, "child failed").details)
    else:
        detail = "\n".join(stderr.splitlines()[-40:])
        roots = [(str(cache), "<public-root>")]
        if private_cache is not None:
            roots.insert(0, (str(private_cache), "<private-root>"))
        for path, placeholder in sorted(roots, key=lambda pair: -len(pair[0])):
            detail = detail.replace(path, placeholder)
    return RuntimeError(f"runtime {spec.runtime} failed for {spec.key}: {detail}")


def run_compute_embeddings(
    request, out_dir, *, runtimes, cache_dir, private_cache_dir=None, artifacts_dir=None,
    gpu_budget_gib=None, gpu_ledger_dir=None, admit_timeout_s=7200.0,
) -> EmbeddingSet:
    """Run one child per model, in order, and atomically publish the validated result."""
    document = asdict(request) if isinstance(request, EmbeddingRequest) else request
    request = EmbeddingRequest.from_dict(document)
    cache = Path(cache_dir).resolve()
    artifacts = str(Path(artifacts_dir).resolve()) if artifacts_dir is not None else None
    destination = Path(out_dir).absolute()
    if os.path.lexists(destination):
        raise FileExistsError(destination)

    specs = [MODEL_REGISTRY[key] for key in request.models]
    private_specs = {spec.runtime: spec for spec in specs if spec.distribution == "serve_only"}
    interpreters = {}
    for label, path in runtimes.items():
        try:
            interpreters[label] = interpreter_path(label, path)
        except (ValueError, OSError):
            if label in private_specs:
                raise genslm_esmc.PrivateModelError(
                    private_specs[label], "request", "invalid runtime interpreter",
                ) from None
            raise
    guard = None
    for spec in specs:
        private = spec.distribution == "serve_only"
        if spec.runtime not in interpreters:
            if private:
                raise genslm_esmc.PrivateModelError(spec, "request", "runtime requires an interpreter path")
            raise ValueError(f"runtime {spec.runtime} requires an interpreter path")
        if private:
            _check_core_pattern(spec)
            if guard is None:
                if private_cache_dir is None:
                    raise genslm_esmc.PrivateModelError(spec, "private_cache", "private_cache_dir is required")
                try:
                    guard = PrivateCacheGuard(private_cache_dir)
                except (OSError, RuntimeError, ValueError):
                    raise genslm_esmc.PrivateModelError(spec, "private_cache", "private cache root refused") from None
                if guard.root == cache:
                    raise genslm_esmc.PrivateModelError(
                        spec, "private_cache", "public and private cache roots must be distinct",
                    )

    private_cache = guard.root if guard else None
    if guard is None and private_cache_dir is not None:
        private_cache = Path(private_cache_dir).resolve()

    ledger = None
    if gpu_budget_gib is not None and request.device != "cpu":
        from .gpu_ledger import GpuLedger

        ledger = GpuLedger(gpu_budget_gib, gpu_ledger_dir, admit_timeout_s)
    hint = int(request.device.split(":")[1]) if (request.device or "").startswith("cuda:") else None
    matrices = {}
    manifest = {}
    with _staging_directory(dir=destination.parent, prefix=".embedding-run-") as staging, ExitStack() as parts:
        parts.callback(matrices.clear)
        for index, spec in enumerate(specs):
            key = spec.key
            work = staging / str(index)
            work.mkdir(mode=0o700)
            private = spec.distribution == "serve_only"
            if private:
                directories = _private_child_directories(spec, guard)
            else:
                modules, home = work / "modules", work / "home"
                for path in (modules, home):
                    path.mkdir(mode=0o700)
                directories = nullcontext((modules, home))

            with directories as (modules, home):
                cwd = modules if private else work
                env = _launch_environment(guard.root if private else cache, modules, home)
                if private:
                    env["KBDL_EMBEDDING_CHILD"] = "1"
                interpreter = interpreters[spec.runtime]
                try:
                    errors = check_runtime(interpreter, key)
                except (OSError, subprocess.SubprocessError):
                    if private:
                        raise genslm_esmc.PrivateModelError(spec, "private_child", "runtime probe failed") from None
                    raise
                if errors:
                    if private:
                        raise genslm_esmc.PrivateModelError(spec, "private_child", "runtime probe failed")
                    detail = "\n".join(errors)
                    raise RuntimeError(f"runtime {spec.runtime} failed for {key}: {detail}")

                request_path, part = work / "request.json", work / "part"
                layers = {key: request.layers[key]} if key in request.layers else {}
                reservation = ledger.reserve(key, spec.reserve_gib, hint) if ledger else nullcontext()
                with reservation as lease:
                    mode = "codon" if request.modality == "dna" and "codon" in spec.max_units else "protein"
                    child = replace(
                        request, models=(key,), layers=layers,
                        max_units=min(request.max_units, spec.max_units[mode]),
                        device=f"cuda:{lease.ordinal}" if lease is not None else request.device,
                    )
                    request_path.write_text(json.dumps({
                        "request": asdict(child),
                        "cache_dir": None if private else str(cache),
                        "private_cache_dir": str(guard.root) if private else None,
                        "artifacts_dir": None if private else artifacts,
                    }), encoding="utf-8")
                    if private:
                        _check_core_pattern(spec)
                    command = [interpreter, "-m", _MODULE, "compute", "--request", str(request_path), "--out", str(part)]
                    with subprocess.Popen(
                        command,
                        env=env, cwd=cwd, preexec_fn=_disable_core_limit, umask=0o077,
                        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL if private else subprocess.PIPE, text=True, errors="replace",
                    ) as process:
                        try:
                            if lease is not None:
                                lease.bind(process.pid)
                            _, stderr = process.communicate()
                        except BaseException:
                            process.kill()
                            process.wait()
                            raise
            if process.returncode:
                raise _failure(spec, part, stderr, cache, private_cache)

            try:
                opened = parts.enter_context(EmbeddingSet.open(part))
            except Exception:
                if private:
                    raise _failure(spec, part, None, cache, private_cache) from None
                raise
            if (
                opened.ids != request.ids
                or opened.manifest.get("source_kind") != request.source_kind
                or opened.manifest.get("modality") != request.modality
                or opened.manifest["models"].keys() != {key}
                or opened.manifest["models"][key]["distribution"] != spec.distribution
            ):
                raise ValueError(f"runtime {spec.runtime} returned a mismatched part for {key}")
            if not manifest:
                manifest = {name: value for name, value in opened.manifest.items() if name != "models"}
            manifest.setdefault("models", {})[key] = opened.manifest["models"][key]
            matrices[key] = opened.vectors(key)
        return EmbeddingSet.write(destination, manifest, request.ids, matrices)
