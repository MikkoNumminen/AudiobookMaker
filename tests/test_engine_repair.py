"""Tests for the engine repair path — force_reinstall + 'engines repair'.

A drifted Chatterbox venv (e.g. a transformers newer than chatterbox-tts
targets) is repaired by force-reinstalling the pinned set. These tests lock
in that the force flag reaches pip and that 'engines repair' dispatches to
force_reinstall rather than a plain install.
"""

from __future__ import annotations

import os
import sys
import threading
from unittest import mock
from unittest.mock import MagicMock

import pytest

import src.engine_installer as ei
from src.engine_installer import ChatterboxInstaller, PiperInstaller
from src.torch_builds import GPU_BUILDS


def _noop_progress(_p) -> None:
    pass


def _cli(*args: str):
    import subprocess

    return subprocess.run(
        [sys.executable, "-m", "src.cli", *args],
        capture_output=True,
        text=True,
        env=os.environ.copy(),
    )


def _main_pip_calls(run_mock):
    """Return pip calls whose argv installs the main package set."""
    out = []
    for call in run_mock.call_args_list:
        argv = call.args[0]
        if any("chatterbox-tts" in str(tok) for tok in argv):
            out.append(argv)
    return out


def test_installed_torch_version_reads_the_build(tmp_path) -> None:
    inst = ChatterboxInstaller(venv_path=tmp_path / "venv")
    with mock.patch("subprocess.run", return_value=MagicMock(
            returncode=0, stdout="2.6.0+cu124\n")):
        assert inst._installed_torch_version(tmp_path / "py.exe") == "2.6.0+cu124"
    # torch missing or broken -> None (the rebuild path handles it)
    with mock.patch("subprocess.run", return_value=MagicMock(
            returncode=1, stdout="")):
        assert inst._installed_torch_version(tmp_path / "py.exe") is None
    with mock.patch("subprocess.run", side_effect=OSError("boom")):
        assert inst._installed_torch_version(tmp_path / "py.exe") is None


# ---------------------------------------------------------------------------
# _pip_install force flag
# ---------------------------------------------------------------------------


class TestPipInstallForce:
    @pytest.fixture(autouse=True)
    def _cu124_machine(self):
        # Pin the build choice and the installed-torch probe so these tests
        # neither query this machine's GPU nor depend on what it has.
        with mock.patch.object(
            ChatterboxInstaller, "_select_torch_build",
            return_value=(GPU_BUILDS[0], ""),
        ), mock.patch.object(
            ChatterboxInstaller, "_installed_torch_version", return_value=None,
        ):
            yield

    def test_force_adds_force_reinstall_to_main_step(self, tmp_path) -> None:
        inst = ChatterboxInstaller(venv_path=tmp_path / "venv")
        with mock.patch.object(
            ei, "_run_subprocess", return_value=MagicMock(returncode=0)
        ) as run:
            inst._pip_install(
                tmp_path / "py.exe", _noop_progress, threading.Event(), force=True
            )
        main_calls = _main_pip_calls(run)
        assert main_calls, "expected a main-packages pip call"
        assert "--force-reinstall" in main_calls[-1]

    def test_no_force_omits_force_reinstall(self, tmp_path) -> None:
        inst = ChatterboxInstaller(venv_path=tmp_path / "venv")
        with mock.patch.object(
            ei, "_run_subprocess", return_value=MagicMock(returncode=0)
        ) as run:
            inst._pip_install(
                tmp_path / "py.exe", _noop_progress, threading.Event(), force=False
            )
        main_calls = _main_pip_calls(run)
        assert main_calls
        assert "--force-reinstall" not in main_calls[-1]

    def test_force_leaves_matching_torch_step_untouched(self, tmp_path) -> None:
        # When the venv already holds the selected build, the torch step is NOT
        # force-reinstalled (no wasteful multi-GB re-download) and never carries
        # --no-deps (that flag is only for the main package step).
        inst = ChatterboxInstaller(venv_path=tmp_path / "venv")
        with mock.patch.object(
                 inst, "_installed_torch_version",
                 return_value=GPU_BUILDS[0].local_version,
             ), \
             mock.patch.object(
                 ei, "_run_subprocess", return_value=MagicMock(returncode=0)
             ) as run:
            inst._pip_install(
                tmp_path / "py.exe", _noop_progress, threading.Event(), force=True
            )
        torch_calls = [
            c.args[0] for c in run.call_args_list
            if any("torch==" in str(tok) for tok in c.args[0])
        ]
        assert torch_calls, "expected a torch pip call"
        for argv in torch_calls:
            assert "--force-reinstall" not in argv
            assert "--no-deps" not in argv

    @pytest.mark.parametrize("force", [True, False])
    def test_other_installed_build_is_force_reinstalled(self, tmp_path, force) -> None:
        # A different build (a CPU wheel an old repair pulled in) is replaced
        # in-place from the selected build's index, on install and repair alike.
        inst = ChatterboxInstaller(venv_path=tmp_path / "venv")
        with mock.patch.object(
                 inst, "_installed_torch_version", return_value="2.6.0+cpu",
             ), \
             mock.patch.object(
                 ei, "_run_subprocess", return_value=MagicMock(returncode=0)
             ) as run:
            inst._pip_install(
                tmp_path / "py.exe", _noop_progress, threading.Event(), force=force
            )
        torch_calls = [
            c.args[0] for c in run.call_args_list
            if any("torch==" in str(tok) for tok in c.args[0])
        ]
        assert torch_calls
        assert "--force-reinstall" in torch_calls[-1]
        assert GPU_BUILDS[0].index_url in torch_calls[-1]

    def test_force_adds_no_deps_to_main_step(self, tmp_path) -> None:
        # Without --no-deps, --force-reinstall reinstalls chatterbox-tts's torch
        # dependency from PyPI (a CPU wheel), clobbering the cu124 CUDA torch and
        # breaking synth with "Torch not compiled with CUDA enabled".
        inst = ChatterboxInstaller(venv_path=tmp_path / "venv")
        with mock.patch.object(
            ei, "_run_subprocess", return_value=MagicMock(returncode=0)
        ) as run:
            inst._pip_install(
                tmp_path / "py.exe", _noop_progress, threading.Event(), force=True
            )
        main_calls = _main_pip_calls(run)
        assert main_calls
        assert "--no-deps" in main_calls[-1]

    def test_no_force_omits_no_deps(self, tmp_path) -> None:
        inst = ChatterboxInstaller(venv_path=tmp_path / "venv")
        with mock.patch.object(
            ei, "_run_subprocess", return_value=MagicMock(returncode=0)
        ) as run:
            inst._pip_install(
                tmp_path / "py.exe", _noop_progress, threading.Event(), force=False
            )
        main_calls = _main_pip_calls(run)
        assert main_calls
        assert "--no-deps" not in main_calls[-1]


# ---------------------------------------------------------------------------
# force_reinstall wiring
# ---------------------------------------------------------------------------


class TestForceReinstall:
    def test_chatterbox_force_reinstall_calls_install_with_force(self, tmp_path) -> None:
        inst = ChatterboxInstaller(venv_path=tmp_path / "venv")
        with mock.patch.object(ChatterboxInstaller, "install") as mock_install:
            inst.force_reinstall(_noop_progress, threading.Event())
        mock_install.assert_called_once()
        assert mock_install.call_args.kwargs.get("force") is True

    def test_a_repair_of_piper_replaces_a_damaged_voice(self) -> None:
        inst = PiperInstaller()
        names = ("fi_FI-harri-medium.onnx", "fi_FI-harri-medium.onnx.json")
        for name in names:
            (inst._voice_dir / name).write_bytes(b"cut short")

        def download(_url, dest, **_kw):
            dest.write_bytes(b"complete")

        with mock.patch("src.engine_installer._download_file",
                        side_effect=download) as fetched:
            inst.install(_noop_progress, threading.Event())
            fetched.assert_not_called()
            inst.force_reinstall(_noop_progress, threading.Event())
        try:
            assert all((inst._voice_dir / n).read_bytes() == b"complete"
                       for n in names)
        finally:
            inst.remove()


# ---------------------------------------------------------------------------
# CLI: engines repair
# ---------------------------------------------------------------------------


class TestEnginesRepairCli:
    def test_repair_unknown_engine_exits_1(self) -> None:
        assert _cli("engines", "repair", "unknown_engine_xyz").returncode == 1

    def test_repair_without_id_exits_2(self) -> None:
        assert _cli("engines", "repair").returncode == 2

    def test_repair_help_works(self) -> None:
        result = _cli("engines", "repair", "--help")
        assert result.returncode == 0
        assert "repair" in result.stdout.lower()

    def test_repair_dispatches_to_force_reinstall(self) -> None:
        from src.cli.__main__ import main
        from src.engine_installer import InstallProgress

        called: dict[str, bool] = {}

        def _fake_force(self, progress_cb, cancel_event) -> None:
            called["force_reinstall"] = True
            progress_cb(
                InstallProgress(
                    step=1, total_steps=1, step_label="Done", done=True, message="ok"
                )
            )

        with (
            mock.patch.object(PiperInstaller, "check_prerequisites", return_value=[]),
            mock.patch.object(PiperInstaller, "force_reinstall", _fake_force),
            mock.patch.object(PiperInstaller, "install", side_effect=AssertionError(
                "repair must not call install() directly"
            )),
        ):
            rc = main(["engines", "repair", "piper"])
        assert called.get("force_reinstall") is True
        assert rc == 0
