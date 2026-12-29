"""The runner's work folder: what is reused, what is swept, how files are named."""

from __future__ import annotations

from pathlib import Path
import json
import sys
import time
import types

import pytest

from tests._runner_harness import _Engine, gca, make_runner


@pytest.fixture
def run(tmp_path, monkeypatch):
    return make_runner(tmp_path, monkeypatch)


def _chunks(folder):
    return sorted(p.name for p in (folder / ".chunks").glob("chunk_*.wav"))


# ---------------------------------------------------------------- reuse


def test_parts_in_the_folder_of_the_last_release_are_used(
        run, tmp_path, monkeypatch):
    # 3.24 put every book in the default folder, whatever Save to said.
    assert run(_Engine()) == 0
    earlier = tmp_path / "default"
    run.out.rename(earlier)
    monkeypatch.setenv(gca.EARLIER_OUTPUT_ENV, str(earlier))
    engine = _Engine()
    assert run(engine) == 0
    assert engine.calls == []
    assert _chunks(earlier / "book")  # nothing was taken away from it


def test_parts_are_copied_where_links_are_not_possible(run, monkeypatch):
    assert run(_Engine(), name="one.txt") == 0

    def no_link(*_a):
        raise OSError("another drive")

    monkeypatch.setattr(gca.os, "link", no_link)
    engine = _Engine()
    assert run(engine, name="two.txt") == 0
    assert engine.calls == []
    assert not list((run.out / "two" / ".chunks").glob("*.tmp.wav"))


def _as_old_version(monkeypatch):
    new_key = gca._voice_key
    monkeypatch.setattr(gca, "_voice_key",
                        lambda args, **_k: new_key(args, old_style=True))


def test_old_names_are_found_in_another_folder_too(run, tmp_path, monkeypatch):
    clip = tmp_path / "a.wav"
    clip.write_bytes(b"recording")
    with monkeypatch.context() as m:
        _as_old_version(m)
        assert run(_Engine(), name="one.txt",
                   extra=("--ref-audio", str(clip))) == 0
    engine = _Engine()
    assert run(engine, name="two.txt", extra=("--ref-audio", str(clip))) == 0
    assert engine.calls == []


def test_silence_of_an_old_version_is_tried_again(run, tmp_path, monkeypatch):
    clip = tmp_path / "a.wav"
    clip.write_bytes(b"recording")
    extra = ("--ref-audio", str(clip))
    with monkeypatch.context() as m:
        _as_old_version(m)
        assert run(_Engine(always_fail={"kappale kertoo"}), extra=extra) == 0
    engine = _Engine()
    assert run(engine, extra=extra) == 0
    assert len(engine.calls) == 1


def test_a_pack_imported_again_is_the_same_voice(tmp_path):
    packs = [tmp_path / "one", tmp_path / "two"]
    for i, pack in enumerate(packs):
        pack.mkdir()
        (pack / "adapter.bin").write_bytes(b"weights")
        gca.os.utime(pack / "adapter.bin", (1000 + i, 1000 + i))
    same = [gca._fingerprint_path(str(p)) for p in packs]
    assert same[0] == same[1]
    # Trained again in place: the same size, another voice.
    (packs[1] / "adapter.bin").write_bytes(b"wEights")
    assert gca._fingerprint_path(str(packs[1])) != same[0]


# ---------------------------------------------------------------- sweeping


def test_another_document_of_the_same_name_keeps_its_parts(
        run, tmp_path, monkeypatch):
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    assert run(_Engine(), name="a/01.txt") == 0
    folder = run.out / "01"
    first = set(_chunks(folder))
    from tests import _runner_harness as harness
    monkeypatch.setattr(harness, "TEXT", "Another text that is long enough "
                                         "to be a part of its own.\n")
    assert run(_Engine(), name="b/01.txt") == 0
    assert first <= set(_chunks(folder))


def test_extracted_text_is_one_document_on_every_run():
    a = gca._source_id("C:/temp/abm_1/report_0a1b2c3d4e5f.txt")
    assert a == gca._source_id("C:/temp/abm_2/report_0a1b2c3d4e5f.txt")
    assert gca._source_id("C:/a/01.txt") != gca._source_id("C:/b/01.txt")


def test_an_accepted_part_that_is_gone_is_judged_again(run):
    assert run(_Engine()) == 0
    folder = run.out / "book"
    keep, gone = _chunks(folder)[:2]
    keys = [name[len("chunk_"):-len(".wav")] for name in (keep, gone)]
    accepted = folder / gca.ACCEPTED_CHUNKS_FILE
    accepted.write_text("\n".join(keys) + "\n", encoding="utf-8")
    (folder / ".chunks" / gone).unlink()
    assert run(_Engine()) == 0
    assert accepted.read_text(encoding="utf-8").split() == [keys[0]]


@pytest.mark.parametrize("same_source, left", [(True, False), (False, True)])
def test_chapter_files_of_an_earlier_numbering_go(run, tmp_path, same_source, left):
    folder = run.out / "book"
    folder.mkdir(parents=True)
    (folder / "02_Old title.mp3").write_bytes(b"old")
    (folder / "my own.mp3").write_bytes(b"kept")
    source = tmp_path / ("book.txt" if same_source else "other/book.txt")
    (folder / ".progress.json").write_text(json.dumps({
        "source": str(source),
        "completed_chapters": [
            {"mp3": "02_Old title.mp3", "parts": ["02_Old title.mp3"]},
            {"mp3": "..\\outside.mp3"}, {"mp3": "my own.mp3"}],
    }), encoding="utf-8")
    assert run(_Engine()) == 0
    assert (folder / "02_Old title.mp3").exists() is left
    assert (folder / "my own.mp3").exists()
    assert (folder / "01_Text.mp3").exists()


def test_earlier_files_are_remembered_by_a_run_that_is_cut_off(tmp_path):
    record = tmp_path / ".progress.json"
    record.write_text(json.dumps({
        "source": "book.pdf", "earlier_files": ["03_Old.mp3"],
        "completed_chapters": [{"parts": ["01_New.mp3", "02_New.mp3"]}],
    }), encoding="utf-8")
    assert gca._files_of_earlier_runs(record, "book.pdf") == {
        "03_Old.mp3", "01_New.mp3", "02_New.mp3"}


# ---------------------------------------------------------------- names


def test_a_file_open_in_a_player_is_written_into(tmp_path, monkeypatch):
    part, target = tmp_path / "a.mp3.part", tmp_path / "a.mp3"
    part.write_bytes(b"new")
    target.write_bytes(b"old and longer")
    monkeypatch.setattr(gca.time, "sleep", lambda s: None)

    def locked(*_a):
        raise PermissionError("in use")

    monkeypatch.setattr(gca.os, "replace", locked)
    assert gca._move_into_place(part, target) == target
    assert target.read_bytes() == b"new"
    assert not part.exists()


def test_a_file_nobody_may_write_gets_another_name(tmp_path, monkeypatch, capsys):
    import shutil
    part, target = tmp_path / "a.mp3.part", tmp_path / "a.mp3"
    part.write_bytes(b"new")
    target.write_bytes(b"old")
    monkeypatch.setattr(gca.time, "sleep", lambda s: None)
    real = gca.os.replace

    def locked(src, dst):
        if dst == target:
            raise PermissionError("in use")
        real(src, dst)

    def refused(*_a):
        raise PermissionError("in use")

    monkeypatch.setattr(gca.os, "replace", locked)
    monkeypatch.setattr(shutil, "copyfile", refused)
    made = gca._move_into_place(part, target)
    assert made.name == "a_2.mp3" and made.read_bytes() == b"new"
    assert target.read_bytes() == b"old"
    assert "a_2.mp3" in capsys.readouterr().out


def test_a_few_chapters_keep_their_numbers():
    book = types.SimpleNamespace(chapters=[
        types.SimpleNamespace(index=i, title=str(i), content=text)
        for i, text in enumerate(["One.", "* * *", "Two.", "Three."])])
    assert [(pos, ch.index) for pos, ch in gca._select_chapters(book, {3})] == [(3, 3)]


def test_a_capped_run_does_not_touch_the_real_chapter(run):
    assert run(_Engine()) == 0
    whole = run.out / "book" / "01_Text.mp3"
    whole.write_bytes(b"the whole chapter")
    assert run(_Engine(), extra=("--chunks-per-chapter", "1")) == 0
    assert whole.read_bytes() == b"the whole chapter"


# ---------------------------------------------------------------- text


@pytest.mark.parametrize("text", [
    "She waited.... and then he came.", "Once . . . upon a time there was a mill.",
    "Alone.... 5\nTwo lines."])
def test_dots_in_a_story_are_no_contents_page(text):
    assert gca._skip_reason(text) is None


@pytest.mark.parametrize("language, extra", [
    ("fi", "ISBN 978-951-1-23456-7\n\n* * *"), ("en", "ISBN 978-951-1-23456-7."),
    ("en", ". . .\n\nIt went on."), ("fi", "–\n\n...")])
def test_a_line_without_words_costs_no_pause_and_is_not_said(language, extra):
    chapter = types.SimpleNamespace(content=(
        f"Alku\n\n{extra}\n\nTämä on ensimmäinen kappale, joka on tarpeeksi pitkä.\n\n"
        "Loppu\n\nTämä on toinen kappale, joka on myös aivan tarpeeksi pitkä."))
    chunks, headings = gca._prepare_chapter_chunks(chapter, 300, 0, language)
    assert len(headings) >= 2
    assert all(any(c.isalnum() for c in chunk) for chunk in chunks)


def test_the_voice_recording_is_read_from_a_copy(tmp_path):
    """A pack replaced in the middle of a run must not change the narrator."""
    clip = tmp_path / "pack" / "reference.wav"
    clip.parent.mkdir()
    clip.write_bytes(b"one")
    out = tmp_path / "out"
    out.mkdir()
    copy = Path(gca._own_copy(str(clip), out))
    clip.write_bytes(b"two")
    assert copy.parent == out and copy.read_bytes() == b"one"
    assert gca._own_copy(None, out) is None
    assert gca._own_copy(str(clip), tmp_path / "missing") == str(clip)


def test_the_file_really_written_is_the_one_used(tmp_path, monkeypatch):
    """A player has the old chapter open: the new one gets another name."""
    run = make_runner(tmp_path, monkeypatch)

    def assemble(chunks_dir, keys, chunks, chapter_mp3, *a, **k):
        made = chapter_mp3.with_name(f"{chapter_mp3.stem}_2.mp3")
        made.write_bytes(b"new")
        return [(made, 1000)]

    monkeypatch.setattr(gca, "_assemble_chapter_parts", assemble)
    assert run(_Engine()) == 0
    record = json.loads((run.out / "book" / ".progress.json").read_text("utf-8"))
    assert record["completed_chapters"][0]["mp3"] == "01_Text_2.mp3"


@pytest.mark.skipif(sys.platform != "win32", reason="names on a Windows drive")
def test_a_title_in_other_capitals_does_not_delete_the_new_file(run):
    assert run(_Engine()) == 0
    record = run.out / "book" / ".progress.json"
    record.write_text(record.read_text("utf-8").replace("01_Text", "01_TEXT"), "utf-8")
    assert run(_Engine()) == 0
    assert (run.out / "book" / "01_Text.mp3").is_file()


def test_parts_are_found_in_every_folder_used_lately(tmp_path, monkeypatch):
    for name in ("a", "b"):
        (tmp_path / name / "book" / ".chunks").mkdir(parents=True)
    monkeypatch.setenv(gca.EARLIER_OUTPUT_ENV, "|".join(
        [str(tmp_path / "a"), "Z:\\not there", str(tmp_path / "b")]))
    found = gca._folders_with_chunks(tmp_path / "now" / "book")
    assert {p.parent.name for p in found} == {"a", "b"}


# ---------------------------------------------------------------- final check


def test_a_cut_off_part_is_tried_again_when_its_retries_failed(run):
    """The first take is far too short, and then the engine breaks down."""
    class Breaks(_Engine):
        def generate(self, text, **kwargs):
            wav = super().generate(text, **kwargs)
            if text.startswith("Ensimmäinen"):
                if sum(t == text for t, _on in self.calls) > 1:
                    raise RuntimeError("out of order")
                wav.shape = (1, self.sr)
            return wav

    assert run(Breaks()) == 0
    engine = _Engine()
    assert run(engine) == 0
    assert [t[:11] for t, _on in engine.calls] == ["Ensimmäinen"]


def test_a_short_contents_list_does_not_silence_the_text_after_it():
    contents = "\n".join(f"Chapter {i} ........ {i * 7}" for i in range(1, 4))
    assert gca._skip_reason(contents) == "table of contents"
    prose = "The old mill stood by the river, and nobody had used it. " * 30
    assert gca._skip_reason(f"{contents}\n{prose}\n{prose}") is None


@pytest.mark.parametrize("dots", [".", ". "])
def test_a_long_dotted_line_takes_no_time(dots):
    from src import pdf_parser
    line = "Name " + dots * 3000 + "end"
    begin = time.perf_counter()
    assert gca._skip_reason(line) is None
    assert not pdf_parser._CONTENTS_LINE_RE.search(line)
    assert time.perf_counter() - begin < 2
    for rule in (gca._CONTENTS_LINE_RE, pdf_parser._CONTENTS_LINE_RE):
        assert rule.search("The Mill " + dots * 9 + " 12")
        assert not rule.search("The Mill" + "." * 3 + " 12")
