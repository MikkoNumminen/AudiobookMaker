"""A finished audiobook that exists only in the engine's work folder is kept,
and finished parts are looked for where the last books went."""

from __future__ import annotations

import json
import os
import shutil

import pytest

from src import app_config
from src import synthesis_orchestrator as so


@pytest.fixture
def work(tmp_path):
    folder = tmp_path / "book"
    folder.mkdir()
    for name, size in (("01_a.mp3", 100), ("02_b.mp3", 100), ("00_full.mp3", 210)):
        (folder / name).write_bytes(b"x" * size)
    _record(folder, ["01_a.mp3", "02_b.mp3"])
    return folder


def _record(folder, names, **more):
    (folder / ".progress.json").write_text(json.dumps({
        "completed_chapters": [{"mp3": n} for n in names],
        "total_chapters": len(names), **more}), encoding="utf-8")


def test_an_audiobook_without_a_copy_is_kept(work):
    kept = so.keep_undelivered(work, "book")
    assert kept == work.parent / "book_earlier.mp3"
    assert kept.stat().st_size == 210
    assert not (work / "00_full.mp3").exists()


def test_a_copied_one_is_not_kept_twice(work):
    shutil.copy2(work / "00_full.mp3", work.parent / "book.mp3")  # 3.24.4
    assert so.keep_undelivered(work, "book") is None
    (work.parent / "book.mp3").unlink()
    so.note_delivered(work / "00_full.mp3")  # moved to a phone since
    assert so.keep_undelivered(work, "book") is None


def test_half_a_file_is_not_an_audiobook(work):
    (work / "00_full.mp3").write_bytes(b"x" * 90)
    assert so.keep_undelivered(work, "book") is None


def test_the_only_chapter_of_a_short_book(work):
    (work / "00_full.mp3").unlink()
    _record(work, ["01_a.mp3"], interrupted=True)
    assert so.keep_undelivered(work, "book") is None
    _record(work, ["01_a.mp3"])
    assert so.keep_undelivered(work, "book").stat().st_size == 100


def test_a_folder_without_a_record(tmp_path):
    assert so.keep_undelivered(tmp_path / "nothing", "book") is None


def test_the_folders_used_lately_are_remembered(tmp_path, monkeypatch):
    monkeypatch.setattr(app_config, "CONFIG_DIR", tmp_path / "cfg")
    default, stick, disk = (tmp_path / n for n in ("default", "stick", "disk"))
    assert so._earlier_output_dirs(stick, default) == [str(default)]
    assert so._earlier_output_dirs(disk, default) == [str(default), str(stick)]
    assert so._earlier_output_dirs(stick, default) == [str(default), str(disk)]
    (tmp_path / "cfg" / "output_folders.json").write_text("{", encoding="utf-8")
    assert so._earlier_output_dirs(stick, default) == [str(default)]


def test_a_long_name_leaves_a_path_windows_can_open(tmp_path):
    path = so.suggest_output_path("pdf", "n" * 240 + ".pdf", tmp_path)
    assert len(os.path.abspath(path)) <= 259 - len("_sample_99")
    # The end of the name is cut, so the volumes of a series need a mark.
    other = so.suggest_output_path("pdf", "n" * 240 + "2.pdf", tmp_path)
    assert path != other and os.path.basename(path).startswith("nnn")


def test_fresh_leaves_out_the_kept_chunks(tmp_path, monkeypatch):
    from src import tts_engine

    monkeypatch.setattr(tts_engine.tempfile, "gettempdir", lambda: str(tmp_path))
    config = tts_engine.TTSConfig()

    def chunks_seen():
        try:
            with tts_engine._chunk_folder(["a"], config) as folder:
                seen = os.listdir(folder)
                open(os.path.join(folder, "chunk_0000.mp3"), "wb").close()
                raise RuntimeError  # cut off: the folder stays
        except RuntimeError:
            return seen

    assert chunks_seen() == []
    assert chunks_seen() == ["chunk_0000.mp3"]
    token = tts_engine.make_again.set(True)
    try:
        assert chunks_seen() == []
    finally:
        tts_engine.make_again.reset(token)
