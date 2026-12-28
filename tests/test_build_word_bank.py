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
# Carrier sentences, and cutting the word back out
# ---------------------------------------------------------------------------


def test_every_carrier_covers_both_languages():
    """A preset with a Finnish sentence and no English one would silently
    render English alone and land a flat clip next to eleven shaped ones."""
    for preset in bwb.PRESETS:
        if not preset.carriers:
            continue
        assert {lang for lang, _ in preset.carriers} == {"fi", "en"}, preset.name


def test_every_carrier_holds_exactly_one_word_slot():
    for preset in bwb.PRESETS:
        for lang, template in preset.carriers:
            assert template.count(bwb.CARRIER_SLOT) == 1, (preset.name, lang)


def test_the_neutral_anchor_has_no_carrier():
    """`basic` is the one clip rendered exactly as the audiobook runner would
    render it, which is what the other eleven are compared against."""
    basic = next(p for p in bwb.PRESETS if p.name == "basic")
    assert basic.carriers == ()


def test_most_expressions_have_a_carrier():
    with_carrier = [p for p in bwb.PRESETS if p.carriers]
    assert len(with_carrier) >= 10


def test_carrier_puts_the_word_in_the_presets_own_case():
    preset = bwb.Preset("t", "upper", "!", 0.5, 0.5, 0.5,
                        (("fi", "{w}! Juokse heti!"),))
    assert preset.carrier_for("yksi", "fi") == "YKSI! Juokse heti!"


def test_carrier_drops_the_bare_suffix():
    """The sentence supplies its own punctuation. Keeping the bare form's
    suffix as well produced "Yksi. , ja kaikki hiljenivät"."""
    preset = bwb.Preset("t", "title", ".", 0.5, 0.5, 0.5,
                        (("fi", "Han sanoi {w}, ja kaikki hiljenivat."),))
    assert preset.carrier_for("yksi", "fi") == (
        "Han sanoi Yksi, ja kaikki hiljenivat.")


def test_carrier_for_an_unlisted_language_is_none():
    preset = bwb.Preset("t", "title", ".", 0.5, 0.5, 0.5,
                        (("fi", "{w}!"),))
    assert preset.carrier_for("yksi", "sv") is None


def test_locate_word_finds_the_target_in_a_sentence():
    spans = [("Kuule,", 0.0, 0.4), ("yksi,", 0.5, 0.9),
             ("meidän", 1.0, 1.3), ("täytyy", 1.3, 1.6)]
    assert bwb.locate_word(spans, "yksi") == 1


def test_locate_word_accepts_a_digit_reading():
    """Whisper writes numbers as digits often enough that this is the normal
    case, not an edge one."""
    spans = [("Say", 0.0, 0.2), ("1.", 0.3, 0.6), ("Now.", 0.7, 1.0)]
    assert bwb.locate_word(spans, "one") == 1


def test_locate_word_returns_none_when_the_sentence_lost_it():
    spans = [("Kuule,", 0.0, 0.4), ("meidän", 0.5, 0.9)]
    assert bwb.locate_word(spans, "yksi") is None


def _sentence(sr: int, spans, level=0.5, floor=0.001):
    """Silence with a burst of tone wherever a word is, so a cut can be
    judged by what audio it did and did not take."""
    total = int((max(e for _, _, e in spans) + 0.3) * sr)
    out = np.full(total, floor, dtype="float32")
    for _, start, end in spans:
        lo, hi = int(start * sr), int(end * sr)
        t = np.arange(hi - lo) / sr
        out[lo:hi] = (level * np.sin(2 * np.pi * 180 * t)).astype("float32")
    return out


def _rms(samples, sr, lo_s, hi_s):
    lo, hi = int(lo_s * sr), int(hi_s * sr)
    if hi <= lo:
        return 0.0
    return float(np.sqrt(np.mean(samples[lo:hi].astype("float64") ** 2)))


def test_cut_span_keeps_the_whole_word():
    sr = 24000
    spans = [("a", 0.0, 0.4), ("yksi", 1.0, 1.6), ("b", 2.2, 2.6)]
    out = bwb.cut_span(_sentence(sr, spans), sr, spans, 1)
    # The word is 0.6 s; the cut is longer, because both pads fit in the
    # silence around it, and never shorter, because that would clip a
    # phoneme off one end.
    assert 0.6 <= out.size / sr <= 0.6 + bwb.CARRIER_HEAD_PAD_S \
        + bwb.CARRIER_TAIL_PAD_S + 2 * bwb.CARRIER_SNAP_S
    assert _rms(out, sr, 0.05, 0.6) > 0.2, "the word itself is gone"


def test_cut_span_leaves_the_neighbours_behind():
    """Bleed does not fail quietly: it produces a clip that says two words,
    which the transcript check throws away after the render is paid for."""
    sr = 24000
    spans = [("a", 0.70, 0.95), ("yksi", 1.0, 1.6), ("b", 1.65, 1.9)]
    audio = _sentence(sr, spans)
    out = bwb.cut_span(audio, sr, spans, 1)

    kept_s = out.size / sr
    assert kept_s < 0.95, f"cut ran to {kept_s:.2f}s, into a neighbour"
    # Nothing from either neighbour's tone survives at the edges.
    assert _rms(out, sr, 0.0, 0.02) < 0.05, "the previous word bled in"
    assert _rms(out, sr, kept_s - 0.02, kept_s) < 0.05, "the next word bled in"


def test_snap_moves_a_cut_point_into_the_dip_between_two_words():
    """The failure this exists for: whisper put the boundary a little late on
    "se Nolla", the cut lost the word's n, and the clip transcribed as
    "Orla"."""
    sr = 24000
    loud = np.ones(int(0.20 * sr), dtype="float32")
    quiet = np.full(int(0.02 * sr), 0.02, dtype="float32")
    samples = np.concatenate([loud, quiet, loud])
    dip = 0.20 + 0.01

    snapped = bwb.snap_to_quiet(samples, sr, dip + 0.02, 0.05, 0.025) / sr
    assert abs(snapped - dip) < 0.012


def test_snap_ignores_zero_crossings():
    """Every waveform's quietest single sample is a zero crossing, which says
    nothing about where a word starts."""
    sr = 24000
    t = np.arange(int(0.3 * sr)) / sr
    samples = (np.sin(2 * np.pi * 200 * t) * 0.5).astype("float32")
    samples[int(0.15 * sr):int(0.17 * sr)] *= 0.01

    snapped = bwb.snap_to_quiet(samples, sr, 0.20, 0.06, 0.02) / sr
    assert 0.145 < snapped < 0.175


def test_snap_stays_put_when_there_is_nowhere_to_look():
    sr = 24000
    samples = np.ones(10, dtype="float32")
    assert bwb.snap_to_quiet(samples, sr, 0.0, 0.05, 0.05) == 0


def test_cut_span_clamps_to_the_clip():
    sr = 1000
    samples = np.arange(1000, dtype="float32")
    spans = [("yksi", 0.0, 1.0)]
    out = bwb.cut_span(samples, sr, spans, 0)
    assert out.size == 1000


class _Whisper:
    """Stand-in for faster-whisper: replays word timings we choose."""

    def __init__(self, spans):
        self.spans = spans

    def transcribe(self, path, **kwargs):
        class _Word:
            def __init__(self, word, start, end):
                self.word, self.start, self.end = word, start, end

        class _Seg:
            def __init__(self, spans):
                self.words = [_Word(*s) for s in spans]
                self.text = " ".join(w for w, _, _ in spans)

        return [_Seg(self.spans)], None


def test_a_carrier_take_is_the_word_cut_out_of_the_sentence(tmp_path):
    pytest.importorskip("torch")
    pytest.importorskip("soundfile")
    engine = _Engine([1.6])
    preset = next(p for p in bwb.PRESETS if p.name == "scream")
    whisper = _Whisper([("YKSI!", 0.1, 0.7), ("Juokse", 0.9, 1.3),
                        ("heti!", 1.35, 1.6)])
    cutter = bwb.make_cutter(whisper, "yksi", "fi", tmp_path, "yksi_scream")

    takes = bwb.render_takes(engine, None, "yksi", preset, "fi", 1,
                             bwb.duration_band("yksi"), verbose=False,
                             carrier=preset.carrier_for("yksi", "fi"),
                             cutter=cutter)

    assert takes[0]["carrier"] is True
    assert takes[0]["word_span_s"] == [0.1, 0.7]
    # The 1.6 s sentence is kept whole; the take is only the word.
    assert takes[0]["duration_s"] < 1.0
    assert (tmp_path / "yksi_scream_t0.wav").is_file(), (
        "the uncut sentence must survive: it is the only way to hear whether "
        "the carrier produced the expression"
    )


def test_a_carrier_that_loses_the_word_is_a_failed_take(tmp_path):
    pytest.importorskip("torch")
    pytest.importorskip("soundfile")
    engine = _Engine([1.6])
    preset = next(p for p in bwb.PRESETS if p.name == "scream")
    whisper = _Whisper([("Juokse", 0.9, 1.3), ("heti!", 1.35, 1.6)])
    cutter = bwb.make_cutter(whisper, "yksi", "fi", tmp_path, "yksi_scream")

    takes = bwb.render_takes(engine, None, "yksi", preset, "fi", 1,
                             bwb.duration_band("yksi"), verbose=False,
                             carrier="YKSI! Juokse heti!", cutter=cutter)

    assert takes[0]["samples"] is None
    assert takes[0]["in_band"] is False
    assert "word not found" in takes[0]["error"]
    assert "Juokse" in takes[0]["error"], "the error must quote what was heard"


def test_a_bare_take_is_not_marked_as_a_carrier():
    pytest.importorskip("torch")
    engine = _Engine([0.5])
    preset = next(p for p in bwb.PRESETS if p.name == "basic")
    takes = bwb.render_takes(engine, None, "yksi", preset, "fi", 1,
                             bwb.duration_band("yksi"), verbose=False)
    assert takes[0]["carrier"] is False
    assert takes[0]["word_span_s"] is None


# ---------------------------------------------------------------------------
# Choosing a take
# ---------------------------------------------------------------------------


def test_choose_take_skips_a_take_that_says_the_wrong_word(tmp_path):
    pytest.importorskip("soundfile")

    class _Heard:
        def __init__(self, texts):
            self.texts = list(texts)

        def transcribe(self, path, **kwargs):
            class _Seg:
                def __init__(self, text):
                    self.text = text
            return [_Seg(self.texts.pop(0))], None

    takes = [
        {"take": 0, "samples": _tone(24000, 0.4), "in_band": True,
         "duration_s": 0.4},
        {"take": 1, "samples": _tone(24000, 0.5), "in_band": True,
         "duration_s": 0.5},
    ]
    chosen = choose = bwb.choose_take(
        takes, tmp_path / "yksi_basic.wav", "yksi", "fi", 24000,
        _Heard(["kaksi.", "yksi."]))
    assert choose is not None and chosen["take"] == 1
    assert chosen["verified"] is True
    assert takes[0]["transcript"] == "kaksi."


def test_choose_take_returns_none_when_nothing_is_in_band(tmp_path):
    takes = [{"take": 0, "samples": None, "in_band": False, "duration_s": 0.0}]
    assert bwb.choose_take(takes, tmp_path / "x.wav", "yksi", "fi", 24000,
                           None) is None


# ---------------------------------------------------------------------------
# Did the expressions actually differ?
# ---------------------------------------------------------------------------


def _kept(word, pairs):
    return [{"word": word, "expression": name, "lufs": lufs,
             "duration_s": 0.5}
            for name, lufs in pairs]


def test_spread_is_the_loudest_minus_the_quietest():
    rows = expression = bwb.expression_spread(
        _kept("yksi", [("scream", -12.0), ("basic", -20.0), ("sleepy", -30.0)]))
    assert expression[0]["spread_lu"] == 18.0
    assert rows[0]["n"] == 3


def test_a_table_that_predicts_the_delivery_scores_near_one():
    """PRESETS is written loudest first; a run that follows it exactly
    reports +1, which is what the run summary tells the reader."""
    rows = bwb.expression_spread(
        _kept("yksi", [("scream", -10.0), ("shout", -14.0),
                       ("basic", -22.0), ("sleepy", -30.0)]))
    assert rows[0]["ordered"] > 0.9


def test_a_table_that_predicts_nothing_scores_near_zero():
    rows = bwb.expression_spread(
        _kept("yksi", [("scream", -20.0), ("shout", -21.0),
                       ("basic", -20.5), ("sleepy", -20.2)]))
    assert abs(rows[0]["ordered"]) < 0.6


def test_unmeasurable_clips_are_left_out_rather_than_counted_as_zero():
    rows = bwb.expression_spread([
        {"word": "yksi", "expression": "scream", "lufs": -10.0,
         "duration_s": 0.5},
        {"word": "yksi", "expression": "basic", "lufs": None,
         "duration_s": 0.5},
        {"word": "yksi", "expression": "sleepy", "lufs": -30.0,
         "duration_s": 0.5},
    ])
    assert rows[0]["n"] == 2


def test_how_long_the_word_was_held_is_reported_too():
    """A loudness meter cannot tell a sleepy reading from an urgent one at
    the same level; how long the word was held can."""
    rows = bwb.expression_spread([
        {"word": "yksi", "expression": "scream", "lufs": -10.0,
         "duration_s": 0.46},
        {"word": "yksi", "expression": "sleepy", "lufs": -30.0,
         "duration_s": 0.98},
    ])
    assert rows[0]["shortest_s"] == 0.46
    assert rows[0]["longest_s"] == 0.98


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
    # Anchored to the repo, so running from another directory cannot start
    # a second bank somewhere else.
    assert Path(args.out) == bwb.REPO_ROOT / ".local" / "word_bank"
    assert args.voice_pack is None


def test_parse_args_voice_pack_is_a_path():
    args = bwb.parse_args(["--language", "fi", "--words", "yksi",
                           "--voice-pack", "packs/some_pack"])
    assert args.voice_pack == Path("packs/some_pack")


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
    assert args.out == bwb.REPO_ROOT / ".local" / "word_bank"


def test_parse_args_pipelines_by_default():
    args = bwb.parse_args(["--language", "fi", "--words", "yksi"])
    assert args.serial is False
    args = bwb.parse_args(["--language", "fi", "--words", "yksi", "--serial"])
    assert args.serial is True


def test_a_run_is_refused_while_another_holds_the_gpu(capsys, monkeypatch,
                                                      tmp_path):
    """Two runs once shared the GPU for minutes unnoticed. The second one is
    refused before it loads anything."""
    import src.process_lock as process_lock

    # A lock file of the test's own: holding the machine-wide one, even for a
    # moment, would refuse a real GPU run that happened to start meanwhile.
    monkeypatch.setattr(process_lock, "_lock_path",
                        lambda name: tmp_path / f"{name}.lock")
    with process_lock.single_ml_subprocess_lock():
        rc = bwb.main(["--language", "fi", "--words", "yksi"])
    assert rc == 1
    assert "already running" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# Scheduling: serial and pipelined runs keep the same takes
# ---------------------------------------------------------------------------


class _ReplayEngine:
    """Renders the same audio for the n-th request of the same text,
    whichever order the requests arrive in, so two schedules can be compared.
    """

    sr = 24000

    def __init__(self, crash_on=()):
        import threading

        self.seen: dict[str, int] = {}
        self.crash_on = set(crash_on)
        self.lock = threading.Lock()

    def generate(self, text, **kwargs):
        with self.lock:
            n = self.seen.get(text, 0)
            self.seen[text] = n + 1
        if (text, n) in self.crash_on:
            raise IndexError("Expected reduction dim 1 to have non-zero size")
        import zlib

        rng = np.random.default_rng(zlib.crc32(f"{text}|{n}".encode()))
        # Lengths straddle the duration band so some takes are rejected.
        seconds = 0.15 + 1.2 * float(rng.random())
        quiet = np.zeros(int(self.sr * 0.1), dtype="float32")
        body = _tone(self.sr, seconds, amp=0.2 + 0.6 * float(rng.random()))
        return np.concatenate([quiet, body, quiet])


class _ScriptedWhisper:
    """Places the word in every carrier except the ones listed as lost, and
    rejects a finished clip shorter than half a second. Records the thread of
    every call: the recogniser must only ever run on the caller's thread."""

    def __init__(self, word_of, lost=()):
        self.word_of = word_of
        self.lost = set(lost)
        self.threads: set[str] = set()

    def transcribe(self, path, **kwargs):
        import threading

        import soundfile as sf

        self.threads.add(threading.current_thread().name)
        p = Path(path)
        stem = p.stem.rsplit("_t", 1)[0] if p.parent.name == "carriers" else p.stem
        word = self.word_of[stem]
        audio, sr = sf.read(str(p), dtype="float32")
        seconds = audio.size / sr

        class _Word:
            def __init__(self, w, s, e):
                self.word, self.start, self.end = w, s, e

        class _Seg:
            def __init__(self, words, text):
                self.words, self.text = words, text

        if p.parent.name == "carriers":
            if stem in self.lost:
                return [_Seg([_Word("Juokse", 0.0, seconds)], "Juokse")], None
            words = [_Word("Kuule,", 0.0, 0.05),
                     _Word(word, 0.1, max(0.12, seconds - 0.1))]
            return [_Seg(words, " ".join(w.word for w in words))], None
        heard = word if seconds >= 0.5 else "kaksi"
        return [_Seg([], heard + ".")], None


def _jobs(roots_dir: Path, words, presets):
    jobs = []
    for word in words:
        for preset in presets:
            stem = f"{word}_{preset.name}"
            jobs.append(bwb.Job(
                index=len(jobs), word=word, preset=preset,
                carrier=preset.carrier_for(word, "fi"),
                band=bwb.duration_band(word),
                target=roots_dir / f"{stem}.wav", stem=stem))
    return jobs


def _run(tmp_path: Path, *, pipelined: bool):
    words = ["yksi", "kaksi"]
    presets = [p for p in bwb.PRESETS if p.name in ("scream", "narrate")]
    out = tmp_path / ("pipelined" if pipelined else "serial")
    jobs = _jobs(out / "roots", words, presets)
    word_of = {j.stem: j.word for j in jobs}
    # One carrier always loses its word, so that job falls back to the bare
    # word; one take crashes the engine.
    whisper = _ScriptedWhisper(word_of, lost={"kaksi_scream"})
    engine = _ReplayEngine(crash_on={(jobs[1].carrier, 0)})
    done = []
    bwb.run_jobs(jobs, engine, None, "fi", 3, whisper, out / "carriers",
                 done.append, pipelined=pipelined)
    return out, jobs, done, whisper


def _summary(job):
    chosen = job.chosen
    return (job.stem, None if chosen is None else (
        chosen["take"], chosen["carrier"], chosen["word_span_s"],
        chosen["duration_s"], chosen["transcript"]), len(job.takes),
        sum(1 for t in job.takes if t.get("error")))


def test_pipelined_run_keeps_exactly_what_a_serial_run_keeps(tmp_path):
    """The cut points and the chosen takes are the whole value of this
    script, so overlapping the GPU and the recogniser must not move one
    sample of either."""
    pytest.importorskip("soundfile")
    s_out, s_jobs, _, _ = _run(tmp_path, pipelined=False)
    p_out, p_jobs, _, _ = _run(tmp_path, pipelined=True)

    assert [_summary(j) for j in s_jobs] == [_summary(j) for j in p_jobs]
    s_files = sorted(f.relative_to(s_out) for f in s_out.rglob("*.wav"))
    p_files = sorted(f.relative_to(p_out) for f in p_out.rglob("*.wav"))
    assert s_files == p_files and s_files
    import soundfile as sf

    # Samples, not file bytes: libsndfile stamps the write time into a float
    # WAV's PEAK chunk, so even two serial runs never match byte for byte.
    for rel in s_files:
        s_audio, s_sr = sf.read(str(s_out / rel), dtype="float32")
        p_audio, p_sr = sf.read(str(p_out / rel), dtype="float32")
        assert s_sr == p_sr
        assert np.array_equal(s_audio, p_audio), rel


def test_the_scenario_covers_a_fallback_and_a_crash(tmp_path):
    """Guards the test above: identical output proves little if nothing
    interesting happened."""
    pytest.importorskip("soundfile")
    _, jobs, _, _ = _run(tmp_path, pipelined=True)
    by_stem = {j.stem: j for j in jobs}
    assert by_stem["kaksi_scream"].chosen is None or \
        by_stem["kaksi_scream"].chosen["carrier"] is False
    assert len(by_stem["kaksi_scream"].takes) == 6, "carrier round + bare round"
    assert any(t.get("error", "").startswith("IndexError")
               for t in jobs[1].takes)
    assert any(j.chosen is not None for j in jobs)


def test_every_job_is_reported_once(tmp_path):
    pytest.importorskip("soundfile")
    for pipelined in (False, True):
        _, jobs, done, _ = _run(tmp_path / str(pipelined), pipelined=pipelined)
        assert sorted(j.index for j in done) == [j.index for j in jobs]


def test_the_recogniser_only_runs_on_the_calling_thread(tmp_path):
    pytest.importorskip("soundfile")
    import threading

    _, _, _, whisper = _run(tmp_path, pipelined=True)
    assert whisper.threads == {threading.current_thread().name}


def test_a_dead_render_thread_stops_the_run_instead_of_hanging(tmp_path):
    class _Dies:
        sr = 24000

        def generate(self, text, **kwargs):
            raise KeyboardInterrupt  # not an Exception: escapes the take

    preset = next(p for p in bwb.PRESETS if p.name == "basic")
    jobs = [bwb.Job(index=0, word="yksi", preset=preset, carrier=None,
                    band=bwb.duration_band("yksi"),
                    target=tmp_path / "yksi_basic.wav", stem="yksi_basic")]
    with pytest.raises(RuntimeError, match="render thread died"):
        bwb.run_jobs(jobs, _Dies(), None, "fi", 2, None, tmp_path,
                     lambda job: None, pipelined=True)


def test_the_renderer_stays_at_most_two_rounds_ahead(tmp_path):
    """A slow recogniser must not let a whole bank's raw audio pile up."""
    pytest.importorskip("soundfile")
    import time as _time

    engine = _ReplayEngine()
    preset = next(p for p in bwb.PRESETS if p.name == "basic")
    jobs = [bwb.Job(index=k, word="yksi", preset=preset, carrier=None,
                    band=(0.0, 99.0), target=tmp_path / f"yksi_{k}.wav",
                    stem=f"yksi_{k}") for k in range(10)]
    rendered_by_first_done = []

    def on_done(job):
        if not rendered_by_first_done:
            _time.sleep(0.5)   # long enough for an unbounded renderer to finish
            with engine.lock:
                rendered_by_first_done.append(sum(engine.seen.values()))

    n_takes = 2
    bwb.run_jobs(jobs, engine, None, "fi", n_takes, None, tmp_path, on_done,
                 pipelined=True)
    # One round consumed, two queued, one rendered and waiting for room.
    assert rendered_by_first_done[0] <= 4 * n_takes
    assert sum(engine.seen.values()) == 10 * n_takes


# ---------------------------------------------------------------------------
# Manifest merging
# ---------------------------------------------------------------------------


def _root(word, expression, lang="fi"):
    return {"file": f"{lang}/roots/{word}_{expression}.wav", "language": lang,
            "word": word, "expression": expression}


def test_merge_replaces_only_the_keys_it_was_given():
    base = {"format": bwb.MANIFEST_FORMAT, "roots": [
        _root("yksi", "scream"), _root("kaksi", "scream"),
        _root("one", "scream", "en")]}
    fresh = dict(_root("yksi", "scream"), take=3)
    merged = bwb.merge_manifest(base, {("fi", "yksi", "scream")}, [fresh])
    assert [r["word"] for r in merged["roots"]] == ["one", "kaksi", "yksi"]
    assert next(r for r in merged["roots"] if r["word"] == "yksi")["take"] == 3
    assert base["roots"][0] == _root("yksi", "scream"), "base left untouched"


def test_merge_drops_a_replaced_root_that_failed():
    base = {"format": bwb.MANIFEST_FORMAT, "roots": [_root("yksi", "scream")]}
    merged = bwb.merge_manifest(base, {("fi", "yksi", "scream")}, [])
    assert merged["roots"] == []


def test_merge_keeps_the_files_key_order():
    base = {"format": bwb.MANIFEST_FORMAT, "roots": [], "sample_rate": 24000,
            "presets": []}
    merged = bwb.merge_manifest(base, set(), [])
    assert list(merged) == ["format", "roots", "sample_rate", "presets"]


# ---------------------------------------------------------------------------
# review fixes
# ---------------------------------------------------------------------------


def test_parse_args_refuses_zero_takes():
    with pytest.raises(SystemExit):
        bwb.parse_args(["--language", "fi", "--words", "yksi", "--takes", "0"])


def test_normalize_keeps_apostrophes_and_accented_letters():
    assert bwb.normalize_transcript("Don't!") == ["don't"]
    assert bwb.normalize_transcript("Café, šakki.") == ["café", "šakki"]
    assert bwb.normalize_transcript("'Yksi'") == ["yksi"]


def test_words_outside_plain_ascii_can_match_their_own_spelling():
    assert bwb.transcript_matches("don't", "Don't.")
    assert bwb.transcript_matches("café", "Café!")
    assert bwb.transcript_matches("e-mail", "E-mail.")
    assert not bwb.transcript_matches("e-mail", "mail")


def test_locate_word_prefers_the_exact_word_over_a_near_carrier_word():
    spans = [("Ja", 0.0, 0.2), ("sitten", 0.2, 0.5), ("hän", 0.5, 0.7),
             ("sanoi", 0.7, 1.0), ("sano", 1.0, 1.3)]
    assert bwb.locate_word(spans, "sano", slot=4) == 4
    assert bwb.locate_word(spans, "sano") == 4


def test_locate_word_breaks_fuzzy_ties_toward_the_slot():
    spans = [("Kuula,", 0.0, 0.3), ("kuula", 0.3, 0.6)]
    # Neither is exact; the one where the template put the word wins.
    assert bwb.locate_word(spans, "kuulat", slot=1) == 1


def test_carrier_slot_counts_the_words_before_the_slot():
    assert bwb.carrier_slot("Ja sitten hän sanoi {w}.") == 4
    assert bwb.carrier_slot("{w}! Nyt heti.") == 0
    assert bwb.carrier_slot(None) is None
    assert bwb.carrier_slot("no slot here") is None


def test_cut_span_never_snaps_into_a_neighbour(monkeypatch):
    """The quiet-point search stops at the neighbours' reported edges."""
    import numpy as np

    calls = []

    def fake_snap(samples, sr, at_s, back_s, forward_s):
        calls.append((at_s, back_s, forward_s))
        return int(at_s * sr)

    monkeypatch.setattr(bwb, "snap_to_quiet", fake_snap)
    spans = [("kuule", 0.0, 0.495), ("nolla", 0.505, 0.8), ("nyt", 0.81, 1.0)]
    bwb.cut_span(np.ones(2000, dtype="float32"), 1000, spans, 1)
    (start_at, back, _), (end_at, _, forward) = calls
    assert start_at - back >= 0.495 - 1e-9
    assert end_at + forward <= 0.81 + 1e-9


@pytest.mark.parametrize("word, heard", [
    ("word", "Work."), ("love", "Live"), ("talo", "Tilo"), ("sade", "Sate"),
])
def test_a_different_real_word_is_not_a_match(word, heard):
    assert not bwb.transcript_matches(word, heard)


def test_an_earlier_clip_survives_a_roll_that_fails(tmp_path, monkeypatch):
    pytest.importorskip("soundfile")
    target = tmp_path / "yksi_basic.wav"
    target.write_bytes(b"the verified clip")
    monkeypatch.setattr(bwb, "transcribe", lambda *a: "kaksi")
    takes = [{"take": 0, "samples": _tone(24000, 0.4), "in_band": True,
              "duration_s": 0.4}]
    assert bwb.choose_take(takes, target, "yksi", "fi", 24000, object()) is None
    assert target.read_bytes() == b"the verified clip"
    assert list(tmp_path.iterdir()) == [target]


def test_the_contact_sheet_does_without_a_clip_that_is_gone(tmp_path, capsys):
    pytest.importorskip("pydub")
    sheet = tmp_path / "sheet.mp3"
    assert bwb.build_contact_sheet(sheet, [("sleepy", tmp_path / "x.wav")]) is False
    assert "sleepy" in capsys.readouterr().out
    assert not sheet.exists()
