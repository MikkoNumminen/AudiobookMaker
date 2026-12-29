"""Repair, removal and Ctrl-C of an engine install, and damaged downloads."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from src import engine_installer as ei
from src import tts_audio, tts_engine, tts_piper
from src.cli import engines
from src.engine_installer import ChatterboxInstaller
from src.ffmpeg_path import get_ffmpeg_exe
from src.synthesis_orchestrator import InprocessRequest, run_inprocess_synthesis
from tests.test_engine_install_robust import _steps, installed  # noqa: F401


# ------------------------------------------------------------ install, repair

@pytest.mark.parametrize("pip_works, complete, forced", [
    (True, True, True), (True, False, False), (False, True, False)])
def test_repair_forces_the_pins_only_where_the_rest_is_there(
    installed, pip_works, complete, forced,  # noqa: F811
):
    """Forcing leaves out the dependencies, which a new environment lacks."""
    if not complete:
        installed._mark_incomplete()
    pip = MagicMock()

    def make(cmd, **_kw):
        installed._venv_python.parent.mkdir(parents=True, exist_ok=True)
        installed._venv_python.write_bytes(b"new")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    with _steps(installed, _pip_works=lambda: pip_works, _pip_install=pip), \
            patch("src.engine_installer.subprocess.run", side_effect=make):
        installed.force_reinstall(lambda p: None, threading.Event())
    assert pip.call_args.kwargs["force"] is forced


def test_a_damaged_helper_package_leads_to_a_clean_rebuild(installed):  # noqa: F811
    answers = ["SyntaxError: source code string cannot contain null bytes", None]
    with _steps(installed, _import_error=lambda *a: answers.pop(0)), \
            patch.object(installed, "_create_venv",
                         return_value=installed._venv_python), \
            patch.object(installed, "remove") as remove:
        installed.force_reinstall(lambda p: None, threading.Event())
    remove.assert_called_once()
    assert not answers


def test_the_base_model_is_only_the_files_the_library_loads():
    files = dict((repo, names) for repo, names, _sha in ei.HF_REPOS)
    assert set(files["ResembleAI/chatterbox"]) == {
        "ve.pt", "t3_mtl23ls_v2.safetensors", "s3gen.pt", "conds.pt",
        "grapheme_mtl_merged_expanded_v1.json", "Cangjie5_TC.json"}


# ------------------------------------------------------------------- removal

@pytest.mark.skipif(sys.platform != "win32", reason="locks are a Windows matter")
def test_a_removal_stopped_by_a_locked_file(installed, monkeypatch):  # noqa: F811
    # Not the engine of the machine that runs the tests.
    monkeypatch.setattr(
        "src.launcher_bridge.resolve_chatterbox_python", lambda *a, **k: None)
    packages = installed._venv_path / "Lib"
    packages.mkdir()
    (packages / "torch.dll").write_bytes(b"x")
    # The engine is running: nothing is touched.
    with open(installed._venv_python, "rb"), pytest.raises(OSError):
        installed.remove()
    assert installed.is_installed() and (packages / "torch.dll").exists()
    # A scanner holds a file: what is left does not look like an engine.
    with open(packages / "torch.dll", "rb"), pytest.raises(OSError):
        installed.remove()
    assert not installed.is_installed() and installed.has_leftovers()
    assert installed.remove() and not installed.has_leftovers()


def test_an_install_over_the_rest_of_a_removal_starts_clean(installed):  # noqa: F811
    package = installed._venv_path / "Lib" / "site-packages" / "torch"
    package.mkdir(parents=True)
    (package / "half.py").write_bytes(b"x")
    installed._venv_python.unlink()

    def make(cmd, **_kw):
        assert not package.exists()
        installed._venv_python.parent.mkdir(parents=True, exist_ok=True)
        installed._venv_python.write_bytes(b"new")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    with patch("src.engine_installer.subprocess.run", side_effect=make):
        installed._create_venv(Path(sys.executable), lambda p: None)
    assert not installed._kept_venv


def _snapshot(hub: Path, repo: str, sha: str, files: dict[str, bytes]) -> Path:
    folder = hub / repo / "snapshots" / sha
    for name, data in files.items():
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_bytes(data)
    (hub / repo / "refs").mkdir(exist_ok=True)
    (hub / repo / "refs" / sha[:4]).write_text(sha)
    return folder


def test_the_models_are_deleted_without_touching_other_revisions(
    tmp_path, monkeypatch,
):
    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path))
    engine = ChatterboxInstaller(venv_path=tmp_path / "venv")
    assert engine.models_size() == 0
    engine.remove_models()  # nothing there
    (base, _), (finnish, _) = ei._model_snapshots()
    _snapshot(tmp_path, base.parent.parent.name, base.name, {"ve.pt": b"x" * 10})
    _snapshot(tmp_path, finnish.parent.parent.name, finnish.name, {"a/b": b"y" * 5})
    other = _snapshot(tmp_path, base.parent.parent.name, "0" * 40, {"ve.pt": b"z"})
    assert engine.models_size() == 15
    engine.remove_models()
    assert engine.models_size() == 0
    assert (other / "ve.pt").read_bytes() == b"z"
    refs = other.parent.parent / "refs"
    assert [p.name for p in refs.iterdir()] == ["0000"]
    assert not finnish.parent.parent.exists()


# -------------------------------------------------------------------- Ctrl-C

def test_a_child_process_ends_with_the_call_that_started_it(tmp_path):
    started: list[subprocess.Popen] = []
    real = subprocess.Popen

    def popen(*args, **kwargs):
        started.append(real(*args, **kwargs))
        return started[-1]

    def interrupt(_progress):
        raise KeyboardInterrupt

    with patch("src.engine_installer.subprocess.Popen", side_effect=popen), \
            pytest.raises(KeyboardInterrupt):
        ei._run_subprocess(
            [sys.executable, "-c",
             "import time; print('x', flush=True); time.sleep(60)"],
            progress_cb=interrupt)
    assert started[0].wait(10) is not None


def test_ctrl_c_stops_a_silent_install():
    cancel = threading.Event()
    seen = []

    def silent_install():
        seen.append(cancel.wait(20))

    waits = iter([False, KeyboardInterrupt()])
    real_wait = threading.Event.wait

    def wait(self, timeout=None):
        if timeout == 0.2:
            answer = next(waits)
            if isinstance(answer, BaseException):
                raise answer
            return answer
        return real_wait(self, timeout)

    with patch.object(threading.Event, "wait", wait), \
            pytest.raises(KeyboardInterrupt):
        engines._call_interruptibly(silent_install, cancel)
    assert seen == [True]


# ------------------------------------------------------------- the downloads

class _Response:
    def __init__(self, parts):
        self.parts = [b"x" * 1000] * parts
        self.headers = {"Content-Length": str(1000 * parts)}

    def read(self, _size):
        return self.parts.pop() if self.parts else b""

    def __enter__(self):
        return self

    def __exit__(self, *_a):
        pass


def test_a_voice_download_does_not_count_as_parts_of_the_book(tmp_path):
    clock = iter(x * 0.1 for x in range(100_000))
    calls = []
    old, new = tmp_path / "v1.part", tmp_path / "v2.part"
    old.write_bytes(b""), new.write_bytes(b"")
    os.utime(old, (0, 0))
    with patch.object(tts_piper.urllib.request, "urlopen",
                      return_value=_Response(900)), \
            patch.object(tts_piper.time, "monotonic", lambda: next(clock)):
        tts_piper._download_file(
            "https://example.invalid/v", tmp_path / "v.onnx",
            lambda *a: calls.append(a), "Downloading voice...")
    assert {(done, total) for done, total, _ in calls} == {(0, 0)}
    assert not old.exists() and new.exists()  # another download may be running

    # Cancel is noticed at every call, the log gets each text once.
    engine = MagicMock()
    engine.synthesize.side_effect = lambda **kw: [
        kw["progress_cb"](*a) for a in [*calls, (1, 2, "part")]]
    events = []
    with patch("src.synthesis_orchestrator.get_engine", return_value=engine):
        run_inprocess_synthesis(
            InprocessRequest(engine_id="piper", language="en", input_mode="text",
                             input_text="Hello.", voice_id="v",
                             output_path=str(tmp_path / "o.mp3")),
            events.append)
    notes = [e.raw_line for e in events
             if e.kind == "log" and "Downloading" in e.raw_line]
    assert len(notes) == len(set(notes)) and len(notes) <= 11
    assert [e.total_chunks for e in events if e.kind == "chunk"] == [2]


def test_a_preview_does_not_wait_out_an_outage(monkeypatch):
    tries = []
    monkeypatch.setattr(tts_engine, "_RETRY_WAITS_S", (0.01, 0.01, 0.01))

    async def fail():
        tries.append(1)
        raise OSError("no route")

    with tts_engine.quick_failure(), pytest.raises(OSError):
        tts_engine._asyncio_run_with_retry(fail, timeout_s=10)
    assert len(tries) == 2
    with pytest.raises(OSError):
        tts_engine._asyncio_run_with_retry(fail, timeout_s=10)
    assert len(tries) == 2 + 4  # a conversion waits out the outage


# ------------------------------------------------------------- damaged chunks

needs_ffmpeg = pytest.mark.skipif(
    not (get_ffmpeg_exe() and shutil.which("ffprobe")), reason="ffmpeg not available")


@needs_ffmpeg
def test_a_damaged_kept_chunk_is_made_again_by_the_next_try(tmp_path):
    good = tmp_path / "good.mp3"
    tts_audio.AudioSegment.silent(300).export(good, format="mp3")
    made = []

    def make(factory, **_kw):
        made.append(1)
        coroutine = factory()
        path = coroutine.cr_frame.f_locals["output_path"]
        coroutine.close()
        # The first one is what a power cut leaves: the size without content.
        Path(path).write_bytes(
            b"\0" * 5000 if len(made) == 1 else good.read_bytes())

    text = f"One sentence {time.time()}."
    with patch.object(tts_engine, "_asyncio_run_with_retry", side_effect=make):
        with pytest.raises(Exception):
            tts_engine.text_to_speech(text, tmp_path / "book.mp3")
        tts_engine.text_to_speech(text, tmp_path / "book.mp3")
    assert len(made) == 2 and (tmp_path / "book.mp3").stat().st_size > 500


def test_finished_chunks_stay_when_ffmpeg_is_the_trouble(tmp_path):
    """Nothing can be played then, and hours of speech are not damaged."""
    kept = []

    def make(factory, **_kw):
        coroutine = factory()
        kept.append(Path(coroutine.cr_frame.f_locals["output_path"]))
        coroutine.close()
        kept[-1].write_bytes(b"speech" * 1000)

    with patch.object(tts_engine, "_asyncio_run_with_retry", side_effect=make), \
            patch.object(tts_engine, "combine_audio_files",
                         side_effect=OSError("ffmpeg is blocked")), \
            patch.object(tts_audio.AudioSegment, "from_file",
                         side_effect=OSError("ffmpeg is blocked")), \
            pytest.raises(OSError):
        tts_engine.text_to_speech(f"A sentence {time.time()}.", tmp_path / "b.mp3")
    folder = kept[0].parent
    assert [p for p in folder.iterdir() if p.stat().st_size == 6000]


def test_parts_of_a_cut_off_joining_are_removed(tmp_path):
    names = ["book.mp3.123.part", "book.mp3.part", "other.mp3.5.part", "book.mp3"]
    for name in names:
        (tmp_path / name).write_bytes(b"x")
    tts_audio._remove_parts_left_behind(str(tmp_path / "book.mp3"))
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted(names[1:])


@needs_ffmpeg
def test_kept_audio_stays_until_the_next_joining_has_worked(tmp_path):
    kept = tmp_path / "book.mp3.123.part"
    kept.write_bytes(b"whole audio")
    broken = tmp_path / "chunk.mp3"
    broken.write_bytes(b"not audio")
    with pytest.raises(Exception):
        tts_audio.combine_audio_files([str(broken)], str(tmp_path / "book.mp3"))
    assert kept.exists()
    good = tmp_path / "good.mp3"
    tts_audio.AudioSegment.silent(300).export(good, format="mp3").close()
    tts_audio.combine_audio_files([str(good)], str(tmp_path / "book.mp3"))
    assert (tmp_path / "book.mp3").exists() and not kept.exists()
