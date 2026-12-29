"""TTS engine module for AudiobookMaker.

Converts text to speech using edge-tts and combines audio chunks with pydub.
Supports Finnish and English voices with configurable speed.

This module used to contain the full pipeline (Finnish normalizer, chunking,
audio combine, edge-tts synthesis). It has since been split into four
focused modules:

- :mod:`src.tts_normalizer_fi` — Finnish text normalizer (``normalize_finnish_text``).
- :mod:`src.tts_chunking` — sentence splitter and chunker (``split_text_into_chunks``).
- :mod:`src.tts_audio` — pydub/ffmpeg combine helpers (``combine_audio_files``).
- :mod:`src.tts_engine` (this file) — Edge-TTS synthesis, ``TTSConfig``,
  ``text_to_speech``, ``chapters_to_speech``, plus re-exports of the public
  symbols above so that existing callers keep working unchanged.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import sys
import tempfile
import threading
import time
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

# NOTE: edge_tts is imported lazily inside _synthesize_chunk() so that
# other consumers can `from src.tts_engine import split_text_into_chunks`
# without dragging in an online-TTS dependency they don't need.

# Re-exports — keep the public surface of the old monolith intact so
# existing call sites like `from src.tts_engine import normalize_finnish_text`
# keep working.
from src.tts_normalizer_fi import normalize_finnish_text  # noqa: F401
from src.tts_chunking import (  # noqa: F401
    MAX_CHUNK_CHARS,
    split_text_into_chunks,
)
from src.tts_audio import can_decode, combine_audio_files, is_playable  # noqa: F401
from src.tts_normalizer import normalize_text  # noqa: F401

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Voice configuration
# ---------------------------------------------------------------------------

# voice_id -> display name shown in the GUI
VOICE_DISPLAY_NAMES: dict[str, str] = {
    # Finnish
    "fi-FI-NooraNeural": "Noora (suomi, nainen)",
    "fi-FI-HarriNeural": "Harri (suomi, mies)",
    # English US
    "en-US-JennyNeural": "Jenny (English US, female)",
    "en-US-AriaNeural": "Aria (English US, female)",
    "en-US-AvaNeural": "Ava (English US, female)",
    "en-US-GuyNeural": "Guy (English US, male)",
    "en-US-AndrewNeural": "Andrew (English US, male)",
    "en-US-BrianNeural": "Brian (English US, male)",
    "en-US-EmmaNeural": "Emma (English US, female)",
    "en-US-MichelleNeural": "Michelle (English US, female)",
    "en-US-AnaNeural": "Ana (English US, female)",
    "en-US-AndrewMultilingualNeural": "AndrewMultilingual (English US, male)",
    "en-US-AvaMultilingualNeural": "AvaMultilingual (English US, female)",
    "en-US-BrianMultilingualNeural": "BrianMultilingual (English US, male)",
    "en-US-ChristopherNeural": "Christopher (English US, male)",
    "en-US-EmmaMultilingualNeural": "EmmaMultilingual (English US, female)",
    "en-US-EricNeural": "Eric (English US, male)",
    "en-US-RogerNeural": "Roger (English US, male)",
    "en-US-SteffanNeural": "Steffan (English US, male)",
    # English GB
    "en-GB-SoniaNeural": "Sonia (English GB, female)",
    "en-GB-RyanNeural": "Ryan (English GB, male)",
    "en-GB-LibbyNeural": "Libby (English GB, female)",
    "en-GB-ThomasNeural": "Thomas (English GB, male)",
    "en-GB-MaisieNeural": "Maisie (English GB, female)",
    # German
    "de-DE-KatjaNeural": "Katja (Deutsch, weiblich)",
    "de-DE-ConradNeural": "Conrad (Deutsch, männlich)",
    "de-DE-AmalaNeural": "Amala (Deutsch, weiblich)",
    "de-DE-FlorianMultilingualNeural": "FlorianMultilingual (Deutsch, männlich)",
    "de-DE-KillianNeural": "Killian (Deutsch, männlich)",
    "de-DE-SeraphinaMultilingualNeural": "SeraphinaMultilingual (Deutsch, weiblich)",
    # Swedish
    "sv-SE-SofieNeural": "Sofie (svenska, kvinna)",
    "sv-SE-MattiasNeural": "Mattias (svenska, man)",
    # French
    "fr-FR-DeniseNeural": "Denise (français, femme)",
    "fr-FR-HenriNeural": "Henri (français, homme)",
    "fr-FR-EloiseNeural": "Eloise (français, femme)",
    "fr-FR-RemyMultilingualNeural": "RemyMultilingual (français, homme)",
    "fr-FR-VivienneMultilingualNeural": "VivienneMultilingual (français, femme)",
    # Spanish
    "es-ES-ElviraNeural": "Elvira (español, mujer)",
    "es-ES-AlvaroNeural": "Alvaro (español, hombre)",
    "es-ES-XimenaNeural": "Ximena (español, mujer)",
}

VOICES: dict[str, dict[str, str]] = {
    "fi": {
        "default": "fi-FI-NooraNeural",
        "Noora (suomi, nainen)": "fi-FI-NooraNeural",
        "Harri (suomi, mies)": "fi-FI-HarriNeural",
    },
    "en": {
        "default": "en-US-JennyNeural",
        "Jenny (English US, female)": "en-US-JennyNeural",
        "Aria (English US, female)": "en-US-AriaNeural",
        "Ava (English US, female)": "en-US-AvaNeural",
        "Guy (English US, male)": "en-US-GuyNeural",
        "Andrew (English US, male)": "en-US-AndrewNeural",
        "Brian (English US, male)": "en-US-BrianNeural",
        "Emma (English US, female)": "en-US-EmmaNeural",
        "Michelle (English US, female)": "en-US-MichelleNeural",
        "Ana (English US, female)": "en-US-AnaNeural",
        "AndrewMultilingual (English US, male)": "en-US-AndrewMultilingualNeural",
        "AvaMultilingual (English US, female)": "en-US-AvaMultilingualNeural",
        "BrianMultilingual (English US, male)": "en-US-BrianMultilingualNeural",
        "Christopher (English US, male)": "en-US-ChristopherNeural",
        "EmmaMultilingual (English US, female)": "en-US-EmmaMultilingualNeural",
        "Eric (English US, male)": "en-US-EricNeural",
        "Roger (English US, male)": "en-US-RogerNeural",
        "Steffan (English US, male)": "en-US-SteffanNeural",
        "Sonia (English GB, female)": "en-GB-SoniaNeural",
        "Ryan (English GB, male)": "en-GB-RyanNeural",
        "Libby (English GB, female)": "en-GB-LibbyNeural",
        "Thomas (English GB, male)": "en-GB-ThomasNeural",
        "Maisie (English GB, female)": "en-GB-MaisieNeural",
    },
    "de": {
        "default": "de-DE-KatjaNeural",
        "Katja (Deutsch, weiblich)": "de-DE-KatjaNeural",
        "Conrad (Deutsch, männlich)": "de-DE-ConradNeural",
        "Amala (Deutsch, weiblich)": "de-DE-AmalaNeural",
        "FlorianMultilingual (Deutsch, männlich)": "de-DE-FlorianMultilingualNeural",
        "Killian (Deutsch, männlich)": "de-DE-KillianNeural",
        "SeraphinaMultilingual (Deutsch, weiblich)": "de-DE-SeraphinaMultilingualNeural",
    },
    "sv": {
        "default": "sv-SE-SofieNeural",
        "Sofie (svenska, kvinna)": "sv-SE-SofieNeural",
        "Mattias (svenska, man)": "sv-SE-MattiasNeural",
    },
    "fr": {
        "default": "fr-FR-DeniseNeural",
        "Denise (français, femme)": "fr-FR-DeniseNeural",
        "Henri (français, homme)": "fr-FR-HenriNeural",
        "Eloise (français, femme)": "fr-FR-EloiseNeural",
        "RemyMultilingual (français, homme)": "fr-FR-RemyMultilingualNeural",
        "VivienneMultilingual (français, femme)": "fr-FR-VivienneMultilingualNeural",
    },
    "es": {
        "default": "es-ES-ElviraNeural",
        "Elvira (español, mujer)": "es-ES-ElviraNeural",
        "Alvaro (español, hombre)": "es-ES-AlvaroNeural",
        "Ximena (español, mujer)": "es-ES-XimenaNeural",
    },
}


# ---------------------------------------------------------------------------
# Data types
# ---------------------------------------------------------------------------


class NothingToSpeakError(ValueError):
    """The text is empty, or nothing of it is left after normalization."""


@dataclass
class TTSConfig:
    """Configuration for a TTS conversion job."""

    language: str = "fi"
    voice: str = ""          # empty = use language default
    rate: str = "+0%"        # e.g. "+10%", "-20%"
    volume: str = "+0%"
    normalize_text: bool = True
    """If True and language == "fi", run the input through
    :func:`normalize_finnish_text` before chunking. This expands years,
    century expressions, numeric ranges, and elided-hyphen compounds into
    word-form Finnish so every engine (Edge-TTS, Piper, Chatterbox, ...)
    pronounces them correctly. Set False to pass raw text through."""

    year_shortening: str = "radio"
    """Controls how 4-digit Finnish year literals are read aloud. The
    default ``"radio"`` follows the Kielikello radio-announcer
    convention where years stay in nominative regardless of the
    governing preposition (`vuodesta 1917` → "vuodesta tuhat
    yhdeksänsataa seitsemäntoista"). Set to ``"full"`` to emit full
    case agreement per VISK §772 (`vuodesta 1917` → "vuodesta
    tuhannesta yhdeksästäsadastaseitsemästätoista"). Only affects
    years in the 1000–2100 range; other integers always follow the
    governor-word table in :mod:`src.tts_normalizer_fi`."""

    def resolved_voice(self) -> str:
        if self.voice:
            return self.voice
        lang = self.language if self.language in VOICES else "fi"
        return VOICES[lang]["default"]


ProgressCallback = Callable[[int, int, str], None]
"""Callback(current_chunk, total_chunks, status_message)."""


# ---------------------------------------------------------------------------
# edge-tts async core
# ---------------------------------------------------------------------------


# Per-chunk timeout in seconds.  Edge-tts normally takes 2-10 seconds per
# chunk; 120 seconds is generous enough to handle slow connections while
# still catching genuine stalls.
_EDGE_CHUNK_TIMEOUT = 120


async def _synthesize_chunk(
    text: str,
    voice: str,
    rate: str,
    volume: str,
    output_path: str,
) -> None:
    """Synthesize a single chunk to an MP3 file via edge-tts."""
    import edge_tts  # lazy import — see note at top of file

    communicate = edge_tts.Communicate(text=text, voice=voice, rate=rate, volume=volume)
    try:
        await asyncio.wait_for(communicate.save(output_path), timeout=_EDGE_CHUNK_TIMEOUT)
    except asyncio.TimeoutError:
        raise RuntimeError(
            f"Edge-TTS timed out after {_EDGE_CHUNK_TIMEOUT}s synthesizing a chunk. "
            "Check your internet connection."
        )
    # edge-tts ends without an error when the connection drops half way. Its
    # state counts the audio only when the server says the text is finished.
    expected = communicate.state["cumulative_audio_bytes"]
    received = os.path.getsize(output_path)
    if received != expected:
        raise RuntimeError(
            f"The connection to Edge-TTS closed before a chunk was complete "
            f"({received} bytes received)."
        )


# ---------------------------------------------------------------------------
# Windows asyncio socketpair workaround
# ---------------------------------------------------------------------------


_quick = threading.local()


@contextmanager
def quick_failure():
    """For a preview: on this thread, one short new attempt and no long waits."""
    _quick.on = True
    try:
        yield
    finally:
        _quick.on = False


# Waits before the 2nd, 3rd, ... attempt at a chunk that failed. Long enough in
# total to outlive a router restart or a short outage of the service.
_RETRY_WAITS_S = (2, 5, 15, 30, 60)


def _asyncio_run_with_retry(
    coro_factory: Callable,
    timeout_s: float = 120,
    retries: int = 3,
    error_waits_s: Optional[tuple] = None,
    check_cancel: Optional[Callable[[], None]] = None,
):
    """Run an async coroutine via ``asyncio.run`` with timeout + retry.

    On Windows, both ``ProactorEventLoop`` and ``SelectorEventLoop``
    call ``socketpair()`` during loop init. ``socketpair()`` uses a
    loopback TCP connection accepted via ``accept()``, which can
    deadlock indefinitely under load or when security software
    interferes. This wrapper runs ``asyncio.run()`` inside a daemon
    thread with a timeout — if it hangs, the thread is abandoned and
    a fresh attempt is made.

    *coro_factory* is a zero-arg callable that returns a NEW coroutine
    each time (coroutine objects are single-use).

    An error from the coroutine, a dropped connection as a rule, is tried
    again after each wait in *error_waits_s*. *check_cancel* is called during
    those waits and may raise to give up.
    """
    hangs = 0
    if error_waits_s is None:
        error_waits_s = (
            _RETRY_WAITS_S[:1] if getattr(_quick, "on", False) else _RETRY_WAITS_S)
    waits = list(error_waits_s)
    while True:
        result: list = []
        error: list = []

        def worker():
            try:
                result.append(asyncio.run(coro_factory()))
            except Exception as exc:
                error.append(exc)

        t = threading.Thread(target=worker, daemon=True)
        t.start()
        # In slices: Windows lets Ctrl-C through only between two waits.
        deadline = time.monotonic() + timeout_s
        while t.is_alive() and time.monotonic() < deadline:
            t.join(timeout=0.2)

        if t.is_alive():
            hangs += 1
            if hangs < retries:
                continue  # retry — abandoned daemon thread leaks a socket, acceptable
            raise RuntimeError(
                "Edge-TTS synthesis timed out (Windows asyncio socketpair "
                "flake). Please try again."
            )
        if not error:
            return result[0]
        if not waits or isinstance(error[0], (ValueError, TypeError)):
            raise error[0]  # ValueError: edge-tts refused the settings
        logger.warning("Edge-TTS chunk failed, trying again: %s", error[0])
        end = time.monotonic() + waits.pop(0)
        while time.monotonic() < end:
            if check_cancel is not None:
                check_cancel()
            time.sleep(min(5.0, max(0.0, end - time.monotonic())))


def _replace_with_retry(source: str, target: str, attempts: int = 10) -> None:
    """os.replace that waits out a brief lock on the just-written file.

    The content goes to the disk before the name that says "finished": after a
    power cut the name would survive without it.
    """
    for attempt in range(attempts):
        try:
            with suppress(OSError), open(source, "rb+") as file:
                os.fsync(file.fileno())
            os.replace(source, target)
            return
        except PermissionError:
            if attempt == attempts - 1:
                raise
            time.sleep(0.3)


def _rmtree_with_retry(tmp_dir, attempts: int = 3, delay: float = 0.5) -> bool:
    """Remove a temp dir, retrying on transient OSError (Windows file locks).

    pydub / edge-tts can hold a brief lock on a just-closed file, so the first
    rmtree may raise; we back off and retry. Returns True if removed, False if
    it still couldn't be after all attempts (best-effort — a leaked temp dir is
    not fatal to the run).

    Do NOT pass ``ignore_errors=True`` to rmtree here: it swallows the OSError,
    which made this retry dead code and leaked the dir on the very first lock.
    """
    import shutil
    for attempt in range(attempts):
        try:
            shutil.rmtree(tmp_dir)
            return True
        except OSError:
            if attempt < attempts - 1:
                time.sleep(delay)
    return False


# Work folders of the in-process engines, and how long an abandoned one stays.
# The "finally" clean-up does not run when the app is closed mid-conversion.
_WORK_DIR_PREFIXES = {
    "abm_edge_": 14, "abm_tts_": 2, "abm_concat_": 2, "abm_full_": 2, "piper_": 2,
    # Text recognition: page pictures of a reading that was cut off, up to
    # 30 MB a page, and the finished results, 1 to 2 MB a page.
    "ocrmypdf.io.": 2, "audiobookmaker_ocr_": 14,
}


def remove_stale_work_dirs() -> None:
    """Delete what conversions that never ended left in the temp folder."""
    import shutil
    root = Path(tempfile.gettempdir())
    for prefix, days in _WORK_DIR_PREFIXES.items():
        for path in root.glob(prefix + "*"):
            # Another program's "piper_notes.txt" is not ours: tempfile adds
            # eight characters to the prefix and nothing more.
            if prefix == "piper_" and not re.fullmatch(
                    r"piper_[a-z0-9_]{8}", path.name):
                continue
            try:
                if time.time() - path.stat().st_mtime < days * 86400:
                    continue
                if path.is_dir():
                    shutil.rmtree(path)
                else:
                    path.unlink()  # the lock file of an "abm_edge_" folder
            except OSError:
                continue


# Set for a run that must not use the chunks an earlier, broken-off one left.
make_again: ContextVar[bool] = ContextVar("make_again", default=False)


@contextmanager
def _chunk_folder(chunks: list[str], config: "TTSConfig"):
    """Folder for the chunks of this very text, voice, speed and volume.

    Kept when the conversion fails or is cancelled, so the next try goes on
    from there. Deleted after a finished one. A second conversion of the same
    text at the same time gets a folder of its own.
    """
    from src.process_lock import LockHeld, single_ml_subprocess_lock

    digest = hashlib.sha256("\0".join(
        [config.resolved_voice(), config.rate, config.volume, *chunks]
    ).encode("utf-8")).hexdigest()[:20]
    name = f"abm_edge_{digest}"
    lock = single_ml_subprocess_lock(name)
    try:
        lock.acquire()
    except LockHeld:
        folder = tempfile.mkdtemp(prefix="abm_tts_")
        try:
            yield folder
        finally:
            _rmtree_with_retry(folder)
        return
    try:
        folder = os.path.join(tempfile.gettempdir(), name)
        if make_again.get() and os.path.isdir(folder):
            _rmtree_with_retry(folder)
        os.makedirs(folder, exist_ok=True)
        yield folder
        _rmtree_with_retry(folder)
    finally:
        lock.release()


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def text_to_speech(
    text: str,
    output_path: str | Path,
    config: Optional[TTSConfig] = None,
    progress_cb: Optional[ProgressCallback] = None,
) -> None:
    """Convert text to an MP3 file.

    Splits text into chunks, synthesizes each with edge-tts, then combines.

    Args:
        text: Input text to convert.
        output_path: Destination MP3 file path.
        config: TTS configuration (voice, language, speed). Defaults to Finnish.
        progress_cb: Optional callback(current, total, message) for progress updates.

    Raises:
        ValueError: If text is empty.
        RuntimeError: If synthesis or audio combination fails.
    """
    if not text.strip():
        raise NothingToSpeakError("Cannot synthesize empty text.")

    if config is None:
        config = TTSConfig()

    output_path = str(output_path)

    if config.normalize_text:
        text = normalize_text(
            text,
            config.language,
            year_shortening=config.year_shortening,
        )

    # An ISBN line can leave a lone full stop, which the service refuses.
    chunks = [chunk for chunk in split_text_into_chunks(text)
              if any(c.isalnum() for c in chunk)]

    if not chunks:
        raise NothingToSpeakError("Text produced no chunks after splitting.")

    with _chunk_folder(chunks, config) as tmp_dir:
        voice = config.resolved_voice()
        mp3_files: list[str] = []
        total = len(chunks)
        for i, chunk in enumerate(chunks):
            out_path = os.path.join(tmp_dir, f"chunk_{i:04d}.mp3")
            message = f"Synthesizing chunk {i + 1}/{total}..."
            if progress_cb:
                progress_cb(i, total, message)
            if os.path.exists(out_path):
                mp3_files.append(out_path)  # made by an earlier, broken-off try
                continue
            part_path = out_path + ".part"
            # One asyncio.run PER CHUNK. The retry wrapper exists to survive
            # the Windows socketpair-init flake (a per-event-loop init hang),
            # so it must wrap each chunk, not the whole book: a slow chunk then
            # can't blow a whole-audiobook wall-clock budget — it has its own
            # _EDGE_CHUNK_TIMEOUT inner timeout — and a transient flake retries
            # only THIS chunk instead of restarting every finished chunk from
            # zero. The budget here only needs to exceed that inner per-chunk
            # timeout enough to let a genuine socketpair hang be retried.
            _asyncio_run_with_retry(
                lambda c=chunk, p=part_path: _synthesize_chunk(
                    c, voice, config.rate, config.volume, p
                ),
                timeout_s=_EDGE_CHUNK_TIMEOUT + 30,
                check_cancel=(
                    (lambda i=i: progress_cb(
                        i, total,
                        f"No answer from Edge-TTS. Trying chunk {i + 1} again..."))
                    if progress_cb else None),
            )
            _replace_with_retry(part_path, out_path)
            mp3_files.append(out_path)
        if progress_cb:
            progress_cb(total, total, "Joining the audio files...")
        # On Windows, edge-tts's async transports may hold file handles
        # briefly after asyncio.run() returns. Force GC to release them.
        import gc
        gc.collect()
        try:
            combine_audio_files(mp3_files, output_path)
        except Exception:
            # The other chunks are used again by the next try; one that
            # cannot be played would make every try fail here.
            if can_decode():
                for path in mp3_files:
                    if not is_playable(path):
                        logger.warning("Deleting the damaged chunk %s", path)
                        with suppress(OSError):
                            os.unlink(path)
            raise


def chapters_to_speech(
    chapters: list[tuple[str, str]],  # (title, content)
    output_dir: str | Path,
    config: Optional[TTSConfig] = None,
    progress_cb: Optional[ProgressCallback] = None,
) -> list[str]:
    """Convert multiple chapters to individual MP3 files.

    Args:
        chapters: List of (title, content) tuples.
        output_dir: Directory where MP3 files will be saved.
        config: TTS configuration.
        progress_cb: Optional progress callback.

    Returns:
        List of created MP3 file paths.
    """
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    output_files: list[str] = []
    total_chapters = len(chapters)

    for idx, (title, content) in enumerate(chapters):
        safe_title = "".join(c if c.isalnum() or c in " -_" else "_" for c in title)
        width = max(2, len(str(total_chapters)))
        out_path = output_dir / f"{idx + 1:0{width}d}_{safe_title}.mp3"

        chapter_total = len(split_text_into_chunks(content))

        def chapter_cb(current: int, total: int, msg: str) -> None:
            if progress_cb:
                # Map chapter progress into overall progress
                overall = idx * 100 + (current * 100 // max(total, 1))
                progress_cb(overall, total_chapters * 100, f"Chapter {idx + 1}/{total_chapters}: {msg}")

        text_to_speech(content, out_path, config, chapter_cb if progress_cb else None)
        output_files.append(str(out_path))

    return output_files
