"""A scanned PDF is read on a thread, and Cancel works while it is read."""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest


@pytest.fixture(scope="module")
def _shared_app():
    from src import engine_registry  # noqa: F401
    from src.gui_unified import UnifiedApp

    instance = UnifiedApp()
    yield instance
    instance.destroy()


@pytest.fixture
def app(_shared_app, tmp_path, monkeypatch):
    monkeypatch.setattr("src.gui_unified.messagebox", MagicMock())
    monkeypatch.setattr(type(_shared_app), "_input_mode", "pdf")
    _shared_app._pdf_path = str(tmp_path / "scan.pdf")
    _shared_app._output_path = str(tmp_path / "scan.mp3")
    yield _shared_app
    _shared_app._set_idle_state()


def _wait(app, condition):
    end = time.monotonic() + 10
    while not condition() and time.monotonic() < end:
        app.update()
        time.sleep(0.01)
    assert condition()


@pytest.mark.parametrize("cancel", [False, True])
def test_convert_reads_the_scan_off_the_ui_thread(app, cancel):
    release, threads = threading.Event(), []
    plan = SimpleNamespace(cleanup=MagicMock())

    def build(*_a):
        threads.append(threading.current_thread())
        release.wait(10)
        return plan

    app._set_running_state()
    with patch("src.gui_synth_mixin.needs_ocr", return_value=True), \
            patch("src.gui_synth_mixin.build_chatterbox_runner", side_effect=build), \
            patch.object(app, "_launch_chatterbox") as launch:
        app._start_chatterbox_subprocess()   # returns at once
        _wait(app, lambda: bool(threads))
        assert threads[0] is not threading.main_thread()
        if cancel:
            app._request_cancel()
            _wait(app, lambda: not app._synth_running)   # while still reading
            release.set()
            _wait(app, lambda: plan.cleanup.called)
            launch.assert_not_called()
        else:
            release.set()
            _wait(app, lambda: launch.called)
            assert launch.call_args.args[0] is plan


def test_sample_of_a_scan_is_read_off_the_ui_thread(app):
    seen = []

    def parse(path, *, ocr_language=""):
        seen.append((threading.current_thread() is threading.main_thread(),
                     ocr_language))
        return SimpleNamespace(full_text="Recognised text.")

    with patch("src.gui_unified.parse_book", side_effect=parse), \
            patch("src.gui_unified.needs_ocr", return_value=True), \
            patch.object(app, "_ready_to_run", return_value=True), \
            patch.object(app, "_start_sample") as start:
        app._on_sample_click()
        _wait(app, lambda: start.called)
    assert start.call_args.args[0] == "Recognised text."
    assert seen[0][0] is False and seen[0][1] in ("fin", "eng")
    assert app._synth_running  # so nothing else can start meanwhile


@pytest.mark.parametrize("cancel", [False, True])
def test_edge_and_piper_read_the_scan_off_the_ui_thread_too(app, cancel):
    release, book = threading.Event(), SimpleNamespace(full_text="Text.")

    def parse(path, *, ocr_language=""):
        release.wait(10)
        return book

    app._set_running_state()
    with patch("src.gui_unified.needs_ocr", return_value=True), \
            patch("src.gui_unified.parse_book", side_effect=parse), \
            patch("src.gui_unified.run_inprocess_synthesis") as speak:
        app._start_inprocess_engine("edge")
        shown = app._s("ocr_reading")
        _wait(app, lambda: app._status_label_val.cget("text") == shown)
        speak.assert_not_called()
        if cancel:
            app._request_cancel()
            _wait(app, lambda: not app._synth_running)
            release.set()
            speak.assert_not_called()
        else:
            release.set()
            _wait(app, lambda: speak.called)
            assert speak.call_args.args[0].book is book
