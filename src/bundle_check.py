"""Check that a built app can load the parts that are easy to leave out.

PyInstaller packs what it can see being imported. Twice a module that is only
loaded by name, or was excluded to save space, was missing from releases: the
offline Piper voices and OCR did not work in any installed app, while every
test passed from source. The release build therefore runs the finished
programs with ``--check-bundle <file>`` and stops when a line says FAIL.
"""

from __future__ import annotations

import io
import tempfile
import traceback
from pathlib import Path
from typing import Callable

_OCR_WORD = "AUDIOBOOK"


def _check_piper() -> None:
    import piper.espeakbridge  # noqa: F401  (piper loads it at first use)

    from piper.phonemize_espeak import EspeakPhonemizer

    from src.tts_piper import _espeak_data_dir, _probe_piper_import

    ok, reason = _probe_piper_import()
    if not ok:
        raise RuntimeError(reason)
    if not EspeakPhonemizer(_espeak_data_dir()).phonemize("fi", "talo"):
        raise RuntimeError("espeak-ng said nothing")


def _check_ocr() -> None:
    """Read pages that are only a picture of a word, in both languages.

    In the two forms scanners make that need more than the plain reader: with
    a colour profile, and as JPEG 2000.
    """
    import fitz
    from PIL import Image, ImageCms

    from src.pdf_parser import parse_pdf

    with fitz.open() as doc:
        doc.new_page().insert_text((72, 200), _OCR_WORD, fontsize=48)
        pixmap = doc[0].get_pixmap(dpi=150)
    picture = Image.frombytes("RGB", (pixmap.width, pixmap.height), pixmap.samples)
    profile = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    streams = []
    for form, more in (("JPEG", {"icc_profile": profile}), ("JPEG2000", {})):
        buffer = io.BytesIO()
        picture.save(buffer, form, **more)
        streams.append(buffer.getvalue())
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        scan = Path(folder) / "scan.pdf"
        with fitz.open() as doc:
            for stream in streams:
                page = doc.new_page()
                page.insert_image(page.rect, stream=stream)
            doc.save(str(scan))
        for language in ("eng", "fin"):
            text = parse_pdf(scan, ocr_language=language,
                             ocr_cache_dir=Path(folder)).full_text
            if text.upper().count(_OCR_WORD) != len(streams):
                raise RuntimeError(f"OCR ({language}) read {text!r}")


def _check_books() -> None:
    import src.docx_parser  # noqa: F401
    import src.epub_parser  # noqa: F401


def _check_ffmpeg() -> None:
    from src.ffmpeg_path import get_ffmpeg_exe

    if not get_ffmpeg_exe():
        raise RuntimeError("ffmpeg not found")


CHECKS: dict[str, Callable[[], None]] = {
    "piper": _check_piper,
    "ocr": _check_ocr,
    "epub and docx": _check_books,
    "ffmpeg": _check_ffmpeg,
}


def run(result_file: str) -> int:
    """Run every check, write one line each to *result_file*, 0 if all pass."""
    lines = []
    failed = False
    for name, check in CHECKS.items():
        try:
            check()
            lines.append(f"ok   {name}")
        except Exception:
            failed = True
            lines.append(f"FAIL {name}\n{traceback.format_exc()}")
    Path(result_file).write_text("\n".join(lines) + "\n", encoding="utf-8")
    return 1 if failed else 0
