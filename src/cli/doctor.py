"""doctor subcommand — system readiness checks.

Checks:
- ffmpeg presence
- NVIDIA GPU via nvidia-smi / WMI
- Free disk on the output drive
- Python version
- Which TTS engines are available

Exit codes:
    0  all checks passed (or warnings only)
    2  a required dependency is missing (ffmpeg absent, no available engine)
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from typing import Any

from src.cli._common import (
    EXIT_MISSING_DEP,
    EXIT_OK,
    add_output_mode_flags,
    missing_module_hint,
)


def add_parser(subparsers: argparse._SubParsersAction) -> None:
    p = subparsers.add_parser(
        "doctor",
        help="Check system requirements (ffmpeg, GPU, disk, engines).",
        description=(
            "Run system health checks and report which engines are ready.\n\n"
            "Exit codes:\n"
            "  0  all required components present\n"
            "  2  a required dependency is missing\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    add_output_mode_flags(
        p,
        json_help=(
            "Emit one check object per line (NDJSON) with fields: "
            "name, status, required, detail; "
            "followed by a summary object with fields: "
            "kind, status, required_missing, exit_code."
        ),
        quiet_help='Print only "doctor: OK" or "doctor: FAIL — required components missing".',
    )
    p.set_defaults(func=run)


def run(args: argparse.Namespace) -> int:
    json_mode: bool = getattr(args, "json", False)
    quiet: bool = getattr(args, "quiet", False)

    checks: list[dict[str, Any]] = []
    any_required_missing = False

    # ------------------------------------------------------------------
    # 1. ffmpeg
    # ------------------------------------------------------------------
    from src.ffmpeg_path import get_ffmpeg_exe
    ffmpeg = get_ffmpeg_exe()
    ffmpeg_ok = ffmpeg is not None
    if not ffmpeg_ok:
        any_required_missing = True
    checks.append({
        "name": "ffmpeg",
        "status": "ok" if ffmpeg_ok else "missing",
        "required": True,
        "detail": ffmpeg if ffmpeg_ok else "Not found — install ffmpeg and add to PATH.",
    })

    # ------------------------------------------------------------------
    # 2. GPU
    # ------------------------------------------------------------------
    gpu = None
    _gpu_err = ""
    try:
        from src.system_checks import detect_gpu
        gpu = detect_gpu()
    except Exception as exc:
        _gpu_err = str(exc)

    if gpu is not None and gpu.has_nvidia:
        gpu_status = "ok"
        gpu_detail = f"{gpu.gpu_name}, {gpu.vram_mb} MB VRAM, driver {gpu.driver_version}"
    elif gpu is not None:
        gpu_status = "not_found"
        gpu_detail = "No NVIDIA GPU detected (Chatterbox engine needs one)."
    else:
        gpu_status = "error"
        gpu_detail = _gpu_err or "GPU detection failed."
    checks.append({
        "name": "gpu",
        "status": gpu_status,
        "required": False,  # GPU is required only for Chatterbox, not the CLI
        "detail": gpu_detail,
    })

    # ------------------------------------------------------------------
    # 3. Disk space (output drive)
    # ------------------------------------------------------------------
    try:
        from src.app_config import load
        from src.synthesis_orchestrator import default_output_dir
        from src.system_checks import check_disk_space
        chosen = load().output_dir  # Save to in the app
        out_dir = chosen if os.path.isdir(chosen) else default_output_dir()
        disk = check_disk_space(str(out_dir))
        disk_ok = disk.free_gb >= 1.0
        disk_detail = f"{disk.free_gb:.1f} GB free of {disk.total_gb:.1f} GB on {disk.path}"
        if not disk_ok:
            disk_detail += " (low — synthesis needs at least 1 GB free)"
    except Exception as exc:
        disk_ok = False
        disk_detail = f"Disk check failed: {exc}"
    checks.append({
        "name": "disk",
        "status": "ok" if disk_ok else "warning",
        "required": False,
        "detail": disk_detail,
    })

    # ------------------------------------------------------------------
    # 4. Python version
    # ------------------------------------------------------------------
    major, minor = sys.version_info.major, sys.version_info.minor
    py_ok = (major, minor) >= (3, 10)
    checks.append({
        "name": "python",
        "status": "ok" if py_ok else "warning",
        "required": False,
        "detail": f"Python {major}.{minor} ({sys.executable})",
    })

    # ------------------------------------------------------------------
    # 5. Engines
    # ------------------------------------------------------------------
    try:
        from src import engine_registry  # noqa: F401 — populates registry
        from src.tts_base import list_engines
        engines = list_engines()
    except Exception as exc:
        engines = []
        checks.append({
            "name": "engine_registry",
            "status": "error",
            "required": True,
            "detail": f"Could not load engine registry: {exc}"
                      f"{missing_module_hint(exc)}",
        })
        any_required_missing = True

    available_count = 0
    for eng in engines:
        try:
            status = eng.check_status()
        except Exception as exc:
            status_str = "error"
            detail = str(exc)
        else:
            status_str = "ok" if status.available else "unavailable"
            detail = status.reason if not status.available else eng.display_name
            if status.available:
                available_count += 1
        checks.append({
            "name": f"engine:{eng.id}",
            "status": status_str,
            "required": False,
            "detail": detail,
        })

    if engines and available_count == 0:
        any_required_missing = True
        checks.append({
            "name": "engines_available",
            "status": "missing",
            "required": True,
            "detail": "No TTS engines are available — install at least one (e.g. pip install edge-tts).",
        })

    # ------------------------------------------------------------------
    # 5b. Chatterbox venv health — import + version-drift probe
    # ------------------------------------------------------------------
    # check_status() above is presence-only (it must stay cheap). A venv can
    # exist yet fail to load because its package versions drifted — most often
    # a transformers newer than chatterbox-tts==0.1.7 targets, which surfaces
    # only as the cryptic "Could not import module 'LlamaModel'" at synth time.
    # Probe the venv here so doctor catches that and names the drifted package.
    try:
        from src.launcher_bridge import resolve_chatterbox_python
        venv_py = resolve_chatterbox_python()
    except Exception:  # noqa: BLE001 — never let probe setup break doctor
        venv_py = None
    if venv_py is not None:
        try:
            from src import version_manifest
            # Cheap mode: compare installed versions to the pins without
            # importing torch (~2s), so `doctor` stays fast. Version drift is
            # the cause of the reported breakage; a deeper import probe would
            # add ~10-15s to every doctor run for little extra signal.
            health = version_manifest.probe_venv(venv_py, timeout=20, deep=False)
        except Exception as exc:  # noqa: BLE001
            checks.append({
                "name": "engine:chatterbox_grandmom:health",
                "status": "error",
                "required": False,
                "detail": f"Health probe could not run: {exc}",
            })
        else:
            if health.probe_failed:
                # Could not determine health — report but do not claim broken.
                health_status = "unavailable"
                health_detail = health.summary()
            elif health.healthy:
                health_status = "ok"
                health_detail = (
                    "Chatterbox venv versions match the pinned set."
                )
            else:
                health_status = "error"
                health_detail = (
                    health.summary()
                    + " Repair: audiobookmaker engines repair chatterbox_grandmom"
                )
            checks.append({
                "name": "engine:chatterbox_grandmom:health",
                "status": health_status,
                "required": False,
                "detail": health_detail,
            })

    # ------------------------------------------------------------------
    # 6. CLI install health (shim on PATH, GUI shadow, which venv)
    # ------------------------------------------------------------------
    # Advisory: if doctor is running, the CLI works in *this* shell — but the
    # console-script shim may still be missing from PATH for a fresh shell, or
    # the bare `audiobookmaker` name may be shadowed by the installed GUI on
    # Windows. Surface those so "the CLI command doesn't work" is diagnosable.
    try:
        from src.cli.install_check import diagnose as diagnose_cli_install
        checks.extend(diagnose_cli_install())
    except Exception as exc:  # noqa: BLE001 — never let the probe break doctor
        checks.append({
            "name": "cli:install",
            "status": "error",
            "required": False,
            "detail": f"CLI install check failed: {exc}",
        })

    # ------------------------------------------------------------------
    # Output
    # ------------------------------------------------------------------
    exit_code = EXIT_MISSING_DEP if any_required_missing else EXIT_OK

    if json_mode:
        for check in checks:
            print(json.dumps(check), flush=True)
        # Emit a terminal summary line so consumers get pass/fail without
        # having to aggregate every per-check row themselves.
        required_missing = [
            c["name"]
            for c in checks
            if c.get("required") and c.get("status") in ("missing", "not_found", "unavailable", "error")
        ]
        summary = {
            "kind": "summary",
            "status": "fail" if any_required_missing else "pass",
            "required_missing": required_missing,
            "exit_code": exit_code,
        }
        print(json.dumps(summary), flush=True)
    elif not quiet:
        _print_table(checks)
    else:
        # quiet mode: print summary line only
        if any_required_missing:
            print("doctor: FAIL — required components missing", flush=True)
        else:
            print("doctor: OK", flush=True)

    return exit_code


def _print_table(checks: list[dict]) -> None:
    """Print a human-readable table of check results."""
    STATUS_ICON = {
        "ok": "OK ",
        "warning": "WRN",
        "missing": "ERR",
        "unavailable": "---",
        "error": "ERR",
        "not_found": "---",
    }
    print(f"{'Name':<30}  {'Status':<12}  Detail")
    print("-" * 80)
    for check in checks:
        icon = STATUS_ICON.get(check["status"], "???")
        print(f"  {check['name']:<28}  [{icon}]         {check['detail']}")
    print()
