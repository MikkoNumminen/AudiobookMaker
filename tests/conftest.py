"""Shared pytest fixtures for the AudiobookMaker test suite.

Also globally blocks outbound network access during tests. A test that
accidentally hits the real Edge-TTS service or Hugging Face Hub would
flake CI on every connectivity hiccup, so we hard-fail any un-marked
test that opens a non-loopback socket or calls ``urllib.request.urlopen``.

Tests that genuinely need network (like the Edge-TTS smoke suite) must
carry ``@pytest.mark.network`` — that marker opts out of the guard.

Loopback traffic (127.0.0.1 / ::1) stays allowed because pytest-asyncio,
http.server-based fixtures, and similar infrastructure rely on it.
"""

from __future__ import annotations

import atexit
import gc
import logging
import os
import shutil
import site
import socket
import sys
import tempfile
import time
import urllib.request
from pathlib import Path


def _use_a_throwaway_home() -> None:
    """Give the whole run, child processes included, an empty home folder.

    The app keeps settings, voices and voice packs under ``~/.audiobookmaker``,
    and many modules work out that path when they are imported. A test that
    forgot to redirect one of them used the developer's real files: the GUI
    tests rewrote the settings, and a test of ``engines remove`` could delete an
    installed voice. Must run before anything from ``src`` is imported.
    """
    real = Path.home()
    # Child processes must still find packages installed for this user only,
    # and git its settings.
    os.environ.setdefault("PYTHONUSERBASE", site.getuserbase())
    if (real / ".gitconfig").is_file():
        os.environ.setdefault("GIT_CONFIG_GLOBAL", str(real / ".gitconfig"))
    home = tempfile.mkdtemp(prefix="abm_test_home_")
    atexit.register(shutil.rmtree, home, ignore_errors=True)
    for name in ("HOME", "USERPROFILE"):
        os.environ[name] = home
    # Windows looks for these under the home folder. Without them pip put its
    # cache in the current folder, which is this repository.
    for name in ("Local", "Roaming"):
        os.makedirs(os.path.join(home, "AppData", name))


_use_a_throwaway_home()

import pytest

# Eagerly populate the engine registry so every test sees the full
# engine set. Without this import, ``get_engine("chatterbox_grandmom")`` etc.
# return None in tests that do not themselves import the engine modules.
from src import engine_registry  # noqa: F401
from src.tts_base import _ALIASES, _REGISTRY


# ---------------------------------------------------------------------------
# Diagnostic-log isolation
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True, scope="session")
def _isolate_diagnostic_log(tmp_path_factory):
    """Keep test-induced log records out of the real diagnostic log file.

    ``src.error_log.install()`` attaches a ``RotatingFileHandler`` to the ROOT
    logger pointed at ``~/.audiobookmaker/logs/audiobookmaker.log`` — the same
    file the GUI's "Save error log" button exports for field support. The GUI
    constructor calls ``install()``, so without this redirect every test that
    builds the GUI (or otherwise triggers ``install()``) appends its
    deterministic, fixture-induced ERROR/WARNING records to that real file.
    An exported field log then reads as ~95% test noise (``RuntimeError: boom``,
    "installer locked", the simulated ``LlamaModel`` import failure, ...),
    burying genuine field errors a user actually hit.

    Point the log at a throwaway session temp dir for the whole run, and strip
    any handler that ``install()`` attached so it cannot keep the real file —
    or this temp file — open past the session.
    """
    from src import error_log

    log_dir = tmp_path_factory.mktemp("diagnostic-log")
    saved = (error_log.LOG_DIR, error_log.LOG_FILE, error_log._installed)
    error_log.LOG_DIR = log_dir
    error_log.LOG_FILE = log_dir / "audiobookmaker.log"
    # Force a fresh install against the redirected path even if a prior import
    # already flipped the idempotency latch.
    error_log._installed = False
    try:
        yield
    finally:
        root = logging.getLogger()
        for handler in list(root.handlers):
            if getattr(handler, "name", None) == error_log._HANDLER_NAME:
                root.removeHandler(handler)
                handler.close()
        error_log.LOG_DIR, error_log.LOG_FILE, error_log._installed = saved


# ---------------------------------------------------------------------------
# Transient Tk startup failures on the Windows CI runner
# ---------------------------------------------------------------------------


def _tk_init_with_retry(original, tcl_error):
    """Wrap ``tkinter.Tk.__init__`` to retry once when Tcl cannot read init.tcl.

    On the windows-2022 runner, creating a Tk root now and then fails with
    "Can't find a usable init.tcl ... couldn't read file ...: No error" even
    though the file is there; the next attempt works. The GUI fixtures are
    module-scoped, so one such failure errors every remaining test in that
    module (3 in one PR run, 30 in another, on code that does not touch the
    GUI). Any other TclError still fails at once.
    """

    def init_with_retry(self, *args, **kwargs):
        try:
            original(self, *args, **kwargs)
        except tcl_error as exc:
            if "init.tcl" not in str(exc):
                raise
            time.sleep(0.5)
            original(self, *args, **kwargs)

    return init_with_retry


@pytest.fixture(autouse=True, scope="session")
def _retry_transient_tk_startup():
    try:
        import tkinter
    except ImportError:
        yield
        return
    original = tkinter.Tk.__init__
    tkinter.Tk.__init__ = _tk_init_with_retry(original, tkinter.TclError)
    try:
        yield
    finally:
        tkinter.Tk.__init__ = original


# ---------------------------------------------------------------------------
# Engine registry isolation
# ---------------------------------------------------------------------------


@pytest.fixture
def clean_registry():
    """Isolate each test from the real engine registry (and alias map)."""
    saved = dict(_REGISTRY)
    saved_aliases = dict(_ALIASES)
    _REGISTRY.clear()
    _ALIASES.clear()
    yield
    _REGISTRY.clear()
    _ALIASES.clear()
    _REGISTRY.update(saved)
    _ALIASES.update(saved_aliases)


# ---------------------------------------------------------------------------
# Network-access guard
# ---------------------------------------------------------------------------


_LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost", "0.0.0.0", ""}


def _is_loopback(address) -> bool:
    """Return True if *address* targets the local machine."""
    if address is None:
        return True
    if isinstance(address, (tuple, list)) and address:
        host = address[0]
    else:
        host = address
    if not isinstance(host, str):
        return False
    return host in _LOOPBACK_HOSTS or host.startswith("127.")


class _BlockedSocket(socket.socket):
    """socket.socket subclass that refuses non-loopback connections."""

    def connect(self, address):  # type: ignore[override]
        if not _is_loopback(address):
            raise RuntimeError(
                "network access blocked in tests "
                f"(connect to {address!r}); mark the test with "
                "@pytest.mark.network if it really needs the internet"
            )
        return super().connect(address)

    def connect_ex(self, address):  # type: ignore[override]
        if not _is_loopback(address):
            raise RuntimeError(
                "network access blocked in tests "
                f"(connect_ex to {address!r}); mark the test with "
                "@pytest.mark.network if it really needs the internet"
            )
        return super().connect_ex(address)


def _blocked_urlopen(*args, **kwargs):
    url = args[0] if args else kwargs.get("url")
    raise RuntimeError(
        "network access blocked in tests "
        f"(urlopen to {url!r}); mark the test with "
        "@pytest.mark.network if it really needs the internet"
    )


@pytest.fixture(autouse=True)
def _block_network(request):
    """Block outbound network calls unless the test is marked ``network``.

    We swap ``socket.socket`` for a subclass that refuses non-loopback
    ``connect()``/``connect_ex()`` calls, and we replace
    ``urllib.request.urlopen`` with a version that raises. Both are
    restored on teardown so the override never leaks across tests.
    """
    if request.node.get_closest_marker("network"):
        yield
        return

    real_socket = socket.socket
    real_urlopen = urllib.request.urlopen

    socket.socket = _BlockedSocket  # type: ignore[assignment]
    urllib.request.urlopen = _blocked_urlopen  # type: ignore[assignment]
    try:
        yield
    finally:
        socket.socket = real_socket  # type: ignore[assignment]
        urllib.request.urlopen = real_urlopen  # type: ignore[assignment]


@pytest.fixture(autouse=True)
def _start_without_saved_settings():
    """The window saves its settings when it closes, and the CLI reads them:
    a test must not get the voice an earlier test chose."""
    (Path.home() / ".audiobookmaker" / "config.json").unlink(missing_ok=True)


@pytest.fixture(autouse=True, scope="session")
def _keep_the_real_engine_out_of_reach(tmp_path_factory):
    """No test may change the Chatterbox environment of this machine.

    ``ChatterboxInstaller()`` without a folder means the installed one, and
    installing, repairing or removing starts by marking or deleting files in
    it. Deleting any folder outside the temp directory fails the test.
    """
    from src import engine_installer

    real_rmtree = shutil.rmtree
    temp = Path(tempfile.gettempdir()).resolve()

    def guarded_rmtree(path, *args, **kwargs):
        target = Path(os.fsdecode(path)).resolve()
        if not target.is_relative_to(temp) and target.name != "__pycache__":
            raise AssertionError(f"a test tried to delete {target}")
        return real_rmtree(path, *args, **kwargs)

    def guarded(function):
        # These delete single files before the folder, past the guard above.
        def call(folder):
            target = Path(folder).resolve()
            if not target.is_relative_to(temp):
                raise AssertionError(f"a test tried to delete {target}")
            return function(folder)
        return call

    with pytest.MonkeyPatch.context() as mp:
        for name in ("_delete_venv", "_delete_snapshot"):
            mp.setattr(engine_installer, name, guarded(getattr(engine_installer, name)))
        # The downloaded models of this machine, wherever they are.
        mp.setenv("HF_HUB_CACHE", str(tmp_path_factory.mktemp("hf_hub")))
        mp.setattr(shutil, "rmtree", guarded_rmtree)
        mp.setattr(engine_installer, "DEFAULT_VENV_PATH",
                   tmp_path_factory.mktemp("engine") / ".venv-chatterbox")
        mp.setattr(engine_installer, "_checkout_venv", lambda: None)
        yield


@pytest.fixture(autouse=True, scope="session")
def _isolate_ml_subprocess_lock():
    """Give the one-heavy-ML-process lock a test-only default name.

    CLI tests reach ``single_ml_subprocess_lock()`` with its default name,
    which is the real machine-wide lock. A training or synthesis run on the
    same machine then made those tests exit 1 and broke the pre-commit hook
    (docs/FINDINGS.md F-003). Swapping the function's default argument
    covers every module that imported it, while tests that pass an explicit
    name (tests/test_process_lock.py) keep exercising the real mechanism.
    """
    import os

    from src import process_lock

    fn = process_lock.single_ml_subprocess_lock
    original = fn.__defaults__
    fn.__defaults__ = (f"audiobookmaker-ml-subprocess-test-{os.getpid()}",)
    # The same for the mark of a running conversion.
    busy, process_lock._BUSY_MUTEX = (
        process_lock._BUSY_MUTEX, f"AudiobookMaker_Busy_test_{os.getpid()}")
    try:
        yield
    finally:
        fn.__defaults__ = original
        process_lock._BUSY_MUTEX = busy


@pytest.fixture(autouse=True)
def _reset_piper_import_cache():
    """Reset the process-wide piper-import verdict (src.tts_piper) before each
    test, so a test that patches the import to fail can't poison a later test
    that expects the real import to succeed."""
    from src.tts_piper import _reset_piper_probe

    _reset_piper_probe()
    yield


@pytest.fixture(autouse=True)
def _isolate_job_state(tmp_path_factory, monkeypatch):
    """Point the saved-job file at a temp path for every test.

    Two reasons, both discovered the hard way:

    1. Tests must not write to the developer's real
       ``~/.audiobookmaker/last_job.json``. A test that starts the synthesis
       path records a job there, which then survives the run.
    2. A job file left behind by one test changes the behaviour of another:
       an "exit" event auto-resumes when a resumable job exists and reports a
       failure when one does not, so a stray file made the runner-exit tests
       pass alone and fail in the suite.
    """
    from src import job_state

    job_dir = tmp_path_factory.mktemp("job_state")
    monkeypatch.setattr(job_state, "JOB_FILE", job_dir / "last_job.json")
    yield


@pytest.fixture(autouse=True, scope="module")
def _collect_old_windows_on_this_thread():
    """Finish off the windows of earlier test files here, on the main thread.

    Python collects garbage on whichever thread happens to run. A font of a
    window that is gone then calls Tk from a worker thread and waits forever
    for that window, and the worker's test fails for no reason of its own.
    """
    if "tkinter" in sys.modules:
        gc.collect()
    yield
