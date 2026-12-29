"""System capability checks for AudiobookMaker.

Detects GPU hardware, available disk space, and Python 3.11 installation.
Used by the engine installer dialog to show system readiness and by
individual engine installers to validate prerequisites.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from src.cleanup import BYTES_PER_MB


@dataclass
class GpuInfo:
    """NVIDIA GPU detection result."""

    has_nvidia: bool = False
    gpu_name: str = ""
    driver_version: str = ""
    vram_mb: int = 0

    @property
    def driver_version_float(self) -> float:
        try:
            return float(self.driver_version)
        except (ValueError, TypeError):
            return 0.0


@dataclass
class DiskInfo:
    """Disk space on a given path."""

    path: str = ""
    free_gb: float = 0.0
    total_gb: float = 0.0


@dataclass
class PythonInfo:
    """Python 3.11 detection result."""

    found: bool = False
    path: Optional[Path] = None
    version: str = ""


@dataclass
class SystemReport:
    """Aggregate system check result."""

    gpu: GpuInfo = field(default_factory=GpuInfo)
    disk: DiskInfo = field(default_factory=DiskInfo)
    python311: PythonInfo = field(default_factory=PythonInfo)


def _ask(cmd: list[str], timeout: float) -> str:
    """What *cmd* prints, or "" when it fails in any way.

    A tool can be missing, damaged, blocked by a policy or print bytes that
    are not text. None of that may stop the app.
    """
    try:
        result = subprocess.run(
            cmd, capture_output=True, text=True, errors="replace",
            timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return ""
    return (result.stdout or "").strip() if result.returncode == 0 else ""


def detect_gpu() -> GpuInfo:
    """Detect NVIDIA GPU via nvidia-smi, with WMI fallback.

    Returns a GpuInfo with has_nvidia=False if no NVIDIA GPU found, and
    vram_mb=0 when its memory could not be read. With several cards it is
    the one with the most memory, which is the one the engine uses.
    Never raises — detection failures return empty info.
    """
    # Try nvidia-smi first (most reliable).
    cards = []
    for line in _ask([
        "nvidia-smi",
        "--query-gpu=name,driver_version,memory.total",
        "--format=csv,noheader,nounits",
    ], 10).splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 3:
            continue
        try:
            vram_mb = int(float(parts[2]))
        except ValueError:  # "[N/A]"
            vram_mb = 0
        cards.append(GpuInfo(True, parts[0], parts[1], vram_mb))
    if cards:
        return max(cards, key=lambda card: card.vram_mb)

    # Fallback: PowerShell WMI (Windows only). Its AdapterRAM is a 32-bit
    # number that says 4 GB for every larger card, so it is not used.
    if sys.platform == "win32":
        import json

        try:
            data = json.loads(_ask([
                "powershell", "-NoProfile", "-Command",
                "Get-CimInstance Win32_VideoController | "
                "Select-Object Name, DriverVersion | ConvertTo-Json",
            ], 15))
        except ValueError:
            data = []
        for gpu in data if isinstance(data, list) else [data]:
            name = gpu.get("Name") or ""
            if "NVIDIA" in name.upper():
                return GpuInfo(True, name, gpu.get("DriverVersion") or "")

    return GpuInfo()


def detect_compute_capabilities() -> list[tuple[int, int]]:
    """Compute capability of each NVIDIA GPU, in nvidia-smi order.

    e.g. ``[(12, 0)]`` for one RTX 50-series card. Kept out of
    :func:`detect_gpu` because nvidia-smi from drivers before ~R510 rejects
    the ``compute_cap`` field outright, and that must not hide the GPU itself.
    Returns ``[]`` when there is no nvidia-smi or it cannot report the field.
    """
    from src.torch_builds import parse_capability

    out = _ask(
        ["nvidia-smi", "--query-gpu=compute_cap", "--format=csv,noheader"], 10)
    caps = [parse_capability(line) for line in out.splitlines()]
    return [c for c in caps if c is not None]


def check_disk_space(path: str = "") -> DiskInfo:
    """Check free disk space at the given path.

    If path is empty, checks the drive where the user profile lives.
    If path doesn't exist, walks up to the nearest existing ancestor
    so callers can check disk space for a directory that will be
    created later (e.g. an install target that's not there yet).
    """
    if not path:
        path = str(Path.home())

    # Absolute: the parent of a bare "book.mp3" is ".", never a drive.
    probe = Path(path).absolute()
    while not probe.exists():
        parent = probe.parent
        if parent == probe:
            break  # Reached the drive root
        probe = parent
    if probe.is_file():
        probe = probe.parent  # Windows has no answer for a file

    try:
        usage = shutil.disk_usage(str(probe))
        return DiskInfo(
            path=path,
            free_gb=round(usage.free / (1024**3), 1),
            total_gb=round(usage.total / (1024**3), 1),
        )
    except OSError:
        return DiskInfo(path=path)


# Bytes per character of text at about 15 characters a second: what goes to
# the output drive, and what the engine and the joining step keep in the
# temporary folder until the MP3 is ready.
#
# The MP3 is 128 kbit/s (16 kB a second). Edge keeps its MP3 parts and then
# 24 kHz WAV copies of them, Piper two sets of 22 kHz WAV. Chatterbox keeps
# its WAV parts next to the MP3, with one MP3 per chapter, one of it all and
# the copy in the save folder.
_BYTES_PER_CHAR = {
    "edge": (1070, 3600),
    "piper": (1070, 5900),
    "chatterbox_grandmom": (9600, 0),
}

# The share of that which is Chatterbox's WAV parts. An unfinished conversion
# has some of them already.
CHATTERBOX_PART_BYTES_PER_CHAR = 6400


def _size_per_char(engine_id: str) -> tuple[int, int]:
    # Legacy ids (``chatterbox_fi``) mean the engine they were renamed to.
    from src.tts_base import canonical_engine_id

    return _BYTES_PER_CHAR.get(canonical_engine_id(engine_id), (1070, 5900))


def estimate_synthesis_size_mb(text_chars: int, engine_id: str = "edge") -> float:
    """Estimate peak disk use (MB) for synthesizing *text_chars* of text,
    the finished MP3 and the working files together."""
    return max(0, text_chars) * sum(_size_per_char(engine_id)) / BYTES_PER_MB


def check_output_disk_space(
    output_path: str,
    text_chars: int,
    engine_id: str = "edge",
    *,
    made_share: float = 0.0,
    longest_chapter: Optional[int] = None,
) -> tuple[bool, float, float]:
    """Return (has_enough, free_mb, needed_mb) for a planned synthesis.

    Looks at the drive of *output_path* (a file or directory, which need not
    exist yet) and at the drive of the temporary folder. The numbers are
    those of the drive that is short, otherwise of the output drive. A drive
    whose free space cannot be read is not held against the run.

    *made_share* (0..1) is how much of the speech an unfinished Chatterbox
    conversion has on the drive already. *longest_chapter*, in characters, is
    given for one MP3 per chapter: the working files are then one chapter's.
    """
    per_char, temporary_per_char = _size_per_char(engine_id)
    chars = max(0, text_chars)
    if temporary_per_char == 0:
        per_char -= CHATTERBOX_PART_BYTES_PER_CHAR * min(1.0, max(0.0, made_share))
    working = chars if longest_chapter is None else min(chars, longest_chapter)
    output = chars * per_char / BYTES_PER_MB
    temporary = working * temporary_per_char / BYTES_PER_MB
    temp_dir = tempfile.gettempdir()
    drives = [(output_path, output), (temp_dir, temporary)]
    if (os.path.splitdrive(os.path.abspath(output_path))[0].lower()
            == os.path.splitdrive(os.path.abspath(temp_dir))[0].lower()):
        drives = [(output_path, output + temporary)]
    checks = []
    for path, needed in drives:
        disk = check_disk_space(path)
        free_mb = disk.free_gb * 1024
        checks.append((disk.total_gb == 0 or free_mb >= needed, free_mb, needed))
    return next((check for check in checks if not check[0]), checks[0])


def find_python311() -> PythonInfo:
    """Detect whether Python 3.11 is installed.

    Checks py launcher, known install paths, and PATH in that order.
    """
    # 1. Windows py launcher.
    if sys.platform == "win32":
        out = _ask(["py", "-3.11", "-c", "import sys; print(sys.executable)"], 10)
        if out and Path(out).exists():
            return PythonInfo(found=True, path=Path(out), version="3.11")

    # 2. Known per-user install path (Windows).
    if sys.platform == "win32":
        known = Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Python" / "Python311" / "python.exe"
        if known.exists():
            return PythonInfo(found=True, path=known, version="3.11")

    # 3. Known system install path (Windows).
    if sys.platform == "win32":
        system = Path(r"C:\Program Files\Python311\python.exe")
        if system.exists():
            return PythonInfo(found=True, path=system, version="3.11")

    # 4. python3.11 on PATH.
    which = shutil.which("python3.11")
    if which:
        return PythonInfo(found=True, path=Path(which), version="3.11")

    # 5. Bare python/python3 on PATH — check version.
    for candidate in ("python", "python3"):
        which = shutil.which(candidate)
        if not which:
            continue
        version = _ask([
            which, "-c",
            "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')",
        ], 10)
        if version == "3.11":
            return PythonInfo(found=True, path=Path(which), version="3.11")

    return PythonInfo()


def run_full_check(disk_path: str = "") -> SystemReport:
    """Run all system checks and return an aggregate report."""
    return SystemReport(
        gpu=detect_gpu(),
        disk=check_disk_space(disk_path),
        python311=find_python311(),
    )
