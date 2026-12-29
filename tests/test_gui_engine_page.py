"""The engine page in a real window: rows, sizes, cancel and uninstall."""
from __future__ import annotations

import sys
import threading
import time
import traceback
from unittest.mock import MagicMock, patch

import customtkinter as ctk
import pytest

from src.engine_installer import InstallStep
from src.gui_engine_dialog import _ENGINE_MGR_STRINGS, EngineManagerView


class _Installer:
    engine_id = "fake"
    display_name = "Fake engine"

    def __init__(self, folder):
        self.folder = folder
        self.installed = True
        self.remove = MagicMock(side_effect=self._remove)

    def _remove(self):
        self.installed = False
        return True

    leftovers = False
    models = 0

    def is_installed(self):
        return self.installed

    def has_leftovers(self):
        return self.leftovers

    def models_size(self):
        return self.models

    def get_steps(self):
        return [InstallStep("a", "A", estimated_size_mb=2048)]

    def installed_files(self):
        return list(self.folder.iterdir())

    def check_prerequisites(self, ui_lang="fi"):
        return []

    def install(self, progress_cb, cancel_event):
        cancel_event.wait(10)
        raise InterruptedError("Cancelled")


@pytest.fixture(scope="module")
def _root():
    root = ctk.CTk()
    yield root
    root.destroy()


@pytest.fixture
def page(_root, tmp_path, monkeypatch):
    (tmp_path / "voice.bin").write_bytes(b"x" * 3 * 1024 * 1024)
    installer = _Installer(tmp_path)
    monkeypatch.setattr("src.engine_installer.list_installable", lambda: [installer])
    monkeypatch.setattr(EngineManagerView, "_refresh_system_info", lambda self: None)
    boxes = MagicMock()
    boxes.askyesno.return_value = True
    monkeypatch.setattr("src.gui_engine_dialog.messagebox", boxes)
    host = MagicMock(_synth_running=False)
    host._refuse_while_updating.return_value = False
    view = EngineManagerView(_root, ui_lang="en", host=host)
    view.refresh()
    yield view, installer, boxes
    view.destroy()


def _wait(view, condition):
    end, rounds = time.monotonic() + 10, 0
    while not condition() and time.monotonic() < end:
        view.update()
        time.sleep(0.01)
        rounds += 1
    if not condition():
        names = {t.ident: t.name for t in threading.enumerate()}
        stacks = "\n".join(
            f"--- {names.get(ident)}\n" + "".join(traceback.format_stack(frame)[-6:])
            for ident, frame in sys._current_frames().items())
        pytest.fail(f"nothing after {rounds} rounds, install thread "
                    f"{view._install_thread}\n{stacks}")


def test_an_installed_engine_shows_what_it_takes_on_disk(page):
    view, installer, _ = page
    size = view._engine_rows["fake"]["size"]
    _wait(view, lambda: size.cget("text") == "3.0 MB")

    installer.installed = False
    view.refresh()
    assert view._engine_rows["fake"]["size"].cget("text") == "~2.0 GB"


def test_uninstall_goes_through_the_installer(page):
    """The page used to delete the whole voice folder by itself, with the
    voices the user had downloaded for other languages in it."""
    view, installer, boxes = page
    view._on_uninstall(installer)
    _wait(view, lambda: boxes.showinfo.called)
    installer.remove.assert_called_once_with()
    assert (installer.folder / "voice.bin").exists()
    assert not view.is_installing()


def test_a_failed_uninstall_is_not_reported_as_done(page):
    view, installer, boxes = page
    installer.remove.side_effect = PermissionError("python.exe is in use")
    view._on_uninstall(installer)
    _wait(view, lambda: boxes.showerror.called)
    assert "in use" in boxes.showerror.call_args.args[1]
    boxes.showinfo.assert_not_called()


def test_cancel_ends_the_install_and_tidies_the_page(page):
    view, installer, boxes = page
    view._on_install(installer)
    assert view.is_installing()
    # Shown again meanwhile (e.g. after a language switch): still locked.
    view.refresh()
    assert view._engine_rows["fake"]["btns"][0].cget("state") == "disabled"

    view.cancel_install()
    _wait(view, lambda: view._install_thread is None)
    assert not view._progress_frame.grid_info()
    assert view._engine_rows["fake"]["btns"][0].cget("state") == "normal"
    boxes.showerror.assert_not_called()


@pytest.mark.parametrize("action", ["_on_install", "_on_uninstall", "_on_repair"])
def test_engine_files_are_left_alone_while_they_are_in_use(page, action):
    view, installer, boxes = page
    release = threading.Event()
    busy = threading.Thread(target=release.wait, daemon=True)
    busy.start()
    view._install_thread = busy
    getattr(view, action)(installer)                    # another install
    view._install_thread = None
    release.set()
    view._host._synth_running = True
    getattr(view, action)(installer)                    # a conversion
    assert boxes.showerror.call_count == 2
    installer.remove.assert_not_called()
    assert not view.is_installing()


@pytest.mark.parametrize("answers, deleted", [
    ([True, True], True), ([True, False], False)])
def test_uninstall_asks_about_the_model_files(page, answers, deleted):
    view, installer, boxes = page
    installer.models = 5 * 1024 ** 3
    installer.remove_models = MagicMock()
    boxes.askyesno.side_effect = answers
    view._on_uninstall(installer)
    _wait(view, lambda: boxes.showinfo.called)
    assert "5.0" in boxes.askyesno.call_args.args[1]
    assert installer.remove.called
    assert installer.remove_models.called is deleted


def test_an_unfinished_install_can_be_removed(page):
    view, installer, _boxes = page
    installer.installed = False
    view.refresh()
    assert len(view._engine_rows["fake"]["btns"]) == 1
    installer.leftovers = True
    view.refresh()
    assert view._engine_rows["fake"]["btns"][1].cget("text") == view._s("uninstall_btn")


def test_both_languages_have_every_text():
    assert _ENGINE_MGR_STRINGS["fi"].keys() == _ENGINE_MGR_STRINGS["en"].keys()
