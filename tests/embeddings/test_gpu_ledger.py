import json
import os

import pytest

from kbutillib.domains.ai.embeddings import gpu_ledger


@pytest.fixture
def admission(tmp_path, monkeypatch):
    memory = {"GPU-first": 20, "GPU-second": 30}
    monkeypatch.setattr(gpu_ledger, "_free_memory", lambda: memory)
    ledger = gpu_ledger.GpuLedger(10, tmp_path / "ledger", timeout_s=1)
    return ledger, memory


def test_second_reservation_waits_until_release(admission, monkeypatch):
    ledger, _ = admission
    first = ledger.reserve("first", 7, None)
    first.__enter__()
    waits = []

    def release(delay):
        waits.append(delay)
        first.__exit__(None, None, None)

    monkeypatch.setattr(gpu_ledger.time, "sleep", release)
    with ledger.reserve("second", 6, None):
        assert len(waits) == 1
        entries = json.loads((ledger.directory / "ledger.json").read_text())
        assert [entry["model"] for entry in entries] == ["second"]
    assert json.loads((ledger.directory / "ledger.json").read_text()) == []


def test_memory_gate_and_timeout_diagnostics(admission):
    ledger, memory = admission
    ledger.timeout = 0
    with ledger.reserve("running", 1, 0):
        memory["GPU-first"] = 2
        with pytest.raises(TimeoutError, match=r"card=GPU-first.*budget=10.*free=2.*reservations=.*running"):
            with ledger.reserve("waiting", 3, None):
                pytest.fail("admitted without enough free memory")


def test_dead_and_reused_pids_are_pruned(admission, monkeypatch):
    ledger, _ = admission
    monkeypatch.setattr(gpu_ledger, "_pid_start_time", {os.getpid(): "current", -2: "new"}.get)
    path = ledger.directory / "ledger.json"
    path.write_text(json.dumps([
        dict(pid=pid, pid_start_time="old", gib=10, card="GPU-first", model=model)
        for pid, model in [(-1, "dead"), (-2, "reused")]
    ]))
    with ledger.reserve("new", 10, 0):
        assert [entry["model"] for entry in json.loads(path.read_text())] == ["new"]


def test_sticky_card_then_reselect_and_explicit_override(admission):
    ledger, memory = admission
    with ledger.reserve("first", 1, None) as first:
        assert first.ordinal == 1
        memory["GPU-first"] = 40
        with ledger.reserve("sticky", 1, None) as sticky:
            assert sticky.ordinal == 1
        with ledger.reserve("pinned", 1, 0) as pinned:
            assert pinned.ordinal == 0
    with ledger.reserve("idle", 1, None) as idle:
        assert idle.ordinal == 0
    with pytest.raises(ValueError, match="outside the visible"):
        with ledger.reserve("invalid", 1, 2):
            pytest.fail("admitted an invisible card")
