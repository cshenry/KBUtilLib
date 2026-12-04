"""Host-local GPU admission, with reservations shared across processes."""

import fcntl
import json
import math
import os
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
import subprocess
import tempfile
import time


def _pid_start_time(pid):
    proc = Path("/proc")
    if proc.is_dir():
        try:
            fields = (proc / str(pid) / "stat").read_text().rsplit(")", 1)[1].split()
        except (FileNotFoundError, ProcessLookupError):
            return None
        return None if fields[0] in ("Z", "X") else fields[19]
    try:
        import psutil
    except ImportError:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return None
        except PermissionError:
            pass
        return "pid-only"
    try:
        return psutil.Process(pid).create_time()
    except psutil.NoSuchProcess:
        return None


def _free_memory():
    """Return CUDA-visible physical UUIDs in device order and their free GiB."""
    result = subprocess.run(
        ["nvidia-smi", "--query-gpu=index,uuid,memory.free", "--format=csv,noheader,nounits"],
        check=True, capture_output=True, text=True, timeout=15,
    )
    devices = [tuple(field.strip() for field in line.split(",")) for line in result.stdout.splitlines()]
    devices.sort(key=lambda row: int(row[0]))
    visible = os.environ.get("CUDA_VISIBLE_DEVICES")
    if visible is not None:
        ordered = []
        for token in visible.split(","):
            matches = [row for row in devices if row[0] == token or (token and row[1].startswith(token))]
            if len(matches) != 1:
                break
            ordered.append(matches[0])
        devices = ordered
    return {uuid: float(mib) / 1024 for _, uuid, mib in devices}


@dataclass
class Reservation:
    ordinal: int
    ledger: "GpuLedger"
    entry: dict

    def bind(self, pid):
        """Transfer ownership so a surviving child keeps its reservation."""
        start = _pid_start_time(pid)
        if start is None:
            return
        with self.ledger._locked() as entries:
            index = entries.index(self.entry)
            self.entry = {**self.entry, "pid": pid, "pid_start_time": start}
            entries[index] = self.entry


class GpuLedger:
    def __init__(self, budget_gib, directory=None, timeout_s=7200.0):
        if not math.isfinite(budget_gib) or budget_gib <= 0:
            raise ValueError("gpu_budget_gib must be finite and positive")
        if not math.isfinite(timeout_s) or timeout_s < 0:
            raise ValueError("admit_timeout_s must be finite and nonnegative")
        self.budget = budget_gib
        self.timeout = timeout_s
        self.directory = Path(directory) if directory is not None else (
            Path(tempfile.gettempdir()) / f"kbutillib-embeddings-{os.getuid()}"
        )
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = self.directory.lstat()
        if not self.directory.is_dir() or self.directory.is_symlink() or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise PermissionError("GPU ledger directory must be owner-only")

    @contextmanager
    def _locked(self):
        with (self.directory / "ledger.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            path = self.directory / "ledger.json"
            try:
                entries = json.loads(path.read_text())
            except FileNotFoundError:
                entries = []
            live = [entry for entry in entries if (
                (start := _pid_start_time(entry["pid"])) is not None
                and start == entry["pid_start_time"]
            )]
            yield live
            staged = self.directory / "ledger.new"
            staged.write_text(json.dumps(live))
            staged.replace(path)

    @contextmanager
    def reserve(self, model, gib, card_hint=None):
        """Hold a reservation and expose its CUDA ordinal and process ownership."""
        deadline = time.monotonic() + self.timeout
        pid = os.getpid()
        while True:
            with self._locked() as entries:
                free = _free_memory()
                cards = list(free)
                if card_hint is not None:
                    if not 0 <= card_hint < len(cards):
                        raise ValueError(f"cuda:{card_hint} is outside the visible CUDA devices")
                    card = cards[card_hint]
                elif entries:
                    card = entries[0]["card"]
                else:
                    card = max(free, key=free.get, default=None)
                available = free.get(card, 0)
                reserved = sum(entry["gib"] for entry in entries if entry["card"] == card)
                if card in free and reserved + gib <= self.budget and available >= gib:
                    reservation = dict(pid=pid, pid_start_time=_pid_start_time(pid),
                                       model=model, card=card, gib=gib)
                    entries.append(reservation)
                    break
                live = entries.copy()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(
                    f"GPU admission timed out for {model}: card={card}, budget={self.budget} GiB, "
                    f"free={available} GiB, reservations={live}"
                )
            time.sleep(min(5, remaining))
        lease = Reservation(cards.index(card), self, reservation)
        try:
            yield lease
        finally:
            with self._locked() as entries:
                if lease.entry in entries:
                    entries.remove(lease.entry)
