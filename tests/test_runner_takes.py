"""Tests for the runner's --takes mode (docs/FINDINGS.md F-008)."""

from __future__ import annotations

import builtins
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO / "scripts"))
sys.path.insert(0, str(_REPO))

import generate_chatterbox_audiobook as gca  # type: ignore  # noqa: E402

TEXT = "kävin pihalla ja se näytti hyvältä tänään"
ENGINE = SimpleNamespace(sr=24000)


def _fake_generate(durations):
    calls = iter(range(len(durations)))

    def generate(engine, text, language, ref):
        i = next(calls)
        return f"wav{i}", durations[i], 1.0 + i

    return generate


def _judge(heard):
    it = iter(heard)
    return lambda wav, sr: next(it)


def test_keeps_the_take_whose_transcript_matches_best():
    gen = _fake_generate([3.0, 3.0, 3.0])
    judge = _judge(["kävin pihalla", TEXT, "kävin pihalla ja se"])
    wav, audio_s, total_dt, kept_dt, scores, kept = gca._best_of_takes(
        ENGINE, TEXT, "fi", None, 3, judge, generate=gen)
    assert (wav, kept, kept_dt) == ("wav1", 1, 2.0)
    assert total_dt == pytest.approx(1.0 + 2.0 + 3.0)
    assert scores[1] == 1.0 and scores[0] < scores[2] < 1.0


def test_tie_goes_to_the_take_inside_the_duration_band():
    # Same transcript; take 0 is absurdly long for its text (rambling).
    gen = _fake_generate([60.0, 3.0])
    wav, *_rest, kept = gca._best_of_takes(
        ENGINE, TEXT, "fi", None, 2, _judge([TEXT, TEXT]), generate=gen)
    assert (wav, kept) == ("wav1", 1)


def test_full_tie_goes_to_the_earlier_take():
    gen = _fake_generate([3.0, 3.0])
    wav, *_rest, kept = gca._best_of_takes(
        ENGINE, TEXT, "fi", None, 2, _judge([TEXT, TEXT]), generate=gen)
    assert (wav, kept) == ("wav0", 0)


def test_judge_is_none_without_faster_whisper(monkeypatch):
    real_import = builtins.__import__

    def no_whisper(name, *a, **k):
        if name == "faster_whisper":
            raise ImportError("not installed")
        return real_import(name, *a, **k)

    monkeypatch.setattr(builtins, "__import__", no_whisper)
    assert gca._make_take_judge("large-v3", "cpu", "fi") is None


def test_takes_default_to_one(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["gca", "--text-file", "x.txt"])
    args = gca.parse_args()
    assert args.takes == 1
    assert args.takes_whisper_model == "large-v3"


def test_takes_below_one_are_refused(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["gca", "--takes", "0"])
    with pytest.raises(SystemExit):
        gca.parse_args()
