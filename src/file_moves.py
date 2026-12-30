"""Put a finished file under its name: whole, or not at all.

An audiobook takes hours to make. It is written under a temporary name in the
folder it belongs to and gets its own name in one step, so a full drive or a
crash never leaves half a file that looks finished.
"""

from __future__ import annotations

import os
import shutil
import sys
import time
import uuid
from pathlib import Path


class FileInUseError(OSError):
    """The name is taken by a file that is open; *saved_as* is where it went."""

    def __init__(self, target: Path, saved_as: Path) -> None:
        super().__init__(
            f"{target} is open in another program. The new audio was saved "
            f"as {saved_as} instead.")
        self.saved_as = saved_as


def long_path(path: str | Path) -> str:
    """*path* in the form that Windows accepts beyond 260 characters."""
    full = os.path.abspath(path)
    if os.name != "nt" or full.startswith("\\\\?\\"):
        return full
    if full.startswith("\\\\"):
        return "\\\\?\\UNC\\" + full[2:]
    return "\\\\?\\" + full


def part_path(target: str | Path) -> Path:
    """A temporary name next to *target*. Short, so that it fits where the
    real name fits, and new each time."""
    return Path(target).with_name(f".abm_{uuid.uuid4().hex[:8]}.part")


def discard(path: str | Path) -> None:
    try:
        os.unlink(long_path(path))
    except OSError:
        pass


def move_into_place(part: str | Path, target: str | Path) -> None:
    """Rename the finished *part* to *target*, replacing what is there.

    Raises FileInUseError when a player has the old file open. The new one is
    then kept next to it under a free name. A virus scanner or a sync client
    can also hold the new file, for a moment or longer. Such a program lets
    others read it, so in the end it is copied. Raises KeptPartError when that
    fails too; do not delete *part* then.
    """
    for attempt in range(8):
        try:
            os.replace(long_path(part), long_path(target))
            return
        except PermissionError:
            time.sleep(0.1 * (attempt + 1))
    target, number = Path(target), 2
    free = target
    while os.path.exists(long_path(free)):
        free = target.with_name(f"{target.stem}_{number}{target.suffix}")
        number += 1
    try:
        os.replace(long_path(part), long_path(free))
    except PermissionError:
        try:
            shutil.copyfile(long_path(part), long_path(free))
        except OSError as exc:
            discard(free)
            raise KeptPartError(Path(part), target) from exc
        discard(part)
    if free != target:
        raise FileInUseError(target, free)


class KeptPartError(OSError):
    """The finished file could not get its name. It is whole, at *part*."""

    def __init__(self, part: Path, target: Path) -> None:
        super().__init__(
            f"The finished audio could not be saved as {target}, because "
            f"another program holds it open. It is here: {part}")
        self.part = part


def copy_into_place(source: str | Path, target: str | Path) -> None:
    """Copy *source* to *target*; a copy that fails leaves *target* as it was."""
    part = part_path(target)
    try:
        shutil.copyfile(long_path(source), long_path(part))
        move_into_place(part, target)
    finally:
        discard(part)


def _short_path(folder: Path) -> str:
    """The 8.3 name of *folder*, or its own name where Windows has none."""
    import ctypes

    buffer = ctypes.create_unicode_buffer(1024)
    length = ctypes.windll.kernel32.GetShortPathNameW(str(folder), buffer, 1024)
    return buffer.value if 0 < length < 1024 else str(folder)


def ascii_folder(folder: Path) -> Path:
    """*folder* under a name that programs limited to plain letters can open.

    espeak-ng (Piper) ends the whole process when its data folder has an "ä"
    in the path, as with a Windows user name. Tesseract 5.5.3 stops with an
    error there, 5.5.6 does not. Where the folder has no plain short name, its
    files are copied to a place that does not contain the user name.
    """
    if sys.platform != "win32" or str(folder).isascii():
        return folder
    short = _short_path(folder)
    if short.isascii():
        return Path(short)
    files = [p for p in folder.rglob("*") if p.is_file()]
    mark = f"{len(files)}-{sum(p.stat().st_size for p in files)}"
    root = Path(os.environ.get("PROGRAMDATA") or "C:/ProgramData") / "AudiobookMaker"
    target = root / f"{folder.name}-{mark}"
    if not target.is_dir():
        fresh = root / f"copy-{uuid.uuid4().hex}"
        try:
            shutil.copytree(folder, fresh)
            fresh.rename(target)
        except OSError:  # no room, no rights, or another run was first
            shutil.rmtree(fresh, ignore_errors=True)
    if not (str(target).isascii() and target.is_dir()):
        raise RuntimeError(
            "These files cannot be read in a folder with letters such as "
            f"\u00e4 or \u00f6 in its name: {folder}")
    return target
