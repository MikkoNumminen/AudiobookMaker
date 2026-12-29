"""Tests for the Continue affordance and the one-shot automatic retry.

The requirement these pin: after a failure the user must be able to pick the
conversion back up WITHOUT re-adding the source file, and continuing must
actually reuse the chunks already on disk rather than quietly starting from
zero. A Continue button that restarts is worse than no button, because it
burns another 14 hours and the user cannot tell.
"""
from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from src import job_state
from src.job_state import JobState
from src.launcher_bridge import ProgressEvent
from src.tts_base import _REGISTRY


@pytest.fixture(scope="module")
def _shared_app():
    from src.tts_edge import EdgeTTSEngine
    from src.tts_piper import PiperTTSEngine
    from src.gui_unified import UnifiedApp

    if "edge" not in _REGISTRY:
        _REGISTRY["edge"] = EdgeTTSEngine
    if "piper" not in _REGISTRY:
        _REGISTRY["piper"] = PiperTTSEngine

    instance = UnifiedApp()
    instance.update_idletasks()
    yield instance
    instance.destroy()


@pytest.fixture
def app(_shared_app, clean_registry, tmp_path, monkeypatch):
    """App with the job file redirected into tmp_path."""
    job_file = tmp_path / "last_job.json"
    monkeypatch.setattr(job_state, "JOB_FILE", job_file)
    _shared_app._synth_running = False
    _shared_app._is_sample_run = False
    _shared_app._job_state = None
    _shared_app._pending_auto_retries = 0
    _shared_app._resuming = False
    _shared_app._ref_audio_var.set("")
    _shared_app._chatterbox_runner = None
    _shared_app._resume_cache_valid = False
    _shared_app._resume_cache = None
    job_state.release_all()
    while not _shared_app._event_queue.empty():
        _shared_app._event_queue.get_nowait()
    return _shared_app


def _saved_job(tmp_path, **overrides) -> JobState:
    book = tmp_path / "book.pdf"
    book.write_bytes(b"%PDF-1.4 fake")
    fields = dict(
        input_mode="pdf",
        pdf_path=str(book),
        language="",
        out_dir=str(tmp_path / "out"),
        output_path_hint=str(tmp_path / "out.mp3"),
        status="failed",
        total_done=2229,
        total_chunks=4100,
    )
    fields.update(overrides)
    state = JobState(**fields)
    job_state.save(state)
    return state


class TestContinueVisibility:
    def test_hidden_when_there_is_nothing_to_continue(self, app):
        app._refresh_resume_affordance(reload=True)
        assert app._continue_btn.grid_info() == {}

    def test_shown_after_a_failed_job(self, app, tmp_path):
        _saved_job(tmp_path)
        app._refresh_resume_affordance(reload=True)
        app.update_idletasks()
        assert app._continue_btn.grid_info() != {}

    def test_hidden_after_a_finished_job(self, app, tmp_path):
        _saved_job(tmp_path, status="done")
        app._refresh_resume_affordance(reload=True)
        app.update_idletasks()
        assert app._continue_btn.grid_info() == {}

    def test_hidden_while_a_run_is_in_flight(self, app, tmp_path):
        _saved_job(tmp_path)
        app._synth_running = True
        app._refresh_resume_affordance(reload=True)
        assert app._continue_btn.grid_info() == {}
        app._synth_running = False

    def test_hint_reports_how_much_was_done(self, app, tmp_path):
        """The user needs to see that Continue skips work, not repeats it."""
        _saved_job(tmp_path)
        app._refresh_resume_affordance(reload=True)
        text = app._resume_hint.cget("text")
        assert "2229" in text and "4100" in text

    def test_hint_says_when_the_app_already_retried(self, app, tmp_path):
        """An automatic retry that leaves no trace looks like a slow app."""
        _saved_job(tmp_path, auto_retries=1)
        app._refresh_resume_affordance(reload=True)
        assert app._resume_hint.cget("text") != ""
        assert len(app._resume_hint.cget("text")) > 40


class TestContinueRestoresTheJob:
    def test_source_file_is_restored_without_the_user(self, app, tmp_path):
        """The whole point: no re-adding the file."""
        state = _saved_job(tmp_path)
        app._pdf_path = None
        with patch.object(app, "_on_convert_click"):
            app._on_continue_click()
        assert app._pdf_path == state.pdf_path

    def test_output_path_is_restored(self, app, tmp_path):
        """The chunk cache lives under the output dir. A re-derived path that
        differs at all is a silent full restart."""
        state = _saved_job(tmp_path)
        app._output_path = None
        with patch.object(app, "_on_convert_click"):
            app._on_continue_click()
        assert app._output_path == state.output_path_hint

    def test_continue_actually_starts_the_run(self, app, tmp_path):
        _saved_job(tmp_path)
        with patch.object(app, "_on_convert_click") as convert:
            app._on_continue_click()
        assert convert.call_count == 1

    def test_vanished_source_is_reported_not_retried(self, app, tmp_path):
        """Offering Continue for a deleted file would just fail again."""
        state = _saved_job(tmp_path)
        Path(state.pdf_path).unlink()
        with patch.object(app, "_on_convert_click") as convert, \
                patch("src.gui_unified.messagebox.showerror") as err:
            app._on_continue_click()
        assert convert.call_count == 0
        assert err.call_count == 1

    def test_a_changed_language_blocks_the_resume(self, app, tmp_path):
        """Appending chunks in one voice to a cache full of another produces
        a book that changes narrator partway through."""
        _saved_job(tmp_path, language="fi")
        with patch.object(app, "_current_language", return_value="en"), \
                patch.object(app, "_on_convert_click") as convert, \
                patch("src.gui_unified.messagebox.showerror") as err:
            app._on_continue_click()
        assert convert.call_count == 0
        assert err.call_count == 1


    def test_a_continue_that_never_started_is_forgotten(self, app, tmp_path):
        """Convert can stop before a run starts (a setting to fix). The next
        plain Convert must not be reported as a Continue that reused nothing."""
        _saved_job(tmp_path)
        app._synth_running = False
        with patch.object(app, "_on_convert_click"):
            app._on_continue_click()
        assert app._resuming is False

    def test_a_continue_that_started_waits_for_the_count(self, app, tmp_path):
        _saved_job(tmp_path)

        def start():
            app._synth_running = True

        with patch.object(app, "_on_convert_click", side_effect=start):
            app._on_continue_click()
        assert app._resuming is True
        app._synth_running = False


class TestContinueKeepsTheReferenceVoice:
    """The runner's cache is keyed on the recording, so continuing with
    another one starts over and deletes the finished parts."""

    def _continue(self, app):
        self.used = []
        with patch.object(app, "_on_convert_click", side_effect=lambda:
                          self.used.append(app._ref_audio_var.get())) as convert, \
                patch.object(app, "_save_changed_choices"), \
                patch("src.gui_unified.messagebox.showerror") as err:
            app._on_continue_click()
        return convert.call_count, err

    def _job_with_reference(self, tmp_path, **overrides):
        ref = tmp_path / "ref.wav"
        ref.write_bytes(b"voice")
        _saved_job(tmp_path, reference_audio=str(ref), **{
            "reference_sha256": job_state.file_sha256(str(ref)), **overrides})
        return ref

    def test_the_saved_reference_is_put_back(self, app, tmp_path):
        ref = self._job_with_reference(tmp_path)
        app._ref_audio_var.set("another.wav")
        assert self._continue(app)[0] == 1
        assert self.used == [str(ref)]
        # The next book gets the recording the user has chosen for it.
        assert app._ref_audio_var.get() == "another.wav"

    def test_a_reference_added_later_is_removed(self, app, tmp_path):
        _saved_job(tmp_path)
        app._ref_audio_var.set("another.wav")
        assert self._continue(app)[0] == 1
        assert self.used == [""]

    @pytest.mark.parametrize("damage", [
        lambda ref: ref.unlink(), lambda ref: ref.write_bytes(b"other voice")])
    def test_a_missing_or_replaced_file_blocks_the_resume(self, app, tmp_path, damage):
        ref = self._job_with_reference(tmp_path)
        damage(ref)
        started, err = self._continue(app)
        assert started == 0
        assert str(ref) in err.call_args.args[1]
        assert job_state.load() is not None, "putting the file back must still work"

    def test_a_job_from_an_older_version_still_continues(self, app, tmp_path):
        self._job_with_reference(tmp_path, reference_sha256="")
        assert self._continue(app)[0] == 1

    def test_another_engine_blocks_the_resume(self, app, tmp_path):
        _saved_job(tmp_path, engine_id="some_other_engine")
        started, err = self._continue(app)
        assert (started, err.call_count) == (0, 1)


class TestAutoRetry:
    @pytest.mark.parametrize("meanwhile", ["converting", "updating", "finished"])
    def test_dropped_when_something_else_was_started(self, app, tmp_path, meanwhile):
        app._job_state = _saved_job(tmp_path, job_id="first")
        with patch.object(app, "after") as after:
            app._auto_retry_or_offer_continue()
        retry = after.call_args.args[1]
        if meanwhile == "converting":
            app._synth_running = True
        elif meanwhile == "updating":
            app._updating = object()
        else:
            job_state.forget(app._job_state)
        try:
            with patch.object(app, "_start_chatterbox_subprocess") as run:
                retry()
        finally:
            app._synth_running, app._updating = False, None
        run.assert_not_called()

    def test_a_new_conversion_gets_its_own_retry(self, app):
        """Only a Continue inherits the spent budget."""
        app._pending_auto_retries = 1
        app._record_job_start()
        assert job_state.load().auto_retries == 0
        app._pending_auto_retries, app._resuming = 1, True
        app._record_job_start()
        assert job_state.load().auto_retries == 1

    def test_first_failure_retries_by_itself(self, app, tmp_path):
        app._job_state = _saved_job(tmp_path, auto_retries=0)
        with patch.object(app, "after") as after:
            retried = app._auto_retry_or_offer_continue()
        assert retried is True
        assert after.call_count == 1

    def test_second_failure_stops_and_asks(self, app, tmp_path):
        """A deterministic crash must not burn attempt after attempt."""
        app._job_state = _saved_job(tmp_path, auto_retries=1)
        with patch.object(app, "after") as after:
            retried = app._auto_retry_or_offer_continue()
        assert retried is False
        assert after.call_count == 0

    def test_the_retry_is_recorded_so_the_budget_is_not_reset(self, app, tmp_path):
        app._job_state = _saved_job(tmp_path, auto_retries=0, job_id="j")
        with patch.object(app, "after"):
            app._auto_retry_or_offer_continue()
        # Not spent by the pause before it, only by a retry that starts.
        assert job_state.load().auto_retries == 0
        with patch.object(app, "_why_no_retry", return_value=""), \
                patch.object(app, "_start_chatterbox_subprocess") as run, \
                patch.object(app, "after"):
            app._auto_retry("j")
        app._set_idle_state()
        assert run.call_args.kwargs["job"].auto_retries == 1

    def test_a_crashed_sample_never_starts_the_saved_book(self, app, tmp_path):
        # A sample records no job; the one on disk is an earlier book's.
        for retries in (0, 1):
            _saved_job(tmp_path, auto_retries=retries)
            app._job_state = object()
            app._set_running_state()
            with patch.object(app, "after") as after:
                assert app._auto_retry_or_offer_continue() is False
            after.assert_not_called()
            app._set_idle_state()

    def test_a_finished_sample_keeps_the_failed_books_continue(self, app, tmp_path):
        app._job_state = _saved_job(tmp_path)
        app._set_running_state()
        app._record_job_finished()
        app._set_idle_state()
        assert job_state.load() is not None

    def test_no_saved_job_means_no_retry(self, app):
        assert app._auto_retry_or_offer_continue() is False

    def test_exit_event_triggers_the_retry_path(self, app, tmp_path):
        app._job_state = _saved_job(tmp_path, auto_retries=0)
        app._synth_running = True
        app._event_queue.put(ProgressEvent(kind="exit", returncode=1))
        with patch.object(app, "after") as after, patch.object(app, "_fail") as fail:
            app._pump_events()
        # Retrying, so the user must NOT also get a failure dialog.
        assert fail.call_count == 0
        assert after.call_count >= 1

    def test_exit_after_the_budget_reports_the_failure(self, app, tmp_path):
        app._job_state = _saved_job(tmp_path, auto_retries=1)
        app._pending_auto_retries = 1
        app._synth_running = True
        app._event_queue.put(ProgressEvent(kind="exit", returncode=1))
        with patch.object(app, "after"), patch.object(app, "_fail") as fail:
            app._pump_events()
        assert fail.call_count == 1


class TestJobLifecycle:
    def test_finishing_clears_the_job(self, app, tmp_path):
        app._job_state = _saved_job(tmp_path)
        app._record_job_finished("done")
        assert job_state.load() is None

    def test_progress_is_recorded_on_the_fiftieth_chunk(self, app, tmp_path):
        app._job_state = _saved_job(tmp_path, total_done=0, total_chunks=4100)
        app._record_job_progress(50, 4100)
        assert job_state.load().total_done == 50

    def test_progress_does_not_write_every_chunk(self, app, tmp_path):
        """A book-length run would otherwise rewrite this file thousands
        of times for a number that only has to be roughly right."""
        app._job_state = _saved_job(tmp_path, total_done=0, total_chunks=4100)
        app._record_job_progress(51, 4100)
        assert job_state.load().total_done == 0

    def test_progress_is_safe_with_no_job(self, app):
        app._job_state = None
        app._record_job_progress(10, 100)  # must not raise


class TestReviewRegressions:
    """One test per defect found reviewing the first cut of this feature."""

    def test_auto_retry_returns_to_idle_before_restarting(self, app, tmp_path):
        """The retry could never fire: _on_convert_click refuses to start while
        _synth_running is set, and nothing cleared it on the exit path. The
        original tests missed this by patching `after` and never running the
        callback, so the app was left permanently wedged."""
        app._job_state = _saved_job(tmp_path, auto_retries=0)
        app._synth_running = True
        with patch.object(app, "after"):
            app._auto_retry_or_offer_continue()
        assert app._synth_running is False

    def test_the_scheduled_retry_actually_starts_a_run(self, app, tmp_path):
        """Run the scheduled callback for real instead of asserting it exists."""
        app._job_state = _saved_job(tmp_path, auto_retries=0, job_id="j")
        app._synth_running = True
        scheduled = []
        with patch.object(app, "after", side_effect=lambda ms, fn: scheduled.append(fn)):
            app._auto_retry_or_offer_continue()
        assert scheduled, "no retry was scheduled"
        with patch.object(app, "_why_no_retry", return_value=""), \
                patch.object(app, "after"), \
                patch.object(app, "_start_chatterbox_subprocess") as run:
            scheduled[0]()
        app._set_idle_state()
        assert run.call_count == 1

    def test_cancel_is_not_treated_as_a_crash(self, app, tmp_path):
        """Cancel also exits without a completion line, so it reaches the same
        branch. Retrying it would relaunch the run the user just stopped."""
        _saved_job(tmp_path, auto_retries=0)
        app._cancel_requested = True
        app._synth_running = True
        app._event_queue.put(ProgressEvent(kind="exit", returncode=0))
        try:
            with patch.object(app, "after") as after, patch.object(app, "_fail") as fail:
                app._pump_events()
            assert fail.call_count == 0, "cancel reported as a failure"
            assert after.call_count == 0, "cancel triggered an auto-retry"
        finally:
            app._cancel_requested = False

    def test_cancel_marks_the_job_cancelled(self, app, tmp_path):
        app._job_state = _saved_job(tmp_path)
        app._cancel_requested = True
        app._synth_running = True
        app._event_queue.put(ProgressEvent(kind="exit", returncode=0))
        try:
            with patch.object(app, "after"):
                app._pump_events()
            assert job_state.load() is None
        finally:
            app._cancel_requested = False

    def test_an_unrelated_run_does_not_clear_the_saved_job(self, app, tmp_path):
        """A 20-second sample, or an Edge run, used to delete the pointer to a
        14-hour run's cached chunks."""
        _saved_job(tmp_path)
        app._job_state = None          # this run never recorded a job
        app._record_job_finished("done")
        assert job_state.load() is not None

    def test_input_mode_is_restored(self, app, tmp_path):
        """_input_mode reads the active tab, so Continue would otherwise run
        against whichever tab happened to be selected."""
        _saved_job(tmp_path, input_mode="pdf")
        text_tab = next(k for k, v in app._tab_name_map.items() if v == "text")
        app._input_nb.set(text_tab)
        with patch.object(app, "_on_convert_click"):
            app._on_continue_click()
        assert app._input_mode == "pdf"

    def test_text_job_restores_its_text(self, app, tmp_path):
        """After a restart the widget holds the placeholder and Convert would
        refuse with 'no text'."""
        job_state.save(JobState(
            input_mode="text", input_text="Tämä on tallennettu teksti.",
            status="failed",
        ))
        app._resume_cache_valid = False
        with patch.object(app, "_on_convert_click"):
            app._on_continue_click()
        assert "tallennettu teksti" in app._text_widget.get("1.0", "end")
        assert app._text_has_placeholder is False

    def test_the_part_length_comes_from_the_unfinished_job(self, app, tmp_path):
        """The parts were cut with it. The box shows another number after a
        restart of an older version, or when the user has changed it."""
        _saved_job(tmp_path, chunk_chars=200)
        app._chunk_chars_var.set(300)
        try:
            used = []
            with patch.object(app, "_on_convert_click", side_effect=lambda:
                              used.append(app._chunk_chars())), \
                    patch.object(app, "_save_changed_choices"), \
                    patch("src.gui_unified.messagebox.showerror") as err:
                app._on_continue_click()
            assert used == [200] and err.call_count == 0
            assert app._chunk_chars() == 300
        finally:
            app._chunk_chars_var.set(300)

    def test_the_hint_never_shows_a_raw_string_key(self, app, tmp_path):
        """`text_tab` is not a key; _s() falls back to returning the key."""
        job_state.save(JobState(
            input_mode="text", input_text="jotain", status="failed",
            total_done=5, total_chunks=10,
        ))
        app._resume_cache_valid = False
        app._refresh_resume_affordance(reload=True)
        assert "text_tab" not in app._resume_hint.cget("text")

    def test_the_affordance_does_not_hit_disk_on_every_call(self, app, tmp_path):
        """It runs from _update_action_buttons_state, which is bound to
        <KeyRelease>: a file read per keystroke on the UI thread."""
        _saved_job(tmp_path)
        app._refresh_resume_affordance(reload=True)
        with patch.object(job_state, "load_resumable") as load:
            for _ in range(20):
                app._refresh_resume_affordance()
        assert load.call_count == 0
