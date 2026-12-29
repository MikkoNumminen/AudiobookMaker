"""Synthesis orchestration mixin for the AudiobookMaker GUI."""

from __future__ import annotations

import logging
import queue
import threading
import tkinter as tk
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Optional, Protocol

from src.launcher_bridge import ChatterboxRunner, ProgressEvent
from src.process_lock import BusyMark
from src.synthesis_orchestrator import (
    ChatterboxBuildError,
    ChatterboxRequest,
    build_chatterbox_runner,
    needs_ocr,
)

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from src.tts_base import Voice

    class _SynthHost(Protocol):
        """Static contract describing host attributes SynthMixin reads/writes."""

        # Run-state flags
        _synth_running: bool
        _cancel_requested: bool
        _cancel_flag: threading.Event

        # Widgets (CTk/Tk — typed as Any to avoid heavy stub deps)
        _listen_btn: Any
        _convert_btn: Any
        _sample_btn: Any
        _cancel_btn: Any
        _open_folder_btn: Any
        _progress_bar: Any
        _status_label_val: Any
        _eta_label: Any
        _text_widget: Any
        _output_mode_cb: Any
        _speed_cb: Any
        _log_text: Any

        # Tk variables
        _ref_audio_var: Any
        _voice_desc_var: Any

        # Input/output state
        _input_mode: str
        _pdf_path: Optional[str]
        _text_has_placeholder: bool
        _output_path: Optional[str]
        _output_user_chosen: bool
        _resume_out_dir: Optional[str]
        _starting_job: Any
        _ui_lang: str

        # Runtime plumbing
        _chatterbox_runner: Optional[ChatterboxRunner]
        _event_queue: "queue.Queue[ProgressEvent]"
        POLL_INTERVAL_MS: int

        # Methods
        def _s(self, key: str) -> str: ...
        def after(self, ms: int, func: Optional[Callable[..., Any]] = ...) -> str: ...
        def _fail(self, msg: str) -> None: ...
        def _clear_log(self) -> None: ...
        def _append_log(self, line: str) -> None: ...
        def _append_log_error(self, line: str) -> None: ...
        def _append_log_warning(self, line: str) -> None: ...
        def _append_log_success(self, line: str) -> None: ...
        def _current_voice(self) -> "Optional[Voice]": ...
        def _current_language(self) -> str: ...
        def _describe_job(self) -> Any: ...

    _Base = _SynthHost
else:
    _Base = object


# The engine drops speech from a chunk of more than about 540 characters.
MIN_CHUNK_CHARS, MAX_CHUNK_CHARS = 100, 450


class SynthMixin(_Base):
    """Mixin providing synthesis orchestration (in-process and subprocess).

    Expects the host class to provide:
    - Various state attributes (_synth_running, _cancel_flag, etc.)
    - UI widget references
    - self._s(key), self.after(ms, cb), etc.
    """

    def _set_running_state(self) -> None:
        self._synth_running = True
        # An update started from another window closes this one too.
        held = self.__dict__.get("_busy_mark")
        if held is not None:
            held.release()
        self._busy_mark = BusyMark()
        self._busy_mark.hold()
        # The run now starting has recorded no job yet. Keeping the last one
        # would let a sample's end delete a failed book's Continue.
        self._job_state = None
        self._chatterbox_last_mp3 = ""
        self._run_error = ""
        # Chunks this run gives up on (runner "[skipped]" lines), repeated
        # under the success line when it finishes.
        self._skipped_chunks = []
        # Hosts that render a "done in Xs" strip read this attribute
        # from _update_done_strip; hosts that don't simply ignore it.
        # Setting unconditionally keeps the two run-state paths unified.
        self._synth_started_at = datetime.now()
        self._cancel_requested = False
        self._cancel_flag.clear()
        self._listen_btn.configure(state="disabled")
        self._convert_btn.configure(state="disabled")
        self._sample_btn.configure(state="disabled")
        # The last run may have left it as a disabled "Cancelling...".
        self._cancel_btn.configure(text=self._s("cancel"), state="normal")
        self._cancel_btn.grid()
        self._open_folder_btn.configure(state="disabled")
        self._progress_bar.grid()
        # Animate immediately (indeterminate) instead of sitting at a static 0:
        # the Chatterbox engine can take tens of seconds — minutes on a first
        # run — to load its models before the first chunk, and a frozen 0% bar
        # reads as a hang. The first chunk switches it to a real percentage.
        self._begin_progress_indeterminate()
        self._status_label_val.configure(
            text=self._s("making_sample") if getattr(self, "_is_sample_run", False)
            else self._s("converting")
        )
        self._eta_label.configure(text="")
        self._clear_log()

    def _set_idle_state(self) -> None:
        self._synth_running = False
        mark = getattr(self, "_busy_mark", None)
        if mark is not None:
            mark.release()
        self._listen_btn.configure(state="normal")
        self._convert_btn.configure(state="normal")
        self._sample_btn.configure(state="normal")
        # Re-enable the Open-folder button so the user can browse the
        # output the moment synthesis returns control. Runner reference
        # is cleared here too — _on_synth_exit double-clears, which is
        # harmless and keeps belt-and-suspenders for non-exit idle paths
        # (e.g. successful "done" event handling in UnifiedApp).
        self._open_folder_btn.configure(state="normal")
        self._chatterbox_runner = None
        # Delete any tempfiles the Chatterbox build materialised (a .docx
        # pre-extraction, or a sample / pasted-text snippet). The subprocess
        # has finished reading them by the time the run reaches idle, so they
        # are safe to remove; cleanup() is best-effort and idempotent. Storing
        # only plan.runner used to drop the plan, leaking these on every
        # Chatterbox run with .docx or sample input.
        plan = getattr(self, "_chatterbox_plan", None)
        if plan is not None:
            plan.cleanup()
            self._chatterbox_plan = None
        self._cancel_btn.grid_remove()
        # Idle means nothing is converting — the bar is conversion-only
        # clutter now. Status label stays so "Valmis!" / sample path is
        # still readable. Stop any indeterminate animation and reset to a
        # clean determinate state so the next run starts fresh.
        self._progress_to_determinate()
        self._progress_bar.grid_remove()

    def _begin_progress_indeterminate(self) -> None:
        """Animate the progress bar with no known total yet.

        Used at run start (and while the Chatterbox engine loads) so the run
        shows motion before the first chunk arrives. ``_progress_to_determinate``
        switches it back to a real 0..1 fraction once progress is known.
        """
        self._progress_indeterminate = True
        self._progress_bar.configure(mode="indeterminate")
        self._progress_bar.start()

    def _progress_to_determinate(self) -> None:
        """Switch the bar to a real 0..1 fraction (idempotent)."""
        if getattr(self, "_progress_indeterminate", False):
            self._progress_bar.stop()
            self._progress_bar.configure(mode="determinate")
            self._progress_indeterminate = False

    def _chunk_chars(self) -> int:
        """The Chatterbox chunk size to use.

        300 is the runner's own default. The box limits only its arrows, not
        what is typed into it.
        """
        chunk_var = getattr(self, "_chunk_chars_var", None)
        if chunk_var is None:
            return 300
        try:
            return max(MIN_CHUNK_CHARS, min(MAX_CHUNK_CHARS, int(chunk_var.get())))
        except (ValueError, tk.TclError):
            return 300

    # ---- Chatterbox subprocess ----------------------------------------

    def _start_chatterbox_subprocess(
        self,
        text_override: Optional[str] = None,
        output_basename_override: Optional[str] = None,
        job: Any = None,
    ) -> None:
        """Spawn the Chatterbox runner. ``text_override`` lets the
        sample flow inject a 500-char snippet without changing the
        widget. ``output_basename_override`` controls the temp file
        stem so the runner produces ``<out_dir>/<stem>/00_full.mp3``.

        Widget state is captured on the main thread and frozen into a
        :class:`ChatterboxRequest`; the actual tempfile + argv assembly
        happens inside :func:`build_chatterbox_runner` in the orchestrator.

        With *job*, a saved :class:`job_state.JobState`, that job is run
        again and the widgets are not looked at.
        """
        from src.gui_unified import _REPO_ROOT
        from src.synthesis_orchestrator import default_output_dir

        if job is not None:
            self._starting_job = job
            self._build_and_launch(ChatterboxRequest(
                input_mode=job.input_mode,
                pdf_path=job.pdf_path,
                input_text=job.input_text,
                output_path_hint=(str(Path(job.out_dir) / "continued.mp3")
                                  if job.out_dir else job.output_path_hint),
                reference_audio=job.reference_audio,
                chunk_chars=job.chunk_chars or 300,
                language=job.language or "fi",
                voice_pack_path=job.voice_pack_path,
            ), _REPO_ROOT / "scripts" / "generate_chatterbox_audiobook.py",
                default_output_dir())
            return

        request = self._chatterbox_request(
            text_override, output_basename_override)
        if request is None:
            return
        if text_override is None:
            self._starting_job = self._describe_job()
        self._run_chatterbox(request)

    def _run_chatterbox(self, request: ChatterboxRequest) -> None:
        from src.gui_unified import _REPO_ROOT
        from src.synthesis_orchestrator import default_output_dir

        self._build_and_launch(
            request, _REPO_ROOT / "scripts" / "generate_chatterbox_audiobook.py",
            default_output_dir())

    def _chatterbox_request(
        self,
        text_override: Optional[str] = None,
        output_basename_override: Optional[str] = None,
    ) -> Optional[ChatterboxRequest]:
        """What the window shows now, as a job for the Chatterbox runner.

        None when the selected voice pack cannot be found; the run has then
        been ended with a message.
        """
        # Gather widget state before handing off.
        content: Optional[str] = None
        if text_override is None and self._input_mode == "text":
            content = self._text_widget.get("1.0", tk.END).strip()
            if self._text_has_placeholder:
                content = ""

        # The working files go next to the MP3, on the drive the user chose,
        # or where the job being continued already has them.
        output_path_hint = self._output_path or None
        if self._resume_out_dir:
            output_path_hint = str(Path(self._resume_out_dir) / "continued.mp3")

        # Voice pack root: when the user picked a ``voicepack:<slug>`` voice the
        # subprocess needs --voice-pack <dir> so the runner clones from the
        # pack's clip and loads its LoRA adapter. Resolve it ROBUSTLY (see
        # _selected_voice_pack — independent of the language-filtered
        # re-derivation _current_voice relies on, which could miss and silently
        # synthesize in the default voice: the field bug where an imported pack
        # came out sounding like Grandmom).
        # A reference recording takes the place of the pack.
        reference = self._ref_audio_var.get() or None
        find_pack = getattr(self, "_pack_for_run", None)
        voice_pack_path: Optional[str] = find_pack() if find_pack else None

        # Non-silent guard: a pack IS selected but couldn't be resolved to a
        # directory — never degrade to a Grandmom run that looks fine but is the
        # wrong voice. Surface it so the user can re-import the pack.
        pack_selected = getattr(self, "_selection_is_voice_pack", lambda: False)()
        if pack_selected and voice_pack_path is None and not reference:
            self._fail(self._s("voice_pack_unresolved"))
            return None

        return ChatterboxRequest(
            input_mode=self._input_mode,
            pdf_path=self._pdf_path,
            input_text=content,
            text_override=text_override,
            output_basename_override=output_basename_override,
            output_path_hint=output_path_hint,
            reference_audio=reference,
            chunk_chars=self._chunk_chars(),
            # Language routing: EN -> base multilingual model + bundled ref
            # clip. FI -> Finnish T3 finetune.
            # See memory/project_english_grandmom.md.
            language=self._current_language(),
            voice_pack_path=voice_pack_path,
        )

    def _build_and_launch(
        self, request: ChatterboxRequest, runner_script: Path,
        default_out_dir: Path,
    ) -> None:
        """Read the book of *request* and start its runner."""
        result: dict = {}

        def work() -> None:
            try:
                result["scanned"] = reads_book and needs_ocr(request.pdf_path)
                result["plan"] = build_chatterbox_runner(
                    request, runner_script, default_out_dir)
            except ChatterboxBuildError as err:
                logger.exception("could not build the conversion")
                result["error"] = self._s(err.kind)
            except Exception as exc:
                logger.exception("could not start the conversion")
                result["error"] = str(exc)
            if "abandoned" in result and "plan" in result:
                result["plan"].cleanup()

        def done() -> None:
            plan = result.get("plan")
            if plan is None:
                self._fail(result["error"])
            else:
                self._launch_chatterbox(plan, runner_script)

        def cancelled() -> None:
            # The page being read cannot be interrupted. Let the thread end
            # by itself; the pages it finishes are kept for the next time.
            result["abandoned"] = True
            if "plan" in result:
                result["plan"].cleanup()
            self._set_idle_state()
            self._status_label_val.configure(text=self._s("cancelled"))

        reads_book = bool(request.text_override is None
                          and request.input_mode == "pdf" and request.pdf_path)
        if not reads_book:
            work()
            done()
            return
        # A book is read on a thread: seconds for a long one, minutes when
        # its pages are scanned.
        self._run_off_thread(
            work, done, cancelled, lambda: self._show_reading(result))

    def _show_reading(self, result: dict) -> None:
        """Say that the book is being read, and when it is a slow scan."""
        key = "ocr_reading" if result.get("scanned") else "reading_book"
        if result.get("shown") != key:
            result["shown"] = key
            self._append_log(self._s(key))
            self._status_label_val.configure(text=self._s(key))

    def _run_off_thread(
        self, work: Callable[[], None], done: Callable[[], None],
        cancelled: Callable[[], None], waiting: Callable[[], None],
    ) -> None:
        """Run *work* on a thread, then *done* on the UI thread.

        *waiting* is called over and over until then. Cancel calls
        *cancelled* at once instead of *done*.
        """
        thread = threading.Thread(target=work, daemon=True, name="ocr")
        thread.start()

        def poll() -> None:
            if self._cancel_requested:
                cancelled()
            elif thread.is_alive():
                waiting()
                self.after(self.POLL_INTERVAL_MS, poll)
            else:
                done()

        self.after(self.POLL_INTERVAL_MS, poll)

    def _launch_chatterbox(self, plan, runner_script) -> None:
        """Start the runner of a finished *plan*. UI thread only."""
        self._chatterbox_runner = plan.runner
        # Keep the whole plan, not just plan.runner — _set_idle_state calls
        # plan.cleanup() to delete the build's tempfiles when the run ends.
        self._chatterbox_plan = plan
        self._append_log(f"Input: {plan.input_label}")
        self._append_log(f"Output: {plan.out_dir}")
        for note in plan.notes:
            self._append_log_warning(note)
        self._append_log("Engine: chatterbox_grandmom")
        # Diagnostic provenance: WHICH script file and WHICH venv python this
        # run uses. A stale runner script, or a second venv (repair fixes one
        # while synthesis uses another), is invisible without these two lines.
        self._append_log(f"Runner: {runner_script}")
        self._append_log(f"Venv: {plan.runner.python_exe}")

        try:
            plan.runner.start()
        except Exception as exc:
            self._fail(self._s("subprocess_failed").format(error=exc))
            return

        # Record the job only once the subprocess is actually up. Saving
        # earlier would leave a "resumable" job behind for a run that never
        # produced a single cached chunk, and Continue would then offer to
        # resume nothing.
        #
        # A sample run is excluded: it is a 500-character snippet, it finishes
        # in seconds, and offering to continue one would be noise.
        if not getattr(self, "_is_sample_run", False):
            recorder = getattr(self, "_record_job_start", None)
            if recorder is not None:
                try:
                    recorder()
                except Exception:
                    logger.exception("could not record job start")

        threading.Thread(
            target=self._relay_chatterbox_events, daemon=True,
            name="chatterbox-relay",
        ).start()

    def _relay_chatterbox_events(self) -> None:
        # Capture the runner reference once at entry. The main thread may
        # clear ``self._chatterbox_runner`` mid-drain (see _set_idle_state
        # around line 121); without this capture the loop would race on
        # the attribute and could dereference None. A local reference is
        # simpler than a lock — the runner object itself is still valid
        # until its subprocess reaps, and we're the last reader.
        runner = self._chatterbox_runner
        if runner is None:
            return
        def forward(ev) -> None:
            # Stamp the run, so the pump can drop this event if it is read
            # after the run is over (see _pump_events).
            ev.origin = runner
            self._event_queue.put(ev)

        try:
            while not runner.finished:
                ev = runner.poll_event(timeout=0.2)
                if ev is not None:
                    forward(ev)
            # Final drain: an event (including the terminating 'done'/'exit')
            # can be queued in the instant ``finished`` flips True, after the
            # while-loop's last poll. Without this, that last event is
            # stranded and _pump_events hangs forever in "Converting…".
            while True:
                ev = runner.poll_event(timeout=0.0)
                if ev is None:
                    break
                forward(ev)
        except Exception as exc:
            # Broken pipes, decoder errors, or any other unexpected
            # failure from poll_event must not silently kill the relay
            # thread — the UI would then hang forever waiting for a
            # "done" event that never arrives. Log for diagnostics and
            # enqueue a synthetic error event so _pump_events surfaces
            # the failure via the normal _fail() path.
            logger.exception("Chatterbox relay thread crashed")
            try:
                self._event_queue.put(
                    ProgressEvent(kind="error", raw_line=f"relay: {exc}",
                                  origin=runner)
                )
                # The pump reports an error when the run ends. It ends here.
                self._event_queue.put(ProgressEvent(kind="exit", origin=runner))
            except Exception:
                # Queue put should not raise for an unbounded Queue, but
                # if something truly broken happens we must not re-raise
                # inside the daemon thread.
                logger.exception("Failed to enqueue relay failure event")

    # ------------------------------------------------------------------
    # Cancel
    # ------------------------------------------------------------------

    def _request_cancel(self) -> None:
        self._cancel_requested = True
        self._cancel_flag.set()
        self._cancel_btn.configure(text=self._s("cancelling"), state="disabled")
        if self._chatterbox_runner is not None:
            self._chatterbox_runner.cancel()
