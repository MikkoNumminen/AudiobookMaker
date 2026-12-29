"""Second review of the book readers: what looks like decoration but is text."""

from __future__ import annotations

import random
import zipfile

import fitz
import pytest

from src import pdf_parser
from src.docx_parser import parse_docx
from src.pdf_parser import parse_pdf, raised_digits
from src.tts_normalizer import normalize_text
from tests.test_book_parsers import _body, _docx, _epub, _p, _pdf, _prose, _W, LONG


def _lines(tmp_path, pages, step=14, size=11):
    """*pages*: for each page, its lines from the top, None for a gap."""
    doc = fitz.open()
    for lines in pages:
        page = doc.new_page()
        for i, line in enumerate(lines):
            if line:
                page.insert_text((72, 60 + i * step), line, fontsize=size)
    path = tmp_path / "lines.pdf"
    doc.save(path)
    doc.close()
    return parse_pdf(path)


def _full(n):
    return _prose(n, 14)


# --- PDF: page edges ------------------------------------------------------------


@pytest.mark.parametrize("header", [True, False])
def test_short_replies_of_a_novel_are_never_page_headers(tmp_path, header):
    dice = random.Random(4)
    said, pages = {"No.": 0, "Yes.": 0, "I know.": 0}, []
    for n in range(200):
        lines = ["The Grey Mill", None, None] if header else []
        for i in range(36):
            if dice.random() < 0.05:
                reply = dice.choice(list(said))
                said[reply] += 1
                lines.append(reply)
            else:
                lines.append(_full(n * 3 + i))
        pages.append(lines + ([None, None, str(n + 7)] if header else []))
    text = _lines(tmp_path, pages).full_text
    assert {reply: text.count(reply) for reply in said} == said
    assert "Grey Mill" not in text


@pytest.mark.parametrize("title", ["Day {}", "Lesson {}", "Kirje {}", "Week {}"])
@pytest.mark.parametrize("size, font", [(18, "helv"), (11, "hebo")])
def test_a_numbered_title_on_every_page_is_read(tmp_path, title, size, font):
    book = _pdf(tmp_path, [
        [(60, title.format(n), size, font), _body(_prose(n, 90)),
         (780, str(n), 9, "helv")] for n in range(1, 7)])
    assert all(title.format(n) in book.full_text for n in range(1, 7))


@pytest.mark.parametrize("numbers", [
    lambda n: (2 * n + 22, 2 * n + 23), lambda n: (2 * n + 1,)])
@pytest.mark.parametrize("count", [1, 2, 8])
def test_page_numbers_of_spreads_and_excerpts_are_not_read(tmp_path, numbers, count):
    doc = fitz.open()
    for n in range(1, count + 1):
        page = doc.new_page()
        page.insert_textbox(fitz.Rect(72, 100, 500, 700), _prose(n, 150), fontsize=11)
        for i, number in enumerate(numbers(n)):
            page.insert_text((80 + i * 380, 790), str(number), fontsize=11)
    path = tmp_path / "spreads.pdf"
    doc.save(path)
    doc.close()
    assert not any(c.isdigit() for c in parse_pdf(path).full_text)


def test_all_rows_of_a_letterhead_are_left_out(tmp_path):
    doc = fitz.open()
    for n in range(1, 7):
        page = doc.new_page()
        for x, y, text in ((72, 40, "Example Oy"), (250, 40, "MUISTIO"),
                           (450, 40, f"{n} (6)"), (72, 54, "Kehitys"),
                           (250, 54, "12.5.2024"), (72, 770, "Example Oy"),
                           (72, 782, "Katu 1"), (72, 794, "Helsinki")):
            page.insert_text((x, y), text, fontsize=11)
        page.insert_textbox(fitz.Rect(72, 100, 500, 700), _prose(n, 200), fontsize=11)
    path = tmp_path / "letter.pdf"
    doc.save(path)
    doc.close()
    text = parse_pdf(path).full_text
    for piece in ("Example", "MUISTIO", "(6)", "Kehitys", "2024", "Katu", "Helsinki"):
        assert piece not in text


def test_watermarks_and_pages_stored_on_their_side(tmp_path):
    doc = fitz.open()
    for n in range(1, 7):
        page = doc.new_page()
        page.insert_textbox(fitz.Rect(72, 100, 500, 700), _prose(n, 200), fontsize=11)
        page.insert_text((290, 790), str(n + 30), fontsize=11)
        point = fitz.Point(200, 500)
        page.insert_text(point, "DRAFT", fontsize=60,
                         morph=(point, fitz.Matrix(45)))
    plain, turned = tmp_path / "a.pdf", tmp_path / "b.pdf"
    doc.save(plain)
    for page in doc:
        page.set_rotation(90)
    doc.save(turned)
    doc.close()
    for path in (plain, turned):
        text = parse_pdf(path).full_text
        assert "DRAFT" not in text
        assert not any(c.isdigit() for c in text)


# --- PDF: small print, spacing, initials ------------------------------------------


def test_small_print_that_is_no_footnote_keeps_its_place(tmp_path):
    notes = [f"{i}. Note {i} speaks of {_prose(i, 25)}" for i in range(1, 25)]
    book = _pdf(tmp_path, [
        [(60, "Notes", 14, "hebo")]
        + [(90 + i * 40, note, 8, "helv") for i, note in enumerate(notes[:12])],
        [(60 + i * 40, note, 8, "helv") for i, note in enumerate(notes[12:])]])
    order = [book.full_text.index(f"Note {i} ") for i in range(1, 25)]
    assert order == sorted(order)


def test_a_footnote_under_the_first_column_waits(tmp_path):
    doc = fitz.open()
    page = doc.new_page()
    page.insert_textbox(fitz.Rect(50, 60, 280, 600), _prose(0, 190) + " LEFTEND", fontsize=11)
    page.insert_textbox(fitz.Rect(50, 700, 280, 760), "1 See the older survey.", fontsize=8)
    page.insert_textbox(fitz.Rect(310, 60, 540, 600), "goes on here " + _prose(5, 80) + ".", fontsize=11)
    path = tmp_path / "columns.pdf"
    doc.save(path)
    doc.close()
    text = parse_pdf(path).full_text
    assert "LEFTEND goes on" in text
    assert "1 See the older survey." in text


def test_wide_line_spacing_does_not_end_the_sentence(tmp_path):
    lines = ["The mill stood by the river and nobody had used it for all",
             "of these years, and then it was written down for us by Mr.",
             "Smith long ago in a book that nobody has seen since those",
             "days, while the water went on turning the old wheel there",
             "and the people of the village walked past it every single",
             "morning on their way to the fields on the other side now."]
    text = _lines(tmp_path, [lines], step=24).full_text
    assert "by Mr. Smith long ago" in text


@pytest.mark.parametrize("letter, rest, space, wanted", [
    ("T", "he mill stood by the river and", 0, "The mill"),
    ("A", "fter the storm nobody came to", 0, "After the"),
    ("A", "cold wind blew over the river", 3, "A cold"),
    ("A", "mill stood by the river and", 0, "A mill"),
])
def test_a_large_first_letter_joins_its_word(tmp_path, letter, rest, space, wanted):
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((72, 122), letter, fontsize=32)
    page.insert_text((96 + space, 108), rest, fontsize=11)
    page.insert_text((96, 122), "nobody had used it for years while the", fontsize=11)
    page.insert_textbox(fitz.Rect(72, 126, 330, 400), _prose(3, 60), fontsize=11)
    path = tmp_path / "initial.pdf"
    doc.save(path)
    doc.close()
    assert parse_pdf(path).full_text.startswith(wanted)


def test_wrapped_steps_and_notes_are_not_chapters(tmp_path):
    steps = []
    for n in range(1, 4):
        steps += [f"{n}) Open the valve and wait until the water has", "gone down before you go on."]
    assert len(_lines(tmp_path, [steps * 2]).chapters) == 1


def test_a_stamped_scan_is_read_by_ocr(tmp_path):
    picture = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 20, 20), False)
    picture.clear_with(200)
    with fitz.open() as doc:
        for _ in range(2):
            page = doc.new_page()
            page.insert_image(page.rect, pixmap=picture)
            page.insert_text((72, 820), "Scanned at the library", fontsize=8)
        doc.new_page().insert_textbox(fitz.Rect(72, 60, 500, 700), _prose(1, 60))
        doc.save(tmp_path / "scan.pdf")
    assert pdf_parser.scanned_pages(tmp_path / "scan.pdf") == [1, 2]


def test_hyphens_stored_as_soft_ones_are_kept(tmp_path):
    class Line:
        def __init__(self, text):
            self.text = text

    lines = [Line("It was open in 1939\u00ad1945 to well\u00adknown men")]
    pdf_parser._restore_hyphens([(1, lines)])
    assert lines[0].text == "It was open in 1939-1945 to well-known men"
    lines = [Line("sana\u00adlista ja e-kirja")]
    pdf_parser._restore_hyphens([(1, lines)])
    assert "\u00ad" in lines[0].text


# --- Raised print, in every format ------------------------------------------------


@pytest.mark.parametrize("before, raised, after, wanted", [
    ("Add ", "1", "/2 cup", "1"), ("Add 1", "1", "\u20442 cups", " 1"),
    ("built in 1850", "1,2", " and", ""), ("built in 1850", "3-5", "", ""),
    ("in 1850", "[4]", "", ""), ("the old", "a", " mill", ""), ("M", "r", " S", "r"),
    ("10", "-6", " m", "\u207b\u2076"), ("30 m", "2", "", "\u00b2"),
    ("9.8 m/sec", "2", "", "\u00b2"), ("the 20", "th", " day", "th"),
])
def test_raised_print(before, raised, after, wanted):
    assert raised_digits(before, raised, after) == wanted


@pytest.mark.parametrize("body, wanted", [
    ("<p>born in 1850<a href='#n2'>2</a> and died</p>", "born in 1850 and died"),
    ("<p>He left in 1945.<a href='#n'>12</a> Then</p>", "He left in 1945. Then"),
    ("<p>built<a href='#n'>a</a> it in 1850<a href='#n'>[1]</a>.</p>", "built it in 1850."),
    ("<p>in 1850<sup>1,2</sup> it</p>", "in 1850 it"),
    ("<p>see page <a href='#p12'>12</a> now</p>", "see page 12 now"),
    ("<p>see (<a href='#p12'>12</a>) now</p>", "see (12) now"),
    ("<p>M<sup>r</sup> Smith</p>", "Mr Smith"),
    ("<p>Add 1<sup>1</sup>\u2044<sub>2</sub> cups</p>", "Add 1 1/2 cups"),
    ("<p>past the<span class='pagenum'>12</span> door</p>", "past the door"),
])
def test_epub_notes_and_fractions(tmp_path, body, wanted):
    book = _epub(tmp_path, {"a.xhtml": f"<p>{LONG}</p>{body}"})
    assert book.full_text.endswith(wanted)


# --- EPUB -------------------------------------------------------------------------


def _epub_bytes(tmp_path, page: bytes, media="application/xhtml+xml"):
    path = tmp_path / "raw.epub"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("mimetype", "application/epub+zip")
        zf.writestr("META-INF/container.xml",
                    '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
                    '<rootfiles><rootfile full-path="c.opf" '
                    'media-type="application/oebps-package+xml"/></rootfiles></container>')
        zf.writestr("c.opf",
                    '<package xmlns="http://www.idpf.org/2007/opf" version="3.0">'
                    '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
                    '<dc:title>The Mill</dc:title></metadata><manifest>'
                    f'<item id="a" href="a.html" media-type="{media}"/></manifest>'
                    '<spine><itemref idref="a"/></spine></package>')
        zf.writestr("a.html", page)
    from src.epub_parser import parse_epub
    return parse_epub(path)


@pytest.mark.parametrize("label", [
    '<meta charset="iso-8859-1">', '<meta charset="windows-1252">',
    '<?xml version="1.0" encoding="utf-16"?>', '<?xml version="1.0" encoding="us-ascii"?>'])
def test_an_old_charset_label_does_not_garble_a_page(tmp_path, label):
    text = "\u00c4iti s\u00f6i \u201ey\u00f6ll\u00e4\u201d. " * 5
    page = f"{label}<html><body><p>{text}</p></body></html>".encode()
    assert "\u00c4iti s\u00f6i" in _epub_bytes(tmp_path, page).full_text


def test_pages_with_unclosed_tags_and_old_types_are_read(tmp_path):
    page = "<html><head><title>x</title><body>" + "".join(
        f"<p>Line number {i}." for i in range(1500))
    text = _epub_bytes(tmp_path, page.encode(), "text/html").full_text
    assert "Line number 0." in text and "Line number 1499." in text


# --- Word -------------------------------------------------------------------------


def _run(text, props=""):
    return f"<w:r><w:rPr>{props}</w:rPr><w:t xml:space='preserve'>{text}</w:t></w:r>"


_UP = '<w:vertAlign w:val="superscript"/>'


@pytest.mark.parametrize("runs, wanted", [
    (_run("in 1945") + _run("12", _UP) + _run(" it"), "in 1945 it"),
    (_run("40 m") + _run("2", _UP), "40 m\u00b2"),
    (_run("Add ") + _run("1", _UP) + _run("/") + _run("2") + _run(" cup"), "Add 1/2 cup"),
    (_run("Seen.") + _run("hidden", "<w:vanish/>"), "Seen."),
    (_run("Seen.") + _run(" too", '<w:vanish w:val="0"/>'), "Seen. too"),
])
def test_docx_raised_and_hidden_text(tmp_path, runs, wanted):
    assert _docx(tmp_path, f"<w:p>{runs}</w:p>").full_text == wanted


def test_docx_contents_list_is_not_read(tmp_path):
    styles = ('<w:style w:styleId="Sisluet1"><w:name w:val="toc 1"/></w:style>')
    listed = ('<w:sdt><w:sdtPr><w:docPartObj><w:docPartGallery '
              'w:val="Table of Contents"/></w:docPartObj></w:sdtPr>'
              f'<w:sdtContent>{_p("Contents")}{_p("The Mill 3")}</w:sdtContent></w:sdt>')
    book = _docx(tmp_path, listed + _p("The Storm 17", "Sisluet1") + _p("It rained."), styles)
    assert book.full_text == "It rained."


def test_docx_strict_format_and_other_part_names(tmp_path):
    strict = "http://purl.oclc.org/ooxml/wordprocessingml/main"
    rel = "http://purl.oclc.org/ooxml/officeDocument/relationships"
    ns = 'xmlns="http://schemas.openxmlformats.org/package/2006/relationships"'
    path = tmp_path / "strict.docx"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("_rels/.rels", f'<Relationships {ns}><Relationship Id="1" '
                    f'Type="{rel}/officeDocument" Target="word/document2.xml"/></Relationships>')
        zf.writestr("word/_rels/document2.xml.rels", f'<Relationships {ns}><Relationship '
                    f'Id="1" Type="{rel}/styles" Target="styles2.xml"/></Relationships>')
        zf.writestr("word/styles2.xml", f'<w:styles xmlns:w="{strict}"><w:style w:styleId="O">'
                    '<w:name w:val="heading 1"/></w:style></w:styles>')
        body = (_p("Alku", "O") + _p("Se satoi.") + _p("Loppu", "O") + _p("Se loppui."))
        zf.writestr("word/document2.xml", f'<w:document xmlns:w="{strict}"><w:body>{body}'
                    "</w:body></w:document>")
    assert [c.title for c in parse_docx(path).chapters] == ["Alku", "Loppu"]


def test_docx_equations_are_read(tmp_path):
    math = "http://schemas.openxmlformats.org/officeDocument/2006/math"
    part = (f'<m:oMath xmlns:m="{math}"><m:r><m:t>v = </m:t></m:r><m:f><m:num><m:r><m:t>1'
            '</m:t></m:r></m:num><m:den><m:r><m:t>2</m:t></m:r></m:den></m:f></m:oMath>')
    book = _docx(tmp_path, f"<w:p>{_run('Let ')}{part}{_run(' here.')}</w:p>")
    assert book.full_text == "Let v = 1/2 here."
