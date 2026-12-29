"""EPUB parsing module for AudiobookMaker.

Extracts text from EPUB files, cleans it up, and detects chapters.
Designed as a drop-in sibling of ``src.pdf_parser`` — the returned
:class:`~src.pdf_parser.ParsedBook` is the exact same dataclass so
downstream code (chunking, TTS) does not care which format the book
came from.

Strategy:
    1. Open the archive with ebooklib, tolerating files that are listed but
       missing. A copy-protected book is refused.
    2. Walk every XHTML item in spine order, then those outside the spine.
       The navigation page is skipped.
    3. Walk each page once and start a paragraph at every block element, so
       no text is lost or read twice. Note marks and page markers are left
       out.
    4. Take the chapter title from ``<h1>`` - ``<h3>``, the table of
       contents, ``<title>`` or the file name, in that order. A page too
       short to be a chapter is joined to the next one.
    5. Re-use ``pdf_parser.clean_text`` so the paragraph/whitespace
       rules stay consistent across formats.
"""

from __future__ import annotations

import codecs
import logging
import re
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET

from bs4 import BeautifulSoup
from bs4.element import CData, NavigableString, Tag
from ebooklib import ITEM_DOCUMENT, epub

from src.pdf_parser import (
    BookMetadata,
    Chapter,
    EmptyPDFError,
    ParsedBook,
    clean_text,
    NOTE_MARK_RE,
    raised_digits,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Tunables
# ---------------------------------------------------------------------------

# A page with less text than this (title page, a picture book's page) does not
# become a chapter of its own. Its text goes to the start of the next one.
_MIN_ITEM_CHARS = 50


class EmptyEPUBError(EmptyPDFError):
    """Raised when an EPUB contains no extractable text."""

    pass


class ProtectedEPUBError(ValueError):
    """Raised for a book whose pages are encrypted (DRM)."""


# ---------------------------------------------------------------------------
# Text of a page
# ---------------------------------------------------------------------------

_BLOCK_TAGS = frozenset("""
    address article aside blockquote body caption center dd details dialog div
    dl dt fieldset figcaption figure footer form h1 h2 h3 h4 h5 h6 header hr
    html legend li main nav ol p pre section summary table tbody td tfoot th
    thead tr ul
""".split())
# "rt" and "rp" hold the pronunciation written above East Asian characters.
# "annotation" is the source code of a formula.
_SKIPPED_TAGS = frozenset(
    "title script style template rt rp annotation annotation-xml".split())
_HEADING_TAGS = frozenset("h1 h2 h3 h4 h5 h6".split())


_PAGE_NUMBER_CLASSES = frozenset(
    "pagenum pageno pagenumber page-number page_number".split())


def _is_marker(tag: Tag) -> bool:
    """True for a link to a note and for a printed page's number."""
    kinds = f"{tag.get('epub:type') or ''} {tag.get('role') or ''}"
    if "pagebreak" in kinds:
        return True
    if "noteref" in kinds:
        # A word that opens an explanation has the same label.
        text = tag.get_text("", strip=True)
        before = tag.previous_sibling
        glued = isinstance(before, NavigableString) and before[-1:].strip()
        return bool((glued and glued not in "([\u201c\u2018\"'\u2014\u2013-/")
                    or NOTE_MARK_RE.fullmatch(text)
                    or not re.search(r"[^\W\d_]{2}", text)
                    or _NOTE_LABEL_RE.fullmatch(text))
    classes = tag.get("class") or []
    return (any(c.lower() in _PAGE_NUMBER_CLASSES for c in classes)
            and len(tag.get_text("", strip=True)) < 12)


def _is_note_link(tag: Tag, before: str) -> bool:
    """True for a link such as "2" or "[2]" right behind a word or a stop.

    A link with a space before it can be a reference: "see page 12",
    "from equation (3)".
    """
    text = tag.get_text("", strip=True)
    if not NOTE_MARK_RE.fullmatch(text):
        return False
    if text[0] == "(" and not before[-1:].strip():
        return False
    if text[0] in "[(" and text[-1] in "])" and text[1:-1].strip().isdigit():
        return True
    last = before[-1:]
    if not (last.isalnum() or last in ".,;:!?\"'\u00bb\u201d\u2019)]") or not last:
        return False
    return not any(c.isalpha() for c in text) or raised_digits(before, text) == ""


_CHAPTER_WORD_RE = re.compile(
    r"\b(?:chapter|part|book|section|luku|osa|kirja)$", re.IGNORECASE)
# "xii", "note 1", "fn 3"
_NOTE_LABEL_RE = re.compile(
    r"(?=[ivxlc])(?:x[cl]|l?x{0,3})(?:i[xv]|v?i{0,3})"
    r"|\W*(?:note|fn|viite)\.?\s*\d+\W*", re.IGNORECASE)


def _needs_space(node) -> bool:
    """True where only the book's style sheet keeps two pieces of text apart.

    That is between the number and the title of a chapter in a heading, and
    between a verse number that is a link and the verse. A large first letter
    in an element of its own belongs to the word after it.
    """
    before = node.previous_sibling
    if not isinstance(before, Tag):
        return False
    left, right = before.get_text(), node.get_text()
    if (not left or not right or left[-1].isspace()
            or not (right[0].isupper() or right[0].isdigit())):
        return False
    if not isinstance(node, Tag):
        return before.name == "a" and left.isdigit() and right[0].isupper()
    # "CH" and "APTER", "19" and "18" are parts of one word or number.
    one_word = (left[-1].isupper() and right[0].isupper()
                or left[-1].isdigit() and right[0].isdigit())
    return (before.name == node.name and len(left) > 1
            and (not one_word or bool(_CHAPTER_WORD_RE.search(left)))
            and any(parent.name in _HEADING_TAGS for parent in node.parents))


def _read_formula(tag: Tag, before: str) -> str | None:
    """"1/2" and "10²" for a MathML fraction or power of two plain parts."""
    parts = [part.get_text("", strip=True)
             for part in tag.find_all(True, recursive=False)]
    if len(parts) != 2 or not all(parts):
        return None
    gap = " " if before[-1:].isdigit() else ""
    if tag.name.lower().endswith("mfrac"):
        return f"{gap}{parts[0]}/{parts[1]}"
    raised = raised_digits(f"{before}{gap}{parts[0]}", parts[1])
    return f"{gap}{parts[0]}{raised}" if raised else None


_RAISED_STYLE_RE = re.compile(r"vertical-align\s*:\s*(?:super|text-top)", re.IGNORECASE)


def _raised_classes(css: str) -> frozenset[str]:
    """Names of the classes that *css* prints above the line."""
    return frozenset(
        name for selector, rule in re.findall(r"([^{}]+)\{([^{}]*)\}", css)
        if _RAISED_STYLE_RE.search(rule)
        for name in re.findall(r"\.([\w-]+)", selector))


def _paragraphs(
    root: Tag, raised_classes: frozenset[str] = frozenset(),
) -> list[str]:
    """The paragraphs under *root*, every piece of text exactly once."""
    paragraphs: list[str] = []
    parts: list[str] = []

    def end_paragraph() -> None:
        # Two line breaks in a row are how some books separate paragraphs.
        for piece in re.split(r"\n\s*\n", "".join(parts)):
            piece = " ".join(piece.split())
            if piece:
                paragraphs.append(piece)
        parts.clear()

    # Not recursive: a page whose tags are never closed is nested as deep as it
    # has paragraphs.
    stack = [(iter(root.children), False)]
    while stack:
        nodes, is_block = stack[-1]
        child = next(nodes, None)
        if child is None:
            stack.pop()
            if is_block:
                end_paragraph()
            continue
        if not isinstance(child, Tag):
            if type(child) in (NavigableString, CData):  # not a comment
                if _needs_space(child):
                    parts.append(" ")
                parts.append(re.sub(r"\s+", " ", str(child)))
            continue
        name = (child.name or "").lower().removeprefix("m:")
        if name in _SKIPPED_TAGS or _is_marker(child):
            continue
        if name == "a" and _is_note_link(child, "".join(parts[-4:])):
            continue
        if name in ("mfrac", "msup"):
            read = _read_formula(child, "".join(parts[-4:]))
            if read is not None:
                parts.append(read)
                continue
        # A small number under the line, behind another number.
        if (_needs_space(child) or name in ("sub", "msub")
                and "".join(parts[-2:])[-1:].isdigit()):
            parts.append(" ")
        if name == "br":
            parts.append("\n")
            continue
        if name == "sup" or name == "span" and (
                _RAISED_STYLE_RE.search(child.get("style") or "")
                or raised_classes.intersection(child.get("class") or ())):
            text = child.get_text("", strip=True)
            before = "".join(parts)
            following = child.next_sibling
            after = following.get_text() if following is not None else ""
            read = raised_digits(before, text, after)
            linked = child.find("a") or (child.parent and child.parent.name == "a")
            if NOTE_MARK_RE.fullmatch(text) and linked and not any(
                    c.isalpha() for c in text):
                continue
            if read != text:
                parts.append(read)
                continue
        if name in _BLOCK_TAGS:
            end_paragraph()
        stack.append((iter(child.children), name in _BLOCK_TAGS))
    end_paragraph()
    return [p.replace("\u2044", "/") for p in paragraphs]


# ---------------------------------------------------------------------------
# Title detection
# ---------------------------------------------------------------------------


def _toc_titles(book: epub.EpubBook) -> dict[str, str]:
    """Title of each file in the table of contents, by file name."""
    titles: dict[str, str] = {}

    def collect(entries) -> None:
        for entry in entries:
            if isinstance(entry, (tuple, list)):
                collect(entry)
                continue
            href = (getattr(entry, "href", "") or "").split("#")[0]
            title = " ".join((getattr(entry, "title", "") or "").split())
            if href and title:
                titles.setdefault(href, title)

    toc = getattr(book, "toc", None) or []
    collect(toc if isinstance(toc, (tuple, list)) else [toc])
    return titles


def _extract_title(soup: BeautifulSoup, file_name: str,
                   toc_title: str = "", book_title: str = "") -> str:
    """Pick the most chapter-like heading we can find.

    Preference order: ``<h1>`` -> ``<h2>`` -> ``<h3>`` -> the table of
    contents -> ``<title>``, unless it is only the book's name -> cleaned
    file-name stem.
    """
    for tag in ("h1", "h2", "h3"):
        node = soup.find(tag)
        if node:
            text = " ".join(_paragraphs(node))
            if text:
                return text
    if toc_title:
        return toc_title

    title_tag = soup.find("title")
    if title_tag:
        text = " ".join(title_tag.get_text().split())
        if text and len(text) < 120 and text != book_title:
            return text

    stem = Path(file_name).stem
    # File names are often "OEBPS/Holl_9780307427519_epub_c01_r1" —
    # strip the long publisher prefix when we can.
    return stem.replace("_", " ").strip() or "Chapter"


# ---------------------------------------------------------------------------
# Metadata
# ---------------------------------------------------------------------------


def _first_metadata(book: epub.EpubBook, field: str) -> str:
    try:
        values = book.get_metadata("DC", field)
    except Exception:
        return ""
    if not values:
        return ""
    # Each entry is (value, attrs). Grab the string value only.
    first = values[0]
    if isinstance(first, tuple) and first:
        return (first[0] or "").strip()
    return str(first).strip()


def _extract_metadata(book: epub.EpubBook, file_path: str, num_items: int) -> BookMetadata:
    title = _first_metadata(book, "title")
    author = _first_metadata(book, "creator")
    subject = _first_metadata(book, "subject")

    if not title:
        title = Path(file_path).stem.replace("_", " ").title()

    return BookMetadata(
        title=title,
        author=author,
        subject=subject,
        # ``num_pages`` is semantically wrong for EPUB (no fixed pages),
        # but the field is reused as "item count" so the progress UI has
        # something to show. Name stays for drop-in compatibility.
        num_pages=num_items,
        file_path=file_path,
    )


# ---------------------------------------------------------------------------
# Main parser
# ---------------------------------------------------------------------------


def _cp1252_bytes(error: UnicodeError):
    """Read the bytes that are not valid UTF-8 as Windows-1252."""
    if not isinstance(error, UnicodeDecodeError):
        raise error
    bad = error.object[error.start:error.end]
    return bad.decode("cp1252", errors="ignore"), error.end


codecs.register_error("abm_cp1252", _cp1252_bytes)

_DECLARED_ENCODING_RE = re.compile(
    rb"""(?:encoding|charset)\s*=\s*["']?\s*([A-Za-z0-9._-]+)""")


def _decode_item(item: epub.EpubItem) -> str:
    """Return the item's HTML content as a ``str``.

    The bytes as they are in the file: ebooklib's ``get_content`` assumes
    UTF-8 and drops the page's head. A page that is valid UTF-8 is read as
    that, then the declared encoding is tried. Stray Windows-1252 bytes from a
    careless publisher are read as such.
    """
    raw = item.content if isinstance(item.content, bytes) else item.get_content()
    if not isinstance(raw, bytes):
        return str(raw)
    if raw.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return raw.decode("utf-16", errors="replace")
    # Almost nothing else is valid UTF-8 by accident, while old labels are
    # common on pages that were converted to UTF-8 later.
    lossy = raw.decode("utf-8-sig", errors="replace")
    damaged = lossy.count("\ufffd")
    if not damaged:
        return lossy
    declared = _DECLARED_ENCODING_RE.search(raw[:1024])
    if sum(1 for c in lossy if c > "\x7f") - damaged > damaged:
        declared = None  # UTF-8 with a few stray bytes
    if declared:
        name = declared[1].decode("ascii").lower()
        if name in ("iso-8859-1", "latin-1", "latin1", "us-ascii"):
            name = "cp1252"  # what such files really contain
        elif name.startswith(("utf-16", "utf-32", "utf16", "utf32")):
            name = "utf-8"  # the label itself could be read, so it is not
        try:
            return raw.decode(name)
        except (LookupError, UnicodeDecodeError):
            pass
    return raw.decode("utf-8-sig", errors="abm_cp1252")


class _Reader(epub.EpubReader):
    """Opens a book even when files it lists are missing from the archive."""

    def read_file(self, name):
        try:
            return super().read_file(name)
        except KeyError:
            wanted = epub.zip_path.normpath(name).lower()
            for actual in self.zf.namelist():
                if actual.lower() == wanted:
                    return self.zf.read(actual)
            if wanted.endswith((".opf", "container.xml")):
                raise
            logger.warning("EPUB lists a file it does not have: %s", name)
            return b""

    # Everything these read is only used for chapter titles.
    def _load_spine(self):
        try:
            super()._load_spine()
        except Exception as exc:
            logger.warning("EPUB table of contents unreadable: %s", exc)

    def _parse_nav(self, *args, **kwargs):
        try:
            super()._parse_nav(*args, **kwargs)
        except Exception as exc:
            logger.warning("EPUB table of contents unreadable: %s", exc)


def _read_book(file_path: str) -> epub.EpubBook:
    reader = _Reader(file_path, {"ignore_ncx": False})
    book = reader.load()
    reader.process()
    return book


def _encrypted_files(file_path: str) -> set[str]:
    """Names of the encrypted files, from META-INF/encryption.xml."""
    try:
        with zipfile.ZipFile(file_path) as zf:
            root = ET.fromstring(zf.read("META-INF/encryption.xml"))
    except (KeyError, OSError, zipfile.BadZipFile, ET.ParseError):
        return set()
    return {
        node.get("URI", "").lower() for node in root.iter()
        if node.tag.endswith("}CipherReference")
    }


_PAGE_NAMES = (".xhtml", ".html", ".htm")


def _is_page(item: epub.EpubItem) -> bool:
    """True for a page of the reading order, also under an old type name."""
    return (item.get_type() == ITEM_DOCUMENT
            or item.media_type in ("text/html", "text/x-oeb1-document", "application/xml")
            or (item.file_name or "").lower().endswith(_PAGE_NAMES))


def parse_epub(file_path: str | Path) -> ParsedBook:
    """Parse an EPUB file into a :class:`ParsedBook`.

    Mirrors :func:`src.pdf_parser.parse_pdf` so either parser can feed
    the same TTS pipeline.

    Args:
        file_path: Path to the ``.epub`` archive.

    Raises:
        FileNotFoundError: The file does not exist.
        ValueError: The archive is unreadable as EPUB.
        ProtectedEPUBError: The book is copy-protected.
        EmptyEPUBError: The EPUB has no extractable text.
    """
    file_path = str(file_path)
    if not Path(file_path).exists():
        raise FileNotFoundError(f"EPUB not found: {file_path}")

    try:
        book = _read_book(file_path)
    except Exception as exc:
        raise ValueError(f"Cannot open EPUB: {file_path}") from exc

    # Fonts are often encrypted in books anyone may read. Pages are not.
    if any(name.endswith((".xhtml", ".html", ".htm", ".xml"))
           for name in _encrypted_files(file_path)):
        raise ProtectedEPUBError(
            "This book is copy-protected (DRM), so its text cannot be read. "
            "Use a version without copy protection."
        )

    # Preserve spine order when possible — that's the authored reading
    # order. Fall back to whatever order ``get_items()`` yields if the
    # spine is missing (some older EPUB2 files).
    document_items: list[epub.EpubItem] = []
    seen_ids: set[str] = set()
    try:
        spine_entries = list(book.spine)
    except Exception as exc:
        logger.warning("EPUB spine iteration failed: %s", exc)
        spine_entries = []

    for i, entry in enumerate(spine_entries):
        try:
            item_id = entry[0] if isinstance(entry, tuple) else entry
            item = book.get_item_with_id(item_id)
            if item is None:
                continue
            if _is_page(item):
                document_items.append(item)
                seen_ids.add(item.id)
            else:
                logger.warning("EPUB page of an unknown type left out: %s (%s)",
                               item.file_name, item.media_type)
        except Exception as exc:
            logger.warning(
                "EPUB spine iteration failed at chapter %d: %s", i, exc
            )

    # Append any documents not in the spine so we don't silently drop
    # valid content (rare, but happens in hand-crafted EPUBs).
    for item in book.get_items():
        if item.id not in seen_ids and (
                item.get_type() == ITEM_DOCUMENT
                or (item.file_name or "").lower().endswith(_PAGE_NAMES)):
            document_items.append(item)
    # The table of contents is for the eye, wherever the book keeps it.
    document_items = [
        item for item in document_items
        if not isinstance(item, epub.EpubNav)
        and "nav" not in (getattr(item, "properties", None) or [])
    ]

    metadata = _extract_metadata(book, file_path, len(document_items))
    toc_titles = _toc_titles(book)
    chapters: list[Chapter] = []
    raised_classes = _raised_classes("\n".join(
        _decode_item(item) for item in book.get_items()
        if (item.file_name or "").lower().endswith(".css")))
    waiting: list[str] = []  # short pages for the start of the next chapter
    for item in document_items:
        # U+FFFD marks a character the book's own maker already lost.
        html = _decode_item(item).replace("\ufffd", "")
        soup = BeautifulSoup(html, "html.parser")
        own_styles = "\n".join(tag.get_text() for tag in soup.find_all("style"))
        text = clean_text("\n\n".join(_paragraphs(
            soup.body or soup, raised_classes | _raised_classes(own_styles))))
        if not any(c.isalnum() for c in text):
            continue
        waiting.append(text)
        content = "\n\n".join(waiting)
        if len(content) < _MIN_ITEM_CHARS:
            continue
        waiting = []
        index = len(chapters)
        chapters.append(
            Chapter(
                title=_extract_title(
                    soup, item.file_name or f"chapter_{index}",
                    toc_titles.get(item.file_name or "", ""), metadata.title),
                content=content,
                # EPUBs have no pages; keep the fields populated so the
                # Chapter dataclass stays compatible with the PDF code path.
                page_start=index + 1,
                page_end=index + 1,
                index=index,
            )
        )
    if waiting and chapters:
        chapters[-1].content = "\n\n".join([chapters[-1].content, *waiting])
    elif waiting:
        chapters.append(Chapter(
            title=metadata.title, content="\n\n".join(waiting),
            page_start=1, page_end=1, index=0,
        ))

    parsed = ParsedBook(metadata=metadata, chapters=chapters)

    if parsed.total_chars == 0:
        raise EmptyEPUBError(
            f"EPUB contains no extractable text ({len(document_items)} items). "
            "The file may be image-only — try a different source."
        )
    return parsed
