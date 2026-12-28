"""The narrate-texts skill finds the audio the runner really made."""

from __future__ import annotations

import sys
import types
from pathlib import Path

import pytest

from tests._runner_harness import _Engine, gca, make_runner

SCRIPTS = (Path(__file__).resolve().parent.parent
           / ".claude" / "skills" / "narrate-texts" / "scripts")


@pytest.fixture
def check(monkeypatch):
    monkeypatch.syspath_prepend(str(SCRIPTS))
    for name in ("chunk_paths", "verify_narration"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    import verify_narration

    monkeypatch.setitem(sys.modules, "soundfile", types.SimpleNamespace(
        info=lambda p: types.SimpleNamespace(frames=80, samplerate=1)))
    return lambda work, text: verify_narration.verify_one(
        gca, work, text, "fi", 200, False)


@pytest.mark.parametrize("listed", [True, False])
def test_a_finished_narration_is_found(tmp_path, monkeypatch, check, capsys, listed):
    run = make_runner(tmp_path, monkeypatch)
    # Another chunk size than the checker's default: the list must decide.
    size = "120" if listed else "200"
    assert run(_Engine(), "book.txt", ["--chunk-chars", size]) == 0
    work = run.out / "book"
    if not listed:
        (work / "chunk_order.json").unlink()
    capsys.readouterr()
    check(work, next(tmp_path.rglob("book.txt")))
    assert "missing" not in capsys.readouterr().out


def test_missing_audio_is_a_failure(tmp_path, monkeypatch, check, capsys):
    run = make_runner(tmp_path, monkeypatch)
    assert run(_Engine(), "book.txt") == 0
    next((run.out / "book" / ".chunks").glob("*.wav")).unlink()
    assert not check(run.out / "book", next(tmp_path.rglob("book.txt")))
    assert "1 of " in capsys.readouterr().out
