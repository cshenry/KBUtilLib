import subprocess
from pathlib import Path

import pytest

_WEIGHT_SUFFIXES = {".safetensors", ".bin", ".pt", ".ckpt", ".pth"}


def _tracked_weights(root):
    paths = subprocess.check_output(["git", "ls-files", "-z"], cwd=root).split(b"\0")
    violations = []
    for raw in filter(None, paths):
        relative = Path(raw.decode("utf-8", errors="surrogateescape"))
        if relative.suffix.lower() not in _WEIGHT_SUFFIXES:
            continue
        if any(marker in relative.as_posix().lower() for marker in ("genslm-test", "genslm-esmc")):
            violations.append(relative)
            continue
        path = root / relative
        if path.exists() and path.stat().st_size > 1_000_000:
            violations.append(relative)
    return violations


def test_no_weights_in_repo():
    root = Path(__file__).resolve().parents[1]
    assert not _tracked_weights(root)


@pytest.mark.parametrize(("name", "size", "refused"), [
    ("x.safetensors", 2_000_000, True),
    ("small.pt", 10_000, False),
    ("genslm-test/small.pt", 10_000, True),
    ("genslm-esmc-small.bin", 1, True),
    ("x.json", 2_000_000, False),
])
def test_weight_rule(tmp_path, name, size, refused):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    path = tmp_path / name
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as handle:
        handle.truncate(size)
    assert not _tracked_weights(tmp_path)
    subprocess.run(["git", "add", "--", name], cwd=tmp_path, check=True)
    assert bool(_tracked_weights(tmp_path)) is refused
