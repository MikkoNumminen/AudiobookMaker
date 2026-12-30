"""Things the second review found that stopped the app or lost whole chapters."""

from __future__ import annotations

import builtins
import os
import sys
import time
from pathlib import Path

import pytest

from src import file_moves, job_state, ocr_path
from src.synthesis_orchestrator import can_write_to
from src.tts_chunking import read_text_file
from src.tts_normalizer import normalize_text
from tests._runner_harness import gca


def test_a_refused_folder_is_noticed_at_once(tmp_path, monkeypatch):
    tried = []
    real = builtins.open

    def refuse(path, *args, **kwargs):
        if str(path).startswith(str(tmp_path)):
            tried.append(path)
            raise PermissionError(13, "Access is denied")
        return real(path, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", refuse)
    assert can_write_to(tmp_path) is False
    assert len(tried) == 1


def test_an_ordinary_folder_is_left_clean(tmp_path):
    assert can_write_to(tmp_path / "new") is True
    assert list((tmp_path / "new").iterdir()) == []


@pytest.mark.parametrize("code", [5, 64, 1231, 1326])
def test_a_book_on_a_drive_that_is_away_does_not_raise(monkeypatch, code):
    def fail(*_args, **_kwargs):
        raise OSError(22, "drive", None, code)

    monkeypatch.setattr(os, "stat", fail)
    job = job_state.JobState(input_mode="pdf", pdf_path="Q:/book.pdf")
    assert job.is_resumable() is False


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "cp1252", "utf-16"])
def test_windows_line_ends_become_plain_ones(tmp_path, encoding):
    path = tmp_path / "a.txt"
    path.write_bytes("\u00c4iti\r\n\r\ns\u00f6i.\rNyt.".encode(encoding))
    assert read_text_file(path) == "\u00c4iti\n\ns\u00f6i.\nNyt."


def test_one_damaged_byte_costs_one_letter(tmp_path):
    path = tmp_path / "a.txt"
    path.write_bytes("Hyv\u00e4\u00e4 p\u00e4iv\u00e4\u00e4 ".encode() + b"\xe4 loppu")
    text = read_text_file(path)
    assert text.startswith("Hyv\u00e4\u00e4 p\u00e4iv\u00e4\u00e4 ") and text.endswith(" loppu")


def test_a_letter_spaced_title_does_not_drop_the_chapter():
    title = "V A N H A N  T A L O N  S A L A I S U U S"
    body = "Talo seisoi joen rannalla ja odotti kev\u00e4tt\u00e4. " * 30
    assert gca._skip_reason(f"{title}\n\n{body}") is None
    assert gca._skip_reason("T a l o s e i s o i j o e n " * 30) is not None
    assert gca._skip_reason("I am a man. I see a cat. " * 30) is None


def test_a_list_of_years_in_parentheses_is_quick():
    years = ", ".join(str(y) for y in range(1945, 2005, 3))
    started = time.monotonic()
    out = normalize_text(f"Vaalit (Eduskuntavaalit {years} ja 2010) pidettiin.", "fi")
    assert time.monotonic() - started < 5
    assert "pidettiin" in out
    assert "Virtanen" not in normalize_text(
        "N\u00e4in on (Virtanen 2005, 12\u201314; Korhonen 2010, s. 5).", "fi")


@pytest.mark.skipif(sys.platform != "win32", reason="Windows file names")
@pytest.mark.parametrize("short_names", [True, False])
def test_piper_data_gets_a_name_espeak_can_open(tmp_path, monkeypatch, short_names):
    folder = tmp_path / "P\u00e4ivi" / "espeak-ng-data"
    folder.mkdir(parents=True)
    (folder / "phontab").write_bytes(b"x")
    monkeypatch.setenv("PROGRAMDATA", str(tmp_path / "ProgramData"))
    if not short_names:
        monkeypatch.setattr(file_moves, "_short_path", str)
    for _ in range(2):
        found = file_moves.ascii_folder(folder)
        assert str(found).isascii()
        assert (found / "phontab").read_bytes() == b"x"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows file names")
def test_piper_says_so_when_there_is_no_such_name(tmp_path, monkeypatch):
    folder = tmp_path / "P\u00e4ivi" / "espeak-ng-data"
    folder.mkdir(parents=True)
    monkeypatch.setenv("PROGRAMDATA", str(tmp_path / "\u00c4"))
    monkeypatch.setattr(file_moves, "_short_path", str)
    with pytest.raises(RuntimeError, match="cannot be read in a folder"):
        file_moves.ascii_folder(folder)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows file names")
@pytest.mark.parametrize("room_for_a_copy", [True, False])
def test_tesseract_gets_a_plain_data_folder(tmp_path, monkeypatch, room_for_a_copy):
    """Tesseract 5.5.3 stopped with an error on a data folder with an "\u00e4"."""
    ocr = tmp_path / "P\u00e4ivi" / "ocr"
    (ocr / "tessdata").mkdir(parents=True)
    (ocr / "tesseract.exe").write_bytes(b"x")
    (ocr / "tessdata" / "eng.traineddata").write_bytes(b"data")
    monkeypatch.setattr(ocr_path, "_candidate_dirs", lambda: [str(ocr)])
    monkeypatch.setattr(file_moves, "_short_path", str)
    monkeypatch.setenv(
        "PROGRAMDATA", str(tmp_path / ("ProgramData" if room_for_a_copy else "\u00c4")))
    monkeypatch.setenv("PATH", "")
    monkeypatch.setenv("TESSDATA_PREFIX", "elsewhere")

    ocr_path.setup_ocr_path()

    found = os.environ["TESSDATA_PREFIX"]
    assert (Path(found) / "eng.traineddata").read_bytes() == b"data"
    assert found.isascii() == room_for_a_copy  # else as it was: 5.5.6 manages


def test_the_app_starts_when_the_save_folder_is_away(monkeypatch, tmp_path):
    from src import app_config, engine_registry  # noqa: F401
    from src.gui_unified import UnifiedApp

    cfg = app_config.load()
    cfg.output_dir = "Q:/audiobooks"
    app_config.save(cfg)
    real = os.stat

    def locked(path, *args, **kwargs):
        if str(path).startswith("Q:"):
            raise OSError(22, "The user name or password is incorrect", None, 1326)
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", locked)
    app = UnifiedApp()
    try:
        assert app._user_out_dir is None
    finally:
        app.destroy()
