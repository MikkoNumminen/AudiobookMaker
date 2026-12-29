"""Finished files get their name whole or not at all."""

from __future__ import annotations

import os

import pytest

from src import file_moves


@pytest.fixture(autouse=True)
def _no_wait(monkeypatch):
    monkeypatch.setattr(file_moves.time, "sleep", lambda s: None)


def test_a_copy_that_fails_leaves_the_old_file(tmp_path, monkeypatch):
    target = tmp_path / "book.mp3"
    target.write_bytes(b"old")

    def full(src, dst):
        open(dst, "wb").close()
        raise OSError("disk full")

    monkeypatch.setattr(file_moves.shutil, "copyfile", full)
    with pytest.raises(OSError):
        file_moves.copy_into_place(tmp_path / "new.mp3", target)
    assert target.read_bytes() == b"old"
    assert list(tmp_path.iterdir()) == [target]


@pytest.mark.skipif(os.name != "nt", reason="open files block a rename on Windows")
def test_audio_is_kept_when_a_player_has_the_old_file_open(tmp_path):
    part, target = tmp_path / "a.part", tmp_path / "book.mp3"
    part.write_bytes(b"new")
    target.write_bytes(b"old")
    with target.open("rb"), pytest.raises(file_moves.FileInUseError) as failed:
        file_moves.move_into_place(part, target)
    assert failed.value.saved_as.read_bytes() == b"new"
    assert "book_2.mp3" in str(failed.value)
    assert target.read_bytes() == b"old"


def test_a_path_beyond_the_windows_limit(tmp_path):
    folder = tmp_path
    while len(str(folder)) < 200:
        folder = folder / ("n" * 40)
    os.makedirs(file_moves.long_path(folder))
    source = tmp_path / "a.mp3"
    source.write_bytes(b"audio")
    for length in (255 - len(str(folder)), 290 - len(str(folder))):
        target = folder / ("t" * (length - 5) + ".mp3")
        file_moves.copy_into_place(source, target)
        with open(file_moves.long_path(target), "rb") as fh:
            assert fh.read() == b"audio"
        file_moves.discard(target)
    assert os.listdir(file_moves.long_path(folder)) == []


@pytest.mark.skipif(os.name != "nt", reason="Windows path forms")
@pytest.mark.parametrize("path, long", [
    ("C:\\a\\b", "\\\\?\\C:\\a\\b"),
    ("\\\\server\\share\\a", "\\\\?\\UNC\\server\\share\\a"),
    ("\\\\?\\C:\\a", "\\\\?\\C:\\a")])
def test_long_path(path, long):
    assert file_moves.long_path(path) == long


def test_space_already_taken_by_finished_parts_is_not_asked_again(monkeypatch):
    from src import system_checks as checks

    disk = checks.DiskInfo(path="", free_gb=4.0, total_gb=100.0)
    monkeypatch.setattr(checks, "check_disk_space", lambda p: disk)
    book = ("C:/a.mp3", 600_000, "chatterbox_grandmom")
    assert not checks.check_output_disk_space(*book)[0]
    ok, _free, need = checks.check_output_disk_space(*book, made_share=0.9)
    assert ok
    # The MP3s of the whole book are still to be made.
    assert need > 600_000 * 3200 / checks.BYTES_PER_MB


def test_one_mp3_per_chapter_needs_one_chapter_of_working_space(monkeypatch):
    from src import system_checks as checks

    monkeypatch.setattr(checks, "check_disk_space", lambda p: checks.DiskInfo(
        path="", free_gb=2.0, total_gb=100.0))
    book = ("C:/a.mp3", 600_000, "edge")
    whole = checks.check_output_disk_space(*book)[2]
    split = checks.check_output_disk_space(*book, longest_chapter=30_000)[2]
    assert split < whole / 2


def test_the_command_line_counts_the_parts_of_an_earlier_try(tmp_path):
    from src.cli.convert import _share_made
    from src.synthesis_orchestrator import stable_text_name
    from src.system_checks import CHATTERBOX_PART_BYTES_PER_CHAR

    text, book, output = "x" * 10, tmp_path / "in" / "book.docx", tmp_path / "a.mp3"
    assert _share_made(str(output), str(book), text) == 0
    parts = tmp_path / stable_text_name(str(book), text)[:-len(".txt")] / ".chunks"
    parts.mkdir(parents=True)
    (parts / "chunk_1.wav").write_bytes(b"x" * (5 * CHATTERBOX_PART_BYTES_PER_CHAR))
    assert _share_made(str(output), str(book), text) == 0.5


@pytest.mark.parametrize("refusals", [3, 99])
def test_a_scanner_that_holds_the_new_file_does_not_end_the_run(
        tmp_path, monkeypatch, refusals):
    part, target = tmp_path / "a.part", tmp_path / "book.mp3"
    part.write_bytes(b"hours of audio")
    real, tries = os.replace, []

    def held(src, dst):
        tries.append(src)
        if len(tries) <= refusals:
            raise PermissionError("in use")
        real(src, dst)

    monkeypatch.setattr(file_moves.os, "replace", held)
    file_moves.move_into_place(part, target)
    assert target.read_bytes() == b"hours of audio"
    assert list(tmp_path.iterdir()) == [target]


def test_audio_that_cannot_get_its_name_is_not_deleted(tmp_path, monkeypatch):
    part = tmp_path / "a.part"
    part.write_bytes(b"hours of audio")

    def refuse(*_a):
        raise PermissionError("in use")

    monkeypatch.setattr(file_moves.os, "replace", refuse)
    monkeypatch.setattr(file_moves.shutil, "copyfile", refuse)
    with pytest.raises(file_moves.KeptPartError, match="a.part"):
        file_moves.move_into_place(part, tmp_path / "book.mp3")
    assert part.read_bytes() == b"hours of audio"
