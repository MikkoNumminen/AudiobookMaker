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
from dataclasses import dataclass, asdict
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


@dataclass(frozen=True)
class Preset:
    """One expression: a way of writing the word, plus generation knobs.

    Punctuation and case carry as much of the expression as the numeric
    knobs do, which is why the text form is part of the preset rather than
    something the caller supplies.
    """

    name: str
    case: str          # "upper" | "title" | "lower"
    suffix: str
    exaggeration: float
    cfg_weight: float
    temperature: float

    def text_for(self, word: str) -> str:
        if self.case == "upper":
            body = word.upper()
        elif self.case == "title":
            body = word[:1].upper() + word[1:]
        else:
            body = word.lower()
        return body + self.suffix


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
PRESETS: tuple[Preset, ...] = (
    Preset("scream",  "upper", "!!!", 1.60, 0.20, 0.90),
    Preset("shout",   "upper", "!",   1.30, 0.25, 0.80),
    Preset("urgent",  "title", "!",   1.00, 0.30, 0.70),
    Preset("excited", "title", "!",   0.90, 0.35, 0.75),
    Preset("command", "title", ".",   0.80, 0.50, 0.60),
    Preset("bright",  "title", "!",   0.70, 0.45, 0.60),
    Preset("basic",   "title", ".",   0.50, 0.30, 0.50),
    # A full stop rather than a comma. A trailing comma on a single isolated
    # word reads as an unfinished phrase and the model obliges: every take of
    # "Nolla," was heard as a continuation ("Ja nolla.", "On nolla.",
    # "Hyvää nolla.") and all four were rejected.
    Preset("narrate", "title", ".",   0.45, 0.40, 0.50),
    Preset("asking",  "title", "?",   0.60, 0.35, 0.60),
    Preset("soft",    "lower", ".",   0.35, 0.50, 0.45),
    Preset("dreamy",  "lower", "...", 0.30, 0.60, 0.40),
    # `dreamy` and `sleepy` share a text form on purpose: a literal "…" is
    # one token Chatterbox has no verified handling for, and the two presets
    # are already separated by every generation knob.
    Preset("sleepy",  "lower", "...", 0.20, 0.70, 0.35),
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
    """Lowercase, drop punctuation, split into tokens. Keeps ä/ö/å."""
    text = unicodedata.normalize("NFC", text).lower()
    text = re.sub(r"[^0-9a-zäöå\s]+", " ", text)
    return [t for t in text.split() if t]


def _edit_distance(a: str, b: str) -> int:
    if a == b:
        return 0
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def transcript_matches(expected: str, transcript: str) -> bool:
    """Did the model say the word we asked for, and nothing else?

    Deliberately strict about extra words: a take that transcribes as
    "yksi kaksi" is a ramble even if it is only a second long, and it must
    not reach the bank as a clip labelled "yksi".
    """
    tokens = normalize_transcript(transcript)
    if len(tokens) != 1:
        return False
    got = tokens[0]
    exp = expected.lower()
    if got == exp:
        return True
    if got in _DIGIT_WORDS and exp in _DIGIT_WORDS[got]:
        return True
    # One character of slack, so a clipped "yks" still counts as "yksi".
    # The first character has to match: without that guard "olla" (a real
    # Finnish word) is one edit from "nolla" and would be accepted as it.
    if (len(exp) >= 4 and got[:1] == exp[:1]
            and _edit_distance(got, exp) <= 1):
        return True
    return False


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
                 takes: int, band: tuple[float, float], verbose: bool) -> list[dict]:
    """Roll `takes` attempts and return every one, measured and trimmed."""
    text = preset.text_for(word)
    lo, hi = band
    out = []
    for i in range(takes):
        t0 = time.time()
        try:
            wav = engine.generate(
                text,
                language_id=language,
                audio_prompt_path=ref_wav,
                repetition_penalty=REPETITION_PENALTY,
                temperature=preset.temperature,
                exaggeration=preset.exaggeration,
                cfg_weight=preset.cfg_weight,
            )
        except Exception as exc:
            # A very short input can make the alignment analyzer slice an
            # empty tensor and raise ("Expected reduction dim 1 to have
            # non-zero size"), which is a property of one-word text rather
            # than of this word. A take that dies is a failed take: record
            # it and roll again, rather than losing the whole run to it.
            out.append({
                "take": i, "samples": None, "text": text, "in_band": False,
                "duration_s": 0.0, "peak_dbfs": None, "lufs": None,
                "render_s": round(time.time() - t0, 2),
                "error": f"{type(exc).__name__}: {exc}",
            })
            if verbose:
                print(f"      take {i}: engine error, {type(exc).__name__}",
                      flush=True)
            continue
        samples = trim_and_fade(_to_mono_numpy(wav), engine.sr)
        info = measure(samples, engine.sr)
        in_band = lo <= info["duration_s"] <= hi
        out.append({
            "take": i,
            "samples": samples,
            "text": text,
            "in_band": in_band,
            "render_s": round(time.time() - t0, 2),
            **info,
        })
        if verbose:
            flag = "ok " if in_band else "BAND"
            print(f"      take {i}: {info['duration_s']:.2f}s {flag} "
                  f"({time.time() - t0:.1f}s)", flush=True)
    return out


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
    for _, wav_path in clips:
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
    p.add_argument("--out", default=".local/word_bank", type=Path,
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
    p.add_argument("--no-verify", action="store_true",
                   help="skip the transcript check. The bank is then "
                        "unverified; say so wherever you report the result.")
    p.add_argument("--no-contact-sheet", action="store_true")
    p.add_argument("--keep-rejects", action="store_true",
                   help="also write discarded takes, for debugging presets")
    p.add_argument("--dry-run", action="store_true",
                   help="list what would be rendered without loading a model")
    return p.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)

    words = [w.strip().lower() for w in args.words.split(",") if w.strip()]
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
    if args.dry_run:
        for w in words:
            for p in presets:
                print(f"  {w}_{p.name}: {p.text_for(w)!r} "
                      f"ex={p.exaggeration} cfg={p.cfg_weight} "
                      f"temp={p.temperature}")
        return 0

    # Before the first chatterbox import, or the already-loaded module keeps
    # the unguarded code for this whole process.
    ensure_alignment_empty_guard()

    import torch
    from generate_chatterbox_audiobook import _load_engine

    device = args.device
    if device == "auto":
        device = "cuda" if torch.cuda.is_available() else "cpu"

    engine, ref_wav = _load_engine(device, args.ref_audio, language=lang)

    whisper = None
    if not args.no_verify:
        whisper = _load_whisper(args.whisper_model, args.whisper_device)

    kept: list[dict] = []
    failures: list[str] = []

    try:
        for word in words:
            band = duration_band(word)
            for preset in presets:
                print(f"[render] {word} / {preset.name} "
                      f"({preset.text_for(word)!r})", flush=True)
                takes = render_takes(engine, ref_wav, word, preset, lang,
                                     args.takes, band, verbose=True)

                # In-band takes first, shortest first inside that group. A
                # clean short take is a better sample than a clean long one:
                # less to trim, tighter trigger.
                ordered = sorted(
                    takes,
                    key=lambda t: (not t["in_band"], t["duration_s"]),
                )

                chosen = None
                for cand in ordered:
                    if not cand["in_band"]:
                        continue
                    tmp_path = roots_dir / f"{word}_{preset.name}.wav"
                    write_wav(tmp_path, cand["samples"], engine.sr)
                    if whisper is None:
                        cand["transcript"] = None
                        cand["verified"] = False
                        chosen = cand
                        break
                    text = transcribe(whisper, tmp_path, lang)
                    cand["transcript"] = text
                    if transcript_matches(word, text):
                        cand["verified"] = True
                        chosen = cand
                        break
                    print(f"      rejected take {cand['take']}: "
                          f"heard {text!r}", flush=True)

                if chosen is None:
                    target = roots_dir / f"{word}_{preset.name}.wav"
                    if target.exists():
                        target.unlink()
                    errors = sum(1 for t in takes if t.get("error"))
                    reason = (f"{lang}/{word}/{preset.name}: no take passed "
                              f"({args.takes} rolled"
                              + (f", {errors} engine error(s)" if errors else "")
                              + ")")
                    failures.append(reason)
                    print(f"[fail] {reason}", flush=True)
                    continue

                rel = f"{lang}/roots/{word}_{preset.name}.wav"
                kept.append({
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
                    "params": {
                        "exaggeration": preset.exaggeration,
                        "cfg_weight": preset.cfg_weight,
                        "temperature": preset.temperature,
                        "repetition_penalty": REPETITION_PENALTY,
                    },
                })
                print(f"[keep] {rel} ({chosen['duration_s']:.2f}s, "
                      f"take {chosen['take']})", flush=True)

                if args.keep_rejects:
                    for cand in takes:
                        if cand is chosen or cand["samples"] is None:
                            continue
                        rej = (out_root / lang / "rejects" /
                               f"{word}_{preset.name}_t{cand['take']}.wav")
                        write_wav(rej, cand["samples"], engine.sr)
    finally:
        del engine
        gc.collect()
        if device == "cuda":
            torch.cuda.empty_cache()

    manifest_path = out_root / MANIFEST_NAME
    manifest = load_manifest(manifest_path)
    regenerated = {(lang, w, p.name) for w in words for p in presets}
    manifest["roots"] = [
        r for r in manifest.get("roots", [])
        if (r.get("language"), r.get("word"), r.get("expression"))
        not in regenerated
    ]
    manifest["roots"].extend(kept)
    manifest["roots"].sort(key=lambda r: (r["language"], r["word"],
                                          r["expression"]))
    manifest["sample_rate"] = 24000
    manifest["presets"] = [asdict(p) for p in PRESETS]
    save_manifest(manifest_path, manifest)

    if not args.no_contact_sheet:
        for word in words:
            clips = [
                (r["expression"], out_root / r["file"])
                for r in kept if r["word"] == word
            ]
            clips.sort(key=lambda c: [p.name for p in PRESETS].index(c[0]))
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
    for f in failures:
        print(f"[done] missing: {f}", flush=True)
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
