"""What a listener gets to hear from PDF, EPUB and Word files.

Every test builds its own small book. Nothing written may be lost, nothing
may be read twice, and what only serves the eye is left out.
"""

import re
import zipfile

import fitz
import pytest

from src.docx_parser import parse_docx
from src.epub_parser import ProtectedEPUBError, parse_epub
from src.pdf_parser import _heading_positions, _looks_like_heading, parse_pdf
from src.tts_normalizer import fix_hyphenation

WORDS = ("the mill stood by the river and nobody had used it for years while "
         "the water went on turning the old wheel day after day ").split()


def _prose(start: int, count: int) -> str:
    return " ".join(WORDS[(start + i) % len(WORDS)] for i in range(count))


# --- PDF ----------------------------------------------------------------------


def _pdf(tmp_path, pages):
    """*pages*: for each page, a list of (y, text, size, font)."""
    doc = fitz.open()
    for items in pages:
        page = doc.new_page()
        for y, text, size, font in items:
            left = page.insert_textbox(
                fitz.Rect(72, y, 500, 800), text, fontsize=size, fontname=font)
            assert left >= 0
    path = tmp_path / "book.pdf"
    doc.save(path)
    doc.close()
    return parse_pdf(path)


def _body(text, y=120):
    return (y, text, 11, "helv")


def _book_pages(header=None, footer=None, count=6):
    pages = []
    for n in range(1, count + 1):
        items = [_body(f"{_prose(n * 7, 90)} page{n}mark {_prose(n * 7 + 90, 40)}")]
        if header:
            items.append((40, header(n), 9, "helv"))
        if footer:
            items.append((780, footer(n), 9, "helv"))
        pages.append(items)
    return pages


@pytest.mark.parametrize("header", ["The Grey Mill", "THE GREY MILL", "Chapter 3"])
@pytest.mark.parametrize("footer", [
    lambda n: str(n + 11), lambda n: f"Page {n} of 300", lambda n: f"- {n} -",
    lambda n: "i" * n if n < 4 else ["iv", "v", "vi"][n - 4],
])
def test_headers_and_page_numbers_are_not_read(tmp_path, header, footer):
    book = _pdf(tmp_path, _book_pages(lambda n: header, footer))
    text = book.full_text
    assert header not in text
    assert not re.search(r"\b(?:\d+|[ivx]+|Page)\b", text)
    assert len(book.chapters) == 1
    for n in range(1, 7):
        assert f"page{n}mark" in text
    # Each page ends in the middle of a sentence.
    assert "\n\n" not in text


def test_a_chapter_heading_repeated_as_a_header_is_read_once(tmp_path):
    pages = _book_pages(lambda n: "Chapter 3")
    pages[0] = [(40, "Chapter 3", 18, "hebo"), _body(_prose(0, 90))]
    book = _pdf(tmp_path, pages)
    assert [c.title for c in book.chapters] == ["Chapter 3"]
    assert book.full_text.count("Chapter 3") == 1


def test_a_year_at_the_page_edge_stays(tmp_path):
    pages = _book_pages(count=4)
    pages[1].append((780, "1939", 11, "helv"))
    assert "1939" in _pdf(tmp_path, pages).full_text


def test_one_chapter_per_page_is_not_a_header(tmp_path):
    book = _pdf(tmp_path, [
        [(60, f"Chapter {n}", 16, "hebo"), _body(_prose(n, 40) + ".")]
        for n in range(1, 5)])
    assert [c.title for c in book.chapters] == [f"Chapter {n}" for n in range(1, 5)]
    assert book.chapters[2].content.startswith("Chapter 3\n\n")


def test_a_title_in_normal_letters_is_its_own_paragraph(tmp_path):
    book = _pdf(tmp_path, [[
        (60, "The Beginning", 16, "hebo"), _body(_prose(0, 40).capitalize() + ".")]])
    assert book.full_text.startswith("The Beginning\n\nThe mill stood")


def test_wrapped_lines_are_not_paragraphs(tmp_path):
    text = " ".join(f"Then Anna met Peter {i} times in Helsinki" for i in range(30))
    assert "\n\n" not in _pdf(tmp_path, [[_body(text)]]).full_text


def test_contents_lines_are_left_out(tmp_path):
    book = _pdf(tmp_path, [
        [_body("Contents\nThe Mill ............ 3\nThe Storm ............ 9")],
        [(60, "Chapter 1", 16, "hebo"), _body(_prose(0, 40) + ".")]])
    assert "Storm" not in book.full_text and "Chapter 1" in book.full_text


def test_a_footnote_waits_for_the_sentence_to_end(tmp_path):
    pages = _book_pages(count=2)
    pages[0].append((740, "3 See the letters of the miller.", 8, "helv"))
    pages[1] = [_body(_prose(0, 60) + " and it was over.\nThen a new day began.")]
    text = _pdf(tmp_path, pages).full_text
    assert text.count("See the letters of the miller.") == 1
    assert text.index("it was over.") < text.index("See the letters")


def test_a_note_number_does_not_change_the_year(tmp_path):
    doc = fitz.open()
    page = doc.new_page()
    page.insert_htmlbox(
        fitz.Rect(72, 72, 500, 300),
        "<p>It was built in 1850<sup>2</sup> and covers 30 m<sup>2</sup> of land.</p>")
    doc.save(tmp_path / "note.pdf")
    text = parse_pdf(tmp_path / "note.pdf").full_text
    assert "built in 1850 and" in text
    assert "30 m² of" in text or "30 m2 of" in text


@pytest.mark.parametrize("line", [
    "5. maaliskuuta 2021.", "4. luokalle.", "12. toukokuuta 1998",
    "1. Close the main valve.", "chapter 3 of this manual, otherwise the tank",
    "Luku 3 kertoo myllystä",
])
def test_lines_that_only_look_like_headings(line):
    assert not _looks_like_heading(line)


@pytest.mark.parametrize("line", [
    "Luku 3", "Chapter 3: The Mill", "CHAPTER 3", "Osa 2 Alku", "IV. Paluu",
    "3. Johdanto",
])
def test_real_headings(line):
    assert _looks_like_heading(line)


def test_numbered_steps_are_a_list_and_a_wrapped_line_is_prose():
    steps = ["1. Close the valve", "", "2. Fill the tank", "", "3. Open the screw"]
    assert _heading_positions(steps) == set()
    assert _heading_positions(["As it was said in", "Chapter 3"]) == set()
    assert _heading_positions(["It ended.", "Chapter 3", "It began."]) == {1}


def test_steps_and_capitals_stay_in_the_text(tmp_path):
    text = "1. Close the valve\n2. Fill the tank\n3. Open the screw\nKEEP OUT\nThat is all."
    book = _pdf(tmp_path, [[_body(text)]])
    for piece in ("Close the valve", "Fill the tank", "Open the screw", "KEEP OUT"):
        assert book.full_text.count(piece) == 1


# --- divided words --------------------------------------------------------------


@pytest.mark.parametrize("raw, fixed", [
    ("käsit-\ntely", "käsittely"),
    ("käsit\u2010\ntely", "käsittely"),
    ("proté-\ngé", "protégé"),
    ("suomen-\nja ruotsinkielinen", "suomen- ja ruotsinkielinen"),
    ("pre-\nand post-war", "pre- and post-war"),
    ("aamu-\njakelu", "aamujakelu"),
    ("1200-\nluvulla", "1200-luvulla"),
    ("Austro-\nHungarian", "Austro-Hungarian"),
    ("the end -\nor not", "the end -\nor not"),
    ("a list-\n\nnew paragraph", "a list-\n\nnew paragraph"),
])
def test_words_divided_at_a_line_end(raw, fixed):
    assert fix_hyphenation(raw) == fixed


# --- EPUB -----------------------------------------------------------------------


def _epub(tmp_path, pages, *, encoding="utf-8", manifest="", spine=True,
          extra=None, head=""):
    """*pages*: {file name: body}. Written by hand, so odd files are possible."""
    path = tmp_path / "book.epub"
    items = "".join(
        f'<item id="p{i}" href="{name}" media-type="application/xhtml+xml"/>'
        for i, name in enumerate(pages))
    refs = "".join(f'<itemref idref="p{i}"/>' for i in range(len(pages)))
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("mimetype", "application/epub+zip")
        zf.writestr("META-INF/container.xml",
                    '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
                    '<rootfiles><rootfile full-path="OEBPS/c.opf" media-type='
                    '"application/oebps-package+xml"/></rootfiles></container>')
        zf.writestr("OEBPS/c.opf",
                    '<package xmlns="http://www.idpf.org/2007/opf" version="3.0">'
                    '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
                    '<dc:title>The Mill</dc:title></metadata>'
                    f'<manifest>{items}{manifest}</manifest>'
                    f'<spine>{refs}</spine></package>')
        for name, body in pages.items():
            page = (f'<?xml version="1.0" encoding="{encoding}"?>'
                    '<html xmlns="http://www.w3.org/1999/xhtml" '
                    'xmlns:epub="http://www.idpf.org/2007/ops">'
                    f'<head>{head}</head><body>{body}</body></html>')
            zf.writestr(f"OEBPS/{name}", page.encode(encoding))
        for name, data in (extra or {}).items():
            zf.writestr(name, data)
    return parse_epub(path)


LONG = "This paragraph is long enough to be a chapter of its own, easily. "


@pytest.mark.parametrize("body, wanted", [
    ("<h1>One</h1><div>First.</div><div>Second.</div>", "One|First.|Second."),
    ("<h1>One</h1>First.<br/>Second.<p>Third.</p>", "One|First. Second.|Third."),
    ("<blockquote><p>Dear all.</p><p>Bye.</p></blockquote>", "Dear all.|Bye."),
    ("<ul><li>clothes<ul><li>coat</li></ul></li></ul>", "clothes|coat"),
    ("<table><tr><td>1969</td><td>350</td></tr></table>", "1969|350"),
    ("<dl><dt>Mill</dt><dd>A house.</dd></dl>", "Mill|A house."),
    ("<p><span>T</span>he <i>old</i>, mill<i>s</i>.</p>", "The old, mills."),
    ("<p>In 1850<sup><a href='#n'>2</a></sup> it</p>", "In 1850 it"),
    ("<p>In 1850<a epub:type='noteref' href='#n'>2</a> it</p>", "In 1850 it"),
    ("<p>In 1850<sup>2</sup> 30 m<sup>2</sup></p>", "In 1850 30 m²"),
    ("<p>past the<span epub:type='pagebreak'>12</span> door</p>", "past the door"),
    ("<p>One.<br/><br/>Two.</p><!-- note --><script>x()</script>", "One.|Two."),
])
def test_epub_text_is_read_once_and_in_full(tmp_path, body, wanted):
    book = _epub(tmp_path, {"a.xhtml": f"<p>{LONG}</p>{body}"})
    assert book.full_text == "\n\n".join([LONG.strip(), *wanted.split("|")])


def test_epub_contents_page_is_not_read(tmp_path):
    nav = ('<html xmlns:epub="http://www.idpf.org/2007/ops"><body><nav epub:type="toc">'
           '<ol><li><a href="a.xhtml">The First Storm</a></li></ol></nav></body></html>')
    book = _epub(
        tmp_path, {"a.xhtml": f"<p>{LONG}</p>"}, extra={"OEBPS/nav.xhtml": nav},
        manifest='<item id="nav" href="nav.xhtml" properties="nav" '
                 'media-type="application/xhtml+xml"/>')
    assert [c.title for c in book.chapters] == ["The First Storm"]
    assert "Storm" not in book.full_text


def test_epub_title_from_the_head(tmp_path):
    book = _epub(tmp_path, {"part7.xhtml": f"<p>{LONG}</p>"},
                 head="<title>Myllärin tytär</title>")
    assert book.chapters[0].title == "Myllärin tytär"


def test_epub_with_missing_files_opens(tmp_path):
    book = _epub(
        tmp_path, {"a.xhtml": f"<p>{LONG}</p>"},
        manifest='<item id="f" href="serif.ttf" media-type="font/ttf"/>'
                 '<item id="n" href="toc.ncx" media-type="application/x-dtbncx+xml"/>'
                 '<item id="x" href="gone.xhtml" media-type="application/xhtml+xml"/>')
    assert book.full_text == LONG.strip()


@pytest.mark.parametrize("encoding", ["iso-8859-1", "windows-1252", "utf-16", "utf-8"])
def test_epub_encodings(tmp_path, encoding):
    book = _epub(tmp_path, {"a.xhtml": f"<p>{LONG} Äiti kyntää pöydän.</p>"},
                 encoding=encoding)
    assert "Äiti kyntää pöydän." in book.full_text


def test_epub_short_pages_are_all_read(tmp_path):
    book = _epub(tmp_path, {f"{i}.xhtml": f"<p>Page {i}.</p>" for i in range(4)})
    assert book.full_text == "\n\n".join(f"Page {i}." for i in range(4))


def _encryption(name):
    return {"META-INF/encryption.xml":
            '<encryption xmlns="urn:oasis:names:tc:opendocument:xmlns:container" '
            'xmlns:enc="http://www.w3.org/2001/04/xmlenc#"><enc:EncryptedData>'
            f'<enc:CipherData><enc:CipherReference URI="{name}"/></enc:CipherData>'
            '</enc:EncryptedData></encryption>'}


def test_protected_epub_is_refused_and_encrypted_fonts_are_fine(tmp_path):
    page = {"a.xhtml": f"<p>{LONG}</p>"}
    with pytest.raises(ProtectedEPUBError, match="copy-protected"):
        _epub(tmp_path, page, extra=_encryption("OEBPS/a.xhtml"))
    assert _epub(tmp_path, page, extra=_encryption("OEBPS/f.otf")).total_chars


# --- Word -----------------------------------------------------------------------

_W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_MC = "http://schemas.openxmlformats.org/markup-compatibility/2006"


def _docx(tmp_path, body, styles=""):
    path = tmp_path / "book.docx"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("word/document.xml",
                    f'<w:document xmlns:w="{_W}" xmlns:mc="{_MC}">'
                    f'<w:body>{body}</w:body></w:document>')
        if styles:
            zf.writestr("word/styles.xml",
                        f'<w:styles xmlns:w="{_W}">{styles}</w:styles>')
    return parse_docx(path)


def _p(text, style=""):
    mark = f'<w:pPr><w:pStyle w:val="{style}"/></w:pPr>' if style else ""
    return f"<w:p>{mark}<w:r><w:t>{text}</w:t></w:r></w:p>"


def test_docx_headings_are_heard_in_any_language_of_word(tmp_path):
    styles = ('<w:style w:styleId="Otsikko1"><w:name w:val="heading 1"/></w:style>'
              '<w:style w:styleId="Oma"><w:name w:val="Oma"/>'
              '<w:basedOn w:val="Otsikko1"/></w:style>')
    book = _docx(tmp_path, _p("Lapsuus", "Otsikko1") + _p("Alku.")
                 + _p("Nuoruus", "Oma") + _p("Jatko."), styles)
    assert [c.title for c in book.chapters] == ["Lapsuus", "Nuoruus"]
    assert book.full_text == "Lapsuus\n\nAlku.\n\nNuoruus\n\nJatko."


def test_docx_part_title_stays_with_its_first_chapter(tmp_path):
    book = _docx(tmp_path, _p("Part One", "Heading1") + _p("The Mill", "Heading2")
                 + _p("It stood there.") + _p("The End", "Heading1"))
    assert [c.title for c in book.chapters] == ["The Mill", "The End"]
    assert book.chapters[0].content == "Part One\n\nThe Mill\n\nIt stood there."


def test_docx_text_box_and_moved_text_are_read_once(tmp_path):
    box = f"<w:txbxContent>{_p('Pull quote.')}</w:txbxContent>"
    body = (f"<w:p><w:r><mc:AlternateContent><mc:Choice>{box}</mc:Choice>"
            f"<mc:Fallback>{box}</mc:Fallback></mc:AlternateContent>"
            "<w:t>The mill.</w:t></w:r></w:p>"
            "<w:p><w:moveFrom><w:r><w:t>Moved.</w:t></w:r></w:moveFrom></w:p>"
            "<w:p><w:moveTo><w:r><w:t>Moved.</w:t></w:r></w:moveTo></w:p>")
    assert _docx(tmp_path, body).full_text == "The mill.\n\nPull quote.\n\nMoved."


def test_docx_numbers_on_their_own_line_are_read(tmp_path):
    book = _docx(tmp_path, _p("Soita numeroon") + _p("0401234567") + _p("tänään."))
    assert "0401234567" in book.full_text
