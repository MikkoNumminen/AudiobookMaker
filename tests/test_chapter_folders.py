"""One MP3 per chapter: which folder, and going on after a run was cut off.

Also reading a scanned book for the engines that run inside the app."""

from __future__ import annotations

import subprocess
import sys
import textwrap
from pathlib import Path
from types import SimpleNamespace

import pytest

from src import synthesis_orchestrator as so
from src.pdf_parser import EmptyPDFError
from src.process_lock import LockHeld


class _Engine:
    def __init__(self):
        self.made, self.fail_at = [], None

    def default_voice(self, language):
        return "v"

    def synthesize(self, text, output_path, **kwargs):
        if text == self.fail_at:
            raise RuntimeError("connection lost")
        self.made.append(text)
        Path(output_path).write_bytes(text.encode())


@pytest.fixture
def engine(monkeypatch):
    engine = _Engine()
    monkeypatch.setattr(so, "get_engine", lambda _id: engine)
    return engine


def _run(tmp_path, chapters=("one", "two", "three"), titles=None, **fields):
    titles = titles or [f"Title {i}" for i in range(len(chapters))]
    book = SimpleNamespace(
        full_text="\n\n".join(chapters), unread_pages=[],
        chapters=[SimpleNamespace(title=t, content=c)
                  for t, c in zip(titles, chapters)])
    values = dict(engine_id="x", language="en", input_mode="pdf", pdf_path="b.pdf",
                  output_path=str(tmp_path / "book.mp3"), voice_id="v",
                  output_mode="per-chapter", pick_folder=True, book=book)
    values.update(fields)
    events = []
    so.run_inprocess_synthesis(so.InprocessRequest(**values), events.append)
    return events[-1]


def _open(tmp_path, digest="d"):
    folder, lock = so.open_chapters_dir(str(tmp_path / "book.mp3"), digest)
    lock.release()
    return folder.name


def test_the_folder_is_named_after_the_planned_mp3(tmp_path):
    assert _open(tmp_path) == "book_chapters"
    (tmp_path / "book_chapters").mkdir()
    assert _open(tmp_path) == "book_chapters"


def test_two_books_never_share_a_folder(tmp_path):
    for name in ("book_chapters", "book_chapters_2"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "01_x.mp3").write_bytes(b"x")
    assert _open(tmp_path) == "book_chapters_3"


def test_a_second_window_gets_another_folder_from_the_start(tmp_path):
    first, lock = so.open_chapters_dir(str(tmp_path / "book.mp3"), "d")
    first.mkdir()
    so._write_unfinished(first, "d", [])
    try:
        assert _open(tmp_path) == "book_chapters_2"
    finally:
        lock.release()
    assert _open(tmp_path) == "book_chapters"
    with pytest.raises(LockHeld), so._name_lock(first), so._name_lock(first):
        pass


def test_the_next_try_goes_on_after_the_last_finished_chapter(engine, tmp_path):
    engine.fail_at = "three"
    assert _run(tmp_path).kind == "error"
    engine.fail_at = None
    done = _run(tmp_path)
    assert done.kind == "done"
    assert engine.made == ["one", "two", "three"]
    folder = tmp_path / "book_chapters"
    assert done.output_path == str(folder)
    assert sorted(p.name for p in folder.glob("*.mp3")) == [
        "01_Title 0.mp3", "02_Title 1.mp3", "03_Title 2.mp3"]
    assert [p.name for p in tmp_path.iterdir()] == ["book_chapters"]


@pytest.mark.parametrize("change", [
    {"voice_id": "other"}, {"rate": "+25%"}, {"language": "fi"},
    {"chapters": ("one", "two!", "three")}])
def test_another_voice_or_text_does_not_use_those_chapters(engine, tmp_path, change):
    engine.fail_at = "three"
    _run(tmp_path)
    engine.made.clear()
    engine.fail_at = None
    assert _run(tmp_path, **change).output_path.endswith("book_chapters_2")
    assert len(engine.made) == 3


def test_in_a_given_folder_only_its_own_chapters_are_kept(engine, tmp_path):
    # The command line names the folder itself.
    given = dict(output_path=str(tmp_path / "out"), pick_folder=False)
    engine.fail_at = "three"
    _run(tmp_path, **given)
    engine.fail_at = "two"
    _run(tmp_path, voice_id="other", **given)      # replaces chapter 1 only
    engine.made.clear()
    engine.fail_at = None
    _run(tmp_path, voice_id="other", **given)
    assert engine.made == ["two", "three"]


def test_fresh_makes_every_chapter_again(engine, tmp_path):
    engine.fail_at = "three"
    _run(tmp_path)
    engine.made.clear()
    engine.fail_at = None
    _run(tmp_path, fresh=True)
    assert engine.made == ["one", "two", "three"]


def test_a_long_title_fits_the_path_limit(engine, tmp_path):
    deep = tmp_path / ("d" * max(1, 215 - len(str(tmp_path)) - 1))
    done = _run(tmp_path, chapters=("one",), titles=["T" * 120],
                output_path=str(deep), pick_folder=False)
    assert done.kind == "done"
    (made,) = Path(done.output_path).glob("*.mp3")
    assert 200 < len(str(made)) <= 259


def test_an_unfinished_folder_is_not_a_finished_audiobook(engine, tmp_path):
    from src.cli.convert import _is_finished

    book = tmp_path / "b.txt"
    book.write_text("One chapter.", encoding="utf-8")
    out = tmp_path / "out"
    out.mkdir()
    (out / "01_x.mp3").write_bytes(b"x")
    assert _is_finished(str(out), "per-chapter", str(book))
    so._write_unfinished(out, "d", [])
    assert not _is_finished(str(out), "per-chapter", str(book))


@pytest.mark.parametrize("typed, scans, expected", [
    ("Real text. " * 40, True, [False]), ("", True, [False, 5]), ("Hi.", False, [False])])
def test_a_preview_reads_only_the_first_scanned_pages(
        monkeypatch, typed, scans, expected):
    calls = []

    def parse(path, *, ocr=True, ocr_language="", ocr_max_pages=None):
        calls.append(ocr_max_pages if ocr else False)
        if not ocr and not typed:
            raise EmptyPDFError("no text")
        return SimpleNamespace(full_text=typed or "Recognised.")

    monkeypatch.setattr(so, "parse_book", parse)
    monkeypatch.setattr(so, "needs_ocr", lambda p: scans)
    assert so.read_opening("a.pdf", "eng") == (typed or "Recognised.")
    assert calls == expected


def test_the_process_ends_although_pages_are_still_read(tmp_path):
    """Python waits for the worker threads of a pool; main() must not."""
    code = textwrap.dedent("""
        import concurrent.futures, sys, time, types
        from unittest.mock import patch
        from src import main, pdf_parser
        pool = concurrent.futures.ThreadPoolExecutor()
        def close():
            pdf_parser._OCR_LOCK.acquire()
            pool.submit(time.sleep, 60)
        gui = types.ModuleType("src.gui_unified")
        gui.run = close
        sys.modules["src.gui_unified"] = gui
        sys.argv = ["app", "--installed"]
        with patch("src.main.check_single_instance", return_value=True), \\
                patch("src.error_log.install"):
            main.main()
    """)
    root = Path(so.__file__).resolve().parent.parent
    done = subprocess.run([sys.executable, "-c", code], cwd=root, timeout=45,
                          capture_output=True, text=True)
    assert done.returncode == 0, done.stderr


def test_chapters_of_another_run_are_replaced_not_mixed(engine, tmp_path):
    """The command line names the folder. The text before the first heading is
    called Alku or Beginning, after the language."""
    folder = tmp_path / "out"
    folder.mkdir()
    (folder / "01_my own notes.mp3").write_bytes(b"mine")
    run = dict(pick_folder=False, output_path=str(folder))
    engine.fail_at = "three"
    _run(tmp_path, titles=["", "Yksi", "Kaksi"], language="fi", **run)
    engine.fail_at = "two"
    _run(tmp_path, titles=["", "One", "Two"], **run)  # breaks off as well
    engine.fail_at = None
    assert _run(tmp_path, titles=["", "One", "Two"], **run).kind == "done"
    assert sorted(p.name for p in folder.glob("*.mp3")) == [
        "01_Beginning.mp3", "01_my own notes.mp3", "02_One.mp3", "03_Two.mp3"]


@pytest.mark.parametrize("title", ["ALKU", "BEGINNING", "Alku"])
def test_a_chapter_called_beginning_stays(engine, tmp_path, title):
    folder = Path(_run(tmp_path, titles=[title, "One", "Two"]).output_path)
    assert (folder / f"01_{title}.mp3").read_bytes() == b"one"


def test_a_heading_in_other_capitals_replaces_the_file(engine, tmp_path):
    run = dict(pick_folder=False, output_path=str(tmp_path / "out"))
    engine.fail_at = "three"
    _run(tmp_path, titles=["START", "One", "Two"], **run)
    engine.fail_at = None
    _run(tmp_path, titles=["Start", "One", "Two"], rate="+25%", **run)
    assert len(list((tmp_path / "out").glob("*.mp3"))) == 3


@pytest.mark.parametrize("finished", [True, False])
def test_another_book_in_the_same_folder_is_left_alone(engine, tmp_path, finished):
    folder = tmp_path / "out"
    run = dict(pick_folder=False, output_path=str(folder))
    engine.fail_at = None if finished else "three"
    _run(tmp_path, titles=["", "One", "Two"], **run)
    before = {p.name for p in folder.glob("*.mp3")}
    engine.fail_at = None
    _run(tmp_path, titles=["Other", "Book", "Here"], pdf_path="other.pdf", **run)
    assert before <= {p.name for p in folder.glob("*.mp3")}


def test_a_finished_book_is_known_without_reading_it_again(engine, tmp_path):
    from src.cli.convert import _is_finished

    folder = tmp_path / "out"
    book = str(tmp_path / "scan.pdf")
    Path(book).write_bytes(b"a scan")
    _run(tmp_path, chapters=("one", "* * *"), pick_folder=False,
         output_path=str(folder), pdf_path=book)
    assert _is_finished(str(folder), "per-chapter", book)
    Path(book).write_bytes(b"a scan with one more page")
    assert not _is_finished(str(folder), "per-chapter", book)
    Path(book).write_bytes(b"a scan")
    _run(tmp_path, chapters=("one", "* * *"), pick_folder=False,
         output_path=str(folder), pdf_path=book)
    assert not _is_finished(str(folder), "per-chapter", str(tmp_path / "b.pdf"))
    next(folder.glob("*.mp3")).unlink()
    assert not _is_finished(str(folder), "per-chapter", book)
