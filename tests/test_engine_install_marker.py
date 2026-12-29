"""Tests for the install-incomplete marker + Repair clean-rebuild escalation.

The Chatterbox install writes a `.install-incomplete` sentinel inside the venv
the moment the venv is created and removes it only after the post-install smoke
test passes. While the marker is present the engine must read as NOT installed /
NOT available, so a Convert can't be launched against a half-built venv (which
fails and can corrupt the in-progress pip install). A repair (`force=True`) that
still fails its smoke test escalates once to deleting the venv and rebuilding
from scratch — the only way to fix a corrupt torch.
"""

from __future__ import annotations

import threading
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from src.engine_installer import (
    ChatterboxInstaller,
    INSTALL_INCOMPLETE_MARKER,
    is_base_revision_pinned,
    is_install_incomplete,
)


def _mocked_install_steps(inst):
    """Patch every real install step except _smoke_test, which the caller
    controls. Returns the patch context managers as a list to enter."""
    return [
        patch.object(inst, "_ensure_python311", return_value=Path("/fake/py")),
        patch.object(inst, "_create_venv", return_value=Path("/fake/venv-py")),
        patch.object(inst, "_pip_install"),
        patch.multiple(inst, _prefetch_models=MagicMock(),
                       _import_error=MagicMock(return_value=None)),
        patch.object(inst, "_apply_patch"),
    ]


class TestIncompleteMarkerHelper:
    def test_marker_absent_then_present(self, tmp_path):
        venv = tmp_path / "venv"
        venv.mkdir()
        venv_python = venv / "Scripts" / "python.exe"  # need not exist

        assert is_install_incomplete(venv_python) is False
        (venv / INSTALL_INCOMPLETE_MARKER).write_text("installing")
        assert is_install_incomplete(venv_python) is True

    def test_bad_path_is_not_incomplete(self):
        # A nonsense path must not raise — just report "not incomplete".
        assert is_install_incomplete("") is False


class TestBaseRevisionPinnedHelper:
    """is_base_revision_pinned flags a venv whose chatterbox library still has
    the unpatched revision="main" — the state that makes synthesis silently
    re-download the floating 'main' weights. Conservative: only a positive
    sighting reports unpinned; anything unreadable reads as OK."""

    def _write_mtl(self, tmp_path, body: str) -> Path:
        sp = tmp_path / "venv" / "Lib" / "site-packages" / "chatterbox"
        sp.mkdir(parents=True)
        (sp / "mtl_tts.py").write_text(body, encoding="utf-8")
        return tmp_path / "venv" / "Scripts" / "python.exe"  # need not exist

    def test_unpinned_source_reads_not_pinned(self, tmp_path):
        venv_python = self._write_mtl(
            tmp_path, 'def from_pretrained(cls):\n    dl(repo, revision="main")\n'
        )
        assert is_base_revision_pinned(venv_python) is False

    def test_pinned_source_reads_pinned(self, tmp_path):
        venv_python = self._write_mtl(
            tmp_path, 'def from_pretrained(cls):\n    dl(repo, revision="ef85ce7")\n'
        )
        assert is_base_revision_pinned(venv_python) is True

    def test_missing_library_is_not_blocked(self, tmp_path):
        # No chatterbox lib present → can't tell → don't block a working engine.
        venv_python = tmp_path / "venv" / "Scripts" / "python.exe"
        assert is_base_revision_pinned(venv_python) is True

    def test_bad_path_is_not_blocked(self):
        assert is_base_revision_pinned("") is True

    def test_unreadable_library_is_not_blocked(self, tmp_path, monkeypatch):
        # File present (found) but read_text raises → conservative True, never
        # block a working engine over an I/O hiccup.
        venv_python = self._write_mtl(tmp_path, 'revision="main"')
        import src.engine_installer as ei

        def _boom(*a, **k):
            raise OSError("unreadable")

        monkeypatch.setattr(ei.Path, "read_text", _boom)
        assert is_base_revision_pinned(venv_python) is True

    def test_corrupt_non_utf8_library_is_not_blocked(self, tmp_path):
        # A non-UTF-8 mtl_tts.py (plausible on a partially-overwritten file
        # during the interrupted install this targets) raises UnicodeDecodeError
        # — a ValueError, not OSError. The conservative contract must still hold
        # (return True), not crash check_status.
        venv = tmp_path / "venv"
        sp = venv / "Lib" / "site-packages" / "chatterbox"
        sp.mkdir(parents=True)
        (sp / "mtl_tts.py").write_bytes(b'\xff\xfe revision="main"')
        venv_python = venv / "Scripts" / "python.exe"
        assert is_base_revision_pinned(venv_python) is True

    def test_malformed_path_is_not_blocked(self):
        # A null-byte path makes Path.resolve raise ValueError → the venv-root
        # guard returns the conservative True (covers that except branch).
        assert is_base_revision_pinned("v\x00env/Scripts/python.exe") is True


class TestChatterboxPkgFile:
    """_chatterbox_pkg_file resolves the installed chatterbox source across the
    Windows and POSIX venv layouts, with the POSIX interpreter dir derived from
    PYTHON_VERSION so the install patches and the pin check never desync."""

    def test_posix_dir_tracks_python_version(self):
        from src.engine_installer import _VENV_POSIX_SITE, PYTHON_VERSION

        major, minor = PYTHON_VERSION.split(".")[:2]
        assert _VENV_POSIX_SITE == f"python{major}.{minor}"

    def test_finds_windows_layout(self, tmp_path):
        from src.engine_installer import _chatterbox_pkg_file

        f = tmp_path / "Lib" / "site-packages" / "chatterbox" / "mtl_tts.py"
        f.parent.mkdir(parents=True)
        f.write_text("x", encoding="utf-8")
        assert _chatterbox_pkg_file(tmp_path, "mtl_tts.py") == f

    def test_finds_posix_nested_layout(self, tmp_path):
        from src.engine_installer import _chatterbox_pkg_file, _VENV_POSIX_SITE

        f = (
            tmp_path / "lib" / _VENV_POSIX_SITE / "site-packages" / "chatterbox"
            / "models" / "t3" / "inference" / "alignment_stream_analyzer.py"
        )
        f.parent.mkdir(parents=True)
        f.write_text("x", encoding="utf-8")
        assert _chatterbox_pkg_file(
            tmp_path, "models", "t3", "inference", "alignment_stream_analyzer.py"
        ) == f

    def test_missing_returns_none(self, tmp_path):
        from src.engine_installer import _chatterbox_pkg_file

        assert _chatterbox_pkg_file(tmp_path, "mtl_tts.py") is None


class TestBaseModelPinLogsOnSkip:
    """_pin_base_model_revision logs loudly when it can't pin (count != 1).
    With check_status now gating on the pin, a silent skip would look like a
    Repair that does nothing — the log makes the diagnosis visible."""

    def test_warns_on_multiple_revision_main(self, tmp_path, caplog):
        import logging

        inst = ChatterboxInstaller(venv_path=tmp_path / "venv")
        f = (
            tmp_path / "venv" / "Lib" / "site-packages" / "chatterbox" / "mtl_tts.py"
        )
        f.parent.mkdir(parents=True)
        # Two occurrences → the count guard skips the patch.
        f.write_text('a = revision="main"\nb = revision="main"\n', encoding="utf-8")

        with caplog.at_level(logging.WARNING, logger="src.engine_installer"):
            inst._pin_base_model_revision()

        assert any("cannot pin" in r.getMessage().lower() for r in caplog.records)
        # Graceful: the source is left unpatched (install must not break).
        assert f.read_text(encoding="utf-8").count('revision="main"') == 2


class TestIsInstalledMarkerAware:
    def test_present_venv_with_marker_reads_not_installed(self, tmp_path):
        inst = ChatterboxInstaller(venv_path=tmp_path / "venv")
        py = inst._venv_python
        py.parent.mkdir(parents=True)
        py.write_text("")  # fake interpreter so the first branch is taken

        assert inst.is_installed() is True  # no marker yet
        inst._install_marker.write_text("installing")
        assert inst.is_installed() is False  # incomplete → not installed


class TestInstallMarkerLifecycle:
    def test_marker_present_during_install_cleared_on_success(self, tmp_path):
        inst = ChatterboxInstaller(venv_path=tmp_path / "venv")
        inst._venv_path.mkdir(parents=True)  # so the marker can be written

        seen = {}

        def smoke(_venv_py, _cancel):
            seen["marked_during"] = inst._install_marker.exists()
            return None  # success

        ctxs = _mocked_install_steps(inst)
        ctxs.append(patch.object(inst, "_smoke_test", side_effect=smoke))
        with ctxs[0], ctxs[1], ctxs[2], ctxs[3], ctxs[4], ctxs[5]:
            events = []
            inst.install(events.append, threading.Event())

        assert seen["marked_during"] is True        # marked while installing
        assert not inst._install_marker.exists()      # cleared on success
        assert any(e.done for e in events)

    def test_marker_left_on_smoke_failure(self, tmp_path):
        inst = ChatterboxInstaller(venv_path=tmp_path / "venv")
        inst._venv_path.mkdir(parents=True)

        ctxs = _mocked_install_steps(inst)
        ctxs.append(patch.object(inst, "_smoke_test", return_value="boom"))
        with ctxs[0], ctxs[1], ctxs[2], ctxs[3], ctxs[4], ctxs[5]:
            events = []
            inst.install(events.append, threading.Event())

        # A non-force install that fails smoke leaves the marker → the venv
        # correctly reads as incomplete and the user is told it failed.
        assert inst._install_marker.exists()
        assert any(e.error for e in events)


class TestInstallPinsUnconditionally:
    """install() pins the base-model revision even when _apply_patch
    early-returns (e.g. a reused venv whose gemination patch is already
    applied). The pin used to be nested inside _apply_patch and got skipped on
    those paths, so a plain Install over a geminated-but-unpinned venv failed
    its smoke test with only Repair able to recover."""

    def test_pin_runs_when_apply_patch_is_a_noop(self, tmp_path):
        inst = ChatterboxInstaller(venv_path=tmp_path / "venv")
        inst._venv_path.mkdir(parents=True)

        # _mocked_install_steps stubs _apply_patch to a no-op — the same effect
        # as its early-return when gemination is already applied.
        pin_mock = MagicMock()
        ctxs = _mocked_install_steps(inst)
        ctxs.append(patch.object(inst, "_smoke_test", return_value=None))
        ctxs.append(patch.object(inst, "_pin_base_model_revision", pin_mock))
        with ctxs[0], ctxs[1], ctxs[2], ctxs[3], ctxs[4], ctxs[5], ctxs[6]:
            events = []
            inst.install(events.append, threading.Event())

        # The pin ran independently of _apply_patch — this is the regression
        # guard: with the old nesting it would not have been called at all.
        pin_mock.assert_called_once()
        assert any(e.done for e in events)


class TestRepairEscalation:
    def test_repair_escalates_to_clean_rebuild_on_corruption(self, tmp_path):
        inst = ChatterboxInstaller(venv_path=tmp_path / "venv")
        inst._venv_path.mkdir(parents=True)

        # First (force-reinstall) smoke fails with a corruption-shaped error;
        # the rebuild's smoke passes.
        smoke_results = ["ImportError: DLL load failed while importing _C", None]

        def smoke(_venv_py, _cancel):
            return smoke_results.pop(0)

        remove_mock = MagicMock(return_value=True)
        ctxs = _mocked_install_steps(inst)
        ctxs.append(patch.object(inst, "_smoke_test", side_effect=smoke))
        ctxs.append(patch.object(inst, "remove", remove_mock))
        with ctxs[0], ctxs[1], ctxs[2], ctxs[3], ctxs[4], ctxs[5], ctxs[6]:
            events = []
            inst.force_reinstall(events.append, threading.Event())

        remove_mock.assert_called_once()        # the corrupt venv was deleted
        assert smoke_results == []               # force attempt + rebuild attempt
        assert any(e.done for e in events)        # rebuild succeeded
        assert not any(e.error for e in events)

    def test_repair_rebuild_failure_reports_error_without_looping(self, tmp_path):
        inst = ChatterboxInstaller(venv_path=tmp_path / "venv")
        inst._venv_path.mkdir(parents=True)

        remove_mock = MagicMock(return_value=True)
        ctxs = _mocked_install_steps(inst)
        ctxs.append(patch.object(
            inst, "_smoke_test", return_value="ImportError: DLL load failed"
        ))
        ctxs.append(patch.object(inst, "remove", remove_mock))
        with ctxs[0], ctxs[1], ctxs[2], ctxs[3], ctxs[4], ctxs[5], ctxs[6]:
            events = []
            inst.force_reinstall(events.append, threading.Event())

        remove_mock.assert_called_once()        # escalated exactly once, no loop
        assert any(e.error for e in events)       # final failure surfaced
        assert not any(e.done for e in events)

    def test_repair_does_not_rebuild_on_environmental_failure(self, tmp_path):
        # A CUDA-runtime smoke failure is environmental, not corruption — a
        # clean rebuild can't fix it, so do NOT delete+rebuild; report directly.
        inst = ChatterboxInstaller(venv_path=tmp_path / "venv")
        inst._venv_path.mkdir(parents=True)

        remove_mock = MagicMock(return_value=True)
        ctxs = _mocked_install_steps(inst)
        ctxs.append(patch.object(
            inst, "_smoke_test",
            return_value="RuntimeError: Found no NVIDIA driver on your system",
        ))
        ctxs.append(patch.object(inst, "remove", remove_mock))
        with ctxs[0], ctxs[1], ctxs[2], ctxs[3], ctxs[4], ctxs[5], ctxs[6]:
            events = []
            inst.force_reinstall(events.append, threading.Event())

        remove_mock.assert_not_called()         # no wasted rebuild
        assert any(e.error for e in events)
        assert not any(e.done for e in events)

    def test_repair_rebuilds_on_winerror_126_dll_failure(self, tmp_path):
        # The common Windows corruption: a missing dependency DLL surfaces as
        # OSError [WinError 126] "Error loading ...", NOT an ImportError — it
        # must still trigger the clean rebuild (this is exactly a corrupt torch).
        inst = ChatterboxInstaller(venv_path=tmp_path / "venv")
        inst._venv_path.mkdir(parents=True)
        smoke_results = [
            "OSError: [WinError 126] The specified module could not be found. "
            'Error loading "...\\torch\\lib\\fbgemm.dll" or one of its dependencies.',
            None,
        ]

        def smoke(_venv_py, _cancel):
            return smoke_results.pop(0)

        remove_mock = MagicMock(return_value=True)
        ctxs = _mocked_install_steps(inst)
        ctxs.append(patch.object(inst, "_smoke_test", side_effect=smoke))
        ctxs.append(patch.object(inst, "remove", remove_mock))
        with ctxs[0], ctxs[1], ctxs[2], ctxs[3], ctxs[4], ctxs[5], ctxs[6]:
            events = []
            inst.force_reinstall(events.append, threading.Event())

        remove_mock.assert_called_once()
        assert smoke_results == []
        assert any(e.done for e in events)
        assert not any(e.error for e in events)

    def test_repair_rebuilds_on_cpu_torch_wheel(self, tmp_path):
        # A CPU torch wheel (e.g. clobbered by a bad force-reinstall) reports
        # "Torch not compiled with CUDA enabled" — fixable by a clean rebuild
        # (fresh venv reinstalls the cu124 wheel), so repair must escalate.
        inst = ChatterboxInstaller(venv_path=tmp_path / "venv")
        inst._venv_path.mkdir(parents=True)
        smoke_results = [
            "AssertionError: Torch not compiled with CUDA enabled",
            None,
        ]

        def smoke(_venv_py, _cancel):
            return smoke_results.pop(0)

        remove_mock = MagicMock(return_value=True)
        ctxs = _mocked_install_steps(inst)
        ctxs.append(patch.object(inst, "_smoke_test", side_effect=smoke))
        ctxs.append(patch.object(inst, "remove", remove_mock))
        with ctxs[0], ctxs[1], ctxs[2], ctxs[3], ctxs[4], ctxs[5], ctxs[6]:
            events = []
            inst.force_reinstall(events.append, threading.Event())

        remove_mock.assert_called_once()
        assert smoke_results == []
        assert any(e.done for e in events)


class _FakeSmokeProc:
    """Minimal Popen stand-in for _smoke_test (succeeds immediately)."""

    def __init__(self):
        import io
        self.stdout = io.StringIO("")  # iterable lines + close()
        self.returncode = 0

    def wait(self, timeout=None):
        return 0

    def terminate(self):
        pass

    def kill(self):
        pass


class TestSmokeProbesRealRunner:
    """The smoke test must verify through the runner script's --selftest —
    the same file/sys.path/imports a real Convert uses — so a smoke pass can
    never coexist with a Convert failure (the field-observed false-green)."""

    def test_smoke_uses_runner_selftest_when_script_exists(self, tmp_path):
        import src.engine_installer as ei

        inst = ChatterboxInstaller(venv_path=tmp_path / "venv")
        captured = {}

        def fake_popen(argv, **kw):
            captured["argv"] = argv
            captured["env"] = kw.get("env")
            return _FakeSmokeProc()

        # The real repo has the script, so the selftest path is taken.
        assert ei.RUNNER_SCRIPT_PATH.exists()
        with patch.object(ei.subprocess, "Popen", side_effect=fake_popen):
            err = inst._smoke_test(tmp_path / "py.exe", threading.Event())

        assert err is None
        assert captured["argv"][1].endswith("generate_chatterbox_audiobook.py")
        assert captured["argv"][2] == "--selftest"

    def test_smoke_falls_back_to_inline_probe_without_script(self, tmp_path):
        import src.engine_installer as ei

        inst = ChatterboxInstaller(venv_path=tmp_path / "venv")
        captured = {}

        def fake_popen(argv, **kw):
            captured["argv"] = argv
            return _FakeSmokeProc()

        with patch.object(
            ei, "RUNNER_SCRIPT_PATH", tmp_path / "missing.py"
        ), patch.object(ei.subprocess, "Popen", side_effect=fake_popen):
            err = inst._smoke_test(tmp_path / "py.exe", threading.Event())

        assert err is None
        assert captured["argv"][1] == "-c"
        assert "chatterbox.mtl_tts" in captured["argv"][2]

    def test_stale_script_maps_to_actionable_message(self, tmp_path):
        # An OLD runner script rejects --selftest with argparse usage text.
        # The smoke test must translate that into "reinstall from GitHub"
        # instead of surfacing raw usage text — and must NOT trigger the
        # corruption rebuild (a venv rebuild can't fix a stale script).
        import io

        import src.engine_installer as ei
        from src.engine_installer import _smoke_error_looks_like_corruption

        inst = ChatterboxInstaller(venv_path=tmp_path / "venv")

        class _FailProc(_FakeSmokeProc):
            def __init__(self):
                self.stdout = io.StringIO(
                    "usage: generate_chatterbox_audiobook.py [-h] ...\n"
                    "generate_chatterbox_audiobook.py: error: "
                    "unrecognized arguments: --selftest\n"
                )
                self.returncode = 2

        with patch.object(ei.subprocess, "Popen", return_value=_FailProc()):
            err = inst._smoke_test(tmp_path / "py.exe", threading.Event())

        assert err is not None
        assert "GitHub" in err
        assert "unrecognized arguments" not in err
        assert not _smoke_error_looks_like_corruption(err)

    def test_smoke_runs_with_isolated_env(self, tmp_path, monkeypatch):
        # The smoke test must verify the SAME environment synthesis runs in:
        # leaked PYTHONPATH/PYTHONHOME stripped, user site disabled.
        import src.engine_installer as ei

        monkeypatch.setenv("PYTHONPATH", r"C:\frozen\_internal")
        inst = ChatterboxInstaller(venv_path=tmp_path / "venv")
        captured = {}

        def fake_popen(argv, **kw):
            captured["env"] = kw.get("env")
            return _FakeSmokeProc()

        with patch.object(ei.subprocess, "Popen", side_effect=fake_popen):
            inst._smoke_test(tmp_path / "py.exe", threading.Event())

        assert captured["env"] is not None
        assert "PYTHONPATH" not in captured["env"]
        assert captured["env"]["PYTHONNOUSERSITE"] == "1"

    def test_smoke_output_survives_a_folder_cp1252_cannot_encode(
        self, tmp_path, monkeypatch
    ):
        # Field report: an install folder named "├ä├ñnikirjat" (a garbled
        # "Äänikirjat"). The runner prints its own path first thing; with a
        # piped stdout in the ANSI codepage that print raised
        # UnicodeEncodeError, so every Repair failed its smoke test. This
        # script does NOT fix its own encoding, so the launch has to.
        import sys

        import src.engine_installer as ei

        # Force the legacy encoding on every platform; the launch must
        # override it. PYTHONUTF8 would win over it, so it goes.
        monkeypatch.setenv("PYTHONIOENCODING", "cp1252")
        monkeypatch.delenv("PYTHONUTF8", raising=False)
        folder = tmp_path / "├ä├ñnikirjat"
        folder.mkdir()
        script = folder / "runner.py"
        # Fails on purpose so the smoke test hands back what it decoded. "ā"
        # is UTF-8 C4 81, and cp1252 has no mapping for 0x81: decoding the
        # child's output in the ANSI codepage raises instead of garbling.
        script.write_text(
            "import sys\n"
            "from pathlib import Path\n"
            "print(f'[runner] build x @ {Path(__file__).resolve()}', flush=True)\n"
            "print('marker ā')\n"
            "sys.exit(1)\n",
            encoding="utf-8",
        )
        inst = ChatterboxInstaller(venv_path=tmp_path / "venv")

        with patch.object(ei, "RUNNER_SCRIPT_PATH", script):
            err = inst._smoke_test(Path(sys.executable), threading.Event())

        assert err is not None
        assert "├ä├ñnikirjat" in err, err
        assert "marker ā" in err, err


class TestCorruptionSignature:
    """_smoke_error_looks_like_corruption: rebuild on wrong-build/missing
    packages, but NOT on genuine hardware/driver failures."""

    def test_classification(self):
        from src.engine_installer import _smoke_error_looks_like_corruption as c

        # Rebuildable (wrong build / missing packages):
        assert c("AssertionError: Torch not compiled with CUDA enabled")
        assert c('OSError: [WinError 126] ... Error loading "...\\fbgemm.dll"')
        assert c("ImportError: DLL load failed while importing _C")
        assert c("ModuleNotFoundError: No module named 'chatterbox'")
        # NOT rebuildable (environmental — a rebuild can't fix the hardware):
        assert not c("RuntimeError: Found no NVIDIA driver on your system")
        assert not c("RuntimeError: CUDA error: no kernel image is available")
        assert not c("")


class TestBridgeCheckStatusIncomplete:
    def test_check_status_unavailable_when_incomplete(self):
        from src.tts_chatterbox_bridge import ChatterboxEngine

        eng = ChatterboxEngine()
        with patch(
            "src.tts_chatterbox_bridge.resolve_chatterbox_python",
            return_value=Path("/fake/venv/bin/python"),
        ), patch("src.engine_installer.is_install_incomplete", return_value=True):
            status = eng.check_status()

        assert status.available is False
        low = status.reason.lower()
        assert "installing" in low or "kesken" in low

    def test_check_status_unavailable_when_unpinned(self):
        # Marker gone (install "completed") but the base-model revision pin
        # never landed → needs-repair, not a silent re-download of 'main'.
        from src.tts_chatterbox_bridge import ChatterboxEngine

        eng = ChatterboxEngine()
        with patch(
            "src.tts_chatterbox_bridge.resolve_chatterbox_python",
            return_value=Path("/fake/venv/bin/python"),
        ), patch(
            "src.engine_installer.is_install_incomplete", return_value=False
        ), patch(
            "src.engine_installer.is_base_revision_pinned", return_value=False
        ):
            status = eng.check_status()

        assert status.available is False
        low = status.reason.lower()
        assert "pinned" in low or "kiinnitet" in low

    def test_check_status_available_when_complete(self):
        from src.tts_chatterbox_bridge import ChatterboxEngine

        eng = ChatterboxEngine()
        with patch(
            "src.tts_chatterbox_bridge.resolve_chatterbox_python",
            return_value=Path("/fake/venv/bin/python"),
        ), patch(
            "src.engine_installer.is_install_incomplete", return_value=False
        ), patch(
            "src.engine_installer.is_base_revision_pinned", return_value=True
        ):
            status = eng.check_status()

        assert status.available is True
