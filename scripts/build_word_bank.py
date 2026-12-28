#!/usr/bin/env python
"""Render single spoken words as clean sample-bank source clips.

This is NOT the audiobook path. An audiobook chunk is a sentence that will
be listened to for hours; a word-bank clip is a musical sample that will be
pitch-shifted, sliced and layered. The two want opposite things, so this
script deliberately bypasses the audiobook post-chain:

  * No 7 kHz low-pass. ``_postprocess`` in generate_chatterbox_audiobook.py
    rolls off everything above LOWPASS_HZ because it makes long-form
    listening easier. On a sample that is going to be transposed up an
    octave it just sounds muffled.
  * No -20 dBFS gain match. Levels are measured and recorded here, and
    normalised downstream by whoever consumes the bank, so the difference
    between a scream and a whisper survives as information.
  * Tight trimming. ``_vad_trim`` pads 500 ms at the tail (VAD_TAIL_PAD_MS)
    to protect quiet Finnish word endings across a chapter seam. A sampler
    clip with half a second of silence glued to it triggers late.

What it does keep from the audiobook runner is ``_load_engine``, because
the Finnish/English voice routing (T3 finetune swap vs. bundled reference
clip) is fiddly, load-bearing, and already correct there.

Two things about Chatterbox shape this script:

  * ``generate()`` has no seed. Two runs with identical parameters produce
    different audio, so the *kept audio* is the artifact. Nothing here can
    be reproduced from the manifest; the manifest only describes what was
    kept.
  * ``generate()`` has no pitch control. This script renders one root take
    per (word, expression). Building a pitch ladder from those roots is a
    separate, downstream step.

Single-word input has one realistic failure mode: rambling. The runner's
truncation guard is suppressed below MIN_AUDIO_RETRY_CHAR_FLOOR (40 chars)
because s/char is meaningless on a 4-character word, so a one-word render
cannot be flagged for dropping speech. It can very much be flagged for
producing four seconds of audio for "yksi", which is what the duration band
below catches. The transcript check catches the rest.

Usage (Windows, from the repo root):

    .venv-chatterbox\\Scripts\\python.exe scripts\\build_word_bank.py \\
        --language fi --words yksi,nolla

    .venv-chatterbox\\Scripts\\python.exe scripts\\build_word_bank.py \\
        --language en --words one,zero

Both invocations write into the same ``--out`` root and merge into one
manifest. Run them one after another, never concurrently: each loads a
multi-gigabyte model onto the GPU.
"""

from __future__ import annotations

import argparse
import gc
import json
import os
import re
import sys
import time
import unicodedata
from dataclasses import dataclass, asdict, field
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

# _load_engine lives in the audiobook runner. Importing it beats copying the
# Finnish T3 checkpoint swap and the English reference-clip resolution into a
# second place that would then drift.
sys.path.insert(0, str(REPO_ROOT / "scripts"))

MANIFEST_FORMAT = "audiobookmaker-word-bank/1"
MANIFEST_NAME = "roots.json"

# Trim thresholds. These mirror SongGenerator's standardize.py
# (STD_DEAD_AIR_DB, STD_HEAD_GUARD_S, STD_TAIL_GUARD_S) on purpose: that is
# the tool that trims these clips again downstream, and two trimmers with
# different ideas of where a word starts is how a bank ends up with clips
# that trigger a few milliseconds apart.
DEAD_AIR_DB = -45.0        # relative to the clip's own peak
HEAD_GUARD_S = 0.025
TAIL_GUARD_S = 0.040
FADE_MS = 5.0              # anti-click only, far too short to hear

# Duration band for a single word, in seconds, as a function of syllables.
# Wide on purpose: `dreamy` legitimately draws a word out, and the transcript
# check is the real gate. This only has to catch the model reciting a
# sentence when it was asked for one word.
MIN_S_PER_SYLLABLE = 0.10
MAX_S_BASE = 1.20
MAX_S_PER_SYLLABLE = 0.55

# Fixed for every preset. The Finnish model card's value; lowering it makes
# the model stutter on short input.
REPETITION_PENALTY = 1.5


# A carrier sentence's own punctuation, so the template decides how the word
# is delivered. `{w}` is replaced by the word in the preset's case and
# nothing else.
CARRIER_SLOT = "{w}"

# How much audio to keep either side of the word span whisper reports. Its
# boundaries run a little late on an onset and a little short on a final
# consonant, so the cut is padded wide and `trim_and_fade` pulls it back to
# where the speech actually is. Both pads shrink to half the gap when a
# neighbouring word is closer than this, so the cut cannot eat into one.
CARRIER_HEAD_PAD_S = 0.08
CARRIER_TAIL_PAD_S = 0.14

# How far either side of a reported boundary to look for the quietest point
# to cut on. Wide enough to cover the recogniser being a syllable out, short
# enough that it cannot walk into the middle of a neighbouring word.
CARRIER_SNAP_S = 0.05


@dataclass(frozen=True)
class Preset:
    """One expression: a way of writing the word, plus generation knobs.

    Punctuation and case carry as much of the expression as the numeric
    knobs do, which is why the text form is part of the preset rather than
    something the caller supplies.

    `carriers` is the same expression written as a sentence, per language.
    An isolated word has almost no prosody to carry an expression: measured
    over the first batch, twelve requested expressions produced a loudness
    spread of 5.1 dB on one word, unordered by the intensity asked for. A
    word inside a sentence has a role, and the model delivers it. The word is
    then cut back out by its whisper timestamps.
    """

    name: str
    case: str          # "upper" | "title" | "lower"
    suffix: str
    exaggeration: float
    cfg_weight: float
    temperature: float
    carriers: tuple[tuple[str, str], ...] = ()   # (language, template)

    def body_for(self, word: str) -> str:
        if self.case == "upper":
            return word.upper()
        if self.case == "title":
            return word[:1].upper() + word[1:]
        return word.lower()

    def text_for(self, word: str) -> str:
        """The word alone, as this preset writes it."""
        return self.body_for(word) + self.suffix

    def carrier_for(self, word: str, language: str) -> str | None:
        """The word inside this preset's sentence, or None if it has none."""
        for lang, template in self.carriers:
            if lang == language:
                return template.replace(CARRIER_SLOT, self.body_for(word))
        return None


# Ordered loudest/most extreme first, calmest last. `basic` is the measured
# Finnish "Golden Settings" (FI_EXAGGERATION / FI_CFG_WEIGHT / FI_TEMPERATURE
# in the audiobook runner) and is the neutral anchor the others move away
# from.
#
# Calibration honesty: exaggeration and cfg_weight move intensity. They do
# not select a named emotion, and Chatterbox has no whisper register, so the
# calm end of this table is compressed and `sleepy` may land close to `soft`.
# Treat the numbers as a starting point to revise after hearing a batch, not
# as measured constants like the duration band in the audiobook runner.
#
# Each preset also carries the same expression as a sentence, in both
# languages. Where the word sits in the sentence is part of the expression:
# first with an exclamation for the loud end, mid-sentence and unstressed for
# `narrate`, trailing into an ellipsis for the calm end. `basic` deliberately
# has no carrier, so there is always one clip per word rendered exactly as
# the audiobook runner would render it, to compare the rest against.
PRESETS: tuple[Preset, ...] = (
    Preset("scream",  "upper", "!!!", 1.60, 0.20, 0.90, (
        ("fi", "{w}! Juokse heti!"),
        ("en", "{w}! Run, right now!"),
    )),
    Preset("shout",   "upper", "!",   1.30, 0.25, 0.80, (
        ("fi", "{w}! Kuuletko sinä minua?"),
        ("en", "{w}! Can you hear me?"),
    )),
    Preset("urgent",  "title", "!",   1.00, 0.30, 0.70, (
        ("fi", "Kuule, {w}, meidän täytyy mennä!"),
        ("en", "Listen, {w}, we have to go!"),
    )),
    Preset("excited", "title", "!",   0.90, 0.35, 0.75, (
        ("fi", "{w}! Tämä on aivan mahtavaa!"),
        ("en", "{w}! This is absolutely brilliant!"),
    )),
    # "Sano Nolla" ran together into "sanonnolla" and the word could not be
    # cut out of its own sentence. A carrier must not put the target where a
    # neighbour can fuse with it, so the word that precedes it ends in a
    # vowel the target does not start with, and a colon buys a small pause.
    Preset("command", "title", ".",   0.80, 0.50, 0.60, (
        ("fi", "Toista: {w}. Heti."),
        ("en", "Repeat: {w}. Now."),
    )),
    Preset("bright",  "title", "!",   0.70, 0.45, 0.60, (
        ("fi", "{w}! Kiva nähdä sinua taas."),
        ("en", "{w}! Lovely to see you again."),
    )),
    Preset("basic",   "title", ".",   0.50, 0.30, 0.50),
    # A full stop rather than a comma. A trailing comma on a single isolated
    # word reads as an unfinished phrase and the model obliges: every take of
    # "Nolla," was heard as a continuation ("Ja nolla.", "On nolla.",
    # "Hyvää nolla.") and all four were rejected. Inside a carrier the same
    # comma is fine, because the sentence says where it is going.
    Preset("narrate", "title", ".",   0.45, 0.40, 0.50, (
        ("fi", "Ja sitten hän sanoi {w}, ja kaikki hiljenivät."),
        ("en", "And then somebody said {w}, and the room went quiet."),
    )),
    # The word leads, so nothing can fuse into its onset: "Oliko se Nolla?"
    # cut as "Orla" and "Korva", the initial n lost into the preceding "se".
    # A question mark straight after the word is also where the rising
    # intonation this preset exists for actually lands.
    Preset("asking",  "title", "?",   0.60, 0.35, 0.60, (
        ("fi", "{w}? Oliko se todella niin?"),
        ("en", "{w}? Was it really that?"),
    )),
    Preset("soft",    "lower", ".",   0.35, 0.50, 0.45, (
        ("fi", "{w}... anna minun levätä hetki."),
        ("en", "{w}... let me rest for a moment."),
    )),
    Preset("dreamy",  "lower", "...", 0.30, 0.60, 0.40, (
        ("fi", "{w}... kaikki tuntuu niin kaukaiselta."),
        ("en", "{w}... everything feels so far away."),
    )),
    # `dreamy` and `sleepy` share a bare text form on purpose: a literal "…"
    # is one token Chatterbox has no verified handling for, and the two
    # presets are already separated by every generation knob. Their carriers
    # differ, which is most of what separates them now.
    Preset("sleepy",  "lower", "...", 0.20, 0.70, 0.35, (
        ("fi", "{w}... minä nukahdan kohta."),
        ("en", "{w}... I am falling asleep."),
    )),
)


# --------------------------------------------------------------------------
# text / transcript helpers
# --------------------------------------------------------------------------

_VOWELS = set("aeiouyäöåAEIOUYÄÖÅ")


def count_syllables(word: str) -> int:
    """Vowel-group count. Rough, and only used to size the duration band.

    Finnish diphthongs make this over-count ("yksi" is right, "kaksi" is
    right, "aie" is not), which is harmless: the band is wide and the
    transcript check is what actually decides a take.
    """
    groups = 0
    in_vowel = False
    for ch in word:
        if ch in _VOWELS:
            if not in_vowel:
                groups += 1
            in_vowel = True
        else:
            in_vowel = False
    return max(1, groups)


def duration_band(word: str) -> tuple[float, float]:
    syl = count_syllables(word)
    return (MIN_S_PER_SYLLABLE * syl, MAX_S_BASE + MAX_S_PER_SYLLABLE * syl)


# Whisper writes digits as digits often enough that "one" comes back as "1".
# Both readings are correct transcriptions of the audio, so accept both.
_DIGIT_WORDS = {
    "0": {"zero", "nolla"},
    "1": {"one", "yksi"},
    "2": {"two", "kaksi"},
    "3": {"three", "kolme"},
    "4": {"four", "neljä"},
    "5": {"five", "viisi"},
    "6": {"six", "kuusi"},
    "7": {"seven", "seitsemän"},
    "8": {"eight", "kahdeksan"},
    "9": {"nine", "yhdeksän"},
}


def normalize_transcript(text: str) -> list[str]:
    """Lowercase, drop punctuation, split into tokens.

    Keeps every letter (ä, ö, å, é, š, ...) and apostrophes inside a word,
    so "don't" stays one token. The expected word goes through the same
    function, so a word can always match its own spelling.
    """
    text = unicodedata.normalize("NFC", text).lower().replace("_", " ")
    text = re.sub(r"[^\w\s']+", " ", text)
    return [t.strip("'") for t in text.split() if t.strip("'")]


def transcript_matches(expected: str, transcript: str) -> bool:
    """Did the model say the word we asked for, and nothing else?

    Deliberately strict about extra words: a take that transcribes as
    "yksi kaksi" is a ramble even if it is only a second long, and it must
    not reach the bank as a clip labelled "yksi".
    """
    tokens = normalize_transcript(transcript)
    expected_tokens = normalize_transcript(expected)
    if len(expected_tokens) != 1:
        # A hyphenated or spaced entry: every part has to be heard exactly.
        return bool(expected_tokens) and tokens == expected_tokens
    if len(tokens) != 1:
        return False
    got = tokens[0]
    exp = expected_tokens[0]
    if got == exp:
        return True
    if got in _DIGIT_WORDS and exp in _DIGIT_WORDS[got]:
        return True
    # A clipped "yks" still counts as "yksi". Only the last letter may be
    # missing: any other difference is a different word ("work" for "word").
    return len(exp) >= 4 and got == exp[:-1]


# --------------------------------------------------------------------------
# audio helpers
# --------------------------------------------------------------------------


def trim_and_fade(samples, sr: int):
    """Peak-relative dead-air trim with guard bands, then anti-click fades.

    Threshold rather than VAD: a TTS render of one word has no room tone and
    no background, so an amplitude gate is exact here and has no model to
    load or fail. Rambles are not this function's problem; the duration band
    and the transcript check handle those.
    """
    import numpy as np

    if samples.size == 0:
        return samples
    peak = float(np.max(np.abs(samples)))
    if peak <= 0.0:
        return samples

    floor = peak * (10.0 ** (DEAD_AIR_DB / 20.0))
    loud = np.flatnonzero(np.abs(samples) >= floor)
    if loud.size == 0:
        return samples

    start = max(0, int(loud[0]) - int(HEAD_GUARD_S * sr))
    end = min(samples.size, int(loud[-1]) + 1 + int(TAIL_GUARD_S * sr))
    out = samples[start:end].copy()

    n_fade = min(int(FADE_MS / 1000.0 * sr), out.size // 2)
    if n_fade > 1:
        ramp = np.linspace(0.0, 1.0, n_fade, dtype=out.dtype)
        out[:n_fade] *= ramp
        out[-n_fade:] *= ramp[::-1]
    return out


def measure(samples, sr: int) -> dict:
    """Duration, true peak in dBFS, and gated LUFS.

    Levels are recorded, never applied. The consumer decides whether a
    scream and a whisper should end up at the same loudness; throwing that
    difference away here would make the decision for them.
    """
    import numpy as np

    duration = float(samples.size) / sr
    peak = float(np.max(np.abs(samples))) if samples.size else 0.0
    peak_dbfs = 20.0 * float(np.log10(peak)) if peak > 0 else float("-inf")

    lufs = None
    try:
        import pyloudnorm as pyln

        # The default 400 ms block cannot measure a 300 ms word. Shrink it
        # rather than silently reporting nothing.
        block = min(0.400, max(0.050, duration * 0.9))
        meter = pyln.Meter(sr, block_size=block)
        value = float(meter.integrated_loudness(samples))
        if value == value and value != float("-inf"):   # reject NaN / -inf
            lufs = value
    except Exception:
        lufs = None

    return {
        "duration_s": round(duration, 4),
        "peak_dbfs": None if peak_dbfs == float("-inf") else round(peak_dbfs, 2),
        "lufs": None if lufs is None else round(lufs, 2),
    }


def write_wav(path: Path, samples, sr: int) -> None:
    """Atomic write. A half-written WAV at the final name is worse than none."""
    import soundfile as sf

    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".part")
    sf.write(str(tmp), samples, sr, subtype="FLOAT", format="WAV")
    tmp.replace(path)


# --------------------------------------------------------------------------
# rendering
# --------------------------------------------------------------------------


def _to_mono_numpy(wav):
    """Chatterbox returns a torch tensor shaped (1, n) or (n,)."""
    import numpy as np

    arr = wav.detach().cpu().numpy() if hasattr(wav, "detach") else np.asarray(wav)
    if arr.ndim > 1:
        arr = arr.mean(axis=0)
    return np.asarray(arr, dtype="float32")


def render_takes(engine, ref_wav, word: str, preset: Preset, language: str,
                 takes: int, band: tuple[float, float], verbose: bool,
                 carrier: str | None = None, cutter=None) -> list[dict]:
    """Roll `takes` attempts and return every one, measured and trimmed.

    With a carrier, what the engine is asked for is a whole sentence and what
    comes back as a take is the one word cut out of it. A render whose word
    cannot be found in its own sentence is a failed take like any other.
    """
    text = carrier or preset.text_for(word)
    out = []
    for i in range(takes):
        t0 = time.time()
        try:
            raw, error = generate_take(engine, ref_wav, text, preset,
                                       language), None
        except Exception as exc:
            raw, error = None, exc
        out.append(finish_take(raw, error, i, t0, text, engine.sr, band,
                               verbose, carrier=carrier, cutter=cutter))
    return out


def generate_take(engine, ref_wav, text: str, preset: Preset, language: str):
    """One engine render of `text`, as mono float32. The GPU half of a take."""
    wav = engine.generate(
        text,
        language_id=language,
        audio_prompt_path=ref_wav,
        repetition_penalty=REPETITION_PENALTY,
        temperature=preset.temperature,
        exaggeration=preset.exaggeration,
        cfg_weight=preset.cfg_weight,
    )
    return _to_mono_numpy(wav)


def finish_take(raw, error, i: int, t0: float, text: str, sr: int,
                band: tuple[float, float], verbose: bool,
                carrier: str | None = None, cutter=None) -> dict:
    """Turn one render into a take: cut, trim, measure. The CPU half.

    `raw` is what `generate_take` returned, or None with the exception it
    raised in `error`. Kept apart from the render so the two halves can run
    on different threads; given the same audio this returns the same take
    whichever thread rendered it.
    """
    lo, hi = band
    if error is not None:
        # A very short input can make the alignment analyzer slice an
        # empty tensor and raise ("Expected reduction dim 1 to have
        # non-zero size"), which is a property of one-word text rather
        # than of this word. A take that dies is a failed take: record
        # it and roll again, rather than losing the whole run to it.
        if verbose:
            print(f"      take {i}: engine error, {type(error).__name__}",
                  flush=True)
        return {
            "take": i, "samples": None, "text": text, "in_band": False,
            "duration_s": 0.0, "peak_dbfs": None, "lufs": None,
            "render_s": round(time.time() - t0, 2),
            "error": f"{type(error).__name__}: {error}",
        }
    span = None
    if cutter is not None:
        raw, span, heard = cutter(raw, sr, i)
        if raw is None:
            if verbose:
                print(f"      take {i}: carrier lost the word, "
                      f"heard {heard!r}", flush=True)
            return {
                "take": i, "samples": None, "text": text, "in_band": False,
                "duration_s": 0.0, "peak_dbfs": None, "lufs": None,
                "render_s": round(time.time() - t0, 2),
                "error": f"word not found in carrier, heard {heard!r}",
            }

    samples = trim_and_fade(raw, sr)
    info = measure(samples, sr)
    in_band = lo <= info["duration_s"] <= hi
    if verbose:
        flag = "ok " if in_band else "BAND"
        print(f"      take {i}: {info['duration_s']:.2f}s {flag} "
              f"({time.time() - t0:.1f}s)", flush=True)
    return {
        "take": i,
        "samples": samples,
        "text": text,
        "carrier": carrier is not None,
        "word_span_s": span,
        "in_band": in_band,
        "render_s": round(time.time() - t0, 2),
        **info,
    }


def _alignment_py_for_active_install():
    """Locate ``alignment_stream_analyzer.py`` for the ACTIVE install.

    Resolves through ``find_spec`` first, which is the only path that works
    for an editable/dev install, then falls back to the site-packages layout.
    Never imports chatterbox, so it stays safe to call before the first
    chatterbox import. Same approach as ``_flow_py_for_active_install`` in the
    audiobook runner.
    """
    import importlib.util
    import sysconfig

    rel = ("models", "t3", "inference", "alignment_stream_analyzer.py")
    candidates: list[Path] = []
    try:
        spec = importlib.util.find_spec("chatterbox")
    except (ImportError, ValueError):
        spec = None
    if spec is not None:
        locs = list(getattr(spec, "submodule_search_locations", None) or [])
        if not locs and spec.origin:
            locs = [str(Path(spec.origin).parent)]
        candidates += [Path(loc).joinpath(*rel) for loc in locs]
    purelib = sysconfig.get_paths().get("purelib")
    if purelib:
        candidates.append(Path(purelib).joinpath("chatterbox", *rel))
    for path in candidates:
        if path.is_file():
            return path
    return None


def ensure_alignment_empty_guard(path: "Path | None" = None) -> bool:
    """Self-heal: stop a one-word render from crashing the engine.

    ``alignment_stream_analyzer.step`` reduces over ``A[completed_at:, :-5]``
    to look for repeated activations after alignment completes. On a very
    short input, alignment can complete on the final frame, leaving that slice
    empty, and ``max(dim=1)`` raises "Expected reduction dim 1 to have
    non-zero size". It is not a sampling fluke: every take of ``ONE!`` died
    this way while ``ONE!!!`` rendered fine, so re-rolling cannot get past it.

    The guard reads the empty window as what it means -- no frames after
    completion, therefore no evidence of repetition -- and leaves every
    non-empty case computing exactly what it did before. Audio is unchanged
    wherever the original did not crash.

    Idempotent and best-effort: a miss is a silent no-op, because a broken
    self-heal must never be worse than the bug it patches.
    """
    try:
        path = path or _alignment_py_for_active_install()
        if path is None:
            return False
        original = path.read_text(encoding="utf-8")
        old = ("alignment_repetition = self.complete and "
               "(A[self.completed_at:, :-5].max(dim=1).values.sum() > 5)")
        new = ("_repetition_window = A[self.completed_at:, :-5]\n"
               "        alignment_repetition = (self.complete "
               "and _repetition_window.numel() > 0 "
               "and (_repetition_window.max(dim=1).values.sum() > 5))")
        if "_repetition_window" in original:
            return False          # already guarded
        if original.count(old) != 1:
            return False          # upstream shape changed — leave it alone
        # Atomic replace. A half-written analyzer would break every future
        # synthesis, not just this run.
        tmp = path.with_name(path.name + ".guard-tmp")
        tmp.write_text(original.replace(old, new), encoding="utf-8")
        os.replace(tmp, path)
        print(f"[runner] applied alignment empty-window guard to {path}",
              flush=True)
        return True
    except Exception as exc:  # noqa: BLE001 — self-heal is best-effort
        print(f"[warn] could not apply alignment guard: {exc}", flush=True)
        return False


def _load_whisper(model_name: str, device: str):
    from faster_whisper import WhisperModel

    compute = "float16" if device == "cuda" else "int8"
    print(f"[verify] loading faster-whisper {model_name} ({compute})...",
          flush=True)
    return WhisperModel(model_name, device=device, compute_type=compute)


def transcribe(model, path: Path, language: str) -> str:
    segments, _ = model.transcribe(str(path), language=language, beam_size=5,
                                   temperature=0.0)
    return " ".join(seg.text.strip() for seg in segments).strip()


def word_spans(model, path: Path, language: str) -> list[tuple[str, float, float]]:
    """(token, start, end) for every word in a clip, in order.

    The same recogniser and the same pass that verifies a take, asked for its
    word timings as well. Nothing else here needs a second model.
    """
    segments, _ = model.transcribe(str(path), language=language, beam_size=5,
                                   temperature=0.0, word_timestamps=True)
    out: list[tuple[str, float, float]] = []
    for seg in segments:
        for w in (getattr(seg, "words", None) or []):
            out.append((w.word.strip(), float(w.start), float(w.end)))
    return out


def locate_word(spans, expected: str, slot: int | None = None) -> int | None:
    """Which span is the word we asked for. None if the sentence lost it.

    Matched with the same rule that decides whether a finished clip says its
    own word, so a token cannot be good enough to cut on and then not good
    enough to keep. An exact match wins over a one-edit match, and among
    equals the span nearest ``slot`` (where the template puts the word)
    wins: otherwise a carrier word one edit away ("sanoi" for "sano")
    could be cut out and kept under the target's name.
    """
    order = list(range(len(spans)))
    if slot is not None:
        order.sort(key=lambda i: (abs(i - slot), i))
    exp = normalize_transcript(expected)
    for i in order:
        if normalize_transcript(spans[i][0]) == exp:
            return i
    for i in order:
        if transcript_matches(expected, spans[i][0]):
            return i
    return None


def carrier_slot(template: str | None) -> int | None:
    """How many words come before the word's slot in a carrier template."""
    if not template or CARRIER_SLOT not in template:
        return None
    return len(normalize_transcript(template.split(CARRIER_SLOT, 1)[0]))


def snap_to_quiet(samples, sr: int, at_s: float, back_s: float,
                  forward_s: float) -> int:
    """Move a cut point to the quietest moment near it, and return a sample.

    In continuous speech there is no silence between two words, so a cut on
    a reported boundary lands wherever the recogniser guessed. Guessing late
    on `se Nolla` cost the word its `n`, and the clip then transcribed as
    "Orla". A word boundary is nearly always the quietest point in its
    neighbourhood even when it is not quiet, so the boundary is searched for
    in the audio rather than trusted from the transcript.
    """
    import numpy as np

    lo = max(0, int((at_s - back_s) * sr))
    hi = min(samples.size, int((at_s + forward_s) * sr) + 1)
    if hi - lo < 2:
        return max(0, min(samples.size, int(at_s * sr)))

    window = np.abs(samples[lo:hi])
    frame = max(1, int(0.004 * sr))
    margin = 0
    if window.size >= frame * 4:
        # Smooth first: the quietest single sample is a zero crossing, which
        # every waveform has everywhere and which says nothing about words.
        kernel = np.ones(frame, dtype="float32") / frame
        window = np.convolve(window, kernel, mode="same")
        # ...and then ignore the smoothed edges. Convolution pads with zeros,
        # so both ends of the window read quieter than they are, and the
        # search would otherwise land on whichever edge it started from.
        margin = frame // 2 + 1
        window = window[margin:window.size - margin]
    return lo + margin + int(np.argmin(window))


def cut_span(samples, sr: int, spans, index: int):
    """The word at `index`, padded, without reaching into its neighbours.

    Whisper's boundaries are approximate, so each end is first snapped to the
    quietest point nearby and then padded, and `trim_and_fade` pulls the
    padding back to the speech afterwards. A pad that would cross into the
    neighbouring word is halved into the gap instead: bleed from the next
    word does not fail quietly, it produces a clip that says two words.
    """
    _, start, end = spans[index]
    prev_end = spans[index - 1][2] if index > 0 else None
    next_start = spans[index + 1][1] if index + 1 < len(spans) else None

    # Search backwards further than forwards at the start, and the other way
    # at the end: losing a phoneme is the failure seen in practice, and
    # keeping a few extra milliseconds of quiet costs nothing.
    # The search windows stop at the neighbours' reported edges: a quiet
    # moment inside the previous word is still inside the previous word.
    back = CARRIER_SNAP_S
    if prev_end is not None:
        back = max(0.0, min(back, start - prev_end))
    forward = CARRIER_SNAP_S
    if next_start is not None:
        forward = max(0.0, min(forward, next_start - end))
    start = snap_to_quiet(samples, sr, start, back,
                          CARRIER_SNAP_S / 2.0) / sr
    end = snap_to_quiet(samples, sr, end, CARRIER_SNAP_S / 2.0,
                        forward) / sr

    head = CARRIER_HEAD_PAD_S
    tail = CARRIER_TAIL_PAD_S
    if prev_end is not None:
        head = min(head, max(0.0, (start - prev_end) / 2.0))
    if next_start is not None:
        tail = min(tail, max(0.0, (next_start - end) / 2.0))

    lo = max(0, int((start - head) * sr))
    hi = min(samples.size, int((end + tail) * sr) + 1)
    if hi <= lo:
        return samples[0:0]
    return samples[lo:hi].copy()


def choose_take(takes: list[dict], target: Path, word: str, language: str,
                sr: int, whisper) -> dict | None:
    """The first take that clears the band and says its own word, written out.

    In-band takes first, shortest first inside that group: a clean short take
    is a better sample than a clean long one, less to trim and a tighter
    trigger.

    *target* is written only when a take is accepted, so an earlier verified
    clip survives a worse new roll.
    """
    tried = target.with_name(f"{target.stem}.new.wav")
    ordered = sorted(takes, key=lambda t: (not t["in_band"], t["duration_s"]))
    for cand in ordered:
        if not cand["in_band"]:
            continue
        write_wav(tried, cand["samples"], sr)
        if whisper is None:
            cand["transcript"] = None
            cand["verified"] = False
            os.replace(tried, target)
            return cand
        try:
            text = transcribe(whisper, tried, language)
            cand["transcript"] = text
            if transcript_matches(word, text):
                cand["verified"] = True
                os.replace(tried, target)
                return cand
        finally:
            tried.unlink(missing_ok=True)
        print(f"      rejected take {cand['take']}: heard {text!r}", flush=True)
    return None


def make_cutter(whisper, word: str, language: str, carrier_dir: Path,
                stem: str, slot: int | None = None):
    """A callable that turns one carrier render into one word.

    The uncut sentence is kept. It is the only way to hear whether the
    carrier actually produced the expression it was written for, which is the
    thing this whole route exists to fix, and a cut word cannot show it.
    """

    def cut(samples, sr: int, take: int):
        path = carrier_dir / f"{stem}_t{take}.wav"
        write_wav(path, samples, sr)
        spans = word_spans(whisper, path, language)
        index = locate_word(spans, word, slot)
        heard = " ".join(t for t, _, _ in spans)
        if index is None:
            return None, None, heard
        piece = cut_span(samples, sr, spans, index)
        if piece.size == 0:
            return None, None, heard
        return piece, [round(spans[index][1], 3), round(spans[index][2], 3)], heard

    return cut


# --------------------------------------------------------------------------
# scheduling: which render runs when
# --------------------------------------------------------------------------


@dataclass
class Job:
    """One root: a word in one expression, and everything rolled for it."""

    index: int
    word: str
    preset: Preset
    carrier: str | None
    band: tuple[float, float]
    target: Path
    stem: str
    takes: list = field(default_factory=list)
    chosen: dict | None = None


def run_jobs(jobs: list[Job], engine, ref_wav, language: str, n_takes: int,
             whisper, carrier_dir: Path, on_done, *, pipelined: bool) -> None:
    """Render every job, choose its take, and call ``on_done(job)`` once each.

    A job is rendered in rounds: its carrier sentence first, then the word on
    its own only if no carrier take survived. Each take has a GPU half
    (``generate_take``) and a CPU half (``finish_take`` and ``choose_take``,
    where the recogniser runs).

    Serial, the halves alternate and the GPU waits for the recogniser after
    every take; that is the order the script always had. Pipelined, one
    thread renders while this one cuts and verifies, so the GPU starts the
    next take while the last is still being checked. The CPU half is the same
    code on the same audio either way, and the recogniser is only ever called
    from this thread, so where a word is cut and which take is kept do not
    depend on the mode. Two things do: a fallback round joins the end of the
    queue rather than running next, and log lines from the two threads
    interleave.
    """
    from collections import deque

    rounds = deque((job, job.carrier) for job in jobs)

    def finish_round(job: Job, spoken: str | None, round_takes: list) -> bool:
        """Choose from a round's takes. True when the job needs another round."""
        job.takes.extend(round_takes)
        job.chosen = choose_take(round_takes, job.target, job.word, language,
                                 engine.sr, whisper)
        if job.chosen is None and spoken:
            print(f"[retry] {job.word}/{job.preset.name}: no take survived "
                  f"the carrier, rendering the word alone", flush=True)
            return True
        on_done(job)
        return False

    def announce(job: Job, spoken: str | None) -> str:
        text = spoken or job.preset.text_for(job.word)
        print(f"[render] {job.word} / {job.preset.name} ({text!r})", flush=True)
        return text

    def cutter_for(job: Job, spoken: str | None):
        if not spoken:
            return None
        template = dict(job.preset.carriers).get(language)
        return make_cutter(whisper, job.word, language, carrier_dir, job.stem,
                           carrier_slot(template))

    if not pipelined:
        while rounds:
            job, spoken = rounds.popleft()
            text = announce(job, spoken)
            round_takes = render_takes(
                engine, ref_wav, job.word, job.preset, language, n_takes,
                job.band, verbose=True, carrier=spoken,
                cutter=cutter_for(job, spoken))
            if finish_round(job, spoken, round_takes):
                # Straight after its carrier round, as it always ran.
                rounds.appendleft((job, None))
        return

    import queue
    import threading

    # The renderer outpaces the recogniser about three to one, so an unbounded
    # queue would hold most of a large bank's raw audio at once. Two rounds of
    # lead keep the GPU fed and the memory flat.
    results: "queue.Queue" = queue.Queue(maxsize=2 * n_takes)
    ready = threading.Condition()
    stop = threading.Event()
    died: list[BaseException] = []

    def hand_over(item) -> bool:
        """Queue a take, waiting for room. False if the run stopped first."""
        while not stop.is_set():
            try:
                results.put(item, timeout=0.5)
                return True
            except queue.Full:
                continue
        return False

    def render_loop():
        try:
            while True:
                with ready:
                    while not rounds and not stop.is_set():
                        ready.wait()
                    if stop.is_set():
                        return
                    job, spoken = rounds.popleft()
                text = announce(job, spoken)
                for i in range(n_takes):
                    if stop.is_set():
                        return
                    t0 = time.time()
                    try:
                        raw, error = generate_take(engine, ref_wav, text,
                                                   job.preset, language), None
                    except Exception as exc:
                        raw, error = None, exc
                    if not hand_over((job, spoken, text, i, t0, raw, error)):
                        return
        except BaseException as exc:  # never leave the consumer waiting
            # Recorded aside rather than queued: a full queue must not be
            # able to swallow the news that nothing more is coming.
            died.append(exc)

    renderer = threading.Thread(target=render_loop, name="word-bank-render",
                                daemon=True)
    renderer.start()
    pending: dict[tuple[int, bool], list] = {}
    open_jobs = len(jobs)
    try:
        while open_jobs:
            # A bare get() blocks Ctrl+C on Windows until the next take lands.
            try:
                item = results.get(timeout=0.5)
            except queue.Empty:
                # Takes it queued before dying are still finished first.
                if died:
                    raise RuntimeError("the render thread died") from died[0]
                continue
            job, spoken, text, i, t0, raw, error = item
            key = (job.index, spoken is not None)
            take = finish_take(raw, error, i, t0, text, engine.sr, job.band,
                               True, carrier=spoken,
                               cutter=cutter_for(job, spoken))
            pending.setdefault(key, []).append(take)
            if len(pending[key]) < n_takes:
                continue
            if finish_round(job, spoken, pending.pop(key)):
                with ready:
                    rounds.append((job, None))
                    ready.notify()
            else:
                open_jobs -= 1
    finally:
        stop.set()
        with ready:
            ready.notify()
        # The renderer stops between takes, so this waits for at most one.
        renderer.join()


# --------------------------------------------------------------------------
# manifest
# --------------------------------------------------------------------------


def load_manifest(path: Path) -> dict:
    if not path.is_file():
        return {"format": MANIFEST_FORMAT, "roots": []}
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("format") != MANIFEST_FORMAT:
        raise SystemExit(
            f"{path} is format {data.get('format')!r}, expected "
            f"{MANIFEST_FORMAT!r}. Move it aside rather than mixing formats."
        )
    return data


def merge_manifest(base: dict, replaced: set, kept: list[dict]) -> dict:
    """`base` with every root keyed in `replaced` swapped for `kept`.

    A key is (language, word, expression). A replaced key with nothing in
    `kept` drops out, which is right: its clip failed this run and was
    deleted. Roots of other words and languages are carried over untouched.
    """
    roots = [
        r for r in base.get("roots", [])
        if (r.get("language"), r.get("word"), r.get("expression"))
        not in replaced
    ]
    roots.extend(kept)
    roots.sort(key=lambda r: (r["language"], r["word"], r["expression"]))
    merged = dict(base)   # key order kept, so the file diffs as before
    merged["roots"] = roots
    merged["sample_rate"] = 24000
    merged["presets"] = [asdict(p) for p in PRESETS]
    return merged


def save_manifest(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False),
                   encoding="utf-8")
    tmp.replace(path)


# --------------------------------------------------------------------------
# contact sheet
# --------------------------------------------------------------------------


def build_contact_sheet(out_mp3: Path, clips: list[tuple[str, Path]],
                        gap_ms: int = 300) -> bool:
    """One MP3 per word, every expression in order, for a quick ear check.

    Curation is automatic, so this gates nothing. It exists because the
    preset table is a guess and the cheapest way to find out whether
    `scream` and `sleepy` actually differ is to hear them back to back.
    """
    try:
        from pydub import AudioSegment
    except Exception as exc:
        print(f"[warn] contact sheet skipped ({exc})", flush=True)
        return False

    try:
        sys.path.insert(0, str(REPO_ROOT))
        from src.ffmpeg_path import setup_ffmpeg_path
        setup_ffmpeg_path()
    except Exception:
        pass   # pydub falls back to whatever ffmpeg is on PATH

    combined = AudioSegment.empty()
    gap = None
    for expression, wav_path in clips:
        if not Path(wav_path).is_file():
            print(f"[sheet] left out {expression}: {wav_path} is gone", flush=True)
            continue
        seg = AudioSegment.from_file(str(wav_path))
        if gap is None:
            gap = AudioSegment.silent(duration=gap_ms, frame_rate=seg.frame_rate)
        combined += seg + gap
    if len(combined) == 0:
        return False
    out_mp3.parent.mkdir(parents=True, exist_ok=True)
    combined.export(str(out_mp3), format="mp3", bitrate="192k")
    return True


# --------------------------------------------------------------------------
# did the expressions actually differ?
# --------------------------------------------------------------------------


def _spearman(order: list[int], values: list[float]) -> float | None:
    """Rank correlation, without pulling in scipy for eleven numbers."""
    n = len(order)
    if n < 3 or len(values) != n:
        return None

    def rank(xs):
        pairs = sorted(range(n), key=lambda i: xs[i])
        out = [0.0] * n
        i = 0
        while i < n:
            j = i
            while j + 1 < n and xs[pairs[j + 1]] == xs[pairs[i]]:
                j += 1
            shared = (i + j) / 2.0
            for k in range(i, j + 1):
                out[pairs[k]] = shared
            i = j + 1
        return out

    a, b = rank([float(x) for x in order]), rank(values)
    mean_a, mean_b = sum(a) / n, sum(b) / n
    num = sum((x - mean_a) * (y - mean_b) for x, y in zip(a, b))
    den = (sum((x - mean_a) ** 2 for x in a) *
           sum((y - mean_b) ** 2 for y in b)) ** 0.5
    return None if den == 0 else num / den


def expression_spread(kept: list[dict]) -> list[dict]:
    """Per word: how far apart the twelve expressions actually landed.

    The preset table makes a measurable claim, so it gets measured rather
    than described. `spread` is the loudest kept clip minus the quietest, in
    LU. `ordered` is the rank correlation between the order the presets are
    written in, loudest first, and the loudness that came back: 1.0 would
    mean the delivery followed the table exactly, 0.0 that the table
    predicted nothing.
    """
    names = [p.name for p in PRESETS]
    by_word: dict[str, list[dict]] = {}
    for row in kept:
        if row.get("lufs") is not None:
            by_word.setdefault(row["word"], []).append(row)

    out = []
    for word, rows in sorted(by_word.items()):
        rows.sort(key=lambda r: names.index(r["expression"]))
        lufs = [r["lufs"] for r in rows]
        seconds = [r["duration_s"] for r in rows]
        out.append({
            "word": word,
            "n": len(rows),
            "quietest": min(lufs),
            "loudest": max(lufs),
            "spread_lu": round(max(lufs) - min(lufs), 1),
            # PRESETS runs loudest first, so the order is negated: 1.0 then
            # means the takes came out exactly as loud as the table intends.
            "ordered": _spearman([-names.index(r["expression"]) for r in rows],
                                 lufs),
            # How long the word was held is the other half of a delivery, and
            # it is the half a loudness meter cannot see: a sleepy reading and
            # an urgent one can sit at the same level and still be nothing
            # alike.
            "shortest_s": round(min(seconds), 2),
            "longest_s": round(max(seconds), 2),
        })
    return out


# --------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------


def parse_args(argv=None):
    p = argparse.ArgumentParser(
        description="Render single spoken words as sample-bank source clips.",
    )
    p.add_argument("--words", required=True,
                   help="comma-separated, e.g. yksi,nolla")
    p.add_argument("--language", required=True, choices=("fi", "en"),
                   help="fi loads the Finnish T3 finetune; en uses the base "
                        "model with the bundled Grandmom reference clip")
    p.add_argument("--out", default=REPO_ROOT / ".local" / "word_bank", type=Path,
                   help="output root (default: %(default)s)")
    p.add_argument("--takes", type=int, default=4,
                   help="attempts per word/expression (default: %(default)s)")
    p.add_argument("--presets", default=None,
                   help="comma-separated preset names to render "
                        "(default: all 12)")
    p.add_argument("--device", default="auto", choices=("auto", "cuda", "cpu"))
    p.add_argument("--whisper-model", default="medium",
                   help="faster-whisper model for the transcript check")
    p.add_argument("--whisper-device", default="cpu", choices=("cpu", "cuda"),
                   help="default cpu: Chatterbox already owns ~6 GB of VRAM "
                        "and these clips are under a second, so sharing the "
                        "GPU buys nothing and risks an allocator stall")
    p.add_argument("--ref-audio", default=None,
                   help="override the voice reference WAV")
    p.add_argument("--voice-pack", default=None, type=Path,
                   help="voice-pack directory: clones from the pack's own clip "
                        "and applies its LoRA adapter when it has one. "
                        "--ref-audio still overrides the clip")
    p.add_argument("--no-verify", action="store_true",
                   help="skip the transcript check. The bank is then "
                        "unverified; say so wherever you report the result.")
    p.add_argument("--no-carrier", action="store_true",
                   help="render each word alone instead of inside its "
                        "preset's sentence. Faster, and the expressions come "
                        "out much closer together; this is what produced a "
                        "5.1 dB spread across all twelve on one word.")
    p.add_argument("--serial", action="store_true",
                   help="render and verify in turn on one thread, as before "
                        "the pipeline. Same cuts and choices, slower: the GPU "
                        "waits for the recogniser after every take")
    p.add_argument("--no-contact-sheet", action="store_true")
    p.add_argument("--keep-rejects", action="store_true",
                   help="also write discarded takes, for debugging presets")
    p.add_argument("--dry-run", action="store_true",
                   help="list what would be rendered without loading a model")
    args = p.parse_args(argv)
    if args.takes < 1:
        # Zero takes would leave the pipelined consumer waiting forever for
        # takes that are never rendered, while holding the GPU lock.
        p.error("--takes must be at least 1")
    return args


def main(argv=None) -> int:
    args = parse_args(argv)
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")

    # Order kept, duplicates dropped: two jobs for one word would write the
    # same files and list the same root twice.
    words = list(dict.fromkeys(
        w.strip().lower() for w in args.words.split(",") if w.strip()))
    if not words:
        raise SystemExit("--words was empty")

    if args.presets:
        wanted = {n.strip() for n in args.presets.split(",") if n.strip()}
        presets = [p for p in PRESETS if p.name in wanted]
        unknown = wanted - {p.name for p in presets}
        if unknown:
            raise SystemExit(
                f"unknown preset(s): {', '.join(sorted(unknown))}. "
                f"Known: {', '.join(p.name for p in PRESETS)}"
            )
    else:
        presets = list(PRESETS)

    lang = args.language
    out_root = Path(args.out)
    roots_dir = out_root / lang / "roots"
    total = len(words) * len(presets)

    print(f"[plan] {len(words)} word(s) x {len(presets)} expression(s) "
          f"= {total} roots, {args.takes} takes each "
          f"= {total * args.takes} renders ({lang})", flush=True)
    for w in words:
        lo, hi = duration_band(w)
        print(f"[plan]   {w}: {count_syllables(w)} syllable(s), "
              f"accept {lo:.2f}s..{hi:.2f}s", flush=True)
    use_carriers = not args.no_carrier and not args.no_verify
    if args.no_verify and not args.no_carrier:
        # Cutting the word out needs the recogniser that --no-verify turns
        # off. Falling back silently would render a whole batch of sentences
        # and keep them whole.
        print("[plan] --no-verify: carriers need word timings from the "
              "recogniser, so every word is rendered alone", flush=True)
    if args.dry_run:
        for w in words:
            for p in presets:
                spoken = (use_carriers and p.carrier_for(w, lang)) or p.text_for(w)
                print(f"  {w}_{p.name}: {spoken!r} "
                      f"ex={p.exaggeration} cfg={p.cfg_weight} "
                      f"temp={p.temperature}")
        return 0

    # One heavy GPU process per machine, the rule analyze and train already
    # enforce. Two word-bank runs once shared the GPU for minutes unnoticed.
    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))
    from src.process_lock import LockHeld, single_ml_subprocess_lock

    try:
        with single_ml_subprocess_lock():
            return _build(args, words, presets, lang, out_root, roots_dir,
                          total, use_carriers)
    except LockHeld as exc:
        print(f"[error] {exc}", flush=True)
        return 1


def _build(args, words, presets, lang: str, out_root: Path, roots_dir: Path,
           total: int, use_carriers: bool) -> int:
    """Load the models, render every root, write the manifest and report."""
    # Before the first chatterbox import, or the already-loaded module keeps
    # the unguarded code for this whole process.
    ensure_alignment_empty_guard()

    import torch
    from generate_chatterbox_audiobook import _load_engine, _voice_problem

    problem = _voice_problem(args.voice_pack, args.ref_audio, lang)
    if problem:
        print(f"[error] {problem}", file=sys.stderr)
        return 2

    device = args.device
    if device == "auto":
        device = "cuda" if torch.cuda.is_available() else "cpu"

    engine, ref_wav = _load_engine(device, args.ref_audio, language=lang,
                                   voice_pack_dir=args.voice_pack)

    whisper = None
    if not args.no_verify:
        whisper = _load_whisper(args.whisper_model, args.whisper_device)

    # Read before rendering, not after: a manifest in a foreign format used
    # to be discovered only once every take had been paid for.
    manifest_path = out_root / MANIFEST_NAME
    base_manifest = load_manifest(manifest_path)
    earlier_keys = {(r.get("language"), r.get("word"), r.get("expression"))
                    for r in base_manifest.get("roots", [])}

    jobs = []
    for word in words:
        band = duration_band(word)
        for preset in presets:
            stem = f"{word}_{preset.name}"
            jobs.append(Job(
                index=len(jobs), word=word, preset=preset,
                carrier=preset.carrier_for(word, lang) if use_carriers else None,
                band=band, target=roots_dir / f"{stem}.wav", stem=stem))

    # Indexed by job, so the order they finish in (which the pipeline changes)
    # never reaches the manifest or the report.
    kept_by_job: dict[int, dict] = {}
    failed_by_job: dict[int, str] = {}
    done_keys: set[tuple[str, str, str]] = set()

    def on_done(job: Job) -> None:
        word, preset, chosen, takes = job.word, job.preset, job.chosen, job.takes
        key = (lang, word, preset.name)
        if chosen is None:
            # An earlier clip of this word stays, with its entry.
            earlier = key in earlier_keys and job.target.exists()
            if not earlier:
                done_keys.add(key)
                job.target.unlink(missing_ok=True)
            errors = sum(1 for t in takes if t.get("error"))
            reason = (f"{lang}/{word}/{preset.name}: no take passed "
                      f"({len(takes)} rolled"
                      + (f", {errors} engine error(s)" if errors else "")
                      + ")" + (", kept the earlier clip" if earlier else ""))
            failed_by_job[job.index] = reason
            print(f"[fail] {reason}", flush=True)
        else:
            done_keys.add(key)
            rel = f"{lang}/roots/{word}_{preset.name}.wav"
            kept_by_job[job.index] = {
                "file": rel,
                "language": lang,
                "word": word,
                "expression": preset.name,
                "text": chosen["text"],
                "take": chosen["take"],
                "takes_rolled": len(takes),
                "duration_s": chosen["duration_s"],
                "peak_dbfs": chosen["peak_dbfs"],
                "lufs": chosen["lufs"],
                "transcript": chosen.get("transcript"),
                "verified": chosen.get("verified", False),
                # Whether this clip was cut out of a sentence or spoken on
                # its own. Two clips in the same bank can differ this way,
                # because a carrier that keeps failing falls back.
                "carrier": bool(chosen.get("carrier")),
                "word_span_s": chosen.get("word_span_s"),
                "params": {
                    "exaggeration": preset.exaggeration,
                    "cfg_weight": preset.cfg_weight,
                    "temperature": preset.temperature,
                    "repetition_penalty": REPETITION_PENALTY,
                },
            }
            print(f"[keep] {rel} ({chosen['duration_s']:.2f}s, "
                  f"take {chosen['take']})", flush=True)

            if args.keep_rejects:
                for cand in takes:
                    if cand is chosen or cand["samples"] is None:
                        continue
                    round_tag = "carrier" if cand.get("carrier") else "alone"
                    rej = (out_root / lang / "rejects" /
                           f"{word}_{preset.name}_{round_tag}_t{cand['take']}.wav")
                    write_wav(rej, cand["samples"], sr)
        # After every root rather than once at the end, so a run that dies
        # halfway still leaves a manifest describing every clip it kept.
        save_manifest(manifest_path, merge_manifest(
            base_manifest, done_keys,
            [kept_by_job[i] for i in sorted(kept_by_job)]))

    sr = engine.sr
    try:
        run_jobs(jobs, engine, ref_wav, lang, args.takes, whisper,
                 out_root / lang / "carriers", on_done,
                 pipelined=not args.serial)
    finally:
        del engine
        gc.collect()
        if device == "cuda":
            torch.cuda.empty_cache()

    kept = [kept_by_job[i] for i in sorted(kept_by_job)]
    failures = [failed_by_job[i] for i in sorted(failed_by_job)]
    manifest = merge_manifest(base_manifest, done_keys, kept)
    save_manifest(manifest_path, manifest)

    if not args.no_contact_sheet:
        order_of = {p.name: i for i, p in enumerate(PRESETS)}
        for word in words:
            # Every clip the bank has of the word, not only this run's.
            clips = [
                (r["expression"], out_root / r["file"])
                for r in manifest["roots"]
                if (r["language"], r["word"]) == (lang, word)
            ]
            clips.sort(key=lambda c: order_of.get(c[0], len(order_of)))
            if not clips:
                continue
            sheet = out_root / lang / f"contact_{word}.mp3"
            if build_contact_sheet(sheet, clips):
                print(f"[sheet] {sheet}", flush=True)

    print()
    print(f"[done] kept {len(kept)}/{total} roots -> {manifest_path}",
          flush=True)
    if whisper is None:
        print("[done] NOT VERIFIED: --no-verify was passed, no transcript "
              "check ran.", flush=True)
    else:
        verified = sum(1 for r in kept if r["verified"])
        print(f"[done] transcript-verified: {verified}/{len(kept)}", flush=True)
    if use_carriers:
        cut = sum(1 for r in kept if r.get("carrier"))
        print(f"[done] cut out of a carrier sentence: {cut}/{len(kept)}; "
              f"the rest were rendered alone", flush=True)
    # The claim the preset table makes, measured. A correlation near zero
    # means the names are labels rather than deliveries, whatever they say.
    for row in expression_spread(kept):
        order = "n/a" if row["ordered"] is None else f"{row['ordered']:+.2f}"
        print(f"[done] {row['word']}: {row['n']} expressions span "
              f"{row['spread_lu']} LU "
              f"({row['quietest']:.1f} to {row['loudest']:.1f}) and "
              f"{row['shortest_s']:.2f}s to {row['longest_s']:.2f}s, "
              f"ordered as written {order}", flush=True)
    for f in failures:
        print(f"[done] missing: {f}", flush=True)
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
