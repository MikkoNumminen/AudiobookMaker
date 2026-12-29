"""Persistent diagnostic logging + crash capture for the GUI.

The GUI historically configured no Python logging, so every
``logging.getLogger(__name__)`` call vanished in the frozen windowed ``.exe``
and the on-screen log was lost the moment the window closed. There was no way
for a user to hand a developer a record of a failed run.

This installs a rotating file handler on the root logger (so every module
logger lands on disk) plus ``sys.excepthook`` / ``threading.excepthook`` so
uncaught crashes are captured too. The log lives in the per-user data dir
(``~/.audiobookmaker/logs/``) — the same root as ``config.json`` — so it is
writable and stable in BOTH dev and frozen mode, with no ``sys._MEIPASS`` trap
and no install-dir pollution. The "Save error log" button exports it.

Everything here is best-effort: diagnostics must never crash app startup, so a
failure to set up logging degrades to a no-op.
"""
from __future__ import annotations

import contextlib
import logging
import os
import sys
import threading
from logging.handlers import RotatingFileHandler
from pathlib import Path

from src.app_config import CONFIG_DIR


def _default_log_dir() -> Path:
    """Production location of the diagnostic log directory.

    Under the per-user config dir (the same root as ``config.json``) so it is
    writable and stable in BOTH dev and frozen mode, with no ``sys._MEIPASS``
    trap and no install-dir pollution. Factored out as a named seam so this
    default stays explicitly testable even when the test suite redirects the
    live ``LOG_DIR`` / ``LOG_FILE`` globals to a throwaway dir for isolation.
    """
    return CONFIG_DIR / "logs"


LOG_DIR = _default_log_dir()
LOG_FILE = LOG_DIR / "audiobookmaker.log"

_HANDLER_NAME = "audiobookmaker-file"
_LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
_MAX_BYTES = 2_000_000
_BACKUP_COUNT = 3

# Module logger the GUI tee + crash hooks write through. Lines mirrored from the
# on-screen log land here; the root file handler renders them to disk.
_gui_log = logging.getLogger("audiobookmaker.gui")
_crash_log = logging.getLogger("audiobookmaker.crash")

_LEVELS = {
    "error": logging.ERROR,
    "warning": logging.WARNING,
    "success": logging.INFO,
    "info": logging.INFO,
}

_installed = False


class _SharedLogHandler(RotatingFileHandler):
    """Goes on in the same file while another window has it open.

    Windows does not let the file be renamed then. The base class has moved
    the older logs by that time, and drops the line; and it does so again for
    every line after it, until no older log is left.
    """

    def doRollover(self) -> None:  # noqa: N802 - the base class's name
        if self.stream:
            self.stream.close()
            self.stream = None  # type: ignore[assignment]
        aside = f"{self.baseFilename}.new"
        try:
            os.replace(self.baseFilename, aside)
        except OSError:
            self.stream = self._open()
            return
        for i in range(self.backupCount, 0, -1):
            newer = f"{self.baseFilename}.{i - 1}" if i > 1 else aside
            with contextlib.suppress(OSError):
                os.replace(newer, f"{self.baseFilename}.{i}")
        self.stream = self._open()


def log_file_path() -> Path:
    """Absolute path of the diagnostic log file (it may not exist yet)."""
    return LOG_FILE


def read_log_text() -> str:
    """Best-effort read of the diagnostic log, oldest rotated backup first.

    RotatingFileHandler rolls older content into ``.1``/``.2``/``.3``;
    concatenate those (oldest -> newest) ahead of the live file so a "Save error
    log" export carries the whole retained window — not just the last ~2 MB,
    which on a long run would have rotated the early traceback out of reach.
    Missing/unreadable parts are skipped; returns ``""`` if nothing is readable.
    """
    chunks: list[str] = []
    for i in range(_BACKUP_COUNT, 0, -1):
        backup = LOG_FILE.with_name(f"{LOG_FILE.name}.{i}")
        try:
            chunks.append(backup.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            pass
    try:
        chunks.append(LOG_FILE.read_text(encoding="utf-8", errors="replace"))
    except OSError:
        pass
    return "".join(chunks)


def install() -> Path:
    """Install file logging + crash hooks (idempotent). Return the log path.

    Safe to call from multiple entry points (``src/main.py`` and the GUI
    constructor); only the first call installs handlers. Wrapped so a
    filesystem hiccup (read-only profile, exotic permissions) degrades to a
    no-op instead of taking down app startup.
    """
    global _installed
    if _installed:
        return LOG_FILE
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        root = logging.getLogger()
        if not any(getattr(h, "name", None) == _HANDLER_NAME
                   for h in root.handlers):
            handler = _SharedLogHandler(
                LOG_FILE, maxBytes=_MAX_BYTES, backupCount=_BACKUP_COUNT,
                encoding="utf-8",
            )
            handler.set_name(_HANDLER_NAME)
            handler.setFormatter(logging.Formatter(_LOG_FORMAT))
            handler.setLevel(logging.INFO)
            root.addHandler(handler)
        # NOTSET (0) means "no level set" -> default WARNING for the root, which
        # would drop our INFO transcript lines. Only raise the floor, never
        # lower a more permissive level a host may have configured.
        if root.level == logging.NOTSET or root.level > logging.INFO:
            root.setLevel(logging.INFO)
        _install_excepthooks()
        _installed = True
    except Exception:  # noqa: BLE001 — diagnostics must never break startup
        pass
    return LOG_FILE


def tee_line(line: str, severity: str = "info") -> None:
    """Mirror one on-screen log line into the diagnostic file.

    Called from the GUI's log-append helpers so the full run transcript — the
    context around any failure, including Chatterbox subprocess output — is
    captured on disk and survives the window closing.
    """
    try:
        _gui_log.log(_LEVELS.get(severity, logging.INFO), "%s", line)
    except Exception:  # noqa: BLE001 — never let a log tee break the UI
        pass


def _install_excepthooks() -> None:
    prev_excepthook = sys.excepthook

    def _hook(exc_type, exc, tb):
        _crash_log.error("Uncaught exception", exc_info=(exc_type, exc, tb))
        prev_excepthook(exc_type, exc, tb)

    sys.excepthook = _hook

    prev_thread_hook = threading.excepthook

    def _thread_hook(args):
        if args.exc_type is SystemExit:
            return
        _crash_log.error(
            "Uncaught exception in thread %r",
            getattr(args.thread, "name", "?"),
            exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
        )
        # Chain to the previous hook so the default stderr traceback survives
        # (parity with the sys.excepthook path above), not just the log file.
        prev_thread_hook(args)

    threading.excepthook = _thread_hook
