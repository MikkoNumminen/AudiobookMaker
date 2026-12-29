"""Scanned pages reach the audiobook, or the user is told which ones do not."""

from __future__ import annotations

import re
import sys
import types
from pathlib import Path

import fitz
import pytest

from src import ocr_path, pdf_parser, synthesis_orchestrator as so
from src.synthesis_orchestrator import (
    ChatterboxBuildError,
    ChatterboxRequest,
    InprocessRequest,
    build_chatterbox_runner,
)

_ROOT = Path(__file__).resolve().parent.parent
_PROSE = "This page has real text that can be read aloud. "


def _pdf(path: Path, *pages: str) -> Path:
    """A PDF whose pages are each "text", "scan" or "blank"."""
    pixmap = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 20, 20), False)
    pixmap.clear_with(200)
    with fitz.open() as doc:
        for kind in pages:
            page = doc.new_page()
            if kind == "text":
                page.insert_textbox(fitz.Rect(50, 50, 500, 700), _PROSE * 5)
            elif kind == "scan":
                page.insert_image(page.rect, pixmap=pixmap)
        doc.save(str(path))
    return path


@pytest.fixture
def ocr(monkeypatch, tmp_path):
    """A stand-in for ocrmypdf that writes text on the pages it is asked for."""
    calls: list[dict] = []

    def run(source, target, **kwargs):
        calls.append(kwargs)
        if run.fails:
            raise RuntimeError("tesseract failed")
        with fitz.open(source) as doc:
            for number in kwargs["pages"].split(","):
                doc[int(number) - 1].insert_textbox(
                    fitz.Rect(50, 50, 500, 700), "Recognised words here. " * 5)
            doc.save(target)

    run.fails = False
    module = types.ModuleType("ocrmypdf")
    module.ocr = run
    monkeypatch.setitem(sys.modules, "ocrmypdf", module)
    monkeypatch.setattr(ocr_path, "is_ocr_available", lambda: True)
    monkeypatch.setattr(so, "is_ocr_available", lambda: True)
    monkeypatch.setattr(ocr_path, "setup_ocr_path", lambda: None)
    monkeypatch.setattr(pdf_parser, "_hide_ocr_console_windows", lambda: None)
    monkeypatch.setattr(pdf_parser.tempfile, "gettempdir", lambda: str(tmp_path))
    return types.SimpleNamespace(calls=calls, run=run)


def test_only_scanned_pages_are_read(ocr, tmp_path):
    path = _pdf(tmp_path / "b.pdf", "text", "blank", "scan", "text", "scan")
    book = pdf_parser.parse_pdf(path, ocr_language="fin")
    assert ocr.calls[0]["pages"] == "3,5"
    assert ocr.calls[0]["language"] == "fin"
    assert ocr.calls[0]["use_threads"] is True
    assert "Recognised words" in book.full_text and book.unread_pages == []


def test_a_blank_page_does_not_start_ocr(ocr, tmp_path):
    pdf_parser.parse_pdf(_pdf(tmp_path / "b.pdf", "text", "blank"))
    assert ocr.calls == []


def test_ocr_false_never_starts_ocr_but_names_the_pages(ocr, tmp_path):
    path = _pdf(tmp_path / "b.pdf", "text", "scan")
    assert pdf_parser.parse_pdf(path, ocr=False).unread_pages == [2]
    assert ocr.calls == []


def test_the_cache_keeps_languages_apart_and_no_half_files(ocr, tmp_path):
    path = _pdf(tmp_path / "b.pdf", "scan")
    pdf_parser.parse_pdf(path, ocr_language="eng")
    pdf_parser.parse_pdf(path, ocr_language="fin")
    pdf_parser.parse_pdf(path, ocr_language="fin")
    assert [c["language"] for c in ocr.calls] == ["eng", "fin"]

    ocr.run.fails = True
    other = _pdf(tmp_path / "c.pdf", "scan", "scan")
    with pytest.raises(pdf_parser.EmptyPDFError):
        pdf_parser.parse_pdf(other)
    assert not list(tmp_path.glob("*.part.pdf"))


@pytest.fixture
def chatterbox(tmp_path, monkeypatch):
    runner = tmp_path / "runner.py"
    runner.write_text("")
    monkeypatch.setattr(so, "resolve_chatterbox_python", lambda: Path(sys.executable))

    def build(path, **kw):
        return build_chatterbox_runner(
            ChatterboxRequest(input_mode="pdf", pdf_path=str(path), **kw),
            runner, tmp_path / "out")
    return build


def test_chatterbox_gets_the_scanned_text(ocr, tmp_path, chatterbox):
    plan = chatterbox(_pdf(tmp_path / "b.pdf", "text", "scan"), language="fi")
    text = Path(plan.runner.text_path).read_text(encoding="utf-8")
    assert "real text" in text and "Recognised words" in text
    assert plan.runner.pdf_path is None and plan.notes == []
    assert ocr.calls[0]["language"] == "fin"
    plan.cleanup()


def test_chatterbox_still_reads_an_ordinary_pdf_itself(ocr, tmp_path, chatterbox):
    path = _pdf(tmp_path / "b.pdf", "text", "blank")
    assert chatterbox(path).runner.pdf_path == str(path)


def test_failed_ocr_keeps_the_readable_pages_and_says_so(ocr, tmp_path, chatterbox):
    ocr.run.fails = True
    plan = chatterbox(_pdf(tmp_path / "b.pdf", "text", "scan"))
    assert "1 page(s)" in plan.notes[0] and plan.notes[0].endswith(": 2")
    plan.cleanup()
    with pytest.raises(ChatterboxBuildError) as err:
        chatterbox(_pdf(tmp_path / "c.pdf", "scan"))
    assert err.value.kind == "ocr_failed"


def test_the_other_engines_get_the_language_and_the_warning(
        ocr, tmp_path, monkeypatch):
    ocr.run.fails = True
    spoken = []
    engine = types.SimpleNamespace(
        default_voice=lambda lang: "v",
        synthesize=lambda **kw: spoken.append(kw["text"]))
    monkeypatch.setattr(so, "get_engine", lambda _id: engine)
    events = []
    so.run_inprocess_synthesis(InprocessRequest(
        engine_id="edge", language="fi", input_mode="pdf",
        pdf_path=str(_pdf(tmp_path / "b.pdf", "text", "scan")),
        output_path=str(tmp_path / "o.mp3")), events.append)
    assert ocr.calls[0]["language"] == "fin"
    assert any(e.raw_line.startswith("[warn] 1 page(s)") for e in events if e.raw_line)
    assert spoken


def test_ocr_runs_off_the_ui_thread_in_the_app():
    """Reading scans takes minutes; the window must stay alive meanwhile."""
    gui = (_ROOT / "src" / "gui_unified.py").read_text(encoding="utf-8")
    calls = re.findall(r"parse_book\([^)]*\)", gui)
    assert calls
    for call in calls:
        assert re.search(r"ocr=False|ocr_language=(lang\b|tesseract_lang_for)",
                         call), call


# --- the bundle ------------------------------------------------------------


@pytest.mark.parametrize("spec", ["audiobookmaker.spec", "audiobookmaker_cli.spec"])
def test_specs_carry_what_ocr_and_piper_import(spec):
    text = (_ROOT / spec).read_text(encoding="utf-8")
    excluded = text[text.index("excludes = ["):]
    excluded = excluded[:excluded.index("\n]")]
    for module in ("rich", "markdown_it", "mdurl", "Pygments", "PIL",
                   "PIL.GifImagePlugin", "PIL.TiffImagePlugin",
                   "PIL.Jpeg2KImagePlugin"):
        assert f"    '{module}'," not in excluded, module
    assert "'numpy._core._exceptions'" in text
    assert "'pil/_imagingcms.'" not in text  # pictures with a colour profile
    assert "collect_all('ocrmypdf')" in text
    # Its plugins must not be both in the archive and on disk.
    assert "datas += _ocr_datas" in text and "datas += _all_ocr" not in text


@pytest.mark.parametrize("spec", ["audiobookmaker.spec", "audiobookmaker_cli.spec"])
def test_ocr_programs_have_a_folder_of_their_own(spec):
    # pygame's libpng, zlib and freetype have the same names as Tesseract's.
    text = (_ROOT / spec).read_text(encoding="utf-8")
    block = text[text.index("_OCR_SRC = os.path.join"):text.index("datas += _all_onnx[0]")]
    assert "'.')" not in block and block.count("'ocr'") >= 4


def test_the_bundled_ocr_folder_is_searched_first(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
    assert ocr_path._candidate_dirs()[0] == str(tmp_path / "ocr")


def test_the_release_build_runs_both_programs():
    text = (_ROOT / ".github/workflows/build-release.yml").read_text(encoding="utf-8")
    assert text.count("--check-bundle") == 2


def test_bundle_check_reports_what_is_missing(tmp_path, monkeypatch):
    from src import bundle_check

    def broken():
        raise ImportError("numpy._core._exceptions")

    out = tmp_path / "r.txt"
    monkeypatch.setattr(bundle_check, "CHECKS", {"a": lambda: None})
    assert bundle_check.run(str(out)) == 0
    monkeypatch.setattr(bundle_check, "CHECKS", {"a": lambda: None, "b": broken})
    assert bundle_check.run(str(out)) == 1
    assert "ok   a" in out.read_text() and "FAIL b" in out.read_text()


def test_the_command_line_converts_a_fully_scanned_pdf(ocr, tmp_path, monkeypatch):
    from src import system_checks
    from src.cli import __main__ as cli, convert

    path = _pdf(tmp_path / "scan.pdf", "scan", "scan")
    monkeypatch.setattr(system_checks, "check_output_disk_space",
                        lambda *a, **k: (True, 9999.0, 1.0))
    started = []
    monkeypatch.setattr(convert, "_run_inprocess",
                        lambda *a, **k: started.append(1) or 0)
    code = cli.main(["convert", str(path), "--engine", "edge",
                     "--output", str(tmp_path / "out.mp3")])
    assert (code, started) == (0, [1])


def test_closing_the_app_deletes_the_running_jobs_pages(tmp_path, monkeypatch):
    from src import pdf_parser

    folder = tmp_path / "ocrmypdf.io.abc"
    folder.mkdir()
    (folder / "000001.png").write_bytes(b"x")
    monkeypatch.setattr(pdf_parser, "_ocr_folder", None)
    pdf_parser._note_ocr_folder(["tesseract", "-l", "fin", folder / "000001.png"])
    pdf_parser.discard_ocr_pages()
    assert folder.exists()  # nothing is being read
    with pdf_parser._OCR_LOCK:
        pdf_parser.discard_ocr_pages()
    assert not folder.exists()
