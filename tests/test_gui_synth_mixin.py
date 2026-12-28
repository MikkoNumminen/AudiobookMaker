"""Unit tests for the synthesis orchestration mixin (SynthMixin).

Covers audit report v2 item 4.1: gui_synth_mixin.py had 0 unit tests
despite being 355 LoC of non-trivial state-machine + event-routing code.

These tests reuse the shared UnifiedApp fixture from test_gui_e2e.py
(UnifiedApp IS a SynthMixin host) and patch heavily so no real
Chatterbox subprocess or Edge-TTS network call is spawned.
"""
from __future__ import annotations

import queue
import threading
import tkinter as tk
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from src.gui_synth_mixin import SynthMixin
from src.tts_base import _REGISTRY


# ---------------------------------------------------------------------------
# Shared module-scoped UnifiedApp, mirroring tests/test_gui_e2e.py. Tkinter
# can only host one root window per interpreter, so we create it once per
# module and reset per-test state in the autouse fixture below.
# ---------------------------------------------------------------------------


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
def app(_shared_app):
    from src.tts_edge import EdgeTTSEngine
    from src.tts_piper import PiperTTSEngine

    if "edge" not in _REGISTRY:
        _REGISTRY["edge"] = EdgeTTSEngine
    if "piper" not in _REGISTRY:
        _REGISTRY["piper"] = PiperTTSEngine

    _shared_app.update_idletasks()
    return _shared_app


# ---------------------------------------------------------------------------
# Autouse: reset synth-related state before each test so mutations in one
# test can't bleed into the next.
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _reset_synth_state(app):
    app._synth_running = False
    app._cancel_requested = False
    app._cancel_flag.clear()
    app._is_sample_run = False
    app._pdf_path = None
    app._output_path = None
    app._text_has_placeholder = True
    app._chatterbox_runner = None
    app._chatterbox_plan = None
    # Drain any pending events from previous tests.
    try:
        while True:
            app._event_queue.get_nowait()
    except queue.Empty:
        pass
    app._text_widget.delete("1.0", tk.END)
    # Restore idle widget state: the mixin's _set_running_state hides the
    # cancel button and disables the open-folder one on entry; the idle
    # helper doesn't re-grid the cancel button but leaves it grid_remove'd.
    app._cancel_btn.grid_remove()
    app._listen_btn.configure(state="normal")
    app._convert_btn.configure(state="normal")
    app._sample_btn.configure(state="normal")
    app._open_folder_btn.configure(state="normal")
    app.update_idletasks()
    yield


# ---------------------------------------------------------------------------
# _set_running_state / _set_idle_state
# ---------------------------------------------------------------------------


class TestRunningIdleStateTransitions:
    def test_running_disables_action_buttons_and_shows_cancel(self, app):
        # Precondition: cancel button is hidden.
        assert app._cancel_btn.winfo_manager() == ""
        app._set_running_state()
        app.update_idletasks()
        assert str(app._convert_btn.cget("state")) == "disabled"
        assert str(app._sample_btn.cget("state")) == "disabled"
        assert str(app._listen_btn.cget("state")) == "disabled"
        # Cancel button must be visible (gridded) while a run is live.
        assert app._cancel_btn.winfo_manager() == "grid"
        assert app._synth_running is True
        assert app._cancel_requested is False
        assert not app._cancel_flag.is_set()

    def test_mixin_running_state_disables_open_folder_button(self, app):
        # Pin the mixin contract directly: a run start must disable the
        # "Avaa kansio" button so the user can't open a stale folder
        # mid-synthesis. SynthMixin is now the canonical implementation
        # (UnifiedApp no longer overrides this method — see the mixin
        # dedup commit), but we still invoke the method explicitly on
        # SynthMixin so the test stays independent of MRO regressions.
        app._open_folder_btn.configure(state="normal")
        app.update_idletasks()
        calls: list = []
        real_configure = app._open_folder_btn.configure

        def _spy(*args, **kwargs):
            calls.append((args, kwargs))
            return real_configure(*args, **kwargs)

        with patch.object(app._open_folder_btn, "configure", side_effect=_spy):
            SynthMixin._set_running_state(app)
            app.update_idletasks()
        assert any(kw.get("state") == "disabled" for _a, kw in calls), (
            f"Expected a configure(state='disabled') call; got {calls!r}"
        )

    def test_running_status_label_for_sample_run(self, app):
        app._is_sample_run = True
        app._set_running_state()
        app.update_idletasks()
        text = app._status_label_val.cget("text")
        assert text == app._s("making_sample")

    def test_running_status_label_for_full_run(self, app):
        app._is_sample_run = False
        app._set_running_state()
        app.update_idletasks()
        text = app._status_label_val.cget("text")
        assert text == app._s("converting")

    def test_idle_reverses_running_state(self, app, tmp_path):
        # Progressive disclosure: Convert/Sample need input+voice; Preview
        # needs a playable output. Set each condition so post-idle state
        # can legitimately return the buttons to "normal" — that is what
        # "idle reverses running" means under the new gating.
        #
        # _input_mode is a property reading the active tabview tab, and
        # the module-scoped shared app may have it on either tab by the
        # time this test runs. Set both a _pdf_path and text content so
        # _has_usable_input passes under either active tab.
        app._text_has_placeholder = False
        app._text_widget.delete("1.0", tk.END)
        app._text_widget.insert("1.0", "Testilause.")
        fake_pdf = tmp_path / "fake.pdf"
        fake_pdf.write_bytes(b"fake")
        app._pdf_path = str(fake_pdf)
        out_mp3 = tmp_path / "done.mp3"
        out_mp3.write_bytes(b"fake")
        app._last_playable_path = str(out_mp3)

        # Force has_voice=True without relying on the fixture's engine/
        # voice-combobox state (CI order leaves those differently than
        # local).
        with patch.object(app, "_current_voice", return_value=MagicMock()):
            app._set_running_state()
            app.update_idletasks()
            app._set_idle_state()
            app.update_idletasks()
            assert str(app._convert_btn.cget("state")) == "normal"
            assert str(app._sample_btn.cget("state")) == "normal"
            assert str(app._listen_btn.cget("state")) == "normal"
            # Cancel button hidden again.
            assert app._cancel_btn.winfo_manager() == ""
            assert app._synth_running is False


# ---------------------------------------------------------------------------
# Cancel flag
# ---------------------------------------------------------------------------


class TestRequestCancel:
    def test_sets_cancel_flag_and_requested(self, app):
        assert not app._cancel_flag.is_set()
        app._request_cancel()
        assert app._cancel_flag.is_set()
        assert app._cancel_requested is True

    def test_calls_cancel_on_active_runner(self, app):
        fake_runner = MagicMock()
        app._chatterbox_runner = fake_runner
        app._request_cancel()
        fake_runner.cancel.assert_called_once()

    def test_no_runner_is_harmless(self, app):
        app._chatterbox_runner = None
        # Should not raise.
        app._request_cancel()
        assert app._cancel_flag.is_set()


# ---------------------------------------------------------------------------
# _start_chatterbox_subprocess
# ---------------------------------------------------------------------------


class TestStartChatterboxSubprocess:
    def test_text_override_writes_temp_file_with_prefix(self, app, tmp_path):
        # UnifiedApp doesn't expose _out_var (legacy attribute from the
        # old gui.py GUI); the mixin's hasattr guard falls back to the
        # canonical default output dir (``./.local/audiobooks/`` in dev). We patch
        # mkdir so no directory is actually created on disk during the
        # test.
        captured: dict = {}

        def _fake_runner(**kwargs):
            captured.update(kwargs)
            inst = MagicMock()
            inst.start = MagicMock()
            return inst

        fake_tmp = MagicMock()
        fake_tmp.name = str(tmp_path / "mybook_sample_abcd.txt")

        with patch("src.synthesis_orchestrator.ChatterboxRunner", autospec=True,
                   side_effect=_fake_runner), \
             patch("src.synthesis_orchestrator.resolve_chatterbox_python", autospec=True,
                   return_value=Path("python.exe")), \
             patch("src.gui_synth_mixin.threading.Thread") as mock_thread, \
             patch("pathlib.Path.exists", return_value=True), \
             patch("pathlib.Path.mkdir"), \
             patch("src.synthesis_orchestrator.tempfile.NamedTemporaryFile",
                   return_value=fake_tmp) as mock_tmp:
            app._start_chatterbox_subprocess(
                text_override="hello world snippet",
                output_basename_override="mybook_sample",
            )

        # The mixin must ask for a temp file whose prefix starts with the
        # override basename — that's what makes the sample output land in
        # <out_dir>/mybook_sample/00_full.mp3.
        assert mock_tmp.called
        prefix = mock_tmp.call_args.kwargs.get("prefix")
        assert prefix == "mybook_sample_"
        fake_tmp.write.assert_called_with("hello world snippet")
        # The runner must be started and a relay thread spawned.
        assert captured["text_path"] == fake_tmp.name
        assert captured["pdf_path"] is None
        assert captured.get("epub_path") is None
        mock_thread.assert_called_once()

    def test_chunk_chars_custom_value_appends_cli_flag(self, app, tmp_path):
        # With a non-default chunk size the mixin must pass
        # --chunk-chars <value> to the Chatterbox subprocess so the
        # runner honors the user's override.
        captured: dict = {}

        def _fake_runner(**kwargs):
            captured.update(kwargs)
            inst = MagicMock()
            inst.start = MagicMock()
            return inst

        fake_tmp = MagicMock()
        fake_tmp.name = str(tmp_path / "sample.txt")

        app._chunk_chars_var.set(400)
        with patch("src.synthesis_orchestrator.ChatterboxRunner", autospec=True,
                   side_effect=_fake_runner), \
             patch("src.synthesis_orchestrator.resolve_chatterbox_python", autospec=True,
                   return_value=Path("python.exe")), \
             patch("src.gui_synth_mixin.threading.Thread"), \
             patch("pathlib.Path.exists", return_value=True), \
             patch("pathlib.Path.mkdir"), \
             patch("src.synthesis_orchestrator.tempfile.NamedTemporaryFile",
                   return_value=fake_tmp):
            app._start_chatterbox_subprocess(text_override="hello")

        # Restore default so other tests aren't perturbed.
        app._chunk_chars_var.set(300)

        extra = captured.get("extra_args") or []
        assert "--chunk-chars" in extra, f"expected --chunk-chars in {extra!r}"
        idx = extra.index("--chunk-chars")
        assert extra[idx + 1] == "400"

    def test_chunk_chars_default_omits_cli_flag(self, app, tmp_path):
        # At the default value (300) the mixin must NOT pass the flag,
        # so the runner's CLI default wins. Keeps default-case logs
        # clean and avoids leaking GUI state when it matches the CLI.
        captured: dict = {}

        def _fake_runner(**kwargs):
            captured.update(kwargs)
            inst = MagicMock()
            inst.start = MagicMock()
            return inst

        fake_tmp = MagicMock()
        fake_tmp.name = str(tmp_path / "sample.txt")

        app._chunk_chars_var.set(300)
        with patch("src.synthesis_orchestrator.ChatterboxRunner", autospec=True,
                   side_effect=_fake_runner), \
             patch("src.synthesis_orchestrator.resolve_chatterbox_python", autospec=True,
                   return_value=Path("python.exe")), \
             patch("src.gui_synth_mixin.threading.Thread"), \
             patch("pathlib.Path.exists", return_value=True), \
             patch("pathlib.Path.mkdir"), \
             patch("src.synthesis_orchestrator.tempfile.NamedTemporaryFile",
                   return_value=fake_tmp):
            app._start_chatterbox_subprocess(text_override="hello")

        extra = captured.get("extra_args") or []
        assert "--chunk-chars" not in extra, (
            f"expected --chunk-chars absent at default 300, got {extra!r}"
        )

    def test_pdf_mode_without_path_bails_with_no_pdf_error(self, app):
        # _input_mode is a read-only property that maps the active
        # notebook tab to 'pdf' or 'text'; switching to the Kirja tab
        # is how the real app enters PDF mode.
        app._input_nb.set("Kirja")
        app.update_idletasks()
        assert app._input_mode == "pdf"
        app._pdf_path = None
        with patch.object(app, "_fail") as mock_fail, \
             patch("src.gui_synth_mixin.ChatterboxRunner", autospec=True) as mock_runner:
            app._start_chatterbox_subprocess()
        mock_fail.assert_called_once_with(app._s("no_pdf"))
        # Must not reach runner construction.
        mock_runner.assert_not_called()

    def test_voice_pack_selection_forwards_pack_root_as_cli_flag(
        self, app, tmp_path
    ):
        # When the user picks a voicepack:<slug> voice the mixin must
        # resolve the pack root and forward it as --voice-pack <dir> so
        # the subprocess can load the bundled LoRA / metadata.
        from types import SimpleNamespace

        pack_root = tmp_path / "packs" / "my_voice"
        pack_root.mkdir(parents=True)
        fake_pack = SimpleNamespace(root=pack_root)

        captured: dict = {}

        def _fake_runner(**kwargs):
            captured.update(kwargs)
            inst = MagicMock()
            inst.start = MagicMock()
            return inst

        fake_tmp = MagicMock()
        fake_tmp.name = str(tmp_path / "sample.txt")

        # The mixin now resolves the selection via _selected_voice_pack (robust,
        # bypasses the language-filtered _current_voice re-derivation).
        with patch.object(app, "_selected_voice_pack", return_value=fake_pack), \
             patch("src.synthesis_orchestrator.ChatterboxRunner", autospec=True,
                   side_effect=_fake_runner), \
             patch("src.synthesis_orchestrator.resolve_chatterbox_python", autospec=True,
                   return_value=Path("python.exe")), \
             patch("src.gui_synth_mixin.threading.Thread"), \
             patch("pathlib.Path.exists", return_value=True), \
             patch("pathlib.Path.mkdir"), \
             patch("src.synthesis_orchestrator.tempfile.NamedTemporaryFile",
                   return_value=fake_tmp):
            app._start_chatterbox_subprocess(text_override="hello")

        extra = captured.get("extra_args") or []
        assert "--voice-pack" in extra, f"expected --voice-pack in {extra!r}"
        idx = extra.index("--voice-pack")
        assert extra[idx + 1] == str(pack_root)

    def test_non_voicepack_voice_omits_voice_pack_flag(self, app, tmp_path):
        # A regular (non-voicepack) voice must NOT trigger --voice-pack and must
        # NOT trip the non-silent guard: no pack is selected, so _selected_voice_pack
        # is None and _selection_is_voice_pack is False.
        captured: dict = {}

        def _fake_runner(**kwargs):
            captured.update(kwargs)
            inst = MagicMock()
            inst.start = MagicMock()
            return inst

        fake_tmp = MagicMock()
        fake_tmp.name = str(tmp_path / "sample.txt")

        with patch.object(app, "_selected_voice_pack", return_value=None), \
             patch.object(app, "_selection_is_voice_pack", return_value=False), \
             patch("src.synthesis_orchestrator.ChatterboxRunner", autospec=True,
                   side_effect=_fake_runner), \
             patch("src.synthesis_orchestrator.resolve_chatterbox_python", autospec=True,
                   return_value=Path("python.exe")), \
             patch("src.gui_synth_mixin.threading.Thread"), \
             patch("pathlib.Path.exists", return_value=True), \
             patch("pathlib.Path.mkdir"), \
             patch("src.synthesis_orchestrator.tempfile.NamedTemporaryFile",
                   return_value=fake_tmp):
            app._start_chatterbox_subprocess(text_override="hello")

        extra = captured.get("extra_args") or []
        assert "--voice-pack" not in extra, (
            f"expected --voice-pack absent for non-voicepack voice, got {extra!r}"
        )


# ---------------------------------------------------------------------------
# _relay_chatterbox_events — thread safety + failure propagation
# ---------------------------------------------------------------------------


class TestRelayChatterboxEvents:
    """Exercise ``SynthMixin._relay_chatterbox_events`` directly.

    This is the ONE relay implementation — UnifiedApp used to shadow it
    with a copy that lacked the try/except crash guard (a poll_event failure
    silently killed the relay thread, hanging the UI in "Converting…"). That
    override was removed; ``test_host_does_not_shadow_relay`` guards against
    it coming back. These tests pin the thread-safety + failure-propagation
    + final-drain contract.
    """

    def test_host_does_not_shadow_relay(self):
        # The crash-safe relay must live ONLY on SynthMixin. A copy on
        # UnifiedApp would shadow it via MRO and reintroduce the silent-hang
        # bug (UI stuck in "Converting…" when poll_event raises).
        from src.gui_unified import UnifiedApp
        assert "_relay_chatterbox_events" not in vars(UnifiedApp), (
            "UnifiedApp re-defined _relay_chatterbox_events; it must inherit "
            "the crash-safe SynthMixin version."
        )

    def test_final_drain_relays_events_queued_after_finished(self, app):
        # An event (incl. the terminating 'done') can land in the instant
        # `finished` flips True, after the while-loop's last poll. The final
        # drain must still relay it, or _pump_events hangs forever.
        from src.launcher_bridge import ProgressEvent

        fake_runner = MagicMock()
        type(fake_runner).finished = property(lambda _self: True)
        pending = [ProgressEvent(kind="done", total_done=1, total_chunks=1)]
        fake_runner.poll_event.side_effect = (
            lambda *a, **k: pending.pop(0) if pending else None
        )
        app._chatterbox_runner = fake_runner
        SynthMixin._relay_chatterbox_events(app)

        drained: list = []
        try:
            while True:
                drained.append(app._event_queue.get_nowait())
        except queue.Empty:
            pass
        assert any(e.kind == "done" for e in drained), (
            "final drain must relay a terminating event queued as finished flipped"
        )

    def test_cleared_runner_returns_without_dereferencing_none(self, app):
        # If the main thread cleared self._chatterbox_runner between
        # scheduling the relay thread and the thread's first read, the
        # relay must simply return — not raise AttributeError on None.
        app._chatterbox_runner = None
        # Should not raise.
        SynthMixin._relay_chatterbox_events(app)

    def test_runner_cleared_mid_drain_does_not_dereference_none(self, app):
        # Capture-at-entry pattern: even if the main thread clears the
        # attribute while the loop is running, the relay keeps using its
        # local reference and drains cleanly.
        from src.launcher_bridge import ProgressEvent

        fake_runner = MagicMock()
        ev = ProgressEvent(kind="log", raw_line="hello")

        polls = {"n": 0}

        def _poll(*_args, **_kwargs):
            # Simulate the main thread clearing the attribute mid-drain.
            app._chatterbox_runner = None
            polls["n"] += 1
            # Return the event once, then None — a real runner yields None
            # when its queue is empty, which the final-drain loop relies on
            # to terminate.
            return ev if polls["n"] == 1 else None

        fake_runner.poll_event.side_effect = _poll

        # finished returns False once, then True to exit the loop.
        calls = {"n": 0}

        def _finished_getter(_self):
            calls["n"] += 1
            return calls["n"] > 1

        type(fake_runner).finished = property(_finished_getter)  # type: ignore[misc]

        app._chatterbox_runner = fake_runner
        SynthMixin._relay_chatterbox_events(app)

        # The event must have been routed even though the attribute was
        # cleared mid-drain.
        drained: list = []
        try:
            while True:
                drained.append(app._event_queue.get_nowait())
        except queue.Empty:
            pass
        assert any(e.kind == "log" and e.raw_line == "hello" for e in drained)

    def test_poll_event_exception_enqueues_error_event(self, app):
        # A raising poll_event (e.g. BrokenPipeError) must not silently
        # kill the relay thread. The handler logs the exception and
        # enqueues a synthetic error event so _pump_events drives the UI
        # into the _fail path.
        fake_runner = MagicMock()

        class _BrokenPipe(Exception):
            pass

        fake_runner.poll_event.side_effect = _BrokenPipe("pipe closed")
        type(fake_runner).finished = property(lambda _self: False)  # type: ignore[misc]

        app._chatterbox_runner = fake_runner

        SynthMixin._relay_chatterbox_events(app)

        # Exactly one error event should be on the queue.
        drained: list = []
        try:
            while True:
                drained.append(app._event_queue.get_nowait())
        except queue.Empty:
            pass
        errors = [e for e in drained if e.kind == "error"]
        assert len(errors) == 1, f"expected one error event, got {drained!r}"
        assert "pipe closed" in errors[0].raw_line

    def test_poll_event_exception_is_logged(self, app, caplog):
        # The relay's exception handler logs via the module logger so
        # crashes are visible in the bundled log without having to wait
        # for the error event to bubble through the UI.
        fake_runner = MagicMock()
        fake_runner.poll_event.side_effect = RuntimeError("boom")
        type(fake_runner).finished = property(lambda _self: False)  # type: ignore[misc]
        app._chatterbox_runner = fake_runner

        with caplog.at_level("ERROR", logger="src.gui_synth_mixin"):
            SynthMixin._relay_chatterbox_events(app)

        assert any(
            "relay thread crashed" in rec.getMessage().lower()
            for rec in caplog.records
        ), f"expected log about relay crash, got {[r.getMessage() for r in caplog.records]}"


class TestProgressIndeterminate:
    """The progress bar animates (indeterminate) while the engine loads — the
    Chatterbox model load is a long silent window — and switches to a real
    percentage on the first chunk, so the run never looks frozen."""

    def test_begin_sets_indeterminate(self, app) -> None:
        app._begin_progress_indeterminate()
        try:
            assert app._progress_indeterminate is True
            assert app._progress_bar.cget("mode") == "indeterminate"
        finally:
            app._progress_to_determinate()

    def test_to_determinate_switches_back(self, app) -> None:
        app._begin_progress_indeterminate()
        app._progress_to_determinate()
        assert app._progress_indeterminate is False
        assert app._progress_bar.cget("mode") == "determinate"

    def test_to_determinate_is_idempotent(self, app) -> None:
        # Safe to call when already determinate (terminal paths call it
        # unconditionally).
        app._progress_to_determinate()
        app._progress_to_determinate()
        assert app._progress_indeterminate is False

    def test_pump_setup_loading_sets_status(self, app) -> None:
        from src.launcher_bridge import ProgressEvent

        app._synth_running = False  # so _pump_events doesn't reschedule
        app._event_queue.put(
            ProgressEvent(kind="setup_loading", raw_line="[setup] loading TTS engine...")
        )
        app._pump_events()
        assert app._status_label_val.cget("text") == app._s("loading_engine")

    def test_pump_first_chunk_switches_to_determinate(self, app) -> None:
        from src.launcher_bridge import ProgressEvent

        app._begin_progress_indeterminate()
        app._synth_running = False
        app._event_queue.put(
            ProgressEvent(kind="chunk", total_done=5, total_chunks=10)
        )
        with patch.object(app, "_update_synthesizing_strip", lambda ev: None):
            app._pump_events()
        assert app._progress_indeterminate is False
        assert app._progress_bar.cget("mode") == "determinate"


class TestChatterboxPlanCleanup:
    """The Chatterbox build's tempfiles (a .docx pre-extraction, a sample/text
    snippet) must be cleaned when the run reaches idle. The GUI keeps the whole
    plan so _set_idle_state can call plan.cleanup(); keeping only plan.runner
    used to leak those tempfiles on every Chatterbox run with .docx/sample."""

    def test_idle_cleans_up_stored_plan(self, app):
        calls = {"n": 0}

        class _FakePlan:
            def cleanup(self) -> None:
                calls["n"] += 1

        app._chatterbox_plan = _FakePlan()
        app._set_idle_state()
        assert calls["n"] == 1, "plan.cleanup() must run when the run goes idle"
        assert app._chatterbox_plan is None, "plan handle must be cleared after cleanup"

    def test_idle_without_plan_does_not_crash(self, app):
        # In-process (Edge/Piper) runs never build a Chatterbox plan; idle must
        # tolerate the absence (getattr-guarded) without raising.
        app._chatterbox_plan = None
        app._set_idle_state()
        assert app._chatterbox_plan is None
