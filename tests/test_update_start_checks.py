"""What the window and the command-line tool do around an update."""

from __future__ import annotations

import argparse
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

pytest.importorskip("customtkinter")

from src import gui_unified, main as app_main, process_lock
from src.auto_updater import UpdateInfo
from src.cli import engines
from src.cli._common import EXIT_OK, EXIT_RUNTIME


@pytest.fixture(scope="module")
def app():
    window = gui_unified.UnifiedApp()
    window.withdraw()
    yield window
    window.destroy()


def _offer(version: str = "9.9.9", **changes) -> UpdateInfo:
    fields = dict(
        available=True, current_version="1.0.0", latest_version=version,
        download_url="https://example.invalid/setup.exe", release_notes="", asset_size_bytes=1,
        sha256="0" * 64)
    fields.update(changes)
    return UpdateInfo(**fields)


def _result_of_check(app, info: UpdateInfo) -> None:
    app._update_queue.put(info)
    app._poll_update_check()


def test_a_withdrawn_release_is_no_longer_offered(app):
    none = _offer(available=False, download_url="", sha256="")
    _result_of_check(app, _offer())
    assert app._update_banner.grid_info()
    # A check that failed says nothing about the release.
    _result_of_check(app, _offer(available=False, error="no connection"))
    assert app._pending_update is not None
    with patch.object(app, "_updating", app._pending_update):
        _result_of_check(app, none)
        assert app._pending_update is not None
    _result_of_check(app, none)
    assert app._pending_update is None and not app._update_banner.grid_info()
    _result_of_check(app, _offer())
    assert app._update_banner.grid_info()


def test_the_banner_speaks_the_language_chosen_before_it_appeared(app):
    app._pending_update = None
    for lang in ("fi", "en"):
        app._ui_lang = lang
        app._apply_ui_language()
        assert app._update_btn.cget("text") == app._s("update_now")
        assert app._update_browser_btn.cget("text") == app._s("update_view_on_github")
    with patch.object(app, "_updating", _offer()):
        app._update_btn.configure(text="42 %")
        app._apply_ui_language()
        assert app._update_btn.cget("text") == "42 %"
    app._update_btn.configure(text=app._s("update_now"))


@pytest.mark.parametrize("asked", [True, False, RuntimeError("x")])
def test_one_question_at_a_time_after_a_failed_update(app, asked):
    marker = MagicMock(side_effect=[asked])
    with patch.object(app, "_check_pending_update_marker", marker), \
         patch.object(app, "_check_install_consistency") as consistency:
        app._check_last_install()
    assert consistency.called is (asked is not True)


@pytest.mark.parametrize("args, opens", [([], False), (["--installed"], True)])
def test_the_installer_may_open_the_app_while_it_is_still_running(args, opens):
    reached = RuntimeError("past the check")
    with patch("sys.argv", ["app", *args]), \
         patch("src.auto_updater.update_is_being_installed", return_value=True), \
         patch("src.error_log.install", return_value=None), \
         patch.object(app_main, "setup_ocr_path", side_effect=reached):
        with pytest.raises(RuntimeError if opens else SystemExit):
            app_main.main()


@pytest.mark.parametrize("saved, asked_in", [("", "en"), ("fi", "fi")])
def test_the_second_window_question_uses_the_windows_language(saved, asked_in):
    with patch("sys.argv", ["app"]), \
         patch("src.auto_updater.update_is_being_installed", return_value=False), \
         patch("src.error_log.install", return_value=None), \
         patch.object(app_main, "setup_ocr_path"), \
         patch.object(app_main, "setup_ffmpeg_path"), \
         patch.object(app_main.app_config, "load",
                      return_value=SimpleNamespace(ui_language=saved)), \
         patch.object(app_main.app_config, "_default_language_from_locale",
                      return_value="en"), \
         patch.object(app_main, "check_single_instance", return_value=False) as ask:
        with pytest.raises(SystemExit):
            app_main.main()
    ask.assert_called_once_with(ui_lang=asked_in)


@pytest.mark.parametrize("command", ["install", "repair", "remove"])
def test_engine_commands_are_marked_and_wait_for_other_work(
    command, capsys, monkeypatch,
):
    # Not the mark that a window of another test module may still hold.
    monkeypatch.setattr(process_lock, "_BUSY_MUTEX",
                        f"{process_lock._BUSY_MUTEX}_{command}")
    marked = []
    engine = MagicMock()
    engine.check_prerequisites.return_value = []

    def work(*_args):
        marked.append(process_lock.any_process_busy())
        return True

    engine.install.side_effect = engine.force_reinstall.side_effect = work
    engine.remove.side_effect = work
    args = argparse.Namespace(engine_id="x", yes=True, json=False, quiet=True)
    run = {
        "install": lambda: engines._run_install(args),
        "repair": lambda: engines._run_repair(args),
        "remove": lambda: engines._run_remove(args),
    }[command]
    with patch("src.engine_installer.get_installer", return_value=engine):
        assert run() == EXIT_OK
        assert not process_lock.any_process_busy()
        with process_lock.BusyMark():
            if process_lock.any_process_busy():  # Windows only
                assert run() == EXIT_RUNTIME
                assert "is running" in capsys.readouterr().err
                assert marked == [True]


def test_the_engine_page_waits_for_work_in_another_process(app):
    view = app._settings_view
    with patch("src.gui_engine_dialog.any_process_busy", return_value=True), \
         patch("src.gui_engine_dialog.messagebox") as box:
        assert view._refuse_now() is True
    assert box.showerror.called
