"""Tests for src.duration_estimate."""

from __future__ import annotations

import pytest

from src.duration_estimate import (
    estimate_audio_duration,
    estimate_wall_time,
    format_duration,
    estimate_job,
)


# ---------- estimate_audio_duration ----------

@pytest.mark.parametrize("engine, language, chars, measured", [
    ("edge", "fi", 1663, 120), ("edge", "fi", 1713, 124),
    ("edge", "en", 1499, 94), ("edge", "en", 1452, 93),
    ("piper", "fi", 1663, 114), ("piper", "fi", 1713, 123),
    ("piper", "en", 1499, 79), ("piper", "en", 1452, 79),
    ("chatterbox_grandmom", "fi", 1663, 105),
    ("chatterbox_grandmom", "fi", 1713, 109),
    ("chatterbox_grandmom", "fi", 6460, 409),
    ("chatterbox_grandmom", "en", 1499, 88),
    ("chatterbox_grandmom", "en", 1452, 87),
])
def test_audio_duration_matches_measured_conversions(
        engine, language, chars, measured):
    """The old rates, 20 and 22.5 characters a second for every engine, gave
    a length that was up to a third too short."""
    estimate = estimate_audio_duration(chars, language, engine)
    assert estimate == pytest.approx(measured, rel=0.05)


def test_an_old_engine_name_has_the_same_rate():
    assert (estimate_audio_duration(5000, "fi", "chatterbox_fi")
            == estimate_audio_duration(5000, "fi", "chatterbox_grandmom"))


def test_finnish_slower_than_english_for_same_chars():
    # Same char count should yield longer audio in Finnish (slower rate)
    n = 10_000
    fi = estimate_audio_duration(n, "fi")
    en = estimate_audio_duration(n, "en")
    assert fi > en


def test_unknown_language_falls_back_to_finnish():
    n = 5000
    assert estimate_audio_duration(n, "zz") == estimate_audio_duration(n, "fi")


def test_audio_duration_zero_and_negative():
    assert estimate_audio_duration(0) == 0.0
    assert estimate_audio_duration(-10) == 0.0


# ---------- estimate_wall_time ----------

def test_wall_time_edge_fast():
    assert estimate_wall_time(70.0, "edge") == pytest.approx(10.0)


def test_wall_time_piper_fast():
    assert estimate_wall_time(90.0, "piper") == pytest.approx(10.0)


def test_wall_time_chatterbox_cuda():
    wall = estimate_wall_time(60.0, "chatterbox_grandmom", "cuda")
    assert wall == pytest.approx(60.0 / 2.5)


def test_wall_time_chatterbox_cpu_is_much_larger():
    gpu = estimate_wall_time(60.0, "chatterbox_grandmom", "cuda")
    cpu = estimate_wall_time(60.0, "chatterbox_grandmom", "cpu")
    assert cpu > gpu * 10  # 20x penalty


def test_wall_time_voxcpm():
    assert estimate_wall_time(70.0, "voxcpm2") == pytest.approx(50.0)


def test_wall_time_unknown_engine_conservative():
    # Unknown engine -> 2x audio seconds
    assert estimate_wall_time(30.0, "mystery") == pytest.approx(60.0)


def test_wall_time_edge_cpu_unaffected():
    # edge is not a GPU engine, so cpu should not trigger the penalty
    wall_cuda = estimate_wall_time(60.0, "edge", "cuda")
    wall_cpu = estimate_wall_time(60.0, "edge", "cpu")
    assert wall_cuda == wall_cpu


def test_wall_time_zero_audio():
    assert estimate_wall_time(0.0, "edge") == 0.0


# ---------- format_duration ----------

def test_format_duration_seconds_bracket():
    assert format_duration(45) == "45 s"
    assert format_duration(1) == "1 s"
    assert format_duration(59) == "59 s"


def test_format_duration_minutes_bracket():
    assert format_duration(60) == "1 min 0 s"
    assert format_duration(12 * 60 + 34) == "12 min 34 s"
    assert format_duration(3599) == "59 min 59 s"


def test_format_duration_hours_bracket():
    assert format_duration(3600) == "1 h 0 min"
    assert format_duration(3600 + 23 * 60) == "1 h 23 min"
    assert format_duration(10 * 3600 + 30 * 60) == "10 h 30 min"


def test_format_duration_zero_and_negative():
    assert format_duration(0) == "0 s"
    assert format_duration(-10) == "0 s"


def test_format_duration_none():
    assert format_duration(None) == "?"


# ---------- estimate_job ----------

def test_estimate_job_keys():
    result = estimate_job(1000, "edge", "fi")
    expected_keys = {
        "audio_seconds",
        "wall_seconds",
        "chars_per_second_synth",
        "audio_human",
        "wall_human",
    }
    assert expected_keys <= set(result.keys())


def test_estimate_job_internally_consistent():
    # wall_seconds ~= audio_seconds / RTF
    result = estimate_job(10_000, "chatterbox_grandmom", "en", "cuda")
    assert result["wall_seconds"] == pytest.approx(result["audio_seconds"] / 2.5)


def test_estimate_job_human_strings_are_strings():
    result = estimate_job(1000, "edge", "fi")
    assert isinstance(result["audio_human"], str)
    assert isinstance(result["wall_human"], str)


# ---------- sanity: full-length-novel-scale job ----------

def test_novel_scale_sanity():
    # 800k chars, English, chatterbox on cuda
    # Audio: 800_000 / 16.9 = ~47_300 s = ~13.1 h
    # Wall: audio / 2.5 = ~18_900 s = ~5.3 h
    result = estimate_job(800_000, "chatterbox_grandmom", "en", "cuda")
    audio_h = result["audio_seconds"] / 3600.0
    wall_h = result["wall_seconds"] / 3600.0
    assert 12.0 < audio_h < 14.0, f"audio ~{audio_h:.2f} h, expected ~13 h"
    assert 5.0 < wall_h < 7.0, f"wall ~{wall_h:.2f} h, expected ~6 h"
