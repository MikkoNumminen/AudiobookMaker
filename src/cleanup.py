"""Detect and remove orphan AudiobookMaker installs and shortcuts.

When the user has installed multiple versions over time (e.g. one in
Program Files, one in LocalAppData, one in a custom directory), Windows
keeps stale shortcuts and registry entries pointing to the old copies.
The user often launches the wrong one — getting old code, broken
auto-updates, or stale icons.

This module:
  - Detects old installs in known locations
  - Detects orphan .lnk shortcuts that point to deleted exes
  - Removes old copies by deleting their files, never by running their
    uninstaller (see remove_old_install)
  - Never touches the currently running install, nor the one the installer
    has on record

Designed to be called on app startup so the user is offered a one-click
cleanup dialog whenever stale stuff is found.
"""

from __future__ import annotations

import os
import shutil
import string
import struct
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Optional


# Bytes per megabyte — shared with system_checks.py.
BYTES_PER_MB = 1024 * 1024


# ---------------------------------------------------------------------------
# Data types
# ---------------------------------------------------------------------------


@dataclass
class OldInstall:
    """A previous AudiobookMaker installation found on disk."""

    path: Path                # Install directory (contains AudiobookMaker.exe)
    exe_path: Path            # Full path to AudiobookMaker.exe
    size_mb: float            # Approximate size on disk (MB)


@dataclass
class OrphanShortcut:
    """A .lnk shortcut pointing to a non-existent AudiobookMaker.exe."""

    shortcut_path: Path       # Path to the .lnk file
    target_path: str          # Target path the shortcut points to (broken)


# ---------------------------------------------------------------------------
# Detection — old installs
# ---------------------------------------------------------------------------


def _candidate_install_dirs() -> list[Path]:
    """Return install locations to scan for old AudiobookMaker copies."""
    candidates: list[Path] = []

    # Per-user (current default)
    if local := os.environ.get("LOCALAPPDATA"):
        candidates.append(Path(local) / "Programs" / "AudiobookMaker")

    # Old admin install path (Program Files)
    if pf := os.environ.get("PROGRAMFILES"):
        candidates.append(Path(pf) / "AudiobookMaker")
    if pf86 := os.environ.get("PROGRAMFILES(X86)"):
        candidates.append(Path(pf86) / "AudiobookMaker")

    # Common dev/custom locations — scan every existing drive letter so
    # users on E:/F:/… aren't silently skipped.
    for letter in string.ascii_uppercase:
        drive_root = f"{letter}:/"
        if os.path.exists(drive_root):
            candidates.append(Path(drive_root) / "AudiobookMaker")

    return candidates


def _is_audiobook_install(directory: Path) -> bool:
    """Verify a directory is an actual AudiobookMaker install."""
    if not directory.is_dir():
        return False
    exe = directory / "AudiobookMaker.exe"
    if not exe.is_file():
        return False
    # Sanity check: PyInstaller bundles include _internal/ next to the exe.
    return (directory / "_internal").is_dir() or (directory / "ffmpeg.exe").is_file()


def _dir_size_mb(directory: Path) -> float:
    """Approximate size of a directory in MB. Best-effort, ignores errors."""
    total = 0
    try:
        for root, _dirs, files in os.walk(directory):
            for f in files:
                try:
                    total += (Path(root) / f).stat().st_size
                except OSError:
                    pass
    except OSError:
        pass
    return total / BYTES_PER_MB


# Where Inno Setup records the installed copy: AppId in installer/setup.iss
# plus "_is1". A test keeps the two in step.
_UNINSTALL_KEY = (
    r"Software\Microsoft\Windows\CurrentVersion\Uninstall"
    r"\{A3F2C1D4-8B7E-4F6A-9C2D-1E5B3A7F0D8C}_is1"
)


def _recorded_install_dir() -> Optional[Path]:
    """Folder the installer last installed into, or None when not known."""
    if sys.platform != "win32":
        return None
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _UNINSTALL_KEY) as key:
            value, _kind = winreg.QueryValueEx(key, "Inno Setup: App Path")
        return Path(value).resolve() if value else None
    except OSError:
        return None


def find_old_installs(current_exe: Optional[Path] = None) -> list[OldInstall]:
    """Return all AudiobookMaker installs that are NOT the currently running one.

    The copy the installer has on record is left out too. It is the one
    installed last, so when it is not the running copy, the person started a
    leftover old copy, and that one must not delete the newer app.

    Args:
        current_exe: Path to the running AudiobookMaker.exe. Detected from
            sys.executable when omitted. Used to exclude self from the result.
    """
    if current_exe is None:
        current_exe = Path(sys.executable).resolve()

    try:
        current_dir = current_exe.parent.resolve()
    except OSError:
        current_dir = None

    recorded_dir = _recorded_install_dir()

    found: list[OldInstall] = []
    seen: set[Path] = set()

    for cand in _candidate_install_dirs():
        try:
            real = cand.resolve()
        except OSError:
            continue
        if real in seen:
            continue
        seen.add(real)
        if real in (current_dir, recorded_dir):
            continue
        if not _is_audiobook_install(real):
            continue

        exe = real / "AudiobookMaker.exe"
        found.append(OldInstall(
            path=real,
            exe_path=exe,
            size_mb=_dir_size_mb(real),
        ))

    return found


# ---------------------------------------------------------------------------
# Detection — orphan shortcuts
# ---------------------------------------------------------------------------


def _candidate_shortcut_dirs() -> list[Path]:
    """Return locations where AudiobookMaker shortcuts could live."""
    dirs: list[Path] = []
    if appdata := os.environ.get("APPDATA"):
        dirs.append(Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs")
        dirs.append(Path(appdata) / "Microsoft" / "Internet Explorer" / "Quick Launch")
        dirs.append(
            Path(appdata) / "Microsoft" / "Internet Explorer" / "Quick Launch"
            / "User Pinned" / "TaskBar"
        )
    if userprofile := os.environ.get("USERPROFILE"):
        dirs.append(Path(userprofile) / "Desktop")
    if public := os.environ.get("PUBLIC"):
        dirs.append(Path(public) / "Desktop")
    if pd := os.environ.get("PROGRAMDATA"):
        dirs.append(Path(pd) / "Microsoft" / "Windows" / "Start Menu" / "Programs")
    return dirs


def _read_shortcut_target(lnk_path: Path) -> Optional[str]:
    """Parse a Windows .lnk file and return the target path, or None on error.

    Uses minimal binary parsing of the Shell Link format so we don't need
    pywin32 as a dependency.  Best-effort: returns None if parsing fails
    or the target can't be resolved.

    None also means "not sure", and a caller must then leave the shortcut
    alone. The LinkInfo block stores the path in the ANSI codepage, plus a
    UTF-16 copy when the header is 0x24 bytes or longer. A path the ANSI
    codepage cannot spell (the box-drawing letters of a folder garbled by an
    old updater, for one) comes back from the ANSI copy with "?" in place of
    those letters. Such a path never exists, so the shortcut used to be
    deleted as "broken" while it pointed at a working app. The UTF-16 copy is
    used when it is there; a lossy ANSI path is never trusted.
    """
    try:
        with open(lnk_path, "rb") as f:
            data = f.read()
    except OSError:
        return None

    # Shell Link Header is 0x4C bytes; check magic.
    if len(data) < 0x4C or data[:4] != b"\x4c\x00\x00\x00":
        return None

    flags = struct.unpack("<I", data[20:24])[0]
    HAS_LINK_TARGET_ID_LIST = 0x01
    HAS_LINK_INFO = 0x02

    offset = 0x4C
    if flags & HAS_LINK_TARGET_ID_LIST:
        try:
            id_list_size = struct.unpack("<H", data[offset:offset + 2])[0]
            offset += 2 + id_list_size
        except struct.error:
            return None

    if not (flags & HAS_LINK_INFO):
        return None

    try:
        link_info_size = struct.unpack("<I", data[offset:offset + 4])[0]
        link_info = data[offset:offset + link_info_size]
    except struct.error:
        return None

    if len(link_info) < 28:
        return None

    try:
        header_size = struct.unpack("<I", link_info[4:8])[0]
        local_base_path_offset = struct.unpack("<I", link_info[16:20])[0]
        common_path_suffix_offset = struct.unpack("<I", link_info[24:28])[0]
    except struct.error:
        return None

    if local_base_path_offset == 0:
        return None

    # UTF-16 copy of the path, present when the header has room for it.
    if header_size >= 0x24 and len(link_info) >= 0x24:
        unicode_base_offset, unicode_suffix_offset = struct.unpack(
            "<II", link_info[28:36]
        )
        if unicode_base_offset:
            base = _read_wstr(link_info, unicode_base_offset)
            suffix = (
                _read_wstr(link_info, unicode_suffix_offset)
                if unicode_suffix_offset else ""
            )
            # A damaged UTF-16 copy means the target cannot be told, and an
            # unknown target must never make the shortcut look broken.
            if base is None or suffix is None or not base + suffix:
                return None
            return base + suffix

    # Read null-terminated ANSI strings
    def _read_cstr(buf: bytes, off: int) -> str:
        end = buf.find(b"\x00", off)
        if end == -1:
            end = len(buf)
        try:
            return buf[off:end].decode("mbcs", errors="replace")
        except (UnicodeDecodeError, LookupError):
            return buf[off:end].decode("latin-1", errors="replace")

    base = _read_cstr(link_info, local_base_path_offset)
    suffix = _read_cstr(link_info, common_path_suffix_offset) if common_path_suffix_offset else ""
    target = base + suffix
    # "?" cannot appear in a Windows path, so here it is the ANSI codepage's
    # stand-in for a letter it could not spell, and "\ufffd" a byte the
    # decoder could not read. Either way the real target is unknown.
    if "?" in target or "\ufffd" in target:
        return None
    return target


def _read_wstr(buf: bytes, off: int) -> Optional[str]:
    """Null-terminated UTF-16LE string at *off*, or None if it is malformed
    (offset outside the buffer, or no terminator before the end)."""
    if off <= 0 or off >= len(buf):
        return None
    end = off
    while end + 1 < len(buf) and buf[end:end + 2] != b"\x00\x00":
        end += 2
    if end + 1 >= len(buf):
        return None
    try:
        return buf[off:end].decode("utf-16-le")
    except UnicodeDecodeError:
        return None


def find_orphan_shortcuts() -> list[OrphanShortcut]:
    """Return AudiobookMaker .lnk shortcuts whose targets no longer exist."""
    orphans: list[OrphanShortcut] = []
    seen: set[Path] = set()

    for d in _candidate_shortcut_dirs():
        if not d.is_dir():
            continue
        try:
            entries = list(d.rglob("AudiobookMaker*.lnk"))
        except OSError:
            continue
        for lnk in entries:
            try:
                real = lnk.resolve()
            except OSError:
                continue
            if real in seen:
                continue
            seen.add(real)

            target = _read_shortcut_target(lnk)
            if target is None:
                continue
            if not os.path.isfile(target):
                orphans.append(OrphanShortcut(
                    shortcut_path=lnk,
                    target_path=target,
                ))

    return orphans


# ---------------------------------------------------------------------------
# Cleanup actions
# ---------------------------------------------------------------------------


def _rescue_user_mp3s(install_dir: Path, rescue_to: Optional[Path]) -> int:
    """Move user MP3s out of an install dir before it's removed.

    Covers both output-folder layouts we have shipped:
      * v3.3+ — MP3s at the install root (e.g. AudiobookMaker\\book.mp3)
      * v3.2 and earlier — MP3s under `audiobooks\\` inside the install

    Returns the number of files rescued. Never raises. If *rescue_to* is
    None, falls back to %USERPROFILE%\\Documents\\AudiobookMaker\\rescued
    so the user never loses generated audio.
    """
    if rescue_to is None:
        docs = Path(os.environ.get("USERPROFILE", ".")) / "Documents"
        rescue_to = docs / "AudiobookMaker" / "rescued"

    rescued = 0
    sources: list[Path] = []
    # Root MP3s (new layout)
    sources.extend(p for p in install_dir.glob("*.mp3") if p.is_file())
    # Legacy audiobooks/ subfolder — take *.mp3 recursively
    legacy = install_dir / "audiobooks"
    if legacy.is_dir():
        sources.extend(p for p in legacy.rglob("*.mp3") if p.is_file())

    if not sources:
        return 0

    try:
        rescue_to.mkdir(parents=True, exist_ok=True)
    except OSError:
        return 0

    for src in sources:
        # Avoid overwriting: prefix with install dir name if a clash.
        dest = rescue_to / src.name
        if dest.exists():
            dest = rescue_to / f"{install_dir.name}__{src.name}"
        try:
            shutil.move(str(src), str(dest))
            rescued += 1
        except OSError:
            pass
    return rescued


def _holds_conversion_work(directory: Path) -> bool:
    """True when a folder holds conversion output, a cache or progress.

    The default output folder of a frozen install is the install folder, so
    an old install can hold whole books' chunk caches (``<run>/.chunks``) and
    MP3s next to its program files, at any depth if the person picked a
    subfolder. Those are what Continue resumes from. The bundled program
    folder ``_internal`` is not searched. A folder that cannot be searched
    counts as holding work: when in doubt, keep.
    """
    work_suffixes = {".mp3", ".wav", ".m4b", ".m4a"}

    def onerror(_exc: OSError) -> None:
        raise _exc

    try:
        for root, dirs, files in os.walk(directory, onerror=onerror):
            if Path(root) == directory:
                dirs[:] = [d for d in dirs if d.lower() != "_internal"]
            # Case-blind, like the Windows file system.
            if (".chunks" in {d.lower() for d in dirs}
                    or ".progress.json" in {f.lower() for f in files}):
                return True
            if any(Path(f).suffix.lower() in work_suffixes for f in files):
                return True
    except OSError:
        return True
    return False


def _remove_program_files(directory: Path) -> None:
    """Delete only what the installer puts in an install folder."""
    for name in ("AudiobookMaker.exe", "unins000.exe", "unins000.dat"):
        try:
            (directory / name).unlink()
        except OSError:
            pass
    shutil.rmtree(directory / "_internal", ignore_errors=True)


def remove_old_install(
    install: OldInstall,
    rescue_to: Optional[Path] = None,
) -> tuple[bool, str]:
    """Remove an old install by deleting its files.

    Its uninstaller (unins000.exe) is never run. Every copy is installed
    under the same Inno AppId, so they share one uninstall record and one
    Start-menu folder: an old copy's uninstaller deletes the registry key and
    the shortcut of the install that is in use now.

    The .exe goes first. When it cannot be deleted (the old copy is running,
    or the folder needs administrator rights) nothing else is touched, so a
    working copy is never left half deleted.

    Before deleting, any *.mp3 the user generated (either at the install
    root or inside the legacy `audiobooks\\` subfolder) is moved to
    *rescue_to* (default: ~/Documents/AudiobookMaker/rescued) so the
    user never loses audiobooks they made with an earlier version.

    A folder that holds conversion work (see _holds_conversion_work) loses
    only its program files: deleting the whole tree would take the caches a
    half-finished book resumes from, and anything else the user kept there.

    Returns (success, message). Never raises.
    """
    try:
        install.exe_path.unlink(missing_ok=True)
    except OSError as exc:
        return (False, f"Left in place, in use or protected: {exc}")

    rescued = _rescue_user_mp3s(install.path, rescue_to)
    rescue_note = f" (rescued {rescued} MP3)" if rescued else ""

    if _holds_conversion_work(install.path):
        _remove_program_files(install.path)
        return (True, f"Program files removed; conversion files kept{rescue_note}")

    try:
        shutil.rmtree(install.path, ignore_errors=False)
        return (True, f"Directory removed{rescue_note}")
    except OSError as exc:
        # Best-effort second pass with ignore_errors
        shutil.rmtree(install.path, ignore_errors=True)
        if install.path.exists():
            return (False, f"Could not fully remove: {exc}{rescue_note}")
        return (True, f"Directory removed (some files locked){rescue_note}")


def remove_orphan_shortcut(shortcut: OrphanShortcut) -> tuple[bool, str]:
    """Delete an orphan .lnk file. Returns (success, message)."""
    try:
        shortcut.shortcut_path.unlink()
        return (True, "Removed")
    except OSError as exc:
        return (False, str(exc))
