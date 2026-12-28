"""packs subcommand — manage installed voice packs.

Usage:
    audiobookmaker packs list                  [--json] [--quiet]
    audiobookmaker packs import <dir-or-zip>   [--json] [--quiet]
    audiobookmaker packs export <slug>         [--out FILE] [--json] [--quiet]
    audiobookmaker packs remove <slug>         [--json] [--quiet] [--yes]
    audiobookmaker packs info <slug>           [--json] [--quiet]

Exit codes:
    0  success
    1  bad input (unknown slug, validation failed, missing directory)
    2  voice_pack module unavailable
    5  unexpected internal error
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

from src.process_lock import any_process_busy
from src.cli._common import (
    EXIT_BAD_INPUT,
    EXIT_CANCELLED,
    EXIT_INTERNAL,
    EXIT_MISSING_DEP,
    EXIT_OK,
    EXIT_RUNTIME,
    add_output_mode_flags,
)


def add_parser(subparsers: argparse._SubParsersAction) -> None:
    p = subparsers.add_parser(
        "packs",
        help="Manage installed voice packs.",
        description="List, import, remove, and inspect voice packs.",
    )
    sub = p.add_subparsers(dest="packs_cmd", metavar="CMD")
    sub.required = True

    lst = sub.add_parser("list", help="List installed voice packs.")
    add_output_mode_flags(
        lst,
        json_help=(
            "Emit one pack object per line (NDJSON) with fields: "
            "slug, name, language, tier, path."
        ),
        quiet_help="Print only pack slugs, one per line.",
    )
    lst.set_defaults(func=_run_list)

    imp = sub.add_parser("import", help="Validate and install a voice pack.")
    imp.add_argument(
        "source",
        metavar="SOURCE",
        help="Source pack directory or .abvpack.zip archive.",
    )
    imp.add_argument(
        "--replace",
        action="store_true",
        help="Replace the pack if it is already installed.",
    )
    add_output_mode_flags(
        imp,
        json_help="Emit a single result object with fields: ok, slug, path.",
        quiet_help="Print only the installed path on success.",
    )
    imp.set_defaults(func=_run_import)

    exp = sub.add_parser("export", help="Bundle an installed voice pack into a portable .zip.")
    exp.add_argument("slug", metavar="SLUG", help="Pack slug (folder name).")
    exp.add_argument(
        "--out",
        metavar="FILE",
        default=None,
        help=(
            "Output archive path, or a folder to put it in "
            "(default: <slug>.abvpack.zip in the current directory)."
        ),
    )
    add_output_mode_flags(
        exp,
        json_help="Emit a single result object with fields: ok, slug, path.",
        quiet_help="Print only the written archive path on success.",
    )
    exp.set_defaults(func=_run_export)

    rem = sub.add_parser("remove", help="Delete an installed voice pack.")
    rem.add_argument("slug", metavar="SLUG", help="Pack slug (folder name).")
    rem.add_argument("--yes", action="store_true", default=False, help="Skip confirmation prompt.")
    add_output_mode_flags(
        rem,
        json_help=(
            "Emit a single result object with fields: ok, slug. "
            "Also bypasses the interactive confirmation prompt."
        ),
        quiet_help="Suppress the removal confirmation message.",
    )
    rem.set_defaults(func=_run_remove)

    inf = sub.add_parser("info", help="Print metadata for an installed voice pack.")
    inf.add_argument("slug", metavar="SLUG", help="Pack slug (folder name).")
    add_output_mode_flags(
        inf,
        json_help="Emit a single metadata object (all fields from pack manifest plus slug and path).",
        quiet_help="Print compact metadata (same as default; --quiet is a no-op for this subcommand).",
    )
    inf.set_defaults(func=_run_info)


def run(args: argparse.Namespace) -> int:
    return args.func(args)


def _packs_dir() -> Path:
    """Return ~/.audiobookmaker/voice_packs/."""
    try:
        from src.voice_pack import default_voice_packs_root
        return default_voice_packs_root()
    except Exception:
        return Path.home() / ".audiobookmaker" / "voice_packs"


def _resolve_pack_dir(slug: str) -> Path | None:
    """Resolve <packs_dir>/<slug>, refusing any path that escapes packs_dir.

    The slug comes from user input so it can contain "..", absolute paths,
    or other segments that resolve outside the packs root. Without this
    guard `audiobookmaker packs remove ..` would rmtree the parent of
    voice_packs/. Returns the resolved directory when it is inside
    packs_dir, or None when the path escapes (caller treats None as
    "not found").
    """
    root = _packs_dir().resolve()
    candidate = (root / slug).resolve()
    try:
        candidate.relative_to(root)
    except ValueError:
        return None
    # The candidate also has to be a direct child of root — not the root
    # itself ("." resolves to root) and not a deeper grandchild created
    # by a slug containing path separators.
    if candidate == root or candidate.parent != root:
        return None
    return candidate


def _err(json_mode: bool, msg: str, code: int, *, extra: dict | None = None) -> int:
    if json_mode:
        obj: dict = {"ok": False, "error": msg}
        if extra:
            obj.update(extra)
        print(json.dumps(obj), flush=True)
    else:
        print(f"Error: {msg}", file=sys.stderr)
    return code


def _run_list(args: argparse.Namespace) -> int:
    json_mode: bool = getattr(args, "json", False)
    quiet: bool = getattr(args, "quiet", False)
    try:
        from src.voice_pack import list_packs
    except Exception as exc:
        print(f"Error: voice_pack unavailable: {exc}", file=sys.stderr)
        return EXIT_MISSING_DEP
    try:
        packs = list_packs(_packs_dir())
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return EXIT_INTERNAL
    if json_mode:
        for p in packs:
            print(json.dumps({"slug": p.root.name, "name": p.meta.name,
                               "language": p.meta.language, "tier": p.meta.tier,
                               "path": str(p.root)}), flush=True)
    elif quiet:
        for p in packs:
            print(p.root.name, flush=True)
    else:
        if not packs:
            print("No voice packs installed.")
        else:
            print(f"  {'Slug':<24}  {'Language':<8}  {'Tier':<14}  Name")
            print("  " + "-" * 70)
            for p in packs:
                print(f"  {p.root.name:<24}  {p.meta.language:<8}  {p.meta.tier:<14}  {p.meta.name}")
    return EXIT_OK


def _run_import(args: argparse.Namespace) -> int:
    json_mode: bool = getattr(args, "json", False)
    quiet: bool = getattr(args, "quiet", False)
    source = str(Path(args.source).expanduser())
    try:
        from src.voice_pack import VoicePackError, install_pack_source, validate_pack_dir
    except Exception as exc:
        print(f"Error: voice_pack unavailable: {exc}", file=sys.stderr)
        return EXIT_MISSING_DEP
    # For a directory source, surface granular validation issues up front so
    # the operator sees every problem at once. A zip source can't be checked
    # without extracting, so install_pack_source validates it post-extract.
    src_path = Path(source)
    if src_path.is_dir():
        issues = validate_pack_dir(src_path)
        if issues:
            if json_mode:
                print(json.dumps({"ok": False, "issues": issues}), flush=True)
            else:
                print(f"Validation failed for {source}:", file=sys.stderr)
                for issue in issues:
                    print(f"  - {issue}", file=sys.stderr)
            return EXIT_BAD_INPUT
    replace = getattr(args, "replace", False)
    if replace and any_process_busy():
        return _err(
            json_mode,
            "A conversion may be using the voice pack. Try again when it has "
            "finished.", EXIT_RUNTIME)
    try:
        installed = install_pack_source(source, _packs_dir(), overwrite=replace)
    except FileExistsError as exc:
        return _err(json_mode, f"{exc} (use --replace to replace it)",
                    EXIT_BAD_INPUT)
    except VoicePackError as exc:
        return _err(json_mode, str(exc), EXIT_BAD_INPUT)
    except Exception as exc:
        print(f"Internal error: {exc}", file=sys.stderr)
        return EXIT_INTERNAL
    path_str = str(installed.root)
    if json_mode:
        print(json.dumps({"ok": True, "slug": installed.root.name, "path": path_str}), flush=True)
    elif quiet:
        print(path_str, flush=True)
    else:
        print(f"Installed: {path_str}")
    return EXIT_OK


def _archive_path(raw: str | None, slug: str) -> Path | None:
    """Where ``--out`` puts the archive: a file, or a name of its own in a
    folder."""
    if not raw:
        return None
    path = Path(raw).expanduser()
    if raw.endswith(("/", "\\")) or path.is_dir():
        path.mkdir(parents=True, exist_ok=True)
        return path / f"{slug}.abvpack.zip"
    return path if path.suffix else path.with_name(f"{path.name}.abvpack.zip")


def _run_export(args: argparse.Namespace) -> int:
    json_mode: bool = getattr(args, "json", False)
    quiet: bool = getattr(args, "quiet", False)
    slug: str = args.slug
    try:
        from src.voice_pack import VoicePackError, export_pack
    except Exception as exc:
        print(f"Error: voice_pack unavailable: {exc}", file=sys.stderr)
        return EXIT_MISSING_DEP
    pack_dir = _resolve_pack_dir(slug)
    if pack_dir is None or not pack_dir.is_dir():
        return _err(json_mode, f"Voice pack not found: {slug}", EXIT_BAD_INPUT)
    try:
        out = export_pack(pack_dir, _archive_path(args.out, slug))
    except VoicePackError as exc:
        return _err(json_mode, str(exc), EXIT_BAD_INPUT)
    except Exception as exc:
        print(f"Internal error: {exc}", file=sys.stderr)
        return EXIT_INTERNAL
    path_str = str(out)
    if json_mode:
        print(json.dumps({"ok": True, "slug": slug, "path": path_str}), flush=True)
    elif quiet:
        print(path_str, flush=True)
    else:
        print(f"Exported: {path_str}")
    return EXIT_OK


def _run_remove(args: argparse.Namespace) -> int:
    json_mode: bool = getattr(args, "json", False)
    quiet: bool = getattr(args, "quiet", False)
    slug: str = args.slug
    target = _resolve_pack_dir(slug)
    if target is None or not target.is_dir():
        return _err(json_mode, f"Voice pack not found: {slug}", EXIT_BAD_INPUT)
    if not (json_mode or args.yes):
        print(f"Remove voice pack '{slug}'? [y/N] ", end="", flush=True, file=sys.stderr)
        try:
            answer = input().strip().lower()
        except (EOFError, KeyboardInterrupt):
            print("\nCancelled.", file=sys.stderr)
            return EXIT_CANCELLED
        if answer not in ("y", "yes"):
            print("Cancelled.", file=sys.stderr)
            return EXIT_CANCELLED
    try:
        shutil.rmtree(target)
    except Exception as exc:
        print(f"Error removing pack: {exc}", file=sys.stderr)
        return EXIT_INTERNAL
    if json_mode:
        print(json.dumps({"ok": True, "slug": slug}), flush=True)
    elif not quiet:
        print(f"Removed: {slug}")
    return EXIT_OK


def _run_info(args: argparse.Namespace) -> int:
    json_mode: bool = getattr(args, "json", False)
    slug: str = args.slug
    try:
        from src.voice_pack import VoicePackError, load_pack
    except Exception as exc:
        print(f"Error: voice_pack unavailable: {exc}", file=sys.stderr)
        return EXIT_MISSING_DEP
    pack_dir = _resolve_pack_dir(slug)
    if pack_dir is None or not pack_dir.exists():
        return _err(json_mode, f"Voice pack not found: {slug}", EXIT_BAD_INPUT)
    try:
        pack = load_pack(pack_dir)
    except (FileNotFoundError, VoicePackError) as exc:
        return _err(json_mode, str(exc), EXIT_BAD_INPUT)
    except Exception as exc:
        print(f"Internal error: {exc}", file=sys.stderr)
        return EXIT_INTERNAL
    meta = pack.meta
    if json_mode:
        obj = meta.to_dict()
        obj["slug"] = slug
        obj["path"] = str(pack.root)
        print(json.dumps(obj), flush=True)
    else:
        fields = [
            ("Slug", slug), ("Name", meta.name), ("Language", meta.language),
            ("Tier", meta.tier), ("Tier reason", meta.tier_reason),
            ("Base model", meta.base_model), ("Format version", meta.format_version),
            ("Total source minutes", f"{meta.total_source_minutes:.1f}"),
        ]
        if meta.created_at:
            fields.append(("Created at", meta.created_at))
        if meta.notes:
            fields.append(("Notes", meta.notes))
        if meta.emotion_coverage:
            fields.append(("Emotion coverage", meta.emotion_coverage))
        fields.append(("Path", str(pack.root)))
        for label, value in fields:
            print(f"{label + ':':<22} {value}")
    return EXIT_OK
