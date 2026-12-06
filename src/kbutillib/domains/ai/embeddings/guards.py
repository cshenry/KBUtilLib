"""Offline filesystem checks for serve-only checkpoints."""

from __future__ import annotations

import hashlib
import os
import re
import stat
import sys
from collections.abc import Callable, Mapping
from pathlib import Path

DENIED_PRIVATE_LOCATIONS = (
    Path.home() / "Dropbox",  # Synced outside the serving host.
    Path("/mnt/homes"),  # Shared network homes.
)
_DENIED_COMPONENT = "lakehouse"  # Shared lakehouse storage.
_NETWORK_FILESYSTEMS = frozenset({"nfs", "nfs4", "cifs", "smb3", "9p", "ceph", "lustre", "gpfs"})


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _mountinfo() -> str:
    return Path("/proc/self/mountinfo").read_text(encoding="utf-8")


def _decode_mount_path(value: str) -> Path:
    return Path(re.sub(r"\\([0-7]{3})", lambda match: chr(int(match[1], 8)), value))


class PrivateCacheGuard:
    """Check the resolved path, filesystem, owner and mode before any load."""

    def __init__(self, root: str | Path, *, mount_reader: Callable[[], str] = _mountinfo):
        self.root = Path(root).resolve(strict=True)
        if not self.root.is_dir():
            raise PermissionError(f"{self.root}: private cache root must be a directory")
        if _DENIED_COMPONENT in self.root.parts or any(
            self.root.is_relative_to(path.resolve()) for path in DENIED_PRIVATE_LOCATIONS
        ):
            raise PermissionError(f"{self.root}: private cache location is denied")
        if sys.platform != "linux":
            raise PermissionError(f"{self.root}: private cache filesystem verification requires Linux")
        try:
            self._mounts = {}
            for line in mount_reader().splitlines():
                mount, filesystem = line.split(" - ", 1)
                self._mounts[_decode_mount_path(mount.split()[4])] = filesystem.split()[0]
        except (OSError, ValueError, IndexError) as exc:
            raise PermissionError(f"{self.root}: could not verify the private cache filesystem") from exc
        self._check_path(self.root)

    def _check_path(self, path: Path) -> None:
        info = path.stat()
        mode = stat.S_IMODE(info.st_mode)
        if info.st_uid != os.getuid() or mode & 0o077:
            raise PermissionError(f"{path}: mode {mode:04o}, uid {info.st_uid}; private cache requires owner-only access")
        mount = next((p for p in (path, *path.parents) if p in self._mounts), None)
        filesystem = self._mounts.get(mount)
        if not filesystem or filesystem in _NETWORK_FILESYSTEMS or filesystem.startswith("fuse."):
            raise PermissionError(f"{path}: private cache filesystem {filesystem or 'unknown'} is refused")

    def check(self, path: str | Path) -> Path:
        """Return the resolved path after checking its directory chain."""
        path = Path(path).absolute()
        if not path.is_relative_to(self.root) or ".." in path.parts:
            raise PermissionError(f"{path}: outside private cache root {self.root}")
        current = self.root
        for part in path.relative_to(self.root).parts:
            current = current / part
            resolved = current.resolve(strict=True)
            if not resolved.is_relative_to(self.root):
                raise PermissionError(f"{current}: resolves outside private cache root {self.root}")
            if _DENIED_COMPONENT in resolved.parts:
                raise PermissionError(f"{resolved}: private cache location is denied")
            for ancestor in (resolved, *resolved.parents):
                if ancestor == self.root:
                    break
                self._check_path(ancestor)
        return current.resolve(strict=True)


def verify_remote_code(snapshot: Path, hashes: Mapping[str, str], guard: PrivateCacheGuard) -> None:
    """Verify the complete pinned Python source inventory of a snapshot."""
    snapshot = guard.check(snapshot)
    sources = {path.name for path in snapshot.iterdir() if path.suffix == ".py"}
    if sources != hashes.keys():
        raise PermissionError("remote code inventory does not match the pinned snapshot")
    for name, expected in hashes.items():
        member = guard.check(snapshot / name)
        if not member.is_file() or sha256_file(member) != expected:
            raise PermissionError(f"remote code SHA-256 mismatch for {name}")
