"""What a run makes, in which voice, and where it goes.

The window stays usable while a conversion runs, so whatever the user picks
meanwhile belongs to the next one.
"""
from __future__ import annotations

import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from src import app_config, job_state
from src.job_state import JobState
from src.launcher_bridge import ProgressEvent
from src.tts_base import Voice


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
    app._lang_cb.set("Suomi")
    app._ref_audio_var.set("")
    app._pdf_path = app._output_path = app._user_out_dir = None
    app._last_playable_path = None
    app._text_has_placeholder = True
    app._is_sample_run = False
    app._resume_cache_valid = False
    app._pending_ready_chars = None
    app._input_nb.set("Kirja")
    app._populate_engine_list()
    app._refresh_voice_list()
    yield app
    app._cancel_requested = False
    app._set_idle_state()
    app._job_state = None
    app._ref_audio_var.set("")
    while not app._event_queue.empty():
        app._event_queue.get_nowait()


def _pump(app):
    with patch.object(app, "after"):
        app._pump_events()


def _wait(app, condition):
    end = time.monotonic() + 10
    while not condition() and time.monotonic() < end:
        app.update()
        time.sleep(0.01)
    assert condition()


def _book(folder: Path, name: str = "book.txt", text: str = "Hei maailma.") -> str:
    path = folder / name
    path.write_text(text, encoding="utf-8")
    return str(path)


def _pack(folder: Path, slug: str, name: str, language: str = "fi"):
    root = folder / slug
    root.mkdir()
    (root / "sample.wav").write_bytes(b"RIFF")
    return SimpleNamespace(
        root=root, display_name=name, meta=SimpleNamespace(language=language),
        sample_path=root / "sample.wav", reference_path=None)


def _select_engine(app, engine_id: str) -> None:
    app._engine_cb.set(next(
        lbl for lbl, eid in app._engine_display_to_id.items() if eid == engine_id))
    app._refresh_voice_list()


# ------------------------------------------------------------- where it goes

def test_another_book_picked_during_the_run_does_not_get_this_audio(app, tmp_path):
    made = tmp_path / "work" / "00_full.mp3"
    made.parent.mkdir()
    made.write_bytes(b"first book")
    finished_earlier = tmp_path / "other.mp3"
    finished_earlier.write_bytes(b"finished earlier")
    app._pdf_path = _book(tmp_path, "first.txt")
    app._output_path = str(tmp_path / "first.mp3")
    app._set_running_state()
    app._chatterbox_runner = SimpleNamespace(out_dir=str(tmp_path))
    app._chatterbox_last_mp3 = str(made)

    app._pdf_path = _book(tmp_path, "other.txt")
    app._output_path = str(finished_earlier)
    app._event_queue.put(ProgressEvent(kind="done", total_done=1, total_chunks=1))
    _pump(app)

    assert finished_earlier.read_bytes() == b"finished earlier"
    assert (tmp_path / "first.mp3").read_bytes() == b"first book"
    assert app._last_playable_path == str(tmp_path / "first.mp3")
    assert app._output_path == str(finished_earlier)
    assert "first.txt" in app._status_strip_label.cget("text")


def test_a_name_taken_during_the_run_is_not_overwritten(app, tmp_path):
    made = tmp_path / "00_full.mp3"
    made.write_bytes(b"new")
    app._output_path = str(tmp_path / "book.mp3")
    app._set_running_state()
    app._chatterbox_last_mp3 = str(made)
    (tmp_path / "book.mp3").write_bytes(b"someone else's")
    app._finalize_chatterbox_output_if_needed()
    assert (tmp_path / "book.mp3").read_bytes() == b"someone else's"
    assert (tmp_path / "book_2.mp3").read_bytes() == b"new"


def test_the_chosen_folder_is_kept_and_the_book_names_the_file(app, tmp_path):
    folder = tmp_path / "Books"
    folder.mkdir()
    app._pdf_path = _book(tmp_path, "first.txt")
    with patch("src.gui_unified.filedialog.askdirectory", return_value=str(folder)):
        app._browse_output()
    assert app._output_path == str(folder / "first.mp3")
    app._pdf_path = _book(tmp_path, "second.txt")
    app._on_tab_changed()
    assert app._output_path == str(folder / "second.mp3")

    assert app_config.load().output_dir == str(folder)
    app._user_out_dir = None
    with patch.object(app, "_user_cfg", app_config.load()):
        app._apply_loaded_config()
    assert app._user_out_dir == folder


def test_a_folder_that_cannot_be_written_to_is_refused(app, tmp_path):
    app._pdf_path = _book(tmp_path)
    app._output_path = str(tmp_path / "book.mp3")
    with patch("src.gui_unified.can_write_to", return_value=False), \
            patch("src.gui_unified.filedialog.askdirectory", return_value="X:/"):
        app._browse_output()
        app._on_convert_click()
    assert app._user_out_dir is None
    assert not app._synth_running


def test_working_files_go_to_the_drive_of_the_audiobook(app, tmp_path):
    app._pdf_path = _book(tmp_path)
    app._output_path = str(tmp_path / "chosen" / "book.mp3")
    app._set_running_state()
    with patch("src.gui_synth_mixin.build_chatterbox_runner") as build, \
            patch.object(app, "_launch_chatterbox") as launch:
        app._start_chatterbox_subprocess()
        _wait(app, lambda: launch.called)
    assert Path(build.call_args.args[0].output_path_hint).parent == tmp_path / "chosen"


# ------------------------------------------------------------- which voice

def test_a_pack_stays_selected_across_language_switch_and_restart(app, tmp_path):
    pack = _pack(tmp_path, "one", "Voice")
    with patch.object(app, "_list_installed_voice_packs", return_value=[pack]):
        _select_engine(app, "chatterbox_grandmom")
        assert app._select_voice_id("voicepack:one")
        for lang in ("fi", "en"):
            app._ui_lang = lang
            app._apply_ui_language()
            assert app._current_voice().id == "voicepack:one"
        app._save_current_config()
        _select_engine(app, "edge")
        with patch.object(app, "_user_cfg", app_config.load()):
            app._apply_loaded_config()
        assert app._selected_voice_pack() is pack


def test_two_packs_with_one_name_can_both_be_picked(app, tmp_path):
    packs = [_pack(tmp_path, "one", "Voice"), _pack(tmp_path, "two", "Voice")]
    with patch.object(app, "_list_installed_voice_packs", return_value=packs):
        _select_engine(app, "chatterbox_grandmom")
        for pack in packs:
            assert app._select_voice_id(f"voicepack:{pack.root.name}")
            assert app._selected_voice_pack() is pack


def test_the_engine_stays_selected_when_its_status_changes(app):
    from src.tts_base import EngineStatus

    _select_engine(app, "piper")
    for status in (EngineStatus(available=False, reason="x"),
                   EngineStatus(available=True, needs_download=True)):
        with patch("src.tts_piper.PiperTTSEngine.check_status", return_value=status):
            app._populate_engine_list()
        assert app._current_engine_id() == "piper"


def test_importing_a_pack_leaves_another_engines_voice_alone(app, tmp_path):
    _select_engine(app, "edge")
    voices = list(app._voice_cb.cget("values"))
    app._voice_cb.set(voices[-1])
    app._refresh_voice_list()
    assert app._voice_cb.get() == voices[-1]


def test_a_missing_reference_recording_stops_the_run(app, tmp_path):
    app._pdf_path = _book(tmp_path)
    app._output_path = str(tmp_path / "book.mp3")
    app._ref_audio_var.set(str(tmp_path / "gone.wav"))
    engine = SimpleNamespace(
        uses_subprocess=True, supports_voice_cloning=True, display_name="E",
        check_status=lambda: SimpleNamespace(available=True))
    with patch.object(app, "_current_engine", return_value=engine):
        assert not app._ready_to_run()
        engine.supports_voice_cloning = False   # the field is hidden then
        assert app._ready_to_run()


def test_test_voice_plays_the_selected_pack(app, tmp_path):
    pack = _pack(tmp_path, "one", "Voice")
    with patch.object(app, "_list_installed_voice_packs", return_value=[pack]), \
            patch.object(app, "_safe_play_sample") as play:
        _select_engine(app, "chatterbox_grandmom")
        app._select_voice_id("voicepack:one")
        app._on_test_voice()
        play.assert_called_once_with(str(pack.sample_path))


def test_a_failed_voice_test_says_why(app):
    engine = SimpleNamespace(synthesize=MagicMock(side_effect=OSError("no network")))
    scheduled = []
    with patch.object(app, "after", side_effect=lambda _ms, fn: scheduled.append(fn)):
        app._test_voice_worker(
            engine, Voice("v", "V", "fi"), "+0%",
            {"language": "fi", "reference_audio": None, "voice_description": None})
    for fn in scheduled:
        fn()
    assert "no network" in app._status_label_val.cget("text")


def test_a_preview_reads_any_kind_of_book_off_the_ui_thread(app, tmp_path):
    engine = SimpleNamespace(display_name="E", synthesize=MagicMock())
    app._listening = True
    with patch.object(app, "after"), patch("src.gui_unified._audio_player"), \
            patch("src.gui_unified.parse_book",
                  return_value=SimpleNamespace(full_text="Luku yksi.")) as parse:
        app._listen_worker(
            None, "book.epub", engine, Voice("v", "V", "fi"), "+0%",
            {"language": "fi", "reference_audio": None, "voice_description": None})
    app._listening = False
    assert parse.call_args.args[0] == "book.epub"
    assert engine.synthesize.call_args.args[0] == "Luku yksi."


# ------------------------------------------------------------- how it ends

def test_an_error_line_waits_for_the_real_cause(app):
    runner = MagicMock()
    runner.tail_lines.return_value = [
        "[error] engine failed", "Traceback ...",
        "Could not import module 'LlamaModel'"]
    app._set_running_state()
    app._chatterbox_runner = runner
    app._event_queue.put(ProgressEvent(
        kind="error", raw_line="[error] engine failed", origin=runner))
    with patch.object(app, "_fail") as fail:
        _pump(app)
        fail.assert_not_called()
        app._event_queue.put(ProgressEvent(kind="exit", returncode=1, origin=runner))
        _pump(app)
    message, output = fail.call_args.args
    assert message.startswith("[error] engine failed") and "LlamaModel" in message
    assert output == runner.tail_lines.return_value


def test_an_unexpected_error_while_starting_ends_the_run(app, tmp_path):
    app._pdf_path = _book(tmp_path)
    app._output_path = str(tmp_path / "book.mp3")
    app._set_running_state()
    with patch("src.gui_synth_mixin.build_chatterbox_runner",
               side_effect=PermissionError("locked")):
        app._start_chatterbox_subprocess()
        _wait(app, lambda: not app._synth_running)
    assert "locked" in app._status_label_val.cget("text")


def test_a_finished_chapter_does_not_fill_the_bar(app):
    app._set_running_state()
    app._chatterbox_runner = MagicMock()
    app._progress_to_determinate()
    app._progress_bar.set(0.2)
    for chapter, expected in ((1, 0.2), (3, 1.0)):
        app._event_queue.put(ProgressEvent(
            kind="chapter_done", chapter_idx=chapter, chapter_total=3,
            output_path="x.mp3"))
        _pump(app)
        assert app._progress_bar.get() == expected


def test_the_strip_is_gone_after_cancel(app):
    app._set_running_state()
    app._request_cancel()
    app._event_queue.put(ProgressEvent(kind="chunk", total_done=1, total_chunks=2))
    _pump(app)
    assert app._status_strip_state == "idle"
    app._finish_cancelled()
    assert app._status_strip_state == "idle"


@pytest.mark.parametrize("answer", [False, True])
def test_closing_the_window_during_a_run_asks_first(app, answer):
    app._set_running_state()
    app._chatterbox_runner = runner = MagicMock()
    with patch("src.gui_unified.messagebox.askyesno", return_value=answer) as ask, \
            patch.object(app, "destroy") as destroy:
        app._on_close_request()
    ask.assert_called_once()
    assert destroy.called is answer
    assert runner.cancel.called is answer


# ------------------------------------------------------------- the estimate

def test_a_late_estimate_of_another_book_is_dropped(app, tmp_path):
    app._pdf_path = str(tmp_path / "second.epub")
    app._apply_ready_estimate(str(tmp_path / "first.epub"), 1000)
    assert app._pending_ready_chars is None


def test_the_estimate_follows_the_speed():
    from src.duration_estimate import estimate_job

    normal = estimate_job(10_000, "edge", "fi")
    fast = estimate_job(10_000, "edge", "fi", speed=1.25)
    assert fast["audio_seconds"] == pytest.approx(normal["audio_seconds"] / 1.25)
    assert fast["wall_seconds"] == normal["wall_seconds"]


# ------------------------------------------------------------- Continue

def _failed_job(tmp_path, **fields) -> JobState:
    values = dict(input_mode="pdf", pdf_path=_book(tmp_path, "old.txt"),
                  status="failed", job_id="j",
                  out_dir=str(tmp_path / "chunks"),
                  output_path_hint=str(tmp_path / "old.mp3"))
    values.update(fields)
    state = JobState(**values)
    job_state.save(state)
    return state


def test_continue_uses_the_folder_that_has_the_chunks(app, tmp_path):
    _failed_job(tmp_path)
    seen = []
    with patch.object(app, "_on_convert_click",
                      side_effect=lambda: seen.append(app._resume_out_dir)):
        app._on_continue_click()
    assert seen == [str(tmp_path / "chunks")]
    assert app._resume_out_dir is None


def test_the_retry_leaves_a_newly_picked_book_alone(app, tmp_path):
    _failed_job(tmp_path, auto_retries=1)
    app._pdf_path = new = _book(tmp_path, "new.txt")
    with patch.object(app, "_on_convert_click") as convert:
        app._auto_retry("j")
    convert.assert_not_called()
    assert app._pdf_path == new
    assert job_state.load().auto_retries == 0   # not used up
    assert app._status_label_val.cget("text") == app._s("resume_input_changed")


def test_a_refused_continue_changes_nothing(app, tmp_path):
    _failed_job(tmp_path, language="en")
    app._pdf_path = new = _book(tmp_path, "new.txt")
    app._on_continue_click()
    assert app._pdf_path == new


@pytest.mark.parametrize("answer", [False, True])
def test_continue_asks_before_replacing_typed_text(app, answer):
    job_state.save(JobState(input_mode="text", input_text="Vanha", status="failed"))
    app._text_widget.delete("1.0", "end")
    app._text_widget.insert("1.0", "Uusi")
    app._text_has_placeholder = False
    with patch("src.gui_unified.messagebox.askyesno", return_value=answer), \
            patch.object(app, "_on_convert_click") as convert:
        app._on_continue_click()
    assert app._input_text() == ("Vanha" if answer else "Uusi")
    assert convert.called is answer


def test_the_saved_job_is_the_one_that_was_started(app, tmp_path):
    app._pdf_path = started = _book(tmp_path, "scan.txt")
    app._output_path = str(tmp_path / "scan.mp3")
    app._set_running_state()
    with patch("src.gui_synth_mixin.build_chatterbox_runner"), \
            patch.object(app, "_launch_chatterbox") as launch:
        app._start_chatterbox_subprocess()
        app._pdf_path = _book(tmp_path, "next.txt")     # while it is read
        app._output_path = str(tmp_path / "next.mp3")
        _wait(app, lambda: launch.called)
    app._record_job_start()
    saved = job_state.load()
    assert saved.pdf_path == started
    assert saved.output_path_hint == str(tmp_path / "scan.mp3")
