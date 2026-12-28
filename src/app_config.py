"""User-preferences persistence for AudiobookMaker.

Stores the last-used engine, voice, language, and speed choices in a
small JSON file under ~/.audiobookmaker/config.json so the GUI can
remember them between sessions.

Named app_config instead of config to avoid shadowing piper.config.
"""

from __future__ import annotations

import json
import locale
import os
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any


def _default_language_from_locale() -> str:
    """Return 'fi' if the system locale is Finnish, else 'en'.

    Used as the Kieli fallback on first run (when the persisted config
    has an empty language). Wrapped in try/except because
    locale.getdefaultlocale() can return (None, None) on stripped
    containers and occasionally raises on older macOS builds.
    """
    try:
        lang = locale.getdefaultlocale()[0] or ""
    except Exception:
        return "en"
    if lang.lower().startswith("fi"):
        return "fi"
    return "en"


CONFIG_DIR = Path.home() / ".audiobookmaker"
CONFIG_FILE = CONFIG_DIR / "config.json"


@dataclass
class UserConfig:
    """Persisted GUI preferences."""

    engine_id: str = "edge"
    """Which TTS engine the user last selected."""

    language: str = ""
    """Short language code of the last selected language.
    Empty string means auto-detect from system locale on first run
    (Finnish if the system locale starts with 'fi', English otherwise)."""

    voice_id: str = ""
    """Engine-specific voice id (may be empty = use engine default)."""

    speed: str = "+0%"
    """edge-tts style speed adjustment string."""

    reference_audio: str = ""
    """Path to a reference audio file for cloning engines, if any."""

    voice_description: str = ""
    """Free-text description of the desired voice for engines that
    support it (e.g. VoxCPM2). Ignored by engines that don't."""

    chunk_chars: int = 300
    """Length of the parts Chatterbox makes, 100 to 450 characters."""

    input_mode: str = "pdf"
    """Last used input mode: 'pdf' or 'text'."""

    output_dir: str = ""
    """Folder chosen with Save to. Empty = the app's own output folder."""

    output_mode: str = "single"
    """Output mode: 'single' (one MP3) or 'chapters' (per chapter)."""

    log_panel_visible: bool = True
    """Whether the log panel is visible (shown by default)."""

    ui_language: str = ""
    """UI display language: 'fi' (Finnish) or 'en' (English).
    Empty string means auto-detect from system locale on first run."""


# What the app can work with. Anything else in the file counts as "not set":
# an unknown interface language used to stop the app from starting.
_VALID_VALUES = {
    "language": re.compile(r"|[a-z]{2,3}"),
    "speed": re.compile(r"[+-]\d+%"),
    "input_mode": re.compile(r"pdf|text"),
    "output_mode": re.compile(r"single|chapters"),
    "ui_language": re.compile(r"|fi|en"),
}


def is_valid(key: str, value: object) -> bool:
    """Can the app use *value* for the setting *key*?"""
    default = UserConfig.__dataclass_fields__[key].default
    if type(value) is not type(default):
        return False
    if key == "chunk_chars":
        return 100 <= value <= 450  # type: ignore[operator]
    pattern = _VALID_VALUES.get(key)
    return pattern is None or pattern.fullmatch(value) is not None  # type: ignore[arg-type]


def _read_file() -> dict[str, Any]:
    """Return the settings file's content. Raises ValueError or OSError."""
    # utf-8-sig: Notepad and PowerShell may put a mark at the start.
    raw = json.loads(CONFIG_FILE.read_text(encoding="utf-8-sig"))
    if not isinstance(raw, dict):
        raise ValueError("the file does not hold a JSON object")
    return raw


def file_problem() -> str:
    """Say why the settings file cannot be read, or "" when it is fine."""
    if not CONFIG_FILE.exists():
        return ""
    try:
        _read_file()
    except (OSError, ValueError) as exc:
        return str(exc)
    return ""


def load() -> UserConfig:
    """Load user config from disk, or return defaults if missing/broken."""
    if not CONFIG_FILE.exists():
        return UserConfig()
    try:
        raw = _read_file()
    except (OSError, ValueError):
        return UserConfig()

    # Only accept keys that match the dataclass fields — ignore any legacy
    # entries so a stale config file can't crash the app.
    allowed = set(UserConfig.__dataclass_fields__.keys())
    filtered = {k: v for k, v in raw.items() if k in allowed and is_valid(k, v)}

    # Normalise legacy engine ids (e.g. ``chatterbox_fi`` → ``chatterbox_grandmom``)
    # on read so the rest of the app only ever sees canonical names. The
    # registry alias keeps queries working either way, but writing the
    # canonical form back to disk on the next save drains the legacy
    # value out of user files without manual migration.
    if "engine_id" in filtered:
        from src.tts_base import canonical_engine_id
        filtered["engine_id"] = canonical_engine_id(filtered["engine_id"])

    return UserConfig(**filtered)


def save(config: UserConfig) -> bool:
    """Persist user config to disk. Return False when it could not be written.

    A file that cannot be read is kept as ``config.json.bak``: it may only
    have a typo, and the settings in it are otherwise lost.
    """
    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        if file_problem():
            os.replace(CONFIG_FILE, CONFIG_FILE.with_name("config.json.bak"))
        CONFIG_FILE.write_text(
            json.dumps(asdict(config), indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
    except OSError:
        # Persistence is best-effort; don't crash the GUI if the home
        # directory is unwritable for some reason.
        return False
    return True
