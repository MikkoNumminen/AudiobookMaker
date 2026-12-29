"""Synthesis orchestration — GUI-agnostic business logic.

This module owns the non-UI parts of turning a book into an audiobook:

- Book loading (dispatch to the right parser by extension)
- Output-path derivation and collision-bumping
- Default output directory resolution (frozen vs dev mode)

The GUI (``src/gui_unified.py``) is the only caller today, but the logic
here has zero tkinter, customtkinter, or widget dependencies — so it can
be unit-tested without spinning up a window, and a future CLI or web UI
can share the same code paths.

Later phases will extend the module to own in-process engine dispatch
(``_run_inprocess``) and subprocess dispatch (Chatterbox bridge) so
``UnifiedApp`` becomes a thin adapter. See ``docs/AUDIT_REPORT.md`` §1
"UnifiedApp is a god-object".
"""

from __future__ import annotations

import hashlib
import itertools
import json
import os
import re
import shutil
import sys
import tempfile
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

from src.docx_parser import parse_docx
from src.epub_parser import parse_epub
from src.file_moves import discard, long_path, part_path
from src.launcher_bridge import (
    ChatterboxRunner,
    ProgressEvent,
    resolve_chatterbox_python,
)
from src.ocr_path import is_ocr_available, tesseract_lang_for
from src.pdf_parser import (
    BookMetadata,
    Chapter,
    EmptyPDFError,
    ParsedBook,
    parse_pdf,
    scanned_pages,
    unread_pages_note,
)
from src.tts_base import get_engine
from src.tts_chunking import read_text_file


# ---------------------------------------------------------------------------
# Book loading
# ---------------------------------------------------------------------------


def _is_plain_utf8(path: str | Path) -> bool:
    data = Path(path).read_bytes()
    try:
        return not data.decode("utf-8").startswith("\ufeff")
    except UnicodeDecodeError:
        return False


def parse_book(
    file_path: str,
    *,
    ocr_language: str = "",
    ocr_cache_dir: Path | None = None,
    ocr: bool = True,
    ocr_max_pages: int | None = None,
) -> ParsedBook:
    """Route a book-shaped file to the right parser by extension.

    ``.pdf``  -> :func:`src.pdf_parser.parse_pdf`
    ``.epub`` -> :func:`src.epub_parser.parse_epub`
    ``.docx`` -> :func:`src.docx_parser.parse_docx`
    ``.txt``  -> read UTF-8, wrap as a single-chapter ParsedBook

    Keeping the dispatcher in one place means every call site (conversion,
    preview, disk-space estimate) stays in sync when new formats are added.

    ``ocr_language`` is the Tesseract code (e.g. ``"fin"`` / ``"eng"``)
    forwarded to ``parse_pdf`` for scanned-PDF fallback. Use
    ``src.ocr_path.tesseract_lang_for(cfg.language)`` to derive it from
    the TTS book language at the boundary. EPUB / TXT ignore it.
    ``ocr=False`` skips OCR, which can take minutes: use it for estimates and
    on the UI thread. ``ocr_max_pages`` limits it to the first scanned pages.
    """
    ext = Path(file_path).suffix.lower()
    if ext == ".pdf":
        return parse_pdf(
            file_path,
            ocr_language=ocr_language,
            ocr_cache_dir=ocr_cache_dir,
            ocr=ocr,
            ocr_max_pages=ocr_max_pages,
        )
    if ext == ".epub":
        return parse_epub(file_path)
    if ext == ".docx":
        return parse_docx(file_path)
    if ext == ".txt":
        text = read_text_file(file_path)
        meta = BookMetadata(
            title=Path(file_path).stem.replace("_", " ").title(),
            author="",
            subject="",
            num_pages=1,
            file_path=str(file_path),
        )
        chapter = Chapter(
            title=meta.title or "Text",
            content=text,
            page_start=1,
            page_end=1,
            index=0,
        )
        return ParsedBook(metadata=meta, chapters=[chapter])
    # Unknown extension — default to PDF so legacy call sites still raise
    # the familiar error message.
    return parse_pdf(
        file_path,
        ocr_language=ocr_language,
        ocr_cache_dir=ocr_cache_dir,
        ocr=ocr,
        ocr_max_pages=ocr_max_pages,
    )


def read_opening(file_path: str, ocr_language: str = "") -> str:
    """The text a preview needs. Of a scanned book only the first pages are
    read: the whole of it takes minutes, for a few spoken sentences."""
    try:
        text = parse_book(file_path, ocr=False).full_text
    except EmptyPDFError:
        text = ""
    if len(text.strip()) < 200 and needs_ocr(file_path):
        text = parse_book(file_path, ocr_language=ocr_language,
                          ocr_max_pages=5).full_text
    return text


# ---------------------------------------------------------------------------
# Output-path derivation
# ---------------------------------------------------------------------------


def default_output_dir() -> Path:
    """Return the default folder where generated MP3s go.

    Installed (frozen) mode: next to the running ``.exe`` (install root).
    Dev mode: ``./.local/audiobooks/`` under the current working directory.

    The two modes are kept deliberately different: frozen builds drop
    output next to the installed .exe so non-technical users find their
    audiobooks in the place they expect, while dev work stays inside the
    repo's gitignored ``.local/`` tree so nothing escapes into the
    developer's Documents folder or the repo root.
    """
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path.cwd() / ".local" / "audiobooks"


def suggest_output_path(
    input_mode: str,
    pdf_path: str | None,
    out_dir: Path | None = None,
) -> str:
    """Return a default output path for a conversion.

    Every path lands inside ``out_dir`` (or :func:`default_output_dir`
    when ``out_dir`` is ``None``). Never sibling-to-input, never at the
    repo root — the canonical output directory is the single source of
    truth for where generated material goes.

    - ``input_mode == "pdf"`` with a path: ``<out_dir>/<book-stem>.mp3``
      (``book.pdf`` -> ``<out_dir>/book.mp3``). Keeps the book-stem
      naming so users can tell which book produced the MP3; loses the
      original parent directory.
    - Otherwise (text-paste mode or no path): auto-increment
      ``texttospeech_1.mp3``, ``texttospeech_2.mp3``, ... inside ``out_dir``.

    The auto-increment scan stops at the first free slot — it does not
    skip gaps. So if ``texttospeech_3.mp3`` exists but ``_2`` doesn't, the
    caller gets ``_1`` back (or ``_2`` if ``_1`` also exists).

    The helper creates the output directory when it doesn't exist so the
    caller can immediately write to the returned path.
    """
    base_dir = out_dir if out_dir is not None else default_output_dir()
    base_dir.mkdir(parents=True, exist_ok=True)
    if input_mode == "pdf" and pdf_path:
        # Windows stops at 259 characters; players and this app's own Preview
        # cannot open a longer path. Room for "_sample", a number and ".mp3".
        room = max(24, 259 - len(os.path.abspath(base_dir)) - 1 - 16)
        stem = Path(pdf_path).stem
        if len(stem) > room:
            # Two volumes may differ only at the end that is cut off.
            mark = hashlib.sha256(
                stem.encode("utf-8", "surrogatepass")).hexdigest()[:8]
            stem = f"{stem[:room - 9].rstrip(' .')}_{mark}"
        return str(base_dir / f"{stem}.mp3")
    n = 1
    while True:
        candidate = base_dir / f"texttospeech_{n}.mp3"
        if not candidate.exists():
            return str(candidate)
        n += 1


def can_write_to(folder: str | Path) -> bool:
    """True when a file can be created in *folder* (made if missing)."""
    # Not tempfile: on Windows it takes "access denied" for a name that is in
    # use and tries the next one, two thousand million times.
    probe = os.path.join(folder, f".abm_{uuid.uuid4().hex}.tmp")
    try:
        os.makedirs(folder, exist_ok=True)
        with open(probe, "xb"):
            pass
    except OSError:
        return False
    try:
        os.unlink(probe)
    except OSError:
        pass  # files may be made here but not deleted
    return True


# Kept in a folder of chapter MP3s until the last one is made: what the folder
# is of, and which files are finished.
UNFINISHED_FILE = ".abm_unfinished.json"


def _read_unfinished(folder: Path) -> dict:
    try:
        record = json.loads((folder / UNFINISHED_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return record if isinstance(record, dict) else {}


def _write_unfinished(
    folder: Path, digest: str, made: list[str], older: list[str] | None = None,
    book: str = "",
) -> None:
    """*made* are the files of this audiobook, *older* those that earlier runs
    of the same *book* with other settings left and that are still to be
    replaced."""
    path = folder / UNFINISHED_FILE
    part = part_path(path)
    try:
        part.write_text(json.dumps(
            {"digest": digest, "book": book, "made": made, "older": older or []}),
                        encoding="utf-8")
        os.replace(part, path)
    except OSError:
        discard(part)  # the next try then makes the chapters again


# Stays in a finished folder: which book it is, and its files.
FINISHED_FILE = ".abm_finished.json"


def _book_mark(book: str) -> Optional[list[int]]:
    """Changes when the file *book* is written again."""
    try:
        info = os.stat(book)
    except OSError:
        return None
    return [info.st_size, info.st_mtime_ns]


def finished_files(folder: Path, book: str) -> list[str]:
    """The files of the audiobook of *book* that was finished in *folder*."""
    try:
        record = json.loads((folder / FINISHED_FILE).read_text(encoding="utf-8"))
        if (record["book"] == os.path.normcase(os.path.abspath(book))
                and record["mark"] and record["mark"] == _book_mark(book)):
            return [str(name) for name in record["files"]]
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return []


def _name_lock(path: str | Path):
    """A lock on an output name, so that two windows never pick the same."""
    from src.process_lock import single_ml_subprocess_lock

    key = os.path.normcase(os.path.abspath(path)).encode("utf-8")
    return single_ml_subprocess_lock(
        "abm_out_" + hashlib.sha256(key).hexdigest()[:20])


def open_chapters_dir(output_path: str, digest: str):
    """Pick the folder for a one-MP3-per-chapter run planned as *output_path*.

    ``<dir>/book.mp3`` becomes ``<dir>/book_chapters``, or
    ``<dir>/book_chapters_2`` and so on when that folder already has something
    in it, so two runs never mix. The folder of an unfinished run with the
    same *digest* (text, voice and speed) comes first: that run goes on there.
    Plain ``<dir>/book`` is the Chatterbox runner's own folder, where it writes
    chapter files with the same names.

    Returns ``(folder, lock)``; release the lock after the run.
    """
    from src.process_lock import LockHeld

    planned = Path(output_path)
    base = planned.with_name(f"{planned.stem}_chapters")
    unfinished, free = [], []
    for n in itertools.count(1):
        folder = base if n == 1 else base.with_name(f"{base.name}_{n}")
        if not folder.exists():
            free.append(folder)
            if len(free) >= 100:
                break
        elif folder.is_dir():
            if _read_unfinished(folder).get("digest") == digest:
                unfinished.append(folder)
            elif all(p.name in (UNFINISHED_FILE, FINISHED_FILE)
                     for p in folder.iterdir()):
                free.append(folder)
    for folder in unfinished + free:
        try:
            return folder, _name_lock(folder).acquire()
        except LockHeld:
            pass
    return free[0], None  # the temp folder cannot be written to


# The names suggest_output_path makes for pasted text. Any other number at the
# end of a name is the book's own: "Saga_1" is volume one, not take one.
_OWN_COUNTER_RE = re.compile(r"^(texttospeech)_(\d+)$")


def _numbered_names(output_path: str):
    """*output_path*, then its numbered variants, without end."""
    target = Path(output_path)
    match = _OWN_COUNTER_RE.match(target.stem)
    base, n = (match[1], int(match[2])) if match else (target.stem, 1)
    yield output_path
    while True:
        n += 1
        yield str(target.parent / f"{base}_{n}{target.suffix or '.mp3'}")


def reserve_output_path(output_path: str):
    """Pick the first free name from *output_path* on, and hold it.

    Returns ``(path, lock)``. The file is written at the end of the run, so
    without the lock two windows would pick the same name and the later one
    would replace the other's audiobook. Release the lock after the run.
    """
    from src.process_lock import LockHeld

    free = (p for p in _numbered_names(output_path)
            if not os.path.exists(long_path(p)))
    first = None
    for path in itertools.islice(free, 100):
        first = first or path
        try:
            return path, _name_lock(path).acquire()
        except LockHeld:
            pass
    return first, None  # the temp folder cannot be written to


def next_available_numbered_path(output_path: str) -> str:
    """*output_path*, or its first numbered variant that does not exist.

    - ``texttospeech_3.mp3`` (exists) -> ``texttospeech_4.mp3``
    - ``book.mp3`` (exists)           -> ``book_2.mp3``
    - ``Saga_1.mp3`` (exists)         -> ``Saga_1_2.mp3``, never the name of
      the next volume
    """
    return next(p for p in _numbered_names(output_path)
                if not os.path.exists(long_path(p)))


# In a Chatterbox work folder: the MP3 that was copied to its Save to name.
_DELIVERED_FILE = ".delivered.json"


def _same_file_mark(path: Path) -> list:
    stat = path.stat()
    return [path.name, stat.st_size, stat.st_mtime_ns]


def note_delivered(source: str | Path) -> None:
    """Remember that the finished *source* is also under its Save to name."""
    source = Path(source)
    try:
        (source.parent / _DELIVERED_FILE).write_text(
            json.dumps(_same_file_mark(source)), encoding="utf-8")
    except OSError:
        pass


def keep_undelivered(work: Path, name: str) -> Optional[Path]:
    """Save a finished audiobook that exists only in the folder *work*.

    A new run replaces the MP3s there. Usually each has a copy under its Save
    to name, but versions up to 3.24 made none for some paths, and a full
    drive can stop the copy. Then the MP3 is renamed to
    ``<name>_earlier.mp3`` next to *work*. Returns that name, or None.
    """
    try:
        state = json.loads((work / ".progress.json").read_text(encoding="utf-8"))
        chapters = state["completed_chapters"]
        parts = [work / part for chapter in chapters
                 for part in chapter.get("parts") or [chapter["mp3"]]]
        source = work / "00_full.mp3"
        if not source.is_file():
            if (len(parts) != 1 or state.get("interrupted")
                    or state.get("total_chapters", 1) != 1):
                return None
            source = parts[0]
        mark = _same_file_mark(source)
        # Written by a run that was cut off half way: the chapters are all
        # there, and longer.
        if mark[1] < 0.9 * sum(p.stat().st_size for p in parts if p.is_file()):
            return None
        try:
            if json.loads((work / _DELIVERED_FILE).read_text("utf-8")) == mark:
                return None
        except (OSError, ValueError):
            pass
        if any(p.stat().st_size == mark[1] for p in work.parent.glob("*.mp3")):
            return None  # that is its copy
        kept = Path(next_available_numbered_path(
            str(work.parent / f"{name}_earlier.mp3")))
        os.replace(source, kept)
        return kept
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def _earlier_output_dirs(out_dir: Path, default_dir: Path) -> list[str]:
    """Where finished parts of a book may lie, other than in *out_dir*.

    Also remembers *out_dir* for the next time. The user may pick another
    folder in the middle of a book, for example because the drive is full.
    """
    from src.app_config import CONFIG_DIR

    record = CONFIG_DIR / "output_folders.json"
    try:
        known = [str(p) for p in json.loads(record.read_text(encoding="utf-8"))]
    except (OSError, ValueError, TypeError):
        known = []
    folders: dict[str, str] = {}
    for folder in [str(out_dir), *known]:
        folders.setdefault(os.path.normcase(folder), folder)
    recent = list(folders.values())[:8]
    if recent != known:
        try:
            CONFIG_DIR.mkdir(parents=True, exist_ok=True)
            record.write_text(json.dumps(recent), encoding="utf-8")
        except OSError:
            pass
    default = os.path.normcase(default_dir)
    return [str(default_dir),
            *(p for p in recent[1:] if os.path.normcase(p) != default)]


# ---------------------------------------------------------------------------
# In-process synthesis (Edge, Piper, VoxCPM, ...)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class InprocessRequest:
    """Everything needed to run one in-process synthesis job.

    The GUI captures widget state on the main thread and freezes it into
    a request before handing the work to a background thread. That keeps
    tkinter widgets from being read off-thread.
    """

    engine_id: str
    language: str
    input_mode: str  # "pdf" or "text"
    output_path: Optional[str] = None
    voice_id: Optional[str] = None
    pdf_path: Optional[str] = None
    input_text: Optional[str] = None
    reference_audio: Optional[str] = None
    voice_description: Optional[str] = None
    output_mode: str = "single"
    """'single' — one combined MP3 at ``output_path``.
    'per-chapter' — one MP3 per chapter; ``output_path`` is the
    directory that receives ``01_<chapter>.mp3``, ``02_...``, etc.
    """
    pick_folder: bool = False
    """Per chapter only: ``output_path`` is the planned MP3, and the folder is
    chosen next to it (see open_chapters_dir)."""
    fresh: bool = False
    """Make everything again, also what an earlier, broken-off run finished."""
    book: Optional[ParsedBook] = None
    """The book of ``pdf_path`` when the caller has read it already."""
    rate: Optional[str] = None
    """Speed adjustment in edge-tts notation (e.g. '-25%', '+0%', '+25%',
    '+50%'). None means use the engine default."""


EventSink = Callable[[ProgressEvent], None]
"""Callable that receives each ProgressEvent. The GUI wires this to its
``queue.Queue.put``; tests wire it to a list append."""


def untitled_chapter(language: str) -> str:
    """Name for the text before a book's first heading."""
    return "Alku" if language == "fi" else "Beginning"


class SynthesisCancelled(Exception):
    """The user pressed Cancel. Raised between two chunks."""


def run_inprocess_synthesis(
    request: InprocessRequest,
    on_event: EventSink,
    is_cancelled: Callable[[], bool] = lambda: False,
) -> None:
    """Run a TTS synthesis job in-process, emitting ``ProgressEvent``s.

    This is the GUI-free core of what used to live on
    ``UnifiedApp._run_inprocess``. Designed to run on a background thread
    (the engine's ``synthesize()`` can block for minutes); events are
    emitted via the callable so the host doesn't need to know whether
    the consumer is a tkinter queue, a test list, or a future CLI.

    Events emitted (``kind`` values):
      - ``log``   — status updates ("Reading input...", "Synthesizing...")
      - ``chunk`` — per-chunk progress (``total_done`` / ``total_chunks``)
      - ``done``  — final success with ``output_path`` on the event
      - ``error`` — any exception, with the message on ``raw_line``
      - ``cancelled`` — *is_cancelled* returned true; asked at every chunk

    All exceptions are caught and converted to an error event — callers
    never see an unhandled throw, which matches the previous GUI
    behavior where the worker thread always posted an error event.
    """
    def stop_if_cancelled() -> None:
        if is_cancelled():
            raise SynthesisCancelled

    last_note = ""

    def tell_note(total: int, msg: str) -> bool:
        """Pass on a message that counts no chunks, such as a voice download.
        It comes twice a second, so only when its text has changed."""
        nonlocal last_note
        if total or not msg:
            return False
        if msg != last_note:
            last_note = msg
            on_event(ProgressEvent(kind="log", raw_line=msg))
        return True

    from src.tts_engine import make_again

    folder_lock = None
    # Before the book is read: a change during the run makes it another book.
    mark = _book_mark(request.pdf_path) if request.pdf_path else None
    again = make_again.set(request.fresh)
    try:
        engine = get_engine(request.engine_id)
        if engine is None:
            raise RuntimeError(f"Engine '{request.engine_id}' not found.")

        on_event(ProgressEvent(kind="log", raw_line="Reading input..."))

        if request.input_mode == "pdf":
            if request.pdf_path is None:
                raise ValueError("pdf input_mode requires pdf_path.")
            book = request.book or parse_book(
                request.pdf_path,
                ocr_language=tesseract_lang_for(request.language),
            )
            text = book.full_text
            if book.unread_pages:
                on_event(ProgressEvent(
                    kind="log", raw_line=unread_pages_note(book.unread_pages)))
        else:
            book = None
            text = request.input_text or ""

        if not text:
            raise ValueError("No text to synthesize.")

        voice_id = request.voice_id
        if voice_id is None:
            voice_id = engine.default_voice(request.language)
            if voice_id is None:
                raise RuntimeError(
                    "No voice available for the selected language."
                )

        stop_if_cancelled()
        on_event(ProgressEvent(
            kind="log",
            raw_line=f"Synthesizing ({len(text)} chars)...",
        ))

        if request.output_mode == "per-chapter":
            # Per-chapter path: synthesize each chapter as its own MP3.
            # output_path is treated as a directory.
            # Build chapter list: use the parsed book's chapters when
            # available; fall back to a single synthetic chapter so the
            # per-chapter path works for plain-text input_mode too.
            if book is not None and book.chapters:
                chapters = [(ch.title or untitled_chapter(request.language),
                             ch.content) for ch in book.chapters]
            else:
                chapters = [("Track 1", text)]

            from src.tts_engine import NothingToSpeakError

            digest = _chapters_digest(request, voice_id, chapters)
            planned = request.output_path or str(default_output_dir() / "chapters")
            if request.pick_folder:
                out_dir, folder_lock = open_chapters_dir(planned, digest)
                on_event(ProgressEvent(kind="log", raw_line=f"Output: {out_dir}"))
            else:
                out_dir = Path(planned)
            out_dir.mkdir(parents=True, exist_ok=True)
            before = {} if request.fresh else _read_unfinished(out_dir)
            made = [str(name) for name in before.get("made") or []]
            older = [str(name) for name in before.get("older") or []]
            source = (os.path.normcase(os.path.abspath(request.pdf_path))
                      if request.pdf_path else "")
            if before.get("digest") != digest:
                # The same book in another voice, speed or text. Files of
                # another book in this folder are none of our business.
                same_book = source and before.get("book") == source
                made, older = [], older + made if same_book else []
            _write_unfinished(out_dir, digest, made, older, source)

            chapter_total = len(chapters)
            # As many digits as the last number has, or players sort 100
            # before 11.
            width = max(2, len(str(chapter_total)))
            # Windows stops at 259 characters: number, "_", title, ".mp3".
            room = 259 - len(os.path.abspath(out_dir)) - 1 - width - 1 - 4
            saved = 0
            for idx, (title, content) in enumerate(chapters):
                safe_title = "".join(
                    c if c.isalnum() or c in " -_" else "_" for c in title
                )[:max(8, min(80, room))].strip()
                out_path = out_dir / f"{idx + 1:0{width}d}_{safe_title}.mp3"

                on_event(ProgressEvent(
                    kind="chapter_start",
                    raw_line=f"Chapter {idx + 1}/{chapter_total}: {title}",
                    chapter_idx=idx,
                    chapter_total=chapter_total,
                ))

                if out_path.name in made and out_path.is_file():
                    saved += 1
                    on_event(ProgressEvent(
                        kind="chapter_done",
                        output_path=str(out_path),
                        raw_line=f"Chapter {idx + 1} was made earlier: {out_path}",
                        chapter_idx=idx,
                        chapter_total=chapter_total,
                    ))
                    continue

                def progress_cb(
                    current: int, total: int, msg: str = "",
                    _idx: int = idx, _chapter_total: int = chapter_total,
                ) -> None:
                    stop_if_cancelled()
                    if tell_note(total, msg):
                        return
                    on_event(ProgressEvent(
                        kind="chunk",
                        total_done=current,
                        total_chunks=total,
                        raw_line=msg or f"Chunk {current}/{total}",
                        chapter_idx=_idx,
                        chapter_total=_chapter_total,
                    ))

                # A chapter that is only "* * *" or an ISBN has nothing to
                # read. It must not end the book for the chapters after it.
                try:
                    if not any(c.isalnum() for c in content):
                        raise NothingToSpeakError(content)
                    engine.synthesize(
                        text=content,
                        output_path=str(out_path),
                        voice_id=voice_id,
                        language=request.language,
                        progress_cb=progress_cb,
                        reference_audio=request.reference_audio,
                        voice_description=request.voice_description,
                        rate=request.rate,
                    )
                except NothingToSpeakError:
                    on_event(ProgressEvent(
                        kind="log",
                        raw_line=f"Skipped chapter {idx + 1}: nothing to read "
                                 f"aloud in it ({title})",
                    ))
                    continue
                saved += 1
                made.append(out_path.name)
                _remove_other_takes(out_dir, out_path.name, older)
                _write_unfinished(out_dir, digest, made, older, source)

                on_event(ProgressEvent(
                    kind="chapter_done",
                    output_path=str(out_path),
                    raw_line=f"Saved chapter {idx + 1}: {out_path}",
                    chapter_idx=idx,
                    chapter_total=chapter_total,
                ))

            if source and made:
                try:
                    (out_dir / FINISHED_FILE).write_text(
                        json.dumps({"book": source, "files": made,
                                    "mark": mark}),
                        encoding="utf-8")
                except OSError:
                    pass
            discard(out_dir / UNFINISHED_FILE)
            if not saved:
                raise ValueError("No text to synthesize.")
            on_event(ProgressEvent(
                kind="done",
                output_path=str(out_dir),
                raw_line=f"Saved: {out_dir} ({saved} chapters)",
            ))

        else:
            # Single-file path (default).
            out = (
                Path(request.output_path)
                if request.output_path
                else default_output_dir() / "output.mp3"
            )
            out.parent.mkdir(parents=True, exist_ok=True)

            def progress_cb(current: int, total: int, msg: str = "") -> None:  # type: ignore[misc]
                stop_if_cancelled()
                if tell_note(total, msg):
                    return
                on_event(ProgressEvent(
                    kind="chunk",
                    total_done=current,
                    total_chunks=total,
                    raw_line=msg or f"Chunk {current}/{total}",
                ))

            engine.synthesize(
                text=text,
                output_path=str(out),
                voice_id=voice_id,
                language=request.language,
                progress_cb=progress_cb,
                reference_audio=request.reference_audio,
                voice_description=request.voice_description,
                rate=request.rate,
            )

            on_event(ProgressEvent(
                kind="done",
                output_path=str(out),
                raw_line=f"Saved: {out}",
            ))

    except SynthesisCancelled:
        on_event(ProgressEvent(kind="cancelled", raw_line="Cancelled."))
    except Exception as exc:
        on_event(ProgressEvent(kind="error", raw_line=str(exc)))
    finally:
        make_again.reset(again)
        if folder_lock is not None:
            folder_lock.release()


def _remove_other_takes(folder: Path, name: str, older: list[str]) -> None:
    """Delete the older file of the chapter just saved as *name*.

    *older* is what unfinished runs with other settings made. Any other file
    is the user's own, whatever it is called.
    """
    number = name.split("_")[0]
    for old in older:
        # "01_ALKU.mp3" and "01_Alku.mp3" are one file on Windows and macOS.
        if (old.startswith(f"{number}_") and Path(old).name == old
                and os.path.normcase(old) != os.path.normcase(name)
                and not _same_file(folder / old, folder / name)):
            discard(folder / old)


def _same_file(a: Path, b: Path) -> bool:
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


def _chapters_digest(
    request: InprocessRequest, voice_id: str, chapters: list[tuple[str, str]],
) -> str:
    """What makes two runs the same audiobook. The version belongs to it: an
    update can read the same text in another way."""
    from src.auto_updater import APP_VERSION
    from src.job_state import file_sha256

    return hashlib.sha256(json.dumps([
        APP_VERSION, request.engine_id, voice_id, request.language, request.rate,
        file_sha256(request.reference_audio), request.voice_description, chapters,
    ]).encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Chatterbox subprocess (out-of-process engine)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ChatterboxRequest:
    """Frozen state needed to build a Chatterbox subprocess runner.

    Mirrors :class:`InprocessRequest` for the subprocess path. The GUI
    reads widgets on the main thread, freezes them here, then hands the
    request to :func:`build_chatterbox_runner` which does the tempfile
    + argv assembly.
    """

    input_mode: str  # "pdf" or "text"
    pdf_path: Optional[str] = None  # file on "pdf" mode (pdf/epub/docx/txt)
    input_text: Optional[str] = None  # raw text on "text" mode
    text_override: Optional[str] = None  # sample snippet — wins over the others
    output_basename_override: Optional[str] = None  # tempfile stem for samples
    output_path_hint: Optional[str] = None  # chosen MP3 path; parent = out_dir
    reference_audio: Optional[str] = None
    chunk_chars: int = 300  # only passed to CLI when != default
    language: str = "fi"
    voice_pack_path: Optional[str] = None  # pack root dir for --voice-pack
    fresh: bool = False  # make every chunk again (--no-resume)


class ChatterboxBuildError(Exception):
    """Raised when a ChatterboxRequest can't be turned into a runnable subprocess.

    The ``kind`` attribute is a machine-readable key the GUI translates via
    ``self._s(kind)``. Known kinds:

      - ``no_pdf``: input_mode=="pdf" but pdf_path is missing
      - ``no_text``: input_mode=="text" but the text is empty/blank
      - ``chatterbox_venv_missing``: chatterbox venv or runner script not found
      - ``docx_parse_failed`` / ``epub_parse_failed``: the input could not be
        parsed to text
      - ``ocr_failed``: OCR found no text in a scanned PDF
    """

    def __init__(self, kind: str) -> None:
        super().__init__(kind)
        self.kind = kind


@dataclass
class ChatterboxPlan:
    """Result of a successful :func:`build_chatterbox_runner` call.

    The runner is ready to ``start()``. ``out_dir`` and ``input_label``
    are exposed so the GUI can log them before launching.

    ``cleanup_files`` lists temp files created during build (e.g. the
    ``--text-file`` tempfile materialised from a ``text_override`` or
    raw ``input_text`` request). The subprocess reads those files
    asynchronously, so they must outlive ``build_chatterbox_runner``
    — delete them only after the runner has finished (either via
    ``cleanup()`` in a ``finally`` block around the runner lifecycle,
    or by calling ``cleanup()`` on the ``failed`` event path).
    """

    runner: ChatterboxRunner
    out_dir: Path
    input_label: str
    cleanup_files: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)  # log lines for the user
    # A sample's whole work folder. Clear the list to keep it.
    cleanup_dirs: list[str] = field(default_factory=list)

    def cleanup(self) -> None:
        """Delete every path in :attr:`cleanup_files`, swallowing errors.

        Safe to call more than once — on the second call the list is
        already empty and the unlink loop is a no-op. Missing files and
        permission errors are ignored because the goal is "don't leak"
        not "verify deletion": a user who deleted the tempfile by hand
        should not trigger a second failure on top of whatever brought
        the runner down.
        """
        while self.cleanup_files:
            _remove_temp_file(self.cleanup_files.pop())
        while self.cleanup_dirs:
            shutil.rmtree(self.cleanup_dirs.pop(), ignore_errors=True)


_RUN_TEXT_ROOT = "audiobookmaker-text"


def _write_run_text(name: str, text: str) -> str:
    """Write *text* to ``<temp>/audiobookmaker-text/<fresh folder>/<name>``.

    The runner only uses the file's stem, so *name* carries the identity
    (and with it the cache folder). The folder around it is new for every
    run, so one run's cleanup can never delete the file another run of the
    same document is about to read.
    """
    root = Path(tempfile.gettempdir()) / _RUN_TEXT_ROOT
    root.mkdir(parents=True, exist_ok=True)
    path = Path(tempfile.mkdtemp(prefix="run_", dir=root)) / name
    path.write_text(text, encoding="utf-8", newline="\n")
    return str(path)


def _remove_temp_file(path: str) -> None:
    """Delete a temp file the build made, and the per-run folder around it
    if _write_run_text made one. Errors are ignored."""
    try:
        os.unlink(path)
    except OSError:
        pass
    parent = Path(path).parent
    if parent.parent.name == _RUN_TEXT_ROOT:
        try:
            parent.rmdir()
        except OSError:
            pass


def stable_text_name(source_path: str, text: str) -> str:
    """File name for the text extracted from *source_path* for the runner.

    The runner names its output folder, and with it the chunk cache, after
    this file's stem. A random tempfile name (``tmpk3j9x2ab.txt``) gave every
    run of the same document a new folder, so a resumed or retried run found
    none of the chunks the previous run had finished and started from zero.

    The stem is the document's own name plus a hash of the extracted text:
    the same document with the same text lands in the same folder on every
    run, and a different document with the same name, or an edited one, does
    not. Settings need not be in the name: the runner keys every cached chunk
    by its text, language and voice, so other settings never reuse the wrong
    audio. The folder is a subfolder of the output folder the user chose, so
    that is part of the identity too. See _write_run_text for where the file
    goes.
    """
    import hashlib
    import re

    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]
    stem = re.sub(r"[^\w\- ]+", "_", Path(source_path).stem, flags=re.UNICODE)
    stem = re.sub(r"\s+", " ", stem).strip(" ._")[:40].rstrip(" ._") or "document"
    return f"{stem}_{digest}.txt"


def needs_ocr(path: Optional[str]) -> bool:
    """True for a PDF with scanned pages that this app is able to read.

    :func:`build_chatterbox_runner` then runs OCR, which can take minutes, so
    a GUI must call it on a worker thread.
    """
    return bool(
        path
        and Path(path).suffix.lower() == ".pdf"
        and is_ocr_available()
        and scanned_pages(path)
    )


def build_chatterbox_runner(
    request: ChatterboxRequest,
    runner_script: Path,
    default_out_dir: Path,
) -> ChatterboxPlan:
    """Assemble a ready-to-start Chatterbox subprocess from ``request``.

    Raises :class:`ChatterboxBuildError` on any validation failure — the
    caller catches and maps the ``kind`` to its own i18n layer. This keeps
    the orchestrator free of tkinter / messagebox dependencies.

    Ordering of the input branches matches the pre-extraction GUI code:
    a ``text_override`` always wins (sample flow), otherwise ``input_mode``
    decides which CLI flag the runner gets (``--pdf`` / ``--text-file``). A
    ``.docx`` or ``.epub`` is parsed here and handed over as ``--text-file``:
    a separately-updated runner can lag the GUI and reject newer flags, and
    its Python lacks the EPUB libraries, but every runner version understands
    ``--text-file``.
    """
    pdf_path: Optional[str] = None
    text_path: Optional[str] = None
    parsed_source: Optional[str] = None  # the user's file, for the log label

    # Every tempfile we materialise below gets tracked here so the
    # except-branch can remove them if a later validation step (e.g.
    # "chatterbox_venv_missing") raises. The tempfiles use
    # ``delete=False`` because the subprocess — not this Python process
    # — reads them later; anything that leaves this function successfully
    # is the caller's responsibility to clean up via
    # :meth:`ChatterboxPlan.cleanup`.
    tmp_files: list[str] = []
    tmp_dirs: list[str] = []
    notes: list[str] = []

    try:
        if request.text_override is not None:
            # Sample path: always route the snippet through a temp .txt.
            prefix = (
                f"{request.output_basename_override}_"
                if request.output_basename_override
                else "abm_"
            )
            tmp = tempfile.NamedTemporaryFile(
                mode="w", prefix=prefix, suffix=".txt",
                delete=False, encoding="utf-8",
            )
            tmp.write(request.text_override)
            tmp.close()
            text_path = tmp.name
            tmp_files.append(text_path)
        elif request.input_mode == "pdf":
            if not request.pdf_path:
                raise ChatterboxBuildError("no_pdf")
            ext = Path(request.pdf_path).suffix.lower()
            if ext in (".docx", ".epub"):
                # Parse the file HERE and feed the runner plain text via
                # --text-file, instead of a --docx flag the runner may not
                # understand. The Chatterbox runner ships as a separately
                # updated data file next to the app, so an installed runner
                # can lag the GUI and reject a newer flag outright
                # (field-observed on 3.20.0: "unrecognized arguments:
                # --docx"). --text-file is understood by every runner
                # version, and the GUI always carries the current parser.
                # An .epub goes the same way because the engine's own Python
                # has no EPUB library: every --epub run failed at once.
                # Chatterbox renders a single MP3 regardless of chapter
                # structure, so flattening to text costs nothing on this
                # path — the in-process engines still get full chapters via
                # parse_book.
                try:
                    book = parse_book(request.pdf_path)
                except Exception as exc:
                    raise ChatterboxBuildError(f"{ext[1:]}_parse_failed") from exc
                text_path = _write_run_text(
                    stable_text_name(request.pdf_path, book.full_text),
                    book.full_text,
                )
                tmp_files.append(text_path)
                parsed_source = request.pdf_path
            elif ext == ".txt":
                text_path = request.pdf_path
                if not _is_plain_utf8(text_path):
                    # An installed runner may only know UTF-8 without a BOM.
                    text = read_text_file(text_path)
                    text_path = _write_run_text(
                        stable_text_name(request.pdf_path, text), text)
                    tmp_files.append(text_path)
                    parsed_source = request.pdf_path
            elif needs_ocr(request.pdf_path):
                # The engine's own Python has no OCR. Read the scans here.
                try:
                    book = parse_book(
                        request.pdf_path,
                        ocr_language=tesseract_lang_for(request.language))
                except Exception as exc:
                    raise ChatterboxBuildError("ocr_failed") from exc
                if book.unread_pages:
                    notes.append(unread_pages_note(book.unread_pages))
                text_path = _write_run_text(
                    stable_text_name(request.pdf_path, book.full_text),
                    book.full_text,
                )
                tmp_files.append(text_path)
                parsed_source = request.pdf_path
            else:
                pdf_path = request.pdf_path
        else:
            content = (request.input_text or "").strip()
            if not content:
                raise ChatterboxBuildError("no_text")
            # The runner derives its output root — and therefore its chunk
            # cache — from this file's STEM. A random tempfile name meant the
            # same pasted text landed in a different cache directory on every
            # run, so re-running after a failure re-synthesized everything from
            # scratch while the previous chunks sat orphaned under a name
            # nobody could guess. Naming the file after a digest of its own
            # content makes the same text resolve to the same cache.
            import hashlib

            digest = hashlib.sha256(content.encode("utf-8")).hexdigest()[:16]
            text_path = _write_run_text(f"abm_text_{digest}.txt", content)
            tmp_files.append(text_path)

        python_exe = resolve_chatterbox_python()
        if python_exe is None or not runner_script.exists():
            raise ChatterboxBuildError("chatterbox_venv_missing")

        if request.text_override is not None:
            # The caller copies the finished sample out of here. In the output
            # folder, every sample left a work folder behind.
            tmp_dirs.append(tempfile.mkdtemp(prefix="abm_sample_"))
            out_dir = Path(tmp_dirs[0])
        elif request.output_path_hint:
            out_dir = Path(request.output_path_hint).parent
        else:
            out_dir = default_out_dir
        out_dir = out_dir.resolve()
        out_dir.mkdir(parents=True, exist_ok=True)

        earlier_dirs = [str(default_out_dir)]
        if request.text_override is None:
            earlier_dirs = _earlier_output_dirs(out_dir, default_out_dir)
            if request.pdf_path and (pdf_path or text_path):
                name = Path(request.pdf_path).stem
                work = Path(pdf_path or text_path).stem.rstrip(" .") or "book"
                kept = keep_undelivered(out_dir / work, name)
                if kept is not None:
                    notes.append(f"An earlier audiobook of this file was never "
                                 f"copied out of its work folder. It is now "
                                 f"{kept}")

        extra_args: list[str] = []
        if request.reference_audio:
            extra_args.extend(["--ref-audio", request.reference_audio])
        # Only pass --chunk-chars when it diverges from the runner's default so
        # default runs keep clean logs.
        if request.chunk_chars != 300:
            extra_args.extend(["--chunk-chars", str(request.chunk_chars)])
        if request.voice_pack_path:
            extra_args.extend(["--voice-pack", request.voice_pack_path])
        if request.fresh:
            extra_args.append("--no-resume")  # known to every runner version

        runner = ChatterboxRunner(
            python_exe=str(python_exe),
            script_path=str(runner_script),
            pdf_path=pdf_path,
            text_path=text_path,
            out_dir=str(out_dir),
            extra_args=extra_args,
            language=request.language,
            # The runner looks in these for parts that are finished already.
            # Versions up to 3.24 put every book in the default folder,
            # whatever Save to said.
            extra_env={"ABM_EARLIER_OUTPUT_DIR": "|".join(earlier_dirs)},
        )
    except BaseException:
        # Any failure along the build path (ChatterboxBuildError, OSError
        # from mkdir, etc.) must not leak tempfiles — the caller never
        # receives a ChatterboxPlan so no one else will clean them up.
        for path in tmp_files:
            _remove_temp_file(path)
        for folder in tmp_dirs:
            shutil.rmtree(folder, ignore_errors=True)
        raise

    input_label = pdf_path or parsed_source or text_path or "text"
    return ChatterboxPlan(
        runner=runner,
        out_dir=out_dir,
        input_label=input_label,
        cleanup_files=list(tmp_files),
        notes=notes,
        cleanup_dirs=tmp_dirs,
    )
