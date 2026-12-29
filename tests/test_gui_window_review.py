"""The window's own state: its size, names, settings, strip and Stop button."""
from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from src import app_config, job_state
from src.job_state import JobState
from src.launcher_bridge import ProgressEvent
from src.synthesis_orchestrator import InprocessRequest


@pytest.fixture(scope="module")
def _shared_app():
    from src import engine_registry  # noqa: F401
    from src.gui_unified import UnifiedApp

    instance = UnifiedApp()
    yield instance
    instance.destroy()


@pytest.fixture
def app(_shared_app, tmp_path, monkeypatch):
    app = _shared_app
    monkeypatch.setattr("src.gui_unified.messagebox", MagicMock())
    monkeypatch.setattr(job_state, "JOB_FILE", tmp_path / "last_job.json")
    app._ui_lang = "en"
    app._apply_ui_language()
    app._ref_audio_var.set("")
    app._pdf_path = app._output_path = app._user_out_dir = None
    app._last_playable_path = app._numbered_name = None
    app._pending_ready_chars = app._pending_ready_path = None
    app._resume_cache_valid = False
    app._show_tab("pdf")
    app._set_status_strip("idle")
    yield app
    app._set_idle_state()
    app._is_sample_run = False
    app._job_state = None
    app._ref_audio_var.set("")
    app._chunk_chars_var.set(300)
    while not app._event_queue.empty():
        app._event_queue.get_nowait()


# ---- size -----------------------------------------------------------------

@pytest.mark.parametrize("area, scale", [
    ((1366, 728), 1.0), ((1920, 1040), 1.25), ((1920, 1032), 1.5),
    ((1920, 1040), 1.0), ((3840, 2080), 2.0),
])
def test_the_window_fits_on_the_screen(area, scale):
    from src.gui_unified import _fit_window

    width, height, x, y = _fit_window(*area, scale)
    assert x >= 0 and y >= 0
    assert x + width * scale <= area[0]
    assert y + (height + 40) * scale <= area[1] + 1  # with its title bar


def test_a_large_screen_gets_the_full_window():
    from src.gui_unified import WINDOW_MIN_H, WINDOW_MIN_W, _fit_window

    assert _fit_window(1920, 1040, 1.0)[:2] == (WINDOW_MIN_W, WINDOW_MIN_H)


# ---- names ----------------------------------------------------------------

def test_the_tabs_follow_the_language_and_stay_open(app):
    app._show_tab("text")
    for lang, names in (("fi", {"Kirja", "Teksti"}), ("en", {"Book", "Text"}),
                        ("en", {"Book", "Text"})):
        app._ui_lang = lang
        app._apply_ui_language()
        assert set(app._tab_name_map) == names
        assert app._input_mode == "text"
    app._show_tab("pdf")
    assert app._input_mode == "pdf"


# ---- settings -------------------------------------------------------------

def test_the_saved_folder_is_used_for_pasted_text_after_a_restart(app, tmp_path):
    folder = tmp_path / "My audiobooks"
    folder.mkdir()
    cfg = app_config.UserConfig(output_dir=str(folder), input_mode="text")
    with patch.object(app, "_user_cfg", cfg):
        app._apply_loaded_config()
    assert Path(app._output_path).parent == folder


def test_closing_saves_only_what_was_changed(app):
    cfg = app_config.UserConfig(voice_id="voicepack:away_just_now")
    with patch.object(app_config, "load", return_value=cfg), \
            patch.object(app, "_user_cfg", app_config.UserConfig()), \
            patch.object(app_config, "save") as save:
        app._saved_choices = app._choices()
        app._save_changed_choices()
        save.assert_not_called()
        app._chunk_chars_var.set(200)
        app._save_changed_choices()
        save.assert_called_once()
        assert cfg.chunk_chars == 200
        assert cfg.voice_id == "voicepack:away_just_now"


def test_the_close_button_saves(app):
    with patch.object(app, "_save_changed_choices") as save, \
            patch.object(app, "destroy") as destroy:
        app._on_close_request()
    save.assert_called_once()
    destroy.assert_called_once()


def test_the_part_length_is_remembered(app):
    cfg = app_config.UserConfig(chunk_chars=200)
    with patch.object(app, "_user_cfg", cfg):
        app._apply_loaded_config()
    assert app._chunk_chars() == 200


@pytest.mark.parametrize("value, ok", [
    (300, True), (100, True), (99, False), (451, False), ("300", False),
    (True, False)])
def test_part_lengths_in_the_settings_file(value, ok):
    assert app_config.is_valid("chunk_chars", value) is ok


# ---- names of the MP3s ----------------------------------------------------

def test_conversions_of_one_book_are_numbered_in_a_row(app, tmp_path):
    app._output_path = str(tmp_path / "book.mp3")
    made = []
    for _ in range(4):
        app._bump_output_path_if_exists()
        Path(app._output_path).write_bytes(b"x")
        made.append(Path(app._output_path).name)
    app._output_path = str(tmp_path / "other.mp3")
    app._bump_output_path_if_exists()
    assert made == ["book.mp3", "book_2.mp3", "book_3.mp3", "book_4.mp3"]
    assert Path(app._output_path).name == "other.mp3"


def _press_sample(app, tmp_path, during=lambda: None):
    book = tmp_path / "Story.txt"
    book.write_text("Hello there. This is a story.", encoding="utf-8")
    app._pdf_path = str(book)
    app._output_path = str(tmp_path / "Story.mp3")
    with patch.object(app, "_ready_to_run", return_value=True), \
            patch.object(app, "_save_current_config"), \
            patch.object(app, "_run_off_thread") as off, \
            patch.object(app, "_run_inprocess") as run:
        app._on_sample_click()
        work, done = off.call_args.args[:2]
        work()
        during()
        done()
    return run.call_args.args[0]


def test_a_sample_never_replaces_a_file(app, tmp_path):
    (tmp_path / "Story_sample.mp3").write_bytes(b"a finished audiobook")
    request = _press_sample(app, tmp_path)
    assert Path(request.output_path).name == "Story_sample_2.mp3"


def test_a_sample_is_made_as_the_window_was_at_the_click(app, tmp_path):
    before = app._lang_cb.get()
    other = "English" if before == "Suomi" else "Suomi"
    want_language, want_rate = app._current_language(), app._current_rate()
    try:
        def change():
            app._lang_cb.set(other)
            app._on_language_changed()
            app._set_speed_label(app._speed_cb.cget("values")[-1])

        request = _press_sample(app, tmp_path, change)
        assert isinstance(request, InprocessRequest)
        assert (request.language, request.rate) == (want_language, want_rate)
        assert request.input_text.startswith("Hello there.")
    finally:
        app._lang_cb.set(before)
        app._on_language_changed()
        app._set_speed_label(app._speed_cb.cget("values")[1])


# ---- the strip ------------------------------------------------------------

def test_the_strip_is_only_about_the_open_book(app):
    app._pdf_path = app._pending_ready_path = "a.txt"
    app._pending_ready_chars = 9000
    app._refresh_ready_status_strip()
    assert app._status_strip_state == "ready"

    app._set_status_strip("idle")
    app._show_tab("text")
    app._refresh_ready_status_strip()
    assert app._status_strip_state == "idle"

    app._show_tab("pdf")
    app._pdf_path = "b.txt"
    app._refresh_ready_status_strip()
    assert app._status_strip_state == "idle"


def test_the_strip_shows_the_book_again_after_a_sample(app, tmp_path):
    app._pdf_path = app._pending_ready_path = "a.txt"
    app._pending_ready_chars = 9000
    app._is_sample_run = True
    app._sample_output_path = str(tmp_path / "a_sample.mp3")
    app._set_running_state()
    app._set_status_strip("synthesizing", name="a.txt", pct=100,
                          eta_human="0 s", hhmm="12:00")
    app._event_queue.put(ProgressEvent(
        kind="done", output_path=app._sample_output_path))
    with patch.object(app, "after"):
        app._pump_events()
    assert app._status_strip_state == "ready"


def test_the_time_left_ignores_parts_of_an_earlier_try(app):
    start = datetime(2026, 1, 1, 12, 0, 0)
    app._synth_started_at = start
    app._eta_start = app._eta_last = None
    clock = MagicMock(wraps=datetime)
    with patch("src.gui_unified.datetime", clock):
        def left(after, done):
            clock.now.return_value = start + timedelta(seconds=after)
            return app._time_left(done, 40)

        assert left(1.0, 0) is None
        for done in range(1, 31):
            assert left(1.0, done) is None
        assert left(21.0, 31) == pytest.approx(180)  # 9 parts, 20 s each
        assert left(200.0, 40) == 0


# ---- the Stop button ------------------------------------------------------

def test_stop_can_be_pressed_while_a_voice_sample_plays(app):
    player = MagicMock()
    with patch("src.gui_unified._audio_player.get_player", return_value=player), \
            patch.object(app, "after"):
        player.is_playing.return_value = True
        app._refresh_listen_btn_label()
        app._update_action_buttons_state()  # e.g. a key press in the text box
        assert app._listen_btn.cget("text") == app._s("stop")
        assert app._listen_btn.cget("state") == "normal"
        player.is_playing.return_value = False
        app._refresh_listen_btn_label()
        assert app._listen_btn.cget("state") == "disabled"


# ---- voice packs ----------------------------------------------------------

@pytest.mark.parametrize("busy", [False, True])
def test_a_pack_is_not_replaced_during_a_conversion(app, busy):
    app._synth_running = busy
    player = MagicMock()
    calls = []

    def install(source, overwrite=False):
        calls.append(overwrite)
        if not overwrite:
            raise FileExistsError(source)
        player.stop.assert_called()  # it may hold the old pack's sample open
        return SimpleNamespace(display_name="P", meta=None, root=Path("p"))

    with patch("src.gui_unified.install_pack_source", side_effect=install), \
            patch("src.gui_unified.any_process_busy", return_value=False), \
            patch("src.gui_unified.filedialog.askopenfilename",
                  return_value="p.zip"), \
            patch("src.gui_unified._audio_player.get_player",
                  return_value=player), \
            patch.object(app, "_warn_missing_base_models"), \
            patch.object(app, "_refresh_voice_list"):
        app._import_voice_pack()
    app._synth_running = False
    assert calls == ([False] if busy else [False, True])


def test_a_recording_takes_the_place_of_the_pack(app, tmp_path):
    pack = SimpleNamespace(root=tmp_path / "pack")
    with patch.object(app, "_selected_voice_pack", return_value=pack), \
            patch.object(app, "_selection_is_voice_pack", return_value=True):
        assert app._chatterbox_request().voice_pack_path == str(pack.root)
        app._ref_audio_var.set("clip.wav")
        request = app._chatterbox_request()
        assert request.reference_audio == "clip.wav"
        assert request.voice_pack_path is None
        assert app._describe_job().voice_pack_path is None
        # A job of the last version may have both, and keeps its voice.
        app._resume_pack = "old_pack"
        assert app._chatterbox_request().voice_pack_path == "old_pack"
        app._resume_pack = None


def test_continue_refuses_a_pack_that_was_replaced(app, tmp_path):
    pack = tmp_path / "pack"
    pack.mkdir()
    (pack / "reference.wav").write_bytes(b"one")
    job = JobState(input_mode="text", input_text="Hei.",
                   voice_pack_path=str(pack),
                   voice_pack_sha256=job_state.folder_sha256(str(pack)))
    assert app._what_is_missing(job) == ""
    (pack / "reference.wav").write_bytes(b"two")
    assert "pack" in app._what_is_missing(job)
    job.voice_pack_sha256 = ""  # saved by an older version
    assert app._what_is_missing(job) == ""


# ---------------------------------------------------------------- third review


def test_a_book_really_called_two_keeps_its_name(app, tmp_path):
    app._user_out_dir = tmp_path
    (tmp_path / "saga.mp3").write_bytes(b"x")
    for name, wanted in (("saga.pdf", "saga_2.mp3"), ("saga_2.pdf", "saga_2_2.mp3")):
        app._pdf_path = name
        app._auto_output_path()
        app._bump_output_path_if_exists()
        app._release_output_name()
        assert Path(app._output_path).name == wanted
        Path(app._output_path).write_bytes(b"x")


def test_finished_chapters_do_not_shorten_the_time_left(app):
    app._eta_start = app._eta_last = None
    app._synth_started_at = datetime.now() - timedelta(seconds=30)
    assert app._time_left(1500, 2000) is None
    app._eta_start = app._eta_last = (datetime.now() - timedelta(seconds=10), 1500)
    assert app._time_left(1510, 2000) == pytest.approx(490, rel=0.05)


def test_the_other_windows_settings_survive(app, tmp_path, monkeypatch):
    monkeypatch.setattr(app_config, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(app_config, "CONFIG_FILE", tmp_path / "config.json")
    app._saved_choices = app._choices()
    app_config.save(app_config.UserConfig(output_dir="D:/elsewhere"))
    app._chunk_chars_var.set(200)
    app._save_changed_choices()
    saved = app_config.load()
    assert (saved.output_dir, saved.chunk_chars) == ("D:/elsewhere", 200)


def test_a_retry_that_started_behind_the_question_is_the_only_run(app, monkeypatch):
    from src import gui_unified

    def answer(*_a, **_k):
        app._synth_running = True
        return True

    gui_unified.messagebox.askyesno.side_effect = answer
    monkeypatch.setattr("src.system_checks.check_output_disk_space",
                        lambda *a, **k: (False, 1, 2))
    with patch.object(app, "_ready_to_run", return_value=True), \
            patch.object(app, "_bump_output_path_if_exists"), \
            patch.object(app, "_set_running_state") as start:
        app._on_convert_click()
    start.assert_not_called()


@pytest.mark.parametrize("state", ["_listening", "updating", "installing"])
def test_a_refused_continue_changes_nothing(app, state):
    with patch.object(app, "_listening", state == "_listening"), \
            patch.object(app, "_refuse_while_updating",
                         return_value=state == "updating"), \
            patch.object(app, "_engine_install_in_progress",
                         return_value=state == "installing"), \
            patch.object(job_state, "load") as load:
        app._on_continue_click()
    load.assert_not_called()


def test_where_an_unfinished_book_goes_on(app, tmp_path):
    here, picked = tmp_path / "here", tmp_path / "picked"
    here.mkdir()
    picked.mkdir()

    def where(out_dir):
        return app._where_to_continue(JobState(
            input_mode="pdf", pdf_path="D:/My book.pdf", out_dir=str(out_dir),
            output_path_hint=str(tmp_path / "away" / "My book.mp3")))

    # The parts are in the app's own folder, only the MP3's place is away.
    assert where(here) == (str(here / "My book.mp3"), str(here))
    # The whole stick is away. A folder for another book is no place for it.
    app._output_path = str(picked / "next.mp3")
    app._user_out_dir = picked
    assert where(tmp_path / "away") == (None, None)
    # The stick again, under another letter.
    (picked / "My book" / ".chunks").mkdir(parents=True)
    assert where(tmp_path / "away") == (str(picked / "My book.mp3"), str(picked))


def test_the_status_line_stays_one_short_line(app):
    app._fail("The engine broke. " + "x" * 200 + "\nTraceback\n  File")
    text = app._status_label_val.cget("text")
    assert text.startswith("The engine broke.") and len(text) <= 90
    assert "\n" not in text


def test_a_phone_recording_is_played_by_windows(app, tmp_path, monkeypatch):
    clip = tmp_path / "me.m4a"
    clip.write_bytes(b"x")
    opened = []
    monkeypatch.setattr("src.gui_unified.sys.platform", "win32")
    monkeypatch.setattr("src.gui_unified.os.startfile", opened.append, raising=False)
    app._ref_audio_var.set(str(clip))
    engine = SimpleNamespace(uses_subprocess=True)
    with patch.object(app, "_current_engine", return_value=engine), \
            patch.object(app, "_current_voice"), \
            patch.object(app, "_selected_voice_pack", return_value=None), \
            patch.object(app, "_voice_options", return_value={
                "reference_audio": str(clip), "language": "fi"}), \
            patch.object(app, "_safe_play_sample") as play:
        app._on_test_voice()
    assert opened == [str(clip)]
    play.assert_not_called()
