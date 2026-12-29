"""File names, sample folders and odd characters."""

from __future__ import annotations

from pathlib import Path

import pytest

from src import synthesis_orchestrator as so
from src import tts_engine
from src.synthesis_orchestrator import (
    ChatterboxRequest,
    InprocessRequest,
    build_chatterbox_runner,
    reserve_output_path,
    run_inprocess_synthesis,
)
from src.tts_engine import NothingToSpeakError, TTSConfig, text_to_speech
from src.tts_normalizer import normalize_text


def test_two_windows_number_from_the_books_name(tmp_path):
    (tmp_path / "Saga_1.mp3").write_bytes(b"")
    locks, names = [], []
    for _window in range(3):
        path, lock = reserve_output_path(str(tmp_path / "Saga_1.mp3"))
        names.append(Path(path).name)
        locks.append(lock)
    for lock in locks:
        lock.release()
    assert names == ["Saga_1_2.mp3", "Saga_1_3.mp3", "Saga_1_4.mp3"]


@pytest.mark.parametrize("count, first", [(3, "01_"), (100, "001_")])
def test_chapter_files_sort_in_reading_order(tmp_path, monkeypatch, count, first):
    class Engine:
        def default_voice(self, language):
            return "v"

        def synthesize(self, output_path, **kwargs):
            Path(output_path).write_bytes(b"x")

    book = type("Book", (), {
        "chapters": [type("Chapter", (), {"title": f"T{i}", "content": "Text."})
                     for i in range(1, count + 1)],
        "full_text": "Text.", "unread_pages": 0})
    monkeypatch.setattr(so, "get_engine", lambda _id: Engine())
    monkeypatch.setattr(so, "parse_book", lambda *a, **k: book)
    run_inprocess_synthesis(InprocessRequest(
        engine_id="x", language="en", input_mode="pdf", pdf_path="b.epub",
        output_path=str(tmp_path), output_mode="per-chapter"), lambda event: None)
    names = sorted(p.name for p in tmp_path.glob("*.mp3"))
    assert names[0].startswith(first)
    assert [n.split("_")[1] for n in names] == [
        f"T{i}.mp3" for i in range(1, count + 1)]


def test_a_sample_leaves_no_folder_behind(tmp_path, monkeypatch):
    script = tmp_path / "runner.py"
    script.write_text("")
    monkeypatch.setattr(so, "resolve_chatterbox_python", lambda: "python.exe")
    plan = build_chatterbox_runner(
        ChatterboxRequest(input_mode="text", text_override="Hello.",
                          output_path_hint=str(tmp_path / "out" / "a.mp3")),
        script, tmp_path / "default")
    assert plan.out_dir.is_dir()
    assert not plan.out_dir.is_relative_to(tmp_path)
    (plan.out_dir / "part.wav").write_bytes(b"x")
    plan.cleanup()
    assert not plan.out_dir.exists()
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize("space", ["\u202f", "\u2009", "\u00a0", " "])
def test_every_kind_of_space_groups_thousands(space):
    plain = normalize_text("Se maksoi 5 500 euroa.", "fi")
    assert "viisituhatta" in plain
    assert normalize_text(f"Se maksoi 5{space}500 euroa.", "fi") == plain


def test_invisible_characters_do_not_split_a_word():
    assert normalize_text("kir\u200bjas\u00adto", "fi").startswith("kirjasto")


def test_punctuation_is_not_something_to_speak(tmp_path, monkeypatch):
    monkeypatch.setattr(tts_engine, "normalize_text", lambda *a, **k: ".")
    with pytest.raises(NothingToSpeakError):
        text_to_speech("ISBN 978-951-0-12345-6.", str(tmp_path / "a.mp3"),
                       TTSConfig(language="fi"))


def test_old_previews_are_removed(tmp_path, monkeypatch):
    import os
    import time

    from src import gui_unified

    monkeypatch.setattr(gui_unified.tempfile, "gettempdir", lambda: str(tmp_path))
    old, recent = gui_unified._preview_file("a_"), gui_unified._preview_file("b_")
    os.utime(old, (time.time() - 7200,) * 2)
    new = gui_unified._preview_file("c_")
    assert [Path(p).exists() for p in (old, recent, new)] == [False, True, True]


def test_the_bundle_check_without_a_file_does_not_open_the_app(monkeypatch):
    from src import main

    monkeypatch.setattr(main.sys, "argv", ["AudiobookMaker.exe", "--check-bundle"])
    with pytest.raises(SystemExit) as stopped:
        main.main()
    assert stopped.value.code == 2
