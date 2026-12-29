"""PDF parsing module for AudiobookMaker.

Extracts text from PDF files, cleans it up, and detects chapters/sections.
Uses PyMuPDF (fitz) for reliable text extraction. Falls back to OCR via
ocrmypdf + Tesseract for image-only pages when those tools are available
(see src/ocr_path.py).
"""

from __future__ import annotations

import hashlib
import logging
import itertools
import threading
import unicodedata
import os
import re
import shutil
import sys
import tempfile
from collections import Counter
from dataclasses import dataclass, field, replace
from pathlib import Path

import fitz  # PyMuPDF

from src.tts_chunking import HEADING_MAX_CHARS as _MAX_HEADING_LEN
from src.tts_normalizer import fix_hyphenation, fold_unicode_spaces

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
    text = fold_unicode_spaces(unicodedata.normalize("NFC", raw))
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

# 'Chapter 3 "The Mill"', "Luku 3, Mylly", "Chapter 5 1918": the title takes
# the whole line. 'Chapter 4 "The Bridge" was added later' is a sentence.
_CHAPTER_TITLE_RE = re.compile(
    r"^(?:luku|chapter|osa|part|kapitel)\s+\d+"
    r"(?:\s*[|•]\s*\S.*"
    r"|,?\s*[\"'“”„»«(][^\"“”„»«()]*[\"'“”’»«)]"
    r"|,?\s+\d{4}"
    r"|,\s+(?-i:[^\W\d_a-zäöå])[^,.;]*)$", re.IGNORECASE)
# "1. luku", "2. osa: Myrsky". Finnish writes these in lowercase.
_ORDINAL_CHAPTER_RE = re.compile(
    r"^\d{1,3}\.\s+(?:luku|osa|kappale|näytös|kirje|päivä)"
    r"(?:$|\s*[:–—-]|\s+(?-i:[A-ZÅÄÖ]))", re.IGNORECASE)
_UNITS = "one|two|three|four|five|six|seven|eight|nine"
_NUMBER_WORD = (
    r"(?:\d{1,3}|[IVXLC]+"
    rf"|(?:twenty|thirty|forty|fifty)(?:[ -](?:{_UNITS}))?|{_UNITS}"
    r"|ten|eleven|twelve|(?:thir|four|fif|six|seven|eigh|nine)teen"
    r"|(?:yksi|kaksi|kolme|neljä|viisi|kuusi|seitsemän|kahdeksan|yhdeksän)(?:toista)?"
    r"|kymmenen)")
_NUMBER_LINE_RE = re.compile(rf"^\s*{_NUMBER_WORD}[.:]?\s*$", re.IGNORECASE)
_CHAPTER_LABEL_RE = re.compile(
    r"^\s*(?:luku|chapter|osa|part|kapitel)\s*$", re.IGNORECASE)
# "Chapter One", "Luku IV", with nothing after it.
_WORD_CHAPTER_RE = re.compile(
    rf"^(?:luku|chapter|osa|part|kapitel)\s+{_NUMBER_WORD}[.:]?$", re.IGNORECASE)

# Fallback: lines in ALL CAPS that are short (likely a heading)
_ALL_CAPS_RE = re.compile(r"^[A-ZÄÖÅ\s]{4,50}$")

# Upper bound on heading length. Real chapter titles are short; anything longer
# is almost certainly a line of prose that happens to start like a heading.
#
# Single-sourced with the chunker's heading detector (imported at the top of
# this module). The two used to declare 80 independently, which is a silent
# drift waiting to happen: they answer related questions about the same
# documents and would have diverged the first time either was tuned.


def _names_a_chapter(line: str) -> bool:
    return any(pattern.match(line) for pattern in (
        _CHAPTER_WORD_RE, _CHAPTER_TITLE_RE, _WORD_CHAPTER_RE, _ORDINAL_CHAPTER_RE))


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
    if _CHAPTER_TITLE_RE.match(line) or _WORD_CHAPTER_RE.match(line):
        return True
    if _CHAPTER_WORD_RE.match(line) or _ORDINAL_CHAPTER_RE.match(line):
        return line[-1] not in ",;"
    if _NUMBERED_RE.match(line):
        if re.match(r"\w+\)", line) and len(line.split()) > 5:
            return False  # a step, not a title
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

    def wraps_as_title(i: int) -> bool:
        """A short block that does not end in a stop: a title on two lines."""
        end = i
        while end + 1 < len(lines) and lines[end + 1].strip():
            end += 1
        here = _NUMBERED_RE.match(lines[i].strip())
        if here and here[1]:
            # The block above or below has the number before or after it.
            above, below = i - 1, end + 1
            while above >= 0 and not lines[above].strip():
                above -= 1
            while above > 0 and lines[above - 1].strip():
                above -= 1
            while below < len(lines) and not lines[below].strip():
                below += 1
            for j, step in ((above, -1), (below, 1)):
                other = (_NUMBERED_RE.match(lines[j].strip())
                         if 0 <= j < len(lines) else None)
                if other and other[1] and int(other[1]) == int(here[1]) + step:
                    return False
        return end - i <= 2 and lines[end].rstrip()[-1].isalnum()

    previous = -1  # the last line that is not blank
    for i, line in enumerate(lines):
        if not line.strip():
            continue
        starts_block = (
            previous < 0 or previous < i - 1 or previous in found
            or _ends_sentence(lines[previous]))
        follows = lines[i + 1].lstrip()[:1] if i + 1 < len(lines) else ""
        if (starts_block and _looks_like_heading(line)
                # The sentence goes on: a list item, or first words in capitals.
                and not (follows.islower()
                         and not (_names_a_chapter(line.strip())
                                  # "Chapter 3, Section 7 of the Act lays"
                                  and not re.match(r"\w+\s+\d+,\s+[^\W\d_]",
                                                   line.strip()))
                         and not wraps_as_title(i))):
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


def _join_labels(pages: list[tuple[int, str]]) -> list[tuple[int, str]]:
    """Put "CHAPTER" and the "3" on the line under it on one line. Alone the
    label has the same text in every chapter and looks like a page header."""
    joined: list[tuple[int, str]] = []
    i = 0
    while i < len(pages):
        num, line = pages[i]
        i += 1
        if _CHAPTER_LABEL_RE.match(line):
            below = i
            while below < min(i + 2, len(pages) - 1) and not pages[below][1].strip():
                below += 1
            if below < len(pages) and _NUMBER_LINE_RE.match(pages[below][1]):
                line = f"{line.strip()} {pages[below][1].strip()}"
                i = below + 1
        joined.append((num, line))
    return joined


def _split_into_chapters(pages_text: list[tuple[int, str]]) -> list[Chapter]:
    """
    Split a list of (page_number, text) tuples into Chapter objects.

    A heading line starts a new chapter, gives it its title and stays in the
    text as a paragraph of its own. Text before the first heading becomes a
    chapter with an empty title. Without headings the book is one chapter.
    """
    pages = _join_labels(
        [(num, line) for num, text in pages_text for line in text.splitlines()])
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
    bottom: float = 0.0  # from the lower edge of the page to the top of the line
    turn: tuple[int, int] = (1, 0)  # writing direction; (0, 0) is diagonal


# Text options of get_text("text"): ligatures are written out as letters.
_TEXT_FLAGS = fitz.TEXT_PRESERVE_WHITESPACE | fitz.TEXT_MEDIABOX_CLIP
_SUPERSCRIPT, _BOLD = 1, 16  # span flags

_SUPERSCRIPTS = str.maketrans("0123456789-\u2212\u2013", "⁰¹²³⁴⁵⁶⁷⁸⁹⁻⁻⁻")
# A word, a stop, a year, "Smith's", "EU:n", "World War I" or "Vitamin C".
_BEFORE_NOTE_RE = re.compile(
    r"(?:[^\W\d_]{3}|[.,;:!?\"'»”’)\]]|(?<!\d)(?:1\d|20)\d\d"
    r"|['’]s|[A-ZÅÄÖ]{2,}:[^\W\d_]{1,4}|\b[A-ZÅÄÖ][^\W\d_]+\s[IVX]{2,5}"
    # One letter may be a quantity: "Then X² grows", "Heterogeneity I² was low".
    r"|\b(?:War|Chapter|Part|Act|Scene|Book|Volume|Vol\.|Section|Phase|Group|Type"
    r"|Luku|Osa|Kirja|Henry|Elizabeth|Charles|Louis|George|James|William|Richard"
    r"|Edward|Mary|Napoleon|Francis|Philip|Frederick|Peter|Paul|Pius|Alexander"
    r"|Nicholas|Catherine|Elisabet|Kaarle|Kustaa|Adolf|Eerik|Juhana|Aleksanteri"
    r"|Nikolai|Katariina|Pietari|Paavali|Fredrik|Vilhelm|Henrik|Ludvig)\s[IVX]"
    r"|\b(?:[Vv]itami|[Hh]epatit)\w+\s[A-Z])\s*$")
# The chemical elements that are written with a mass number, as in "¹⁴C". Those
# that are words too (He, I, O, Be, Am) follow a verse number far more often.
_ELEMENT_RE = re.compile(
    r"(?:Pb|Sr|Cs|Co|Tc|Ra|Rn|Th|Pu|Li|Ca|Fe|Kr|Xe|[CNHSUKP])"
    r"(?![^\W\d_]|\.\s)")
_BEFORE_MINUTES_RE = re.compile(
    # "from 10¹⁵ to 10²⁰" are powers.
    r"\b(?:(?:klo|kello)\s+\d{1,2}|(?:at|from|to|until)\s+(?!(?:2|10)$)\d{1,2})$",
    re.IGNORECASE)
_BEFORE_POWER_RE = re.compile(r"\b(?:sin|cos|tan|cot|log|sec|yds?)$", re.IGNORECASE)
_NOTE = r"(?:\d{1,3}|[a-z]|[*†‡]+)"
# "3", "1,2", "3-5", "[4]", "a", "*".
NOTE_MARK_RE = re.compile(rf"[\[(]?\s*{_NOTE}(?:\s*[,;–—-]\s*{_NOTE})*\s*[\])]?")
_POWER_RE = re.compile(r"[-\u2212\u2013]?\d+")
_FRACTION_SLASHES = "/\u2044\u2215"


def raised_digits(before: str, raised: str, after: str = "") -> str:
    """What to read for *raised* small print: nothing for a note mark.

    A note mark follows a word, a punctuation mark or a year. Read aloud it
    lands in the middle of the sentence, and "1850" with note 2 became 1852.
    A number with a slash after it is the top of a fraction. Any other number
    is a power or a unit, as in "m²".
    """
    mark = raised.strip()
    if mark.isdigit() and after.lstrip()[:1] and after.lstrip()[0] in _FRACTION_SLASHES:
        return f" {mark}" if before[-1:].isdigit() else mark
    if mark.isdigit():
        if ((not before[-1:].strip() or before[-1:] in "([/-\u2013")
                and _ELEMENT_RE.match(after)):
            return mark
        if (len(mark) == 2 and int(mark) < 60 and int(mark) % 5 == 0
                and _BEFORE_MINUTES_RE.search(before)):
            return f" {mark}"
    power = _POWER_RE.fullmatch(mark)
    if power and _BEFORE_POWER_RE.search(before):
        return mark.translate(_SUPERSCRIPTS)
    if NOTE_MARK_RE.fullmatch(mark) and _BEFORE_NOTE_RE.search(before):
        return ""
    return mark.translate(_SUPERSCRIPTS) if power else raised


def _page_lines(page) -> list[_Line]:
    lines: list[_Line] = []
    joined: dict[tuple[int, int], str] | None = None
    for number, block in enumerate(page.get_text("dict", flags=_TEXT_FLAGS)["blocks"]):
        for line in block.get("lines", ()):
            text = ""
            spans = line["spans"]
            for i, span in enumerate(spans):
                part = span["text"]
                if span["flags"] & _SUPERSCRIPT and part.strip() and text.strip():
                    after = "".join(s["text"] for s in spans[i + 1:i + 3])
                    part = raised_digits(text, part, after)
                text += part
            text = text.replace("\u2044", "/").replace("\u2215", "/")
            if not text.strip():
                continue
            if _is_letter_spaced(text):
                if joined is None:
                    joined = _without_added_spaces(page)
                text = joined.get(_corner(line), text)
            widest = max(line["spans"], key=lambda span: len(span["text"].strip()))
            # As the reader sees the page: a page may be stored on its side.
            x0, y0, x1, _y1 = fitz.Rect(line["bbox"]) * page.rotation_matrix
            lines.append(_Line(
                text, x0, y0, x1, widest["size"],
                all(s["flags"] & _BOLD for s in line["spans"] if s["text"].strip()),
                number, page.rect.height - y0,
                (tuple(round(d) for d in line["dir"])
                 if max(map(abs, line["dir"])) > 0.99 else (0, 0)),
            ))
    return lines


def _is_letter_spaced(text: str) -> bool:
    """True for "C H A P T E R": the printer set the letters far apart."""
    words = text.split()
    letters = "".join(c for c in text if c.isalpha()).upper()
    return (len(words) >= 4 and sum(len(w) == 1 for w in words) >= 0.8 * len(words)
            # A row of digits, or "A B C D" above the columns of a table, is not.
            and len(letters) > 0.6 * len("".join(words))
            and letters not in "ABCDEFGHIJKLMNOPQRSTUVWXYZÅÄÖ")


def _corner(line: dict) -> tuple[int, int]:
    return round(line["bbox"][0]), round(line["bbox"][1])


def _without_added_spaces(page) -> dict[tuple[int, int], str]:
    """Text of each line with only the spaces that are really in the file."""
    blocks = page.get_text(
        "dict", flags=_TEXT_FLAGS | fitz.TEXT_INHIBIT_SPACES)["blocks"]
    return {_corner(line): "".join(span["text"] for span in line["spans"])
            for block in blocks for line in block.get("lines", ())}


def _drop_lines_across(pages: list[tuple[int, list[_Line]]]) -> None:
    """Remove a watermark or a note in the margin from each page.

    That is a few lines in another direction than the text. A whole table
    printed sideways stays. On a page with little text the note in the margin
    can be the longer one, so what recurs does not count as text.
    """
    def key(line: _Line) -> tuple:
        return line.turn, re.sub(r"\d+", "", line.text).strip()

    times = Counter(k for _num, lines in pages for k in {key(ln) for ln in lines})
    for _num, lines in pages:
        letters: Counter[tuple[int, int]] = Counter()
        for own_text in (True, False):
            for line in lines:
                if not own_text or line.turn == (1, 0) or times[key(line)] < 3:
                    letters[line.turn] += len(line.text)
            if letters:
                break
        main = max(letters, key=lambda d: letters[d], default=None)
        if 0 < sum(ln.turn != main for ln in lines) <= 3:
            lines[:] = [ln for ln in lines if ln.turn == main]


def _numbers_beside(lines: list[_Line]) -> list[_Line]:
    """The line numbers in the margin of a page: they count up by one or five
    and stand beside every line, or every fifth."""
    numbers = [ln for ln in lines if ln.text.strip().isdigit()]
    text = [ln for ln in lines if not ln.text.strip().isdigit()]
    if len(numbers) < 3 or not text:
        return []
    left, right = min(ln.x0 for ln in text), max(ln.x1 for ln in text)
    heights = sorted(row[0].y0 for row in _rows(text))
    for side in ([ln for ln in numbers if ln.x1 <= left],
                 [ln for ln in numbers if ln.x0 >= right]):
        side.sort(key=lambda ln: ln.y0)
        side = [ln for ln in side
                if any(abs(ln.y0 - y) < ln.size / 2 for y in heights)]
        values = [int(ln.text) for ln in side]
        steps = Counter(b - a for a, b in zip(values, values[1:]))
        step, times = steps.most_common(1)[0] if steps else (0, 0)
        # The rows of a ranking or an exam start with a capital, prose does not.
        if step == 1 and (sum(ln.text.lstrip()[:1].islower() for ln in text)
                          < 0.4 * len(text)):
            continue
        if step not in (1, 5, 10) or times < max(2, 0.9 * (len(values) - 1)):
            continue
        rows = sum(side[0].y0 - 2 <= y <= side[-1].y0 + 2 for y in heights)
        if 0.8 < (len(side) - 1) * step / max(1, rows - 1) < 1.25 and rows >= 11:
            return side
    return []


def _drop_line_numbers(pages: list[tuple[int, list[_Line]]]) -> None:
    """Remove line numbers in the margin, when most full pages have them. A
    list with its numbers in a column of their own does not go on for that long.
    """
    found = {num: _numbers_beside(lines) for num, lines in pages}
    full = [num for num, lines in pages if len(_rows(lines)) >= 11]
    if not full or sum(bool(found[num]) for num in full) <= len(full) / 2:
        return
    for num, lines in pages:
        lines[:] = [ln for ln in lines if not any(ln is n for n in found[num])]


def _join_initials(lines: list[_Line], words: Counter[str]) -> list[_Line]:
    """Put a large first letter and the word beside it together.

    *words* counts the words of the whole book. They tell "A mill" from
    "After" where the printer left no space.
    """
    joined: list[_Line] = []
    skip = False
    for i, line in enumerate(lines):
        if skip:
            skip = False
            continue
        letter = line.text.strip()
        beside = [
            other for other in lines[i + 1:i + 3]
            if other.x0 > line.x0 + line.size / 4
            and line.y0 - other.size < other.y0 < line.y0 + line.size
            and line.size > 1.5 * other.size
        ]
        if (len(letter) == 1 and letter.isupper() and beside
                and beside[0] is lines[i + 1] and beside[0].text[:1].isalpha()):
            first = beside[0]
            gap = (first.x0 - beside[1].x0 if len(beside) == 2
                   else first.x0 - line.x1 - first.size / 4)
            apart = gap > 0.15 * first.size
            word = re.match(r"[^\W\d_]+", first.text)[0].lower()
            if words[letter.lower() + word]:
                apart = False
            elif words[word] > 1:
                apart = True
            space = " " if letter in "AIO" and apart else ""
            joined.append(replace(
                first, text=letter + space + first.text.lstrip(), bold=first.bold))
            skip = True
        else:
            joined.append(line)
    return joined


# --- Page headers, footers and page numbers -------------------------------

_MARKED_PAGE_NUMBER_RE = re.compile(
    r"^\s*(?:"
    r"(?:page|sivu|s\.|p\.)\s*\d+(?:\s*(?:of|/|\()\s*\d+\s*\)?)?"  # Page 12 of 300
    r"|[-–—]\s*\d+\s*[-–—]|\[\s*\d+\s*\]|\d+\s*(?:/\s*\d+|\(\s*\d+\s*\))"
    r")\s*$",
    re.IGNORECASE,
)
_ROMAN = {"i": 1, "v": 5, "x": 10, "l": 50, "c": 100}
# A contents line: "The Mill ........ 12". Exactly four dots: with "or more", a
# line of 3000 dots took minutes.
_CONTENTS_LINE_RE = re.compile(r"(?:\.{4}|(?:\. ){3}|…{2,})[\s.]*\d+\s*$")
# A line at a page edge is a header or footer when this many pages near each
# other have it. A line in larger letters, or one that is not set apart from
# the text, needs more: "No." starts many pages of a novel.
_REPEATS, _LARGE_REPEATS, _CLOSE_REPEATS = 3, 5, 8
# The refrain of a ballad, or "Good night." under every letter.
_SENTENCE_REPEATS = 11
_NEAR_PAGES = 6


def _roman(text: str) -> int:
    """Value of a lowercase Roman page number, or 0."""
    values = [_ROMAN.get(c, 0) for c in text]
    if not values or 0 in values:
        return 0
    return sum(-v if v < max(values[i:]) else v for i, v in enumerate(values))


_MONTH = (
    r"(?:january|february|march|april|may|june|july|august|september|october|"
    r"november|december|(?:tammi|helmi|maalis|huhti|touko|kesä|heinä|elo|syys|"
    r"loka|marras|joulu)kuuta)")
_DATE_RE = re.compile(
    r"\d{4}-\d\d-\d\d|\d{1,2}\.\d{1,2}(?:\.\d{2,4}|\.|$)|\d{1,2}/\d{1,2}/\d{2,4}"
    rf"|\d{{1,2}}(?:\.|st|nd|rd|th)?\s+{_MONTH}\b|\b{_MONTH}\s+\d{{1,2}}\b",
    re.IGNORECASE)


def _edge_keys(text: str, page_num: int) -> list[str]:
    """What must recur on other pages for a line to be a header or a footer.

    The line itself, or the line with a number that grows with the pages.
    """
    text = " ".join(text.split()).casefold()
    if _roman(text):
        text = str(_roman(text))
    keys = [] if text.isdigit() else [text]
    if not _CHAPTER_WORD_RE.match(text):
        dates = [found.span() for found in _DATE_RE.finditer(text)]
        for m in re.finditer(r"\d+", text):
            if any(start <= m.start() < end for start, end in dates):
                continue  # one letter or diary entry a page
            keys.append(f"{text[:m.start()]}<{int(m[0]) - page_num}>{text[m.end():]}")
    return keys


def _rows(lines: list[_Line]) -> list[list[_Line]]:
    """*lines* from the top down, those at the same height together."""
    rows: list[list[_Line]] = []
    for line in sorted(lines, key=lambda line: line.y0):
        if rows and line.y0 - rows[-1][0].y0 < line.size / 2:
            rows[-1].append(line)
        else:
            rows.append([line])
    return rows


def _edge_lines(
    lines: list[_Line], body_size: float,
) -> tuple[list[_Line], list[_Line]]:
    """The lines at the top and bottom of a page: (set apart, other).

    Set apart means smaller letters than the text, or a gap towards the text
    that is clearly larger than the page's line distance.
    """
    rows = _rows(lines)
    steps = sorted(b[0].y0 - a[0].y0 for a, b in zip(rows, rows[1:]))
    usual = steps[len(steps) // 2] if len(steps) >= 6 else 1.5 * body_size
    apart: list[_Line] = []
    other: list[_Line] = []
    for edge in (rows[:5], rows[::-1][:5]):
        gaps = [abs(b[0].y0 - a[0].y0) for a, b in zip(edge, edge[1:])]
        cut = 0
        if gaps and max(gaps) > 1.6 * usual:
            cut = gaps.index(max(gaps)) + 1
        while cut < len(edge) and all(ln.size < 0.93 * body_size for ln in edge[cut]):
            cut += 1
        for i, row in enumerate(edge):
            if i < cut:
                apart += [ln for ln in row if ln not in apart]
            elif i < 2:
                other += row
            if any(ln.size > 1.15 * body_size for ln in row):
                break  # a title; what follows it belongs to it
    return apart, [ln for ln in other if ln not in apart]


def _drop_page_furniture(pages: list[tuple[int, list[_Line]]]) -> None:
    """Remove running headers, footers and page numbers from *pages*."""
    body_size = _body_size(pages)
    letters = {True: 0, False: 0}
    for _num, lines in pages:
        for line in lines:
            letters[line.bold] += len(line.text)
    bold_text = letters[True] > letters[False]
    edges = {num: _edge_lines(lines, body_size) for num, lines in pages}
    seen: dict[str, list[tuple[int, _Line]]] = {}
    for num, (apart, other) in edges.items():
        for line in apart + other:
            for key in _edge_keys(line.text, num):
                seen.setdefault(key, []).append((num, line))

    def words(line: _Line) -> str:
        return " ".join(line.text.split()).casefold()

    at_edge = {id(ln) for apart, other in edges.values() for ln in apart + other}
    inside = Counter(words(ln) for _num, lines in pages for ln in lines
                     if id(ln) not in at_edge)
    inside_sizes: dict[str, list[float]] = {}
    for _num, lines in pages:
        for ln in lines:
            if id(ln) not in at_edge:
                inside_sizes.setdefault(words(ln), []).append(ln.size)
    titles = {words(ln) for _num, lines in pages for ln in lines
              if ln.size > 1.3 * body_size}
    labels = {id(ln) for _num, lines in pages for a, b in zip(lines, lines[1:])
              for ln in (a, b) if _CHAPTER_LABEL_RE.match(a.text) and _NUMBER_LINE_RE.match(b.text)}

    def is_furniture(line: _Line, num: int, is_apart: bool) -> bool:
        text = " ".join(line.text.split())
        if id(line) in labels or text[-1:] == ",":  # "Dear Father,"
            return False
        if (any(c.isalpha() for c in text)
                and 0 < len(seen.get(words(line), ())) < sum(
                    0.9 < size / line.size < 1.1
                    for size in inside_sizes.get(words(line), ()))
                # The header of a play named after a speaker keeps its place.
                and len({n for n, ln in seen[words(line)]
                         if abs(ln.y0 - line.y0) < 2}) < 5):
            return False  # a refrain or a speaker, mostly inside the pages
        large = line.size > 1.15 * body_size
        if _MARKED_PAGE_NUMBER_RE.match(text) or text == str(num):
            return True
        if is_apart and text.isdigit() and len(text) <= 3 and not large:
            return True
        for key in _edge_keys(text, num):
            if "<" in key and (large or line.bold and not bold_text):
                continue  # "Day 3", "Lesson 3": a title that counts too
            same = seen[key]
            near = {n for n, _line in same if abs(n - num) <= _NEAR_PAGES}
            needed = (_CLOSE_REPEATS if not is_apart
                      else _LARGE_REPEATS if large else _REPEATS)
            in_text_size = line.size >= 0.93 * body_size and "<" not in key
            if (in_text_size and text[-1] in ".,;:!?\"'”’»"
                    and words(line) not in titles
                    # "Annual report, Example Ltd." at the top of the page
                    and not (is_apart and line.y0 < line.bottom
                             and len({n for n, ln in same if n in near
                                      and abs(ln.y0 - line.y0) < 2}) >= _REPEATS)):
                needed = _SENTENCE_REPEATS
            if len(near) < needed:
                continue
            # A signature ends a letter wherever that ends. A header or footer
            # stands at the same height on every page.
            level = {n for n, ln in same
                     if n in near and min(
                         abs(ln.y0 - line.y0),
                         abs(ln.bottom - line.bottom)) < body_size}
            if in_text_size and not large and len(level) < _REPEATS:
                continue
            # The chapter's own heading, repeated above its text and above its
            # later pages.
            sizes = sorted(ln.size for _n, ln in same)
            if any(ln is line and n == same[0][0] for n, ln in same) and (
                    line.size > 1.05 * sizes[len(sizes) // 2]
                    and line.size >= sizes[-1]
                    or line.bold and not any(
                        ln.bold for _n, ln in same if ln is not line)):
                continue
            return True
        return False

    for num, lines in pages:
        apart, other = edges[num]
        drop = [ln for ln in apart if is_furniture(ln, num, True)]
        drop += [ln for ln in other if is_furniture(ln, num, False)]
        lines[:] = [ln for ln in lines if not any(ln is d for d in drop)]


# --- Paragraphs ------------------------------------------------------------


def _is_short(line: _Line, page: list[_Line]) -> bool:
    """True when *line* ends well before the right edge of its column."""
    column = [other for other in page if other.x0 < line.x1 and other.x1 > line.x0]
    ends = sorted(other.x1 for other in column)
    edge = ends[-(-3 * (len(ends) - 1) // 4)]
    left = min(other.x0 for other in column)
    return line.x1 < edge - 0.2 * (edge - left)


# After these the sentence goes on, whatever the next line starts with.
_OPEN_END_RE = re.compile(
    r"(?:\b(?:mr|mrs|ms|dr|prof|st|esim|ks|vrt|nk|ns|ko|ss?|pp?|vol|fig|cf|vs|"
    r"tri|fil|dos|toim|huom)|\b(?-i:[A-ZÅÄÖ]))\.$", re.IGNORECASE)


def _line_distance(page: list[_Line]) -> float:
    steps = sorted(b.y0 - a.y0 for a, b in zip(page, page[1:]) if b.y0 - a.y0 > 1)
    return steps[len(steps) // 2] if len(steps) >= 4 else 0.0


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
    if other_style or _is_short(above, page):
        return True
    if not _ends_sentence(above.text) or _OPEN_END_RE.search(above.text.rstrip()):
        return False
    # With wide line spacing every line is a block of its own.
    if (above in page and line in page
            and 0 < line.y0 - above.y0 <= 1.1 * _line_distance(page)):
        return line.x0 > above.x0 + above.size / 2
    return True


_NOTE_START_RE = re.compile(r"\s*[\[(]?(\d+|[⁰¹²³⁴-⁹]+|[*†‡]+)")
_RAISED_TO_PLAIN = str.maketrans("⁰¹²³⁴⁵⁶⁷⁸⁹", "0123456789")


def _note_number(text: str) -> int:
    """The number of the note that *text* starts; 0 for a star, else -1."""
    mark = _NOTE_START_RE.match(text)
    if mark is None:
        return -1
    digits = mark[1].translate(_RAISED_TO_PLAIN)
    return int(digits) if digits.isdigit() else 0


def _body_size(pages: list[tuple[int, list[_Line]]]) -> float:
    """Letter size of most of the book's text."""
    letters: dict[float, int] = {}
    for _num, lines in pages:
        for line in lines:
            size = round(line.size, 1)
            letters[size] = letters.get(size, 0) + len(line.text)
    return max(letters, key=lambda size: letters[size], default=0.0)


def _split_footnotes(
    lines: list[_Line], body_size: float, goes_on: bool = False,
) -> tuple[list[_Line], list[_Line]]:
    """(text, footnotes) of a page. Footnotes are small print that starts with
    a mark and has text above it, but none below it, in its own column. With
    *goes_on* the first line may also be the rest of the last page's note.

    Read where they stand, they cut the sentence that goes on over the page
    turn or in the next column. They are read after its paragraph instead.
    """
    text: list[_Line] = []
    notes: list[_Line] = []
    for small, group in itertools.groupby(
            lines, key=lambda line: line.size <= 0.93 * body_size):
        run = list(group)
        if small and not _NOTE_START_RE.match(run[0].text):
            # A quotation in small print right above the first note.
            wide = 1.25 * _line_distance(run)
            first = next((i for i in range(1, len(run))
                          if _note_number(run[i].text) >= 0
                          and wide and run[i].y0 - run[i - 1].y0 > wide), 0)
            text += run[:first]
            run = run[first:]
        if small and (_NOTE_START_RE.match(run[0].text)
                      or goes_on and run[0].text.lstrip()[:1].islower()):
            column = [ln for ln in lines if ln.size > 0.93 * body_size
                      and ln.x0 < run[0].x1 and ln.x1 > run[0].x0]
            above = sum(ln.y0 < run[0].y0 for ln in column)
            # In a scan the letter sizes vary, so the last line of the text
            # can look small. Notes stand apart from it.
            gap = run[0].y0 - max(
                (ln.y0 for ln in column if ln.y0 < run[0].y0), default=0)
            if (above >= 3 and above == len(column)
                    # With double line spacing the notes stand closer.
                    and gap > 1.25 * min(_line_distance(column), 1.3 * body_size)):
                notes += run
                continue
        text += run
    return text, notes


_CONTENTS_TITLE_RE = re.compile(
    r"\s*(?:table of contents|contents|sisällys(?:luettelo)?|sisältö|innehåll|inhalt"
    r"|list of (?:figures|tables))\s*$", re.IGNORECASE)


def _contents_lines(pages: list[tuple[int, list[_Line]]]) -> set[int]:
    """Ids of the lines of a table of contents.

    A price list has the same dots. A contents page is headed so, or it is
    mostly such lines, with numbers that hardly ever fall; or it goes on from
    the numbers of the page before.
    """
    found: set[int] = set()
    last = 0  # the last number on a contents page right before
    for _num, lines in pages:
        hits = [ln for ln in lines if _CONTENTS_LINE_RE.search(ln.text)]
        numbers = [int(re.search(r"(\d+)\s*$", ln.text)[1]) for ln in hits]
        falls = sum(b < a for a, b in zip(numbers, numbers[1:]))
        mostly = len(hits) >= 2 and 2 * len(hits) >= len(lines)
        goes_on = bool(last and numbers and numbers[0] >= last)
        if hits and (
                any(_CONTENTS_TITLE_RE.match(ln.text) for ln in lines)
                or (mostly or goes_on) and falls <= len(hits) // 4):
            found.update(id(ln) for ln in hits)
            last = numbers[-1]
        else:
            last = 0
    return found


def _pages_to_text(pages: list[tuple[int, list[_Line]]]) -> list[tuple[int, str]]:
    """Text of each page: a blank line between paragraphs, "\\n" inside one.

    A page whose first line starts a paragraph starts with a blank line, so
    a sentence that goes on over the page turn stays in one piece.
    """
    _drop_page_furniture(pages)
    body_size = _body_size(pages)
    in_contents = _contents_lines(pages)
    last_note = -1
    result: list[tuple[int, str]] = []
    above: _Line | None = None
    above_page: list[_Line] = []
    notes: list[str] = []  # footnotes waiting for the paragraph to end
    for num, lines in pages:
        out: list[str] = []
        text_lines, note_lines = _split_footnotes(lines, body_size, bool(notes))
        for line in text_lines:
            if id(line) in in_contents:
                continue
            if (notes and line.size <= 0.93 * body_size and not (
                    above.size <= 0.93 * body_size and line.text[:1].islower())):
                # More small print, perhaps the same list of notes going on.
                out += ["", *notes, ""]
                notes = []
                above = None
            if above is not None and _is_new_paragraph(above, line, above_page):
                out += ["", *notes, ""] if notes else [""]
                notes = []
            out.append(line.text)
            above, above_page = line, lines
        left = min((ln.x0 for ln in note_lines), default=0.0)
        for i, line in enumerate(note_lines):
            # The year of a source at the start of a line is no new note.
            number = _note_number(line.text)
            # In a scan some of the marks are misread.
            starts = ((number in (0, 1) or 0 < number - last_note <= 3)
                      and line.x0 < left + 2 * line.size) or i == 0 and number > 0
            if starts:
                last_note = number
                if notes:
                    notes.append("")
            # The invisible mark keeps "1) See ..." from being taken for a
            # chapter heading. clean_text removes it.
            notes.append("\u2060" + line.text)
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
        lines = _page_lines(doc[page_num])
        if lines:
            pages.append((page_num + 1, lines))
    _drop_lines_across(pages)
    _drop_line_numbers(pages)
    by_number = dict(pages)
    for page_num in range(len(doc)):
        page = doc[page_num]
        lines = by_number.get(page_num + 1)
        if lines:
            if (len(lines) <= 2 and _shows_a_scan(page)
                    and not _was_read_before(page)):
                scanned.append(page_num + 1)
        elif (page.get_images()
              or len(page.get_drawings()) > _OUTLINED_TEXT_DRAWINGS):
            scanned.append(page_num + 1)
    _restore_hyphens(pages)
    words = Counter(
        word for _num, lines in pages for line in lines
        for word in re.findall(r"[^\W\d_]+", line.text.lower()))
    return [(num, _join_initials(lines, words)) for num, lines in pages], scanned


def _own_text_pages(
    pages: list[tuple[int, list[_Line]]], scanned: list[int],
) -> set[int]:
    """The *scanned* pages whose few words are text, as in a picture book.

    A stamp on a scan has the same words, digits aside, on another page.
    """
    words = {num: " ".join(re.sub(r"[\d\s]+", " ", " ".join(
        ln.text for ln in lines)).split()).casefold()
        for num, lines in pages if num in scanned}
    times = Counter(words.values())
    return {num for num, text in words.items() if text and times[text] == 1}


def _best_of(
    own: list[tuple[int, list[_Line]]], read: list[tuple[int, list[_Line]]],
    own_text: set[int],
) -> list[tuple[int, list[_Line]]]:
    """*read* by OCR, but the page's *own* lines where they are real text and
    OCR did not find clearly more."""
    def size(lines: list[_Line]) -> int:
        return sum(c.isalnum() for line in lines for c in line.text)

    kept = {num: lines for num, lines in own if num in own_text}
    for num, lines in read:
        if num not in kept or size(lines) > 3 * size(kept[num]) + 40:
            kept[num] = lines
    return sorted(kept.items())


def _was_read_before(page) -> bool:
    """True for a scan with invisible text: its maker ran OCR already."""
    return all(span["type"] == 3 for span in page.get_texttrace())


def _shows_a_scan(page) -> bool:
    """True when one image covers the page."""
    area = abs(page.rect)
    return any(abs(fitz.Rect(info["bbox"]) & page.rect) > 0.8 * area
               for info in page.get_image_info())


def _restore_hyphens(pages: list[tuple[int, list[_Line]]]) -> None:
    """Some programs store every printed hyphen as a soft one, which would be
    dropped: "1939-1945" became one number."""
    lines = [line for _num, page in pages for line in page]
    if (any("\u00ad" in line.text for line in lines)
            and not any("-" in line.text for line in lines)):
        for line in lines:
            line.text = line.text.replace("\u00ad", "-")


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

    def run(args, *more, **kwargs):
        _note_ocr_folder(args)
        return subprocess.run(args, *more, creationflags=flags, **kwargs)

    sp.subprocess_run = run
    sp.Popen = functools.partial(subprocess.Popen, creationflags=flags)


# ocrmypdf runs one job at a time in a process.
_OCR_LOCK = threading.Lock()
# Where the running job keeps its page pictures.
_ocr_folder: Path | None = None


def _note_ocr_folder(args) -> None:
    global _ocr_folder
    for arg in args:
        for folder in Path(str(arg)).parents:
            if folder.name.startswith("ocrmypdf.io."):
                _ocr_folder = folder
                return


def discard_ocr_pages() -> None:
    """Delete the running job's page pictures, for a process that now ends.

    Files that Tesseract has open stay, and go at a later start of the app.
    """
    if _ocr_folder is not None and ocr_is_running():
        shutil.rmtree(_ocr_folder, ignore_errors=True)


def ocr_is_running() -> bool:
    """True while pages are being read, also after the user has cancelled."""
    return _OCR_LOCK.locked()


def _run_ocr_fallback(
    source_path: str,
    ocr_language: str,
    cache_dir: Path | None,
    pages: list[int] | None = None,
) -> Path | None:
    """Run ocrmypdf on *pages*. Return the OCR'd PDF path, or None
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

    # One at a time. After Cancel the reading goes on in the background, and
    # the next Convert of the same book can use its result.
    with _OCR_LOCK:
        return _ocr_pages(source_path, ocr_language, cache_dir, pages)


def _ocr_pages(
    source_path: str, ocr_language: str, cache_dir: Path | None,
    pages: list[int] | None,
) -> Path | None:
    output_path = _ocr_cache_path(source_path, cache_dir, ocr_language)
    if pages:
        # Other pages than an earlier version read: another result.
        mark = hashlib.sha256(",".join(map(str, pages)).encode()).hexdigest()[:8]
        output_path = output_path.with_name(f"{output_path.stem}_{mark}.pdf")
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
        "output_type": "pdf", "optimize": 0,
        "progress_bar": False, "use_threads": True,
    }
    # The listed pages are scans even if a line of text is stamped on them.
    kwargs["force_ocr" if pages else "skip_text"] = True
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
    ocr_max_pages: int | None = None,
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
        ocr_max_pages: OCR only this many pages from the start. The others are
            listed as unread.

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
    own_text = _own_text_pages(pages, unread)

    if ocr and (unread or not pages):
        # A partial result has another name in the cache (see _ocr_pages).
        ocr_pdf = _run_ocr_fallback(
            file_path, ocr_language, ocr_cache_dir, unread[:ocr_max_pages])
        if ocr_pdf is not None:
            with fitz.open(str(ocr_pdf)) as ocr_doc:
                own = pages
                pages, unread = _extract_pages(ocr_doc)
                pages = _best_of(own, pages, own_text)
            readable = {num for num, _lines in pages}
            unread = [num for num in unread if num not in readable]
    stamped = {num for num, lines in pages if all(
        ln.size < 10 and (ln.y0 < 72 or ln.bottom < 90) for ln in lines)}
    unread = [num for num in unread if num not in own_text or num in stamped]

    chapters = name_only_chapter(
        _split_into_chapters(_pages_to_text(pages)), metadata.title)

    book = ParsedBook(metadata=metadata, chapters=chapters, unread_pages=unread)
    if book.total_chars == 0:
        raise EmptyPDFError(
            f"PDF contains no extractable text ({metadata.num_pages} pages). "
            "The file may be scanned — try OCR first."
        )
    return book
