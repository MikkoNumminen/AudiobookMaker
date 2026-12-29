"""Installing and repairing the engine when something is in the way."""
from __future__ import annotations

import ntpath
import subprocess
import sys
import threading
from pathlib import Path
from unittest.mock import patch

import pytest

from src import engine_installer as ei
from src.engine_installer import _STRINGS, ChatterboxInstaller
from src.system_checks import (
    DiskInfo, GpuInfo, check_output_disk_space, detect_gpu, find_python311)


@pytest.fixture
def installed(tmp_path):
    """An engine folder that looks complete."""
    inst = ChatterboxInstaller(venv_path=tmp_path / "venv")
    inst.ui_lang = "en"
    inst._venv_python.parent.mkdir(parents=True)
    inst._venv_python.write_bytes(b"")
    assert inst.is_installed()
    return inst


def _steps(inst, **overrides):
    """Install with every slow step replaced."""
    mocks = dict(
        _ensure_python311=lambda *a: Path(sys.executable),
        _require_network=lambda: None,
        _pip_works=lambda: True,
        _pip_install=lambda *a, **k: None,
        _import_error=lambda *a: None,
        _prefetch_models=lambda *a: None,
        _apply_patch=lambda *a: None,
        _smoke_test=lambda *a: None,
    )
    mocks.update(overrides)
    return patch.multiple(inst, **mocks)


def test_repair_without_internet_leaves_a_working_engine_working(installed):
    with patch("urllib.request.urlopen", side_effect=OSError("no route")), \
            pytest.raises(RuntimeError, match="no route"):
        installed.force_reinstall(lambda p: None, threading.Event())
    assert installed.is_installed()


def test_an_environment_whose_python_is_gone_is_made_again(installed):
    made = []

    def make(cmd, **_kw):
        made.append(cmd)
        # venv accepts the folder that already holds the marker
        assert installed._install_marker.exists()
        installed._venv_python.parent.mkdir(parents=True)
        installed._venv_python.write_bytes(b"new")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    with _steps(installed, _pip_works=lambda: False), \
            patch("src.engine_installer.subprocess.run", side_effect=make):
        installed.install(lambda p: None, threading.Event())
    assert made and "venv" in made[0]
    assert installed._venv_python.read_bytes() == b"new"
    assert installed.is_installed()


def test_a_plain_install_also_rebuilds_a_broken_environment(installed):
    """After a failed Repair the page offers only Install."""
    answers = ["ImportError: DLL load failed", None]
    with _steps(installed, _smoke_test=lambda *a: answers.pop(0)), \
            patch.object(installed, "_create_venv",
                         return_value=installed._venv_python), \
            patch.object(installed, "remove") as remove:
        installed.install(lambda p: None, threading.Event())
    remove.assert_called_once()
    assert not answers


def test_a_venv_can_be_made_around_the_marker(tmp_path):
    """The marker is written before the environment exists."""
    inst = ChatterboxInstaller(venv_path=tmp_path / "venv")
    inst._mark_incomplete()
    assert inst._create_venv(Path(sys.executable), lambda p: None).exists()
    assert not inst.is_installed()
    assert inst._pip_works()


def test_a_failed_step_says_why(installed):
    failed = subprocess.CompletedProcess(
        [], 1, "Collecting torch\nERROR: No space left on device", "")
    with patch.object(ei, "_run_subprocess", return_value=failed), \
            patch.object(installed, "_installed_torch_version", return_value=None), \
            patch.object(ei, "detect_gpu", return_value=GpuInfo()), \
            patch.object(ei, "detect_compute_capabilities", return_value=[]), \
            pytest.raises(RuntimeError, match="No space left on device"):
        installed._pip_install(
            installed._venv_python, lambda p: None, threading.Event())


def test_half_deleted_is_not_installed(installed):
    with patch("shutil.rmtree", side_effect=PermissionError("in use")), \
            pytest.raises(PermissionError):
        installed.remove()
    with patch("src.launcher_bridge.resolve_chatterbox_python", return_value=None):
        assert not installed.is_installed()


def test_repair_needs_less_disk_than_a_first_install(
    installed, tmp_path, monkeypatch,
):
    gpu = GpuInfo(has_nvidia=True, vram_mb=8192)
    disk = DiskInfo(free_gb=9.0, total_gb=500.0)
    with patch.object(ei, "detect_gpu", return_value=gpu), \
            patch.object(ei, "check_disk_space", return_value=disk):
        assert "12 GB" in installed.check_prerequisites("en")[0]
        fresh = ChatterboxInstaller(venv_path=tmp_path / "other")
        assert "16 GB" in fresh.check_prerequisites("en")[0]
        # With the models on the disk only the packages are left.
        monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path / "hub"))
        for folder, names in ei._model_snapshots():
            for name in names:
                (folder / name).parent.mkdir(parents=True, exist_ok=True)
                (folder / name).write_bytes(b"x")
        assert installed.check_prerequisites("en") == []
        assert fresh.check_prerequisites("en") == []


def test_progress_is_in_the_users_language(installed):
    events = []
    with _steps(installed):
        installed.install(events.append, threading.Event())
    finnish = set(_STRINGS["fi"].values()) - set(_STRINGS["en"].values())
    assert events[-1].done
    assert not {e.step_label for e in events} & finnish
    assert _STRINGS["fi"].keys() == _STRINGS["en"].keys()


# ------------------------------------------------------------- the machine

def _answers(*replies):
    replies = list(replies)

    def run(cmd, **_kw):
        reply = replies.pop(0) if replies else OSError("gone")
        if isinstance(reply, Exception):
            raise reply
        return subprocess.CompletedProcess(cmd, 0, reply, "")
    return patch("src.system_checks.subprocess.run", side_effect=run)


@pytest.mark.parametrize("problem", [
    OSError(1260, "blocked by group policy"), PermissionError("denied"),
    subprocess.TimeoutExpired("x", 1), None])
def test_a_tool_that_cannot_be_asked_stops_nothing(problem):
    with _answers(problem, problem, problem):
        assert not detect_gpu().has_nvidia
    with _answers(problem, problem, problem), \
            patch("src.system_checks.shutil.which", return_value=None):
        find_python311()


def test_the_card_with_the_most_memory_counts():
    with _answers("GT 1030, 551.1, 2048\nRTX 3090, 551.1, 24576\nX, 1, [N/A]"):
        assert detect_gpu().vram_mb == 24576


def test_the_temporary_folder_needs_room_too():
    """Edge keeps its working files on the system drive."""
    def disk(path):
        full = str(path) == "C:/Temp"
        return DiskInfo(free_gb=1.0 if full else 500.0, total_gb=1000.0)

    with patch("src.system_checks.check_disk_space", side_effect=disk), \
            patch("src.system_checks.os.path.splitdrive", ntpath.splitdrive), \
            patch("src.system_checks.os.path.abspath", str), \
            patch("src.system_checks.tempfile.gettempdir", return_value="C:/Temp"):
        assert not check_output_disk_space("D:/book.mp3", 1_000_000, "edge")[0]
        assert check_output_disk_space("D:/book.mp3", 1_000_000,
                                       "chatterbox_grandmom")[0]


def test_an_unreadable_drive_is_not_a_full_one():
    with patch("src.system_checks.check_disk_space", return_value=DiskInfo()):
        assert check_output_disk_space("D:/book.mp3", 1_000_000, "edge")[0]


def test_a_release_candidate_is_older_than_the_final():
    from src.auto_updater import _version_key as key

    assert key("3.9.9") < key("v4.0.0-rc1") < key("4.0.0") < key("4.0.1")
    assert key("4.0.3-rc1") > key("4.0.2")
