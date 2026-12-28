"""PDF parsing module for AudiobookMaker.

Extracts text from PDF files, cleans it up, and detects chapters/sections.
Uses PyMuPDF (fitz) for reliable text extraction. Falls back to OCR via
ocrmypdf + Tesseract for image-only pages when those tools are available
(see src/ocr_path.py).
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

import fitz  # PyMuPDF

from src.tts_chunking import HEADING_MAX_CHARS as _MAX_HEADING_LEN
from src.tts_normalizer import fix_hyphenation

logger = logging.getLogger(__name__)


class EmptyPDFError(ValueError):
    """Raised when a PDF contains no extractable text (e.g. scanned pages)."""
    pass


@dataclass
class BookMetadata:
    """Metadata extracted from a PDF file."""

    title: str = ""
    author: str = ""
    subject: str = ""
    num_pages: int = 0
    file_path: str = ""


@dataclass
class Chapter:
    """A chapter or section extracted from a PDF."""

    title: str
    content: str
    page_start: int
    page_end: int
    index: int  # zero-based chapter index

    def __len__(self) -> int:
        return len(self.content)


@dataclass
class ParsedBook:
    """Full parsed representation of a PDF book."""

    metadata: BookMetadata
    chapters: list[Chapter] = field(default_factory=list)
    # Pages that show something but gave no text: scans OCR could not read.
    unread_pages: list[int] = field(default_factory=list)

    @property
    def full_text(self) -> str:
        """Return entire book text as one string."""
        return "\n\n".join(ch.content for ch in self.chapters)

    @property
    def total_chars(self) -> int:
        return sum(len(ch.content) for ch in self.chapters)


# ---------------------------------------------------------------------------
# Text cleaning helpers
# ---------------------------------------------------------------------------

# Excessive whitespace
_MULTI_BLANK_RE = re.compile(r"\n{3,}")

# Matches a single newline that is NOT part of a paragraph break (double newline).
# Used to flatten PDF line wraps inside a paragraph into spaces so edge-tts
# doesn't insert a pause on every line break.
_SINGLE_NEWLINE_RE = re.compile(r"(?<!\n)\n(?!\n)")

# Invisible zero-width / formatting characters that carry no spoken content
# but routinely sneak out of PDFs/EPUBs/DOCX: zero-width space, ZW non-joiner,
# ZW joiner, word joiner, and the BOM / ZW no-break space. Left in, they split
# a word for the chunker (a ZWSP between letters) or get read as nothing. Soft
# hyphen (U+00AD) is deliberately NOT here — fix_hyphenation owns it, since
# stripping it needs the line-join semantics. Written with \u escapes so the
# source stays readable (these glyphs are invisible). Dropped outright.
_ZERO_WIDTH_RE = re.compile("[​‌‍⁠﻿]")

# Every Unicode space separator (category Zs) EXCEPT the ASCII space: NBSP
# (U+00A0), Ogham space, the en/em/thin/hair/figure family (U+2000-U+200A),
# narrow NBSP, medium-math space, and the ideographic space. Real documents are
# full of these (NBSP especially); the downstream passes only collapse literal
# ASCII spaces, so without this they would survive into the audio text.
_UNICODE_SPACE_RE = re.compile(
    "[   -   　]"
)


def _normalize_unicode_whitespace(text: str) -> str:
    """Fold exotic whitespace to plain ASCII so the rest of the pipeline (and
    the TTS engine) only ever see regular spaces and newlines.

    Runs first in :func:`clean_text` so the hyphenation and whitespace
    passes — which assume plain spaces/newlines — behave. A small
    set of regex passes (not a per-char ``unicodedata`` loop) keeps it cheap
    on book-length text.
    """
    text = _ZERO_WIDTH_RE.sub("", text)
    text = text.replace("\t", " ")
    # Unicode line (U+2028) and paragraph (U+2029) separators become real
    # newlines so the paragraph-break logic downstream applies to them too.
    text = text.replace(" ", "\n").replace(" ", "\n\n")
    text = _UNICODE_SPACE_RE.sub(" ", text)
    return text


def _normalize_whitespace(text: str) -> str:
    # Strip trailing spaces on each line first, so that collapsed single newlines
    # don't leave "word \nnext" -> "word  next" (double space).
    lines = [line.rstrip() for line in text.splitlines()]
    text = "\n".join(lines)
    # Collapse 3+ consecutive newlines down to a paragraph break.
    text = _MULTI_BLANK_RE.sub("\n\n", text)
    # Preserve paragraph breaks (double newlines) while flattening in-paragraph
    # line wraps to a single space.  Without this, edge-tts pauses at every
    # line break inside a sentence because the PDF's line-wrapping leaks into
    # the extracted text.
    text = _SINGLE_NEWLINE_RE.sub(" ", text)
    # Collapse any accidental double-spaces introduced by the substitution.
    text = re.sub(r" {2,}", " ", text)
    return text.strip()


def clean_text(raw: str) -> str:
    """Apply all cleaning steps to raw extracted text."""
    # Fold exotic whitespace / drop zero-width chars FIRST so the hyphenation
    # and whitespace passes (which assume plain spaces/newlines) see
    # normalised input — and so none of it reaches the TTS engine.
    text = _normalize_unicode_whitespace(raw)
    text = fix_hyphenation(text)
    text = _normalize_whitespace(text)
    return text


# ---------------------------------------------------------------------------
# Chapter detection
# ---------------------------------------------------------------------------

# "Luku 3", "Chapter 3: The Mill", "Osa 2 Alku". What follows the number must
# look like a title, or the line is the middle of a sentence ("chapter 3 of
# this manual").
_CHAPTER_WORD_RE = re.compile(
    r"^(?:luku|chapter|osa|part|kapitel)\s+\d+\s*(?:$|[.:)–—-]|(?-i:[^\W\d_a-zäöå]))",
    re.IGNORECASE,
)
# "3. Something", "3) Something", "IV. Something". Three digits at most, which
# rules out years. A lowercase word makes it a date or an ordinal instead.
_NUMBERED_RE = re.compile(r"^(?:(\d{1,3})|[IVXLC]+)[.)]\s+(?![a-zäöå])\w")

# Fallback: lines in ALL CAPS that are short (likely a heading)
_ALL_CAPS_RE = re.compile(r"^[A-ZÄÖÅ\s]{4,50}$")

# Upper bound on heading length. Real chapter titles are short; anything longer
# is almost certainly a line of prose that happens to start like a heading.
#
# Single-sourced with the chunker's heading detector (imported at the top of
# this module). The two used to declare 80 independently, which is a silent
# drift waiting to happen: they answer related questions about the same
# documents and would have diverged the first time either was tuned.


def _looks_like_heading(line: str) -> bool:
    """True when a line opens a new CHAPTER (this parser's question).

    Not the same question as ``tts_chunking.looks_like_heading``, and the two
    must not be conflated:

    * This one decides chapter SPLITTING. A match becomes ``Chapter.title``
      and is also the first paragraph of the chapter's text, so it is heard.
    * The chunker's decides whether to PAUSE around a heading in the text.

    The lines around a line matter too: see :func:`_heading_positions`.
    """
    line = line.strip()
    if not line:
        return False
    # Reject anything that is too long to plausibly be a heading — real titles
    # are short, prose lines are long.
    if len(line) > _MAX_HEADING_LEN:
        return False
    # Reject lines that contain a sentence-ending period followed by more words,
    # e.g. "1500. Nämä jaot on tarkoitettu ..." — that's prose, not a title.
    # A legitimate numbered heading has at most one "." (the one after the number).
    if re.search(r"\w\.\s+\w.*\s+\w", line):
        # More than one word-gap after an internal period -> looks like prose.
        # But allow "3. Johdanto" (single word after the period).
        # Count words after the first period.
        after = line.split(".", 1)[1] if "." in line else ""
        if len(after.strip().split()) > 4:
            return False
    if _CHAPTER_WORD_RE.match(line):
        return line[-1] not in ",;"
    if _NUMBERED_RE.match(line):
        return line[-1] not in ".,;:"  # a numbered sentence or step
    if _ALL_CAPS_RE.match(line) and len(line) >= 4:
        return True
    return False


def name_only_chapter(chapters: list[Chapter], book_title: str) -> list[Chapter]:
    """Give the book's title to the one chapter of a book without headings."""
    if len(chapters) == 1 and not chapters[0].title:
        chapters[0].title = book_title
    return chapters


def _heading_positions(lines: list[str]) -> set[int]:
    """Indices of the lines that open a chapter, judged with their neighbours."""
    found: set[int] = set()
    lists: set[int] = set()
    previous = -1  # the last line that is not blank
    for i, line in enumerate(lines):
        if not line.strip():
            continue
        starts_block = (
            previous < 0 or previous < i - 1 or previous in found
            or _ends_sentence(lines[previous]))
        if starts_block and _looks_like_heading(line):
            found.add(i)
            if previous in found:
                # "1. Open the valve" right above "2. Fill the tank" is a list.
                above = _NUMBERED_RE.match(lines[previous].strip())
                here = _NUMBERED_RE.match(line.strip())
                if (above and here and above[1] and here[1]
                        and int(here[1]) == int(above[1]) + 1):
                    listed = {previous, i}
                    found -= listed
                    lists.update(listed)
            elif previous in lists and _NUMBERED_RE.match(line.strip()):
                found.discard(i)
                lists.add(i)
        previous = i
    return found


def _ends_sentence(line: str) -> bool:
    return line.rstrip().rstrip("\"'»”’)]}").endswith((".", "!", "?", ":", "…"))


def _split_into_chapters(pages_text: list[tuple[int, str]]) -> list[Chapter]:
    """
    Split a list of (page_number, text) tuples into Chapter objects.

    A heading line starts a new chapter, gives it its title and stays in the
    text as a paragraph of its own. Text before the first heading becomes a
    chapter with an empty title. Without headings the book is one chapter.
    """
    pages = [(num, line) for num, text in pages_text for line in text.splitlines()]
    headings = _heading_positions([line for _num, line in pages])

    chapters: list[Chapter] = []
    title = ""
    lines: list[str] = []
    has_body = False
    page_start = pages_text[0][0] if pages_text else 1

    def flush(page_end: int) -> None:
        content = clean_text("\n".join(lines))
        if content:
            chapters.append(Chapter(
                title=title, content=content, page_start=page_start,
                page_end=page_end, index=len(chapters),
            ))

    for i, (page_num, line) in enumerate(pages):
        if i in headings and line.strip() != title:
            if has_body:
                flush(page_num)
                lines, has_body = [], False
            # Otherwise only a heading came before: "PART ONE" stays with the
            # chapter under it.
            if not lines:
                page_start = page_num
            title = line.strip()
            lines += ["", line, ""]
        else:
            lines.append(line)
            has_body = has_body or bool(line.strip())
    if pages_text:
        flush(pages_text[-1][0])
    return chapters


# ---------------------------------------------------------------------------
# Main parser
# ---------------------------------------------------------------------------


def _extract_metadata(doc: fitz.Document, file_path: str) -> BookMetadata:
    """Pull metadata from PDF properties."""
    meta = doc.metadata or {}
    title = meta.get("title", "").strip()
    author = meta.get("author", "").strip()
    subject = meta.get("subject", "").strip()

    # Fallback: use filename as title
    if not title:
        title = Path(file_path).stem.replace("_", " ").replace("-", " ").title()

    return BookMetadata(
        title=title,
        author=author,
        subject=subject,
        num_pages=len(doc),
        file_path=file_path,
    )


# A page drawn from this many vector shapes may be text turned into outlines.
_OUTLINED_TEXT_DRAWINGS = 50


@dataclass
class _Line:
    """One line of a PDF page with what is needed to tell paragraphs apart."""

    text: str
    x0: float
    y0: float
    x1: float
    size: float
    bold: bool
    block: int


# Text options of get_text("text"): ligatures are written out as letters.
_TEXT_FLAGS = fitz.TEXT_PRESERVE_WHITESPACE | fitz.TEXT_MEDIABOX_CLIP
_SUPERSCRIPT, _BOLD = 1, 16  # span flags

_SUPERSCRIPTS = str.maketrans("0123456789", "⁰¹²³⁴⁵⁶⁷⁸⁹")
_BEFORE_NOTE_RE = re.compile(r"(?:[^\W\d_]{3}|[.,;:!?\"'»”’)\]]|(?<!\d)(?:1\d|20)\d\d)\s*$")


def raised_digits(before: str, digits: str) -> str:
    """What to read for small raised *digits*: nothing for a note mark.

    A note mark follows a word, a punctuation mark or a year. Read aloud it
    lands in the middle of the sentence, and "1850" with note 2 became 1852.
    Anything else is a power or a unit, as in "m²".
    """
    if _BEFORE_NOTE_RE.search(before):
        return ""
    return digits.strip().translate(_SUPERSCRIPTS)


def _page_lines(page) -> list[_Line]:
    lines: list[_Line] = []
    for number, block in enumerate(page.get_text("dict", flags=_TEXT_FLAGS)["blocks"]):
        for line in block.get("lines", ()):
            text = ""
            for span in line["spans"]:
                part = span["text"]
                if (span["flags"] & _SUPERSCRIPT and part.strip().isdigit()
                        and text.strip()):
                    part = raised_digits(text, part)
                text += part
            if not text.strip():
                continue
            widest = max(line["spans"], key=lambda span: len(span["text"].strip()))
            x0, y0, x1, _y1 = line["bbox"]
            lines.append(_Line(
                text, x0, y0, x1, widest["size"],
                all(s["flags"] & _BOLD for s in line["spans"] if s["text"].strip()),
                number,
            ))
    return lines


# --- Page headers, footers and page numbers -------------------------------

_MARKED_PAGE_NUMBER_RE = re.compile(
    r"^\s*(?:"
    r"(?:page|sivu|s\.|p\.)\s*\d+(?:\s*(?:of|/|\()\s*\d+\s*\)?)?"  # Page 12 of 300
    r"|[-–—]\s*\d+\s*[-–—]|\[\s*\d+\s*\]|\d+\s*(?:/\s*\d+|\(\s*\d+\s*\))"
    r")\s*$",
    re.IGNORECASE,
)
_ROMAN = {"i": 1, "v": 5, "x": 10, "l": 50, "c": 100}
# A contents line: "The Mill ........ 12".
_CONTENTS_LINE_RE = re.compile(r"(?:\.{4,}|(?:\. ){3,}|…{2,})[\s.]*\d+\s*$")
# A line at a page edge is a header or footer when this many pages have it.
_REPEATS = 3


def _roman(text: str) -> int:
    """Value of a lowercase Roman page number, or 0."""
    values = [_ROMAN.get(c, 0) for c in text]
    if not values or 0 in values:
        return 0
    return sum(-v if v < max(values[i:]) else v for i, v in enumerate(values))


def _edge_keys(text: str, page_num: int) -> list[str]:
    """What must recur on other pages for a line to be a header or a footer.

    The line itself, or the line with a number that grows with the pages.
    """
    text = " ".join(text.split()).casefold()
    if _roman(text):
        text = str(_roman(text))
    keys = [] if text.isdigit() else [text]
    if not _CHAPTER_WORD_RE.match(text):
        for m in re.finditer(r"\d+", text):
            keys.append(f"{text[:m.start()]}<{int(m[0]) - page_num}>{text[m.end():]}")
    return keys


def _drop_page_furniture(pages: list[tuple[int, list[_Line]]]) -> None:
    """Remove running headers, footers and page numbers from *pages*."""
    edges: dict[int, list[_Line]] = {}
    seen: dict[str, list[_Line]] = {}
    for num, lines in pages:
        by_height = sorted(lines, key=lambda line: line.y0)
        edges[num] = by_height[:2] + by_height[2:][-2:]
        for line in edges[num]:
            for key in _edge_keys(line.text, num):
                seen.setdefault(key, []).append(line)
    for num, lines in pages:
        for line in edges[num]:
            text = line.text.strip()
            if _MARKED_PAGE_NUMBER_RE.match(text) or text == str(num):
                lines.remove(line)
                continue
            for key in _edge_keys(line.text, num):
                same = seen[key]
                if len(same) < _REPEATS:
                    continue
                # The chapter's own heading, repeated above its later pages.
                if line is same[0] and line.size > 1.15 * same[-1].size:
                    continue
                lines.remove(line)
                break


# --- Paragraphs ------------------------------------------------------------


def _is_short(line: _Line, page: list[_Line]) -> bool:
    """True when *line* ends well before the right edge of its column."""
    column = [other for other in page if other.x0 < line.x1 and other.x1 > line.x0]
    ends = sorted(other.x1 for other in column)
    edge = ends[-(-3 * (len(ends) - 1) // 4)]
    left = min(other.x0 for other in column)
    return line.x1 < edge - 0.2 * (edge - left)


def _is_new_paragraph(above: _Line, line: _Line, page: list[_Line]) -> bool:
    """True when *line* starts a paragraph. *page* is the page of *above*."""
    if line.text.lstrip()[:1].islower():
        return False  # the sentence goes on
    same_block = above.block == line.block and above in page and line in page
    other_style = (above.bold != line.bold
                   or not 1 / 1.15 < above.size / (line.size or 1) < 1.15)
    if same_block:
        if line.x0 >= above.x1 and abs(line.y0 - above.y0) < above.size / 2:
            return False  # the next cell of a table row
        if _ends_sentence(above.text):
            return line.x0 > above.x0 + above.size / 2  # indented
        return other_style and _is_short(above, page)
    return _ends_sentence(above.text) or other_style or _is_short(above, page)


_NOTE_STARTS = frozenset("0123456789*†‡")


def _body_size(pages: list[tuple[int, list[_Line]]]) -> float:
    """Letter size of most of the book's text."""
    letters: dict[float, int] = {}
    for _num, lines in pages:
        for line in lines:
            size = round(line.size, 1)
            letters[size] = letters.get(size, 0) + len(line.text)
    return max(letters, key=lambda size: letters[size], default=0.0)


def _footnote_lines(lines: list[_Line], body_size: float) -> int:
    """How many lines at the end of a page are footnotes in small print.

    Read where they stand, they cut the sentence that goes on over the page
    turn. They are read after its paragraph instead.
    """
    count = found = 0
    for line in reversed(lines):
        if line.size > 0.93 * body_size:
            break
        count += 1
        if line.text.lstrip()[:1] in _NOTE_STARTS:
            found = count
    return found if found < len(lines) else 0


def _pages_to_text(pages: list[tuple[int, list[_Line]]]) -> list[tuple[int, str]]:
    """Text of each page: a blank line between paragraphs, "\\n" inside one.

    A page whose first line starts a paragraph starts with a blank line, so
    a sentence that goes on over the page turn stays in one piece.
    """
    _drop_page_furniture(pages)
    body_size = _body_size(pages)
    result: list[tuple[int, str]] = []
    above: _Line | None = None
    above_page: list[_Line] = []
    notes: list[str] = []  # footnotes waiting for the paragraph to end
    for num, lines in pages:
        out: list[str] = []
        body_lines = len(lines) - _footnote_lines(lines, body_size)
        for line in lines[:body_lines]:
            if _CONTENTS_LINE_RE.search(line.text):
                continue
            if above is not None and _is_new_paragraph(above, line, above_page):
                out += ["", *notes, ""] if notes else [""]
                notes = []
            out.append(line.text)
            above, above_page = line, lines
        for line in lines[body_lines:]:
            if notes and line.text.lstrip()[:1] in _NOTE_STARTS:
                notes.append("")
            notes.append(line.text)
        result.append((num, "\n".join(out)))
    if notes:
        num, text = result[-1]
        result[-1] = (num, "\n".join([text, "", *notes]))
    return result


def _extract_pages(doc) -> tuple[list[tuple[int, list[_Line]]], list[int]]:
    """Lines of every page, and the numbers of the pages that need OCR.

    A page needs OCR when it has no text but does show an image. A blank page
    does not: nearly every book has some, and OCR takes seconds per page.
    """
    pages: list[tuple[int, list[_Line]]] = []
    scanned: list[int] = []
    for page_num in range(len(doc)):
        page = doc[page_num]
        lines = _page_lines(page)
        if lines:
            pages.append((page_num + 1, lines))
        elif (page.get_images()
              or len(page.get_drawings()) > _OUTLINED_TEXT_DRAWINGS):
            scanned.append(page_num + 1)
    return pages, scanned


def scanned_pages(file_path: str | Path) -> list[int]:
    """Page numbers of a PDF that only OCR can read; [] if it cannot be read."""
    try:
        with fitz.open(str(file_path)) as doc:
            return _extract_pages(doc)[1]
    except Exception:
        return []


def unread_pages_note(pages: list[int]) -> str:
    """Log line that tells which pages are missing from the audiobook."""
    shown = ", ".join(map(str, pages[:20])) + (", ..." if len(pages) > 20 else "")
    return (f"[warn] {len(pages)} page(s) are images without readable text and "
            f"are not in the audiobook: {shown}")


def _sha256_file(path: str) -> str:
    """sha256 hex digest of a file's bytes. Used as a cache key for OCR
    output — identical source PDF means identical OCR'd PDF, so two runs
    over the same input skip re-running Tesseract."""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _ocr_cache_path(
    source_path: str, cache_dir: Path | None, language: str = "",
) -> Path:
    """Resolve where the OCR'd PDF for ``source_path`` should live.

    With ``cache_dir`` given, the file lives there permanently. Without,
    it lands in the OS temp dir — still benefits from per-content
    de-dupe within a session, less aggressive across reboots. The language
    is part of the name: Finnish read as English loses its letters.
    """
    digest = _sha256_file(source_path)
    tag = f"_{language}" if language else ""
    if cache_dir is not None:
        return cache_dir / f"{digest}{tag}.pdf"
    return Path(tempfile.gettempdir()) / (
        f"audiobookmaker_ocr_{digest[:16]}{tag}.pdf")


def _hide_ocr_console_windows() -> None:
    """Keep each Tesseract / Ghostscript start from opening a console window."""
    if sys.platform != "win32":
        return
    import functools
    import subprocess

    import ocrmypdf.subprocess as sp

    flags = subprocess.CREATE_NO_WINDOW
    sp.subprocess_run = functools.partial(subprocess.run, creationflags=flags)
    sp.Popen = functools.partial(subprocess.Popen, creationflags=flags)


def _run_ocr_fallback(
    source_path: str,
    ocr_language: str,
    cache_dir: Path | None,
    pages: list[int] | None = None,
) -> Path | None:
    """Run ocrmypdf in --skip-text mode. Return the OCR'd PDF path, or None
    if OCR is unavailable / failed.

    Cached results are returned without re-running. ``ocr_language`` is the
    Tesseract code (e.g. "fin", "eng"); callers map TTS codes via
    ``ocr_path.tesseract_lang_for``. Only *pages* are read when given.
    """
    from src.ocr_path import is_ocr_available, setup_ocr_path

    if not is_ocr_available():
        logger.info(
            "OCR fallback skipped — ocrmypdf / Tesseract / Ghostscript "
            "not reachable. Install them, or rely on extracted text only."
        )
        return None
    setup_ocr_path()  # the CLI has no start-up step that does this

    output_path = _ocr_cache_path(source_path, cache_dir, ocr_language)
    if output_path.exists():
        logger.info("Using cached OCR'd PDF: %s", output_path)
        return output_path

    # Lazy import — the module-level import of pdf_parser must stay light
    # so callers without ocrmypdf in their env don't crash at import time.
    import ocrmypdf

    if cache_dir is not None:
        cache_dir.mkdir(parents=True, exist_ok=True)

    # Plain PDF output and no optimizing: only the text is used. Threads, as a
    # worker process would start a second copy of the installed app.
    kwargs: dict = {
        "skip_text": True, "output_type": "pdf", "optimize": 0,
        "progress_bar": False, "use_threads": True,
    }
    if ocr_language:
        kwargs["language"] = ocr_language
    if pages:
        kwargs["pages"] = ",".join(map(str, pages))
    # Under its own name until complete, so that a run that was killed never
    # leaves half a file to be reused.
    part_path = output_path.with_name(f"{output_path.stem}.{os.getpid()}.part.pdf")

    try:
        logger.info(
            "Running OCR on %s -> %s (lang=%s)",
            source_path, output_path, ocr_language or "auto",
        )
        _hide_ocr_console_windows()
        ocrmypdf.ocr(source_path, str(part_path), **kwargs)
        os.replace(part_path, output_path)
        return output_path
    except Exception as exc:
        logger.warning("OCR fallback failed: %s", exc)
        try:
            part_path.unlink(missing_ok=True)
        except OSError:
            pass
        return None


def parse_pdf(
    file_path: str | Path,
    *,
    ocr_language: str = "",
    ocr_cache_dir: Path | None = None,
    ocr: bool = True,
) -> ParsedBook:
    """Parse a PDF file into a ParsedBook.

    If any page is an image without text and OCR tooling is available,
    automatically re-run extraction against an ocrmypdf-produced version
    that has a searchable text layer added to those pages. Pages that stay
    unreadable are listed in ``ParsedBook.unread_pages``.

    Args:
        file_path: Path to the PDF file.
        ocr_language: Tesseract language code (e.g. "fin", "eng"). When
            empty, ocrmypdf picks its own default. Callers should pass
            the active TTS language via ``ocr_path.tesseract_lang_for``.
        ocr_cache_dir: When given, OCR'd PDFs are persisted here keyed
            by source-content hash. When None, the OS temp dir is used.
        ocr: False never runs OCR, which can take minutes. For estimates and
            anything on the UI thread.

    Returns:
        ParsedBook with metadata and chapters.

    Raises:
        FileNotFoundError: If the file does not exist.
        ValueError: If the file cannot be opened as a PDF.
        EmptyPDFError: If even after the OCR fallback the document
            contains no extractable text.
    """
    file_path = str(file_path)

    if not Path(file_path).exists():
        raise FileNotFoundError(f"PDF not found: {file_path}")

    try:
        doc = fitz.open(file_path)
    except Exception as exc:
        raise ValueError(f"Cannot open PDF: {file_path}") from exc

    metadata = _extract_metadata(doc, file_path)
    pages, unread = _extract_pages(doc)
    doc.close()

    if ocr and (unread or not pages):
        ocr_pdf = _run_ocr_fallback(
            file_path, ocr_language, ocr_cache_dir, unread)
        if ocr_pdf is not None:
            with fitz.open(str(ocr_pdf)) as ocr_doc:
                pages, unread = _extract_pages(ocr_doc)

    chapters = name_only_chapter(
        _split_into_chapters(_pages_to_text(pages)), metadata.title)

    book = ParsedBook(metadata=metadata, chapters=chapters, unread_pages=unread)
    if book.total_chars == 0:
        raise EmptyPDFError(
            f"PDF contains no extractable text ({metadata.num_pages} pages). "
            "The file may be scanned — try OCR first."
        )
    return book
