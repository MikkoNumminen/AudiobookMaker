"""Tests for the runner's one-heavy-ML-process wait (docs/FINDINGS.md F-011)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO / "scripts"))
sys.path.insert(0, str(_REPO))

import generate_chatterbox_audiobook as gca  # type: ignore  # noqa: E402
from src import process_lock  # noqa: E402


class _FakeLock:
    def __init__(self, outcomes):
        self._outcomes = outcomes

    def acquire(self):
        outcome = self._outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def _patch_lock(monkeypatch, outcomes):
    monkeypatch.setattr(process_lock, "single_ml_subprocess_lock",
                        lambda *a, **k: _FakeLock(outcomes))


def test_free_lock_is_taken_without_waiting(monkeypatch):
    held = object()
    _patch_lock(monkeypatch, [held])
    sleeps = []
    assert gca._wait_for_gpu_turn(sleep=sleeps.append) is held
    assert sleeps == []


def test_live_holder_makes_the_run_wait_then_proceed(monkeypatch, capsys):
    held = object()
    busy = process_lock.LockHeld("x", 4242)
    _patch_lock(monkeypatch, [busy, busy, held])
    sleeps = []
    ticks = iter([0.0, 0.0, 10.0, 20.0])
    got = gca._wait_for_gpu_turn(poll_s=5.0, notice_every_s=30.0,
                                 sleep=sleeps.append, clock=lambda: next(ticks))
    assert got is held
    assert sleeps == [5.0, 5.0]
    out = capsys.readouterr().out
    # One notice, not one per poll.
    assert out.count("waiting for another GPU job (PID 4242)") == 1


def test_unreadable_lock_fails_open(monkeypatch, capsys):
    _patch_lock(monkeypatch, [process_lock.LockHeld("x", -1)])
    assert gca._wait_for_gpu_turn(sleep=lambda s: pytest.fail("must not wait")) is None
    assert "continuing without waiting" in capsys.readouterr().out


def test_missing_lock_module_fails_open(monkeypatch):
    # An older install without src/process_lock.py must still convert.
    monkeypatch.setitem(sys.modules, "src.process_lock", None)
    assert gca._wait_for_gpu_turn(sleep=lambda s: pytest.fail("must not wait")) is None


def test_real_lock_is_acquired_and_held(monkeypatch, tmp_path):
    name = f"runner-lock-test-{tmp_path.name}"
    real = process_lock.single_ml_subprocess_lock
    monkeypatch.setattr(process_lock, "single_ml_subprocess_lock",
                        lambda *a, **k: real(name))
    lock = gca._wait_for_gpu_turn(sleep=lambda s: pytest.fail("must not wait"))
    try:
        with pytest.raises(process_lock.LockHeld):
            real(name).acquire()
    finally:
        lock.release()


def test_main_hands_the_lock_back_when_it_returns(monkeypatch):
    """main() is also called in-process; the lock must not outlive the run,
    or the next lock user in the same process finds it held."""
    released = []

    class _Held:
        def release(self):
            released.append(True)

    def fake_run():
        gca._GPU_TURN = _Held()
        return 0

    monkeypatch.setattr(gca, "_run", fake_run)
    assert gca.main() == 0
    assert released == [True]
    assert gca._GPU_TURN is None


def test_main_hands_the_lock_back_on_error(monkeypatch):
    released = []

    class _Held:
        def release(self):
            released.append(True)

    def boom():
        gca._GPU_TURN = _Held()
        raise RuntimeError("synthesis failed")

    monkeypatch.setattr(gca, "_run", boom)
    with pytest.raises(RuntimeError):
        gca.main()
    assert released == [True]
