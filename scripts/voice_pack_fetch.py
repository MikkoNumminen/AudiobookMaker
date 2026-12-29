"""Fetch a voice-pack source clip from a URL into .local/sources/.

    python scripts/voice_pack_fetch.py "https://example.com/watch?v=abc123"
    python scripts/voice_pack_fetch.py URL --name speaker_source

Stage 0 of the dev-only voice-pack pipeline: it hands
``voice_pack_analyze`` a local file, so the rest of the pipeline never
touches the network. Fetching happens once, here, and everything after it
reads the file.

What it does beyond saving a manual download:

1. **Audio only.** The pipeline needs speech, not pictures, so it asks the
   site for its best audio stream and keeps it in its original container
   (usually ``.m4a`` or ``.webm``). Step 1 of the pipeline re-encodes to
   16 kHz mono WAV anyway, so transcoding here would only lose quality.

2. **The origin is recorded locally.** A row goes into
   ``.local/sources/SOURCES.md`` with the file name and the address it came
   from. That index lives in the gitignored ``.local/`` tree on purpose:
   which clip a pack was built from must never reach the public repo.

3. **Safe file names.** The target name comes from ``--name`` or from a
   slug of the page title, decided before anything downloads, so a title
   full of characters Windows forbids never reaches the filesystem.

An existing target is never overwritten. It is reported as already present,
so fetching the same address twice does nothing harmful. When the index
already ties the name to a different address, the fetch refuses instead of
pairing one clip's file with another clip's address.

Ported from the song fetcher in a sibling project and narrowed to audio.
Needs ``yt-dlp`` (``pip install yt-dlp`` in the venv that runs it) and
ffmpeg, which the repo's ``setup_ffmpeg_path`` provides.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

EXIT_OK = 0
EXIT_ERROR = 2

DEFAULT_OUT_DIR = _REPO_ROOT / ".local" / "sources"
SOURCES_NAME = "SOURCES.md"
SOURCES_TABLE_HEADER = "| Name | Local file | Address |"
SOURCES_PREAMBLE = """\
# Where each voice-pack source came from

Private index, one row per fetched clip. Lives in the gitignored `.local/`
tree, so cloning the repo publishes none of it. Rows are appended by
`scripts/voice_pack_fetch.py` and by hand.

"""

# Best audio stream on its own. Falls back to a combined stream for pages
# that only offer one; the analyze step strips the video from it.
_FORMAT = "bestaudio/best"

# Which YouTube client to ask as, in order. The default client is what
# yt-dlp picks for itself, but YouTube sometimes serves it nothing except
# storyboards, and the error then reads "This video is not available" for a
# video a browser plays fine. The Android client gets those, at lower
# quality, which costs little for speech.
_CLIENTS: tuple[dict[str, Any], ...] = (
    {},
    {"extractor_args": {"youtube": {"player_client": ["android"]}}},
)

_AUDIO_EXTS = (".m4a", ".webm", ".opus", ".mp3", ".ogg", ".aac", ".wav",
               ".flac", ".mp4", ".mkv")


class FetchError(Exception):
    """The fetch failed in a way the caller should report, not crash on."""


@dataclass(frozen=True)
class FetchResult:
    """What a fetch produced.

    ``already_present`` means a file with the target name existed and
    nothing was downloaded. ``conflicting_url`` is the address the index
    already records for the name when it differs from ``url``; nothing was
    downloaded or recorded in that case.
    """

    path: Path
    name: str
    title: str
    url: str
    duration_s: float | None
    already_present: bool
    conflicting_url: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "path": str(self.path),
            "name": self.name,
            "title": self.title,
            "url": self.url,
            "duration_s": self.duration_s,
            "already_present": self.already_present,
            "conflicting_url": self.conflicting_url,
        }


def slugify(name: str) -> str:
    """Filesystem-safe lowercase stem, at most 80 characters."""
    slug = re.sub(r"[^\w\-]+", "_", name, flags=re.UNICODE).strip("_")
    return (slug or "source").lower()[:80]


def find_existing(out_dir: Path, name: str) -> Path | None:
    """The already-downloaded file for ``name``, whatever its extension."""
    for ext in _AUDIO_EXTS:
        candidate = out_dir / f"{name}{ext}"
        if candidate.is_file():
            return candidate
    return None


def _probe(url: str) -> dict[str, Any]:
    """Ask the site what the URL holds, without downloading. Network."""
    import yt_dlp

    last: Exception | None = None
    for client in _CLIENTS:
        opts = {"quiet": True, "no_warnings": True, "noplaylist": True,
                "format": _FORMAT, **client}
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=False)
            return dict(info or {})
        except Exception as exc:  # yt-dlp has its own exception hierarchy
            last = exc
    raise last if last else FetchError(f"could not read {url}")


def _download(url: str, out_dir: Path, name: str) -> None:
    """Download the best audio to ``out_dir/name.<ext>``. Network.

    yt-dlp writes ``.part`` files and renames on completion, so an
    interrupted run never leaves a truncated file at the final name.
    """
    import yt_dlp

    last: Exception | None = None
    for client in _CLIENTS:
        opts = {
            "format": _FORMAT,
            "outtmpl": str(out_dir / name) + ".%(ext)s",
            "noplaylist": True,
            "quiet": True,
            "no_warnings": True,
            **client,
        }
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                ydl.download([url])
            return
        except Exception as exc:
            last = exc
    if last:
        raise last


def recorded_address(name: str, sources: Path) -> str | None:
    """The address the index already holds for ``name``, or None."""
    if not sources.is_file():
        return None
    for line in sources.read_text(encoding="utf-8").splitlines():
        if not line.lstrip().startswith(f"| `{name}` |"):
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) >= 3 and cells[2] and cells[2] != "unknown":
            return cells[2]
        return None
    return None


def record_source(name: str, local: Path, address: str, sources: Path) -> bool:
    """Append one row to the sources index; never a duplicate.

    Returns True when a row was added. The row goes after the last table
    row, so prose added below the table by hand stays below it.
    """
    row = f"| `{name}` | `{local.name}` | {address} |"

    if not sources.is_file():
        sources.write_text(
            SOURCES_PREAMBLE + SOURCES_TABLE_HEADER + "\n|---|---|---|\n"
            + row + "\n",
            encoding="utf-8",
        )
        return True

    text = sources.read_text(encoding="utf-8")
    if f"| `{name}` |" in text:
        return False

    lines = text.splitlines()
    last_row = max(
        (i for i, line in enumerate(lines) if line.lstrip().startswith("|")),
        default=None,
    )
    if last_row is None:
        lines += ["", SOURCES_TABLE_HEADER, "|---|---|---|", row]
    else:
        lines.insert(last_row + 1, row)
    sources.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return True


def fetch(url: str, out_dir: str | Path = DEFAULT_OUT_DIR,
          name: str | None = None) -> FetchResult:
    """Fetch one clip's audio into ``out_dir`` and record where it came from."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)

    try:
        info = _probe(url)
    except FetchError:
        raise
    except Exception as exc:
        raise FetchError(f"could not read {url}: {exc}") from exc

    if info.get("_type") == "playlist":
        raise FetchError(
            f"{url} is a playlist, not one clip; give the clip's own page")

    title = str(info.get("title") or "").strip()
    stem = slugify(name) if name else slugify(title or url)
    address = str(info.get("webpage_url") or url)
    duration = info.get("duration")
    sources = out / SOURCES_NAME

    existing = find_existing(out, stem)
    recorded = recorded_address(stem, sources)
    conflict: str | None = None
    if existing is None and recorded not in (None, address):
        # The file was deleted. Its line in the index still holds the name.
        raise FetchError(
            f"the name {stem} belongs to another address in {sources}: "
            f"{recorded}. Pass a different --name, or delete that line.")
    if existing is not None:
        if recorded != address:
            # A file put there by hand has no recorded address.
            conflict = recorded or "an unknown address"
        path = existing
    else:
        try:
            _download(url, out, stem)
        except Exception as exc:
            raise FetchError(f"download failed for {url}: {exc}") from exc
        found = find_existing(out, stem)
        if found is None:
            raise FetchError(
                f"download reported success but no {stem}.* file is in {out}")
        path = found

    result = FetchResult(
        path=path,
        name=stem,
        title=title,
        url=address,
        duration_s=float(duration) if duration is not None else None,
        already_present=existing is not None,
        conflicting_url=conflict,
    )
    if conflict is None:
        record_source(stem, path, address, sources)
    return result


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="voice_pack_fetch",
        description="Fetch a clip's audio from a URL into .local/sources/ "
                    "for the voice-pack pipeline, recording where it came "
                    "from in a local index.",
    )
    p.add_argument("url", help="the clip's page address")
    p.add_argument("--name", default=None,
                   help="file stem to save as (default: slug of the page title)")
    p.add_argument("-o", "--out", type=Path, default=DEFAULT_OUT_DIR,
                   help="directory for the file and its SOURCES.md index "
                        "(default: .local/sources)")
    p.add_argument("--json", action="store_true",
                   help="print the result as JSON")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")

    try:
        result = fetch(args.url, out_dir=args.out, name=args.name)
    except FetchError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_ERROR

    conflicted = result.conflicting_url is not None
    if conflicted:
        print(f"warning: {result.path} already belongs to another address",
              file=sys.stderr)
        print(f"  recorded address   {result.conflicting_url}", file=sys.stderr)
        print(f"  requested address  {result.url}", file=sys.stderr)
        print("  nothing was downloaded or recorded; pass a different --name",
              file=sys.stderr)

    if args.json:
        print(json.dumps(result.as_dict(), indent=2))
        return EXIT_ERROR if conflicted else EXIT_OK

    if result.already_present:
        print(f"  already here  {result.path}")
    else:
        print(f"  fetched   {result.path}")
    print(f"  title     {result.title}")
    if result.duration_s is not None:
        print(f"  length    {result.duration_s:.0f} s")
    print(f"  source    {result.url}")
    return EXIT_ERROR if conflicted else EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
