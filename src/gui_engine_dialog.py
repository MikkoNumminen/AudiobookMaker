"""Engine manager page: install, repair and uninstall TTS engines.

:class:`EngineManagerView` lives in the main window's stacked view container.
"""

from __future__ import annotations

import logging
import os
import queue
import threading
import tkinter as tk
from pathlib import Path
from tkinter import messagebox
from typing import Optional

import customtkinter as ctk

from src import gui_style
from src.process_lock import BusyMark, any_process_busy

logger = logging.getLogger(__name__)


_ENGINE_MGR_STRINGS = {
    "fi": {
        "title": "Moottoreiden hallinta",
        "system": "Järjestelmä",
        "gpu": "Näytönohjain",
        "no_gpu": "Ei NVIDIA-GPU:ta",
        "disk": "Levytila",
        "python": "Python 3.11",
        "py_found": "Asennettu",
        "py_missing": "Ei asennettu (asentuu Chatterboxin yhteydessä)",
        "engines": "Moottorit",
        "installed": "Asennettu",
        "not_installed": "Ei asennettu",
        "available": "Käytettävissä",
        "install_btn": "Asenna",
        "uninstall_btn": "Poista",
        "repair_btn": "Korjaa",
        "cancel_btn": "Peruuta asennus",
        "installing": "Asennetaan...",
        "step": "Vaihe",
        "of": "/",
        "close": "Sulje",
        "back": "Takaisin",
        "prereq_fail": "Esivaatimukset eivät täyty:",
        "confirm_uninstall": "Haluatko varmasti poistaa moottorin?",
        "confirm_models": "Poistetaanko myös moottorin mallitiedostot ({gb} Gt)? Muut ohjelmat voivat käyttää samoja tiedostoja. Säilytä ne, jos aiot asentaa moottorin uudelleen.",
        "uninstall_done": "Poistettu.",
        "install_done": "Asennus valmis.",
        "install_failed": "Asennus epäonnistui:",
        "synth_running_wait": "Muunnos on käynnissä. Odota, että se valmistuu, ennen kuin asennat, korjaat tai poistat moottorin.",
        "busy": "Toinen asennus tai poisto on kesken. Odota, että se valmistuu.",
        "cancelling": "Perutaan...",
        "uninstalling": "Poistetaan...",
        "uninstall_nothing": "Poistettavia tiedostoja ei löytynyt.",
        "uninstall_failed": "Poisto jäi kesken. Sulje ohjelmat, jotka käyttävät moottoria, ja yritä uudelleen:",
        "error_on_clipboard": "Virhe on kopioitu leikepöydälle. Liitä se kehittäjälle.",
    },
    "en": {
        "title": "Engine manager",
        "system": "System",
        "gpu": "Graphics card",
        "no_gpu": "No NVIDIA GPU",
        "disk": "Disk space",
        "python": "Python 3.11",
        "py_found": "Installed",
        "py_missing": "Not installed (installed with Chatterbox)",
        "engines": "Engines",
        "installed": "Installed",
        "not_installed": "Not installed",
        "available": "Available",
        "install_btn": "Install",
        "uninstall_btn": "Uninstall",
        "repair_btn": "Repair",
        "cancel_btn": "Cancel install",
        "installing": "Installing...",
        "step": "Step",
        "of": "/",
        "close": "Close",
        "back": "Back",
        "prereq_fail": "Prerequisites not met:",
        "confirm_uninstall": "Really uninstall this engine?",
        "confirm_models": "Delete the engine's model files too ({gb} GB)? Other programs may use the same files. Keep them if you plan to install the engine again.",
        "uninstall_done": "Uninstalled.",
        "install_done": "Install complete.",
        "install_failed": "Install failed:",
        "synth_running_wait": "A conversion is running. Wait for it to finish before installing, repairing or uninstalling an engine.",
        "busy": "Another install or uninstall is running. Wait for it to finish.",
        "cancelling": "Cancelling...",
        "uninstalling": "Uninstalling...",
        "uninstall_nothing": "There were no files to remove.",
        "uninstall_failed": "The uninstall did not finish. Close the programs that use the engine and try again:",
        "error_on_clipboard": "Error copied to clipboard. Paste it to your developer.",
    },
}


class EngineManagerView(ctk.CTkFrame):
    """Embedded settings page, swapped in via tkraise().

    A back-arrow button returns to the main audiobook view. The rows are
    filled in by :meth:`refresh` when the page is shown, not at start-up:
    looking at the graphics card, Python and the engines takes a moment.
    """

    def __init__(self, parent, ui_lang: str = "fi", on_back=None, host=None) -> None:
        super().__init__(parent, fg_color="transparent")
        self._ui_lang = ui_lang
        self._strings = _ENGINE_MGR_STRINGS.get(ui_lang, _ENGINE_MGR_STRINGS["fi"])
        self._on_back = on_back
        # The main window, so install/repair can refuse while a synth is
        # running (pip must not overwrite DLLs the live runner holds locked).
        self._host = host
        self._cancel_event: Optional[threading.Event] = None
        self._install_thread: Optional[threading.Thread] = None
        self._progress_queue: "queue.Queue" = queue.Queue()
        self._engine_rows: dict[str, dict] = {}
        self._size_queue: "queue.Queue" = queue.Queue()
        self._shown = False

        self._build_ui()

    # Convenience alias so external callers can request a data refresh.
    def refresh(self) -> None:
        self._shown = True
        self._refresh_system_info()
        self._refresh_engine_rows()

    def _s(self, key: str) -> str:
        return self._strings.get(key, key)

    def _build_ui(self) -> None:
        # Header row with back arrow + title.
        header = ctk.CTkFrame(self, fg_color="transparent")
        header.grid(row=0, column=0, sticky="ew", padx=12, pady=(12, 6))
        header.columnconfigure(1, weight=1)

        # Secondary-style back button: slate surface (not accent blue) with a
        # bold chevron glyph so the direction reads at a glance.
        self._back_btn = ctk.CTkButton(
            header,
            text=f"\u2B9C  {self._s('back')}",
            width=110,
            height=36,
            corner_radius=gui_style.RADIUS_SM,
            fg_color=gui_style.BTN_SECONDARY_BG,
            hover_color=gui_style.BTN_SECONDARY_HOVER,
            text_color=gui_style.TEXT_PRIMARY,
            font=gui_style.font_button(),
            command=self._on_back_click,
            anchor="w",
        )
        self._back_btn.grid(row=0, column=0, sticky="w")

        self._title_lbl = ctk.CTkLabel(
            header, text=self._s("title"),
            font=ctk.CTkFont(size=16, weight="bold"),
        )
        self._title_lbl.grid(row=0, column=1, sticky="w", padx=(12, 0))

        self.columnconfigure(0, weight=1)
        self.rowconfigure(2, weight=1)  # Engines section stretches.

        # System info section
        sys_frame = ctk.CTkFrame(self)
        sys_frame.grid(row=1, column=0, sticky="ew", padx=12, pady=6)
        sys_frame.columnconfigure(0, weight=1)

        self._system_header_lbl = ctk.CTkLabel(
            sys_frame, text=self._s("system"),
            font=ctk.CTkFont(weight="bold", size=14),
        )
        self._system_header_lbl.grid(row=0, column=0, sticky="w", padx=8, pady=(8, 4))

        self._gpu_label = ctk.CTkLabel(sys_frame, text="...", anchor="w")
        self._gpu_label.grid(row=1, column=0, sticky="ew", padx=8, pady=2)
        self._disk_label = ctk.CTkLabel(sys_frame, text="...", anchor="w")
        self._disk_label.grid(row=2, column=0, sticky="ew", padx=8, pady=2)
        self._py_label = ctk.CTkLabel(sys_frame, text="...", anchor="w")
        self._py_label.grid(row=3, column=0, sticky="ew", padx=8, pady=(2, 8))

        # Engines section
        eng_frame = ctk.CTkFrame(self)
        eng_frame.grid(row=2, column=0, sticky="nsew", padx=12, pady=6)
        eng_frame.columnconfigure(0, weight=1)
        eng_frame.rowconfigure(1, weight=1)

        self._engines_header_lbl = ctk.CTkLabel(
            eng_frame, text=self._s("engines"),
            font=ctk.CTkFont(weight="bold", size=14),
        )
        self._engines_header_lbl.grid(row=0, column=0, sticky="w", padx=8, pady=(8, 4))

        self._engines_container = ctk.CTkFrame(eng_frame, fg_color="transparent")
        self._engines_container.grid(row=1, column=0, sticky="nsew", padx=4, pady=4)
        self._engines_container.columnconfigure(0, weight=1)

        # Progress section (hidden until install starts)
        self._progress_frame = ctk.CTkFrame(self)
        self._progress_step_lbl = ctk.CTkLabel(
            self._progress_frame, text="", anchor="w",
        )
        self._progress_step_lbl.pack(fill=tk.X, padx=8, pady=(8, 2))
        self._progress_bar = ctk.CTkProgressBar(self._progress_frame)
        self._progress_bar.pack(fill=tk.X, padx=8, pady=2)
        self._progress_bar.set(0)
        self._progress_msg_lbl = ctk.CTkLabel(
            self._progress_frame, text="", anchor="w",
        )
        self._progress_msg_lbl.pack(fill=tk.X, padx=8, pady=(2, 4))
        self._cancel_btn = ctk.CTkButton(
            self._progress_frame, text=self._s("cancel_btn"),
            command=self.cancel_install, width=140,
        )
        self._cancel_btn.pack(anchor="e", padx=8, pady=(0, 8))
        # Grid row reserved; shown via .grid() during install.
        self._progress_row = 3

    def _on_back_click(self) -> None:
        if self._on_back:
            self._on_back()

    def set_language(self, ui_lang: str) -> None:
        """Re-localize all visible widgets to ``ui_lang``.

        Called by the main window when the user toggles Suomi/English — the
        view is built once at startup and kept in the stacked grid, so
        without this the header and section titles remain stuck in whatever
        language was active when the app opened.
        """
        self._ui_lang = ui_lang
        self._strings = _ENGINE_MGR_STRINGS.get(ui_lang, _ENGINE_MGR_STRINGS["fi"])
        self._back_btn.configure(text=f"\u2B9C  {self._s('back')}")
        self._title_lbl.configure(text=self._s("title"))
        self._system_header_lbl.configure(text=self._s("system"))
        self._engines_header_lbl.configure(text=self._s("engines"))
        # Re-render dynamic rows so status text ("Installed", "Uninstall")
        # picks up the new language.
        self._cancel_btn.configure(text=self._s("cancel_btn"))
        if self._shown:
            self._refresh_system_info()
            self._refresh_engine_rows()

    def _refresh_system_info(self) -> None:
        from src.system_checks import detect_gpu, check_disk_space, find_python311

        gpu = detect_gpu()
        if gpu.has_nvidia:
            memory = f"  ({gpu.vram_mb / 1024:.1f} GB VRAM)" if gpu.vram_mb else ""
            self._gpu_label.configure(
                text=f"  {self._s('gpu')}: {gpu.gpu_name}{memory}",
                text_color="green",
            )
        else:
            self._gpu_label.configure(
                text=f"  {self._s('gpu')}: {self._s('no_gpu')}",
                text_color="gray",
            )

        disk = check_disk_space(str(Path.home()))
        self._disk_label.configure(
            text=f"  {self._s('disk')}: {disk.free_gb:.1f} GB / {disk.total_gb:.1f} GB",
            text_color="green" if disk.free_gb >= 16 else "orange",
        )

        py = find_python311()
        if py.found:
            self._py_label.configure(
                text=f"  {self._s('python')}: {self._s('py_found')} ({py.version})",
                text_color="green",
            )
        else:
            self._py_label.configure(
                text=f"  {self._s('python')}: {self._s('py_missing')}",
                text_color="gray",
            )

    def _estimate_text(self, installer) -> str:
        """Roughly what installing would download, e.g. "~12 GB"."""
        est = sum(step.estimated_size_mb for step in installer.get_steps())
        return f"~{self._fmt_size_mb(est)}" if est > 0 else ""

    def _measure_installed(self, installers: list) -> None:
        """Fill in what the installed engines take on disk.

        On a thread: an engine folder holds tens of thousands of files.
        """
        rows = self._engine_rows

        def work() -> None:
            for installer in installers:
                try:
                    total = sum(
                        os.path.getsize(path) for path in installer.installed_files()
                    )
                    text = self._fmt_size_mb(total / (1024 * 1024)) if total else ""
                except OSError:
                    text = ""  # files came or went while they were counted
                self._size_queue.put((rows, installer.engine_id, text))

        thread = threading.Thread(target=work, daemon=True, name="engine-size")
        thread.start()

        def poll() -> None:
            alive = thread.is_alive()
            while not self._size_queue.empty():
                measured, engine_id, text = self._size_queue.get_nowait()
                if measured is self._engine_rows:  # not rebuilt meanwhile
                    measured[engine_id]["size"].configure(text=text)
            if alive:
                self.after(200, poll)

        self.after(200, poll)

    @staticmethod
    def _fmt_size_mb(size_mb: float) -> str:
        if size_mb >= 1024:
            return f"{size_mb / 1024:.1f} GB"
        if size_mb >= 10:
            return f"{size_mb:.0f} MB"
        return f"{size_mb:.1f} MB"

    def _refresh_engine_rows(self) -> None:
        # Clear existing rows
        for child in self._engines_container.winfo_children():
            child.destroy()
        self._engine_rows = {}

        from src.engine_installer import list_installable

        installed = [
            installer for grid_row, installer in enumerate(list_installable())
            if self._build_installer_row(installer, grid_row)
        ]
        if installed:
            self._measure_installed(installed)

    def _build_installer_row(self, installer, grid_row: int) -> bool:
        """Render one Install/Uninstall row. True when it is installed."""
        row = ctk.CTkFrame(self._engines_container)
        row.grid(row=grid_row, column=0, sticky="ew", padx=4, pady=4)
        row.columnconfigure(1, weight=1)

        name_lbl = ctk.CTkLabel(
            row, text=installer.display_name, anchor="w",
            font=ctk.CTkFont(weight="bold"),
        )
        name_lbl.grid(row=0, column=0, sticky="w", padx=(8, 4), pady=4)

        installed = installer.is_installed()
        status_text = self._s("installed") if installed else self._s("not_installed")
        status_color = "green" if installed else "gray"
        status_lbl = ctk.CTkLabel(
            row, text=status_text, text_color=status_color, anchor="w",
        )
        status_lbl.grid(row=0, column=1, sticky="w", padx=4, pady=4)

        # Size: an estimate until it is installed, then what it takes on disk
        # (see _measure_installed).
        size_lbl = ctk.CTkLabel(
            row, text="" if installed else self._estimate_text(installer), text_color=("gray40", "gray70"),
            anchor="e",
        )
        size_lbl.grid(row=0, column=2, sticky="e", padx=(4, 8), pady=4)

        # Action buttons live in a small container at column 3 so an
        # installed engine can offer Repair beside Uninstall. Repair
        # (force-reinstall the pinned chain) is the only GUI path that fixes a
        # drifted/broken venv — the "Could not import module 'LlamaModel'"
        # failure — which was previously reachable only from the CLI.
        btn_box = ctk.CTkFrame(row, fg_color="transparent")
        btn_box.grid(row=0, column=3, padx=(4, 8), pady=4)
        if installed:
            repair_btn = ctk.CTkButton(
                btn_box, text=self._s("repair_btn"),
                command=lambda inst=installer: self._on_repair(inst),
                width=90,
            )
            repair_btn.pack(side=tk.LEFT, padx=(0, 4))
            uninstall_btn = ctk.CTkButton(
                btn_box, text=self._s("uninstall_btn"),
                command=lambda inst=installer: self._on_uninstall(inst),
                width=90,
            )
            uninstall_btn.pack(side=tk.LEFT)
            btns = [repair_btn, uninstall_btn]
        else:
            install_btn = ctk.CTkButton(
                btn_box, text=self._s("install_btn"),
                command=lambda inst=installer: self._on_install(inst),
                width=110,
            )
            install_btn.pack(side=tk.LEFT)
            btns = [install_btn]
            if installer.has_leftovers():
                # A cancelled or failed install left gigabytes behind.
                uninstall_btn = ctk.CTkButton(
                    btn_box, text=self._s("uninstall_btn"),
                    command=lambda inst=installer: self._on_uninstall(inst),
                    width=90,
                )
                uninstall_btn.pack(side=tk.LEFT, padx=(4, 0))
                btns.append(uninstall_btn)

        self._engine_rows[installer.engine_id] = {
            "row": row, "status": status_lbl, "size": size_lbl, "btns": btns,
        }
        if self.is_installing():
            for b in btns:
                b.configure(state="disabled")
        return installed

    def _refuse_now(self) -> bool:
        """Say no when engine files must not be touched right now."""
        if self.is_installing():
            message = self._s("busy")
        elif any_process_busy() or (
                self._host is not None and self._host._synth_running):
            # pip and the uninstaller cannot replace files that a conversion
            # has open, here, in another window or in the command-line tool.
            message = self._s("synth_running_wait")
        else:
            # An app update ends the process and would cut the work short.
            return self._host is not None and self._host._refuse_while_updating()
        messagebox.showerror(self._s("title"), message, parent=self)
        return True

    def _show_progress(self, text: str) -> None:
        self._progress_frame.grid(
            row=self._progress_row, column=0, sticky="ew", padx=12, pady=6)
        self._progress_step_lbl.configure(text=text)
        self._progress_msg_lbl.configure(text="")
        self._progress_bar.set(0)
        # No other install, repair or uninstall until this one is over.
        for row in self._engine_rows.values():
            for b in row["btns"]:
                b.configure(state="disabled")

    def _on_install(self, installer, repair: bool = False) -> None:
        """Install (or, when ``repair`` is set, force-reinstall) an engine.

        ``repair=True`` routes the background worker through
        ``installer.force_reinstall`` so a present-but-drifted venv is pulled
        back to the pinned versions; the prerequisite check, progress UI and
        cancellation are identical to a fresh install.
        """
        if self._refuse_now():
            return
        installer.ui_lang = self._ui_lang

        # Check prerequisites (localized to the current UI language).
        issues = installer.check_prerequisites(self._ui_lang)
        if issues:
            msg = self._s("prereq_fail") + "\n\n" + "\n".join(f"\u2022 {x}" for x in issues)
            messagebox.showerror(self._s("title"), msg, parent=self)
            return

        self._show_progress(self._s("installing"))
        self._cancel_btn.configure(state="normal", text=self._s("cancel_btn"))
        self._cancel_event = cancel_event = threading.Event()

        def worker() -> None:
            try:
                # Repair re-pins a drifted venv via force_reinstall; a fresh
                # install uses the normal entry point. Both share this
                # progress/threading machinery.
                op = installer.force_reinstall if repair else installer.install
                # An update started from another window closes this one too.
                with BusyMark():
                    op(
                        progress_cb=lambda p: self._progress_queue.put(p),
                        cancel_event=cancel_event,
                    )
            except InterruptedError:
                pass  # Cancel; _poll_progress tidies up when the thread ends
            except Exception as exc:
                logger.exception("Engine install failed: %s", installer.engine_id)
                from src.engine_installer import InstallProgress
                self._progress_queue.put(InstallProgress(
                    error=str(exc), done=True,
                ))

        self._install_thread = threading.Thread(
            target=worker, daemon=True, name=f"install-{installer.engine_id}",
        )
        self._install_thread.start()
        self.after(100, self._poll_progress)

    def cancel_install(self) -> None:
        """Stop the running install. Its process ends within seconds."""
        if self._cancel_event is not None:
            self._cancel_event.set()
            self._cancel_btn.configure(
                state="disabled", text=self._s("cancelling"))

    def wait_for_install(self, seconds: float) -> None:
        """Wait for the work on an engine to end. Its thread never calls Tk."""
        if self._install_thread is not None:
            self._install_thread.join(seconds)

    def _poll_progress(self) -> None:
        # Asked before the queue is emptied: whatever the thread put there
        # last is read below.
        thread = self._install_thread
        alive = thread is not None and thread.is_alive()
        try:
            while True:
                p = self._progress_queue.get_nowait()
                self._handle_progress(p)
        except queue.Empty:
            pass

        if alive:
            self.after(100, self._poll_progress)
        elif self._install_thread is not None:
            # Cancelled: the thread ended without a "done" or an error.
            self._install_finished()

    def _handle_progress(self, p) -> None:
        if p.error:
            # Pre-copy the captured stderr to the clipboard so a non-technical
            # user can paste it straight to the developer instead of fighting
            # a native messagebox's text-selection. The smoke-test failure
            # path is the main consumer here — its stderr is the real error
            # we triage from.
            #
            # update_idletasks() flushes pending Tk operations without
            # processing the full event loop, so we avoid re-entrance from
            # inside _poll_progress' after-callback. On Windows that is
            # enough for the clipboard contents to survive after the dialog
            # closes; if Linux ever ships, retest because X11 selection
            # ownership sometimes needs the full update() to commit.
            try:
                self.clipboard_clear()
                self.clipboard_append(p.error)
                self.update_idletasks()
            except Exception:
                # Clipboard ownership can fail under remote-X / locked-down
                # corporate setups. Silently fall through — the messagebox
                # below still surfaces the error text, which is the actual
                # critical path; the clipboard pre-load is just convenience.
                pass
            messagebox.showerror(
                self._s("title"),
                f"{self._s('install_failed')}\n\n"
                f"{self._s('error_on_clipboard')}\n\n"
                f"{p.error}",
                parent=self,
            )
            self._install_finished()
            return
        if p.done:
            messagebox.showinfo(
                self._s("title"), self._s("install_done"), parent=self,
            )
            self._install_finished()
            return

        # Update progress UI
        if p.total_steps:
            head = f"{self._s('step')} {p.step}{self._s('of')}{p.total_steps}: {p.step_label}"
        else:
            head = p.step_label or self._s("installing")
        self._progress_step_lbl.configure(text=head)
        if p.percent:
            self._progress_bar.set(p.percent / 100.0)
        self._progress_msg_lbl.configure(text=p.message or "")

    def _install_finished(self) -> None:
        self._cancel_event = None
        self._install_thread = None
        self._progress_frame.grid_forget()
        self._refresh_engine_rows()

    def _on_uninstall(self, installer) -> None:
        if self._refuse_now():
            return
        if not messagebox.askyesno(
            self._s("title"), self._s("confirm_uninstall"), parent=self,
        ):
            return
        size = installer.models_size()
        models = bool(size) and messagebox.askyesno(
            self._s("title"),
            self._s("confirm_models").format(gb=f"{size / 1024 ** 3:.1f}"),
            parent=self)
        if self._refuse_now():  # started while the questions were open
            return
        # On a thread: an engine folder takes a while to delete.
        self._show_progress(self._s("uninstalling"))
        self._cancel_btn.configure(state="disabled")
        result: dict = {}

        def work() -> None:
            try:
                with BusyMark():
                    result["removed"] = installer.remove() or models
                    if models:
                        installer.remove_models()
            except Exception as exc:
                logger.exception("Uninstall failed: %s", installer.engine_id)
                result["error"] = str(exc)

        thread = threading.Thread(
            target=work, daemon=True, name=f"uninstall-{installer.engine_id}")
        self._install_thread = thread
        thread.start()

        def poll() -> None:
            if thread.is_alive():
                self.after(100, poll)
                return
            self._install_finished()
            if "error" in result:
                messagebox.showerror(
                    self._s("title"),
                    f"{self._s('uninstall_failed')}\n\n{result['error']}",
                    parent=self,
                )
            else:
                key = "uninstall_done" if result["removed"] else "uninstall_nothing"
                messagebox.showinfo(self._s("title"), self._s(key), parent=self)

        self.after(100, poll)

    def is_installing(self) -> bool:
        """True while an install, repair or uninstall thread is running.

        The main window checks this before launching a synthesis so a Convert
        can't run against a half-built venv mid-install.
        """
        t = self._install_thread
        return t is not None and t.is_alive()

    def _on_repair(self, installer) -> None:
        """Repair a present-but-broken engine venv (force-reinstall the pins).

        Thin wrapper over :meth:`_on_install` so the Repair button and the
        main window's one-click repair both flow through the same path. This
        is the GUI's only route to ``force_reinstall``; before it existed, a
        drifted venv could be repaired only from the ``engines repair`` CLI.
        """
        self._on_install(installer, repair=True)

    def start_repair(self, engine_id: str) -> None:
        """Begin a repair of ``engine_id`` programmatically.

        Entry point for the main window: when synthesis fails on a broken
        engine venv it opens this view and calls ``start_repair`` so the
        force-reinstall starts immediately, instead of dead-ending on a panel
        that only offered Uninstall. No-ops when the id has no installer.
        """
        from src.engine_installer import get_installer

        installer = get_installer(engine_id)
        if installer is None:
            return
        self._on_repair(installer)
