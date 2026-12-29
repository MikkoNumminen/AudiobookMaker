"""DOCX parsing module for AudiobookMaker.

Extracts text from ``.docx`` (Office Open XML / WordprocessingML) files,
cleans it up, and detects chapters. Designed as a drop-in sibling of
``src.pdf_parser`` and ``src.epub_parser`` — the returned
:class:`~src.pdf_parser.ParsedBook` is the exact same dataclass so
downstream code (chunking, TTS) does not care which format the book
came from.

Why the standard library instead of ``python-docx``:
    A ``.docx`` is just a ZIP archive of XML parts. The two parts we
    need — the document body (``word/document.xml``) and the core
    properties (``docProps/core.xml``) — are plain WordprocessingML that
    ``zipfile`` + ``xml.etree`` read directly. Parsing them ourselves
    keeps this module dependency-free, which matters here for three
    concrete reasons:

      1. The Chatterbox engine runs in a *separate* venv and imports
         this module directly (see
         ``scripts/generate_chatterbox_audiobook.py``); a third-party
         dependency would have to be installed there too, not just in
         the GUI venv.
      2. The frozen ``.exe`` would otherwise need an extra PyInstaller
         ``hiddenimport`` and ship more bytes.
      3. House style keeps the bundle lean (see the release-bundle
         audit policy in ``docs/``).

    The trade-off is that we handle a deliberately small slice of OOXML
    — paragraphs and their heading styles — which covers ordinary book
    manuscripts. A text box is read after the paragraph it belongs to.
    SmartArt is ignored.

Strategy:
    1. Open the archive; read ``word/document.xml``.
    2. Walk paragraphs (``<w:p>``) in document order; a paragraph's text
       is the concatenation of its runs (``<w:t>``), with tabs, line
       breaks, and non-breaking hyphens preserved. Tracked deletions
       (``<w:del>``) are dropped so only accepted text is read.
    3. A paragraph whose style is a heading (levels 1 to 3 or ``Title``,
       in any language of Word) starts a new chapter and stays in its text.
    4. If the document carries no heading styles at all, fall back to
       ``pdf_parser._split_into_chapters`` so the same regex heading
       heuristics (``Luku 3``, ALL-CAPS lines, …) and single-chapter
       fallback used for PDFs apply here too.
    5. Re-use ``pdf_parser.clean_text`` so paragraph / whitespace rules
       stay consistent across formats.
"""

from __future__ import annotations

import logging
import posixpath
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET

from src.pdf_parser import (
    BookMetadata,
    Chapter,
    EmptyPDFError,
    ParsedBook,
    _split_into_chapters,
    clean_text,
    name_only_chapter,
    raised_digits,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# OOXML constants
# ---------------------------------------------------------------------------

# WordprocessingML + package namespaces. A ``.docx`` always uses these fixed
# URIs regardless of the authoring application, so hardcoding them is safe.
_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_M = "{http://schemas.openxmlformats.org/officeDocument/2006/math}"
_DC = "{http://purl.org/dc/elements/1.1/}"
# "Strict Open XML Document" in Word's Save as list uses other names for the
# same things.
_STRICT_NAMES = (
    (b"http://purl.oclc.org/ooxml/wordprocessingml/main", _W[1:-1].encode()),
    (b"http://purl.oclc.org/ooxml/officeDocument/math", _M[1:-1].encode()),
)

# ZIP members we read, under their usual names. The package says where the
# first and the last really are, see _linked_part.
_DOCUMENT_PART = "word/document.xml"
_CORE_PROPS_PART = "docProps/core.xml"
_STYLES_PART = "word/styles.xml"

# Style names that mark a chapter boundary, in lowercase without spaces, so
# ``Heading1`` and ``heading 1`` both hit. The id of a style is translated in
# a localized Word (``Otsikko1``); its name in word/styles.xml is not. We stop at level 3 (plus ``Title``) on purpose: deeper headings
# (``Heading4`` …) are treated as ordinary body text so a document with many
# sub-sub-sections does not shatter into hundreds of tiny tracks.
_HEADING_STYLE_NAMES = {"heading1", "heading2", "heading3", "title"}

# Text that is not part of the document as it reads now: deleted, moved away
# by Track Changes, or the second copy Word saves of every text box.
_NOT_READ = frozenset({
    _W + "del",
    _W + "moveFrom",
    "{http://schemas.openxmlformats.org/markup-compatibility/2006}Fallback",
})


class EmptyDOCXError(EmptyPDFError):
    """Raised when a DOCX contains no extractable text."""

    pass


# ---------------------------------------------------------------------------
# XML helpers
# ---------------------------------------------------------------------------


def _read_part(zf: zipfile.ZipFile, name: str) -> bytes | None:
    """Return the bytes of ZIP member ``name``, or ``None`` if it is absent."""
    try:
        return zf.read(name)
    except KeyError:
        return None


def _linked_part(zf: zipfile.ZipFile, source: str, kind: str, usual: str) -> str:
    """Name of the part of *kind* that *source* points to ("" is the package)."""
    folder, _, name = source.rpartition("/")
    rels = _read_part(zf, f"{folder}/_rels/{name}.rels".lstrip("/"))
    try:
        links = list(ET.fromstring(rels)) if rels else []
    except ET.ParseError:
        links = []
    for link in links:
        if (link.get("Type") or "").endswith(f"/{kind}"):
            target = link.get("Target") or ""
            path = target.lstrip("/") if target.startswith("/") else (
                posixpath.normpath(posixpath.join(folder, target)))
            if path in zf.namelist():
                return path
    return usual


def _is_on(properties: ET.Element | None, name: str) -> bool:
    """True when the run property *name* is set and not switched off."""
    node = properties.find(_W + name) if properties is not None else None
    return node is not None and node.get(_W + "val") not in ("0", "false", "off")


def _paragraph_text(paragraph: ET.Element) -> str:
    """Return the visible text of a ``<w:p>`` paragraph.

    Walks the paragraph in document order and stitches the pieces
    together: text runs (``<w:t>``) contribute their text, tabs
    (``<w:tab>``) become a literal tab, line/page breaks (``<w:br>`` /
    ``<w:cr>``) become a newline, and non-breaking hyphens
    (``<w:noBreakHyphen>``) become a literal ``-`` — they are visible
    content, unlike soft hyphens. ``clean_text`` later normalizes the
    whitespace, so the goal here is only to avoid words running together
    across a tab or break.

    The subtrees in ``_NOT_READ`` are skipped, and so is a text box, whose
    paragraphs :func:`_paragraphs` returns on their own. Raised numbers go
    through ``raised_digits`` as in the other formats, and hidden text is not
    read.
    """
    parts: list[str] = []
    raised: set[int] = set()  # indices of *parts* set as superscript

    def collect(element: ET.Element) -> None:
        if element.tag == _W + "r":
            properties = element.find(_W + "rPr")
            if _is_on(properties, "vanish"):
                return
            align = (properties.find(_W + "vertAlign")
                     if properties is not None else None)
            if align is not None and align.get(_W + "val") == "superscript":
                parts.append("".join(t.text or "" for t in element.iter(_W + "t")))
                raised.add(len(parts) - 1)
                return
        elif element.tag == _M + "f":
            for node in element:
                if node.tag == _M + "den":
                    parts.append("/")
                elif node.tag == _M + "num" and "".join(parts)[-1:].isdigit():
                    parts.append(" ")  # 1 1/2
                if node.tag in (_M + "num", _M + "den"):
                    collect(node)
            return
        elif element.tag == _M + "sup":
            parts.append("".join(t.text or "" for t in element.iter(_M + "t")))
            raised.add(len(parts) - 1)
            return
        for node in element:
            tag = node.tag
            if tag in _NOT_READ or tag == _W + "txbxContent":
                continue
            if tag in (_W + "t", _M + "t"):
                parts.append(node.text or "")
            elif tag == _W + "tab":
                parts.append("\t")
            elif tag in (_W + "br", _W + "cr"):
                parts.append("\n")
            elif tag == _W + "noBreakHyphen":
                parts.append("-")
            collect(node)

    collect(paragraph)
    text = ""
    for i, part in enumerate(parts):
        if i in raised and part.strip() and text.strip():
            part = raised_digits(text, part, "".join(parts[i + 1:i + 3]))
        text += part
    return text.replace("\u2044", "/")


def _is_contents_list(block: ET.Element) -> bool:
    """True for the table of contents Word makes by itself."""
    return block.tag == _W + "sdt" and any(
        node.get(_W + "val") == "Table of Contents"
        for node in block.iterfind(f"{_W}sdtPr/{_W}docPartObj/{_W}docPartGallery"))


def _paragraphs(element: ET.Element):
    """Yield every paragraph under *element* once, an outer one first."""
    for child in element:
        if child.tag in _NOT_READ or _is_contents_list(child):
            continue
        if child.tag == _W + "p":
            yield child
        yield from _paragraphs(child)


def _heading_style_ids(styles_xml: bytes | None) -> set[str]:
    """Ids of the heading styles: by name, by outline level, or inherited."""
    ids = set(_HEADING_STYLE_NAMES)
    if not styles_xml:
        return ids
    try:
        root = ET.fromstring(styles_xml)
    except ET.ParseError as exc:
        logger.warning("DOCX styles unparseable: %s", exc)
        return ids
    based_on: dict[str, str] = {}
    for style in root.iter(_W + "style"):
        style_id = _normal_name(style.get(_W + "styleId"))
        name = style.find(_W + "name")
        level = style.find(f"{_W}pPr/{_W}outlineLvl")
        parent = style.find(_W + "basedOn")
        if name is not None and _normal_name(
                name.get(_W + "val")) in _HEADING_STYLE_NAMES:
            ids.add(style_id)
        elif level is not None:
            if level.get(_W + "val") in ("0", "1", "2"):
                ids.add(style_id)
        elif parent is not None:
            based_on[style_id] = _normal_name(parent.get(_W + "val"))
    for style_id in based_on:
        ancestor, steps = style_id, 0
        while ancestor in based_on and steps < 20:
            ancestor, steps = based_on[ancestor], steps + 1
        # A title style's relatives (a subtitle, say) are not titles.
        if ancestor in ids and ancestor != "title":
            ids.add(style_id)
    return ids


def _contents_style_ids(styles_xml: bytes | None) -> set[str]:
    """Ids of the styles for lines of a table of contents, in any language."""
    names = {f"toc{level}" for level in range(1, 10)} | {"tocheading"}
    try:
        root = ET.fromstring(styles_xml) if styles_xml else None
    except ET.ParseError:
        root = None
    if root is None:
        return names
    return names | {
        _normal_name(style.get(_W + "styleId")) for style in root.iter(_W + "style")
        if (name := style.find(_W + "name")) is not None
        and _normal_name(name.get(_W + "val")) in names}


def _normal_name(name: str | None) -> str:
    return (name or "").lower().replace(" ", "")


def _has_style(paragraph: ET.Element, style_ids: set[str]) -> bool:
    """True if the paragraph's style is one of *style_ids*."""
    p_pr = paragraph.find(_W + "pPr")
    if p_pr is None:
        return False
    p_style = p_pr.find(_W + "pStyle")
    if p_style is None:
        return False
    return _normal_name(p_style.get(_W + "val")) in style_ids


def _extract_paragraphs(
    document_root: ET.Element, heading_ids: set[str],
    contents_ids: set[str] = frozenset(),
) -> list[tuple[str, bool]]:
    """Return ``(text, is_heading)`` for every paragraph in body order.

    ``_paragraphs`` yields paragraphs nested inside tables too (a table cell
    is built from ``<w:p>`` elements), so table prose is captured rather
    than silently dropped — the same way PyMuPDF returns table text in the
    PDF path.
    """
    body = document_root.find(_W + "body")
    if body is None:
        return []
    paragraphs: list[tuple[str, bool]] = []
    for paragraph in _paragraphs(body):
        if _has_style(paragraph, contents_ids):
            continue
        paragraphs.append((
            _paragraph_text(paragraph),
            _has_style(paragraph, heading_ids),
        ))
    return paragraphs


def _build_chapters(paragraphs: list[tuple[str, bool]]) -> list[Chapter]:
    """Turn the flat paragraph list into chapters.

    When the document uses heading styles, each heading starts a new
    chapter, titles it and is its first paragraph. Otherwise the whole
    body is handed to ``pdf_parser._split_into_chapters`` so the regex
    heading heuristics and single-chapter fallback shared with the PDF
    path apply.
    """
    has_style_headings = any(is_heading for _, is_heading in paragraphs)
    first_text = next((i for i, (text, is_heading) in enumerate(paragraphs)
                       if text.strip() and not is_heading), 0)
    if has_style_headings and not any(
            is_heading for _, is_heading in paragraphs[first_text:]):
        # Only the book's own title has a style.
        split = _split_into_chapters(
            [(1, "\n\n".join(text for text, _ in paragraphs))])
        if len(split) > 2:
            return split
    if not has_style_headings:
        # Blank line between paragraphs, not a single newline. A Word
        # paragraph IS a block, but the shared cleaner collapses lone
        # newlines to spaces (in a PDF they are line wrapping), so a
        # single-newline join handed the chunker one unbroken line and
        # every heading in a no-heading-styles .docx lost its pause.
        full_text = "\n\n".join(text for text, _ in paragraphs)
        return _split_into_chapters([(1, full_text)])

    chapters: list[Chapter] = []
    current_title = ""  # text before the first heading has none
    current_body: list[str] = []
    has_body = False
    chapter_index = 0

    def flush() -> None:
        nonlocal chapter_index
        content = clean_text("\n\n".join(current_body))
        if content.strip():
            chapters.append(
                Chapter(
                    title=current_title,
                    content=content,
                    # DOCX has no fixed pages; keep the fields populated so
                    # the Chapter dataclass stays compatible with the PDF
                    # code path (page numbers are reused as a 1-based index).
                    page_start=chapter_index + 1,
                    page_end=chapter_index + 1,
                    index=chapter_index,
                )
            )
            chapter_index += 1

    for text, is_heading in paragraphs:
        if not text.strip():
            continue
        if is_heading:
            if has_body:
                flush()
                current_body, has_body = [], False
            # Otherwise only headings came before: "Part One" stays with the
            # chapter under it.
            current_title = " ".join(text.split())
        else:
            has_body = True
        current_body.append(text)
    flush()
    return chapters


def _extract_metadata(
    core_props_xml: bytes | None, file_path: str, num_chapters: int
) -> BookMetadata:
    """Pull title / author / subject from ``docProps/core.xml``.

    Core properties are Dublin Core elements (``dc:title``,
    ``dc:creator``, ``dc:subject``). Any missing or unparseable part
    degrades to empty strings; the title additionally falls back to the
    file-name stem so the progress UI always has something to show.
    """
    title = author = subject = ""
    if core_props_xml:
        try:
            root = ET.fromstring(core_props_xml)
        except ET.ParseError as exc:
            logger.warning("DOCX core properties unparseable: %s", exc)
            root = None
        if root is not None:
            title = _first_text(root, _DC + "title")
            author = _first_text(root, _DC + "creator")
            subject = _first_text(root, _DC + "subject")

    if not title:
        # Mirror pdf_parser's filename-to-title rule (underscores AND hyphens
        # become spaces) so the same file stem yields the same title in any
        # format.
        title = Path(file_path).stem.replace("_", " ").replace("-", " ").title()

    return BookMetadata(
        title=title,
        author=author,
        subject=subject,
        # ``num_pages`` is semantically wrong for DOCX (no fixed pages),
        # but the field is reused as a chapter count so the progress UI has
        # something to show. Name stays for drop-in compatibility.
        num_pages=num_chapters,
        file_path=file_path,
    )


def _first_text(root: ET.Element, tag: str) -> str:
    node = root.find(tag)
    if node is None or node.text is None:
        return ""
    return node.text.strip()


# ---------------------------------------------------------------------------
# Main parser
# ---------------------------------------------------------------------------


def parse_docx(file_path: str | Path) -> ParsedBook:
    """Parse a DOCX file into a :class:`ParsedBook`.

    Mirrors :func:`src.pdf_parser.parse_pdf` and
    :func:`src.epub_parser.parse_epub` so any parser can feed the same
    TTS pipeline.

    Args:
        file_path: Path to the ``.docx`` archive.

    Raises:
        FileNotFoundError: The file does not exist.
        ValueError: The archive is unreadable as a DOCX (not a ZIP, or
            missing the ``word/document.xml`` part).
        EmptyDOCXError: The DOCX has no extractable text.
    """
    file_path = str(file_path)
    if not Path(file_path).exists():
        raise FileNotFoundError(f"DOCX not found: {file_path}")

    try:
        with zipfile.ZipFile(file_path) as zf:
            main_part = _linked_part(zf, "", "officeDocument", _DOCUMENT_PART)
            document_xml = _read_part(zf, main_part)
            core_props_xml = _read_part(zf, _CORE_PROPS_PART)
            styles_xml = _read_part(
                zf, _linked_part(zf, main_part, "styles", _STYLES_PART))
    except (zipfile.BadZipFile, OSError) as exc:
        # BadZipFile: not a ZIP. OSError (PermissionError, IsADirectoryError,
        # …): the path exists but cannot be opened. Both map to the same
        # "unreadable archive" contract the sibling parsers expose.
        raise ValueError(f"Cannot open DOCX: {file_path}") from exc

    if document_xml is None:
        # A valid ZIP, but not a Word document (no main part).
        raise ValueError(
            f"Cannot open DOCX (missing {_DOCUMENT_PART}): {file_path}"
        )
    for strict, usual in _STRICT_NAMES:
        document_xml = document_xml.replace(strict, usual)
        styles_xml = styles_xml.replace(strict, usual) if styles_xml else None

    try:
        document_root = ET.fromstring(document_xml)
    except ET.ParseError as exc:
        raise ValueError(f"Cannot parse DOCX document body: {file_path}") from exc

    paragraphs = _extract_paragraphs(
        document_root, _heading_style_ids(styles_xml),
        _contents_style_ids(styles_xml))
    chapters = _build_chapters(paragraphs)
    metadata = _extract_metadata(core_props_xml, file_path, len(chapters))

    parsed = ParsedBook(
        metadata=metadata,
        chapters=name_only_chapter(chapters, metadata.title),
    )
    if parsed.total_chars == 0:
        raise EmptyDOCXError(
            f"DOCX contains no extractable text ({len(paragraphs)} paragraphs). "
            "The file may be image-only — try a different source."
        )
    return parsed
