"""A run that is cut short: dropped connection, Cancel, a second window."""

import os
import sys
import tempfile
import time
import types
from pathlib import Path

import pytest

from src import _audio_player, engine_installer, synthesis_orchestrator, tts_piper
from src import tts_engine
from src.launcher_bridge import ChatterboxRunner, _RunnerState
from src.synthesis_orchestrator import (
    InprocessRequest,
    reserve_output_path,
    run_inprocess_synthesis,
)
from src.tts_engine import TTSConfig, text_to_speech
from tests._runner_harness import gca

TEXT = " ".join(f"Sentence number {i}." for i in range(400))


@pytest.fixture
def edge(monkeypatch, tmp_path):
    """Edge-TTS without a network. ``edge.fail`` holds the errors to raise."""
    work = tmp_path / "temp"
    work.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(work))
    state = types.SimpleNamespace(fail=[], made=[], work=work, short=False)

    class Communicate:
        def __init__(self, text, *args, **kwargs):
            self.text = text
            self.state = {"cumulative_audio_bytes": 9}

        async def save(self, path):
            if state.fail:
                raise state.fail.pop(0)
            Path(path).write_bytes(b"audio" if state.short else b"audiodata")
            state.made.append(self.text)

    monkeypatch.setitem(
        sys.modules, "edge_tts", types.SimpleNamespace(Communicate=Communicate))
    monkeypatch.setattr(tts_engine, "_RETRY_WAITS_S", (0, 0))
    monkeypatch.setattr(
        tts_engine._asyncio_run_with_retry, "__defaults__", (120, 3, (0, 0), None))
    monkeypatch.setattr(
        tts_engine, "combine_audio_files",
        lambda files, out: Path(out).write_bytes(
            b"".join(Path(f).read_bytes() for f in files)))
    return state


def _speak(out, **kwargs):
    text_to_speech(TEXT, str(out), config=TTSConfig(language="en"), **kwargs)


def test_a_dropped_connection_is_tried_again(edge, tmp_path):
    edge.fail = [OSError("network down"), OSError("network down")]
    _speak(tmp_path / "book.mp3")
    assert (tmp_path / "book.mp3").exists()
    assert list(edge.work.glob("abm_edge_*/")) == []


def test_audio_cut_short_is_an_error(edge, tmp_path):
    edge.short = True
    with pytest.raises(RuntimeError, match="closed before a chunk was complete"):
        _speak(tmp_path / "book.mp3")


def test_finished_chunks_are_used_by_the_next_try(edge, tmp_path):
    def stop_at_two(current, total, message):
        if current == 2:
            raise RuntimeError("stop")

    with pytest.raises(RuntimeError, match="stop"):
        _speak(tmp_path / "book.mp3", progress_cb=stop_at_two)
    done = list(edge.made)
    assert len(done) == 2
    _speak(tmp_path / "book.mp3")
    assert len(edge.made) == len(set(edge.made)), "a finished chunk was made twice"


def test_another_voice_does_not_reuse_them(edge, tmp_path):
    def stop_at_one(current, total, message):
        if current == 1:
            raise RuntimeError("stop")

    with pytest.raises(RuntimeError):
        _speak(tmp_path / "book.mp3", progress_cb=stop_at_one)
    text_to_speech(TEXT, str(tmp_path / "b.mp3"),
                   config=TTSConfig(language="en", rate="+25%"))
    assert edge.made.count(edge.made[0]) == 2


def test_old_work_folders_are_removed_and_new_ones_kept(edge):
    old, new = edge.work / "abm_tts_old", edge.work / "abm_tts_new"
    for folder in (old, new):
        folder.mkdir()
    os.utime(old, (time.time() - 3 * 86400,) * 2)
    tts_engine.remove_stale_work_dirs()
    assert not old.exists() and new.exists()


def test_files_of_other_programs_are_not_old_work_folders(edge):
    ours = edge.work / "piper_a1b2c3_4"
    theirs = [edge.work / "piper_recordings", edge.work / "piper_notes.txt"]
    for path in (ours, theirs[0]):
        path.mkdir()
    theirs[1].write_text("mine")
    for path in (ours, *theirs):
        os.utime(path, (time.time() - 30 * 86400,) * 2)
    tts_engine.remove_stale_work_dirs()
    assert not ours.exists() and all(path.exists() for path in theirs)


def test_cancel_stops_an_in_process_engine(monkeypatch, tmp_path):
    chunks = []

    class Engine:
        def default_voice(self, language):
            return "v"

        def synthesize(self, progress_cb=None, **kwargs):
            for i in range(10):
                progress_cb(i, 10, "")
                chunks.append(i)

    monkeypatch.setattr(synthesis_orchestrator, "get_engine", lambda _id: Engine())
    events = []
    run_inprocess_synthesis(
        InprocessRequest(engine_id="x", language="en", input_mode="text",
                         input_text="Hello.", output_path=str(tmp_path / "a.mp3")),
        events.append, lambda: len(chunks) == 3)
    assert chunks == [0, 1, 2]
    assert events[-1].kind == "cancelled"
    assert not any(e.kind == "error" for e in events)


def test_two_runs_never_get_the_same_file_name(tmp_path):
    first, lock_1 = reserve_output_path(str(tmp_path / "book.mp3"))
    second, lock_2 = reserve_output_path(str(tmp_path / "book.mp3"))
    try:
        assert [Path(first).name, Path(second).name] == ["book.mp3", "book_2.mp3"]
    finally:
        lock_1.release()
        lock_2.release()
    again, lock = reserve_output_path(str(tmp_path / "book.mp3"))
    lock.release()
    assert Path(again).name == "book.mp3"


def test_cancel_ends_the_runner_on_windows(monkeypatch):
    calls = []
    proc = types.SimpleNamespace(
        poll=lambda: None, terminate=lambda: calls.append("terminate"),
        send_signal=lambda s: (_ for _ in ()).throw(ValueError("unsupported")))
    runner = ChatterboxRunner.__new__(ChatterboxRunner)
    runner._state = _RunnerState()
    runner._state.proc = proc
    monkeypatch.setattr(sys, "platform", "win32")
    runner.cancel()
    assert calls == ["terminate"]
    monkeypatch.setattr(sys, "platform", "linux")
    runner.cancel()  # must not raise


@pytest.mark.parametrize("typed, used", [(1000, 450), (0, 20), (-5, 20), (300, 300)])
def test_the_runner_limits_the_chunk_size(typed, used):
    args = types.SimpleNamespace(chunk_chars=typed, voice_pack=None)
    gca._apply_pack_chunk_limit(args)
    assert args.chunk_chars == used


def test_a_hard_split_ends_whatever_the_limit():
    from src.tts_chunking import _word_split

    assert "".join(_word_split("abc", 0)) == "abc"


class _Response:
    """Announces 100 bytes and closes after 10."""

    headers = {"Content-Length": "100"}

    def __init__(self):
        self.parts = [b"x" * 10, b""]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self, size):
        return self.parts.pop(0)


@pytest.mark.parametrize("module", [tts_piper, engine_installer])
def test_a_download_cut_short_is_not_kept(module, monkeypatch, tmp_path):
    monkeypatch.setattr(
        module.urllib.request, "urlopen", lambda *a, **k: _Response())
    target = tmp_path / "voice.onnx"
    args = (None, "voice") if module is tts_piper else ()
    with pytest.raises(RuntimeError, match="stopped at 10 of 100 bytes"):
        module._download_file("https://example.invalid/voice", target, *args)
    assert list(tmp_path.iterdir()) == []


def test_the_installed_voice_is_the_one_the_engine_reads(monkeypatch, tmp_path):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    voices = tmp_path / ".audiobookmaker" / "piper_voices"
    old = voices / "fi_FI-harri-medium"
    old.mkdir(parents=True)
    for name in engine_installer.PIPER_VOICE_FILES:
        (old / name).write_bytes(b"maybe cut short")
    installer = engine_installer.PiperInstaller()
    assert not installer.is_installed()
    for name in engine_installer.PIPER_VOICE_FILES:
        (voices / name).write_bytes(b"voice")
    assert installer.is_installed()
    assert tts_piper._is_voice_cached(tts_piper._VOICES_BY_ID["fi_FI-harri-medium"])
    assert not old.exists()
    assert installer.remove() and not installer.is_installed()


def test_the_player_lets_go_of_a_file_about_to_be_written(monkeypatch, tmp_path):
    calls = []
    music = types.SimpleNamespace(
        load=lambda p: calls.append("load"), play=lambda: None,
        stop=lambda: calls.append("stop"), get_busy=lambda: False,
        unload=lambda: calls.append("unload"))
    pygame = types.SimpleNamespace(
        error=RuntimeError,
        mixer=types.SimpleNamespace(init=lambda: None, quit=lambda: None, music=music))
    monkeypatch.setitem(sys.modules, "pygame", pygame)
    player = _audio_player.AudioPlayer()
    player.play(tmp_path / "a.mp3")
    calls.clear()
    player.release(tmp_path / "other.mp3")
    assert calls == []
    player.release(tmp_path / "a.mp3")
    assert calls == ["stop", "unload"]
    player.play(tmp_path / "a.mp3")
    assert player.is_playing() is False
    assert calls[-1] == "unload", "a clip that ended by itself stays open"
