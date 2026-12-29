"""Entry point for AudiobookMaker."""

import atexit
import os
import sys
import threading

from src import app_config
from src.ffmpeg_path import setup_ffmpeg_path
from src.ocr_path import setup_ocr_path
from src.single_instance import check_single_instance, release


def _close_splash() -> None:
    """Hide the PyInstaller bootloader splash image once the app is loaded.

    pyi_splash only exists in frozen builds shipped by PyInstaller with a
    Splash() directive in the .spec file. In dev mode / when the spec has
    no splash, the import silently fails and this is a no-op.
    """
    try:
        import pyi_splash  # type: ignore[import-not-found]
    except ImportError:
        return
    try:
        if pyi_splash.is_alive():
            pyi_splash.close()
    except Exception:
        pass


def main() -> None:
    if sys.argv[1:2] == ["--check-bundle"]:
        # The release build runs the finished exe this way (bundle_check.py).
        _close_splash()
        if len(sys.argv) != 3:
            sys.exit(2)  # no result file: never open the app instead
        setup_ocr_path()
        setup_ffmpeg_path()
        from src import bundle_check
        sys.exit(bundle_check.run(sys.argv[2]))

    # Install diagnostic logging FIRST so any failure from here on — including
    # the ffmpeg/OCR setup and the GUI import — lands in a file the user can
    # send us. Best-effort: install() never raises.
    import logging

    from src import error_log

    log_path = error_log.install()
    logging.getLogger("audiobookmaker").info(
        "AudiobookMaker starting (log: %s)", log_path
    )

    # The app was opened by hand while an update is being installed. Staying
    # open would lock the files the installer is replacing. The update script
    # starts the app when it is done, and its splash is on the screen now.
    # The installer itself opens the app with --installed when it is done.
    from src.auto_updater import update_is_being_installed
    if "--installed" not in sys.argv[1:] and update_is_being_installed():
        _close_splash()
        sys.exit(0)

    # Make bundled tesseract.exe + gswin64c.exe discoverable to ocrmypdf, and
    # export TESSDATA_PREFIX. Safe to call when nothing is bundled — no-ops
    # cleanly in that case (dev installs that haven't set up OCR locally just
    # see is_ocr_available() return False later).
    setup_ocr_path()

    # Must be called before any pydub import (e.g. tts_engine.py) so that
    # ffmpeg.exe is on PATH when pydub initialises its converter lookup.
    setup_ffmpeg_path()

    cfg = app_config.load()
    # The splash stays above other windows and would cover the question that
    # check_single_instance may ask.
    _close_splash()
    ui_lang = cfg.ui_language or app_config._default_language_from_locale()
    if not check_single_instance(ui_lang=ui_lang):
        sys.exit(0)
    atexit.register(release)

    from src.tts_engine import remove_stale_work_dirs
    threading.Thread(
        target=remove_stale_work_dirs, daemon=True, name="temp-cleanup",
    ).start()

    from src.gui_unified import run
    run()

    # The window is closed. Python would now wait until text recognition has
    # read every page that is left of a scanned book, for minutes, as a process
    # nobody can see.
    from src.pdf_parser import discard_ocr_pages, ocr_is_running
    if ocr_is_running():
        discard_ocr_pages()
        release()
        logging.shutdown()
        os._exit(0)


if __name__ == "__main__":
    main()
