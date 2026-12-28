"""Put a finished file under its name: whole, or not at all.

An audiobook takes hours to make. It is written under a temporary name in the
folder it belongs to and gets its own name in one step, so a full drive or a
crash never leaves half a file that looks finished.
"""

from __future__ import annotations

import os
import shutil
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
    then kept next to it under a free name.
    """
    for attempt in range(5):
        try:
            os.replace(long_path(part), long_path(target))
            return
        except PermissionError:
            if not os.path.exists(long_path(target)):
                raise  # the folder is the problem, not the old file
            time.sleep(0.1 * (attempt + 1))
    target, number = Path(target), 2
    while os.path.exists(long_path(
            free := target.with_name(f"{target.stem}_{number}{target.suffix}"))):
        number += 1
    os.replace(long_path(part), long_path(free))
    raise FileInUseError(target, free)


def copy_into_place(source: str | Path, target: str | Path) -> None:
    """Copy *source* to *target*; a copy that fails leaves *target* as it was."""
    part = part_path(target)
    try:
        shutil.copyfile(long_path(source), long_path(part))
        move_into_place(part, target)
    finally:
        discard(part)
