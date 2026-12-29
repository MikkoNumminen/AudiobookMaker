"""Third review of the book readers: chapters, notes and what looks like a page
header, a page number or a stamp but is text."""

from __future__ import annotations

import fitz
import pytest

from src import pdf_parser
from src.pdf_parser import _looks_like_heading, parse_pdf, raised_digits
from tests.test_book_parsers import _body, _epub, _pdf, _prose, LONG


def _text(start, count=90):
    return _prose(start, count).capitalize()


# --- chapters ---------------------------------------------------------------


@pytest.mark.parametrize("line", [
    "1. luku", "2. osa: Myrsky", "3. kirje", 'Chapter 3 "The Mill"',
    "Luku 1 ”Mylly”", "Chapter 1 (Anna)", "Chapter 1, The Mill",
    "Chapter 5 1918", "Chapter 1 | The Mill", "Chapter One", "Luku IV"])
def test_ordinary_forms_of_a_chapter_heading(line):
    assert _looks_like_heading(line)


@pytest.mark.parametrize("line", [
    "3. joulukuuta", "3. luku kertoo myllystä", "5. päivä toukokuuta",
    "Chapter 3, The Mill, was the first that I wrote",
    'Chapter 4 "The Bridge" was added later', "chapter 3 of this manual",
    "Part 1 (chapters 1 to 4) describes the town", "Chapter one of the book"])
def test_sentences_that_begin_like_a_heading(line):
    assert not _looks_like_heading(line)


@pytest.mark.parametrize("label, numbers", [
    ("CHAPTER", "123"), ("LUKU", ("I", "II", "III")),
    ("Chapter", ("One", "Two", "Three"))])
def test_a_label_with_the_number_on_the_next_line(tmp_path, label, numbers):
    pages = []
    for number in numbers:
        pages.append([(60, label, 16, "hebo"), (90, number, 16, "hebo"),
                      _body(_prose(int(ord(number[0])), 90), 130)])
        pages.append([_body(_prose(len(pages), 90))])
    book = _pdf(tmp_path, pages)
    assert [c.title for c in book.chapters] == [f"{label} {n}" for n in numbers]
    assert book.full_text.count(label) == 3


def test_a_numbered_title_on_two_lines(tmp_path):
    book = _pdf(tmp_path, [
        [(60, f"{n}. Pitkä matka alas\nvanhalle myllylle", 16, "hebo"),
         _body(_text(n))] for n in range(1, 4)])
    assert len(book.chapters) == 3


def test_the_title_stays_under_a_header_with_the_same_words(tmp_path):
    pages = []
    for chapter in ("Chapter 1: The Storm", "Chapter 2: The Mill"):
        for n in range(6):
            title = [(62, chapter, 18, "hebo")] if n == 0 else []
            pages.append([(40, chapter, 9, "helv"), *title,
                          _body(_text(len(pages)), 110)])
    book = _pdf(tmp_path, pages)
    assert len(book.chapters) == 2
    assert book.full_text.count("The Storm") == book.full_text.count("The Mill") == 1


# --- lines at the edge of a page ---------------------------------------------


def _letters(tmp_path, count, lines):
    doc = fitz.open()
    for n in range(count):
        page = doc.new_page()
        body = [_prose(n * 5 + i, 12) for i in range(6 + n * 3 % 17)]
        for i, line in enumerate(lines(n, body)):
            if line:
                page.insert_text((72, 60 + 14 * i), line, fontsize=11)
    doc.save(tmp_path / "letters.pdf")
    doc.close()
    return parse_pdf(tmp_path / "letters.pdf").full_text


def test_greetings_and_signatures_of_letters_are_read(tmp_path):
    text = _letters(tmp_path, 14, lambda n, body: [
        "Dear Father,", None, *body, None, None, "Your loving son,", "Peter"])
    assert [text.count(s) for s in ("Dear Father", "loving son", "Peter")] == [14] * 3


@pytest.mark.parametrize("date", [
    "{}.6.1918", "{} June 1918", "June {}, 1918", "{}. kesäkuuta", "1918-06-{:02}"])
def test_a_date_on_every_page_is_read(tmp_path, date):
    text = _letters(tmp_path, 10, lambda n, body: [date.format(n + 3), None, *body])
    assert all(date.format(n + 3) in text for n in range(10))


def test_line_numbers_in_the_margin_are_not_read(tmp_path):
    def book(name, step):
        doc = fitz.open()
        for n in range(4):
            page = doc.new_page()
            for i in range(28):
                y = 80 + 22 * i
                page.insert_text((110, y), _prose(n * 28 + i, 11), fontsize=11)
                if (i + 1) % step == 0:
                    page.insert_text((60, y), str(i + 1), fontsize=11)
        doc.save(tmp_path / name)
        doc.close()
        return parse_pdf(tmp_path / name).full_text

    for step in (1, 5):
        assert not any(c.isdigit() for c in book(f"{step}.pdf", step))


def test_numbers_of_a_list_stay(tmp_path):
    doc = fitz.open()
    for n in range(6):
        page = doc.new_page()
        for i in range(30):
            page.insert_text((110, 80 + 14 * i), _prose(n * 30 + i, 11), fontsize=11)
            if n == 2 and i < 14:
                page.insert_text((80, 80 + 14 * i), str(i + 1), fontsize=11)
    doc.save(tmp_path / "list.pdf")
    doc.close()
    text = parse_pdf(tmp_path / "list.pdf").full_text
    assert "14" in text and "7" in text


def test_the_last_lines_survive_a_long_note_in_the_margin(tmp_path):
    doc = fitz.open()
    for n in range(5):
        page = doc.new_page()
        page.insert_text((30, 700), "Downloaded from the archive by a guest on "
                         "3 May. All rights are reserved by the owner.",
                         fontsize=7, rotate=90)
        if n < 4:
            page.insert_textbox(fitz.Rect(72, 80, 500, 700), _prose(n, 200),
                                fontsize=11)
        else:
            page.insert_text((72, 80), "and the mill was closed for good.",
                             fontsize=11)
    doc.save(tmp_path / "note.pdf")
    doc.close()
    text = parse_pdf(tmp_path / "note.pdf").full_text
    assert text.endswith("closed for good.")
    assert "Downloaded" not in text


def test_letter_spaced_headings_are_words(tmp_path):
    doc = fitz.open()
    page = doc.new_page()
    writer = fitz.TextWriter(page.rect)
    font, x = fitz.Font("helv"), 72
    for letter in "THE STORM":
        writer.append((x, 80), letter, font=font, fontsize=16)
        x += font.text_length(letter, 16) + 6
    writer.write_text(page)
    page.insert_textbox(fitz.Rect(72, 120, 500, 700), _text(1, 120), fontsize=11)
    page.insert_text((72, 720), "A B C D E", fontsize=11)
    doc.save(tmp_path / "spaced.pdf")
    doc.close()
    text = parse_pdf(tmp_path / "spaced.pdf").full_text
    assert text.startswith("THE STORM\n") and "A B C D E" in text


def test_rows_with_dots_are_left_out_on_a_contents_page_only(tmp_path):
    rows = [(60 + 16 * i, f"{name} ........ {n}", 11, "helv")
            for i, (name, n) in enumerate((("Coffee", 3), ("Tea", 2), ("Soup", 9)))]
    contents = [(60, "Contents", 14, "hebo"), (90, "The Mill ........ 2", 11, "helv")]
    text = _pdf(tmp_path, [
        contents, [*rows, _body(_prose(1, 90), 130)], [_body(_prose(5, 90))],
    ]).full_text
    assert all(name in text for name in ("Coffee", "Tea", "Soup"))
    assert "........ 2" in text and "The Mill" not in text


# --- notes ------------------------------------------------------------------


def _note_book(tmp_path, *pages):
    """*pages*: (lines of text, lines of small print under them)."""
    doc = fitz.open()
    for body, notes in pages:
        page = doc.new_page()
        for i, line in enumerate(body):
            page.insert_text((72, 80 + 14 * i), line, fontsize=11)
        start = 80 + 14 * len(body) + 30
        for i, line in enumerate(notes):
            page.insert_text((72, start + 10 * i), line, fontsize=8)
    doc.save(tmp_path / "notes.pdf")
    doc.close()
    return parse_pdf(tmp_path / "notes.pdf").full_text


def test_a_year_at_the_start_of_a_line_is_no_new_note(tmp_path):
    body = [_prose(i, 12) for i in range(8)]
    text = _note_book(tmp_path, (body, [
        "1 The same view is found in Gamma", "1920, p. 104.", "2 See the letter."]))
    assert "found in Gamma 1920, p. 104." in text
    assert "104.\n\n2 See the letter." in text


def test_notes_that_go_on_over_the_page_turn_keep_their_order(tmp_path):
    body = [_prose(i, 12) for i in range(8)]
    text = _note_book(
        tmp_path, (body, ["1 First note.", "2 Second note, which the clerk"]),
        (body, ["wrote much later.", "3 Third note."]))
    places = [text.index(s) for s in (
        "First note", "Second note", "wrote much later", "Third note")]
    assert places == sorted(places)
    assert "which the clerk wrote much later." in text


@pytest.mark.parametrize("before, raised, after, read", [
    ("the ", "14", "C method", "14"), ("(", "14", "C) dating", "14"),
    ("klo 8", "30", " alkaa", " 30"), ("1939–45", "12", " he", "¹²"),
    ("only 25", "12", " men", "¹²"), ("Smith's", "2", " theory", ""),
    ("EU:n", "3", " mukaan", ""), ("World War I", "2", " was", ""),
    ("Vitamin C", "3", " is", ""), ("Then x", "2", " is", "²"),
    ("20 m", "2", " of", "²")])
def test_raised_numbers(before, raised, after, read):
    assert raised_digits(before, raised, after) == read


# --- pages with a picture -----------------------------------------------------


def test_words_on_a_picture_are_kept_and_a_stamp_is_not_text():
    def page(num, *texts):
        return num, [pdf_parser._Line(t, 0, 20.0 * i, 90, 11, False, i)
                     for i, t in enumerate(texts)]

    own = [page(1, "The squirrel lived in a tree."), page(2, "Archive 12"),
           page(3, "Archive 13"), page(4, "It slept.")]
    own_text = pdf_parser._own_text_pages(own, [1, 2, 3, 4])
    assert own_text == {1, 4}
    read = [page(1, "The squimel"), page(2, "Scanned words"),
            page(4, "A whole page of print that nobody had stored as text. " * 2)]
    best = {n: lines[0].text for n, lines in
            pdf_parser._best_of(own, read, own_text)}
    assert best[1] == "The squirrel lived in a tree."
    assert best[2] == "Scanned words"
    assert best[4].startswith("A whole page")


# --- EPUB -------------------------------------------------------------------


@pytest.mark.parametrize("html, read", [
    ('a <a epub:type="noteref" href="#n">melancholy</a> man', "a melancholy man"),
    ('He left.<a epub:type="noteref" href="#n">2</a> Nobody', "He left. Nobody"),
    ('from equation <a href="#e">(3)</a> we get', "from equation (3) we get"),
    ("<math><mn>2</mn><mfrac><mn>3</mn><mn>4</mn></mfrac></math> cups", "2 3/4 cups"),
    ("<m:math><m:mfrac><m:mn>1</m:mn><m:mn>2</m:mn></m:mfrac></m:math> cup", "1/2 cup"),
    ("<math><msup><mi>x</mi><mn>2</mn></msup>"
     "<annotation>x^2</annotation></math> is", "x² is"),
    ("the number 1010<sub>2</sub> is", "the number 1010 2 is"),
    ('in 1850<span style="vertical-align: super">2</span> it', "in 1850 it"),
    ('in 1850<span class="up">2</span> it', "in 1850 it"),
])
def test_inline_parts_of_an_epub(tmp_path, html, read):
    style = "<style>span.up {vertical-align:super}</style>"
    book = _epub(tmp_path, {"a.xhtml": f"<p>{LONG} {style} {html}.</p>"})
    assert read in book.full_text


@pytest.mark.parametrize("html, title", [
    ("<span>Chapter One</span><span>The Storm</span>", "Chapter One The Storm"),
    ("<span>T</span><span>HE STORM</span>", "THE STORM")])
def test_a_chapter_number_and_title_in_two_spans(tmp_path, html, title):
    book = _epub(tmp_path, {"a.xhtml": f"<h1>{html}</h1><p>{LONG}</p>"})
    assert book.chapters[0].title == title
