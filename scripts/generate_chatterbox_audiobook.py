#!/usr/bin/env python
"""generate_chatterbox_audiobook.py — full PDF -> MP3 audiobook via Chatterbox-TTS.

Synthesizes a complete Finnish audiobook from a PDF using the
ChatterboxMultilingualTTS base model with the Finnish-NLP T3 finetune
swapped in. Applies the proven v7 fix stack from dev_chatterbox_fi.py:

  1. Three state-leak workarounds around upstream chatterbox-tts v0.1.7
     (forward-hook clearing, compiled-flag reset, tfmr config restore).
  2. Silero-VAD "loose Finnish" tail-trim (threshold≈0.25,
     min_silence_duration_ms=500, +100 ms head pad, +500 ms tail pad).
  3. Finnish text normalization via src.tts_engine.normalize_finnish_text.
  4. Sentence-start preamble trimming (pdf_parser sometimes eats a few
     chars of the body into the chapter title).
  5. 300-char chunk sizing (upstream-consensus fluency sweet spot).
  6. 7 kHz low-pass + loudness normalize to -20 dBFS post-processing.

Hardware expectations:
  * Windows 11 with NVIDIA RTX 3080 Ti (16 GB VRAM), CUDA.
  * Also works on macOS CPU for development, but ~60x slower.
  * No MPS path — Chatterbox has silent fallbacks on MPS that hurt
    quality; we default to CPU on Mac and CUDA on Windows.

Resume semantics:
  * Per-chunk WAV cache at .local/audiobooks/{pdf_stem}/.chunks/
    chunk_<hash>.wav, where the hash covers the chunk's TEXT, language
    and voice. Re-running skips any chunk whose file already exists and
    is healthy, so changing the text or the chunking rules only
    re-synthesizes the chunks that actually changed, wherever they moved
    to. Ctrl-C is safe between chunks.
  * .progress.json in the output dir tracks completed chapters, total
    chunks done, wall-clock elapsed, and estimated remaining time.
  * Pass --no-resume to wipe the cache dir and start from scratch.

Output layout:
  .local/audiobooks/{pdf_stem}/
    .chunks/chunk_<hash>.wav                (intermediate, content-keyed)
    .progress.json                          (resume state)
    {idx:02d}_{safe_title}.mp3              (one per chapter)
    00_full.mp3                             (concatenated book)

Usage:
  # dev machine (macOS):
  .venv-chatterbox/bin/python scripts/generate_chatterbox_audiobook.py --pdf book.pdf
  # production (Windows):
  .venv-chatterbox\\Scripts\\python.exe scripts\\generate_chatterbox_audiobook.py --pdf book.pdf

For the GPU cloud alternative (rental RTX or A100), see
scripts/chatterbox_cloud_runbook.md.
"""

from __future__ import annotations

import argparse
import atexit
import contextlib
import hashlib
import itertools
import json
import logging
import os
import re
import shutil
import signal
import sys
import time
import warnings
from pathlib import Path

# --- Silence cosmetic upstream warnings --------------------------------------
# These are not actionable for the end user; suppressing them keeps the
# AudiobookMaker log panel free of yellow WARNING noise. Narrow message
# filters so any NEW upstream warnings still surface for investigation.
#
# Upstream noise comes from THREE distinct channels and each needs its own
# muzzle:
#   1. Python `warnings` module       -> warnings.filterwarnings(...)
#   2. Python `logging` module        -> logger.setLevel(...) per namespace
#   3. Raw stderr prints (transformers) -> TRANSFORMERS_VERBOSITY env var
# All three must be set BEFORE the offending libraries import.
os.environ.setdefault("HF_HUB_DISABLE_IMPLICIT_TOKEN", "1")
os.environ.setdefault("TRANSFORMERS_VERBOSITY", "error")
# Belt-and-braces: also push it via PYTHONWARNINGS so subprocesses inherit.
os.environ.setdefault(
    "PYTHONWARNINGS",
    "ignore::FutureWarning,ignore::UserWarning",
)

warnings.filterwarnings("ignore", message=r".*LoRACompatibleLinear.*", category=FutureWarning)
warnings.filterwarnings("ignore", message=r".*torch\.backends\.cuda\.sdp_kernel.*", category=FutureWarning)
warnings.filterwarnings("ignore", message=r".*output_attentions.*", category=UserWarning)
warnings.filterwarnings("ignore", message=r".*Reference mel length.*", category=UserWarning)
warnings.filterwarnings("ignore", message=r".*HF_TOKEN.*unauthenticated requests.*", category=UserWarning)

# Module-level catch-alls for the three noisiest upstreams. Module regex is
# anchored at the start so sibling packages aren't accidentally silenced.
warnings.filterwarnings("ignore", category=FutureWarning, module=r"diffusers(\..*)?")
warnings.filterwarnings("ignore", category=UserWarning, module=r"diffusers(\..*)?")
warnings.filterwarnings("ignore", category=FutureWarning, module=r"transformers\.generation(\..*)?")
warnings.filterwarnings("ignore", category=UserWarning, module=r"transformers\.generation(\..*)?")
warnings.filterwarnings("ignore", category=FutureWarning, module=r"torch\.backends(\..*)?")
warnings.filterwarnings("ignore", category=UserWarning, module=r"huggingface_hub(\..*)?")
# The FutureWarning for `torch.backends.cuda.sdp_kernel()` is raised from
# inside `contextlib.contextmanager`, so its apparent "module" is
# `contextlib`, not `torch`. Catch it by category+filename pattern.
warnings.filterwarnings("ignore", category=FutureWarning, module=r"contextlib")

# The chatterbox AlignmentStreamAnalyzer and the "Reference mel length"
# notice are emitted through the `logging` module, not `warnings`. Mute
# them at the logger level. We keep ERROR so real failures still surface.
logging.getLogger("chatterbox").setLevel(logging.ERROR)
logging.getLogger("transformers").setLevel(logging.ERROR)


class _RefMelFilter(logging.Filter):
    """Drop the cosmetic "Reference mel length is not equal..." message.

    This comes from `logging.warning(...)` called on the root logger by
    upstream chatterbox preprocessing, so we can't just silence a child
    namespace — we attach a narrow filter to the root logger instead.
    """

    def filter(self, record: logging.LogRecord) -> bool:  # noqa: D401
        msg = record.getMessage()
        if "Reference mel length" in msg:
            return False
        return True


logging.getLogger().addFilter(_RefMelFilter())


class _HfTokenNagFilter(logging.Filter):
    """Drop ONLY the Hub's "set a HF_TOKEN / unauthenticated requests" nag.

    That advisory is not ours and not even a hardcoded library string — the HF
    Hub *server* sends the text in an ``X-HF-Warning`` response header on
    anonymous model downloads, and huggingface_hub relays it via
    ``logger.warning`` on the ``huggingface_hub.utils._http`` logger. The
    public Chatterbox-Finnish models download fine without a token, so the nag
    is just noise in the log panel.

    Why a filter rather than ``setLevel(logging.ERROR)`` on the namespace:
    huggingface_hub's ``_configure_library_root_logger()`` runs at import time
    — which is exactly when a download first pulls in ``utils._http`` — and
    resets the namespace level back to WARNING, silently undoing a top-of-file
    setLevel. A filter attached to the emitting logger survives that reset.
    And unlike a blunt namespace mute, it keeps the genuinely useful WARNING
    diagnostics on the same logger (rate-limit waits, retries, HTTP errors),
    which matter precisely because anonymous downloads get rate-limited.
    """

    def filter(self, record: logging.LogRecord) -> bool:  # noqa: D401
        msg = record.getMessage().lower()
        return "hf_token" not in msg and "unauthenticated" not in msg


# Attach to the emitting logger by name. getLogger() returns the same singleton
# huggingface_hub later fetches via get_logger(__name__), so attaching here —
# before the library is imported — still gates its records.
logging.getLogger("huggingface_hub.utils._http").addFilter(_HfTokenNagFilter())
# -----------------------------------------------------------------------------

# Stamp printed at startup (and in --selftest) so any log immediately shows
# WHICH copy of this script executed. A frozen install runs this file from
# <install>\_internal\scripts\; if an app update ever leaves a stale copy
# behind, the stamp in the user's log is the diagnostic. Bump when editing
# this file.
RUNNER_BUILD = "2026-12-30.1"

# Make `src.*` importable when the script is run from anywhere. APPEND, do not
# prepend: in a frozen install _REPO_ROOT is the app's _internal bundle dir,
# and prepending it would let bundled packages shadow the Chatterbox venv's own
# packages (torch/transformers/numpy) for this subprocess. Appending keeps
# `src.*` importable (it exists nowhere else) while the venv always wins for
# everything it actually has.
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.append(str(_REPO_ROOT))


def _force_utf8_stdio() -> None:
    """Make stdout/stderr UTF-8 before anything prints.

    A piped stdout on Windows defaults to cp1252, and the runner prints its
    own path (the build stamp, and the ffmpeg setup warning below). An install
    folder name cp1252 cannot encode crashed the runner on that first print
    whenever the launcher had not set PYTHONIOENCODING; the installer's smoke
    test had not, so Repair always failed on such a machine.
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError):
            pass


# Only as a script: tests import this module, and reconfiguring pytest's own
# streams at import time would leak into every other test.
if __name__ == "__main__":
    _force_utf8_stdio()

# Point pydub at our bundled ffmpeg/ffprobe. Without this the final MP3
# assembly step fails with FileNotFoundError when the Chatterbox venv
# doesn't have ffmpeg on PATH — common in both dev and frozen installs.
try:
    from src.ffmpeg_path import setup_ffmpeg_path
    setup_ffmpeg_path()
except Exception as _exc:
    print(f"[setup] ffmpeg path setup failed: {_exc}", flush=True)

FINNISH_REPO = "Finnish-NLP/Chatterbox-Finnish"
FINNISH_T3_FILE = "models/best_finnish_multilingual_cp986.safetensors"
FINNISH_REF_WAV = "samples/reference_finnish.wav"
# Pin the model revision so a future upstream commit that renames/moves the
# exact files above can't silently break synthesis (the same failure class as
# a rotated download URL). This SHA is the validated-working revision — it is
# what the cache resolves to today. Bump it deliberately after re-validating.
FINNISH_REVISION = "d15775e1788055e67f49dfc6da402021e51bd0f0"

# Finnish "Golden Settings" from the model card.
FI_REPETITION_PENALTY = 1.5
FI_TEMPERATURE = 0.5
FI_EXAGGERATION = 0.5
FI_CFG_WEIGHT = 0.3

# Chatterbox-Finnish is only stable inside a band of audio-seconds-per-char.
# BELOW MIN: the T3 sampler emitted EOS early and dropped speech (a silent
# gap mid-sentence). ABOVE MAX: the model rambled/repeated on a fragment —
# e.g. 12s of audio for a 7-char clause like "vuoksi," — which survives
# VAD-trimming straight into the book as garbage. The synth re-rolls an
# out-of-band chunk and keeps the attempt NEAREST the band (see
# _ratio_badness) — not merely the longest, which would prefer a rambler over
# a clean roll.
#
# MIN is the truncation floor. A naive 0.040 is only a *catastrophe* detector:
# it caught chunks that dropped >~50% of their speech but let PARTIAL
# truncations (a sentence missing a third of its words) ship silently just
# above it. The 0.058 floor is DATA-DERIVED: on the Finnish finetune healthy
# chunks cluster at >=0.062 s/char (median ~0.074) and the partial truncations
# form a separated tail below ~0.056, with a clean valley between — 0.058 sits
# in it, catching the truncations while sparing the densest legitimate chunk.
#
# CALIBRATION CAVEAT: these thresholds are measured on the Finnish (T3) voice
# only. The --language en path reuses them; that is expected to be safe because
# English renders slower per character (so it sits well above the floor), and
# any miscalibration surfaces loudly via the "[warn] ... STILL ..." line rather
# than as silent bad audio. Re-derive the band from a measured English run
# before leaning on en synthesis at scale — do NOT invent en numbers without
# data (the FI numbers above are kept honest by being measured).
MIN_AUDIO_S_PER_CHAR = 0.058
MAX_AUDIO_S_PER_CHAR = 0.200
# Below this char count, s/char is too noisy to judge (a genuine 3-word
# sentence can be brief), so skip the band guard. Tiny chunks are also merged
# away upstream (CHUNK_MIN_CHARS) so they rarely reach the synth.
MIN_AUDIO_RETRY_CHAR_FLOOR = 40
# Fixed cost of speaking anything at all: the model's lead-in and tail.
# Added to the rambling ceiling so a short utterance is not judged as if
# it should have been spoken at the same seconds-per-character rate as a
# 300-character paragraph. A title, or a one-line paragraph between two
# headings, is legitimately short and legitimately slow.
SYNTH_OVERHEAD_S = 1.0
MIN_AUDIO_MAX_RETRIES = 5        # 1 initial + up to 5 re-rolls

# --- Relative sweep (Pass R) -------------------------------------------
#
# MIN_AUDIO_S_PER_CHAR above is an ABSOLUTE floor, and it is set low enough
# to be safe for the fastest text we narrate. That makes it blind to the
# common case: a chapter whose healthy rate is 0.070 can truncate a chunk
# down to 0.060 and sail straight past a 0.058 floor untouched. Observed on
# a real conversion — nine of sixty-four chunks lost their closing clause
# and six of those nine were never retried, because they were "fine"
# against the constant while being plainly wrong against their neighbours.
#
# So after a chapter's chunks exist, compare each one against the MEDIAN
# rate of that same chapter. Same voice, same language, same text — the
# median is a far better expectation than any constant can be, and it costs
# nothing to compute.
#
# Median (not mean) because the outliers we are hunting would drag a mean
# down toward themselves and hide exactly what we want to see.
MEDIAN_SWEEP_REL_FLOOR = 0.88     # re-roll below 88% of the chapter median
MEDIAN_SWEEP_MIN_CHUNKS = 8       # fewer than this and a median means little
MEDIAN_SWEEP_MAX_RETRIES = 3
# If more than this fraction is below the floor, the problem is not a few
# bad rolls — the text or the voice is off, and re-rolling half a book
# would burn hours to fix nothing. Sweep the worst offenders and say so.
MEDIAN_SWEEP_MAX_FRACTION = 0.25

# A chapter with fewer chunks than MEDIAN_SWEEP_MIN_CHUNKS is compared with
# the chapters before it. At the start of a book, or in a short text, it is
# compared with the rate the voice had in earlier conversions. Another text in
# the same voice can differ by some percent. A healthy chunk that is judged
# short costs a few seconds of re-rolls, and a cut-off one a sentence.
VOICE_RATES_FILE = Path.home() / ".audiobookmaker" / "voice_rates.json"
VOICE_RATES_KEPT = 100
# The two built-in voices, measured on 2026-12-30 (docs/FINDINGS.md F-027).
BUILT_IN_VOICE_RATES = {"fi": 0.0687, "en": 0.0620}

# The engine stops when a sound token repeats, to end a voice that is stuck. A
# pause between two sentences repeats a token too. With 3 in a row, 19 of 39
# Finnish chunks and 9 of 36 English ones lost their end; with 10, none did.
STOP_AFTER_REPEATS = 10

# Minimum chunk size handed to the chunker: fold stray sub-60-char clauses
# into a neighbor so the model never sees a fragment it would ramble on.
CHUNK_MIN_CHARS = 60

# The engine's alignment check (chatterbox AlignmentStreamAnalyzer, 0.1.7)
# reads `A[completed_at:, :-5].max(dim=1)` once it thinks speech is done,
# where A has one column per text token: start token, language token, the
# text's own tokens, stop token. With 5 or fewer there are no columns left
# and torch raises "max(): Expected reduction dim 1 to have non-zero size",
# ending the whole run on one chunk. A heading is always its own chunk and
# is never folded into a neighbour, so a heading of one or two short tokens
# ("A", a lone letter or number) reaches the engine like this. Such a chunk
# is rendered with the check off; the rambling edge of the band guard still
# re-rolls a take that runs on.
ANALYZER_MIN_TEXT_TOKENS = 6

# A chunk whose synthesis still fails after one retry becomes this much
# silence, so one bad chunk costs a moment of the book instead of the run.
SKIPPED_CHUNK_SILENCE_MS = 700
# Failing this many chunks in a row means the problem is not the text.
MAX_CONSECUTIVE_CHUNK_FAILURES = 3

# Post-processing targets.
LOWPASS_HZ = 7000
TARGET_DBFS = -20.0

# A section is left out only when it is a table of contents or text a PDF
# broke into single letters. Never for being short: a prologue is short.
MAX_SINGLE_LETTER_RATIO = 0.2

# Inter-chapter gap in the full-book concat.
INTER_CHAPTER_SILENCE_MS = 500

# Silero-VAD: English-trained; quiet Finnish word endings can read as silence.
# Keep tail padding generous — better a slightly long pause than clipped speech.
VAD_SPEECH_THRESHOLD = 0.25
VAD_MIN_SILENCE_MS = 500
VAD_HEAD_PAD_MS = 100
VAD_TAIL_PAD_MS = 500

# The engine stops after 1000 speech tokens, 40 seconds, whatever is left to
# say. Finnish needs about 0.074 s per character, so text is lost from about
# 540 characters on. The upper limit leaves room for a slow voice and for a
# short leftover sentence folded in.
MAX_CHUNK_CHARS_LIMIT = 450
MIN_CHUNK_CHARS_LIMIT = 20

# Mid-phrase joins. When a single sentence/clause is longer than chunk_chars
# the chunker force-splits it between two words, so two adjacent chunks are
# really one continuous phrase. The generous sentence-end pads above (500ms
# tail + 100ms head) plus the 100ms inter-chunk gap then land ~700ms of
# silence *inside* the phrase — heard as an unnatural pause exactly where a
# force-split fell between two words of one continuous phrase.
#
# Trimming relative to silero's speech-end doesn't help here: silero counts
# the trailing quiet as speech, so its end timestamp sits near the chunk end
# and the pad never bites. Instead, at a mid-phrase join we HARD-CAP the
# absolute silence at the junction — trailing silence of the left chunk down
# to MID_JOIN_TAIL_KEEP_MS, leading silence of the right chunk down to
# MID_JOIN_HEAD_KEEP_MS, measured at MID_JOIN_SILENCE_DB — and drop the gap.
# Measured on a Finnish legal excerpt this turns 530–1370ms pauses into a
# uniform ~110ms word-to-word transition. Real sentence/clause boundaries are
# untouched and keep the generous pads + gap.
MID_JOIN_SILENCE_DB = -40.0
MID_JOIN_TAIL_KEEP_MS = 70
MID_JOIN_HEAD_KEEP_MS = 40

# dB fallback when silero-vad is missing: trailing must stay conservative.
VAD_FALLBACK_HEAD_DB = -42.0
VAD_FALLBACK_TRAIL_DB = -52.0
VAD_FALLBACK_HEAD_KEEP_MS = 40
VAD_FALLBACK_TRAIL_KEEP_MS = 100

# Inter-chunk pause, tiered by the left chunk's final punctuation. Both edges
# of every chunk are first capped to the mid-join keeps (MID_JOIN_TAIL_KEEP_MS
# trailing + MID_JOIN_HEAD_KEEP_MS leading); the gap below is then added on
# top, so the silence at a seam is:
#   mid-word  ~110ms  (70 + 0   + 40)  force-split inside a phrase — rejoin tight
#   clause    ~260ms  (70 + 150 + 40)  , : ; — –
#   sentence  ~480ms  (70 + 370 + 40)  . ! ? …
# Measured cause (Finnish legal excerpt, 2026-06): without the tiering the
# assembly gave a comma at a chunk seam the SAME ~1.1s pause as a full stop —
# the 500ms VAD tail pad stacked on the model's own trailing pause — heard as a
# weird ~1.1s pause at a comma that happened to land on a chunk seam.
CLAUSE_SEAM_GAP_MS = 150
SENTENCE_SEAM_GAP_MS = 370
# Around a heading. Applied on BOTH sides, so a section title is framed by
# silence rather than butted against the prose either side of it.
#
# Audiobooks mark a section change with a pause and nothing else — no spoken
# "new chapter" announcement — so this has to be clearly longer than the
# 370 ms that follows an ordinary full stop, or a listener reads it as just
# another sentence break. Reported from the field: the narrator ran the title
# straight into the body and there was no way to hear where a chapter began.
HEADING_SEAM_GAP_MS = 900

# The Finnish model sometimes renders very long pauses (up to ~1.6s measured)
# at a period or comma that lands in the MIDDLE of a chunk. VAD only trims the
# chunk edges, so those internal over-pauses survive into the book as weird
# mid-sentence gaps. Cap any in-chunk silence longer than this down to this
# length (≈ a natural sentence pause); speech is never touched.
MAX_INTERNAL_SILENCE_MS = 480

# Window step (ms) for the assembly silence scans. The default 1ms step scans
# every millisecond — ~400x more work than needed at these granularities and a
# real drag on assembling a long book (three full-segment scans per chunk).
# 10ms is far finer than any pause we cap (40/70/480ms) and stays conservative:
# trailing-silence end still reports as the true segment end, and a leading
# scan only ever keeps a hair MORE lead-in, never clips speech.
SILENCE_SCAN_STEP_MS = 10

SETUP_INSTRUCTIONS = (
    "The Chatterbox engine could not load. Its Python environment is either "
    "missing or has incompatible package versions (for example a transformers "
    "version that no longer matches chatterbox-tts). Open AudiobookMaker and "
    "click the Install engines button in the top-right of the main window to "
    "(re)install it — this repairs an existing broken environment, not just a "
    "fresh one."
)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Generate a full Finnish PDF->MP3 audiobook via "
                    "Chatterbox-TTS + Finnish-NLP finetune.",
    )
    p.add_argument("--pdf", default=None, help="Input PDF file.")
    p.add_argument(
        "--epub",
        default=None,
        help="Input EPUB file (alternative to --pdf).",
    )
    p.add_argument(
        "--docx",
        default=None,
        help="Input DOCX (Word) file (alternative to --pdf / --epub).",
    )
    p.add_argument(
        "--text-file",
        default=None,
        help="Input plain text file (alternative to --pdf / --epub / --docx).",
    )
    p.add_argument(
        "--out",
        default=".local/audiobooks",
        help="Output directory root. Per-book subdir is created.",
    )
    p.add_argument(
        "--chapters",
        default=None,
        help="Comma-separated list of chapter indices to synthesize. "
             "Default: all chapters passing skip heuristics.",
    )
    p.add_argument(
        "--chunks-per-chapter",
        type=int,
        default=0,
        help="Cap chunks per chapter (0 = unlimited). Useful for smoke tests.",
    )
    p.add_argument(
        "--device",
        choices=("cuda", "cpu", "auto"),
        default="auto",
        help="Torch device. 'auto' picks cuda if available, else cpu.",
    )
    p.add_argument(
        "--resume",
        dest="resume",
        action="store_true",
        default=True,
        help="(default) Re-use cached chunk WAVs on restart.",
    )
    p.add_argument(
        "--no-resume",
        dest="resume",
        action="store_false",
        help="Wipe the .chunks cache before starting.",
    )
    p.add_argument(
        "--chunk-chars",
        type=int,
        default=300,
        help="Target characters per chunk (upstream-consensus sweet spot). "
             f"At most {MAX_CHUNK_CHARS_LIMIT}: the engine cannot speak more "
             "than 40 seconds in one go.",
    )
    p.add_argument(
        "--selftest",
        action="store_true",
        help="Verify the venv can load the full synthesis stack (torch + CUDA "
             "+ chatterbox + helpers) through THIS script's exact code path, "
             "then exit. Used by the installer's post-install smoke test so "
             "install verification and real synthesis can never diverge.",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="Parse the PDF, count chunks per chapter, estimate total synth "
             "time from --rtf, print the plan and exit. Does NOT import torch.",
    )
    p.add_argument(
        "--rtf",
        type=float,
        default=0.17,
        help="Real-time factor used for --dry-run estimates. Observed ~0.17 "
             "on RTX 3080 Ti with the Finnish finetune.",
    )
    p.add_argument(
        "--ref-audio",
        default=None,
        help="Override reference voice clone WAV. Default: fetch from the "
             "Finnish-NLP/Chatterbox-Finnish repo on HuggingFace.",
    )
    p.add_argument(
        "--language",
        default="fi",
        choices=["fi", "en"],
        help="Synthesis language. 'fi' uses the Finnish T3 finetune (Grandmom "
             "in Finnish). 'en' uses the base multilingual model with a "
             "voice-clone reference (Grandmom in native English).",
    )
    p.add_argument(
        "--voice-pack",
        default=None,
        help="Optional voice-pack directory. Clones from the pack's own clip "
             "(reference.wav, else sample.wav) and applies its LoRA adapter "
             "if present. Few-shot packs (reference clip only, no adapter) "
             "are supported — the adapter step is skipped.",
    )
    p.add_argument(
        "--takes",
        type=int,
        default=1,
        help="Render each chunk this many times and keep the take whose "
             "transcript matches the text best. Needs faster-whisper in the "
             "engine environment; without it, one take is made as usual. "
             "Replaces the duration-based retries and Pass R for the run. "
             "A dev option for voice packs, whose single takes sometimes "
             "drop words.",
    )
    p.add_argument(
        "--takes-whisper-model",
        default="large-v3",
        help="faster-whisper model used to judge takes when --takes > 1.",
    )
    args = p.parse_args()
    if args.takes < 1:
        p.error("--takes must be at least 1")
    return args


# ---------------------------------------------------------------------------
# Helpers that don't need torch
# ---------------------------------------------------------------------------


def _safe_title(title: str) -> str:
    cleaned = "".join(
        c if c.isalnum() or c in " -_" else "_" for c in title.strip()
    )
    cleaned = cleaned.strip().replace("  ", " ")
    return cleaned[:80] or "chapter"


# Longest thing a run adds to its folder's path: a chapter MP3 with an 80
# character title, its number, part number and temporary ending.
_LONGEST_FILE_IN_FOLDER = 110


def _work_folder(out_dir: Path, stem: str) -> Path:
    """The folder for a book's chapters and cached chunks.

    Named after the book. Windows drops dots and spaces at the end of a folder
    name, and refuses paths of 260 characters, so such names are changed; a
    folder an earlier run managed to make keeps its name, and its cache.
    """
    name = stem.rstrip(" .") or "book"
    folder = out_dir / name
    room = 259 - len(str(out_dir)) - 1 - _LONGEST_FILE_IN_FOLDER
    if len(name) > max(room, 24) and not (folder / ".chunks").is_dir():
        mark = hashlib.sha256(stem.encode("utf-8")).hexdigest()[:8]
        name = f"{name[:max(room, 24) - 9].rstrip(' .')}_{mark}"
        folder = out_dir / name
    return folder


# Exactly four dots: with "or more", a line of 3000 dots took minutes.
_CONTENTS_LINE_RE = re.compile(r"(?:\.{4}|(?:\. ){3}|…{2,})[\s.]*\d+\s*$")


def _skip_reason(content: str) -> str | None:
    """Why a section of a PDF should not be read aloud, or None to read it."""
    if not any(c.isalnum() for c in content):
        return "no text"
    # Dots and then a page number, on several lines. One "...." in a story
    # whose paragraph is a single line is no contents page. Nor is a short list
    # of contents with a few long paragraphs after it: count letters too.
    lines = [line for line in content.splitlines() if line.strip()]
    entries = [line for line in lines if _CONTENTS_LINE_RE.search(line)]
    if (len(entries) >= 3 and len(entries) > len(lines) / 2
            and sum(map(len, entries)) > sum(map(len, lines)) / 2):
        return "table of contents"
    # Letters in runs of five or more, over the whole section: a title set with
    # wide letter spacing, or a text full of "I" and "a", is no broken text.
    words = content.split()
    single = 0
    for alone, run in itertools.groupby(
            words, key=lambda w: len(w) == 1 and w.isalpha()):
        length = len(list(run))
        single += length if alone and length >= 5 else 0
    # A handful of words says nothing: "A B C" can be a heading.
    if len(words) >= 40 and single / len(words) > MAX_SINGLE_LETTER_RATIO:
        return "text broken into single letters"
    return None


def _select_chapters(book, only: set[int] | None):
    """Return [(idx, chapter), ...] for chapters that will be synthesized.

    ``idx`` numbers the output files. It is the chapter's place in the whole
    book, also when ``only`` picks a few, so a quick test of chapter 7 does
    not write a second file 01.
    """
    selected = []
    for ch in book.chapters:
        reason = _skip_reason(ch.content)
        if reason:
            if only is None or ch.index in only:
                print(f"[warn] left out section {ch.title!r} "
                      f"({len(ch.content)} characters): {reason}", flush=True)
            continue
        selected.append(ch)
    return [(pos, ch) for pos, ch in enumerate(selected, start=1)
            if only is None or ch.index in only]


def _prepare_chapter_chunks(chapter, chunk_chars: int, chunks_cap: int,
                            language: str = "fi", hard_max: int = 0):
    """Normalize + chunk a chapter's content.

    Returns ``(chunks, heading_indices)`` — NOT a bare list. Callers that
    iterate the return value directly get the chunk list and an index set as
    two "chunks".

    Routes through the language-aware dispatcher so English runs
    don't get Finnish-specific rewrites (Roman numerals expanded
    as Finnish ordinals, case-inflected numbers, etc.).
    """
    from src.tts_chunking import (
        classify_heading_blocks,
        split_blocks_into_chunks,
        split_into_blocks,
    )
    from src.tts_normalizer import normalize_text, prepare_raw_text
    raw = prepare_raw_text(chapter.content).strip()

    # Headings are classified on the RAW text, then chunked on the normalized
    # text. The classification cannot be done after normalization: its
    # `terminate_paragraphs` pass appends a full stop to every unpunctuated
    # paragraph-final line, which is exactly what tells a heading apart from a
    # one-sentence paragraph. Do it late and every short paragraph in the book
    # earns a section-break pause.
    #
    # Blank lines survive normalization, so block indices line up between the
    # two. If they ever stop lining up, fall back to no headings rather than
    # pausing in the wrong places.
    #
    # An ISBN or ornament line normalizes to nothing, or to the full stop that
    # was added to it. The engine must never be asked to say that, so blocks
    # without a letter or a digit go, on both sides.
    def _says_something(block: str) -> bool:
        return any(c.isalnum() for c in block)

    raw_blocks = split_into_blocks(raw)
    all_blocks = split_into_blocks(normalize_text(raw, language))
    norm_blocks = [b for b in all_blocks if _says_something(b)]
    flags = classify_heading_blocks(raw_blocks)
    if len(all_blocks) == len(raw_blocks):
        flags = [flag for flag, block in zip(flags, all_blocks)
                 if _says_something(block)]
    else:
        flags = [flag for flag, block in zip(flags, raw_blocks)
                 if _says_something(normalize_text(block, language))]
    if len(norm_blocks) != len(flags):
        # Not an error, but it means this chapter gets no heading pauses at
        # all, and a user reporting "the pauses came back on chapter 7" needs
        # something in the log to point at.
        print(
            f"[setup] chapter block structure changed during normalization "
            f"({len(raw_blocks)} -> {len(norm_blocks)}); no heading pauses "
            f"for this chapter",
            flush=True,
        )
        flags = [False] * len(norm_blocks)

    # min_chars folds stray sub-60-char clauses into a neighbor: Chatterbox
    # rambles for 10+ seconds on a tiny fragment, so it must never see one.
    chunks, heading_indices = split_blocks_into_chunks(
        list(zip(norm_blocks, flags)),
        max_chars=chunk_chars,
        min_chars=CHUNK_MIN_CHARS,
        hard_max=hard_max,
    )
    if chunks_cap and chunks_cap > 0:
        chunks = chunks[:chunks_cap]
        heading_indices = {i for i in heading_indices if i < chunks_cap}
    return chunks, heading_indices


def _format_hms(seconds: float) -> str:
    seconds = max(0, int(seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}h{m:02d}m"
    return f"{m}m{s:02d}s"


def _dry_run(args) -> int:
    """Parse the input book, print chunk plan, estimate synth time. No torch."""
    if args.epub:
        from src.epub_parser import parse_epub
        print(f"[dry-run] parsing {args.epub}", flush=True)
        book = parse_epub(args.epub)
    elif args.docx:
        from src.docx_parser import parse_docx
        print(f"[dry-run] parsing {args.docx}", flush=True)
        book = parse_docx(args.docx)
    elif args.text_file:
        # Mirror main()'s plain-text branch: a single synthetic chapter.
        # Without this, --dry-run --text-file falls through to parse_pdf(None).
        from types import SimpleNamespace
        text_path = Path(args.text_file).expanduser().resolve()
        if not text_path.is_file():
            print(f"[dry-run] text file not found: {text_path}", flush=True)
            return 2
        print(f"[dry-run] reading {text_path.name}", flush=True)
        from src.tts_chunking import read_text_file
        content = read_text_file(text_path)
        chapter = SimpleNamespace(
            index=0, title="Text", content=content, page_start=0, page_end=0,
        )
        book = SimpleNamespace(
            chapters=[chapter],
            metadata=SimpleNamespace(title=text_path.stem),
        )
    else:
        from src.pdf_parser import parse_pdf
        print(f"[dry-run] parsing {args.pdf}", flush=True)
        book = parse_pdf(args.pdf)
    only = None
    if args.chapters:
        only = {int(x) for x in args.chapters.split(",") if x.strip()}
    if args.text_file:
        selected = list(enumerate(book.chapters, start=1))
    else:
        selected = _select_chapters(book, only)
    if not selected:
        print("[dry-run] nothing to read aloud in this document", flush=True)
        return 1

    total_chars = 0
    total_chunks = 0
    per_chunk_audio_s = 15.0  # rough: 300 chars -> ~15s Finnish audio
    print(f"[dry-run] {len(selected)} chapters pass filters", flush=True)
    for pos, ch in selected:
        chunks, _ = _prepare_chapter_chunks(ch, args.chunk_chars,
                                            args.chunks_per_chapter,
                                            language=args.language,
                                            hard_max=getattr(
                                                args, "pack_chunk_limit", 0))
        total_chars += len(ch.content)
        total_chunks += len(chunks)
        title_preview = ch.title[:60] if ch.title else f"chapter {ch.index}"
        print(
            f"  [{pos:02d}] idx={ch.index} {title_preview!r}: "
            f"{len(ch.content)} chars -> {len(chunks)} chunks",
            flush=True,
        )
    est_audio_s = total_chunks * per_chunk_audio_s
    est_synth_s = est_audio_s * args.rtf
    print(
        f"[dry-run] total: {total_chunks} chunks, "
        f"~{_format_hms(est_audio_s)} audio, "
        f"~{_format_hms(est_synth_s)} synth @ rtf={args.rtf}",
        flush=True,
    )
    return 0


# ---------------------------------------------------------------------------
# Main synthesis (lazy imports)
# ---------------------------------------------------------------------------


GPU_REINSTALL_HINT = (
    "Fix: when this conversion has finished (or after you stop it), click the "
    "Install engines button in the top-right of the main window and Repair "
    "the Chatterbox engine. The installer then picks the torch build that "
    "matches this GPU."
)


def _gpu_arch_mismatch(torch) -> list[str]:
    """Explain why the CUDA device cannot run this torch build; [] if it can.

    A torch build only carries kernels for the GPUs in get_arch_list(). On any
    other GPU, CUDA still reports available and tensors still copy to the card,
    but the first real computation dies with "no kernel image is available for
    execution on the device" (seen when a new GPU went into a machine whose
    engine was installed for the old one). Rule and build table:
    src/torch_builds.py.
    """
    from src.torch_builds import arch_list_covers

    index = torch.cuda.current_device()
    capability = tuple(torch.cuda.get_device_capability(index))
    arch_list = torch.cuda.get_arch_list()
    if arch_list_covers(arch_list, capability):
        return []
    return [
        f"GPU {torch.cuda.get_device_name(index)} (compute capability "
        f"{capability[0]}.{capability[1]}) cannot run the installed torch "
        f"{torch.__version__}, which only has GPU code for "
        f"{' '.join(arch_list) or 'no GPU'}.",
        GPU_REINSTALL_HINT,
    ]


def _select_gpu(torch):
    """Make the GPU this run should use the current CUDA device.

    Returns ``(gpus, chosen)``: every CUDA device found, and the chosen one
    (None when the installed torch build runs on none of them). Selecting it
    as the current device makes every later plain ``"cuda"`` (the engine
    load, the selftest kernel) land on it. Rule: src/torch_builds.pick_gpu.
    """
    from src.torch_builds import GpuSpec, pick_gpu

    gpus = []
    for index in range(torch.cuda.device_count()):
        props = torch.cuda.get_device_properties(index)
        gpus.append(GpuSpec(
            index=index,
            name=props.name,
            capability=(props.major, props.minor),
            sm_count=props.multi_processor_count,
            memory_bytes=props.total_memory,
        ))
    chosen = pick_gpu(gpus, torch.cuda.get_arch_list())
    if chosen is not None:
        torch.cuda.set_device(chosen.index)
    return gpus, chosen


def _resolve_device(requested: str) -> str:
    import torch
    if requested in ("auto", "cuda") and torch.cuda.is_available():
        gpus, chosen = _select_gpu(torch)
        if chosen is not None:
            if len(gpus) > 1:
                for gpu in gpus:
                    print(f"[setup] found GPU {gpu.index}: {gpu.describe()}",
                          flush=True)
            print(f"[setup] GPU in use: {chosen.describe()}", flush=True)
            return "cuda"
        mismatch = _gpu_arch_mismatch(torch)
        if not mismatch:
            return "cuda"
        for line in mismatch:
            print(f"[warn] {line}", flush=True)
        # One structured line for the GUI, which shows it as a notice in the
        # user's language (launcher_bridge.ChatterboxLineParser, "gpu_fallback").
        index = torch.cuda.current_device()
        major, minor = torch.cuda.get_device_capability(index)
        print(f"[setup] gpu fallback: gpu={torch.cuda.get_device_name(index)}; "
              f"capability={major}.{minor}; torch={torch.__version__}",
              flush=True)
        print("[warn] Using the CPU for this conversion instead: it works, but "
              "much more slowly. Finished parts are kept and reused after the "
              "fix.", flush=True)
        return "cpu"
    if requested == "auto":
        print("[warn] CUDA not available; falling back to cpu (slow).",
              flush=True)
        if not torch.version.cuda:
            print(f"[warn] The installed torch {torch.__version__} is a "
                  "CPU-only build. If this machine has an NVIDIA GPU: "
                  + GPU_REINSTALL_HINT, flush=True)
        return "cpu"
    if requested == "cuda":
        print("[warn] CUDA requested but not available; using cpu.",
              flush=True)
        return "cpu"
    return requested


def _clear_chatterbox_state(engine) -> None:
    """Reset Chatterbox state between chunks — prevent long-run drift.

    The upstream ``chatterbox-tts`` v0.1.7 ``AlignmentStreamAnalyzer`` leaks
    state in two ways that bite hard over a 4+ hour run:

    1. Forward hooks registered on transformer layers are never removed.
    2. Transformer config (``output_attentions``, ``_attn_implementation``)
       is mutated without restoration, and the "originals" are re-saved on
       every call as already-mutated values.

    See ``docs/upstream/chatterbox/BUG_REPORT.md`` for the full analysis.

    We mitigate the upstream bugs here AND add memory hygiene that the
    original workaround lacked. Without ``gc.collect()`` +
    ``torch.cuda.empty_cache()`` the CUDA allocator's cached blocks grow
    over thousands of chunks; combined with any residual analyzer state
    this manifests as monotonically worsening quality — sentence endings
    get swallowed more and more toward the end of a long book.

    Defense-in-depth, called before every ``engine.generate()``:

    * Clear stale forward hooks on all transformer layers.
    * Force ``compiled = False`` so the next call rebuilds ``patched_model``.
    * Drop the reference to the previous ``patched_model`` so Python can
      reclaim its analyzer (and the analyzer's closures over stale tensors).
    * Restore ``tfmr.config`` to the canonical Chatterbox-multilingual
      defaults.
    * ``gc.collect()`` to drop dead Python references promptly.
    * ``torch.cuda.empty_cache()`` to release the CUDA allocator's idle
      cached blocks so fragmentation does not accumulate.
    """
    import gc

    try:
        for layer in engine.t3.tfmr.layers:
            layer.self_attn._forward_hooks.clear()
    except AttributeError:
        pass
    try:
        engine.t3.compiled = False
        # Drop the previous patched_model so the old AlignmentStreamAnalyzer
        # (and its closures over CUDA tensors) can be freed before we build
        # the next one. Without this, the reference lingers until the next
        # generate() call overwrites it — which does still happen, but GC
        # timing is less predictable across thousands of calls.
        if hasattr(engine.t3, "patched_model"):
            engine.t3.patched_model = None
        engine.t3.tfmr.config._attn_implementation = "sdpa"
        engine.t3.tfmr.config.output_attentions = False
    except AttributeError:
        pass

    # Force Python GC so any just-dropped analyzer / patched_model is freed
    # before the next generate() allocates its replacement.
    gc.collect()

    # Release CUDA allocator idle blocks. On a long run this keeps the
    # working set stable instead of creeping upward with fragmentation.
    try:
        import torch
        if torch.cuda.is_available():
            torch.cuda.empty_cache()
    except Exception:
        pass


def _chatterbox_hook_count(engine) -> int:
    """Return total forward-hook count across all transformer layers.

    Used for observability: if this grows beyond a small constant during
    a long run, ``_clear_chatterbox_state`` is not doing its job.
    """
    try:
        return sum(
            len(layer.self_attn._forward_hooks)
            for layer in engine.t3.tfmr.layers
        )
    except AttributeError:
        return -1


def _gpu_mem_stats_mb() -> dict[str, float]:
    """Return CUDA memory stats in MiB, or empty dict if CUDA unavailable.

    Included in per-chunk observability so we can see memory creep over
    a long run. ``allocated`` is live tensor memory; ``reserved`` is
    allocator-held memory (the number that grows on fragmentation).
    """
    try:
        import torch
        if not torch.cuda.is_available():
            return {}
        return {
            "allocated_mb": torch.cuda.memory_allocated() / (1024 * 1024),
            "reserved_mb": torch.cuda.memory_reserved() / (1024 * 1024),
        }
    except Exception:
        return {}


def _append_chunk_stats(stats_path: Path, record: dict) -> None:
    """Append a single chunk-stats record to the JSONL sidecar log.

    One line per chunk; survives Ctrl-C. Use this file to diagnose
    long-run drift — if any metric trends monotonically across chunks,
    we have a state leak.
    """
    try:
        with stats_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError:
        # Observability is best-effort; never fail the synth loop on it.
        pass


def _bundled_grandmom_ref() -> str | None:
    """Return the path to the bundled Grandmom English reference WAV.

    Layout: <repo root or install root>/assets/voices/grandmom_reference.wav
    In the frozen app the file lives under the app's _internal/assets/voices/.
    """
    here = Path(__file__).resolve().parent
    candidates = [
        here.parent / "assets" / "voices" / "grandmom_reference.wav",
        here.parent / "_internal" / "assets" / "voices" / "grandmom_reference.wav",
    ]
    for c in candidates:
        if c.is_file():
            return str(c)
    return None


def _adapter_load_summary(missing_keys, unexpected_keys) -> str:
    """Describe an adapter load by its LoRA weights only.

    ``set_peft_model_state_dict`` reports every weight of the wrapped model
    that the adapter file does not contain, which includes all the base
    model's own weights. Those are not supposed to be in an adapter, so
    counting them made a complete load read like a partial one
    (docs/FINDINGS.md F-012). Only missing ``lora_`` weights mean the
    adapter is incomplete.
    """
    missing_lora = sum(1 for k in missing_keys if "lora_" in k)
    return (f"missing LoRA weights={missing_lora}, "
            f"unexpected={len(unexpected_keys)}")


def _apply_lora_adapter(engine, voice_pack_dir: Path) -> None:
    """Apply a trained LoRA adapter to ``engine.t3.tfmr`` in place.

    Three on-disk layouts are supported:

    1. **peft-native** — ``voice_pack_dir/adapter_config.json`` plus a
       sibling ``adapter_model.safetensors`` (or ``.bin``). Loaded via
       :class:`peft.PeftModel.from_pretrained`, then merged.
    2. **packaged pack with sidecar config** — ``voice_pack_dir/adapter.pt``
       (safetensors bytes renamed, as produced by the voice-pack pipeline)
       alongside ``adapter_config.json``. peft's ``from_pretrained`` won't
       find its expected filenames, so the wrapper is reconstructed using
       ``LoraConfig.from_pretrained(voice_pack_dir)`` for accurate
       hyperparameters, then the state dict is loaded non-strictly.
    3. **packaged pack, legacy** — ``voice_pack_dir/adapter.pt`` only, no
       config. The wrapper falls back to the training defaults (r=32,
       alpha=32, dropout=0.0, target_modules q/k/v/o_proj, bias='none').

    After this call ``engine.t3.tfmr`` is an unwrapped ``nn.Module`` with
    the adapter deltas baked into the base weights, so the forward pass
    costs nothing extra.
    """

    import logging as _logging
    import torch

    log = _logging.getLogger(__name__)
    # Printed, not logged: the runner configures no logging handler, so
    # INFO lines never reached the log and a run with an adapter looked
    # the same as one without (docs/FINDINGS.md F-010).
    def _say(msg, *args):
        print(msg % args if args else msg, flush=True)
    cfg_path = voice_pack_dir / "adapter_config.json"
    pt_path = voice_pack_dir / "adapter.pt"
    peft_st_path = voice_pack_dir / "adapter_model.safetensors"
    peft_bin_path = voice_pack_dir / "adapter_model.bin"
    has_peft_weights = peft_st_path.is_file() or peft_bin_path.is_file()

    if cfg_path.is_file() and has_peft_weights:
        from peft import PeftModel

        _say(
            "[voice-pack] applying peft-native LoRA adapter from %s",
            voice_pack_dir,
        )
        engine.t3.tfmr = PeftModel.from_pretrained(
            engine.t3.tfmr, str(voice_pack_dir)
        )
        engine.t3.tfmr = engine.t3.tfmr.merge_and_unload()
        _say("[voice-pack] adapter merged and unloaded")
        return

    if pt_path.is_file():
        from peft import LoraConfig, get_peft_model
        from peft.utils import set_peft_model_state_dict

        _say(
            "[voice-pack] applying packaged LoRA adapter from %s",
            pt_path,
        )
        # Prefer a sidecar adapter_config.json so we use the exact LoRA
        # hyperparameters the adapter was trained with. Fall back to the
        # current voice_pack_train.py defaults only if the config is missing
        # (older packs predate the config preservation).
        if cfg_path.is_file():
            lora_cfg = LoraConfig.from_pretrained(str(voice_pack_dir))
            _say(
                "[voice-pack] using sidecar adapter_config.json (r=%s, alpha=%s)",
                lora_cfg.r,
                lora_cfg.lora_alpha,
            )
        else:
            lora_cfg = LoraConfig(
                r=32,
                lora_alpha=32,
                lora_dropout=0.0,
                target_modules=["q_proj", "k_proj", "v_proj", "o_proj"],
                bias="none",
            )
            _say("[voice-pack] using hardcoded LoRA defaults (no sidecar config)")
        engine.t3.tfmr = get_peft_model(engine.t3.tfmr, lora_cfg)

        state: dict
        try:
            from safetensors.torch import load_file

            state = load_file(str(pt_path))
        except Exception as exc:
            log.warning(
                "[voice-pack] safetensors load failed (%s); "
                "falling back to torch.load",
                exc,
            )
            # map_location: a pack saved from a CUDA run would otherwise
            # restore onto CUDA even when this run is on the CPU (no GPU, a
            # CPU-only torch, or a GPU this torch build has no kernels for).
            # weights_only: a plain load would run any code its author put in
            # the file, and packs are shared between people.
            state = torch.load(str(pt_path), weights_only=True,
                               map_location="cpu")

        # ``set_peft_model_state_dict`` handles the key-name normalization
        # between the safetensors dump (which omits the ``.default``
        # adapter-name segment) and the live peft wrapper (which expects
        # it), so the plain ``load_state_dict`` fallback won't silently
        # leave the LoRA deltas at their zero initialization.
        incompat = set_peft_model_state_dict(engine.t3.tfmr, state)
        _say(
            "[voice-pack] loaded adapter state (%s)",
            _adapter_load_summary(
                getattr(incompat, "missing_keys", []) or [],
                getattr(incompat, "unexpected_keys", []) or [],
            ),
        )
        engine.t3.tfmr = engine.t3.tfmr.merge_and_unload()
        _say("[voice-pack] adapter merged and unloaded")
        return

    raise FileNotFoundError(
        f"No LoRA adapter found in {voice_pack_dir}. Expected either "
        f"'adapter_config.json' (peft-native layout) or 'adapter.pt' "
        f"(packaged voice-pack layout)."
    )


def _voice_pack_reference(voice_pack_dir: Path) -> str | None:
    """Return the voice-cloning reference clip bundled in a voice pack.

    The pack's own audio is what carries the target speaker's timbre into
    Chatterbox's clone pass (``audio_prompt_path``) — without it the engine
    falls back to the language default (Isoäiti in Finnish), which is why a
    pack used to come out sounding like the default voice. Prefer a curated
    ``reference.wav`` (few-shot packs ship one); fall back to the preview
    ``sample.wav`` (LoRA packs ship only that). Returns ``None`` when the
    pack has neither, so the caller can fall back to the language default.
    """
    ref = voice_pack_dir / "reference.wav"
    if ref.is_file():
        return str(ref)
    sample = voice_pack_dir / "sample.wav"
    if sample.is_file():
        return str(sample)
    return None


def _voice_pack_max_chunk_chars(voice_pack_dir: Path) -> int:
    """Return the pack's ``max_chunk_chars`` from ``meta.yaml``; 0 if none.

    LoRA packs can end a long chunk in garbled sound (docs/FINDINGS.md
    F-007), so a pack may declare the longest chunk it says cleanly. Read
    with a line match instead of a YAML parser: the runner must not grow a
    dependency for one integer, and the packager writes it as a plain
    ``max_chunk_chars: N`` line. A missing file, key, or a bad value means
    no limit.
    """
    import re

    try:
        text = (voice_pack_dir / "meta.yaml").read_text(encoding="utf-8")
    except OSError:
        return 0
    m = re.search(r"^max_chunk_chars:\s*(\d+)\s*$", text, re.MULTILINE)
    return int(m.group(1)) if m else 0


def _apply_pack_chunk_limit(args) -> None:
    """Apply the engine's and the voice pack's chunk limits to ``args``.

    Sets ``args.pack_chunk_limit`` (0 = none), which chunking uses as a hard
    ceiling, and lowers ``args.chunk_chars`` to it. The ceiling matters on
    its own: short leftover sentences are normally folded into a neighbour
    even past ``--chunk-chars``.
    """
    wanted = args.chunk_chars
    args.chunk_chars = max(
        MIN_CHUNK_CHARS_LIMIT, min(MAX_CHUNK_CHARS_LIMIT, wanted))
    if args.chunk_chars != wanted:
        print(f"[setup] --chunk-chars {wanted} is outside "
              f"{MIN_CHUNK_CHARS_LIMIT}-{MAX_CHUNK_CHARS_LIMIT}; "
              f"using {args.chunk_chars}", flush=True)
    args.pack_chunk_limit = 0
    if not getattr(args, "voice_pack", None):
        return
    limit = _voice_pack_max_chunk_chars(Path(args.voice_pack))
    args.pack_chunk_limit = limit
    if limit and args.chunk_chars > limit:
        print(
            f"[voice-pack] pack says at most {limit} characters per chunk; "
            f"using --chunk-chars {limit} instead of {args.chunk_chars}",
            flush=True,
        )
        args.chunk_chars = limit


def _voice_pack_has_adapter(voice_pack_dir: Path) -> bool:
    """True when the pack carries a LoRA adapter :func:`_apply_lora_adapter` can load.

    Few-shot packs ship only a reference clip (no adapter) and must NOT be
    pushed through :func:`_apply_lora_adapter` — it raises when neither layout
    is present. The two loadable layouts are: a packaged ``adapter.pt``, or a
    peft-native ``adapter_config.json`` alongside ``adapter_model.safetensors``
    / ``adapter_model.bin``. A lone ``adapter_config.json`` with no weights is
    not loadable, so it reads as "no adapter".
    """
    if (voice_pack_dir / "adapter.pt").is_file():
        return True
    if (voice_pack_dir / "adapter_config.json").is_file() and (
        (voice_pack_dir / "adapter_model.safetensors").is_file()
        or (voice_pack_dir / "adapter_model.bin").is_file()
    ):
        return True
    return False


def _apply_voice_pack_adapter(engine, voice_pack_dir: Path | None) -> None:
    """Apply the pack's LoRA adapter when it has one; no-op for few-shot packs.

    A few-shot pack carries only a reference clip, so there is nothing to
    apply — and pushing it through :func:`_apply_lora_adapter` would raise
    ``FileNotFoundError``. The speaker's voice still comes through because
    :func:`_load_engine` selects the pack's reference clip for cloning.
    """
    if voice_pack_dir is None:
        return
    if _voice_pack_has_adapter(voice_pack_dir):
        _apply_lora_adapter(engine, voice_pack_dir)
    else:
        print(
            f"[voice-pack] no LoRA adapter in {voice_pack_dir} (few-shot pack); "
            "cloning from the pack's reference clip only",
            flush=True,
        )


def _voice_pack_text_field(voice_pack_dir: Path, name: str) -> str:
    """A one-line text field of the pack's ``meta.yaml``, or ""."""
    try:
        text = (voice_pack_dir / "meta.yaml").read_text(encoding="utf-8")
    except (OSError, ValueError):
        return ""
    m = re.search(rf"^{name}:[ \t]*(.*?)[ \t]*$", text, re.MULTILINE)
    return m.group(1).strip("'\"") if m else ""


def _voice_problem(voice_pack: str | None, ref_audio: str | None,
                   language: str) -> str | None:
    """Why the chosen voice cannot be used, or None.

    Checked before the engine loads. Going on without the pack or the clip
    makes hours of audio in a voice nobody asked for.
    """
    if ref_audio and not Path(ref_audio).is_file():
        return f"reference audio not found: {ref_audio}"
    if not voice_pack:
        return None
    pack = Path(voice_pack)
    if not pack.is_dir():
        return f"voice pack folder not found: {pack}"
    has_adapter = _voice_pack_has_adapter(pack)
    # A folder straight from training has an adapter and no meta.yaml.
    if not has_adapter and not (pack / "meta.yaml").is_file():
        return f"{pack} is not a voice pack: it has no meta.yaml"
    if not has_adapter and _voice_pack_text_field(pack, "tier").endswith("lora"):
        return f"voice pack {pack} is missing its trained voice (adapter.pt)"
    if not has_adapter and not ref_audio and _voice_pack_reference(pack) is None:
        return f"voice pack {pack} has no reference.wav or sample.wav"
    trained = _voice_pack_text_field(pack, "language").lower()[:2]  # "fi-FI", "fin"
    if has_adapter and trained and trained != language:
        # Its weights belong on that language's model. On the other one,
        # whole clauses go missing (docs/FINDINGS.md F-001).
        return (f"voice pack {pack.name} was trained for the language "
                f"'{trained}' and cannot read '{language}'")
    return None


def _voice_pack_clip_warning(
    voice_pack_dir: Path | None,
    pack_ref: str | None,
    *,
    has_override: bool,
) -> str | None:
    """Return a warning when a voice pack yields no clone clip, else None.

    A missing/typo'd ``--voice-pack`` path or a pack with neither
    ``reference.wav`` nor ``sample.wav`` leaves ``pack_ref`` ``None``, so
    synthesis would silently fall back to the language default voice (Isoäiti
    in Finnish) — the exact "wrong voice, no error" failure this path is meant
    to avoid. Surface it instead. No warning when the caller passed an explicit
    ``--ref-audio`` override (the pack clip is intentionally bypassed) or when a
    clip was found.
    """
    if voice_pack_dir is None or has_override or pack_ref is not None:
        return None
    if not voice_pack_dir.exists():
        return (
            f"voice pack directory not found: {voice_pack_dir}; "
            f"using the default voice"
        )
    return (
        f"voice pack {voice_pack_dir} has no reference.wav or sample.wav; "
        f"using the default voice"
    )


@contextlib.contextmanager
def _checkpoints_onto_current_gpu(device: str):
    """Make the library's ``torch.load(map_location=None)`` use the chosen GPU.

    chatterbox's ``from_local`` loads ``ve.pt``, ``s3gen.pt`` and ``conds.pt``
    with ``map_location=None`` on CUDA, and those files were saved from
    ``cuda:0``, so torch restores them onto physical GPU 0 no matter which
    device is current: ~1 GB plus a CUDA context on the old card when the run
    was meant for another one (see _select_gpu). Only active when the chosen
    GPU is not device 0, so single-GPU machines load exactly as before.
    """
    import torch
    if device != "cuda" or torch.cuda.current_device() == 0:
        yield
        return
    target = torch.device("cuda", torch.cuda.current_device())
    original = torch.load

    def load(*args, **kwargs):
        if kwargs.get("map_location") is None and len(args) < 2:
            kwargs["map_location"] = target
        return original(*args, **kwargs)

    torch.load = load
    try:
        yield
    finally:
        torch.load = original


def _skip_chinese_segmenter() -> None:
    """Load the tokenizer without its word splitter for Chinese.

    Every load builds the splitter, which downloads its own model from GitHub
    the first time. Offline that ended the conversion, and a download that was
    cut off broke every later one. Only the language "zh" uses it.
    """
    try:
        from chatterbox.models.tokenizers import tokenizer
        tokenizer.ChineseCangjieConverter._init_segmenter = lambda self: None
    except (ImportError, AttributeError) as exc:
        print(f"[tts] tokenizer not adjusted: {exc}", flush=True)


def _let_pauses_pass() -> None:
    """Make the engine stop after STOP_AFTER_REPEATS equal tokens, not sooner.

    The number is fixed in the library: 2 in chatterbox-tts 0.1.7 and 3 in a
    development version. The engine installer edits the file, but that edit is
    skipped when the file looks different. Every version looks at
    ``generated_tokens``, so that list is only shown when it is long enough.
    """
    try:
        from chatterbox.models.t3.inference.alignment_stream_analyzer import (
            AlignmentStreamAnalyzer,
        )
        original = AlignmentStreamAnalyzer.step
    except (ImportError, AttributeError) as exc:
        print(f"[warn] pauses may cut speech short: {exc}", flush=True)
        return
    if getattr(original, "lets_pauses_pass", False):
        return

    def step(self, logits, next_token=None):
        if next_token is not None:
            token = int(next_token.reshape(-1)[0]
                        if hasattr(next_token, "reshape") else next_token)
            last, count = getattr(self, "_same_token", (None, 0))
            count = count + 1 if token == last else 1
            self._same_token = (token, count)
            self.generated_tokens = (
                [token] * STOP_AFTER_REPEATS
                if count >= STOP_AFTER_REPEATS else [])
        return original(self, logits, next_token=None)

    step.lets_pauses_pass = True
    AlignmentStreamAnalyzer.step = step


def _load_engine(device: str, ref_override: str | None, language: str = "fi",
                 voice_pack_dir: Path | None = None):
    """Load Chatterbox. Returns (engine, ref_wav_path).

    Language routing (see memory/project_english_grandmom.md):
      - ``fi`` — loads the Finnish-NLP T3 finetune on top of the base
        multilingual model. Reference WAV is the Finnish-NLP sample
        (or --ref-audio override). This is Grandmom in Finnish.
      - ``en`` — base multilingual model only (English is trained in).
        Reference WAV is the bundled Grandmom clip so the voice-cloning
        pass carries Grandmom's timbre into native-English synthesis.
    """
    import torch  # noqa: F401  (imported to verify install before next steps)
    from chatterbox.mtl_tts import ChatterboxMultilingualTTS
    from huggingface_hub import hf_hub_download
    from safetensors.torch import load_file

    _skip_chinese_segmenter()
    _let_pauses_pass()
    print(f"[tts] loading ChatterboxMultilingualTTS on {device}...", flush=True)
    t0 = time.time()
    with _checkpoints_onto_current_gpu(device):
        engine = ChatterboxMultilingualTTS.from_pretrained(device=device)
    print(f"[tts] base loaded in {time.time() - t0:.1f}s", flush=True)

    # A voice pack's own clip carries the target speaker's timbre, so use it
    # as the clone reference unless the caller passed an explicit --ref-audio
    # override (which always wins, matching the GUI's manual-ref behaviour).
    pack_ref = (
        _voice_pack_reference(voice_pack_dir)
        if voice_pack_dir is not None and not ref_override
        else None
    )
    pack_warning = _voice_pack_clip_warning(
        voice_pack_dir, pack_ref, has_override=bool(ref_override)
    )
    if pack_warning:
        print(f"[warn] {pack_warning}", flush=True)

    if language == "en":
        # Native English path — base multilingual model + a reference clip
        # for cloning. A voice pack's own clip wins over the bundled Grandmom
        # default so an imported English voice clones the right speaker.
        if ref_override:
            ref_wav_path = ref_override
        elif pack_ref is not None:
            ref_wav_path = pack_ref
        else:
            bundled = _bundled_grandmom_ref()
            if bundled is None:
                raise RuntimeError(
                    "Grandmom English reference WAV not found. "
                    "Expected at assets/voices/grandmom_reference.wav"
                )
            ref_wav_path = bundled
        print(f"[tts] English mode: base model + ref wav: {ref_wav_path}",
              flush=True)
        _apply_voice_pack_adapter(engine, voice_pack_dir)
        return engine, ref_wav_path

    # Finnish path (default) — keep existing finetune loading unchanged.
    if ref_override:
        ref_wav_path = ref_override
    elif pack_ref is not None:
        # An imported voice pack clones from its own clip instead of the
        # Finnish-NLP default (Isoäiti), so the pack actually sounds like its
        # speaker rather than the default voice.
        ref_wav_path = pack_ref
        print(f"[tts] voice-pack reference: {ref_wav_path}", flush=True)
    else:
        print(f"[tts] fetching reference wav from {FINNISH_REPO}...",
              flush=True)
        ref_wav_path = hf_hub_download(
            FINNISH_REPO, FINNISH_REF_WAV, revision=FINNISH_REVISION
        )
    print(f"[tts] ref wav: {ref_wav_path}", flush=True)

    print(f"[tts] fetching Finnish T3 finetune from {FINNISH_REPO}...",
          flush=True)
    fi_ckpt_path = hf_hub_download(
        FINNISH_REPO, FINNISH_T3_FILE, revision=FINNISH_REVISION
    )
    sd = load_file(fi_ckpt_path)
    sd = {k[3:] if k.startswith("t3.") else k: v for k, v in sd.items()}
    missing, unexpected = engine.t3.load_state_dict(sd, strict=False)
    print(
        f"[tts] Finnish T3 loaded (missing={len(missing)}, "
        f"unexpected={len(unexpected)})",
        flush=True,
    )
    _apply_voice_pack_adapter(engine, voice_pack_dir)
    return engine, ref_wav_path


def _make_vad():
    """Return (vad_model, get_speech_timestamps) or (None, None)."""
    try:
        from silero_vad import load_silero_vad, get_speech_timestamps
        return load_silero_vad(), get_speech_timestamps
    except Exception as exc:
        print(f"[warn] silero-vad unavailable ({exc}); using dB fallback",
              flush=True)
        return None, None


def _cached_audio_seconds(cache_path) -> float:
    """Duration (seconds) of a cached chunk WAV, from the header only (fast).

    Returns -1.0 if the file is unreadable / zero-length (treated as a miss).
    """
    try:
        import torchaudio
        info = torchaudio.info(str(cache_path))
        return info.num_frames / float(info.sample_rate or 1)
    except Exception:
        try:
            import wave
            with wave.open(str(cache_path), "rb") as w:
                return w.getnframes() / float(w.getframerate() or 1)
        except Exception:
            return -1.0


def _ratio_badness(audio_s: float, chunk_chars: int) -> float:
    """0.0 if audio-seconds-per-char sits in the healthy band, else the
    distance outside it. Used both to validate a cached chunk and to pick the
    least-bad retry attempt (truncated vs rambling).

    The two edges are treated asymmetrically by chunk length. The RAMBLING
    (upper) edge applies at EVERY size — 12s for a 7-char fragment is
    unambiguous garbage. The TRUNCATION (lower) edge is suppressed below
    MIN_AUDIO_RETRY_CHAR_FLOOR, because a genuine 3-word sentence is
    legitimately brief and its s/char is too noisy to call. (A blanket
    sub-floor exemption was the original bug: it let tiny ramblers — the exact
    fragments this guard targets — ship unchecked.)

    Note the two out-of-band distances are NOT on the same scale, so a
    truncation badness and a rambling badness are only loosely comparable.
    That is acceptable: the retry only compares attempts for the SAME chunk,
    where consecutive rolls almost always fail the same way, and any in-band
    roll (badness 0) wins outright.
    """
    if chunk_chars <= 0:
        return 0.0

    # The rambling ceiling carries a FIXED OVERHEAD as well as a per-character
    # rate. Every utterance costs the model some lead-in and tail regardless of
    # length, so a pure ratio is far too strict on anything short: "Alku."
    # spoken normally takes ~1.5 s, which is 0.30 s/char and three times over
    # the per-char ceiling. Without the overhead every heading, and every short
    # paragraph stranded between two headings, failed the guard, burned all
    # five re-rolls, and shipped with a "STILL rambling" warning.
    #
    # This is NOT the blanket sub-floor exemption that was the original bug.
    # That let a tiny rambler through unchecked; this still catches one — a
    # 7-char fragment rambling for 5 s is judged against a 2.4 s ceiling and
    # fails, exactly as it did before.
    #
    # On a long chunk the overhead is noise (a 300-char chunk moves from a
    # 60.0 s ceiling to 61.0 s), so the behaviour that matters is unchanged.
    max_audio_s = SYNTH_OVERHEAD_S + chunk_chars * MAX_AUDIO_S_PER_CHAR
    if audio_s > max_audio_s:
        # Reported on the per-char scale so the number stays comparable with
        # the truncation edge below and with the logged s_per_char.
        return (audio_s - max_audio_s) / chunk_chars

    r = audio_s / chunk_chars
    if chunk_chars >= MIN_AUDIO_RETRY_CHAR_FLOOR and r < MIN_AUDIO_S_PER_CHAR:
        return MIN_AUDIO_S_PER_CHAR - r       # early-stop truncation
    return 0.0


class _HpWithoutAlignmentCheck:
    """Stand-in for ``t3.hp`` that reports a non-multilingual model.

    ``is_multilingual`` is the one switch both the library loop
    (``T3.inference``) and the fast decoder (``src/chatterbox_fast_decode``)
    read to decide whether to build the alignment analyzer. Every other
    attribute is the real config's.
    """

    is_multilingual = False

    def __init__(self, hp):
        self._hp = hp

    def __getattr__(self, name):
        return getattr(self._hp, name)


@contextlib.contextmanager
def _alignment_check_off(engine):
    """Run one generation without the engine's alignment analyzer."""
    t3 = getattr(engine, "t3", None)
    hp = getattr(t3, "hp", None)
    if hp is None or not getattr(hp, "is_multilingual", False):
        yield
        return
    t3.hp = _HpWithoutAlignmentCheck(hp)
    try:
        yield
    finally:
        t3.hp = hp


def _analyzer_text_tokens(engine, text: str, language: str):
    """How many text positions the alignment analyzer would see, or None.

    Mirrors ``ChatterboxMultilingualTTS.generate``: the same punctuation
    clean-up and tokenizer, plus the start and stop tokens it pads on. None
    when the engine has no analyzer (the English-only model) or the count
    cannot be made, in which case the text is sent as it always was.
    """
    try:
        if not engine.t3.hp.is_multilingual:
            return None
        from chatterbox.mtl_tts import punc_norm

        tokens = engine.tokenizer.text_to_tokens(
            punc_norm(text), language_id=language.lower() if language else None
        )
        return int(tokens.shape[-1]) + 2
    except Exception:  # noqa: BLE001 — a count we cannot make changes nothing
        return None


_SHORT_TEXT_NOTED: set = set()


def _too_short_for_analyzer(engine, text: str, language: str) -> bool:
    """True for text the runner renders with the alignment check off."""
    n = _analyzer_text_tokens(engine, text, language)
    return n is not None and n < ANALYZER_MIN_TEXT_TOKENS


def _own_copy(clip, folder: Path):
    """Copy the voice's recording for this run.

    The library reads it again for every part. A voice pack that is replaced
    in the middle of a book must not change the narrator.
    """
    if not clip:
        return clip
    copy = folder / f".voice{Path(clip).suffix}"
    try:
        shutil.copyfile(clip, copy)
        atexit.register(copy.unlink, missing_ok=True)
        return str(copy)
    except OSError as exc:
        print(f"[tts] using the recording where it is: {exc}", flush=True)
        return clip


def _generate_chunk(engine, text: str, language: str, ref_wav_path,
                    *, alignment_check: bool = True):
    """One generation with the project's fixed sampling settings.

    Decoder state is cleared first so a re-roll cannot inherit whatever
    produced the previous bad take — a re-roll that starts from the same
    state tends to reproduce the same truncation.

    A text too short for the alignment analyzer (ANALYZER_MIN_TEXT_TOKENS),
    or a call with ``alignment_check=False``, is rendered with the analyzer
    off.

    Returns:
        ``(wav, audio_seconds, wall_seconds)``.
    """
    if alignment_check:
        n_tokens = _analyzer_text_tokens(engine, text, language)
        if n_tokens is not None and n_tokens < ANALYZER_MIN_TEXT_TOKENS:
            alignment_check = False
            if text not in _SHORT_TEXT_NOTED:
                _SHORT_TEXT_NOTED.add(text)
                print(
                    f"[info] {text[:40]!r} is {n_tokens} text tokens, too short "
                    f"for the engine's alignment check; rendering it with the "
                    f"check off",
                    flush=True,
                )
    _clear_chatterbox_state(engine)
    t0 = time.time()
    with (contextlib.nullcontext() if alignment_check
          else _alignment_check_off(engine)):
        wav = engine.generate(
            text,
            language_id=language,
            audio_prompt_path=ref_wav_path,
            repetition_penalty=FI_REPETITION_PENALTY,
            temperature=FI_TEMPERATURE,
            exaggeration=FI_EXAGGERATION,
            cfg_weight=FI_CFG_WEIGHT,
        )
    dt = time.time() - t0
    return wav, wav.shape[-1] / engine.sr, dt


class _ChunkFailed(Exception):
    """A chunk could not be synthesized, even after the safe retry."""


def _cuda_unusable() -> bool:
    """True when this process can no longer run anything on the GPU."""
    try:
        import torch

        if not torch.cuda.is_available() or not torch.cuda.is_initialized():
            return False
        from src.chatterbox_fast_decode import cuda_rng_usable

        return not cuda_rng_usable(torch)
    except Exception:  # noqa: BLE001 — cannot tell; let the retry decide
        return False


def _generate_chunk_or_fail(engine, text: str, language: str, ref_wav_path,
                            *, generate=None):
    """``_generate_chunk``, with one retry before a chunk is given up.

    The retry turns the alignment analyzer off, since that is where an
    input-dependent failure inside the engine has been seen, and starts from
    cleared state, which also covers a one-off fault. Raises _ChunkFailed
    when the retry fails too. Errors that end the run regardless (a stop
    request, CUDA left unusable) are re-raised as they are.
    """
    generate = generate or _generate_chunk
    try:
        return generate(engine, text, language, ref_wav_path)
    except Exception as exc:  # noqa: BLE001 — classified below
        if type(exc).__name__ == "FastDecodeBrokeCuda" or _cuda_unusable():
            raise
        print(
            f"[warn] synthesis failed ({type(exc).__name__}: {exc}); retrying "
            f"once with the alignment check off — text: {text[:60]!r}",
            flush=True,
        )
        first = exc
    try:
        return generate(engine, text, language, ref_wav_path,
                        alignment_check=False)
    except Exception as exc:  # noqa: BLE001
        if type(exc).__name__ == "FastDecodeBrokeCuda" or _cuda_unusable():
            raise
        raise _ChunkFailed(f"{type(exc).__name__}: {exc}") from first


def _silence_wav(engine, ms: int):
    """A mono silence tensor in the engine's sample rate."""
    import torch

    return torch.zeros(1, max(1, int(engine.sr * ms / 1000)))


def _take_judge_available() -> bool:
    """True when faster-whisper can be imported (without importing it)."""
    import importlib.util

    try:
        return importlib.util.find_spec("faster_whisper") is not None
    except (ImportError, ValueError):
        return False


# A kept take whose transcript matches its text less than this gets a warning:
# every take of the chunk was missing something.
TAKES_LOW_MATCH = 0.8


def _make_take_judge(model_name: str, device: str, language: str):
    """Return ``judge(wav, sample_rate) -> transcript``, or ``None``.

    ``None`` when faster-whisper is not installed: the shipped engine
    environment does not carry it, and ``--takes`` is a dev option, so the
    run goes on with one take per chunk instead of failing.
    """
    try:
        from faster_whisper import WhisperModel
    except ImportError:
        return None

    compute = "float16" if device == "cuda" else "int8"
    model = WhisperModel(model_name, device=device, compute_type=compute)

    def judge(wav, sample_rate: int) -> str:
        import torchaudio

        x = wav.detach().float().cpu()
        if x.dim() > 1:
            x = x.mean(dim=0)
        if sample_rate != 16000:
            x = torchaudio.functional.resample(x, sample_rate, 16000)
        segments, _ = model.transcribe(x.numpy(), language=language)
        return " ".join(seg.text.strip() for seg in segments)

    return judge


def _best_of_takes(engine, text: str, language: str, ref_wav_path,
                   takes: int, judge, *, generate=None):
    """Render ``text`` ``takes`` times; keep the best transcript match.

    Ties on the match go to the take nearer the healthy duration band, then
    to the earlier take, so a rerun picks the same way.

    Returns:
        ``(wav, audio_seconds, wall_seconds_all_takes, wall_seconds_kept,
        scores, kept_index)``.
    """
    from src.take_scoring import similarity
    from src.tts_normalizer import normalize_text

    generate = generate or _generate_chunk
    rendered = []
    scores: list = [None] * takes  # None: that take failed
    total_dt = 0.0
    failure = None
    for i in range(takes):
        try:
            wav, audio_s, dt = generate(engine, text, language, ref_wav_path)
        except _ChunkFailed as exc:
            # One failed take does not throw away the ones that worked.
            failure = exc
            continue
        total_dt += dt
        # The chunk text is normalized (numbers spelled out) while the
        # recogniser often writes digits; normalize what it heard the same way.
        heard = normalize_text(judge(wav, engine.sr), language)
        score = similarity(text, heard)
        scores[i] = score
        rendered.append((score, -_ratio_badness(audio_s, len(text)), -i,
                         wav, audio_s, dt))
    if not rendered:
        raise failure
    best = max(rendered, key=lambda r: r[:3])
    return best[3], best[4], total_dt, best[5], scores, -best[2]


def _chunk_rates(chunks_dir, chunk_texts, keys, skip_keys=frozenset()):
    """``(chunk_index, chars, audio_seconds)`` of every chunk big enough to
    judge."""
    rates: list[tuple[int, int, float]] = []
    for chi, text in enumerate(chunk_texts):
        if len(text) < MIN_AUDIO_RETRY_CHAR_FLOOR or keys[chi] in skip_keys:
            continue
        secs = _cached_audio_seconds(_chunk_cache_path(chunks_dir, keys[chi]))
        if secs > 0:
            rates.append((chi, len(text), secs))
    return rates


def _read_voice_rates() -> dict:
    try:
        rates = json.loads(VOICE_RATES_FILE.read_text(encoding="utf-8"))
        return {str(k): float(v) for k, v in rates.items()
                if MIN_AUDIO_S_PER_CHAR < float(v) < MAX_AUDIO_S_PER_CHAR}
    except (OSError, ValueError, TypeError, AttributeError):
        return {}


def _voice_rate_name(voice_key: str, language: str) -> str:
    return hashlib.sha256(
        f"{language}\0{voice_key}".encode("utf-8")).hexdigest()[:32]


def _remember_voice_rate(voice_key: str, language: str, book_rates) -> None:
    """Keep the usual rate of this voice for the next short text."""
    import statistics

    if len(book_rates) < MEDIAN_SWEEP_MIN_CHUNKS:
        return
    rates, name = _read_voice_rates(), _voice_rate_name(voice_key, language)
    rates.pop(name, None)  # the newest goes last
    rates[name] = round(statistics.median(book_rates), 5)
    part = VOICE_RATES_FILE.with_name(f"{VOICE_RATES_FILE.name}.{os.getpid()}.tmp")
    try:
        VOICE_RATES_FILE.parent.mkdir(parents=True, exist_ok=True)
        part.write_text(json.dumps(
            dict(list(rates.items())[-VOICE_RATES_KEPT:]), indent=1),
            encoding="utf-8")
        os.replace(part, VOICE_RATES_FILE)
    except OSError:
        with contextlib.suppress(OSError):
            part.unlink(missing_ok=True)


def _known_voice_rate(args, voice_key: str) -> float:
    """The usual rate of this voice in other texts, 0.0 when not known."""
    stored = _read_voice_rates().get(_voice_rate_name(voice_key, args.language))
    if stored:
        return stored
    if getattr(args, "voice_pack", None) or getattr(args, "ref_audio", None):
        return 0.0
    return BUILT_IN_VOICE_RATES.get(args.language, 0.0)


def _reference_rate(book_rates, known: float) -> float:
    """What to compare a short chapter with: the book so far, or the voice."""
    import statistics

    if len(book_rates) >= MEDIAN_SWEEP_MIN_CHUNKS:
        return statistics.median(book_rates)
    return known


def _median_sweep_candidates(
    rates: list[tuple[int, int, float]],
) -> tuple[float, list[tuple[int, int, float]]]:
    """Pick the chunks that are short relative to their own chapter.

    Split out from the sweep itself so the selection rule is testable
    without a GPU, an engine, or any audio.

    Args:
        rates: ``(chunk_index, chars, audio_seconds)`` for every chunk big
            enough to judge.

    Returns:
        ``(median_rate, suspects)``, worst first. ``median_rate`` is 0.0
        and ``suspects`` empty when there is too little to compare
        against — a three-chunk chapter has no meaningful median, and
        guessing one would re-roll perfectly good audio.
    """
    import statistics

    if len(rates) < MEDIAN_SWEEP_MIN_CHUNKS:
        return 0.0, []

    per_char = [(chi, chars, secs, secs / max(1, chars))
                for chi, chars, secs in rates]
    median = statistics.median(r for _, _, _, r in per_char)
    if median <= 0:
        return 0.0, []

    floor = median * MEDIAN_SWEEP_REL_FLOOR
    suspects = sorted(
        [(chi, chars, secs) for chi, chars, secs, r in per_char if r < floor],
        key=lambda t: t[2] / max(1, t[1]),
    )

    cap = max(1, int(len(per_char) * MEDIAN_SWEEP_MAX_FRACTION))
    if len(suspects) > cap:
        print(
            f"[sweep] {len(suspects)}/{len(per_char)} chunks are below "
            f"{MEDIAN_SWEEP_REL_FLOOR:.0%} of the chapter median — that is "
            f"too many to be bad rolls, so the text or the voice is likely "
            f"the cause. Re-rolling only the worst {cap}; the rest ship "
            f"as-is.",
            flush=True,
        )
        suspects = suspects[:cap]

    return median, suspects


def _run_median_sweep(
    engine,
    chunks_dir,
    pos: int,
    chunk_texts: list[str],
    keys: list[str],
    language: str,
    ref_wav_path,
    stats_path=None,
    should_stop=None,
    skip_keys=frozenset(),
    settled=frozenset(),
    on_settled=None,
    reference: float = 0.0,
) -> int:
    """Re-roll chunks that are short relative to their chapter's median.

    Runs once per chapter, after every chunk exists and before assembly.
    The per-chunk band guard has already rejected the gross failures; this
    catches the quieter ones it cannot see, where a chunk is plainly short
    for this text but still above the absolute floor.

    A replacement has to be better on two counts: closer to the median rate
    AND not over the rambling edge. Without the second condition a re-roll
    that babbles for thirty seconds would score as the best attempt, since
    it is certainly not truncated.

    ``skip_keys`` are chunks whose synthesis failed this run and stand in as
    silence: they are not short takes, and another try belongs to the next
    run. ``settled`` are chunks an earlier run already tried to improve; they
    still count toward the median. ``on_settled`` is called with the key of
    every chunk this call is done with, which leaves out one whose re-rolls
    broke down: the next run tries that again. ``reference`` is the rate to compare a
    chapter with that has too few chunks for a median of its own; 0.0 means
    that nothing is known, and then such a chapter is left alone.

    Returns:
        The number of chunks actually replaced.
    """
    rates = _chunk_rates(chunks_dir, chunk_texts, keys, skip_keys)
    if len(rates) < MEDIAN_SWEEP_MIN_CHUNKS and reference > 0:
        median, what = reference, "usual rate"
        suspects = sorted(
            (r for r in rates if r[2] / r[1] < median * MEDIAN_SWEEP_REL_FLOOR),
            key=lambda r: r[2] / r[1])
    else:
        median, suspects = _median_sweep_candidates(rates)
        what = "chapter median"
    suspects = [s for s in suspects if keys[s[0]] not in settled]
    if not suspects:
        return 0

    print(
        f"[sweep] {what} {median:.4f} s/char; "
        f"{len(suspects)} chunk(s) below {MEDIAN_SWEEP_REL_FLOOR:.0%} of it",
        flush=True,
    )

    replaced = 0
    for n_done, (chi, chars, secs) in enumerate(suspects, start=1):
        if should_stop is not None and should_stop():
            print("[sweep] stop requested; leaving the rest as-is", flush=True)
            break

        # The sweep runs AFTER the chunk loop, so the progress bar has already
        # reached its last chunk count and stops moving. On a long chapter this
        # pass can re-generate hundreds of chunks (up to
        # MEDIAN_SWEEP_MAX_RETRIES takes each), which is hours of a screen that
        # looks frozen. One line per candidate is what makes it legible — and
        # it doubles as the stdout activity the bridge's idle watchdog needs.
        print(
            f"[sweep] ch{pos:02d} {n_done}/{len(suspects)} "
            f"checking chunk{chi:04d}",
            flush=True,
        )

        text = chunk_texts[chi]
        best_secs, best_wav, broke = secs, None, False
        for attempt in range(1, MEDIAN_SWEEP_MAX_RETRIES + 1):
            try:
                wav_r, secs_r, _ = _generate_chunk_or_fail(
                    engine, text, language, ref_wav_path
                )
            except _ChunkFailed as exc:
                # The original take exists and is merely short; keep it.
                print(f"[sweep] ch{pos:02d} chunk{chi:04d}: re-roll failed "
                      f"({exc}); keeping the best take so far", flush=True)
                broke = True
                break
            rate_r = secs_r / max(1, chars)
            # Reject a rambler outright, then prefer whichever attempt sits
            # nearest the median.
            if rate_r > MAX_AUDIO_S_PER_CHAR:
                continue
            if abs(rate_r - median) < abs(best_secs / max(1, chars) - median):
                best_secs, best_wav = secs_r, wav_r
            if best_secs / max(1, chars) >= median * MEDIAN_SWEEP_REL_FLOOR:
                break

        if broke and best_wav is None:
            continue
        if best_wav is None:
            print(
                f"[sweep] ch{pos:02d} chunk{chi:04d}: no better take in "
                f"{MEDIAN_SWEEP_MAX_RETRIES} tries "
                f"({secs / max(1, chars):.4f} s/char); keeping the original",
                flush=True,
            )
            if on_settled is not None:
                on_settled(keys[chi])
            continue

        cache_path = _chunk_cache_path(chunks_dir, keys[chi])
        _save_chunk_wav(cache_path, best_wav, engine.sr)
        if on_settled is not None and not broke:
            on_settled(keys[chi])
        replaced += 1
        print(
            f"[sweep] ch{pos:02d} chunk{chi:04d}: {secs:.2f}s -> "
            f"{best_secs:.2f}s ({secs / max(1, chars):.4f} -> "
            f"{best_secs / max(1, chars):.4f} s/char)",
            flush=True,
        )
        if stats_path is not None:
            _append_chunk_stats(stats_path, {
                "ts": time.time(),
                "pass": "median_sweep",
                "chapter_pos": pos,
                "chapter_chi": chi,
                "input_chars": chars,
                "audio_s": round(best_secs, 3),
                "s_per_char": round(best_secs / max(1, chars), 4),
                "replaced_audio_s": round(secs, 3),
                "chapter_median_s_per_char": round(median, 4),
            })

    return replaced


def _cached_chunk_healthy(cache_path, chunk_chars: int) -> bool:
    """True if a cached chunk WAV's audio length is in the healthy band.

    The cache key is the chunk INDEX, and a chunk was historically reused
    whenever the file merely existed — never checking that it actually
    contains the right amount of speech. But Chatterbox leaves bad stubs at
    BOTH extremes: early-stop truncations (0.9s for a 64-char chunk → a silent
    gap) and ramble/repeat blow-ups (12s for a 7-char fragment → garbage).
    Reusing either ships the defect. So a cached chunk outside the band
    (:func:`_ratio_badness` > 0) is treated as a cache MISS and re-synthesized.
    The truncation edge is suppressed for sub-floor chunks inside
    ``_ratio_badness`` (a brief sentence is legitimately short), but the
    rambling edge still applies at every size — so a tiny cached rambler is
    NOT silently kept.
    """
    secs = _cached_audio_seconds(cache_path)
    if secs <= 0:
        return False
    return _ratio_badness(secs, chunk_chars) == 0.0


# Closing wrappers that can legitimately sit AFTER pause punctuation (quotes,
# brackets) and should be looked through when testing how a chunk ends.
_TRAILING_WRAP = "\"'»”’)]}"


def _ends_on_pause_punct(chunk_text: str) -> bool:
    """True when a chunk ends on punctuation that warrants an inter-chunk pause.

    A bare-word ending was force-split inside a phrase and must rejoin the next
    chunk tightly; a sentence/clause-punctuation ending is a real boundary where
    a pause is natural. Thin wrapper over :func:`_seam_kind` so the two
    punctuation sets stay single-sourced and can't drift apart.
    """
    return _seam_kind(chunk_text) != "mid"


# Sentence terminators vs. clause boundaries. A full stop earns a longer pause
# than a comma; both earn a pause; a bare word earns none (mid-phrase rejoin).
_SENTENCE_END_PUNCT = ".!?…"
_CLAUSE_PUNCT = ",:;—–"


def _seam_kind(chunk_text: str) -> str:
    """Classify the pause that follows a chunk by its final punctuation.

    Returns ``"sentence"`` (``. ! ? …``), ``"clause"`` (``, : ; — –``), or
    ``"mid"`` (a bare word — the chunk was force-split inside a phrase and must
    rejoin tightly). The three map to progressively shorter inter-chunk pauses
    so a comma at a chunk seam does not get the same ~half-second gap as a full
    stop. A closing quote/bracket after the punctuation is looked through.
    """
    stripped = chunk_text.rstrip().rstrip(_TRAILING_WRAP).rstrip()
    if not stripped:
        return "mid"
    last = stripped[-1]
    if last in _SENTENCE_END_PUNCT:
        return "sentence"
    if last in _CLAUSE_PUNCT:
        return "clause"
    return "mid"


def _seam_gap_ms(
    chunk_text: str, *, is_heading: bool = False, next_is_heading: bool = False
) -> int:
    """Inter-chunk gap (ms) to add after ``chunk_text``.

    Whether a chunk IS a heading is decided by the chunker, which saw the
    blank lines, and passed in here. It cannot be recovered from the text:
    once `terminate_paragraphs` has given every paragraph-final line a full
    stop, a heading reads exactly like any other short capitalised sentence.

    ``next_is_heading`` widens the seam BEFORE a title too. A pause only after
    it would let the preceding paragraph run straight into the heading, so the
    section break would still be inaudible on the way in.
    """
    if is_heading or next_is_heading:
        return HEADING_SEAM_GAP_MS
    return {
        "sentence": SENTENCE_SEAM_GAP_MS,
        "clause": CLAUSE_SEAM_GAP_MS,
        "mid": 0,
    }[_seam_kind(chunk_text)]


def _document_kind(path: Path) -> str:
    """Human label for a source document, derived from its file extension.

    The non-EPUB parse branch runs every input through PyMuPDF, which opens
    PDF, DOCX, TXT and friends transparently — so a hardcoded "PDF" label
    misreports a ``.docx`` (or any other) source in the log. Return the
    uppercased extension (``"PDF"``, ``"DOCX"``, ``"TXT"``), or ``"document"``
    when the file has no extension, so the log never claims the wrong type.
    """
    return path.suffix.lstrip(".").upper() or "document"


def _cap_internal_silences(seg, max_ms, threshold_db=MID_JOIN_SILENCE_DB):
    """Cap any silence *inside* ``seg`` that is longer than ``max_ms`` down to it.

    The Finnish model sometimes renders very long pauses (1–1.5s measured) at a
    period or comma that falls in the middle of a chunk. VAD trimming only
    touches the chunk edges, so those internal over-pauses survive into the book
    as weird mid-sentence gaps. Detect every silence longer than ``max_ms`` and
    shorten it to ``max_ms``, leaving the speech untouched.
    """
    from pydub.silence import detect_silence
    spans = detect_silence(
        seg, min_silence_len=max_ms + 1, silence_thresh=threshold_db,
        seek_step=SILENCE_SCAN_STEP_MS,
    )
    if not spans:
        return seg
    out = seg[:0]
    prev = 0
    for start, end in spans:
        out += seg[prev:start] + seg[start:start + max_ms]
        prev = end
    out += seg[prev:]
    return out


def _cap_trailing_silence(seg, keep_ms, threshold_db=MID_JOIN_SILENCE_DB):
    """Trim trailing silence (quieter than ``threshold_db``) down to ``keep_ms``.

    Uses *windowed* silence detection, not a sample-exact reverse scan: a faint
    breath or click in the dead air after the last word stops a sample-exact
    scan early and leaves hundreds of ms of near-silence behind (measured: a
    477ms trailing gap survived, then stacked with the seam gap into a ~0.9s
    pause). The kept ``keep_ms`` preserves the soft tail of the last word.
    """
    from pydub.silence import detect_silence
    spans = detect_silence(
        seg, min_silence_len=keep_ms + 1, silence_thresh=threshold_db,
        seek_step=SILENCE_SCAN_STEP_MS,
    )
    if spans and spans[-1][1] >= len(seg) - 1:
        return seg[: spans[-1][0] + keep_ms]
    return seg


def _cap_leading_silence(seg, keep_ms, threshold_db=MID_JOIN_SILENCE_DB):
    """Trim leading silence down to ``keep_ms`` (windowed; see _cap_trailing_silence)."""
    from pydub.silence import detect_silence
    spans = detect_silence(
        seg, min_silence_len=keep_ms + 1, silence_thresh=threshold_db,
        seek_step=SILENCE_SCAN_STEP_MS,
    )
    if spans and spans[0][0] <= SILENCE_SCAN_STEP_MS:
        return seg[spans[0][1] - keep_ms:]
    return seg


def _assemble_chunks(seg_iter, chunk_texts, *, index_offset=0, total=None,
                     headings=None):
    """Concatenate VAD-trimmed chunk segments with tiered inter-chunk pauses.

    ``index_offset`` and ``total`` let a caller assemble a SLICE of a chapter
    while still deciding seams by the chunk's position in the whole chapter.
    That distinction is the whole point: chunk 0 keeps its full leading silence
    because it opens the chapter, and the last chunk keeps its trailing silence
    because it closes one. Judged per slice instead, every slice boundary would
    gain an opening pause and lose a closing one. Defaults reproduce the
    whole-chapter behaviour exactly.

    ``seg_iter`` yields each chunk's already-VAD-trimmed ``AudioSegment`` in
    order; ``chunk_texts`` is the parallel list of chunk strings used to size
    the pause after each chunk. For every chunk this caps internal over-pauses
    (``_cap_internal_silences``), then tightens the two SEAM edges — the
    chapter-open lead-in and chapter-close tail are deliberately left intact —
    and finally inserts a gap sized by the left chunk's final punctuation
    (``_seam_gap_ms``: sentence > clause > mid-word). Returns the combined
    ``AudioSegment`` (before ``_postprocess``).

    Accumulates raw PCM frames into one growing buffer and builds the segment
    once at the end. The obvious ``combined += seg`` per chunk is O(n²) in total
    audio length — pydub copies the whole growing buffer on every concat, which
    on a ~10 h book (~2700 chunks) is minutes of pure assembly overhead; frame
    accumulation does the same job in O(n) (seconds). Still streams one segment
    at a time, so a long book never holds every chunk's ``AudioSegment`` in
    memory at once. This is the single source of the assembly pause logic — drive
    it from a test to pin the seam-gap behaviour.

    All chunks in a run share the engine's output frame format; the first chunk
    fixes the canonical ``(frame_rate, sample_width, channels)`` and every later
    piece (chunk or gap) is synced to it before its frames are appended — making
    the output byte-identical to the old per-chunk concat for uniform-format
    input.
    """
    from pydub import AudioSegment
    n = len(chunk_texts) if total is None else total
    # Hoisted: the per-chunk loop below runs thousands of times on a real
    # book and nothing in it mutates this.
    heads = headings or frozenset()
    data = bytearray()
    rate = width = channels = None
    for local_i, seg in enumerate(seg_iter):
        chi = index_offset + local_i  # position in the CHAPTER, not the slice
        seg = _cap_internal_silences(seg, MAX_INTERNAL_SILENCE_MS)
        if chi > 0:  # not the chapter opening — tighten the seam lead-in
            seg = _cap_leading_silence(seg, MID_JOIN_HEAD_KEEP_MS)
        if chi < n - 1:  # not the chapter close — tighten the seam tail
            seg = _cap_trailing_silence(seg, MID_JOIN_TAIL_KEEP_MS)
        if rate is None:  # first chunk fixes the canonical frame format
            rate, width, channels = seg.frame_rate, seg.sample_width, seg.channels
        # set_* are no-ops when already canonical (the common case); they only
        # do work if a chunk's format somehow differs, mirroring pydub's _sync.
        seg = seg.set_channels(channels).set_frame_rate(rate).set_sample_width(width)
        data += seg.raw_data
        if chi < n - 1:
            gap_ms = _seam_gap_ms(
                chunk_texts[chi],
                is_heading=chi in heads,
                next_is_heading=(chi + 1) in heads,
            )
            if gap_ms:
                gap = (AudioSegment.silent(duration=gap_ms)
                       .set_channels(channels)
                       .set_frame_rate(rate)
                       .set_sample_width(width))
                data += gap.raw_data
    if rate is None:  # no chunks yielded at all
        return AudioSegment.empty()
    return AudioSegment(
        bytes(data), frame_rate=rate, sample_width=width, channels=channels,
    )


def _iter_trimmed_chunks(chunks_dir, keys, n, vad_model, get_speech_timestamps,
                         start=0):
    """Yield cached chunk wavs ``start``..``n``-1, VAD-trimmed, one at a time.

    Chunks are written by ``ta.save`` of a float32 tensor, so on disk they are
    32-bit float WAV (``audio_format=0x0003``, 96 000 B/s at 24 kHz) and pydub
    decodes them at ``sample_width=4``. Narrowing to 16-bit here fixes two
    separate things:

    * ``_vad_trim`` scales samples by ``/ 32768.0``, which is only correct for
      16-bit input. At width 4 the peak sample is 2 147 483 648, so Silero VAD
      was being handed values up to 65 536 instead of 1.0 and the trim was a
      silent no-op.
    * Everything downstream — the assembly buffer, its ``bytes()`` copy, and
      pydub's pure-Python low-pass filter — holds half as much.

    Nothing is lost: the output is a 128 kbps MP3, far below what 16 bits at
    24 kHz resolves. ``_assemble_chunks`` takes its canonical format from the
    first chunk, so setting it here carries through every later chunk and gap.
    """
    from pydub import AudioSegment
    for chi in range(start, n):
        cache_path = _chunk_cache_path(chunks_dir, keys[chi])
        seg = AudioSegment.from_file(str(cache_path)).set_sample_width(2)
        yield _vad_trim(seg, vad_model, get_speech_timestamps)


def _vad_trim(seg, vad_model, get_speech_timestamps):
    """Silero-VAD loose-Finnish tail/head trim. seg: pydub AudioSegment.

    The no-model fallback is pure pydub, so torch is imported only on the path
    that actually needs it. That path exists for exactly the case where the VAD
    model could not be loaded, which is a poor moment to require torch.
    """
    from pydub.silence import detect_leading_silence
    if vad_model is None:
        lead = detect_leading_silence(
            seg, silence_threshold=VAD_FALLBACK_HEAD_DB,
        )
        trail = detect_leading_silence(
            seg.reverse(), silence_threshold=VAD_FALLBACK_TRAIL_DB,
        )
        start = max(0, lead - VAD_FALLBACK_HEAD_KEEP_MS)
        end = len(seg) - max(0, trail - VAD_FALLBACK_TRAIL_KEEP_MS)
        return seg[start:end] if end > start else seg

    import torch
    import torchaudio

    samples = torch.tensor(seg.get_array_of_samples(),
                           dtype=torch.float32) / 32768.0
    if seg.channels > 1:
        samples = samples.view(-1, seg.channels).mean(dim=1)
    wav16 = torchaudio.functional.resample(samples, seg.frame_rate, 16000)
    ts = get_speech_timestamps(
        wav16, vad_model, sampling_rate=16000,
        threshold=VAD_SPEECH_THRESHOLD,
        min_silence_duration_ms=VAD_MIN_SILENCE_MS,
    )
    if not ts:
        return seg
    first_start_ms = max(0, int(ts[0]["start"] * 1000 / 16000) - VAD_HEAD_PAD_MS)
    last_end_ms = min(
        len(seg),
        int(ts[-1]["end"] * 1000 / 16000) + VAD_TAIL_PAD_MS,
    )
    if last_end_ms <= first_start_ms:
        return seg
    return seg[first_start_ms:last_end_ms]


# Chunks per output MP3. A chapter longer than this is written as several
# numbered parts.
#
# Assembly holds the part's whole PCM in a bytearray, copies it into an
# AudioSegment, then runs pydub's pure-Python low-pass filter over it, which
# itself holds several copies. At 16-bit 24 kHz mono that is ~48 KB per second
# of audio per copy, so the peak is roughly six times the part's audio length
# in bytes. A book that parses as ONE chapter (no detectable structure — the
# common case for a plain PDF) made that the whole book: a tester's 2229-chunk
# chapter is ~8 hours of audio, which is gigabytes of peak RAM at the very last
# step, after 14 hours of synthesis had already succeeded.
#
# 400 chunks is ~1.4 h of audio, so a part peaks around 1 GB and fits anywhere.
# Splitting also means a crash costs one part rather than the book, and the
# user has playable audio long before the run ends.
CHUNKS_PER_PART = 400


def _chapter_part_ranges(n_chunks: int, per_part: int = CHUNKS_PER_PART):
    """Split ``n_chunks`` into (start, end) halves-open ranges.

    A chapter that fits in one part yields exactly one range, so the common
    case is unchanged and keeps its original single filename.
    """
    if n_chunks <= 0:
        return []
    if n_chunks <= per_part:
        return [(0, n_chunks)]
    return [
        (start, min(start + per_part, n_chunks))
        for start in range(0, n_chunks, per_part)
    ]


def _part_path(chapter_mp3: Path, part_idx: int, n_parts: int) -> Path:
    """Filename for one part. A single-part chapter keeps its original name."""
    if n_parts <= 1:
        return chapter_mp3
    return chapter_mp3.with_name(
        f"{chapter_mp3.stem}_part{part_idx + 1:02d}{chapter_mp3.suffix}"
    )


def _move_into_place(part: Path, target: Path) -> Path:
    """Give a finished file its name; returns the name it got.

    Windows refuses to replace a file that a player has open. A short retry
    covers a virus scanner, writing into the open file covers most players,
    and otherwise the file is kept under the next free name: an MP3 that took
    hours to make must not be lost to a name.
    """
    for attempt in range(5):
        try:
            os.replace(part, target)
            return target
        except PermissionError:
            time.sleep(0.1 * (attempt + 1))
    try:
        shutil.copyfile(part, target)
    except OSError:
        number = 2
        while (free := target.with_name(
                f"{target.stem}_{number}{target.suffix}")).exists():
            number += 1
        os.replace(part, free)
        print(f"[warn] {target.name} is open in another program; the new one "
              f"is {free.name}", flush=True)
        return free
    try:
        part.unlink()
    except OSError:
        pass
    return target


def _assemble_chapter_parts(
    chunks_dir, keys, chunks, chapter_mp3,
    vad_model, get_speech_timestamps, should_stop=None, headings=None,
):
    """Assemble a chapter into one or more MP3s.

    Returns ``[(path, duration_ms), ...]``. The caller prints the canonical
    ``[chapter n/m] wrote <file> (Xs)`` line for each, which is the shape the
    GUI's line parser turns into a chapter-written event.

    Each part is encoded and flushed to disk before the next is started, so
    peak memory is set by the part size rather than the chapter, and a failure
    partway through leaves every earlier part playable.

    Seam decisions are made from each chunk's position in the CHAPTER, not in
    its part, so the audio at a part boundary is the same as it would be in a
    single-file assembly. What does differ is loudness normalization, which is
    applied per part exactly as it is already applied per chapter in any
    multi-chapter book.
    """
    ranges = _chapter_part_ranges(len(chunks))
    written = []
    for part_idx, (start, end) in enumerate(ranges):
        if should_stop is not None and should_stop():
            raise _StopRequested()
        out_path = _part_path(chapter_mp3, part_idx, len(ranges))
        if len(ranges) > 1:
            print(
                f"[assemble] part {part_idx + 1}/{len(ranges)} "
                f"(chunks {start}-{end - 1})",
                flush=True,
            )
        combined = _assemble_chunks(
            _iter_trimmed_chunks(
                chunks_dir, keys, end, vad_model, get_speech_timestamps,
                start=start,
            ),
            chunks,
            index_offset=start,
            total=len(chunks),
            headings=headings,
        )
        combined = _postprocess(combined)
        # Under another name until complete: a failed encode must not destroy
        # the good file of an earlier run.
        part_path = out_path.with_name(out_path.name + ".part")
        combined.export(str(part_path), format="mp3", bitrate="128k")
        out_path = _move_into_place(part_path, out_path)
        written.append((out_path, len(combined)))
        # Drop the reference before building the next part, so two parts'
        # buffers never coexist.
        del combined
    return written


def _concat_to_full(paths, out_path, gap_after_ms):
    """Join finished MP3s into ``00_full.mp3`` without holding the book in RAM.

    ``gap_after_ms[i]`` is the silence to insert after ``paths[i]`` — a real
    chapter break gets ``INTER_CHAPTER_SILENCE_MS``, and a boundary between two
    PARTS of the same chapter gets nothing, because that is one continuous
    piece of narration that only happens to be stored as several files.

    Returns the total duration in milliseconds and the path of the file, which
    is not ``out_path`` when that is open in another program.

    Streams via ffmpeg's concat demuxer. The previous implementation built one
    AudioSegment with ``full += ...`` and then ran ``_postprocess`` over it,
    which is the whole book in memory several times over at the very last step
    of the run. That was dormant while a structureless book produced a single
    chapter file; splitting long chapters into parts woke it up, on exactly the
    books least able to survive it.

    Dropping ``_postprocess`` here is also a correctness fix: every input was
    already low-passed and gain-normalized before it was written, so the old
    code applied both a second time to the concatenation.
    """
    import subprocess as sp
    import tempfile

    from pydub import AudioSegment

    from src.ffmpeg_path import get_ffmpeg_exe, setup_ffmpeg_path
    from src.tts_audio import _concat_escape

    present = [(p, gap_after_ms[i]) for i, p in enumerate(paths) if p.exists()]
    for p in paths:
        if not p.exists():
            print(f"[full] skipping missing {p.name}", flush=True)
    if not present:
        raise RuntimeError("no chapter files to concatenate")

    setup_ffmpeg_path()
    ffmpeg_exe = get_ffmpeg_exe()
    if not ffmpeg_exe:
        raise FileNotFoundError("ffmpeg not found; cannot build the full book")

    staging = Path(tempfile.mkdtemp(prefix="abm_full_"))
    part_path = out_path.with_name(out_path.name + ".part")
    try:
        # One silence file, referenced as many times as needed, so a long book
        # does not write N copies of the same gap to disk.
        gap_path = staging / "gap.mp3"
        if any(ms for _p, ms in present[:-1]):
            AudioSegment.silent(
                duration=INTER_CHAPTER_SILENCE_MS
            ).export(str(gap_path), format="mp3", bitrate="128k")

        listing = staging / "concat.txt"
        lines = []
        for i, (p, gap_ms) in enumerate(present):
            lines.append(f"file '{_concat_escape(p)}'")
            if gap_ms and i < len(present) - 1:
                lines.append(f"file '{_concat_escape(gap_path)}'")
        listing.write_text("\n".join(lines) + "\n", encoding="utf-8")

        # Re-encode rather than -c copy: the inputs came from separate encoder
        # invocations and a stream copy can leave gaps or a broken duration.
        result = sp.run(
            [
                ffmpeg_exe, "-y", "-f", "concat", "-safe", "0",
                "-i", str(listing),
                "-c:a", "libmp3lame", "-b:a", "128k",
                "-f", "mp3", str(part_path),
            ],
            capture_output=True, encoding="utf-8", errors="replace",
        )
        if result.returncode != 0:
            tail = (result.stderr or "").strip().splitlines()[-3:]
            raise RuntimeError(
                f"ffmpeg concat failed ({result.returncode}): {' | '.join(tail)}"
            )
        out_path = _move_into_place(part_path, out_path)
        # Read the duration back from the header rather than decoding the file.
        return int(_cached_audio_seconds(out_path) * 1000), out_path
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def _postprocess(seg):
    """7 kHz low-pass + loudness normalize to TARGET_DBFS."""
    seg = seg.low_pass_filter(LOWPASS_HZ)
    delta = TARGET_DBFS - seg.dBFS
    if seg.dBFS != float("-inf"):
        seg = seg.apply_gain(delta)
    return seg


def _fingerprint_path(path_str: str, *, old_style: bool = False) -> str:
    """Identify a file or directory by its CONTENTS, not just its name.

    A voice pack is normally re-trained IN PLACE, writing back to the same
    directory. Hashing only the path would leave the key byte-identical, every
    chunk would hit, and the whole book would ship in the previous voice — the
    exact failure the key exists to prevent, arriving through the door marked
    "same voice".

    The key is a hash of the contents, for a clip and for a pack, so the same
    voice stays the same when it is moved or imported again. Hashing a pack
    takes about a second, once per conversion. *old_style* gives the key that
    versions up to 3.24 made, from sizes and dates.
    """
    if not path_str:
        return ""
    target = Path(path_str)
    if not target.exists():
        return f"{path_str}|missing"
    if not old_style:
        whole = hashlib.sha256()
        for child in ([target] if target.is_file() else sorted(
                c for c in target.rglob("*") if c.is_file())):
            one = hashlib.sha256()
            with child.open("rb") as fh:
                while block := fh.read(1 << 20):
                    one.update(block)
            if child == target:
                return one.hexdigest()
            whole.update(f"{child.relative_to(target).as_posix()}\0"
                         f"{one.hexdigest()}\n".encode("utf-8"))
        return whole.hexdigest()
    if target.is_file():
        stat = target.stat()
        return f"{path_str}|{stat.st_size}|{int(stat.st_mtime)}"
    parts = []
    for child in sorted(target.rglob("*")):
        if child.is_file():
            stat = child.stat()
            parts.append(f"{child.name}|{stat.st_size}|{int(stat.st_mtime)}")
    return f"{path_str}|" + "|".join(parts)


def _voice_key(args, *, old_style: bool = False) -> str:
    """Identity of everything that shapes a chunk's audio besides its text.

    Part of the cache key, so none of these can change under a cache that then
    hands back audio made with the old ones. The GUI guards voice changes too,
    but the runner must be correct when driven straight from the CLI — and the
    GUI cannot guard the ones below that are not user-visible at all.

    Included, and why each:

    * The voice pack and reference clip, BY CONTENT. Re-training a pack in
      place keeps its path identical; see _fingerprint_path.
    * The sampling constants. Retune them and a resumed book is half old
      renders and half new ones, spliced into one chapter with an audible
      change of pace and nothing in the log.
    * The chatterbox package version, as a stand-in for the model revision.
      Not the model weights' hash, which would be better, but it means an
      engine upgrade that moves the finetune cannot silently reuse the
      previous engine's audio. Deliberately NOT the app version: that would
      invalidate every cache on every release, including releases that do not
      touch synthesis at all.
    """
    try:
        from importlib.metadata import version as _pkg_version

        engine_rev = _pkg_version("chatterbox-tts")
    except Exception:
        engine_rev = ""

    return "|".join([
        _fingerprint_path(str(getattr(args, "voice_pack", "") or ""),
                          old_style=old_style),
        _fingerprint_path(str(getattr(args, "ref_audio", "") or ""),
                          old_style=old_style),
        f"t={FI_TEMPERATURE}",
        f"e={FI_EXAGGERATION}",
        f"c={FI_CFG_WEIGHT}",
        f"engine={engine_rev}",
        # A --takes run keeps transcript-checked audio. Its own key keeps a
        # one-take cache from being reused as if it had been checked, and
        # leaves existing one-take caches valid.
        *([f"takes={args.takes}"] if getattr(args, "takes", 1) > 1 else []),
    ])


def _old_style_keys(args, plan) -> dict[str, str]:
    """The key versions up to 3.24 gave each chunk of the plan, by new key.

    Empty without a clip or a pack: then the two are the same."""
    if not (args.ref_audio or args.voice_pack):
        return {}
    voice, counter = _voice_key(args, old_style=True), {}
    old_keys: dict[str, str] = {}
    for _pos, _ch, chunks, _headings, keys in plan:
        old = _chunk_keys(chunks, args.language, voice, seen=counter)
        old_keys.update(zip(keys, old))
    return old_keys


def _rename_old_style_chunks(old_keys: dict[str, str], chunks_dir: Path) -> None:
    """Give chunks cached by versions up to 3.24 the names they have now."""
    for key, old_key in old_keys.items():
        source = _chunk_cache_path(chunks_dir, old_key)
        target = _chunk_cache_path(chunks_dir, key)
        if source.exists() and not target.exists():
            try:
                os.replace(source, target)
            except OSError:
                pass


def _chunk_cache_key(
    text: str, language: str, voice_key: str, occurrence: int = 0
) -> str:
    """Content address for one synthesized chunk.

    The cache used to be keyed by chunk INDEX. That made it worthless the
    moment chunking changed: every index moved, so either the whole cache was
    discarded (hours of GPU time) or — worse, before the plan fingerprint
    landed — old audio was silently reused for different words.

    Keying on the text itself makes the cache index-independent. Inserting a
    heading at the top of a chapter shifts every chunk's position and re-uses
    every chunk's audio, because the audio only depends on what is said, in
    which language, in which voice. All three are in the key.
    """

    blob = json.dumps(
        [text, language, voice_key, occurrence], ensure_ascii=False
    )
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:32]


CHUNK_ORDER_FILE = "chunk_order.json"


def _write_chunk_order(path: Path, plan, chunks_dir: Path) -> None:
    """Note which audio file holds which text, in reading order.

    For the checks that listen to a finished narration. The file names are
    hashes of the text, the voice and the settings, so nothing outside a run
    can work out which one belongs to a sentence.
    """
    rows = [
        {"chapter": pos, "file": _chunk_cache_path(chunks_dir, key).name,
         "text": text}
        for pos, _ch, chunks, _heads, keys in plan
        for text, key in zip(chunks, keys)
    ]
    try:
        path.write_text(json.dumps(rows, ensure_ascii=False, indent=1),
                        encoding="utf-8")
    except OSError as exc:
        print(f"[warn] could not write {path.name}: {exc}", flush=True)


def _chunk_cache_path(chunks_dir: Path, key: str) -> Path:
    return chunks_dir / f"chunk_{key}.wav"


def _chunk_keys(chunks: list, language: str, voice_key: str, seen=None) -> list:
    """Cache keys for one chapter, in order.

    Repeated text gets an occurrence number so two identical sentences keep
    two independent cache entries. Without it they would collapse onto one
    file: the sweep re-rolling one instance would silently change the other,
    and a book with a repeated refrain would play the byte-identical take
    every time instead of two separate renders.

    The counter is per repeated TEXT, not a position, so it does not
    reintroduce the index-dependence this scheme exists to remove: inserting a
    heading above a repeated line leaves both occurrences exactly where they
    were in the count.
    """
    # `seen` is threaded across the WHOLE BOOK by the caller. Kept per
    # chapter it collided across chapters: a repeated epigraph in chapters 1
    # and 7 both got occurrence 0, so both mapped to one file. Chapter 7's
    # median sweep could then re-roll it and overwrite the audio chapter 1
    # assembles from, changing chapter 1 without chapter 1 being touched.
    # A fresh run also under-counted, because chapter 7 saw the file chapter 1
    # had just written, took the cache-hit branch, and never incremented the
    # progress total — so the bar could never reach 100%.
    if seen is None:
        seen = {}
    keys = []
    for text in chunks:
        occurrence = seen.get(text, 0)
        seen[text] = occurrence + 1
        keys.append(_chunk_cache_key(text, language, voice_key, occurrence))
    return keys


# NOTE on a known limitation of the occurrence counter. If a chapter contains
# the same sentence twice and the author edits only the FIRST, the survivor
# becomes the sole instance of its text and is renumbered from occurrence 1 to
# occurrence 0. Its words did not change, but its key did, so it is
# re-synthesized once and its old file is swept as an orphan. This is not
# position dependence -- inserting or removing unrelated chunks never moves
# it -- but it is a dependence on the OTHER occurrences of the same text.
#
# Left as-is deliberately: the alternative is matching duplicates to existing
# files by content at load time, which is real bookkeeping for a case that
# costs one chunk when it happens.


def _discard_orphaned_chunks(chunks_dir: Path, live_keys) -> int:
    """Delete cached chunks that no chunk in the current plan refers to.

    Content addressing means a superseded chunk is never overwritten, only
    abandoned: edit three typos and three WAVs are orphaned, change the
    normalizer and effectively the entire previous cache is. The old
    plan-fingerprint wipe at least reclaimed that space; without a sweep here
    the directory grows without bound across edits.

    Runs only after a whole document has been converted. Any earlier, and
    starting the same document with another voice, by mistake or to compare,
    would throw away hours of finished work in the first one.
    """
    live = {f"chunk_{key}.wav" for key in live_keys}
    removed = 0
    for path in sorted(chunks_dir.glob("chunk_*.wav")):
        if path.name not in live:
            try:
                path.unlink()
                removed += 1
            except OSError:
                pass
    return removed


def _save_chunk_wav(path: Path, wav, sr: int) -> None:
    """Write a chunk's audio to the cache as a new file.

    A cached chunk may be a hard link into an earlier run's folder (see
    _adopt_chunks_from_other_runs). Saving over it in place would write
    through the link and change that folder too, so the audio is written to a
    file of its own that then takes the name. That also means a run killed
    mid-write leaves the old chunk or none, never half of one.
    """
    import torchaudio as ta

    tmp = Path(path).with_suffix(".tmp.wav")  # swept as an orphan if left behind
    ta.save(str(tmp), wav, sr)
    for attempt in range(5):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            # On Windows a scanner or indexer can hold a new file for a moment.
            if attempt == 4:
                raise
            time.sleep(0.1 * (attempt + 1))


# The folder where versions up to 3.24 put every book, whatever the user had
# chosen under Save to, and the Save to folders used lately, with "|" between
# them. The user may pick another drive because the first one is full. An
# environment variable, because an older copy of this script refuses a new flag.
EARLIER_OUTPUT_ENV = "ABM_EARLIER_OUTPUT_DIR"


def _folders_with_chunks(out_root: Path) -> list[Path]:
    """Other books' work folders, newest first."""
    parents = [out_root.parent]
    for earlier in os.environ.get(EARLIER_OUTPUT_ENV, "").split("|"):
        if earlier.strip() and Path(earlier.strip()) not in parents:
            parents.append(Path(earlier.strip()))
    found: list[tuple[float, Path]] = []
    for parent in parents:
        try:
            for d in parent.iterdir():
                if d != out_root and (d / ".chunks").is_dir():
                    found.append(((d / ".chunks").stat().st_mtime, d))
        except OSError:
            continue
    return [d for _when, d in sorted(found, key=lambda f: f[0], reverse=True)]


def _adopt_chunks_from_other_runs(out_root: Path, chunks_dir: Path, live_keys,
                                  old_keys: dict[str, str] | None = None,
                                  ) -> tuple[int, int]:
    """Bring in finished chunks that lie in another work folder.

    The folder is named after the document, for a Word file or a book with
    scanned pages also after its text, and versions up to 3.24 used a random
    name for some. So an update that reads a document better, or one corrected
    word, gives the document a new, empty folder while hours of finished audio
    lie in the old one. Cache keys depend only on text, language and voice, so
    a chunk with a key this plan needs is the right audio wherever it lies.

    *old_keys* are the names versions up to 3.24 gave the same chunks. Nothing
    in the other folders is moved or deleted: a chunk is hard-linked (no extra
    disk space), or copied where links are not possible. Returns ``(chunks
    adopted, folders they came from)``.
    """
    old_keys = old_keys or {}
    missing = {k for k in live_keys
               if not _chunk_cache_path(chunks_dir, k).exists()}
    adopted, donors = 0, 0
    for folder in _folders_with_chunks(out_root) if missing else []:
        # That run's stand-in silence for chunks it gave up on is not audio
        # for them.
        records = _read_skipped_keys(folder / SKIPPED_CHUNKS_FILE)
        if records is None:
            continue  # cannot tell its silence from speech: take nothing
        stand_ins = {e["key"] for e in records}
        try:
            names = {entry.name for entry in os.scandir(folder / ".chunks")}
        except OSError:
            continue
        took = 0
        for key in sorted(missing):
            name = next((k for k in (key, old_keys.get(key)) if k
                         and k not in stand_ins
                         and _chunk_cache_path(chunks_dir, k).name in names), None)
            if name is None:
                continue
            src = _chunk_cache_path(folder / ".chunks", name)
            dst = _chunk_cache_path(chunks_dir, key)
            try:
                os.link(src, dst)
            except OSError:
                # Another drive. Under its real name only when complete.
                copy = dst.with_suffix(".tmp.wav")
                try:
                    shutil.copy2(src, copy)
                    os.replace(copy, dst)
                except OSError:
                    copy.unlink(missing_ok=True)
                    continue
            missing.discard(key)
            took += 1
        if took:
            adopted += took
            donors += 1
        if not missing:
            break
    return adopted, donors


SOURCE_FILE = ".source.json"


def _source_id(source) -> str:
    """What tells two documents apart. Text that the app extracted lies in a
    new temporary folder on every run, under a name with a hash of the text."""
    path = Path(str(source))
    if re.search(r"_[0-9a-f]{12,16}$", path.stem):
        return path.name
    return os.path.normcase(str(path))


def _note_source(out_root: Path, chunks_dir: Path, source: Path) -> bool:
    """Record which document uses this folder; True if another one does too.

    Two books named 01.txt share a folder. The chunks that one of them does
    not need are then the other one's work, not leftovers.
    """
    path = out_root / SOURCE_FILE
    this = _source_id(source)
    try:
        known = json.loads(path.read_text(encoding="utf-8"))
        known = {str(k) for k in known} if isinstance(known, list) else {"?"}
    except FileNotFoundError:
        known = set()
        if any(chunks_dir.glob("chunk_*.wav")):  # an earlier version's
            known = {_source_id(
                _read_progress(out_root / ".progress.json").get("source") or "?")}
    except (OSError, ValueError):
        known = {"?"}
    if this not in known or not path.exists():
        try:
            path.write_text(json.dumps(sorted(known | {this}),
                                       ensure_ascii=False), encoding="utf-8")
        except OSError as exc:
            print(f"[warn] could not write {path.name}: {exc}", flush=True)
    return bool(known - {this})


def _read_progress(path: Path) -> dict:
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return state if isinstance(state, dict) else {}


def _files_of_earlier_runs(progress_path: Path, source: Path) -> set[str]:
    """The MP3s that earlier conversions of this same document wrote.

    An update can number or name the chapters differently, and the folder then
    holds two sets that nobody can tell apart. Only names from the record, only
    plain names inside the folder, and nothing when the record is of another
    document.
    """
    state = _read_progress(progress_path)
    if _source_id(state.get("source")) != _source_id(source):
        return set()
    names: list = list(state.get("earlier_files") or [])
    for chapter in state.get("completed_chapters") or []:
        if isinstance(chapter, dict):
            names += chapter.get("parts") or [chapter.get("mp3")]
    return {n for n in names if isinstance(n, str) and n == Path(n).name
            and re.fullmatch(r"\d{2,}_.*\.mp3", n)}


def _not_written_now(out_root: Path, earlier: set[str], written: list[str],
                     ) -> set[str]:
    """The *earlier* names that are no file of this run.

    "01_ALKU.mp3" and "01_Alku.mp3" are one file on Windows and macOS.
    """
    names = {os.path.normcase(p) for p in written}
    files = set()
    for p in written:
        with contextlib.suppress(OSError):
            stat = (out_root / p).stat()
            files.add((stat.st_dev, stat.st_ino))
    left = set()
    for p in earlier:
        with contextlib.suppress(OSError):
            stat = (out_root / p).stat()
            if (os.path.normcase(p) not in names
                    and (stat.st_dev, stat.st_ino) not in files):
                left.add(p)
    return left


def _remove_files_of_earlier_runs(out_root: Path, names: set[str]) -> int:
    removed = 0
    for name in names:
        try:
            (out_root / name).unlink()
            removed += 1
        except OSError:
            pass
    return removed


def _discard_legacy_index_cache(chunks_dir: Path) -> int:
    """Delete chunks named by the old index scheme. Returns how many.

    A cache written by an older build cannot be matched to the new keys: its
    filenames record a position, not a content, and the plan that produced
    those positions was never stored. It is a one-time loss on upgrade, and
    the reason the scheme changed is so it is the LAST one.
    """
    removed = 0
    failed = 0
    for path in sorted(chunks_dir.glob("ch[0-9]*_chunk[0-9]*.wav")):
        try:
            path.unlink()
            removed += 1
        except OSError:
            # Locked by a media player, or read-only. Counting it as removed
            # would print the same "discarded N" line on every future run.
            failed += 1
    if failed:
        print(
            f"[setup] could not delete {failed} old chunk file(s); they are "
            f"harmless but will keep taking up space",
            flush=True,
        )
    return removed


SKIPPED_CHUNKS_FILE = ".skipped_chunks.json"


# Chunks whose best take is outside the usual length for its text, one cache
# key per line. They had all their tries; without the record, every Continue
# made them again and could swap in a worse take.
ACCEPTED_CHUNKS_FILE = ".accepted_chunks.txt"


def _read_accepted(path: Path) -> set[str]:
    try:
        return set(path.read_text(encoding="utf-8").split())
    except (OSError, ValueError):
        return set()


def _write_accepted(path: Path, keys: set[str]) -> None:
    """Replace the list. A key whose audio is gone, or is being made again,
    must leave the file too, or the next run takes the new take as checked."""
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.write_text("".join(f"{key}\n" for key in sorted(keys)),
                       encoding="utf-8")
        os.replace(tmp, path)
    except OSError as exc:
        print(f"[warn] could not write {path.name}: {exc}", flush=True)


def _record_accepted(path: Path, keys: list[str]) -> None:
    try:
        with path.open("a", encoding="utf-8") as fh:
            fh.writelines(f"{key}\n" for key in keys)
    except OSError as exc:
        print(f"[warn] could not write {path.name}: {exc}", flush=True)


def _record_skipped_chunks(path: Path, skipped) -> bool:
    """Remember which cached chunks are stand-in silence, not speech.

    Written to a side file and moved into place, so a crash mid-write never
    leaves a half record. Returns False if it could not be written.
    """
    tmp = path.with_name(path.name + ".tmp")
    error = None
    for attempt in range(5):
        try:
            tmp.write_text(json.dumps(
                [{"chapter": c_pos, "chunk": c_num, "text": text, "key": key}
                 for c_pos, c_num, text, key in skipped],
                ensure_ascii=False, indent=1,
            ), encoding="utf-8")
            os.replace(tmp, path)
            return True
        except OSError as exc:
            # On Windows a scanner or indexer can hold the file for a moment.
            error = exc
            time.sleep(0.1 * (attempt + 1))
    print(f"[warn] could not record skipped chunks in {path}: {error}",
          flush=True)
    return False


def _read_skipped_keys(path: Path):
    """The records in a .skipped_chunks.json: [] if there is no such file,
    None if there is one that cannot be read (then which chunks are
    stand-in silence is unknown)."""
    if not path.exists():
        return []
    try:
        entries = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(entries, list):
        return None
    return [e for e in entries if isinstance(e, dict)
            and isinstance(e.get("key"), str)]


def _forget_skipped_chunks(path: Path, chunks_dir: Path) -> tuple[int, list]:
    """Delete the silence a previous run cached for its failed chunks.

    Without this a resumed run would find those files, judge a short one
    healthy, and keep the silence for good. Returns ``(removed, kept)``:
    *kept* are the records whose silence could not be deleted (a locked
    file); they stay recorded, so the silence is never taken for speech.
    """
    entries = _read_skipped_keys(path)
    if entries is None:
        print(f"[warn] {path.name} cannot be read; chunks an earlier run "
              f"left as silence may be kept as silence", flush=True)
        return 0, []
    if not entries:
        return 0, []
    removed, kept = 0, []
    for entry in entries:
        try:
            _chunk_cache_path(chunks_dir, entry["key"]).unlink()
            removed += 1
        except FileNotFoundError:
            pass
        except OSError:
            kept.append((entry.get("chapter", 0), entry.get("chunk", 0),
                         entry.get("text", ""), entry["key"]))
    if kept:
        _record_skipped_chunks(path, kept)
    else:
        try:
            path.unlink()
        except OSError:
            pass
    return removed, kept


def _write_progress(progress_path: Path, state: dict) -> None:
    """Save the run summary. Nothing reads it back, so a failure (a full disk,
    an antivirus holding the file) is a warning and never ends the run."""
    tmp = progress_path.with_suffix(".json.tmp")
    try:
        tmp.write_text(json.dumps(state, indent=2, ensure_ascii=False),
                       encoding="utf-8")
        tmp.replace(progress_path)
    except OSError as exc:
        print(f"[warn] could not write {progress_path.name}: {exc}", flush=True)


class _StopRequested(Exception):
    pass


def _base_revision_pinned(mtl_source: str) -> bool:
    """False when the chatterbox library still has the unpatched
    ``revision="main"`` for the base-model download (install pin step skipped).

    A venv that imports fine but is unpinned re-downloads the floating ``main``
    weights at synthesis — huge, the wrong revision, and silent. The smoke test
    checks this so an unpinned venv fails verification instead of passing
    false-green.
    """
    return 'revision="main"' not in mtl_source


def _selftest() -> int:
    """Verify the venv loads the full synthesis stack via THIS script.

    Runs the same imports real synthesis needs — through the same file, the
    same sys.path setup, the same venv — so the installer's smoke test cannot
    pass while a real Convert fails (the false-green class). On failure the
    full chained traceback is printed: transformers' _LazyModule masks the real
    cause behind a generic "Could not import module 'X'" message, and the
    chain's "direct cause" block is the diagnostic.
    """
    try:
        import torch
        if torch.version.cuda:
            # A torch build without kernels for this GPU must fail here, with
            # the reason, rather than mid-conversion. The kernel launch below
            # alone would catch it, but only as "no kernel image".
            _gpus, chosen = _select_gpu(torch)
            mismatch = [] if chosen is not None else _gpu_arch_mismatch(torch)
            if mismatch:
                for line in mismatch:
                    print(f"[error] {line}", flush=True)
                return 2
            # Run a real kernel: a broken CUDA wheel fails here, not at first
            # synthesis. A plain copy to the GPU launches no kernel and would
            # pass. A CPU build (no GPU any build supports) has nothing to run.
            torch.ones(8, device="cuda").mul(2).sum().item()
        import torchaudio  # noqa: F401
        from chatterbox.mtl_tts import ChatterboxMultilingualTTS  # noqa: F401
        import silero_vad  # noqa: F401
        import pydub  # noqa: F401
        import huggingface_hub  # noqa: F401
        import safetensors  # noqa: F401
        import peft  # noqa: F401
        import accelerate  # noqa: F401
    except Exception as exc:  # noqa: BLE001 — any failure = engine unusable
        import traceback
        print(f"[error] {exc}", flush=True)
        print("[error] --- full selftest traceback (real cause below) ---",
              flush=True)
        traceback.print_exc(file=sys.stdout)
        sys.stdout.flush()
        return 2
    rc = _verify_base_revision_pin()
    if rc:
        return rc
    print("OK", flush=True)
    return 0


def _verify_base_revision_pin() -> int:
    """Return 2 if the chatterbox base-model revision is provably unpinned.

    Reads the *imported* ``chatterbox.mtl_tts`` source (so it follows whatever
    the venv actually loads) and fails only on a positive ``revision="main"``
    sighting. Best-effort: any inability to import/read the library is a
    ``[warn]`` and returns 0, so the smoke test never fails-closed on an
    otherwise-working install it just couldn't verify.
    """
    try:
        import chatterbox.mtl_tts as _mtl
        if not _base_revision_pinned(
            Path(_mtl.__file__).read_text(encoding="utf-8")
        ):
            print(
                '[error] Chatterbox base model revision is not pinned '
                '(revision="main" still present) — the install patch step did '
                "not run; synthesis would re-download the wrong model.",
                flush=True,
            )
            return 2
    except Exception as exc:  # noqa: BLE001 — verification is best-effort
        print(f"[warn] could not verify base-model revision pin: {exc}",
              flush=True)
    return 0


def _flow_py_for_active_install() -> "Path | None":
    """Locate ``chatterbox/models/s3gen/flow.py`` for the ACTIVE install.

    Resolve via the package's real import location first
    (``importlib.util.find_spec``), which is the ONLY path that works for an
    EDITABLE/dev install (a ``.pth`` that points at a source tree). The previous
    purelib-only lookup silently no-op'd on an editable install, so a dev box's
    ``flow.py`` stayed unclamped and kept hitting the very CUDA device-side
    assert this guard exists to prevent. Fall back to the purelib site-packages
    layout (the pip-installed end-user venv) for robustness. Never imports
    chatterbox — ``find_spec`` only locates it, so this stays safe to call
    before the first chatterbox import.
    """
    candidates: list[Path] = []
    try:
        import importlib.util

        spec = importlib.util.find_spec("chatterbox")
    except (ImportError, ValueError):
        spec = None
    if spec is not None:
        locs = list(getattr(spec, "submodule_search_locations", None) or [])
        if not locs and spec.origin:
            locs = [str(Path(spec.origin).parent)]
        candidates += [
            Path(loc) / "models" / "s3gen" / "flow.py" for loc in locs
        ]
    try:
        import sysconfig

        purelib = sysconfig.get_paths().get("purelib")
        if purelib:
            candidates.append(
                Path(purelib) / "chatterbox" / "models" / "s3gen" / "flow.py"
            )
    except Exception:  # noqa: BLE001 — resolution is best-effort
        pass
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def _ensure_flow_token_clamp() -> None:
    """Self-heal: clamp out-of-range s3gen flow tokens on disk before import.

    ``chatterbox/models/s3gen/flow.py::inference()`` detects out-of-range speech
    tokens but then feeds them into an ``nn.Embedding`` lookup unclamped — an
    index >= vocab_size is an out-of-bounds read -> CUDA device-side assert ->
    the whole multi-hour synthesis run dies mid-book.

    The installer applies this clamp at install/repair, but an app auto-update
    ships a new runner WITHOUT touching the separate engine venv, so an existing
    install would stay vulnerable until a manual Repair. Patch the venv source
    here, BEFORE the first chatterbox import in this process, so the fix lands on
    the next synthesis with no Repair. Idempotent; every miss is a silent no-op
    (best-effort — never let the self-heal itself break a run).
    """
    try:
        flow = _flow_py_for_active_install()
        if flow is None:
            return
        original = flow.read_text(encoding="utf-8")
        old = "token = self.input_embedding(token.long()) * mask"
        new = (
            "token = self.input_embedding("
            "token.clamp(0, self.vocab_size - 1).long()) * mask"
        )
        if new in original or original.count(old) != 1:
            return  # already clamped, or upstream shape changed — leave it
        # Atomic replace: a crash mid-write must never leave a half-written
        # flow.py — an unimportable module here would break ALL future
        # synthesis, not just this run. Write a sibling temp on the same
        # filesystem, then os.replace() it into place (atomic on Win + POSIX).
        tmp = flow.with_name(flow.name + ".clamp-tmp")
        tmp.write_text(original.replace(old, new), encoding="utf-8")
        os.replace(tmp, flow)
        print(
            "[runner] applied s3gen flow token clamp (out-of-range crash-guard)",
            flush=True,
        )
    except Exception as exc:  # noqa: BLE001 — self-heal is strictly best-effort
        print(f"[warn] could not apply flow token clamp: {exc}", flush=True)


def _wait_for_gpu_turn(poll_s: float = 5.0, notice_every_s: float = 30.0,
                      sleep=None, clock=None):
    """Take the one-heavy-ML-process lock, waiting while another job holds it.

    Two Chatterbox processes on one 12 GB card swap-thrash and can freeze the
    machine, and nothing stopped a second runner (another GUI window, a CLI
    run, a word-bank build) from starting next to the first
    (docs/FINDINGS.md F-011). A conversion waits its turn instead of failing,
    printing a line every ``notice_every_s`` so the GUI never looks hung.

    Fails open: if the lock module is missing (an older install) or the lock
    file cannot be opened at all, the run continues without the lock rather
    than blocking a user's conversion. Returns the held lock (keep a
    reference; the kernel releases it when the process exits) or ``None``.
    """
    import time as _time

    sleep = sleep or _time.sleep
    clock = clock or _time.monotonic
    try:
        from src.process_lock import LockHeld, single_ml_subprocess_lock
    except ImportError:
        return None

    started = clock()
    last_notice = None
    while True:
        try:
            return single_ml_subprocess_lock().acquire()
        except LockHeld as exc:
            if exc.owner_pid is None or exc.owner_pid <= 0:
                print("[setup] could not check for other GPU jobs; "
                      "continuing without waiting", flush=True)
                return None
            now = clock()
            if last_notice is None or now - last_notice >= notice_every_s:
                waited = int(now - started)
                print(f"[setup] waiting for another GPU job (PID "
                      f"{exc.owner_pid}) to finish before loading the engine"
                      f" ({waited} s so far)...", flush=True)
                last_notice = now
            sleep(poll_s)


_GPU_TURN = None


def _release_gpu_turn() -> None:
    """Release the lock taken by :func:`_wait_for_gpu_turn`, if any."""
    global _GPU_TURN
    lock, _GPU_TURN = _GPU_TURN, None
    if lock is not None:
        lock.release()


def main() -> int:
    """Run the conversion, then hand the GPU lock back.

    The kernel would release the lock when the process exits anyway, but
    ``main`` is also called in-process (tests, other scripts), and there the
    lock must not outlive the run.
    """
    try:
        return _run()
    finally:
        _release_gpu_turn()


def _run() -> int:
    args = parse_args()

    # Always identify which copy of this script is executing — a frozen
    # install's update path replaces this file on disk, and the stamp makes a
    # stale copy visible in every user log.
    print(f"[runner] build {RUNNER_BUILD} @ {Path(__file__).resolve()}",
          flush=True)

    if args.selftest:
        return _selftest()

    _apply_pack_chunk_limit(args)

    # --dry-run path must not import torch/chatterbox.
    if args.dry_run:
        return _dry_run(args)

    problem = _voice_problem(args.voice_pack, args.ref_audio, args.language)
    if problem:
        print(f"[error] {problem}", flush=True)
        return 2

    # Lazy torch/chatterbox imports with a friendly, actionable error.
    #
    # A drifted venv (e.g. a transformers newer than chatterbox-tts==0.1.7
    # targets) fails right here, but NOT always as a plain ImportError: the
    # transformers _LazyModule wrapper re-raises the real failure as a generic
    # exception, which is the source of the cryptic "Could not import module
    # 'LlamaModel'. Are this object's requirements defined correctly?" message.
    # Catch broadly — any failure of these three core imports means the engine
    # is unusable — and point the user at the one-click (re)install, which now
    # repairs a version-drifted venv because the installer pins are exact.
    # Self-heal the s3gen flow token clamp BEFORE importing chatterbox, so an
    # out-of-range T3 token degrades one frame instead of CUDA-asserting the run.
    _ensure_flow_token_clamp()

    # Importing torch + chatterbox is slow (seconds) and silent; emit a marker
    # so the GUI can show "Loading engine…" instead of a frozen-looking bar.
    print("[setup] starting engine (loading the TTS runtime)...", flush=True)
    try:
        import torch  # noqa: F401
        import torchaudio  # noqa: F401
        import chatterbox  # noqa: F401
    except Exception as exc:  # noqa: BLE001 — any failure = engine cannot load
        import traceback
        print(f"[error] {exc}", flush=True)
        # str(exc) is usually the MASKED message: transformers' _LazyModule
        # re-raises the real ModuleNotFoundError/RuntimeError as the generic
        # "Could not import module 'LlamaModel'" via `from e`, so the true cause
        # lives in the chained traceback ("direct cause" block). Dump the full
        # chain to stdout (stderr is merged into it) so the actual failure is
        # visible in the log instead of only the masked one-liner.
        print("[error] --- full import traceback (real cause below) ---",
              flush=True)
        traceback.print_exc(file=sys.stdout)
        sys.stdout.flush()
        print(SETUP_INSTRUCTIONS, flush=True)
        return 2

    from pydub import AudioSegment

    if not args.pdf and not args.text_file and not args.epub and not args.docx:
        print("[error] one of --pdf, --epub, --docx, or --text-file is required",
              flush=True)
        return 2

    # "source_path" is the unified reference written into progress.json,
    # regardless of input mode. Keeps downstream code simple.
    if args.text_file:
        # Plain text input — create a single-chapter book structure.
        text_path = Path(args.text_file).expanduser().resolve()
        if not text_path.is_file():
            print(f"[error] text file not found: {text_path}", flush=True)
            return 2
        from types import SimpleNamespace
        from src.tts_chunking import read_text_file
        content = read_text_file(text_path)
        chapter = SimpleNamespace(
            index=0, title="Text", content=content,
            page_start=0, page_end=0,
        )
        book = SimpleNamespace(
            chapters=[chapter],
            metadata=SimpleNamespace(title=text_path.stem),
        )
        input_stem = text_path.stem
        source_path = text_path
        print(f"[setup] text file: {text_path.name} ({len(content)} chars)", flush=True)
    elif args.epub:
        try:
            from src.epub_parser import parse_epub
        except ImportError as exc:
            # The app extracts an EPUB's text itself; only --epub by hand
            # needs the libraries here.
            print(f"[error] reading an EPUB here needs ebooklib and "
                  f"beautifulsoup4 in this Python environment ({exc})",
                  flush=True)
            return 2
        epub_path = Path(args.epub).expanduser().resolve()
        if not epub_path.is_file():
            print(f"[error] EPUB not found: {epub_path}", flush=True)
            return 2
        book = parse_epub(str(epub_path))
        input_stem = epub_path.stem
        source_path = epub_path
        print(f"[setup] parsing EPUB: {epub_path.name}", flush=True)
    elif args.docx:
        from src.docx_parser import parse_docx
        docx_path = Path(args.docx).expanduser().resolve()
        if not docx_path.is_file():
            print(f"[error] DOCX not found: {docx_path}", flush=True)
            return 2
        book = parse_docx(str(docx_path))
        input_stem = docx_path.stem
        source_path = docx_path
        print(f"[setup] parsing DOCX: {docx_path.name}", flush=True)
    else:
        from src.pdf_parser import parse_pdf
        pdf_path = Path(args.pdf).expanduser().resolve()
        if not pdf_path.is_file():
            print(f"[error] {_document_kind(pdf_path)} not found: {pdf_path}", flush=True)
            return 2
        book = parse_pdf(str(pdf_path))
        if book.unread_pages:
            from src.pdf_parser import unread_pages_note
            print(unread_pages_note(book.unread_pages), flush=True)
        input_stem = pdf_path.stem
        source_path = pdf_path
        print(f"[setup] parsing {_document_kind(pdf_path)}: {pdf_path.name}", flush=True)

    out_root = _work_folder(Path(args.out).expanduser().resolve(), input_stem)
    chunks_dir = out_root / ".chunks"
    progress_path = out_root / ".progress.json"
    # Per-chunk observability log — one JSON object per line. Never
    # cleared by --no-resume, so long-run drift across restarts is still
    # visible. See _append_chunk_stats.
    chunk_stats_path = out_root / ".chunk_stats.jsonl"

    out_root.mkdir(parents=True, exist_ok=True)
    chunks_dir.mkdir(parents=True, exist_ok=True)

    print(f"[setup] out={out_root}", flush=True)
    only = None
    if args.chapters:
        only = {int(x) for x in args.chapters.split(",") if x.strip()}
    if args.text_file:
        # Text-file input: skip prose heuristics — the user explicitly
        # wants this text synthesized regardless of length.
        selected = list(enumerate(book.chapters, start=1))
    else:
        selected = _select_chapters(book, only)
    if not selected:
        print("[error] nothing to read aloud in this document",
              flush=True)
        return 1
    print(f"[setup] {len(selected)} chapters selected", flush=True)

    # Pre-compute chunks for each selected chapter (deterministic, cheap).
    plan = []  # [(pos, chapter, chunks, heading_indices, cache_keys)]
    total_chunks = 0
    # The number of takes is part of the cache key, so settle it before any
    # key is made: without a recogniser the run is a plain one-take run.
    if args.takes > 1 and not _take_judge_available():
        print(f"[warn] --takes {args.takes} needs faster-whisper, which is "
              f"not installed here; making one take per chunk", flush=True)
        args.takes = 1

    # The voice is fixed for the whole run; derive it once. The occurrence
    # counter spans the whole book so two chapters cannot share a key.
    voice_key = _voice_key(args)
    key_counter: dict = {}
    for pos, ch in selected:
        chunks, heading_indices = _prepare_chapter_chunks(
            ch, args.chunk_chars, args.chunks_per_chapter,
            language=args.language,
            hard_max=getattr(args, "pack_chunk_limit", 0),
        )
        if not chunks:
            continue
        plan.append((
            pos, ch, chunks, heading_indices,
            _chunk_keys(chunks, args.language, voice_key, seen=key_counter),
        ))
        total_chunks += len(chunks)
    print(f"[setup] total chunks to synthesize: {total_chunks}", flush=True)
    if not plan:
        print("[error] nothing to read aloud in this document", flush=True)
        return 1

    # One heavy ML process per machine. Taken before the Ctrl-C handler is
    # installed so a Ctrl-C while waiting simply ends the run, and before
    # anything in the output folder changes: the run we wait for may be using
    # the same folder.
    global _GPU_TURN
    _GPU_TURN = _wait_for_gpu_turn()

    if not args.resume:
        print(f"[setup] --no-resume: wiping {chunks_dir}", flush=True)
        for p in (*chunks_dir.glob("*"), out_root / ACCEPTED_CHUNKS_FILE):
            try:
                p.unlink()
            except OSError:
                pass

    whole_document = only is None and not args.chunks_per_chapter
    foreign = _note_source(out_root, chunks_dir, source_path)
    earlier_files = _files_of_earlier_runs(progress_path, source_path)
    _write_chunk_order(out_root / CHUNK_ORDER_FILE, plan, chunks_dir)

    # Chunks that failed last time were cached as silence so that run could
    # finish. Drop those files so this run tries them again. Before adoption,
    # so a chunk adopted below is never deleted again here.
    skipped_path = out_root / SKIPPED_CHUNKS_FILE
    retried, still_silent = _forget_skipped_chunks(skipped_path, chunks_dir)
    if retried:
        print(f"[setup] {retried} chunk(s) that failed last time will be "
              f"tried again", flush=True)
    # After that: the record of a failed chunk has its old name.
    old_keys = _old_style_keys(args, plan)
    _rename_old_style_chunks(old_keys, chunks_dir)

    # Only chunks that are still here count as accepted. Before adoption too,
    # since that may bring in another take.
    accepted_path = out_root / ACCEPTED_CHUNKS_FILE
    settled: set[str] = set()
    if args.resume:
        listed = _read_accepted(accepted_path)
        settled = {k for k in listed if _chunk_cache_path(chunks_dir, k).exists()}
        if settled != listed:
            _write_accepted(accepted_path, settled)

    # Not with --no-resume: that asks for every chunk to be made again.
    adopted, donors = (_adopt_chunks_from_other_runs(
        out_root, chunks_dir, {k for _p, _c, _t, _h, ks in plan for k in ks},
        old_keys,
    ) if args.resume else (0, 0))
    if adopted:
        print(
            f"[setup] reused {adopted} finished chunk(s) from {donors} earlier "
            f"run folder(s)",
            flush=True,
        )
    legacy = _discard_legacy_index_cache(chunks_dir)
    if legacy:
        print(
            f"[setup] discarded {legacy} chunk(s) cached under the old"
            f" index-based names; they will be re-synthesized once and"
            f" then reused across future changes",
            flush=True,
        )

    device = _resolve_device(args.device)
    print(f"[setup] device={device}", flush=True)

    # Ctrl-C handling: finish the current chunk, then exit cleanly.
    stop_flag = {"stop": False}

    def _on_sigint(signum, frame):
        if stop_flag["stop"]:
            print("[signal] second Ctrl-C; exiting immediately", flush=True)
            sys.exit(130)
        stop_flag["stop"] = True
        print("[signal] Ctrl-C received; finishing current chunk then "
              "saving progress...", flush=True)

    signal.signal(signal.SIGINT, _on_sigint)

    voice_pack_dir = Path(args.voice_pack) if args.voice_pack else None
    # The model load is the longest silent stretch (tens of seconds; minutes on
    # the very first run while weights download). Mark it so the GUI keeps a
    # "Loading engine…" status + animated bar instead of looking hung.
    print(
        "[setup] loading TTS engine (first run downloads models — this can "
        "take a few minutes)...",
        flush=True,
    )
    engine, ref_wav_path = _load_engine(device, args.ref_audio,
                                         language=args.language,
                                         voice_pack_dir=voice_pack_dir)
    ref_wav_path = _own_copy(ref_wav_path, out_root)
    if device == "cuda":
        # The library's token loop is bound by Python, not the GPU; this
        # replays each token as one CUDA graph instead. It falls back to the
        # library's loop on its own if anything about it fails.
        try:
            from src.chatterbox_fast_decode import install as install_fast_decode
        except ImportError as exc:  # a stale or partial bundle
            print(f"[warn] fast decode unavailable ({exc}); using the standard "
                  f"decoder", flush=True)
        else:
            install_fast_decode(engine, log=lambda line: print(line, flush=True))
    takes, judge = 1, None
    if args.takes > 1:
        try:
            judge = _make_take_judge(args.takes_whisper_model, device,
                                     args.language)
        except Exception as exc:  # noqa: BLE001 - download, CUDA libs, ...
            judge, reason = None, exc
        else:
            reason = "faster-whisper did not import"
        if judge is None:
            # The cache keys already say these chunks are checked; a silent
            # fallback would store unchecked takes under them.
            print(f"[error] --takes {args.takes}: could not load the "
                  f"{args.takes_whisper_model} recogniser ({reason}). Run "
                  f"without --takes, or fix the recogniser install.",
                  flush=True)
            return 2
        takes = args.takes
        print(f"[setup] {takes} takes per chunk, judged by transcript "
              f"({args.takes_whisper_model}); duration retries and Pass R "
              f"are off for this run", flush=True)
    vad_model, get_speech_timestamps = _make_vad()

    def _reusable(cache_path: Path, key: str, text: str) -> bool:
        """Can this chunk's cached audio be used as it is?"""
        if not cache_path.exists():
            return False
        # A --takes chunk was chosen by its transcript; its length is not a
        # reason to throw it away and render every take again. The same goes
        # for the best of several tries that an earlier run settled for.
        if takes > 1 or key in settled:
            return _cached_audio_seconds(cache_path) > 0
        return _cached_chunk_healthy(cache_path, len(text))

    wall_start = time.time()
    total_done = 0
    # Count already-cached HEALTHY chunks to keep RTF/ETA honest across
    # restarts. A cached-but-unhealthy chunk (truncated OR rambling) is NOT
    # counted — it will be re-synthesized below, so it is pending work.
    cached_done = 0
    stale_unhealthy = 0
    for pos, ch, chunks, _headings, keys in plan:
        for chi, chunk_text in enumerate(chunks):
            cache_path = _chunk_cache_path(chunks_dir, keys[chi])
            if not cache_path.exists():
                continue
            if _reusable(cache_path, keys[chi], chunk_text):
                cached_done += 1
            else:
                stale_unhealthy += 1
    total_done = cached_done
    print(
        f"[setup] cached chunks found: {cached_done}/{total_chunks}"
        + (f" ({stale_unhealthy} unhealthy -> re-synthesizing)"
           if stale_unhealthy else ""),
        flush=True,
    )

    completed_chapters: list[dict] = []
    chapter_mp3_paths: list[Path] = []
    # Silence to insert after each entry in chapter_mp3_paths. A real chapter
    # break earns INTER_CHAPTER_SILENCE_MS; a boundary between two parts of the
    # SAME chapter earns nothing, because that is one continuous piece of
    # narration split only for memory reasons. Without this, a six-part chapter
    # gained five artificial half-second gaps mid-sentence.
    chapter_gap_after: list[int] = []

    synth_wall_s = 0.0
    synth_audio_s = 0.0

    # Chunks given up this run: (chapter position, chunk number, text, key).
    # Starts with any silence from last time that could not be deleted, so
    # rewriting the record never drops it.
    skipped: list[tuple[int, int, str, str]] = list(still_silent)
    unrecorded_silence: list[Path] = []
    consecutive_failures = 0
    accepted_now: list[str] = []
    # Seconds per character of every finished chunk so far.
    book_rates: list[float] = []
    known_rate = _known_voice_rate(args, voice_key)

    def _skip_chunk(exc: Exception | None, *, why: str = "") -> None:
        """Put silence where the current chunk failed, and say which one.

        *exc* is the error of a chunk that could not be synthesized; those
        count toward the stop after several in a row. Without one, *why*
        says what was wrong with audio that was made but is unusable.
        """
        nonlocal consecutive_failures, total_done
        if exc is not None:
            consecutive_failures += 1
            if consecutive_failures >= MAX_CONSECUTIVE_CHUNK_FAILURES:
                print(f"[error] {consecutive_failures} chunks in a row could "
                      f"not be synthesized ({exc}); stopping. Finished parts "
                      f"are kept.", flush=True)
                raise exc
            # One line: the GUI reads this line back by pattern.
            why = "synthesis failed twice (" + " ".join(str(exc).split()) + ")"

        # Record first, then cache the silence: a crash in between leaves a
        # record of a file that is not there (harmless), never silence that
        # a later run would take for a finished chunk.
        skipped.append((ci_pos, chi + 1, chunk_text, keys[chi]))
        recorded = _record_skipped_chunks(skipped_path, skipped)
        _save_chunk_wav(cache_path,
                        _silence_wav(engine, SKIPPED_CHUNK_SILENCE_MS), engine.sr)
        if not recorded:
            # The chapter still needs a file to put together, but silence
            # nobody recorded must not outlive it: removed after assembly.
            unrecorded_silence.append(cache_path)
        total_done += 1
        # The stand-in is trimmed like any chunk when the chapter is put
        # together, so the book gets a short pause, not exactly this long.
        print(f"[skipped] chapter {ci_pos} chunk {chi + 1}/{len(chunks)}: "
              f"{why}; left as a short silence — "
              f"text: {chunk_text[:80]!r}", flush=True)

    def _progress_state(**more) -> dict:
        made = total_done - cached_done
        return {
            "source": str(source_path),
            "completed_chapters": completed_chapters,
            "total_chapters": len(plan),
            "total_chunks_done": total_done,
            "total_chunks": total_chunks,
            "elapsed_s": time.time() - wall_start,
            "eta_s": (synth_wall_s / made * (total_chunks - total_done)
                      if made > 0 else 0),
            # Chapter files of runs before this one that a complete run has
            # not replaced yet. Kept here, or a run that is cut off would
            # forget them.
            "earlier_files": sorted(earlier_files),
            **more,
        }

    # 007 before 010 before 100, in every file list.
    number_width = max(2, len(str(len(book.chapters))))
    try:
        for ci_pos, (pos, ch, chunks, headings, keys) in enumerate(plan, start=1):
            safe = _safe_title(ch.title or (
                "Alku" if args.language == "fi" else "Beginning"))
            if args.chunks_per_chapter:  # a taste, not the chapter
                safe = f"{safe[:60]}_first_{args.chunks_per_chapter}"
            chapter_mp3 = out_root / f"{pos:0{number_width}d}_{safe}.mp3"
            chapter_mp3_paths.append(chapter_mp3)
            chapter_gap_after.append(INTER_CHAPTER_SILENCE_MS)

            print(
                f"[chapter {ci_pos}/{len(plan)}] idx={ch.index} "
                f"title={ch.title[:60]!r} chunks={len(chunks)}",
                flush=True,
            )

            for chi, chunk_text in enumerate(chunks):
                if stop_flag["stop"]:
                    raise _StopRequested()

                cache_path = _chunk_cache_path(chunks_dir, keys[chi])
                # Reuse a cached chunk only if it is HEALTHY (long enough for
                # its text). A stale truncation is treated as a miss and
                # re-synthesized; the ta.save at the end of this block
                # overwrites the bad file.
                if _reusable(cache_path, keys[chi], chunk_text):
                    consecutive_failures = 0
                    continue
                if keys[chi] in settled:
                    settled.discard(keys[chi])
                    _write_accepted(accepted_path, settled)

                take_scores: list[float] = []
                if takes > 1:
                    try:
                        (wav, audio_s, dt, kept_dt, take_scores,
                         kept) = _best_of_takes(
                            engine, chunk_text, args.language, ref_wav_path,
                            takes, judge, generate=_generate_chunk_or_fail,
                        )
                    except _ChunkFailed as exc:
                        _skip_chunk(exc)
                        continue
                    print(
                        f"[takes] ch{pos:02d} chunk{chi:04d}: kept take "
                        f"{kept + 1}/{takes} (match "
                        + ", ".join("failed" if s is None else f"{s:.2f}"
                                    for s in take_scores) + ")",
                        flush=True,
                    )
                    if take_scores[kept] < TAKES_LOW_MATCH:
                        print(
                            f"[warn] ch{pos:02d} chunk{chi:04d}: best take "
                            f"matches its text only {take_scores[kept]:.2f}"
                            f"; text: {chunk_text[:60]!r}",
                            flush=True,
                        )
                    # The transcript already chose; a duration re-roll could
                    # only swap in a take nobody has listened to.
                    retry_budget = 0
                else:
                    try:
                        wav, audio_s, dt = _generate_chunk_or_fail(
                            engine, chunk_text, args.language, ref_wav_path
                        )
                    except _ChunkFailed as exc:
                        _skip_chunk(exc)
                        continue
                    kept_dt = dt
                    retry_budget = MIN_AUDIO_MAX_RETRIES
                consecutive_failures = 0

                # Band guard: T3's alignment analyzer + EOS sampler can
                # truncate synthesis (audio far too short — dropped speech) OR
                # ramble/repeat on a fragment (audio far too long — garbage).
                # Detect via audio_s/char and re-roll with fresh state, keeping
                # the attempt nearest the healthy band so we never regress
                # toward either failure.
                chunk_chars = len(chunk_text)
                retries_used = 0
                # Run the guard for every chunk; _ratio_badness returns 0
                # immediately for an in-band first roll (no re-synth), and for a
                # sub-floor chunk it only fires on the rambling edge — so a tiny
                # fragment that rambles is still re-rolled, while a genuinely
                # brief short sentence is left alone.
                best_wav, best_audio_s, best_dt = wav, audio_s, kept_dt
                gave_up = False
                for attempt in range(1, retry_budget + 1):
                    if _ratio_badness(best_audio_s, chunk_chars) == 0.0:
                        break
                    ratio = best_audio_s / chunk_chars
                    kind = ("early-stop" if ratio < MIN_AUDIO_S_PER_CHAR
                            else "rambling")
                    print(
                        f"[retry {attempt}/{MIN_AUDIO_MAX_RETRIES}] "
                        f"ch{pos:02d} chunk{chi:04d}: "
                        f"audio_s={best_audio_s:.2f} "
                        f"s_per_char={ratio:.4f} ({kind} suspected)",
                        flush=True,
                    )
                    try:
                        wav_r, audio_s_r, dt_r = _generate_chunk_or_fail(
                            engine, chunk_text, args.language, ref_wav_path
                        )
                    except _ChunkFailed as exc:
                        # A take already exists; keep the best one so far.
                        print(f"[warn] ch{pos:02d} chunk{chi:04d}: re-roll "
                              f"failed ({exc}); keeping the best take so far",
                              flush=True)
                        gave_up = True
                        break
                    retries_used = attempt
                    # always charge the wall-clock
                    dt += dt_r
                    if _ratio_badness(audio_s_r, chunk_chars) < _ratio_badness(
                        best_audio_s, chunk_chars
                    ):
                        best_wav, best_audio_s, best_dt = wav_r, audio_s_r, dt_r
                wav, audio_s = best_wav, best_audio_s
                if retry_budget and _ratio_badness(best_audio_s, chunk_chars) > 0.0:
                    ratio = best_audio_s / chunk_chars
                    kind = ("truncated" if ratio < MIN_AUDIO_S_PER_CHAR
                            else "rambling")
                    if kind == "rambling" and _too_short_for_analyzer(
                            engine, chunk_text, args.language):
                        # Rendered with the alignment check off (see
                        # _generate_chunk), so nothing made the model stop:
                        # every take ran on. Silence beats seconds of babble.
                        _skip_chunk(None, why=(
                            f"still rambling after {MIN_AUDIO_MAX_RETRIES} "
                            f"retries ({best_audio_s:.1f} s of audio)"))
                        continue
                    print(
                        f"[warn] ch{pos:02d} chunk{chi:04d} STILL {kind} "
                        f"after {retries_used} retries "
                        f"(s_per_char={ratio:.4f}); shipping best attempt "
                        f"— text: {chunk_text[:60]!r}",
                        flush=True,
                    )
                    # A fault cut the tries short: the next run tries again.
                    if not gave_up:
                        accepted_now.append(keys[chi])
                elif not retry_budget and _ratio_badness(
                    best_audio_s, chunk_chars
                ) > 0.0:
                    print(
                        f"[info] ch{pos:02d} chunk{chi:04d}: kept take is "
                        f"outside the usual length for its text "
                        f"(s_per_char={best_audio_s / chunk_chars:.4f}); kept "
                        f"because its transcript matched best",
                        flush=True,
                    )

                synth_wall_s += dt
                synth_audio_s += audio_s
                total_done += 1

                # Per-chunk observability. If any metric trends monotonically
                # across a long run (e.g. shrinking audio_s_per_char, growing
                # gpu_reserved_mb, or hook_count creeping above a small
                # constant), we have a state leak and this log is the evidence.
                _append_chunk_stats(chunk_stats_path, {
                    "ts": time.time(),
                    "chapter_pos": pos,
                    "chapter_chi": chi,
                    "global_chunk_idx": total_done,
                    "input_chars": len(chunk_text),
                    "audio_s": round(audio_s, 3),
                    "synth_s": round(dt, 3),
                    # Two different questions, so two numbers.
                    #
                    # `rtf` is how fast the model generates: the WINNING
                    # attempt's own time over its own audio. It used to divide
                    # the total wall-clock (which `dt += dt_r` charges for
                    # every discarded re-roll) by the winner's audio alone, so
                    # a chunk that took four attempts reported four times the
                    # generation cost. Averaged over a run, that turned a
                    # rising retry rate into an apparent engine slowdown: a
                    # tester reported RTF drifting 0.97 -> 1.61 overnight on a
                    # run whose clean-generation RTF never left ~1.03.
                    #
                    # `wall_rtf` keeps the total including retries, because
                    # that is the number the ETA is built from and the retries
                    # are real time the user waits.
                    "rtf": round(best_dt / audio_s, 3) if audio_s > 0 else None,
                    "wall_rtf": round(dt / audio_s, 3) if audio_s > 0 else None,
                    "s_per_char": round(audio_s / max(1, len(chunk_text)), 4),
                    "retries_used": retries_used,
                    # None: that take failed (see _best_of_takes).
                    **({"take_scores": [None if x is None else round(x, 3)
                                        for x in take_scores]}
                       if take_scores else {}),
                    "hook_count": _chatterbox_hook_count(engine),
                    **_gpu_mem_stats_mb(),
                })

                _save_chunk_wav(cache_path, wav, engine.sr)
                if accepted_now:
                    _record_accepted(accepted_path, accepted_now)
                    accepted_now.clear()

                # ETA/RTF reporting based on THIS session's synthesis only
                # (cached chunks aren't timed).
                #
                # The displayed RTF is the winner's, for the reason spelled out
                # in the stats record above: charging discarded re-rolls to it
                # makes a rising retry rate look like a dying GPU. The ETA
                # below still uses the full wall-clock, because retries are
                # time the user genuinely waits.
                rtf = best_dt / audio_s if audio_s > 0 else float("inf")
                elapsed = time.time() - wall_start
                remaining_chunks = total_chunks - total_done
                if synth_wall_s > 0 and (total_done - cached_done) > 0:
                    avg = synth_wall_s / (total_done - cached_done)
                    eta = avg * remaining_chunks
                else:
                    eta = 0
                print(
                    f"[chapter {ci_pos}/{len(plan)}] "
                    f"chunk {chi + 1}/{len(chunks)} "
                    f"({total_done}/{total_chunks} total) - "
                    f"{_format_hms(elapsed)} elapsed, "
                    f"~{_format_hms(eta)} remaining, "
                    f"RTF {rtf:.2f}x",
                    flush=True,
                )

            # Pass R — relative sweep. Every chunk exists now, so the
            # chapter's own median rate is available and each chunk can be
            # judged against its neighbours instead of against a constant
            # that has to stay safe for every text we might ever narrate.
            if stop_flag["stop"]:
                raise _StopRequested()
            # With --takes the transcript picked every chunk; the sweep judges
            # by duration alone and could replace a verified take.
            if takes == 1:
                _run_median_sweep(
                    engine,
                    chunks_dir,
                    pos,
                    chunks,
                    keys,
                    args.language,
                    ref_wav_path,
                    stats_path=chunk_stats_path,
                    should_stop=lambda: stop_flag["stop"],
                    skip_keys=frozenset(k for *_r, k in skipped),
                    settled=settled,
                    on_settled=lambda key: _record_accepted(
                        accepted_path, [key]),
                    reference=_reference_rate(book_rates, known_rate),
                )
            book_rates.extend(secs / chars for _chi, chars, secs in _chunk_rates(
                chunks_dir, chunks, keys, frozenset(k for *_r, k in skipped)))

            # Concat + trim + postprocess this chapter.
            if stop_flag["stop"]:
                raise _StopRequested()
            print(f"[chapter {ci_pos}/{len(plan)}] assembling MP3...",
                  flush=True)
            # Assembly is the most expensive possible place to fail: every
            # chunk is already synthesized, so a crash here throws away the
            # whole run's compute for want of a final encode. It is also the
            # most memory-hungry step (one buffer for the chapter's PCM, a
            # copy of it, then pydub's pure-Python low-pass filter on top), so
            # MemoryError is a live outcome on a long single-chapter book.
            #
            # The `[error]` prefix matters: it is the only shape the GUI's line
            # parser turns into a real error event. A bare traceback reaches
            # the GUI as ordinary log lines.
            try:
                written_parts = _assemble_chapter_parts(
                    chunks_dir, keys, chunks, chapter_mp3,
                    vad_model, get_speech_timestamps,
                    should_stop=lambda: stop_flag["stop"],
                    headings=headings,
                )
                # Replace the single planned path with the files actually
                # written, so the full-book concat and progress.json both
                # describe what is on disk. A chapter can have several parts,
                # and one part can have another name than planned: when a
                # player has the old file open, that one keeps its name. Only
                # the LAST part is followed by a chapter break; the joins
                # between parts are mid-chapter and get no gap at all.
                chapter_mp3_paths.pop()
                chapter_gap_after.pop()
                chapter_mp3_paths.extend(p for p, _ms in written_parts)
                chapter_gap_after.extend(
                    [0] * (len(written_parts) - 1) + [INTER_CHAPTER_SILENCE_MS]
                )
                # progress.json points at the FIRST part: it is where the
                # chapter starts, which is what any consumer looking for
                # "the chapter's audio" expects.
                chapter_mp3 = written_parts[0][0]
            except _StopRequested:
                raise
            except MemoryError:
                print(
                    f"[error] ran out of memory assembling chapter {ci_pos} "
                    f"({len(chunks)} parts). Every part is still cached in "
                    f"{chunks_dir} — nothing was lost.",
                    flush=True,
                )
                return 1
            except Exception as exc:
                print(
                    f"[error] could not assemble chapter {ci_pos}: "
                    f"{type(exc).__name__}: {exc}. Every part is still cached "
                    f"in {chunks_dir} — nothing was lost.",
                    flush=True,
                )
                return 1
            while unrecorded_silence:
                try:
                    unrecorded_silence.pop().unlink()
                except OSError:
                    pass
            for _part_path_written, _part_ms in written_parts:
                print(
                    f"[chapter {ci_pos}/{len(plan)}] wrote "
                    f"{_part_path_written.name} ({_part_ms / 1000.0:.1f}s)",
                    flush=True,
                )

            completed_chapters.append({
                "pos": pos,
                "source_index": ch.index,
                "title": ch.title,
                # `mp3` stays the chapter's FIRST file so existing readers keep
                # working; `parts` lists every file when the chapter was split,
                # so nothing has to guess the naming scheme to find them all.
                "mp3": str(chapter_mp3.relative_to(out_root)),
                "parts": [
                    str(p.relative_to(out_root)) for p, _ms in written_parts
                ],
                "chunks": len(chunks),
            })
            _write_progress(progress_path, _progress_state())

    except _StopRequested:
        print("[signal] saved partial progress; exit 0", flush=True)
        _write_progress(progress_path, _progress_state(interrupted=True))
        return 0
    _remember_voice_rate(voice_key, args.language, book_rates)

    # Full-book concatenation.
    if len(chapter_mp3_paths) > 1 and whole_document:
        print(f"[full] concatenating {len(chapter_mp3_paths)} files", flush=True)
        full_path = out_root / "00_full.mp3"
        try:
            total_ms, full_path = _concat_to_full(
                chapter_mp3_paths, full_path, chapter_gap_after,
            )
        except MemoryError:
            print(
                f"[error] ran out of memory building the full-book MP3. Every "
                f"chapter file in {out_root} is complete and playable.",
                flush=True,
            )
            return 1
        except Exception as exc:
            print(
                f"[error] could not build the full-book MP3: "
                f"{type(exc).__name__}: {exc}. Every chapter file in "
                f"{out_root} is complete and playable.",
                flush=True,
            )
            return 1
        print(f"[full] wrote {full_path} ({total_ms / 1000.0:.1f}s)",
              flush=True)
    elif whole_document:
        # Another document of the same name may have left its own here.
        try:
            (out_root / "00_full.mp3").unlink(missing_ok=True)
        except OSError:
            pass

    if skipped:
        print(f"[warn] {len(skipped)} chunk(s) could not be synthesized and "
              f"are silent in the audiobook. Converting the same file again "
              f"retries only those:", flush=True)
        for c_pos, c_num, c_text, _key in skipped:
            print(f"[warn]   chapter {c_pos} chunk {c_num}: {c_text[:80]!r}",
                  flush=True)
    if whole_document:
        gone = _remove_files_of_earlier_runs(
            out_root, _not_written_now(out_root, earlier_files, [
                p for c in completed_chapters for p in c["parts"]]))
        if gone:
            print(f"[full] removed {gone} chapter file(s) of an earlier "
                  f"conversion of this document", flush=True)
        # Nothing refers to them any more.
        earlier_files = set()
        _write_progress(progress_path, _progress_state())
    if whole_document and not foreign:
        removed = _discard_orphaned_chunks(
            chunks_dir, {k for _p, _c, _t, _h, ks in plan for k in ks}
        )
        if removed:
            print(f"[full] removed {removed} cached chunk(s) of earlier "
                  f"versions of this audiobook", flush=True)
    print(f"[done] {total_done}/{total_chunks} chunks, "
          f"{_format_hms(time.time() - wall_start)} wall-clock", flush=True)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        # The fast decoder already printed what happened and what to do
        # (src/chatterbox_fast_decode._after_failure); skip the traceback.
        if type(exc).__name__ != "FastDecodeBrokeCuda":
            raise
        sys.exit(3)
