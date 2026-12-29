"""Shared helpers for the AudiobookMaker CLI.

Keeps argparse boilerplate, config-precedence resolution, exit codes,
and ProgressEvent formatting in one place so every subcommand module
stays thin.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from pathlib import Path
from typing import Optional

from src.launcher_bridge import ProgressEvent

# ---------------------------------------------------------------------------
# Exit codes (documented in --help)
# ---------------------------------------------------------------------------

EXIT_OK = 0
EXIT_BAD_INPUT = 1
EXIT_MISSING_DEP = 2
EXIT_CANCELLED = 3
EXIT_RUNTIME = 4
EXIT_INTERNAL = 5

# ---------------------------------------------------------------------------
# Stdin support — shared by convert and sample
# ---------------------------------------------------------------------------

STDIN_INPUT_FORMATS = ("pdf", "epub", "txt", "docx")
"""File formats acceptable for the ``-`` (stdin) sentinel on convert/sample."""

OUTPUT_MODE_CHOICES = ("single", "per-chapter")
"""Accepted values for ``--output-mode`` on convert and sample.

- ``single``      — one combined MP3 (the legacy default).
- ``per-chapter`` — one MP3 per chapter in an output directory.
                    Currently only Edge-TTS supports this mode.

The config file stores these as ``"single"`` / ``"chapters"``; this module
normalises on read (``"chapters"`` → ``"per-chapter"``) so the CLI and
config stay consistent.
"""

# ---------------------------------------------------------------------------
# --overwrite mode — shared by convert and sample
# ---------------------------------------------------------------------------

OVERWRITE_CHOICES = ("replace", "skip", "fresh")
"""Accepted values for ``--overwrite`` on convert and sample.

- ``replace`` (default) — current behaviour: overwrite an existing output
  file, reuse cached chunks. Preserves existing scripts.
- ``skip``    — if the final output file already exists, exit 0 immediately
  without synthesizing. Useful in batch loops.
- ``fresh``   — delete the chunked cache directory before starting so the
  run begins clean; overwrite the output file if it exists.
"""

# ---------------------------------------------------------------------------
# Config precedence: CLI flag > env var > config.json > default
# ---------------------------------------------------------------------------

# Env var names per flag:
#   --engine              AUDIOBOOKMAKER_ENGINE
#   --language            AUDIOBOOKMAKER_LANGUAGE
#   --voice               AUDIOBOOKMAKER_VOICE
#   --output              AUDIOBOOKMAKER_OUTPUT
#   --speed               AUDIOBOOKMAKER_SPEED
#   --voice-description   AUDIOBOOKMAKER_VOICE_DESCRIPTION

# Speed keyword → edge-tts rate string mapping (same values as the GUI).
SPEED_KEYWORD_TO_RATE: dict[str, str] = {
    "slow":   "-25%",
    "normal": "+0%",
    "fast":   "+25%",
    "xfast":  "+50%",
}

# Accepted format for a raw rate string in the config / env var: an
# optional ``+`` or ``-`` sign, one or more digits, and a trailing ``%``.
# Matches edge-tts's documented rate parameter shape. Anything else is
# treated as malformed and the call site falls back to "+0%".
import re as _re
_RATE_PATTERN = _re.compile(r"^[+-]?\d+%$")  # the sign is added when missing


def sanitize_rate(raw: Optional[str], *, default: str = "+0%") -> str:
    """Return ``raw`` if it matches the edge-tts rate format, else
    ``default``.

    Used to defend against a corrupt config file or a hand-edited env
    var carrying a bogus rate value (e.g. ``"bogus"`` or ``"fast"``).
    Both would otherwise be passed straight through to the engine,
    which would surface an opaque error mid-synthesis.

    ``None`` and the empty string return ``default`` with no warning;
    they're the natural "field absent" sentinel from the config layer.
    A non-empty string that fails the regex returns ``default`` — the
    caller is responsible for logging the substitution if it wants to.
    """
    if raw is None or raw == "":
        return default
    if _RATE_PATTERN.match(raw):
        return raw if raw[0] in "+-" else f"+{raw}"  # edge-tts wants the sign
    return default


def resolve_str(
    flag_value: Optional[str],
    env_key: str,
    config_value: str,
    default: str = "",
) -> str:
    """Return the highest-priority non-empty value.

    Priority: CLI flag > environment variable > persisted config > default.
    """
    if flag_value is not None and flag_value != "":
        return flag_value
    env = os.environ.get(env_key, "")
    if env:
        return env
    if config_value:
        return config_value
    return default


def default_language() -> str:
    """The language when none was chosen: the app's own first-run default."""
    from src.app_config import _default_language_from_locale
    return _default_language_from_locale()


def saved_voice(engine: object, voice_id: object, language: str) -> Optional[str]:
    """The app's saved voice, if *engine* has it in *language*.

    The app saves a voice on every run. It belongs to one engine and one
    language: reading an English book with it after ``--language en`` gave a
    Finnish voice, and another engine refused it.
    """
    if not isinstance(voice_id, str) or not voice_id:
        return None
    if voice_id.startswith(VOICE_PACK_PREFIX):
        if not getattr(engine, "uses_subprocess", False):
            return None
        made_for = _pack_language(voice_id.removeprefix(VOICE_PACK_PREFIX))
        # The app, too, lists a pack only for its own language. One that is
        # gone is returned, so that the caller can say so.
        return voice_id if made_for in ("", language) else None
    try:
        known = {voice.id for voice in engine.list_voices(language)}  # type: ignore[attr-defined]
    except Exception:
        return None
    return voice_id if voice_id in known else None


VOICE_PACK_PREFIX = "voicepack:"


def _pack_language(name: str) -> str:
    """The language of an installed voice pack, "" when it has none or the
    pack cannot be read."""
    from src.cli.packs import _resolve_pack_dir
    from src.voice_pack import load_pack

    folder = _resolve_pack_dir(name)
    if folder is None or not folder.is_dir():
        return ""
    try:
        return normalize_language(load_pack(folder).meta.language or "")
    except Exception:
        return ""


def is_voice_of(engine: object, voice_id: str) -> bool:
    """Does *engine* have the voice in any language?"""
    try:
        languages = {"fi", "en"} | set(engine.supported_languages())  # type: ignore[attr-defined]
        return any(voice.id == voice_id for language in languages
                   for voice in engine.list_voices(language))  # type: ignore[attr-defined]
    except Exception:
        return True  # no way to tell


def missing_module_hint(exc: BaseException) -> str:
    """How to get a Python package that is missing, "" for other errors."""
    if isinstance(exc, ModuleNotFoundError) and not getattr(sys, "frozen", False):
        return ("\nInstall the packages the app needs with "
                "'pip install -r requirements.txt'.")
    return ""


def normalize_language(raw: str) -> str:
    """"EN" and "en-US" are both "en"."""
    return raw.strip().lower().replace("_", "-").split("-")[0]


def language_problem(engine: object, language: str) -> str:
    """Say that *engine* cannot read *language*, or return ""."""
    try:
        if language in engine.supported_languages():  # type: ignore[attr-defined]
            return ""
        voices = engine.list_voices(language)  # type: ignore[attr-defined]
    except Exception:
        return ""
    if voices == []:
        return (f"engine '{getattr(engine, 'id', '')}' has no voice for the "
                f"language '{language}'. Use a code such as fi or en.")
    return ""


def resolve_voice_pack(
    raw: str, *, installed: bool = False,
) -> tuple[Optional[str], str]:
    """Return ``(pack folder, "")``, or ``(None, message)`` when unusable.

    *raw* is a folder, or the name that ``packs list`` shows. An installed
    pack comes first: the current folder may hold the recordings it was made
    from under the same name. With *installed*, only such a pack will do.
    """
    from src.cli.packs import _resolve_pack_dir
    from src.voice_pack import load_pack

    known = None if "/" in raw or "\\" in raw else _resolve_pack_dir(raw)
    if known is not None and known.is_dir():
        folder = known
    else:
        folder = Path(raw).expanduser()
        if not installed and folder.is_file():
            return None, (
                f"{raw} is a file. Install it first with 'packs import', then "
                "use its name.")
        if installed or not folder.is_dir():
            return None, (
                f"voice pack not found: {raw}. "
                "'packs list' shows the installed ones.")
    try:
        load_pack(folder)
    except Exception as exc:
        return None, f"voice pack {raw} cannot be used: {exc}"
    return str(folder), ""


# Letters typed in a Nordic or Western European console, outside ASCII.
_CONSOLE_LETTERS = frozenset("äöåÄÖÅéÉüÜ")


def decode_piped_text(data: bytes) -> str:
    """Decode text from a pipe: UTF-8, the console's own code page, or cp1252.

    Typed text comes in the console's code page. ``type book.txt`` passes the
    bytes of the file through, and an ANSI file is cp1252. The console's page
    is right when it gives nothing but ordinary letters.
    """
    for bom, encoding in ((b"\xef\xbb\xbf", "utf-8-sig"),
                          (b"\xff\xfe", "utf-16"), (b"\xfe\xff", "utf-16")):
        if data.startswith(bom):
            return data.decode(encoding, errors="replace")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        pass
    if sys.platform == "win32":
        try:
            import ctypes
            page = ctypes.windll.kernel32.GetConsoleCP()
            typed = data.decode(f"cp{page}")
            if all(c.isascii() or c in _CONSOLE_LETTERS for c in typed):
                return typed
        except (LookupError, UnicodeDecodeError, AttributeError, OSError):
            pass
    return data.decode("cp1252", errors="replace")


def warn_about_lost_letters(text: str) -> None:
    """Windows PowerShell pipes every ä and ö as a question mark."""
    words = _re.sub(r"\S*(?:://|www\.)\S*", "", text)
    if "\ufffd" in text or _re.search(
            r"[a-zåäö]\?[a-zåäö]|(?:^|\s)\?[a-zåäö]", words):
        print("Warning: some letters were probably lost on the way in. In "
              "PowerShell, pass the file's path instead of piping it.",
              file=sys.stderr)


def normalize_output_mode(raw: str) -> str:
    """Normalise an output-mode value to a CLI-canonical string.

    The config file may store ``"chapters"`` (the legacy GUI value); the CLI
    uses ``"per-chapter"`` externally.  Any other value is returned unchanged
    so argparse can reject it via ``choices=``.
    """
    if raw == "chapters":
        return "per-chapter"
    return raw


# ---------------------------------------------------------------------------
# Argparse helpers — the five standard flags used by convert/sample
# ---------------------------------------------------------------------------


def add_common_synthesis_flags(parser: argparse.ArgumentParser) -> None:
    """Add --engine, --language, --voice, --output, --speed, --voice-description to a parser.

    These flags have identical semantics across convert, sample, and
    preview. Each flag documents its env-var override and default so
    --help is the contract.
    """
    parser.add_argument(
        "--engine",
        metavar="ID",
        default=None,
        help=(
            "TTS engine to use (e.g. edge, piper, chatterbox_grandmom). "
            "Default from config; fallback: edge. "
            "Env: AUDIOBOOKMAKER_ENGINE."
        ),
    )
    parser.add_argument(
        "--language",
        metavar="LANG",
        default=None,
        help=(
            "Language code (e.g. fi, en). The Language picker in the GUI "
            "exposes fi + en; other codes route through to the engine, "
            "which will reject anything it doesn't speak. "
            "Default from config; fallback: auto-detect from locale. "
            "Env: AUDIOBOOKMAKER_LANGUAGE."
        ),
    )
    parser.add_argument(
        "--voice",
        metavar="ID",
        default=None,
        help=(
            "Voice id (engine-specific). "
            "Default: engine's default voice for the chosen language. "
            "Env: AUDIOBOOKMAKER_VOICE."
        ),
    )
    parser.add_argument(
        "--output",
        metavar="PATH",
        default=None,
        help=(
            "Output MP3 path. "
            "With --output-mode per-chapter this is a directory that receives "
            "one MP3 per chapter; with the default --output-mode single it is "
            "a single MP3 file. "
            "Default: <output_dir>/<book-stem>.mp3. "
            "Env: AUDIOBOOKMAKER_OUTPUT."
        ),
    )
    parser.add_argument(
        "--speed",
        metavar="KEYWORD",
        choices=list(SPEED_KEYWORD_TO_RATE.keys()),
        default=None,
        help=(
            "Playback speed. One of: slow (-25%%), normal (+0%%), fast (+25%%), "
            "xfast (+50%%). Engines that do not support speed control ignore "
            "this flag. Default from config (GUI Speed setting); fallback: normal. "
            "Env: AUDIOBOOKMAKER_SPEED."
        ),
    )
    parser.add_argument(
        "--voice-description",
        metavar="TEXT",
        default=None,
        help=(
            "Free-text voice style prompt for engines that support it "
            "(e.g. 'a warm baritone elderly male voice'). Ignored by engines "
            "that do not support voice descriptions. "
            "Default from config (GUI Voice style field). "
            "Env: AUDIOBOOKMAKER_VOICE_DESCRIPTION."
        ),
    )


def add_synthesis_output_mode_flag(parser: argparse.ArgumentParser) -> None:
    """Add ``--output-mode`` to a convert/sample parser.

    Separate from :func:`add_output_mode_flags` (which adds ``--json`` /
    ``--quiet``) to avoid a naming collision — "output mode" in the CLI
    context refers to two different concepts.
    """
    parser.add_argument(
        "--output-mode",
        dest="output_mode",
        metavar="MODE",
        choices=list(OUTPUT_MODE_CHOICES),
        default=None,
        help=(
            "Output mode: 'single' (one combined MP3) or 'per-chapter' "
            "(one MP3 per chapter in a directory). "
            "Per-chapter is currently only supported with the Edge-TTS engine. "
            "Default from config; fallback: single. "
            "Env: AUDIOBOOKMAKER_OUTPUT_MODE."
        ),
    )


def add_output_mode_flags(
    parser: argparse.ArgumentParser,
    *,
    json_help: str = "Emit one JSON object per line (NDJSON).",
    quiet_help: str = "Suppress progress; print only the final result.",
) -> None:
    """Add --json / -j and --quiet / -q output mode flags to a parser.

    Each subcommand passes ``json_help`` and ``quiet_help`` that describe
    its own output shape so --help is accurate for every leaf command.
    The defaults are intentionally generic and should not be used without
    per-subcommand overrides. Short flags (``-j`` / ``-q``) are accepted
    in addition to the long forms for command-line ergonomics.
    """
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--json", "-j",
        action="store_true",
        default=False,
        help=json_help,
    )
    group.add_argument(
        "--quiet", "-q",
        action="store_true",
        default=False,
        help=quiet_help,
    )


# ---------------------------------------------------------------------------
# ProgressEvent → stdout printer
# ---------------------------------------------------------------------------


def print_event(event: ProgressEvent, *, json_mode: bool, quiet: bool) -> None:
    """Print a ProgressEvent to stdout according to the active output mode.

    - json_mode: emit one JSON object per line (machine-readable).
    - quiet: suppress all output except the final path (done/error events).
    - default: human-readable, one line per meaningful event.
    """
    if json_mode:
        # Emit every field as a flat JSON object.
        obj = {
            "kind": event.kind,
            "raw_line": event.raw_line,
            "output_path": event.output_path,
            "total_done": event.total_done,
            "total_chunks": event.total_chunks,
            "chapter_idx": event.chapter_idx,
            "chapter_total": event.chapter_total,
            "chunk_idx": event.chunk_idx,
            "chunk_total": event.chunk_total,
            "elapsed_s": event.elapsed_s,
            "eta_s": event.eta_s,
            "rtf": event.rtf,
            "returncode": event.returncode,
            "text": event.text,
        }
        print(json.dumps(obj), flush=True)
        return

    if quiet:
        if event.kind == "done" and event.output_path:
            print(event.output_path, flush=True)
        elif event.kind == "error":
            print(f"Error: {event.raw_line}", file=sys.stderr, flush=True)
        elif event.kind == "chunk_skipped" or (
                event.kind == "log" and "[warn]" in (event.raw_line or "")):
            # Missing speech is no progress message.
            print(event.raw_line, file=sys.stderr, flush=True)
        elif event.kind == "exit" and event.returncode not in (0, None):
            print(f"Process exited with code {event.returncode}",
                  file=sys.stderr, flush=True)
        elif event.kind == "setup_cached":
            # Resuming from cache — emit to stderr so script users know
            # the fast progress is a cache hit, not a first run.
            cached = event.total_done
            total = event.total_chunks
            if total:
                print(f"Resuming: {cached}/{total} chunks already cached",
                      file=sys.stderr, flush=True)
            else:
                print(f"Resuming: {event.raw_line}", file=sys.stderr, flush=True)
        elif event.kind == "setup_total":
            # Total chunk count — emit to stderr so script users see the job size.
            total = event.total_chunks
            if total:
                print(f"Total: {total} chunks", file=sys.stderr, flush=True)
            else:
                print(f"Total: {event.raw_line}", file=sys.stderr, flush=True)
        return

    # Human-readable mode.
    if event.kind == "log":
        print(event.raw_line, flush=True)
    elif event.kind == "chunk":
        if event.total_chunks:
            pct = int(100 * event.total_done / event.total_chunks)
            print(
                f"  [{pct:3d}%] chunk {event.total_done}/{event.total_chunks}"
                + (f"  {event.raw_line}" if event.raw_line else ""),
                flush=True,
            )
        else:
            print(f"  chunk {event.chunk_idx}/{event.chunk_total}", flush=True)
    elif event.kind == "done":
        path = event.output_path or ""
        print(f"Done: {path}", flush=True)
    elif event.kind == "error":
        print(f"Error: {event.raw_line}", file=sys.stderr, flush=True)
    elif event.kind in ("chapter_start", "chapter_done", "full_done", "setup_total", "setup_cached"):
        print(event.raw_line, flush=True)
    elif event.kind == "exit":
        # Subprocess exit — only surface if non-zero.
        if event.returncode not in (0, None):
            print(f"Process exited with code {event.returncode}", file=sys.stderr, flush=True)
    # signal, and other unknown kinds: print the raw line if non-empty.
    elif event.raw_line:
        print(event.raw_line, flush=True)


# ---------------------------------------------------------------------------
# Resolve runner script path (same logic the GUI uses)
# ---------------------------------------------------------------------------


def app_root() -> Path:
    """Return the repo/app root (where scripts/ lives)."""
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return Path(sys._MEIPASS)
    return Path(__file__).resolve().parent.parent.parent


def runner_script_path() -> Path:
    """Return the path to generate_chatterbox_audiobook.py.

    TODO(cli-frozen-build): when the standalone audiobookmaker_cli.spec
    ships, verify that scripts/generate_chatterbox_audiobook.py is in
    that bundle's datas list or this lookup will fail at runtime in
    installed-binary mode. The GUI's spec already includes it; the
    CLI's future spec must too.
    """
    root = app_root()
    return root / "scripts" / "generate_chatterbox_audiobook.py"


def materialize_stdin_to_tempfile(
    fmt: str,
) -> tuple[Optional[str], Optional[int], Optional[str]]:
    """Read ``sys.stdin.buffer`` into a tempfile under ``.local/scratch/``.

    The caller is responsible for checking ``sys.stdin.isatty()`` and
    presenting the appropriate user-facing error message *before*
    calling this helper — that error message differs per subcommand
    and so lives at the call site.

    Returns ``(tempfile_path, None, None)`` on success, or
    ``(None, exit_code, error_message)`` on failure. The caller is
    responsible for cleanup via :func:`cleanup_stdin_tempfile` once the
    consuming subcommand finishes (success or failure).

    Raises :class:`AssertionError` if ``fmt`` is not one of
    :data:`STDIN_INPUT_FORMATS` — the CLI surface already enforces this
    via argparse ``choices=``, but the assertion localizes the failure
    for any future Python-level caller that bypasses argparse.
    """
    assert fmt in STDIN_INPUT_FORMATS, (
        f"unsupported stdin format {fmt!r}; expected one of {STDIN_INPUT_FORMATS}"
    )
    scratch_dir = app_root() / ".local" / "scratch"
    try:
        scratch_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return None, EXIT_INTERNAL, f"cannot create scratch directory: {exc}"

    try:
        data = sys.stdin.buffer.read()
    except Exception as exc:
        return None, EXIT_BAD_INPUT, f"reading from stdin: {exc}"
    if fmt == "txt":
        text = decode_piped_text(data)
        warn_about_lost_letters(text)
        data = text.encode("utf-8")

    # Named after the content: the output file and the chunk cache take their
    # name from it, so the same text can go on after an interrupted run.
    digest = hashlib.sha256(data).hexdigest()[:12]
    tmp_path = str(scratch_dir / f"stdin_{digest}.{fmt}")

    try:
        with open(tmp_path, "wb") as fh:
            fh.write(data)
    except OSError as exc:
        return None, EXIT_INTERNAL, f"writing stdin to tempfile: {exc}"

    return tmp_path, None, None


def cleanup_stdin_tempfile(path: Optional[str]) -> None:
    """Best-effort delete of a tempfile produced by
    :func:`materialize_stdin_to_tempfile`.

    Safe to call with ``None`` (no-op) or with a path that no longer
    exists. Any error during deletion is swallowed — leaving a stale
    tempfile is preferable to masking the real failure that brought us
    to the ``finally`` block.
    """
    if path is None:
        return
    try:
        Path(path).unlink(missing_ok=True)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Windows MAX_PATH guard
# ---------------------------------------------------------------------------

_WINDOWS_PATH_WARN_THRESHOLD = 250
"""Warn when a resolved path on Windows exceeds this many characters.

Windows MAX_PATH is 260.  We warn at 250 to leave headroom for suffixes
that synthesis code appends (e.g. ``.tmp``, chapter index digits).
Output-path checking is a future follow-up — this helper covers the
input side via :func:`validate_input_path`.
"""


def _warn_if_long_windows_path(path: Path, label: str) -> None:
    """Print a stderr warning when running on Windows and *path* is long.

    Emits a single warning line when all of the following are true:

    - ``sys.platform == "win32"``
    - The resolved path string is longer than
      :data:`_WINDOWS_PATH_WARN_THRESHOLD` characters.

    The warning is non-fatal — callers decide whether to abort or
    continue.  The *label* argument (e.g. ``"input"`` or ``"output"``)
    appears in the warning so multi-path callers can distinguish which
    path triggered it.

    Note: output-path length checking is deferred to a follow-up; only
    the input side is wired up here.
    """
    if sys.platform != "win32":
        return
    path_str = str(path)
    if len(path_str) > _WINDOWS_PATH_WARN_THRESHOLD:
        print(
            f"Warning: {label} path is {len(path_str)} characters long "
            f"(Windows MAX_PATH is 260). I/O may fail on deeply-nested paths. "
            f"Consider enabling long-path support or moving the file closer to "
            f"the drive root.",
            file=sys.stderr,
            flush=True,
        )


def validate_input_path(path: str) -> tuple[int, str]:
    """Validate that ``path`` exists and has a supported book extension.

    Expands a leading ``~`` before the existence check so callers that
    pass ``~/books/foo.epub`` (Makefile, cron, subprocess.run with
    shell=False) get the same behaviour as an absolute path.

    Emits a stderr warning via :func:`_warn_if_long_windows_path` when
    the resolved path exceeds :data:`_WINDOWS_PATH_WARN_THRESHOLD`
    characters on Windows.  The warning is non-fatal.

    Returns ``(EXIT_OK, '')`` if valid, or ``(EXIT_BAD_INPUT, message)``
    if invalid. Shared by convert and sample so the validation rules
    stay in one place.
    """
    resolved = Path(path).expanduser()
    _warn_if_long_windows_path(resolved, "input")
    if not resolved.exists():
        return EXIT_BAD_INPUT, f"input file not found: {resolved}"
    ext = resolved.suffix.lower()
    if ext not in (".pdf", ".epub", ".txt", ".docx"):
        return (
            EXIT_BAD_INPUT,
            f"unsupported file type '{ext}'. "
            "Supported formats: .pdf, .epub, .txt, .docx",
        )
    return EXIT_OK, ""
