"""The last check of the third review: where its own fixes had gone too far."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from src import synthesis_orchestrator as so
from src.pdf_parser import _is_letter_spaced, raised_digits
from tests.test_book_parsers import _body, _epub, _pdf, _prose


def _text(start, count=90):
    return _prose(start, count).capitalize() + "."


@pytest.mark.parametrize("footer", ["Annual report {n}/12", "Vuosikertomus, sivu {n}/12"])
def test_a_page_of_the_total_is_no_date(tmp_path, footer):
    book = _pdf(tmp_path, [
        [_body(_text(n)), (780, footer.format(n=n), 11, "helv")] for n in range(1, 13)])
    assert "/12" not in book.full_text


@pytest.mark.parametrize("header", ["Annual report, Example Ltd.", "Who Goes There?"])
def test_a_header_in_text_size_that_ends_in_a_stop(tmp_path, header):
    book = _pdf(tmp_path, [
        [(40, header, 11, "helv"), _body(_text(n))] for n in range(1, 11)])
    assert header not in book.full_text


@pytest.mark.parametrize("mark, before, after, said", [
    ("15", "grows from 10", " atoms", "¹⁵"), ("20", "from 2", " values", "²⁰"),
    ("30", "klo 9", " alkaa", " 30"), ("30", "open from 9", " to noon", " 30"),
    ("2", "Then X", " grows", "²"), ("2", "Heterogeneity I", " was low", "²"),
    ("3", "World War I", " ended", ""), ("2", "Henry V", " won", ""),
    ("2", "came down. ", "He went", ""), ("3", "the hill. ", "I saw", ""),
    ("14", "the ", "C method", "14")])
def test_what_a_raised_number_means(mark, before, after, said):
    assert raised_digits(before, mark, after) == said


@pytest.mark.parametrize("line, spaced", [
    ("C H A P T E R", True), ("C H A P T E R 1", True), ("L U K U 12", True),
    ("5 3 8 1 7 2 4", False), ("A B C D E F", False), ("1 2 3 4 5", False)])
def test_letters_set_far_apart(line, spaced):
    assert _is_letter_spaced(line) is spaced


def test_a_paragraph_that_names_a_chapter_and_a_section(tmp_path):
    book = _pdf(tmp_path, [[
        _body(_text(1)),
        _body("Chapter 3, Section 7 of the Act lays down the rules on noise at\n"
              "work and at home. " + _text(2, 40), 330)]])
    assert len(book.chapters) == 1
    assert "noise at work and at home" in " ".join(book.full_text.split())


@pytest.mark.parametrize("mark", ["xii", "iv", "¹", "[note 1]", "1024", "1."])
def test_note_marks_of_every_kind(tmp_path, mark):
    from src.epub_parser import parse_epub

    link = f'<a epub:type="noteref" href="#n">{mark}</a>'
    path = _epub(tmp_path, {
        "a.xhtml": f"<p>He stood{link} by the river.</p>"
                   '<p>The <a epub:type="noteref" href="#n">trellis</a> was old.</p>'})
    book = path if hasattr(path, "full_text") else parse_epub(path)
    assert "He stood by the river." in book.full_text
    assert "The trellis was old." in book.full_text


@pytest.mark.parametrize("heading, title", [
    ("<span>CH</span><span>APTER</span> 2", "CHAPTER 2"),
    ("<span>CHAPTER</span><span>ONE</span>", "CHAPTER ONE"),
    ("<span>19</span><span>18</span>", "1918"),
    ("<span>12</span><span>The Garden</span>", "12 The Garden")])
def test_a_heading_in_several_pieces(tmp_path, heading, title):
    from src.epub_parser import parse_epub

    path = _epub(tmp_path, {"a.xhtml": f"<h2>{heading}</h2><p>{_text(1)}</p>"})
    book = path if hasattr(path, "full_text") else parse_epub(path)
    assert title in book.full_text


@pytest.mark.parametrize("suffix", [".pdf", ".txt"])
def test_an_audiobook_without_a_copy_is_kept_for_every_kind_of_file(tmp_path, suffix):
    source = tmp_path / f"My Book{suffix}"
    source.write_text(_text(1), encoding="utf-8")
    runner = tmp_path / "generate_chatterbox_audiobook.py"
    runner.write_text("# stub", encoding="utf-8")
    request = so.ChatterboxRequest(
        input_mode="pdf", pdf_path=str(source), language="en", chunk_chars=300,
        output_path_hint=str(tmp_path / "out" / "My Book.mp3"))
    seen = []
    with patch.object(so, "resolve_chatterbox_python", return_value=tmp_path / "p.exe"), \
            patch.object(so, "needs_ocr", return_value=False), \
            patch.object(so, "keep_undelivered",
                         side_effect=lambda work, name: seen.append((work, name))):
        plan = so.build_chatterbox_runner(request, runner, tmp_path / "out")
    plan.cleanup()
    assert [name for _work, name in seen] == ["My Book"]
    assert seen[0][0].parent == tmp_path / "out"


def test_the_parts_of_another_typed_text_are_not_these(tmp_path):
    import hashlib

    from src.gui_unified import _has_parts_of

    digest = hashlib.sha256("Hei maailma.".encode("utf-8")).hexdigest()[:16]
    (tmp_path / f"abm_text_{digest}" / ".chunks").mkdir(parents=True)
    assert _has_parts_of(str(tmp_path), None, " Hei maailma. ")
    assert not _has_parts_of(str(tmp_path), None, "Hei kylä.")
    assert not _has_parts_of("", None, "Hei maailma.")
