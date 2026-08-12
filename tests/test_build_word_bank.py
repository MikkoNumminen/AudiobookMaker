"""Unit tests for scripts/build_word_bank.py.

build_word_bank.py is a developer-only script under scripts/, not an
installed package, so these tests jiggle sys.path to import it. Nothing here
loads Chatterbox, faster-whisper, or a GPU: the covered surface is the pure
logic that decides whether a take is kept, which is exactly the part that
must not drift silently.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
for _p in (REPO_ROOT, REPO_ROOT / "scripts"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import build_word_bank as bwb  # type: ignore  # noqa: E402


# ---------------------------------------------------------------------------
# Presets
# ---------------------------------------------------------------------------


def test_presets_are_uniquely_named():
    names = [p.name for p in bwb.PRESETS]
    assert len(names) == len(set(names))


def test_at_least_ten_expressions():
    """The bank exists to offer a range. Ten was the stated floor."""
    assert len(bwb.PRESETS) >= 10


def test_presets_run_extreme_to_calm():
    """Order is meaningful: contact sheets play in this order."""
    exaggerations = [p.exaggeration for p in bwb.PRESETS]
    assert exaggerations[0] == max(exaggerations)
    assert exaggerations[-1] == min(exaggerations)


def test_basic_preset_matches_the_runner_golden_settings():
    """`basic` claims to be the measured Finnish anchor. Pin that claim.

    If the audiobook runner's Golden Settings are ever re-derived, this
    fails and the preset table gets re-anchored deliberately rather than
    drifting into being a second, unmeasured set of numbers.
    """
    import generate_chatterbox_audiobook as runner

    basic = next(p for p in bwb.PRESETS if p.name == "basic")
    assert basic.exaggeration == runner.FI_EXAGGERATION
    assert basic.cfg_weight == runner.FI_CFG_WEIGHT
    assert basic.temperature == runner.FI_TEMPERATURE
    assert bwb.REPETITION_PENALTY == runner.FI_REPETITION_PENALTY


@pytest.mark.parametrize(
    "case,suffix,word,expected",
    [
        ("upper", "!!!", "yksi", "YKSI!!!"),
        ("title", ".", "yksi", "Yksi."),
        ("lower", "...", "Yksi", "yksi..."),
        ("title", "?", "nolla", "Nolla?"),
    ],
)
def test_text_for(case, suffix, word, expected):
    preset = bwb.Preset("t", case, suffix, 0.5, 0.5, 0.5)
    assert preset.text_for(word) == expected


def test_preset_names_are_filename_safe():
    """Expression names become part of a bank filename downstream.

    SongGenerator's parse_phrase treats "_", "-", " ", ".", "(", ")", ",",
    ";" and "!" as separators, so a preset name containing any of them would
    split the variant label in half.
    """
    for preset in bwb.PRESETS:
        assert preset.name.isalnum(), preset.name
        assert preset.name.islower(), preset.name
        assert preset.name.isascii(), preset.name


# ---------------------------------------------------------------------------
# Syllables and the duration band
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "word,expected",
    [("yksi", 2), ("nolla", 2), ("one", 2), ("zero", 2), ("a", 1), ("", 1)],
)
def test_count_syllables(word, expected):
    assert bwb.count_syllables(word) == expected


def test_duration_band_widens_with_length():
    short_lo, short_hi = bwb.duration_band("one")
    long_lo, long_hi = bwb.duration_band("yhdeksan")
    assert long_hi > short_hi
    assert long_lo >= short_lo


def test_duration_band_rejects_a_ramble():
    """The one failure mode a one-word render actually has."""
    lo, hi = bwb.duration_band("yksi")
    assert not (lo <= 6.0 <= hi)
    assert lo <= 0.55 <= hi


# ---------------------------------------------------------------------------
# Transcript matching
# ---------------------------------------------------------------------------


def test_normalize_transcript_keeps_finnish_letters():
    assert bwb.normalize_transcript("Yksi!") == ["yksi"]
    assert bwb.normalize_transcript("  Neljä, ") == ["neljä"]


@pytest.mark.parametrize(
    "expected,heard",
    [
        ("yksi", "Yksi."),
        ("yksi", "yksi"),
        ("nolla", "Nolla!"),
        ("one", "One."),
        ("one", "1"),
        ("zero", "0"),
        ("yksi", "yks"),          # one character of slack
    ],
)
def test_transcript_accepts(expected, heard):
    assert bwb.transcript_matches(expected, heard)


@pytest.mark.parametrize(
    "expected,heard",
    [
        ("yksi", ""),
        ("yksi", "kaksi"),
        ("yksi", "yksi kaksi"),   # a ramble that is still short
        ("one", "one two"),
        ("nolla", "olla"),        # too short a word for edit-distance slack
        ("zero", "2"),
    ],
)
def test_transcript_rejects(expected, heard):
    assert not bwb.transcript_matches(expected, heard)


def test_edit_distance_slack_does_not_apply_to_short_words():
    """A 3-letter word is one edit away from too many other words."""
    assert not bwb.transcript_matches("one", "ore")


def test_edit_distance_slack_requires_a_matching_first_letter():
    """"olla" is a real Finnish word one edit from "nolla"."""
    assert not bwb.transcript_matches("nolla", "olla")
    assert bwb.transcript_matches("yksi", "yks")


# ---------------------------------------------------------------------------
# Trimming and measurement
# ---------------------------------------------------------------------------


def _tone(sr: int, seconds: float, amp: float = 0.5) -> np.ndarray:
    t = np.arange(int(sr * seconds), dtype="float32") / sr
    return (amp * np.sin(2 * np.pi * 220.0 * t)).astype("float32")


def test_trim_removes_leading_and_trailing_silence():
    sr = 24000
    silence = np.zeros(int(sr * 0.5), dtype="float32")
    body = _tone(sr, 0.4)
    clip = np.concatenate([silence, body, silence])

    out = bwb.trim_and_fade(clip, sr)

    guard = (bwb.HEAD_GUARD_S + bwb.TAIL_GUARD_S) * sr
    assert out.size < clip.size
    assert abs(out.size - (body.size + guard)) < sr * 0.02


def test_trim_applies_anti_click_fades():
    sr = 24000
    out = bwb.trim_and_fade(_tone(sr, 0.3), sr)
    assert out[0] == pytest.approx(0.0, abs=1e-6)
    assert out[-1] == pytest.approx(0.0, abs=1e-6)


def test_trim_handles_silence_without_crashing():
    sr = 24000
    silent = np.zeros(sr, dtype="float32")
    assert bwb.trim_and_fade(silent, sr).size == silent.size
    assert bwb.trim_and_fade(np.zeros(0, dtype="float32"), sr).size == 0


def test_measure_reports_duration_and_peak():
    sr = 24000
    info = bwb.measure(_tone(sr, 0.5, amp=0.5), sr)
    assert info["duration_s"] == pytest.approx(0.5, abs=0.01)
    assert info["peak_dbfs"] == pytest.approx(-6.0, abs=0.5)


def test_measure_survives_silence():
    """A silent clip has no peak and no loudness. It must still measure."""
    info = bwb.measure(np.zeros(1200, dtype="float32"), 24000)
    assert info["peak_dbfs"] is None
    assert info["duration_s"] > 0


# ---------------------------------------------------------------------------
# Rendering resilience
# ---------------------------------------------------------------------------


class _Engine:
    """Minimal stand-in. Chatterbox itself is never loaded in tests."""

    sr = 24000

    def __init__(self, behaviours):
        self.behaviours = list(behaviours)
        self.calls = 0

    def generate(self, text, **kwargs):
        import torch

        behaviour = self.behaviours[self.calls]
        self.calls += 1
        if isinstance(behaviour, Exception):
            raise behaviour
        return torch.from_numpy(_tone(self.sr, behaviour).reshape(1, -1))


def test_an_engine_crash_is_a_failed_take_not_a_failed_run():
    """A one-word input can make Chatterbox slice an empty tensor.

    Losing the whole run to one bad roll would throw away every keeper
    rendered before it.
    """
    pytest.importorskip("torch")
    engine = _Engine([
        IndexError("Expected reduction dim 1 to have non-zero size"),
        0.5,
    ])
    preset = next(p for p in bwb.PRESETS if p.name == "basic")
    takes = bwb.render_takes(engine, None, "yksi", preset, "fi", 2,
                             bwb.duration_band("yksi"), verbose=False)

    assert len(takes) == 2
    assert takes[0]["samples"] is None
    assert "IndexError" in takes[0]["error"]
    assert takes[0]["in_band"] is False
    assert takes[1]["samples"] is not None
    assert takes[1]["in_band"] is True


def test_a_crashed_take_is_never_selectable():
    """Failed takes sort last and are skipped, so ordering must not blow up
    on their missing duration."""
    pytest.importorskip("torch")
    engine = _Engine([RuntimeError("boom"), RuntimeError("boom")])
    preset = next(p for p in bwb.PRESETS if p.name == "basic")
    takes = bwb.render_takes(engine, None, "yksi", preset, "fi", 2,
                             bwb.duration_band("yksi"), verbose=False)
    ordered = sorted(takes, key=lambda t: (not t["in_band"], t["duration_s"]))
    assert all(not t["in_band"] for t in ordered)


# ---------------------------------------------------------------------------
# The engine self-heal
# ---------------------------------------------------------------------------

# The exact upstream line the guard rewrites. If chatterbox changes it, the
# self-heal must no-op rather than corrupt the file, so this string is pinned.
_UPSTREAM_LINE = (
    "        alignment_repetition = self.complete and "
    "(A[self.completed_at:, :-5].max(dim=1).values.sum() > 5)\n"
)


def _analyzer_source() -> str:
    return (
        "class AlignmentStreamAnalyzer:\n"
        "    def step(self, logits, next_token=None):\n"
        "        long_tail = self.complete\n"
        + _UPSTREAM_LINE
        + "        return logits\n"
    )


def test_guard_rewrites_the_upstream_line(tmp_path):
    path = tmp_path / "alignment_stream_analyzer.py"
    path.write_text(_analyzer_source(), encoding="utf-8")

    assert bwb.ensure_alignment_empty_guard(path) is True

    patched = path.read_text(encoding="utf-8")
    assert "_repetition_window.numel() > 0" in patched
    assert "A[self.completed_at:, :-5].max(dim=1)" not in patched
    compile(patched, str(path), "exec")   # must still be valid Python


def test_guard_is_idempotent(tmp_path):
    path = tmp_path / "alignment_stream_analyzer.py"
    path.write_text(_analyzer_source(), encoding="utf-8")

    assert bwb.ensure_alignment_empty_guard(path) is True
    once = path.read_text(encoding="utf-8")
    assert bwb.ensure_alignment_empty_guard(path) is False
    assert path.read_text(encoding="utf-8") == once


def test_guard_leaves_an_unrecognised_upstream_alone(tmp_path):
    """If the line moved, patching blind would corrupt the engine."""
    path = tmp_path / "alignment_stream_analyzer.py"
    source = "        alignment_repetition = something_else_entirely()\n"
    path.write_text(source, encoding="utf-8")

    assert bwb.ensure_alignment_empty_guard(path) is False
    assert path.read_text(encoding="utf-8") == source


def test_guard_leaves_no_temp_file_behind(tmp_path):
    path = tmp_path / "alignment_stream_analyzer.py"
    path.write_text(_analyzer_source(), encoding="utf-8")
    bwb.ensure_alignment_empty_guard(path)
    assert not list(tmp_path.glob("*-tmp"))


def test_guarded_expression_matches_the_original_when_non_empty():
    """The guard must only add a bounds check, never change the verdict.

    Rebuild both expressions over a non-empty window and confirm they agree.
    """
    torch = pytest.importorskip("torch")
    window = torch.tensor([[0.0, 9.0], [9.0, 0.0]])

    original = bool(window.max(dim=1).values.sum() > 5)
    guarded = bool(window.numel() > 0 and window.max(dim=1).values.sum() > 5)
    assert original == guarded

    empty = torch.zeros((0, 2))
    assert bool(empty.numel() > 0
                and empty.max(dim=1).values.sum() > 5) is False


# ---------------------------------------------------------------------------
# Manifest
# ---------------------------------------------------------------------------


def test_manifest_round_trip(tmp_path):
    path = tmp_path / "roots.json"
    assert bwb.load_manifest(path)["roots"] == []

    data = {"format": bwb.MANIFEST_FORMAT, "roots": [{"word": "yksi"}]}
    bwb.save_manifest(path, data)
    assert bwb.load_manifest(path)["roots"] == [{"word": "yksi"}]


def test_manifest_refuses_a_foreign_format(tmp_path):
    path = tmp_path / "roots.json"
    path.write_text(json.dumps({"format": "something-else", "roots": []}),
                    encoding="utf-8")
    with pytest.raises(SystemExit):
        bwb.load_manifest(path)


def test_manifest_write_is_atomic(tmp_path):
    """No .tmp left behind, and the final name only ever holds valid JSON."""
    path = tmp_path / "roots.json"
    bwb.save_manifest(path, {"format": bwb.MANIFEST_FORMAT, "roots": []})
    assert path.is_file()
    assert not list(tmp_path.glob("*.tmp"))


def test_write_wav_is_atomic(tmp_path):
    # soundfile ships in .venv-chatterbox, not the main test venv.
    pytest.importorskip("soundfile")
    path = tmp_path / "nested" / "clip.wav"
    bwb.write_wav(path, _tone(24000, 0.1), 24000)
    assert path.is_file()
    assert not list(path.parent.glob("*.part"))


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def test_parse_args_defaults():
    args = bwb.parse_args(["--language", "fi", "--words", "yksi"])
    assert args.takes == 4
    assert args.device == "auto"
    assert args.no_verify is False
    assert Path(args.out) == Path(".local/word_bank")


def test_parse_args_requires_a_known_language():
    with pytest.raises(SystemExit):
        bwb.parse_args(["--language", "sv", "--words", "ett"])


def test_unknown_preset_is_refused():
    with pytest.raises(SystemExit) as exc:
        bwb.main(["--language", "fi", "--words", "yksi",
                  "--presets", "whispering"])
    assert "whispering" in str(exc.value)


def test_dry_run_needs_no_model(capsys):
    rc = bwb.main(["--language", "fi", "--words", "yksi", "--dry-run"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "yksi_scream" in out
    assert "12 expression(s)" in out


def test_output_defaults_under_local():
    """CLAUDE.md: .local/ is the single dev-machine I/O root."""
    args = bwb.parse_args(["--language", "fi", "--words", "yksi"])
    assert str(args.out).startswith(".local")
