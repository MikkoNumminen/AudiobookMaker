"""Piper TTS engine adapter.

Piper is an offline neural text-to-speech system that runs on CPU, with
voice models hosted on HuggingFace. It produces noticeably better-sounding
speech than Edge-TTS for Finnish and avoids the online-API dependency.

Model files are ~60MB per voice and are downloaded to a user-local cache
directory on first use. Nothing is bundled with the installer.

This module uses lazy imports for `piper` so that the app can start even
if piper-tts isn't installed — check_status() will then report the
missing dependency to the GUI.
"""

from __future__ import annotations

import os
import tempfile
import time
import uuid
import sys
import shutil
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from src.tts_base import (
    EngineStatus,
    ProgressCallback,
    TTSEngine,
    Voice,
    register_engine,
)
from src.tts_engine import (
    combine_audio_files,
    normalize_text,
    split_text_into_chunks,
)


# ---------------------------------------------------------------------------
# Voice catalogue
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _PiperVoiceSpec:
    """Metadata + download URLs for one Piper voice."""

    id: str                 # e.g. 'fi_FI-harri-medium'
    display_name: str
    language: str           # 'fi', 'en'
    gender: str
    url_lang: str           # URL path component, e.g. 'fi' or 'en'
    url_locale: str         # URL path component, e.g. 'fi_FI' or 'en_US'
    url_voice: str          # URL path component, e.g. 'harri'
    url_quality: str        # URL path component, e.g. 'medium' or 'high'

    @property
    def onnx_filename(self) -> str:
        return f"{self.id}.onnx"

    @property
    def json_filename(self) -> str:
        return f"{self.id}.onnx.json"

    def build_url(self, filename: str) -> str:
        return (
            # Pinned to an immutable commit SHA, matching the other Piper
            # download sites (engine installer, post-install).
            # The voice file is byte-identical to the old v1.0.0 tag (verified
            # by ETag), so this only removes the tag-vs-SHA inconsistency.
            "https://huggingface.co/rhasspy/piper-voices/resolve/"
            "b710b0ba0740da88dc36e1ab8fa6b310d43a3a48/"
            f"{self.url_lang}/{self.url_locale}/{self.url_voice}/"
            f"{self.url_quality}/{filename}"
        )


# A small hand-picked list of high quality voices. Keeping the catalogue
# short keeps the GUI dropdown clean and avoids the (very long) full list
# of locale variants offered by the upstream Piper project.
_PIPER_VOICES: list[_PiperVoiceSpec] = [
    _PiperVoiceSpec(
        id="fi_FI-harri-medium",
        display_name="Harri (suomi, mies)",
        language="fi",
        gender="male",
        url_lang="fi",
        url_locale="fi_FI",
        url_voice="harri",
        url_quality="medium",
    ),
    _PiperVoiceSpec(
        id="en_US-lessac-medium",
        display_name="Lessac (English US, female)",
        language="en",
        gender="female",
        url_lang="en",
        url_locale="en_US",
        url_voice="lessac",
        url_quality="medium",
    ),
    _PiperVoiceSpec(
        id="en_US-ryan-high",
        display_name="Ryan (English US, male)",
        language="en",
        gender="male",
        url_lang="en",
        url_locale="en_US",
        url_voice="ryan",
        url_quality="high",
    ),
    _PiperVoiceSpec(
        id="en_US-amy-medium",
        display_name="Amy (English US, female)",
        language="en",
        gender="female",
        url_lang="en",
        url_locale="en_US",
        url_voice="amy",
        url_quality="medium",
    ),
    _PiperVoiceSpec(
        id="en_US-danny-low",
        display_name="Danny (English US, male)",
        language="en",
        gender="male",
        url_lang="en",
        url_locale="en_US",
        url_voice="danny",
        url_quality="low",
    ),
    _PiperVoiceSpec(
        id="en_GB-alan-medium",
        display_name="Alan (English GB, male)",
        language="en",
        gender="male",
        url_lang="en",
        url_locale="en_GB",
        url_voice="alan",
        url_quality="medium",
    ),
    _PiperVoiceSpec(
        id="en_GB-alba-medium",
        display_name="Alba (English GB, female)",
        language="en",
        gender="female",
        url_lang="en",
        url_locale="en_GB",
        url_voice="alba",
        url_quality="medium",
    ),
    _PiperVoiceSpec(
        id="de_DE-thorsten-medium",
        display_name="Thorsten (Deutsch, männlich)",
        language="de",
        gender="male",
        url_lang="de",
        url_locale="de_DE",
        url_voice="thorsten",
        url_quality="medium",
    ),
    _PiperVoiceSpec(
        id="de_DE-eva_k-x_low",
        display_name="Eva (Deutsch, weiblich)",
        language="de",
        gender="female",
        url_lang="de",
        url_locale="de_DE",
        url_voice="eva_k",
        url_quality="x_low",
    ),
    _PiperVoiceSpec(
        id="de_DE-karlsson-low",
        display_name="Karlsson (Deutsch, männlich)",
        language="de",
        gender="male",
        url_lang="de",
        url_locale="de_DE",
        url_voice="karlsson",
        url_quality="low",
    ),
    _PiperVoiceSpec(
        id="de_DE-kerstin-low",
        display_name="Kerstin (Deutsch, weiblich)",
        language="de",
        gender="female",
        url_lang="de",
        url_locale="de_DE",
        url_voice="kerstin",
        url_quality="low",
    ),
    _PiperVoiceSpec(
        id="de_DE-ramona-low",
        display_name="Ramona (Deutsch, weiblich)",
        language="de",
        gender="female",
        url_lang="de",
        url_locale="de_DE",
        url_voice="ramona",
        url_quality="low",
    ),
    _PiperVoiceSpec(
        id="en_US-bryce-medium",
        display_name="Bryce (English US, male)",
        language="en",
        gender="male",
        url_lang="en",
        url_locale="en_US",
        url_voice="bryce",
        url_quality="medium",
    ),
    _PiperVoiceSpec(
        id="en_US-john-medium",
        display_name="John (English US, male)",
        language="en",
        gender="male",
        url_lang="en",
        url_locale="en_US",
        url_voice="john",
        url_quality="medium",
    ),
    _PiperVoiceSpec(
        id="en_US-kathleen-low",
        display_name="Kathleen (English US, female)",
        language="en",
        gender="female",
        url_lang="en",
        url_locale="en_US",
        url_voice="kathleen",
        url_quality="low",
    ),
    _PiperVoiceSpec(
        id="sv_SE-lisa-medium",
        display_name="Lisa (svenska, kvinna)",
        language="sv",
        gender="female",
        url_lang="sv",
        url_locale="sv_SE",
        url_voice="lisa",
        url_quality="medium",
    ),
    _PiperVoiceSpec(
        id="sv_SE-nst-medium",
        display_name="NST (svenska, man)",
        language="sv",
        gender="male",
        url_lang="sv",
        url_locale="sv_SE",
        url_voice="nst",
        url_quality="medium",
    ),
    _PiperVoiceSpec(
        id="fr_FR-gilles-low",
        display_name="Gilles (français, homme)",
        language="fr",
        gender="male",
        url_lang="fr",
        url_locale="fr_FR",
        url_voice="gilles",
        url_quality="low",
    ),
    _PiperVoiceSpec(
        id="fr_FR-siwis-medium",
        display_name="Siwis (français, femme)",
        language="fr",
        gender="female",
        url_lang="fr",
        url_locale="fr_FR",
        url_voice="siwis",
        url_quality="medium",
    ),
    _PiperVoiceSpec(
        id="fr_FR-mls_1840-low",
        display_name="MLS 1840 (français, homme)",
        language="fr",
        gender="male",
        url_lang="fr",
        url_locale="fr_FR",
        url_voice="mls_1840",
        url_quality="low",
    ),
    _PiperVoiceSpec(
        id="fr_FR-upmc-medium",
        display_name="UPMC (français, mixte)",
        language="fr",
        gender="neutral",
        url_lang="fr",
        url_locale="fr_FR",
        url_voice="upmc",
        url_quality="medium",
    ),
    _PiperVoiceSpec(
        id="fr_FR-tom-medium",
        display_name="Tom (français, homme)",
        language="fr",
        gender="male",
        url_lang="fr",
        url_locale="fr_FR",
        url_voice="tom",
        url_quality="medium",
    ),
    _PiperVoiceSpec(
        id="es_ES-sharvard-medium",
        display_name="Sharvard (español, mujer)",
        language="es",
        gender="female",
        url_lang="es",
        url_locale="es_ES",
        url_voice="sharvard",
        url_quality="medium",
    ),
    _PiperVoiceSpec(
        id="es_ES-davefx-medium",
        display_name="Davefx (español, hombre)",
        language="es",
        gender="male",
        url_lang="es",
        url_locale="es_ES",
        url_voice="davefx",
        url_quality="medium",
    ),
    _PiperVoiceSpec(
        id="es_ES-mls_9972-low",
        display_name="MLS 9972 (español, hombre)",
        language="es",
        gender="male",
        url_lang="es",
        url_locale="es_ES",
        url_voice="mls_9972",
        url_quality="low",
    ),
]

_VOICES_BY_ID: dict[str, _PiperVoiceSpec] = {v.id: v for v in _PIPER_VOICES}


# ---------------------------------------------------------------------------
# Model cache location
# ---------------------------------------------------------------------------


def _cache_dir() -> Path:
    """Directory where downloaded Piper voices are cached.

    Uses ~/.audiobookmaker/piper_voices to avoid a dependency on
    platformdirs. The directory is created on demand.
    """
    path = Path.home() / ".audiobookmaker" / "piper_voices"
    path.mkdir(parents=True, exist_ok=True)
    # Up to 3.24.x the Install button put the voice in a subfolder where this
    # engine never looked, and did not notice a download that was cut short.
    old = path / "fi_FI-harri-medium"
    if old.is_dir():
        shutil.rmtree(old, ignore_errors=True)
    return path


def _is_voice_cached(spec: _PiperVoiceSpec) -> bool:
    cache = _cache_dir()
    return (cache / spec.onnx_filename).exists() and (cache / spec.json_filename).exists()


def _download_file(
    url: str,
    destination: Path,
    progress_cb: Optional[ProgressCallback],
    label: str,
) -> None:
    """Download `url` to `destination` with optional progress reporting.

    Writes to a temporary file first and only moves it into place on
    success so a half-downloaded model never pollutes the cache.
    """
    for left in destination.parent.glob("*.part"):
        # From a download that ended together with the app.
        try:
            if time.time() - left.stat().st_mtime > 24 * 3600:
                left.unlink()
        except OSError:
            pass
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "AudiobookMaker/1.0"})
        # Voice files are ~60 MB over HuggingFace — 60 s is long enough for
        # a slow DSL line to establish the connection and start streaming,
        # but short enough that a dead CDN endpoint fails loud instead of
        # hanging the synthesis thread forever.
        with urllib.request.urlopen(req, timeout=60) as response:  # nosec B310 (https only)
            total = int(response.headers.get("Content-Length") or 0)
            tmp_fd, tmp_path = tempfile.mkstemp(
                prefix=destination.name, suffix=".part", dir=str(destination.parent)
            )
            os.close(tmp_fd)
            try:
                with open(tmp_path, "wb") as out:
                    downloaded = 0
                    told = 0.0
                    chunk_size = 1024 * 64
                    while True:
                        chunk = response.read(chunk_size)
                        if not chunk:
                            break
                        out.write(chunk)
                        downloaded += len(chunk)
                        # A call is also what notices Cancel. No numbers of
                        # its own: they would count as parts of the book.
                        if progress_cb and total and time.monotonic() - told > 0.5:
                            told = time.monotonic()
                            tens = 10 * (10 * downloaded // total)
                            progress_cb(0, 0, f"{label} {tens} %")
                if total and downloaded != total:
                    # A server that closes early raises nothing by itself.
                    raise RuntimeError(
                        f"The download of {destination.name} stopped at "
                        f"{downloaded} of {total} bytes. Try again.")
                os.replace(tmp_path, destination)
            finally:
                if os.path.exists(tmp_path):
                    os.unlink(tmp_path)
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Failed to download {url}: {exc}") from exc


def download_voice(
    voice_id: str,
    progress_cb: Optional[ProgressCallback] = None,
) -> None:
    """Download a Piper voice to the local cache.

    No-op if the voice is already cached.
    """
    spec = _VOICES_BY_ID.get(voice_id)
    if spec is None:
        raise ValueError(f"Unknown Piper voice id: {voice_id}")

    if _is_voice_cached(spec):
        return

    cache = _cache_dir()
    json_dest = cache / spec.json_filename
    onnx_dest = cache / spec.onnx_filename

    _download_file(
        spec.build_url(spec.json_filename),
        json_dest,
        progress_cb,
        f"Downloading voice: {spec.display_name} (config)",
    )
    _download_file(
        spec.build_url(spec.onnx_filename),
        onnx_dest,
        progress_cb,
        f"Downloading voice: {spec.display_name} (model)",
    )


# ---------------------------------------------------------------------------
# Engine
# ---------------------------------------------------------------------------


# Cache the piper-import verdict for the whole process. `import piper` drags in
# native single-phase-init extensions (numpy, onnxruntime) that can initialise
# only once per process; re-running the import on every check_status() call
# (startup probe of every engine, engine switch, preview, convert, listen,
# self-test) can turn one transient native-load failure into a sticky,
# whole-session "cannot load module more than once per process". Probe once,
# reuse the verdict.
_PIPER_IMPORT: Optional[tuple[bool, Optional[str]]] = None


def _short_path(folder: Path) -> str:
    """The 8.3 name of *folder*, or its own name where Windows has none."""
    import ctypes

    buffer = ctypes.create_unicode_buffer(1024)
    length = ctypes.windll.kernel32.GetShortPathNameW(str(folder), buffer, 1024)
    return buffer.value if 0 < length < 1024 else str(folder)


def _ascii_folder(folder: Path) -> Path:
    """*folder* under a name espeak-ng can open.

    espeak-ng opens its data with the ANSI file functions, and when that fails
    it ends the whole process: the app vanished at the first chunk when the
    Windows user name had an "ä" in it. Where the folder has no plain short
    name, its files are copied to a place that does not contain the user name.
    """
    if sys.platform != "win32" or str(folder).isascii():
        return folder
    short = _short_path(folder)
    if short.isascii():
        return Path(short)
    files = [p for p in folder.rglob("*") if p.is_file()]
    mark = f"{len(files)}-{sum(p.stat().st_size for p in files)}"
    root = Path(os.environ.get("PROGRAMDATA") or "C:/ProgramData") / "AudiobookMaker"
    target = root / f"{folder.name}-{mark}"
    if not target.is_dir():
        fresh = root / f"copy-{uuid.uuid4().hex}"
        try:
            shutil.copytree(folder, fresh)
            fresh.rename(target)
        except OSError:  # no room, no rights, or another run was first
            shutil.rmtree(fresh, ignore_errors=True)
    if not (str(target).isascii() and target.is_dir()):
        raise RuntimeError(
            "Piper cannot read its files in a folder with letters such as "
            f"\u00e4 or \u00f6 in its name: {folder}")
    return target


def _espeak_data_dir() -> Path:
    from piper.phonemize_espeak import ESPEAK_DATA_DIR

    return _ascii_folder(Path(ESPEAK_DATA_DIR))


def _probe_piper_import() -> tuple[bool, Optional[str]]:
    """Import the piper stack once and cache ``(ok, reason)``."""
    global _PIPER_IMPORT
    if _PIPER_IMPORT is None:
        try:
            # Loads numpy + onnxruntime at module level (NOT espeakbridge, which
            # piper imports lazily at synth time).
            from piper import PiperVoice  # noqa: F401
            _PIPER_IMPORT = (True, None)
        except ImportError as exc:
            _PIPER_IMPORT = (
                False,
                f"Piper import failed: {exc}. Try: pip install piper-tts",
            )
        except Exception as exc:  # noqa: BLE001
            _PIPER_IMPORT = (
                False,
                f"Piper load error: {type(exc).__name__}: {exc}",
            )
    return _PIPER_IMPORT


def _reset_piper_probe() -> None:
    """Clear the cached import verdict (tests re-probe with patched imports)."""
    global _PIPER_IMPORT
    _PIPER_IMPORT = None


@register_engine
class PiperTTSEngine(TTSEngine):
    """Offline CPU-only Piper neural TTS."""

    id = "piper"
    display_name = "Piper (offline, better quality, no GPU needed)"
    description = (
        "Offline neural TTS that runs on CPU. Voice models "
        "(~60 MB each) are downloaded on first use."
    )
    requires_gpu = False
    requires_internet = False  # only when downloading a new voice
    supports_voice_cloning = False

    # --------------------------------------------------------------------- #
    # Status
    # --------------------------------------------------------------------- #

    def check_status(self) -> EngineStatus:
        # Probe the import once per process (see _probe_piper_import). Repeatedly
        # force-re-importing here is what made a single native-load failure stick
        # for the whole session.
        ok, reason = _probe_piper_import()
        if not ok:
            return EngineStatus(available=False, reason=reason)

        # If at least one voice is cached, we're fully ready; otherwise the
        # GUI should show a 'Download voices' button.
        any_cached = any(_is_voice_cached(spec) for spec in _PIPER_VOICES)
        if not any_cached:
            return EngineStatus(
                available=True,
                needs_download=True,
                reason="No Piper voices downloaded yet.",
            )
        return EngineStatus(available=True)

    # --------------------------------------------------------------------- #
    # Voices
    # --------------------------------------------------------------------- #

    def supported_languages(self) -> set[str]:
        # Piper's voice catalogue includes de/sv/etc. but we only expose
        # fi and en in the UI per the Phase 2 design — every language we
        # advertise must have a working voice here.
        return {"fi", "en"}

    def list_voices(self, language: str) -> list[Voice]:
        return [
            Voice(
                id=spec.id,
                display_name=spec.display_name,
                language=spec.language,
                gender=spec.gender,
            )
            for spec in _PIPER_VOICES
            if spec.language == language
        ]

    def default_voice(self, language: str) -> Optional[str]:
        for spec in _PIPER_VOICES:
            if spec.language == language:
                return spec.id
        return None

    # --------------------------------------------------------------------- #
    # Synthesis
    # --------------------------------------------------------------------- #

    def synthesize(
        self,
        text: str,
        output_path: str,
        voice_id: str,
        language: str,
        progress_cb: Optional[ProgressCallback] = None,
        reference_audio: Optional[str] = None,
        voice_description: Optional[str] = None,
        rate: Optional[str] = None,
    ) -> None:
        # Piper does not support voice cloning, voice description, or speed
        # control via rate; all three parameters are silently ignored for
        # interface compatibility.
        if not text or not text.strip():
            raise ValueError("Cannot synthesize empty text.")

        if not voice_id:
            voice_id = self.default_voice(language) or ""
        spec = _VOICES_BY_ID.get(voice_id)
        if spec is None:
            raise ValueError(f"Unknown Piper voice id: {voice_id}")

        # Lazy import so the main app does not load onnxruntime at startup.
        from piper import PiperVoice

        # Ensure the voice is cached.
        if not _is_voice_cached(spec):
            if progress_cb:
                progress_cb(0, 0, f"Downloading voice: {spec.display_name}...")
            download_voice(spec.id, progress_cb)

        cache = _cache_dir()
        model_path = cache / spec.onnx_filename
        config_path = cache / spec.json_filename

        voice = PiperVoice.load(
            str(model_path), config_path=str(config_path),
            espeak_data_dir=str(_espeak_data_dir()))

        # Normalize before chunking so Finnish years, §-citations, acronyms,
        # etc. are spoken correctly on this engine too — the same chokepoint
        # every engine uses (see docs/CONVENTIONS.md "Text normalization").
        text = normalize_text(text, language)
        chunks = split_text_into_chunks(text)
        if not chunks:
            raise ValueError("Text produced no chunks after splitting.")

        with tempfile.TemporaryDirectory(prefix="piper_") as tmp_dir:
            chunk_paths: list[str] = []
            total = len(chunks)
            for i, chunk in enumerate(chunks):
                if progress_cb:
                    progress_cb(i, total, f"Synthesizing chunk {i + 1}/{total}...")
                chunk_path = os.path.join(tmp_dir, f"chunk_{i:04d}.wav")
                import wave

                with wave.open(chunk_path, "wb") as wav_file:
                    voice.synthesize_wav(chunk, wav_file)
                chunk_paths.append(chunk_path)

            if progress_cb:
                progress_cb(total, total, "Joining the audio files...")
            combine_audio_files(chunk_paths, output_path)
