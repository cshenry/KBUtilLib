"""Stage pinned models or verify a complete offline installation."""

from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
import os
from pathlib import Path
from threading import Lock

from .guards import PrivateCacheGuard
from .registry import verify_staging
from .runtime import dependency_order

_UMASK_LOCK = Lock()


@dataclass(frozen=True)
class DownloadReport:
    model_key: str
    revision: str
    distribution: str


@contextmanager
def _private_umask():
    with _UMASK_LOCK:
        previous = os.umask(0o077)
        try:
            yield
        finally:
            os.umask(previous)


def ensure_models_downloaded(
    models, *, cache_dir, private_cache_dir=None, artifacts_dir=None, verify_only=False,
) -> dict[str, DownloadReport]:
    """Verify all required members, optionally fetching pinned Hugging Face snapshots."""
    if isinstance(models, (str, bytes)) or not models:
        raise ValueError("models must be a non-empty sequence of keys")
    specs = list(dependency_order(models))
    cache = Path(cache_dir).resolve()
    private_root = Path(private_cache_dir).resolve() if private_cache_dir is not None else None
    if any(spec.distribution == "serve_only" for spec in specs):
        if private_root is None:
            raise ValueError("serve_only models require private_cache_dir")
        if private_root == cache:
            raise ValueError("public and private cache roots must be distinct")
    reports = {}
    for spec in specs:
        private = spec.distribution == "serve_only"
        with _private_umask() if private and not verify_only else nullcontext():
            try:
                if not verify_only and spec.family != "horizyn":
                    root = private_root if private else cache
                    hub = root / "hf-hub"
                    if private:
                        root.mkdir(mode=0o700, exist_ok=True)
                        guard = PrivateCacheGuard(root)
                        hub.mkdir(mode=0o700, exist_ok=True)
                        guard.check(hub)
                        repo = hub / ("models--" + spec.checkpoint.replace("/", "--"))
                        # Existing paths are checked before the download can write through them.
                        if os.path.lexists(repo):
                            guard.check(repo)
                            for parent, dirs, files in os.walk(repo):
                                for name in dirs + files:
                                    guard.check(Path(parent) / name)
                        locks = hub / ".locks"
                        if os.path.lexists(locks):
                            guard.check(locks)
                            for parent, dirs, files in os.walk(locks):
                                for name in dirs + files:
                                    guard.check(Path(parent) / name)

                    from huggingface_hub import snapshot_download

                    snapshot_download(spec.checkpoint, revision=spec.revision, cache_dir=str(hub))
                verify_staging(spec, cache_dir=cache, private_cache_dir=private_root, artifacts_dir=artifacts_dir)
            except Exception as exc:
                # Hub and filesystem exceptions can include request or cache details.
                raise RuntimeError(f"{spec.key} @ {spec.revision}: staging failed ({type(exc).__name__})") from None
        reports[spec.key] = DownloadReport(spec.key, spec.revision, spec.distribution)
    return reports
