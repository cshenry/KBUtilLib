"""Read and write the KBDL EmbeddingSet v1 directory format."""

from __future__ import annotations

import json
import math
import os
import re
import stat
import tempfile
from collections.abc import Mapping, Sequence
from contextlib import contextmanager, suppress
from functools import lru_cache
from importlib.resources import files
from pathlib import Path

import numpy as np
from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError

from .sequences import _reject_json_constant, _unique_object, validate_ids

_MODEL_KEY = re.compile(r"[a-z0-9_]+")


class SkippedError(ValueError):
    """The requested sequence was skipped for this model."""

    def __init__(self, key: str, identifier: str, reason: str):
        self.key = key
        self.identifier = identifier
        self.reason = reason
        super().__init__(f"{key}: {identifier!r} skipped ({reason})")


@lru_cache(maxsize=1)
def _manifest_validator() -> Draft202012Validator:
    schema = files(__package__).joinpath("embedding_set_v1.schema.json").read_text(encoding="utf-8")
    return Draft202012Validator(json.loads(schema))


def _validate_manifest(manifest: dict) -> None:
    models = manifest.get("models") if isinstance(manifest, dict) else None
    if isinstance(models, dict) and any(
        not isinstance(key, str) or not _MODEL_KEY.fullmatch(key) for key in models
    ):
        raise ValueError("invalid model key")
    try:
        _manifest_validator().validate(manifest)
    except ValidationError as exc:
        field = ".".join(map(str, exc.absolute_path))
        raise ValueError(f"invalid manifest {field}: {exc.message}") from exc
    for key, model in models.items():
        if model["key"] != key:
            raise ValueError(f"{key}: inner key does not match model map key")
    if any(model["distribution"] == "serve_only" for model in models.values()):
        if manifest.get("visibility") != "private":
            raise ValueError("serve_only sets require private visibility")


@contextmanager
def _staging_directory(*, dir, prefix):
    temporary = tempfile.TemporaryDirectory(dir=dir, prefix=prefix)
    try:
        yield Path(temporary.name)
    except BaseException:
        # Preserve the operation's exception if staging removal also fails.
        with suppress(OSError):
            temporary.cleanup()
        raise
    else:
        temporary.cleanup()


def _close_mappings(matrices):
    # NumPy exposes no public memmap close method. Explicitly close the mmap
    # even when a view (including one held by a traceback) still refers to it.
    for matrix in matrices.values():
        matrix._mmap.close()
    matrices.clear()


def _open_member(path: Path):
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError(f"{path.name}: expected a regular file")
    descriptor = os.open(path, flags)
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError(f"{path.name}: expected a regular file with one link")
        return os.fdopen(descriptor, "rb")
    except BaseException:
        os.close(descriptor)
        raise


def _matrix(path: Path, rows: int, model: dict) -> np.ndarray:
    with _open_member(path) as handle:
        version = np.lib.format.read_magic(handle)
        if version == (1, 0):
            shape, fortran, dtype = np.lib.format.read_array_header_1_0(handle)
        elif version == (2, 0):
            shape, fortran, dtype = np.lib.format.read_array_header_2_0(handle)
        else:
            raise ValueError(f"{path.name}: unsupported NPY version {version}")
        if len(shape) != 2:
            raise ValueError(f"{path.name}: expected a 2-D matrix")
        if shape[0] != rows:
            raise ValueError(f"{path.name}: wrong row count")
        if shape[1] != model["embedding_dim"]:
            raise ValueError(f"{path.name}: wrong width")
        if dtype.str != "<f4":
            raise ValueError(f"{path.name}: expected little-endian float32")
        if fortran:
            raise ValueError(f"{path.name}: expected C order")
        offset = handle.tell()
        expected = offset + math.prod(shape) * dtype.itemsize
        size = os.fstat(handle.fileno()).st_size
        if size != expected:
            defect = "trailing bytes" if size > expected else "truncated payload"
            raise ValueError(f"{path.name}: {defect}")
        return np.memmap(handle, dtype=dtype, mode="r", offset=offset, shape=shape)


def _validate_rows(matrix: np.ndarray, ids: tuple[str, ...], positions: dict[str, int], model: dict) -> None:
    key = model["key"]
    skipped, truncated = model["skipped"], model["truncated"]
    if (skipped.keys() | truncated.keys()) - positions.keys():
        raise ValueError(f"{key}: skipped or truncated id absent from ids.txt")
    if any(entry["used"] >= entry["original"] for entry in truncated.values()):
        raise ValueError(f"{key}: truncated lengths must satisfy used < original")
    for name, actual in (
        ("n_embedded", len(ids) - len(skipped)),
        ("n_skipped", len(skipped)),
        ("n_truncated", len(truncated)),
    ):
        if model.get(name) is not None and model[name] != actual:
            raise ValueError(f"{key}: wrong {name}")
    # Scan bounded slices even for results with millions of rows.
    batch_rows = max(1, 262144 // matrix.shape[1])
    for start in range(0, len(ids), batch_rows):
        end = min(start + batch_rows, len(ids))
        mask = np.fromiter((identifier in skipped for identifier in ids[start:end]), dtype=bool)
        batch = matrix[start:end]
        if not np.isnan(batch[mask]).all():
            raise ValueError(f"{key}: skipped rows must be all-NaN")
        if not np.isfinite(batch[~mask]).all():
            raise ValueError(f"{key}: non-finite embedded row")


class EmbeddingSet:
    """A validated directory with read-only matrices aligned to ordered ids."""

    def __init__(self, path: Path, manifest: dict, ids: tuple[str, ...], positions: dict, matrices: dict):
        self.path = path
        self.manifest = manifest
        self.ids = ids
        self._positions = positions
        self._matrices = matrices
        self._temporary_directory: tempfile.TemporaryDirectory | None = None
        self._skipped = {key: model["skipped"].copy() for key, model in manifest["models"].items()}

    @classmethod
    def open(cls, path: str | Path) -> EmbeddingSet:
        root = Path(path)
        if not stat.S_ISDIR(root.lstat().st_mode):
            raise ValueError("EmbeddingSet must be a directory")
        with _open_member(root / "manifest.json") as handle:
            manifest = json.loads(handle.read().decode("utf-8"), object_pairs_hook=_unique_object,
                                  parse_constant=_reject_json_constant)
        _validate_manifest(manifest)

        expected = {"manifest.json", "ids.txt", *(f"{key}.npy" for key in manifest["models"])}
        members = {member.name for member in root.iterdir()}
        for name in members:
            if not stat.S_ISREG((root / name).lstat().st_mode):
                raise ValueError(f"{name}: expected a regular file")
        if expected - members:
            raise ValueError(f"missing files: {sorted(expected - members)}")
        if members - expected:
            raise ValueError(f"extra files: {sorted(members - expected)}")

        with _open_member(root / "ids.txt") as handle:
            ids_text = handle.read().decode("utf-8")
        if not ids_text.endswith("\n"):
            raise ValueError("ids.txt must end with LF")
        ids = tuple(ids_text[:-1].split("\n"))
        validate_ids(ids)
        if manifest["n_sequences"] != len(ids):
            raise ValueError("n_sequences does not match ids.txt")
        positions = {identifier: index for index, identifier in enumerate(ids)}
        result = cls(root, manifest, ids, positions, {})
        result._map_matrices(validate_rows=True)
        return result

    def _map_matrices(self, *, validate_rows: bool) -> None:
        try:
            for key, model in self.manifest["models"].items():
                matrix = _matrix(self.path / f"{key}.npy", len(self.ids), model)
                self._matrices[key] = matrix
                if validate_rows:
                    _validate_rows(matrix, self.ids, self._positions, model)
        except BaseException:
            _close_mappings(self._matrices)
            raise

    @classmethod
    def write(
        cls, path: str | Path, manifest: Mapping, ids: Sequence[str], matrices: Mapping[str, np.ndarray],
    ) -> EmbeddingSet:
        """Validate and publish a new set at path using the canonical encoding."""
        root = Path(path)
        if os.path.lexists(root):
            raise FileExistsError(root)
        ids = tuple(ids)
        validate_ids(ids)
        document = dict(manifest)
        document.setdefault("schema_version", 1)
        document.setdefault("n_sequences", len(ids))
        models = document.get("models")
        if isinstance(models, Mapping) and any(
            isinstance(model, Mapping) and model.get("distribution") == "serve_only"
            for model in models.values()
        ):
            document["visibility"] = "private"
        _validate_manifest(document)
        if matrices.keys() != document["models"].keys():
            raise ValueError("matrix keys must match manifest models")
        with _staging_directory(dir=root.parent, prefix=".embedding-set-") as staging:
            staged = staging / "set"
            staged.mkdir(mode=0o700)
            manifest_text = json.dumps(document, ensure_ascii=False, sort_keys=True,
                                       separators=(",", ":"), allow_nan=False)
            (staged / "manifest.json").write_bytes((manifest_text + "\n").encode("utf-8"))
            (staged / "ids.txt").write_bytes(("\n".join(ids) + "\n").encode("utf-8"))
            for key, matrix in matrices.items():
                array = np.asarray(matrix, dtype="<f4", order="C")
                np.save(staged / f"{key}.npy", array, allow_pickle=False)
            result = cls.open(staged)
            result.close()
            staged.rename(root)
        result.path = root
        # The rename published the files whose rows were already validated.
        result._map_matrices(validate_rows=False)
        return result

    def close(self) -> None:
        """Release mappings, then clean up any owned download directory.

        Arrays previously obtained from this set must no longer be used.
        """
        _close_mappings(self._matrices)
        if self._temporary_directory is not None:
            self._temporary_directory.cleanup()
            self._temporary_directory = None

    def __enter__(self) -> EmbeddingSet:
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        self.close()

    def vectors(self, key: str) -> np.ndarray:
        """Return the read-only matrix, which is valid only until close()."""
        return self._matrices[key]

    def get(self, key: str, identifier: str) -> np.ndarray:
        matrix = self.vectors(key)
        reason = self._skipped[key].get(identifier)
        if reason is not None:
            raise SkippedError(key, identifier, reason)
        return matrix[self._positions[identifier]]
