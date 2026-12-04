"""Command-line entry points for serving and staging embeddings."""

import argparse
import ctypes
import json
import os
from pathlib import Path
import stat
import sys


def _disable_dumpability():
    if sys.platform != "linux":
        return False
    libc = ctypes.CDLL(None)
    return libc.prctl(4, 0, 0, 0, 0) == 0 and libc.prctl(3, 0, 0, 0, 0) == 0


def _compute(args):
    private = os.environ.get("KBDL_EMBEDDING_CHILD") == "1"
    crash_controls = _disable_dumpability() if private else True
    if private:
        sys.dont_write_bytecode = True

    from .backends.genslm_esmc import PrivateModelError, _check_crash_policy
    from .registry import MODEL_REGISTRY
    from .request import EmbeddingRequest
    from .sequences import read_json

    category = "request"
    spec = None
    try:
        document = read_json(args.request)
        roots = {}
        if isinstance(document, dict) and "request" in document:
            document = dict(document)
            request_doc = document.pop("request")
            for name in ("cache_dir", "private_cache_dir", "artifacts_dir"):
                roots[name] = document.pop(name, None)
                if roots[name] is not None and not isinstance(roots[name], str):
                    raise ValueError(f"{name} must be a string")
            if document:
                raise ValueError("unknown launch configuration field")
            document = request_doc
        else:
            roots = {
                "cache_dir": os.environ.get("KBDL_EMBEDDING_MODEL_CACHE"),
                "private_cache_dir": os.environ.get("KBDL_EMBEDDING_PRIVATE_CACHE"),
                "artifacts_dir": os.environ.get("KBDL_EMBEDDING_ARTIFACTS"),
            }
        request = EmbeddingRequest.from_dict(document)
        if private:
            if len(request.models) != 1:
                raise ValueError("private child requires one model")
            spec = MODEL_REGISTRY[request.models[0]]
            if spec.distribution != "serve_only":
                raise ValueError("private child requires a serve_only model")
            category = "crash_policy"
            if not crash_controls:
                raise PermissionError("could not disable dumpability")
            _check_crash_policy(spec)

        from .driver import compute_embeddings

        category = "compute"
        compute_embeddings(
            dict(zip(request.ids, request.sequences)), models=request.models, modality=request.modality,
            layers=request.layers, translation_table=request.translation_table, max_residues=request.max_units,
            device=request.device, max_batch_units=request.max_batch_units, **roots,
            _out_dir=args.out, _source_kind=request.source_kind,
        )
    except Exception as exc:
        if not private:
            print(str(exc), file=sys.stderr)
            return 1
        if isinstance(exc, PrivateModelError):
            details = exc.details
        elif spec is not None:
            details = PrivateModelError(spec, category, "child failed").details
        else:
            details = dict(category=category, model_key=None, revision=None, runtime=None)
        args.out.mkdir(mode=0o700, exist_ok=True)
        if stat.S_ISDIR(args.out.lstat().st_mode):
            with (args.out / "error.json").open("x", encoding="utf-8") as handle:
                json.dump(details, handle)
        return 1
    return 0


def _roots(parser, *, required=False):
    parser.add_argument("--cache-dir", required=required)
    parser.add_argument("--private-cache-dir")
    parser.add_argument("--artifacts-dir")


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m kbutillib.domains.ai.embeddings")
    subparsers = parser.add_subparsers(dest="verb", required=True)
    compute = subparsers.add_parser("compute")
    compute.add_argument("--request", type=Path, required=True)
    compute.add_argument("--out", type=Path, required=True)
    ensure = subparsers.add_parser("ensure")
    ensure.add_argument("--models", required=True)
    ensure.add_argument("--verify-only", action="store_true")
    _roots(ensure, required=True)
    probe = subparsers.add_parser("check-runtime")
    probe.add_argument("--models", required=True, metavar="KEY")
    listing = subparsers.add_parser("list")
    _roots(listing)
    args = parser.parse_args(argv)

    if args.verb == "compute":
        return _compute(args)
    try:
        if args.verb == "check-runtime":
            from .runtime import runtime_errors

            errors = list(runtime_errors(args.models))
            for error in errors:
                print(error)
            return int(bool(errors))
        roots = dict(cache_dir=args.cache_dir, private_cache_dir=args.private_cache_dir,
                     artifacts_dir=args.artifacts_dir)
        if args.verb == "ensure":
            from .staging import ensure_models_downloaded

            for key in ensure_models_downloaded(args.models.split(","), **roots, verify_only=args.verify_only):
                print(f"{key}: verified")
        else:
            from .registry import MODEL_REGISTRY, spec_status

            for key, row in MODEL_REGISTRY.items():
                status = spec_status(key, **roots)
                state = "loadable" if status.loadable else f"unavailable: {status.reason}"
                print(f"{key}\t{row.family}\t{row.runtime}\t{row.distribution}\t{row.embedding_dim}\t{state}")
        return 0
    except (OSError, ValueError, RuntimeError) as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
