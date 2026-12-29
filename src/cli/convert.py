"""convert subcommand — PDF/EPUB/TXT/DOCX → MP3.

Usage:
    audiobookmaker convert <input> [flags]

Routes to the correct synthesis path:
- In-process engines (edge, piper, voxcpm): call run_inprocess_synthesis().
- Subprocess engine (chatterbox_grandmom): build a ChatterboxRunner via
  build_chatterbox_runner(), pump its event queue, await completion.

Exit codes:
    0  success
    1  bad input or validation failure
    2  missing dependency (engine not installed, venv missing, ffmpeg absent)
    3  user cancelled (KeyboardInterrupt)
    4  runtime failure (network, GPU, synthesis error)
    5  unexpected internal error
"""

from __future__ import annotations

import argparse
import json as _json
import os
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any, Optional

from src.cli._common import (
    EXIT_BAD_INPUT,
    EXIT_CANCELLED,
    EXIT_INTERNAL,
    EXIT_MISSING_DEP,
    EXIT_OK,
    EXIT_RUNTIME,
    OUTPUT_MODE_CHOICES,
    OVERWRITE_CHOICES,
    SPEED_KEYWORD_TO_RATE,
    STDIN_INPUT_FORMATS,
    add_common_synthesis_flags,
    add_output_mode_flags,
    VOICE_PACK_PREFIX,
    add_synthesis_output_mode_flag,
    cleanup_stdin_tempfile,
    default_language,
    language_problem,
    materialize_stdin_to_tempfile,
    normalize_language,
    normalize_output_mode,
    print_event,
    resolve_str,
    resolve_voice_pack,
    runner_script_path,
    saved_voice,
    validate_input_path,
    is_voice_of,
    missing_module_hint,
)
from src.file_moves import copy_into_place
from src.launcher_bridge import ProgressEvent


def add_parser(subparsers: argparse._SubParsersAction) -> None:
    p = subparsers.add_parser(
        "convert",
        aliases=["c"],
        help="Convert a PDF/EPUB/TXT/DOCX to MP3.",
        description=(
            "Convert a book file (PDF, EPUB, TXT, or DOCX) to an MP3 audiobook.\n\n"
            "Exit codes:\n"
            "  0  success\n"
            "  1  bad input / validation failure\n"
            "  2  missing dependency (engine not installed, ffmpeg missing)\n"
            "  3  user cancelled (Ctrl-C)\n"
            "  4  runtime failure (network, GPU, synthesis error)\n"
            "  5  unexpected internal error\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument(
        "input",
        metavar="INPUT",
        help=(
            "Path to a PDF, EPUB, TXT, or DOCX file, or '-' to read from stdin. "
            "When '-' is used, --input-format must also be provided."
        ),
    )
    add_common_synthesis_flags(p)
    p.add_argument(
        "--input-format",
        metavar="FMT",
        default=None,
        choices=list(STDIN_INPUT_FORMATS),
        help=(
            "File format when reading from stdin ('-'). "
            "Required when INPUT is '-'; not valid otherwise. "
            "Choices: pdf, epub, txt, docx."
        ),
    )
    p.add_argument(
        "--ref-audio",
        metavar="PATH",
        default=None,
        help="Reference audio file for voice-cloning engines.",
    )
    p.add_argument(
        "--voice-pack",
        metavar="PACK",
        default=None,
        help=(
            "Voice pack: the name from 'packs list', or a pack folder "
            "(Chatterbox only). Default: the pack chosen in the app."
        ),
    )
    p.add_argument(
        "--chunk-chars",
        metavar="N",
        type=int,
        default=None,
        help="Characters per synthesis chunk (Chatterbox only; 100 to 450, default: the one set in the app, 300 at first).",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Print what would happen without synthesizing.",
    )
    p.add_argument(
        "--overwrite",
        metavar="MODE",
        choices=list(OVERWRITE_CHOICES),
        default="replace",
        help=(
            "What to do when output already exists. "
            "'replace' (default): overwrite the output file, reuse cached chunks. "
            "'skip': exit 0 immediately if the finished audiobook exists; nothing is "
            "synthesized. Useful in batch loops. "
            "'fresh': make every chunk again instead of reusing cached ones; "
            "overwrite the output file. With one MP3 per chapter, a run that was "
            "cut off goes on after its last finished chapter, unless 'fresh' is "
            "given."
        ),
    )
    add_synthesis_output_mode_flag(p)
    add_output_mode_flags(
        p,
        json_help=(
            "Emit one ProgressEvent per line (NDJSON); "
            "see docs/CLI.md for the event schema."
        ),
        quiet_help=(
            "Suppress progress; print only the final output path "
            "(or directory in per-chapter mode)."
        ),
    )
    p.set_defaults(func=run)


def run(args: argparse.Namespace, *, sample_text: Optional[str] = None) -> int:
    """Run the convert command.

    When ``sample_text`` is provided (called from sample.py), that text
    is used instead of reading and synthesizing the full book.
    """
    json_mode: bool = getattr(args, "json", False)
    quiet: bool = getattr(args, "quiet", False)
    dry_run: bool = getattr(args, "dry_run", False)
    input_format: Optional[str] = getattr(args, "input_format", None)

    raw_input: str = args.input
    stdin_tempfile: Optional[str] = None

    # --input-format is only valid with stdin sentinel.
    if input_format is not None and raw_input != "-":
        print(
            "Error: use --input-format only with '-' (stdin).",
            file=sys.stderr,
        )
        return EXIT_BAD_INPUT

    if raw_input == "-":
        # Stdin sentinel: validate preconditions, then materialize bytes
        # into .local/scratch/ via the shared helper.
        if input_format is None:
            print(
                "Error: --input-format is required when INPUT is '-' (stdin). "
                "Choices: pdf, epub, txt, docx.",
                file=sys.stderr,
            )
            return EXIT_BAD_INPUT
        if sys.stdin.isatty():
            print(
                "Error: stdin is a terminal — pipe data in, or pass a file path.",
                file=sys.stderr,
            )
            return EXIT_BAD_INPUT
        stdin_tempfile, err_code, err_msg = materialize_stdin_to_tempfile(input_format)
        if stdin_tempfile is None:
            print(f"Error: {err_msg}", file=sys.stderr)
            return err_code
        input_path = stdin_tempfile
    else:
        input_path = str(Path(raw_input).expanduser())

    try:
        return _run_inner(
            args,
            input_path=input_path,
            sample_text=sample_text,
            json_mode=json_mode,
            quiet=quiet,
            dry_run=dry_run,
            stdin_tempfile=stdin_tempfile,
        )
    finally:
        cleanup_stdin_tempfile(stdin_tempfile)


def _bad_input(message: str) -> int:
    print(f"Error: {message}", file=sys.stderr)
    return EXIT_BAD_INPUT


def _bad_windows_name(path: str) -> str:
    """Why Windows cannot hold *path*, or "".

    A colon in a name is the worst: everything looks fine, and the audiobook
    goes to a hidden part of an empty file.
    """
    if '"' in path:
        return ("--output has a quotation mark in it. A backslash before the "
                "closing quotation mark hides it; leave the backslash out.")
    rest = os.path.splitdrive(path.removeprefix("\\\\?\\"))[1]
    bad = sorted(set(rest) & set('<>:|?*'))
    if bad:
        return f"Windows does not allow {' '.join(bad)} in a file name: {path}"
    return ""


def _share_made(output_path: str, input_path: str, text: str) -> float:
    """How much of the speech an earlier Chatterbox run of this document left
    on the drive (0..1), so that a second try is not refused for lack of the
    space the first one took."""
    from src.synthesis_orchestrator import stable_text_name
    from src.system_checks import CHATTERBOX_PART_BYTES_PER_CHAR

    made = 0
    for name in {Path(input_path).stem, Path(stable_text_name(input_path, text)).stem}:
        parts = Path(output_path).resolve().parent / name / ".chunks"
        made += sum(f.stat().st_size for f in parts.glob("chunk_*.wav"))
    return min(1.0, made / (CHATTERBOX_PART_BYTES_PER_CHAR * len(text)))


def _is_finished(output_path: str, output_mode: str, input_path: str) -> bool:
    """Is there a finished audiobook at *output_path*?

    A folder of chapters exists from the first chapter on, so there the
    chapters are counted.
    """
    target = Path(output_path)
    if output_mode != "per-chapter":
        return target.is_file() and target.stat().st_size > 0
    if not target.is_dir():
        return False
    try:
        from src.synthesis_orchestrator import (
            UNFINISHED_FILE,
            finished_files,
            parse_book,
        )
        if (target / UNFINISHED_FILE).exists():
            return False
        files = finished_files(target, input_path)
        if files:
            return all((target / name).is_file() for name in files)
        # Made by an older version, which kept no record.
        chapters = parse_book(input_path, ocr=False).chapters
    except Exception:
        return False
    # A chapter without letters or digits makes no file.
    wanted = {i for i, chapter in enumerate(chapters, 1)
              if any(c.isalnum() for c in chapter.content)}
    made = {int(f.name.split("_")[0]) for f in target.glob("*_*.mp3")
            if f.name.split("_")[0].isdecimal() and f.stat().st_size > 0}
    return bool(wanted) and wanted <= made


def _run_inner(
    args: argparse.Namespace,
    *,
    input_path: str,
    sample_text: Optional[str],
    json_mode: bool,
    quiet: bool,
    dry_run: bool,
    stdin_tempfile: Optional[str],
) -> int:
    """Core convert logic; called by run() after stdin materialisation."""
    # Validate input file (skipped for stdin — we just wrote it ourselves).
    if stdin_tempfile is None:
        code, msg = validate_input_path(input_path)
        if code != EXIT_OK:
            print(f"Error: {msg}", file=sys.stderr)
            return code

    # Resolve config and flags. app_config.load() already returns a
    # default UserConfig() on disk / JSON errors, so no outer wrap.
    from src.app_config import load as load_config
    cfg = load_config()

    engine_id = resolve_str(
        getattr(args, "engine", None),
        "AUDIOBOOKMAKER_ENGINE",
        cfg.engine_id,
        "edge",
    )
    language = resolve_str(
        getattr(args, "language", None),
        "AUDIOBOOKMAKER_LANGUAGE",
        cfg.language,
        default_language(),
    )
    language = normalize_language(language)
    voice_id = resolve_str(
        getattr(args, "voice", None),
        "AUDIOBOOKMAKER_VOICE",
        "",
        "",
    ) or None
    speed_keyword = resolve_str(
        getattr(args, "speed", None),
        "AUDIOBOOKMAKER_SPEED",
        "",
        "",
    ) or None
    # Convert the speed keyword to an edge-tts rate string. When the
    # config stores a raw rate string (e.g. "+0%") fall back to that so
    # the GUI-persisted value is honoured even when the user doesn't
    # pass the flag explicitly. sanitize_rate() defends against a
    # malformed config field (e.g. "bogus") which would otherwise be
    # passed straight to the engine and fail mid-synthesis.
    if speed_keyword is not None:
        rate: Optional[str] = SPEED_KEYWORD_TO_RATE.get(speed_keyword)
        if rate is None:
            print(
                f"Error: invalid --speed value '{speed_keyword}'. "
                f"Choose from: {', '.join(SPEED_KEYWORD_TO_RATE)}.",
                file=sys.stderr,
            )
            return EXIT_BAD_INPUT
    else:
        from src.cli._common import sanitize_rate
        raw_cfg_speed = cfg.speed or ""
        rate = sanitize_rate(raw_cfg_speed, default="+0%")
        if raw_cfg_speed and rate != raw_cfg_speed:
            # Config carried something we couldn't parse — warn so the
            # user knows we substituted the default.
            print(
                f"[config] ignoring malformed speed value {raw_cfg_speed!r}; "
                "falling back to '+0%'.",
                file=sys.stderr,
            )
    voice_description = resolve_str(
        getattr(args, "voice_description", None),
        "AUDIOBOOKMAKER_VOICE_DESCRIPTION",
        cfg.voice_description,
        "",
    ) or None
    output_flag_raw = resolve_str(
        getattr(args, "output", None),
        "AUDIOBOOKMAKER_OUTPUT",
        "",
        "",
    ) or None
    if output_flag_raw and sys.platform == "win32":
        if output_flag_raw.endswith('"'):
            # '--output "D:\\My books\\"': the backslash hides the quote.
            output_flag_raw = f"{output_flag_raw[:-1]}\\"
        problem = _bad_windows_name(output_flag_raw)
        if problem:
            return _bad_input(problem)
    output_flag: Optional[str] = (
        os.path.abspath(Path(output_flag_raw).expanduser())
        if output_flag_raw else None)

    # Resolve output_mode: flag > env var > config > built-in default.
    # The config stores "single" / "chapters"; normalise "chapters" to
    # "per-chapter" so the CLI always uses the canonical choice string.
    output_mode = resolve_str(
        getattr(args, "output_mode", None),
        "AUDIOBOOKMAKER_OUTPUT_MODE",
        normalize_output_mode(cfg.output_mode),
        "single",
    )
    # Env var or config could still carry the legacy "chapters" token.
    output_mode = normalize_output_mode(output_mode)
    if output_mode not in OUTPUT_MODE_CHOICES or sample_text is not None:
        output_mode = "single"  # a sample is one file
    mode_was_asked_for = bool(
        getattr(args, "output_mode", None)
        or os.environ.get("AUDIOBOOKMAKER_OUTPUT_MODE"))

    ref_audio_raw: Optional[str] = getattr(args, "ref_audio", None)
    ref_audio: Optional[str] = str(Path(ref_audio_raw).expanduser()) if ref_audio_raw else None
    voice_pack_raw: Optional[str] = getattr(args, "voice_pack", None)
    voice_pack: Optional[str] = None
    if ref_audio and not os.path.isfile(ref_audio):
        return _bad_input(f"reference audio not found: {ref_audio}")
    chunk_chars: Optional[int] = getattr(args, "chunk_chars", None)

    # Resolve overwrite mode (default: replace — preserves legacy behaviour).
    overwrite: str = getattr(args, "overwrite", "replace") or "replace"

    # Look up the engine first: which voice, output and options are possible
    # depends on it, and a dry run should say what a real run would.
    try:
        from src import engine_registry  # noqa: F401
        from src.tts_base import get_engine
        engine = get_engine(engine_id)
    except Exception as exc:
        print(f"Error loading engine registry: {exc}{missing_module_hint(exc)}",
              file=sys.stderr)
        return EXIT_INTERNAL

    if engine is None:
        print(f"Error: unknown engine '{engine_id}'.", file=sys.stderr)
        print("Run 'audiobookmaker engines list' to see available engines.", file=sys.stderr)
        return EXIT_BAD_INPUT

    if chunk_chars is None and engine.uses_subprocess and cfg.chunk_chars != 300:
        chunk_chars = cfg.chunk_chars

    problem = language_problem(engine, language)
    if problem:
        return _bad_input(problem)
    if ref_audio and not engine.supports_voice_cloning:
        return _bad_input(
            f"--ref-audio needs an engine that copies a voice, not '{engine_id}'.")
    voice_was_asked_for = voice_id is not None
    # What the app has saved counts only when the command names no voice. The
    # app's recording comes before its voice, as in the app.
    if not (voice_was_asked_for or voice_pack_raw or ref_audio):
        if (engine.supports_voice_cloning
                and isinstance(cfg.reference_audio, str) and cfg.reference_audio):
            if os.path.isfile(cfg.reference_audio):
                ref_audio = cfg.reference_audio
                print(f"[config] the voice comes from the reference audio saved "
                      f"in the app: {ref_audio}", file=sys.stderr)
            else:
                print(f"[config] the saved reference audio is gone: "
                      f"{cfg.reference_audio}; not using it.", file=sys.stderr)
        voice_id = saved_voice(engine, cfg.voice_id, language)
        if ref_audio and (voice_id or "").startswith(VOICE_PACK_PREFIX):
            voice_id = None
        from src.tts_base import canonical_engine_id
        if (voice_id is None and cfg.voice_id and not ref_audio
                and not cfg.voice_id.startswith(VOICE_PACK_PREFIX)
                and canonical_engine_id(cfg.engine_id) == engine.id
                and not is_voice_of(engine, cfg.voice_id)):
            print(f"[config] '{engine_id}' has no voice '{cfg.voice_id}', which "
                  "is saved as the voice. Using the default voice.",
                  file=sys.stderr)

    if (voice_was_asked_for and engine.uses_subprocess
            and not (voice_id or "").startswith(VOICE_PACK_PREFIX)
            and not is_voice_of(engine, voice_id or "")):
        # The engine itself is never told the voice, and would read the book
        # in its default voice.
        if resolve_voice_pack(voice_id or "", installed=True)[0]:
            voice_id = f"{VOICE_PACK_PREFIX}{voice_id}"
        else:
            own = engine.default_voice(language)
            problem = (f"unknown voice '{voice_id}'. '{engine_id}' has the voice "
                       f"'{own}', and 'packs list' shows the installed voice "
                       "packs.")
            if getattr(args, "voice", None):
                return _bad_input(problem)
            # The variable may name a voice of another engine.
            print(f"[AUDIOBOOKMAKER_VOICE] {problem} Using the default voice.",
                  file=sys.stderr)
            voice_id = None

    if (getattr(args, "ref_audio", None) and not getattr(args, "voice", None)
            and (voice_id or "").startswith(VOICE_PACK_PREFIX)):
        voice_id = None  # from the variable; the recording is the voice

    # A pack comes from the flag, or from the voice chosen in the app.
    if voice_pack_raw and not engine.uses_subprocess:
        return _bad_input(
            f"--voice-pack needs the Chatterbox engine, not '{engine_id}'. "
            "Add --engine chatterbox_grandmom.")
    if not voice_pack_raw and (voice_id or "").startswith(VOICE_PACK_PREFIX):
        voice_pack_raw = (voice_id or "").removeprefix(VOICE_PACK_PREFIX)
        pack_was_asked_for = voice_was_asked_for
    else:
        pack_was_asked_for = True
    if voice_pack_raw:
        voice_pack, problem = resolve_voice_pack(
            voice_pack_raw,
            installed=(voice_id or "").startswith(VOICE_PACK_PREFIX)
            and not getattr(args, "voice_pack", None))
        if voice_pack is None:
            if pack_was_asked_for:
                return _bad_input(problem)
            print(f"[config] the voice saved in the app is gone: {problem} "
                  "Using the default voice.", file=sys.stderr)
            voice_id = None

    if output_mode == "per-chapter" and not engine.supports_per_chapter:
        if mode_was_asked_for:
            return _bad_input(
                f"engine '{engine_id}' does not support per-chapter output. "
                "Use --output-mode single or switch to edge.")
        # The app's saved choice, which only some engines can follow.
        print(f"[config] engine '{engine_id}' makes one MP3, not one per "
              "chapter.", file=sys.stderr)
        output_mode = "single"
    if output_mode == "per-chapter" and output_flag and (
            output_flag.lower().endswith(".mp3") or os.path.isfile(output_flag)):
        if mode_was_asked_for:
            return _bad_input(
                "with --output-mode per-chapter, --output is the folder for the "
                f"chapters, not a file: {output_flag}")
        print("[config] making one MP3, as --output says, not the one per "
              "chapter chosen in the app.", file=sys.stderr)
        output_mode = "single"

    # Resolve output path. The "pdf" mode here means "file-based input —
    # derive the MP3 name from the file stem"; it applies to every file
    # format (pdf/epub/txt/docx), as opposed to "text" paste mode which
    # auto-numbers. The label predates the multi-format input support.
    try:
        from src.synthesis_orchestrator import suggest_output_path
        name = f"{Path(input_path).stem}.mp3"
        if output_flag:
            suggested = name  # the default folder may not be writable
        else:
            folder = None
            if cfg.output_dir:  # Save to in the app
                if os.path.isdir(cfg.output_dir):
                    folder = Path(cfg.output_dir)
                else:
                    print(f"[config] the saved output folder is gone: "
                          f"{cfg.output_dir}; using the default one.",
                          file=sys.stderr)
            suggested = suggest_output_path("pdf", input_path, folder)
        if output_mode == "per-chapter":
            planned = Path(suggested)
            output_path = output_flag or str(
                planned.with_name(f"{planned.stem}_chapters"))
        else:
            if output_flag_raw and output_flag:
                # Checked now: ffmpeg would refuse the name after all the
                # speech has been made.
                target = Path(output_flag)
                # The engine's own work folder for this very MP3 is no wish to
                # put the MP3 inside it.
                if output_flag_raw.endswith(("/", "\\")) or (
                        os.path.isdir(target) and not os.path.isdir(target / ".chunks")):
                    output_flag = str(target / name)
                elif not target.suffix:
                    output_flag = f"{output_flag}.mp3"
                elif target.suffix.lower() != ".mp3":
                    return _bad_input(
                        f"--output must end in .mp3, not '{target.suffix}'.")
            output_path = output_flag or suggested
            if os.path.isdir(output_path):
                return _bad_input(
                    f"{output_path} is a folder. Choose another --output.")
        if sample_text is not None:
            # Override stem to add _sample suffix for the sample subcommand.
            from src.sample_helpers import compute_sample_output_path
            output_path = compute_sample_output_path(output_path)
    except Exception as exc:
        print(f"Error resolving output path: {exc}", file=sys.stderr)
        return EXIT_INTERNAL

    # --overwrite skip: bail out early if the output already exists.
    if overwrite == "skip" and _is_finished(
            output_path, output_mode, input_path):
        if json_mode:
            print(
                _json.dumps({"kind": "skipped", "output_path": output_path}),
                flush=True,
            )
        elif not quiet:
            print(f"Skipped: output already exists: {output_path}", flush=True)
        else:
            print(output_path, flush=True)
        return EXIT_OK

    if dry_run:
        _print_dry_run(
            input_path=input_path,
            engine_id=engine_id,
            language=language,
            voice_id=voice_id,
            output_path=output_path,
            output_mode=output_mode,
            rate=rate,
            voice_description=voice_description,
            ref_audio=ref_audio,
            voice_pack=voice_pack,
            chunk_chars=chunk_chars,
            is_sample=(sample_text is not None),
            json_mode=json_mode,
        )
        try:
            ready = engine.check_status()
        except Exception as exc:
            print(f"Error checking engine status: {exc}", file=sys.stderr)
            return EXIT_INTERNAL
        if not ready.available:
            print(f"Warning: engine '{engine_id}' is not available, so a real "
                  f"run would stop. {ready.reason or ''}".rstrip(),
                  file=sys.stderr)
        return EXIT_OK

    # Disk-space preflight — mirrors the GUI check in gui_unified.py.
    # Skipped on --dry-run (no synthesis, no disk pressure).
    #
    # NOTE on double-parse: the call to parse_book below loads the whole
    # input so we can pass an accurate text_chars to the disk estimator.
    # The actual synthesis path parses the book again. The trade-off is
    # accepted today because the estimate is highly sensitive to
    # text_chars (linear scaling), and a file-size-based heuristic
    # over-estimates by 100x+ on PDF/EPUB. A future optimization could
    # cache the ParsedBook on InprocessRequest to avoid the re-parse.
    try:
        from src.system_checks import check_output_disk_space
    except ImportError as exc:
        # The safety net is gone — make sure the user knows we skipped it.
        print(
            f"[preflight] disk-space check unavailable: {exc}; "
            "proceeding without check.",
            file=sys.stderr,
        )
    else:
        longest: Optional[int] = None  # chapter, for one MP3 per chapter
        made_share = 0.0
        if sample_text is not None:
            text_chars = len(sample_text)
        else:
            try:
                from src.pdf_parser import EmptyPDFError
                from src.synthesis_orchestrator import needs_ocr, parse_book
                try:
                    book = parse_book(input_path, ocr=False)
                    text = book.full_text
                    if output_mode == "per-chapter":
                        longest = max((len(c.content) for c in book.chapters),
                                      default=0)
                except EmptyPDFError:
                    text = ""  # nothing but scans; OCR reads them later
                    if not needs_ocr(input_path):
                        raise
                text_chars = len(text)
                scanned = not text.strip() and needs_ocr(input_path)
            except Exception as exc:
                return _bad_input(f"could not read {input_path}: {exc}")
            if not text.strip() and not scanned:
                return _bad_input(f"there is no text in {input_path}")
            if engine.uses_subprocess and text_chars and overwrite != "fresh":
                made_share = _share_made(output_path, input_path, text)
        if text_chars > 0:
            ok, free_mb, need_mb = check_output_disk_space(
                output_path, text_chars, engine_id,
                made_share=made_share, longest_chapter=longest,
            )
            if not ok:
                print(
                    f"Error: insufficient disk space for {output_path} "
                    "or for the working files in the temporary folder. "
                    f"Free: {free_mb:.0f} MB, required (estimate): {need_mb:.0f} MB. "
                    "Free up space or pass --output to a drive with more free space.",
                    file=sys.stderr,
                )
                return EXIT_MISSING_DEP

    # Check engine availability.
    try:
        status = engine.check_status()
    except Exception as exc:
        print(f"Error checking engine status: {exc}", file=sys.stderr)
        return EXIT_INTERNAL

    if not status.available:
        print(f"Error: engine '{engine_id}' is not available.", file=sys.stderr)
        if status.reason:
            print(f"  Reason: {status.reason}", file=sys.stderr)
        return EXIT_MISSING_DEP

    # Dispatch to the right synthesis path.
    if engine.uses_subprocess:
        return _run_chatterbox(
            args,
            input_path=input_path,
            language=language,
            output_path=output_path,
            ref_audio=ref_audio,
            voice_pack=voice_pack,
            chunk_chars=chunk_chars,
            fresh=(overwrite == "fresh"),
            sample_text=sample_text,
            json_mode=json_mode,
            quiet=quiet,
        )
    else:
        return _run_inprocess(
            args,
            engine_id=engine_id,
            input_path=input_path,
            language=language,
            voice_id=voice_id,
            output_path=output_path,
            output_mode=output_mode,
            ref_audio=ref_audio,
            voice_description=voice_description,
            rate=rate,
            fresh=(overwrite == "fresh"),
            sample_text=sample_text,
            json_mode=json_mode,
            quiet=quiet,
        )


def _run_inprocess(
    args: argparse.Namespace,
    *,
    engine_id: str,
    input_path: str,
    language: str,
    voice_id: Optional[str],
    output_path: str,
    output_mode: str = "single",
    ref_audio: Optional[str],
    voice_description: Optional[str],
    rate: Optional[str],
    fresh: bool = False,
    sample_text: Optional[str],
    json_mode: bool,
    quiet: bool,
) -> int:
    from src.process_lock import BusyMark
    from src.synthesis_orchestrator import InprocessRequest, run_inprocess_synthesis

    if sample_text is not None:
        # Sample path: synthesize the pre-extracted text snippet directly.
        # Per-chapter mode doesn't apply to samples — always single.
        request = InprocessRequest(
            engine_id=engine_id,
            language=language,
            input_mode="text",
            output_path=output_path,
            voice_id=voice_id,
            input_text=sample_text,
            reference_audio=ref_audio,
            voice_description=voice_description,
            rate=rate,
            output_mode="single",
        )
    else:
        request = InprocessRequest(
            engine_id=engine_id,
            language=language,
            input_mode="pdf",
            output_path=output_path,
            voice_id=voice_id,
            pdf_path=input_path,
            reference_audio=ref_audio,
            voice_description=voice_description,
            rate=rate,
            output_mode=output_mode,
            fresh=fresh,
        )

    result_code = EXIT_OK

    def on_event(event):
        nonlocal result_code
        print_event(event, json_mode=json_mode, quiet=quiet)
        if event.kind == "error":
            result_code = EXIT_RUNTIME

    try:
        with BusyMark():
            run_inprocess_synthesis(request, on_event=on_event)
    except KeyboardInterrupt:
        return EXIT_CANCELLED
    except Exception as exc:
        print(f"Unexpected error: {exc}", file=sys.stderr)
        if json_mode:
            print_event(ProgressEvent(kind="error", raw_line=str(exc)),
                        json_mode=True, quiet=quiet)
        return EXIT_INTERNAL

    return result_code


def _run_chatterbox(args: argparse.Namespace, **options: Any) -> int:
    """Run Chatterbox, marked as busy from reading the book to the last copy."""
    from src.process_lock import BusyMark
    with BusyMark():
        return _run_chatterbox_marked(args, **options)


def _run_chatterbox_marked(
    args: argparse.Namespace,
    *,
    input_path: str,
    language: str,
    output_path: str,
    ref_audio: Optional[str],
    voice_pack: Optional[str],
    chunk_chars: Optional[int],
    fresh: bool = False,
    sample_text: Optional[str],
    json_mode: bool,
    quiet: bool,
) -> int:
    """Run the Chatterbox subprocess and put its MP3 at *output_path*."""
    from src.synthesis_orchestrator import (
        ChatterboxBuildError,
        ChatterboxRequest,
        build_chatterbox_runner,
        default_output_dir,
    )

    req = ChatterboxRequest(
        input_mode="pdf",
        pdf_path=input_path,
        text_override=sample_text,
        output_path_hint=output_path,
        reference_audio=ref_audio,
        chunk_chars=chunk_chars or 300,
        language=language,
        voice_pack_path=voice_pack,
        fresh=fresh,
    )

    runner_script = runner_script_path()
    try:
        plan = build_chatterbox_runner(req, runner_script, default_output_dir())
    except ChatterboxBuildError as err:
        kind = err.kind
        messages = {
            "no_pdf": "No input file provided.",
            "no_text": "No text to synthesize.",
            "docx_parse_failed": (
                "Could not read the Word (.docx) file. It may be corrupted "
                "or password-protected."
            ),
            "epub_parse_failed": (
                "Could not read the EPUB file. It may be damaged or "
                "copy-protected."
            ),
            "ocr_failed": "Could not read any text from the scanned PDF.",
            "chatterbox_venv_missing": (
                "Chatterbox virtual environment not found. "
                "Install it via the GUI's Engine settings, or set "
                "CHATTERBOX_PYTHON to the Python interpreter in your "
                "Chatterbox venv."
            ),
        }
        print(f"Error: {messages.get(kind, kind)}", file=sys.stderr)
        return (EXIT_MISSING_DEP if kind == "chatterbox_venv_missing"
                else EXIT_BAD_INPUT)
    except Exception as exc:
        print(f"Error building Chatterbox runner: {exc}", file=sys.stderr)
        return EXIT_INTERNAL

    for note in plan.notes:
        print(note, file=sys.stderr)
    try:
        plan.runner.start()

        final_code = EXIT_OK
        said_error = False
        made: Optional[str] = None  # the runner's own MP3, the last one named
        done_event = None

        def handle(ev) -> None:
            nonlocal final_code, made, done_event, said_error
            if ev.kind in ("chapter_done", "full_done") and ev.output_path:
                made = ev.output_path
            if ev.kind == "error":
                said_error = True
                final_code = EXIT_RUNTIME
            elif ev.kind == "exit" and ev.returncode not in (0, None):
                final_code = EXIT_RUNTIME
            if ev.kind == "done":
                done_event = ev  # told below, with the finished file's path
                return
            print_event(ev, json_mode=json_mode, quiet=quiet)

        while not plan.runner.finished:
            ev = plan.runner.poll_event(timeout=0.1)
            if ev is not None:
                handle(ev)

        # Drain any remaining events.
        while (ev := plan.runner.poll_event(timeout=0.0)) is not None:
            handle(ev)

        plan.runner.join(timeout=5.0)
        def tell_program(message: str) -> None:
            """In JSON mode a failed run ends with an error event."""
            if json_mode:
                print_event(ProgressEvent(kind="error", raw_line=message),
                            json_mode=True, quiet=quiet)

        if final_code != EXIT_OK:
            if quiet:
                for line in plan.runner.tail_lines(15):
                    print(line, file=sys.stderr)
            if not said_error:
                tell_program("The engine stopped before the audiobook was ready.")
            return final_code
        if made is None or done_event is None:
            message = "the engine finished without making an MP3."
            print(f"Error: {message}", file=sys.stderr)
            tell_program(message)
            return EXIT_RUNTIME

        source = Path(made)
        target = Path(output_path).resolve()
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            if source.resolve() != target:
                copy_into_place(source, target)
                from src.synthesis_orchestrator import note_delivered
                note_delivered(source)
        except OSError as exc:
            plan.cleanup_dirs.clear()
            source = getattr(exc, "saved_as", source)
            message = (f"the audiobook is at {source}, but it could not be "
                       f"copied to {output_path}: {exc}")
            print(f"Error: {message}", file=sys.stderr)
            tell_program(message)
            return EXIT_RUNTIME
        print_event(replace(done_event, output_path=output_path),
                    json_mode=json_mode, quiet=quiet)
        return EXIT_OK

    except KeyboardInterrupt:
        print("Cancelling. Finished chunks are kept.", file=sys.stderr)
        plan.runner.cancel()
        try:
            plan.runner.join(timeout=10.0)
        except RuntimeError as exc:
            # plan.runner.join() now surfaces daemon-thread crashes as
            # RuntimeError (launcher_bridge change). During cancel
            # cleanup, a bridge-thread crash is interesting but must not
            # override the user's cancel intent — surface to stderr and
            # still return EXIT_CANCELLED so shell scripts that key off
            # 130 / SIGINT semantics behave as expected.
            print(
                f"Note: chatterbox bridge thread crashed during cancel: {exc}",
                file=sys.stderr,
            )
        return EXIT_CANCELLED
    except Exception as exc:
        print(f"Unexpected error: {exc}", file=sys.stderr)
        if json_mode:
            print_event(ProgressEvent(kind="error", raw_line=str(exc)),
                        json_mode=True, quiet=quiet)
        return EXIT_INTERNAL
    finally:
        plan.cleanup()


def _print_dry_run(
    *,
    input_path: str,
    engine_id: str,
    language: str,
    voice_id: Optional[str],
    output_path: str,
    output_mode: str = "single",
    rate: Optional[str] = None,
    voice_description: Optional[str] = None,
    ref_audio: Optional[str],
    voice_pack: Optional[str],
    chunk_chars: Optional[int],
    is_sample: bool,
    json_mode: bool = False,
) -> None:
    """Print what the conversion would do without running it.

    In ``--json`` mode emits a single JSON object so the dry-run is
    machine-readable for the same callers that consume ``--json`` for
    the real run.
    """
    kind = "sample" if is_sample else "convert"

    if json_mode:
        import json as _json
        obj = {
            "dry_run": True,
            "kind": kind,
            "input": input_path,
            "engine": engine_id,
            "language": language,
            "voice": voice_id,
            "output": output_path,
            "output_mode": output_mode,
            "rate": rate,
            "voice_description": voice_description,
            "ref_audio": ref_audio,
            "voice_pack": voice_pack,
            "chunk_chars": chunk_chars,
        }
        print(_json.dumps(obj), flush=True)
        return

    print(f"dry-run: {kind}")
    print(f"  input:      {input_path}")
    print(f"  engine:     {engine_id}")
    print(f"  language:   {language}")
    print(f"  voice:      {voice_id or '(engine default)'}")
    print(f"  output:     {output_path}")
    print(f"  output-mode: {output_mode}")
    if rate:
        print(f"  rate:       {rate}")
    if voice_description:
        print(f"  voice-desc: {voice_description}")
    if ref_audio:
        print(f"  ref-audio:  {ref_audio}")
    if voice_pack:
        print(f"  voice-pack: {voice_pack}")
    if chunk_chars:
        print(f"  chunk-chars:{chunk_chars}")
