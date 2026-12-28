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
_SKIPPED_TAGS = frozenset("head script style template rt rp".split())


def _is_marker(tag: Tag) -> bool:
    """True for a link to a note and for a printed page's number."""
    kinds = f"{tag.get('epub:type') or ''} {tag.get('role') or ''}"
    return "noteref" in kinds or "pagebreak" in kinds


def _paragraphs(root: Tag) -> list[str]:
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

    def walk(node: Tag) -> None:
        for child in node.children:
            if isinstance(child, Tag):
                name = (child.name or "").lower()
                if name in _SKIPPED_TAGS or _is_marker(child):
                    continue
                if name == "br":
                    parts.append("\n")
                elif name in _BLOCK_TAGS:
                    end_paragraph()
                    walk(child)
                    end_paragraph()
                elif name == "sup" and re.fullmatch(
                        r"[\[(]?\s*(?:\d{1,3}|[*†‡]+)\s*[\])]?",
                        child.get_text("", strip=True)):
                    if not child.find("a") and node.name != "a":
                        parts.append(raised_digits(
                            "".join(parts), child.get_text("", strip=True)))
                else:
                    walk(child)
            elif type(child) in (NavigableString, CData):  # not a comment
                parts.append(re.sub(r"\s+", " ", str(child)))

    walk(root)
    end_paragraph()
    return paragraphs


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
    UTF-8 and drops the page's head. The declared encoding is used if it
    fits. Otherwise the page is UTF-8, where stray Windows-1252 bytes from a
    careless publisher are read as such.
    """
    raw = item.content if isinstance(item.content, bytes) else item.get_content()
    if not isinstance(raw, bytes):
        return str(raw)
    if raw.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return raw.decode("utf-16", errors="replace")
    declared = _DECLARED_ENCODING_RE.search(raw[:1024])
    if declared:
        name = declared[1].decode("ascii").lower()
        if name in ("iso-8859-1", "latin-1", "latin1", "us-ascii"):
            name = "cp1252"  # what such files really contain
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
            if item is not None and item.get_type() == ITEM_DOCUMENT:
                document_items.append(item)
                seen_ids.add(item.id)
        except Exception as exc:
            logger.warning(
                "EPUB spine iteration failed at chapter %d: %s", i, exc
            )

    # Append any documents not in the spine so we don't silently drop
    # valid content (rare, but happens in hand-crafted EPUBs).
    for item in book.get_items():
        if item.get_type() == ITEM_DOCUMENT and item.id not in seen_ids:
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
    waiting: list[str] = []  # short pages for the start of the next chapter
    for item in document_items:
        # U+FFFD marks a character the book's own maker already lost.
        html = _decode_item(item).replace("\ufffd", "")
        soup = BeautifulSoup(html, "html.parser")
        text = clean_text("\n\n".join(_paragraphs(soup)))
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
