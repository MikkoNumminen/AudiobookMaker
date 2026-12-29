"""update subcommand — check for updates and say how to get them.

Usage:
    audiobookmaker update check    # check GitHub for a newer version
    audiobookmaker update apply    # say where to get it and what to do

``apply`` installs nothing. The CLI ships as a zip and the release's
installer is for the desktop app, so running it from here would put that app
in the CLI's folder. The desktop app updates itself.

Exit codes:
    0  success (up-to-date or update available — both are informational)
    4  the check failed (offline, rate limited)
"""

from __future__ import annotations

import argparse
import json
import sys

from src.auto_updater import APP_VERSION, GITHUB_REPO, UpdateInfo
from src.cli._common import EXIT_OK, EXIT_RUNTIME, add_output_mode_flags


def add_parser(subparsers: argparse._SubParsersAction) -> None:
    p = subparsers.add_parser(
        "update",
        help="Check for application updates.",
        description=(
            "Check GitHub Releases for a newer version.\n\n"
            "Exit codes:\n"
            "  0  success\n"
            "  4  the check failed (offline, rate limited)\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = p.add_subparsers(dest="update_cmd", metavar="CMD")
    sub.required = True

    # update check
    chk = sub.add_parser(
        "check",
        help="Check whether a newer version is available.",
        description="Query GitHub Releases and report whether this build is current.",
    )
    add_output_mode_flags(
        chk,
        json_help=(
            "Emit a single object with fields: "
            "current_version, latest_version, update_available, release_url."
        ),
        quiet_help=(
            "Suppress detail; print only the latest version when an update is "
            "available, or nothing when already up to date."
        ),
    )
    chk.set_defaults(func=_run_check)

    # update apply
    apl = sub.add_parser(
        "apply",
        help="Show where to get the latest version.",
        description=(
            "Say where to download the latest version and how to install it.\n\n"
            "Installs nothing itself: the CLI is a zip you unpack over the old\n"
            "folder. The desktop app has its own update button."
        ),
    )
    add_output_mode_flags(
        apl,
        json_help=(
            "Emit a single object with fields: current_version, "
            "latest_version, update_available, release_url, message."
        ),
        quiet_help=(
            "Print only the download page when an update is available, or "
            "nothing when already up to date."
        ),
    )
    apl.set_defaults(func=_run_apply)


def run(args: argparse.Namespace) -> int:
    return args.func(args)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _release_url(info: UpdateInfo) -> str:
    if not info.available:
        return ""
    return f"https://github.com/{GITHUB_REPO}/releases/tag/v{info.latest_version}"


def _check(args: argparse.Namespace) -> UpdateInfo | None:
    """Ask GitHub; on failure report it the way *args* asks and return None."""
    from src.auto_updater import check_for_update

    info = check_for_update(APP_VERSION)
    if not info.error:
        return info
    if args.json:
        print(json.dumps({
            "kind": "error",
            "error": info.error,
            "exit_code": EXIT_RUNTIME,
        }), flush=True)
    elif not args.quiet:
        print(f"update check failed: {info.error}", file=sys.stderr)
    return None


def _run_check(args: argparse.Namespace) -> int:
    info = _check(args)
    if info is None:
        return EXIT_RUNTIME

    if args.json:
        print(json.dumps({
            "current_version": info.current_version,
            "latest_version": info.latest_version,
            "update_available": info.available,
            "release_url": _release_url(info),
        }), flush=True)
    elif args.quiet:
        if info.available:
            print(info.latest_version)
    elif info.available:
        print(
            f"Update available: v{info.latest_version}"
            f"  (current: v{info.current_version})"
        )
        print(f"  {_release_url(info)}")
    else:
        print(f"Already on latest (v{info.current_version})")
    return EXIT_OK


def _run_apply(args: argparse.Namespace) -> int:
    info = _check(args)
    if info is None:
        return EXIT_RUNTIME

    if not info.available:
        message = f"Already on latest (v{info.current_version})"
    elif getattr(sys, "frozen", False):
        message = (
            f"Download AudiobookMaker-CLI-{info.latest_version}-windows-x64.zip "
            f"from {_release_url(info)} and unpack it over this folder."
        )
    else:
        message = (
            f"You are running from source. Update the checkout with git pull, "
            f"or download v{info.latest_version} from {_release_url(info)}."
        )

    if args.json:
        print(json.dumps({
            "current_version": info.current_version,
            "latest_version": info.latest_version,
            "update_available": info.available,
            "release_url": _release_url(info),
            "message": message,
        }), flush=True)
    elif args.quiet:
        if info.available:
            print(_release_url(info))
    else:
        print(message)
    return EXIT_OK
