"""The runner reads the whole document and never throws finished work away."""

from __future__ import annotations

import subprocess
from types import SimpleNamespace

import pytest

from src.tts_chunking import read_text_file

from src.launcher_bridge import ChatterboxLineParser
from tests._runner_harness import _Engine, gca, make_runner


def _book(*texts):
    return SimpleNamespace(chapters=[
        SimpleNamespace(index=i, title=f"Part {i}", content=t)
        for i, t in enumerate(texts)])


def test_short_chapters_are_read():
    book = _book("A short prologue.", "Hm... Well... No. Yes. " * 5, "x" * 5000)
    assert [ch.index for _, ch in gca._select_chapters(book, None)] == [0, 1, 2]


def test_a_left_out_section_is_named(capsys):
    contents = "\n".join(f"Chapter {i} ........ {i * 10}" for i in range(1, 9))
    broken = "t h i s w a s l e t t e r s " * 10
    book = _book(contents, "Real text.", "* * *", broken)
    assert [ch.index for _, ch in gca._select_chapters(book, None)] == [1]
    out = capsys.readouterr().out
    assert out.count("[warn] left out section") == 3
    assert "'Part 0'" in out and "table of contents" in out


@pytest.mark.parametrize("opening", [
    "\u201cCome in,\u201d she said.", "\u201dTule sis\u00e4\u00e4n.\u201d",
    "\u2013 Tule sis\u00e4\u00e4n.", "12 men stood there.", "iPhone rang.",
    "[Note] Read this."])
def test_the_opening_is_never_cut(opening):
    chapter = SimpleNamespace(content=f"{opening} Then the day began. It rained.")
    chunks, _ = gca._prepare_chapter_chunks(chapter, 300, 0, language="en")
    word = max(opening.split(), key=len).strip(".,\u201c\u201d[]")
    assert word in " ".join(chunks)


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "cp1252", "utf-16"])
def test_text_file_encodings(tmp_path, encoding):
    path = tmp_path / "a.txt"
    path.write_bytes("\u00c4iti sy\u00f6.".encode(encoding))
    assert read_text_file(path) == "\u00c4iti sy\u00f6."


@pytest.fixture
def runner(tmp_path, monkeypatch):
    return make_runner(tmp_path, monkeypatch)


def _other_chunk(runner):
    chunks = runner.out_root / ".chunks"
    chunks.mkdir(parents=True, exist_ok=True)
    path = chunks / "chunk_ffffffffffffffff.wav"
    path.write_text("5.0", encoding="ascii")
    return path


def test_a_run_that_stops_early_keeps_the_other_voices_chunks(
        runner, monkeypatch):
    other = _other_chunk(runner)

    def no_engine(*a, **k):
        raise RuntimeError("reference clip not found")

    run_main = gca.main
    engine = _Engine()

    def main():
        monkeypatch.setattr(gca, "_load_engine", no_engine)
        return run_main()

    monkeypatch.setattr(gca, "main", main)
    with pytest.raises(RuntimeError):
        runner(engine)
    assert other.exists()


def test_nothing_is_deleted_while_waiting_for_the_gpu(runner, monkeypatch):
    other = _other_chunk(runner)
    seen = []
    monkeypatch.setattr(gca, "_wait_for_gpu_turn",
                        lambda: seen.append(other.exists()))
    assert runner(_Engine(), extra=("--no-resume",)) == 0
    assert seen == [True]


def test_a_finished_run_clears_old_chunks_but_a_partial_one_does_not(runner):
    assert runner(_Engine(), extra=("--chunks-per-chapter", "1")) == 0
    other = _other_chunk(runner)
    assert runner(_Engine(), extra=("--chunks-per-chapter", "1")) == 0
    assert other.exists()
    assert runner(_Engine()) == 0
    assert not other.exists()


def test_the_join_list_survives_an_apostrophe(tmp_path, monkeypatch):
    folder = tmp_path / "Reader's Copy"
    folder.mkdir()
    parts = [folder / "01.mp3", folder / "02.mp3"]
    for p in parts:
        p.write_bytes(b"mp3")
    listing = []

    def fake_run(cmd, **kwargs):
        listing.append(open(cmd[cmd.index("-i") + 1], encoding="utf-8").read())
        open(cmd[-1], "wb").close()
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr("src.ffmpeg_path.get_ffmpeg_exe", lambda: "ffmpeg")
    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(gca, "_cached_audio_seconds", lambda p: 2.0)
    gca._concat_to_full(parts, folder / "00_full.mp3", [0, 0])
    assert "Reader'\\''s Copy/01.mp3'" in listing[0]


@pytest.mark.parametrize("line, kind, path", [
    ("[chapter 1/2] wrote 01_Chapter One.mp3 (38.6s)", "chapter_done",
     "01_Chapter One.mp3"),
    ("[full] wrote C:\\My Books\\My Book\\00_full.mp3 (77.7s)", "full_done",
     "C:\\My Books\\My Book\\00_full.mp3"),
    ("[full] wrote /a b/00_full.mp3 (-1.0s)", "full_done", "/a b/00_full.mp3"),
])
def test_paths_with_spaces_are_understood(line, kind, path):
    event = ChatterboxLineParser().parse(line)
    assert (event.kind, event.output_path) == (kind, path)
