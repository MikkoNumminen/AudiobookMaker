"""One chunk must not end a whole conversion.

The engine's alignment analyzer (chatterbox 0.1.7,
``AlignmentStreamAnalyzer.step``) evaluates
``A[completed_at:, :-5].max(dim=1)`` once it thinks speech is complete. A has
one column per text token: start token, language token, the text's tokens,
stop token. A heading is always its own chunk, so a heading like "A" reaches
the engine as "A." with five tokens, the slice has no columns, and torch
raises "max(): Expected reduction dim 1 to have non-zero size". The fast
decoder fell back to the standard one, which failed the same way, and the
runner exited with code 1 after hundreds of good chunks, four times in a row
on the same document.

These tests drive the runner's real main loop with a stand-in engine (no
torch, no CUDA, no audio): a too-short chunk is rendered with the analyzer
off, and a chunk that fails anyway becomes a moment of silence, named in the
log, while the run carries on. A last test reproduces the torch error itself
on the CPU when torch is installed.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests._runner_harness import FIRST, SECOND, _Engine, gca, make_runner


@pytest.fixture
def runner(tmp_path, monkeypatch):
    return make_runner(tmp_path, monkeypatch)


def test_short_headings_are_rendered_with_the_analyzer_off(runner, capsys):
    engine = _Engine()

    assert runner(engine) == 0

    by_text = dict(engine.calls)
    assert by_text["A."] is False and by_text["B."] is False
    assert by_text[FIRST] is True and by_text[SECOND] is True
    # Every chunk went to the engine exactly once: no crash, no retry.
    assert len(engine.calls) == 4
    out = capsys.readouterr().out
    assert "too short for the engine's alignment check" in out
    assert "[skipped]" not in out
    assert "[done] 4/4 chunks" in out


def test_one_failing_chunk_becomes_silence_and_the_run_finishes(runner, capsys):
    engine = _Engine(always_fail={"Toinen kappale"})

    assert runner(engine) == 0

    out = capsys.readouterr().out
    # Tried twice, the second time with the analyzer off, then given up.
    assert [on for text, on in engine.calls if text == SECOND] == [True, False]
    assert "[skipped] chapter 1 chunk 4/4:" in out
    assert "Toinen kappale" in out.split("[skipped]")[1]
    assert "[done] 4/4 chunks" in out
    # The book was assembled with every chunk present.
    assert runner.assembled == [["A.", FIRST, "B.", SECOND]]
    record = json.loads((runner.out_root / gca.SKIPPED_CHUNKS_FILE).read_text("utf-8"))
    assert [(r["chapter"], r["chunk"]) for r in record] == [(1, 4)]


def test_the_next_run_retries_only_the_skipped_chunk(runner, capsys):
    assert runner(_Engine(always_fail={"Toinen kappale"})) == 0
    capsys.readouterr()

    healed = _Engine()
    assert runner(healed) == 0

    assert [text for text, _on in healed.calls] == [SECOND]
    out = capsys.readouterr().out
    assert "1 chunk(s) that failed last time will be tried again" in out
    assert "cached chunks found: 3/4" in out
    assert not (runner.out_root / gca.SKIPPED_CHUNKS_FILE).exists()


def test_failures_in_a_row_still_stop_the_run(runner, capsys):
    # Every chunk failing is not a bad chunk but a broken engine: stop rather
    # than produce a silent book.
    engine = _Engine(always_fail={"A.", "kappale", "B."})

    with pytest.raises(gca._ChunkFailed):
        runner(engine)

    out = capsys.readouterr().out
    assert "chunks in a row could not be synthesized" in out
    assert "[done]" not in out


def test_alignment_check_off_restores_the_config():
    engine = _Engine()
    hp = engine.t3.hp
    with gca._alignment_check_off(engine):
        assert engine.t3.hp.is_multilingual is False
        assert engine.t3.hp.start_text_token == 255  # everything else passes through
    assert engine.t3.hp is hp


def test_the_library_error_reproduced_on_cpu():
    """The exact expression from AlignmentStreamAnalyzer.step on CPU tensors.

    Five text positions ("A." with start, language and stop tokens) leave
    ``[:, :-5]`` without columns; six do not. This is the boundary that
    ANALYZER_MIN_TEXT_TOKENS encodes.
    """
    torch = pytest.importorskip("torch")
    if not hasattr(torch, "zeros"):
        pytest.skip("torch is stubbed in this process")

    def repetition_check(n_text_tokens):
        A = torch.zeros(3, n_text_tokens)
        completed_at = 1
        return A[completed_at:, :-5].max(dim=1).values.sum() > 5

    with pytest.raises(IndexError, match="Expected reduction dim 1"):
        repetition_check(gca.ANALYZER_MIN_TEXT_TOKENS - 1)
    assert not repetition_check(gca.ANALYZER_MIN_TEXT_TOKENS)


def _skipped_events(out):
    from src.launcher_bridge import ChatterboxLineParser

    parser = ChatterboxLineParser()
    lines = [ln for ln in out.splitlines() if ln.startswith("[skipped]")]
    return lines, [parser.parse(ln) for ln in lines]


class _ShortTextRambles(_Engine):
    """With the alignment check off nothing makes the model stop: every take
    of a short heading runs on for twenty seconds."""

    def generate(self, text, **kwargs):
        wav = super().generate(text, **kwargs)
        if not self.t3.hp.is_multilingual:
            return type(wav)(self.sr * 20)
        return wav


def test_a_short_chunk_that_keeps_rambling_becomes_silence(runner, capsys):
    engine = _ShortTextRambles()

    assert runner(engine) == 0

    out = capsys.readouterr().out
    lines, events = _skipped_events(out)
    assert len(lines) == 2 and all("still rambling" in ln for ln in lines)
    assert [e.kind for e in events] == ["chunk_skipped"] * 2
    assert [e.text for e in events] == ["'A.'", "'B.'"]
    # Babble does not count as an engine failure in a row.
    assert "[done]" in out
    record = json.loads((runner.out_root / gca.SKIPPED_CHUNKS_FILE).read_text())
    assert len(record) == 2


def test_a_multi_line_error_still_gives_one_parsable_skip_line(runner, capsys):
    class _MultiLine(_Engine):
        def generate(self, text, **kwargs):
            if text == FIRST:
                raise RuntimeError("first line\nsecond line")
            return super().generate(text, **kwargs)

    assert runner(_MultiLine()) == 0

    lines, events = _skipped_events(capsys.readouterr().out)
    assert len(lines) == 1 and "first line second line" in lines[0]
    assert events[0].kind == "chunk_skipped" and events[0].chunk_idx == 2


def test_one_failed_take_keeps_the_takes_that_worked():
    calls = []

    def generate(engine, text, language, ref):
        calls.append(text)
        if len(calls) == 2:
            raise gca._ChunkFailed("take two failed")
        return _Engine().generate(text), 1.0, 0.1

    engine = _Engine()
    wav, _secs, _all, _kept, scores, kept = gca._best_of_takes(
        engine, FIRST, "fi", None, 3,
        judge=lambda w, sr: FIRST, generate=generate)

    assert scores[1] is None and scores[0] is not None and scores[2] is not None
    assert kept in (0, 2)


def test_every_take_failing_is_a_failed_chunk():
    def generate(engine, text, language, ref):
        raise gca._ChunkFailed("no")

    with pytest.raises(gca._ChunkFailed):
        gca._best_of_takes(_Engine(), "Hei.", "fi", None, 2,
                           judge=lambda w, sr: "", generate=generate)


def test_a_run_with_one_failed_take_finishes(runner, monkeypatch, capsys):
    # The failed take's score is None; the per-chunk stats must still write.
    class _SecondTakeFails(_Engine):
        def __init__(self):
            super().__init__()
            self.first_calls = 0

        def generate(self, text, **kwargs):
            if text == FIRST:
                self.first_calls += 1
                if self.first_calls in (2, 3):  # take 2 and its safe retry
                    raise RuntimeError("engine failure")
            return super().generate(text, **kwargs)

    monkeypatch.setattr(gca, "_take_judge_available", lambda: True)
    monkeypatch.setattr(gca, "_make_take_judge",
                        lambda *a, **k: (lambda wav, sr: FIRST))

    assert runner(_SecondTakeFails(), extra=("--takes", "2")) == 0

    out = capsys.readouterr().out
    assert "failed)" in out and "[skipped]" not in out
    stats = [json.loads(ln) for ln in
             (runner.out_root / ".chunk_stats.jsonl").read_text().splitlines()]
    assert any(st.get("take_scores", [0])[-1] is None for st in stats)


def test_silence_is_recorded_before_it_is_cached(runner, monkeypatch):
    # If the run dies between the two steps, a recorded chunk with no file
    # is harmless; a cached silence with no record would be kept for good.
    order = []
    real_record = gca._record_skipped_chunks
    real_save = gca._save_chunk_wav
    monkeypatch.setattr(gca, "_record_skipped_chunks",
                        lambda *a: order.append("record") or real_record(*a))
    monkeypatch.setattr(gca, "_save_chunk_wav",
                        lambda p, w, sr: order.append(("save", w.shape[1]))
                        or real_save(p, w, sr))

    assert runner(_Engine(always_fail={"kappale kertoo"})) == 0

    silence = ("save", gca.SKIPPED_CHUNK_SILENCE_MS)  # 1 frame per ms at sr=1000
    assert order.index("record") < order.index(silence)


def test_an_unwritable_progress_file_does_not_end_the_run(runner, monkeypatch, capsys):
    # .progress.json is a summary nothing resumes from; hours of synthesis
    # must not stop because an antivirus holds it for a moment.
    real_replace = Path.replace

    def replace(self, target):
        if Path(target).name == ".progress.json":
            raise PermissionError("in use")
        return real_replace(self, target)

    monkeypatch.setattr(Path, "replace", replace)

    assert runner(_Engine()) == 0

    out = capsys.readouterr().out
    assert "[warn] could not write .progress.json: in use" in out
    assert "[done] 4/4 chunks" in out


def test_a_chunk_save_that_dies_midway_keeps_the_old_chunk(tmp_path, monkeypatch):
    def save(path, wav, sr):
        Path(path).write_bytes(wav[:2])
        if wav == b"dies":
            raise OSError("disk full")

    monkeypatch.setitem(sys.modules, "torchaudio", SimpleNamespace(save=save))
    chunk = gca._chunk_cache_path(tmp_path, "abc")
    gca._save_chunk_wav(chunk, b"ok", 1000)
    with pytest.raises(OSError):
        gca._save_chunk_wav(chunk, b"dies", 1000)
    assert chunk.read_bytes() == b"ok"
    # The half-written file is not a chunk, and the next sweep removes it.
    assert len(list(tmp_path.glob("chunk_*.wav"))) == 2


def test_a_chunk_file_held_by_a_scanner_is_retried(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "torchaudio", SimpleNamespace(
        save=lambda path, wav, sr: Path(path).write_bytes(wav)))
    monkeypatch.setattr(gca.time, "sleep", lambda s: None)
    real, calls = gca.os.replace, []

    def replace(src, dst):
        calls.append(dst)
        if len(calls) < 3:
            raise PermissionError("in use")
        real(src, dst)

    monkeypatch.setattr(gca.os, "replace", replace)
    chunk = gca._chunk_cache_path(tmp_path, "abc")
    gca._save_chunk_wav(chunk, b"ok", 1000)
    assert chunk.read_bytes() == b"ok" and len(calls) == 3


def test_silence_that_cannot_be_deleted_stays_recorded(tmp_path, monkeypatch):
    chunks = tmp_path / ".chunks"
    chunks.mkdir()
    record = tmp_path / gca.SKIPPED_CHUNKS_FILE
    for key in ("gone", "locked", "fine"):
        gca._chunk_cache_path(chunks, key).write_text("0.7")
    gca._chunk_cache_path(chunks, "gone").unlink()
    gca._record_skipped_chunks(record, [(1, 1, "a", "gone"), (1, 2, "b", "locked"),
                                        (1, 3, "c", "fine")])
    real_unlink = Path.unlink

    def unlink(self, *a, **k):
        if "locked" in self.name:
            raise PermissionError("in use")
        return real_unlink(self, *a, **k)

    monkeypatch.setattr(Path, "unlink", unlink)
    removed, kept = gca._forget_skipped_chunks(record, chunks)

    assert removed == 1
    assert [k[3] for k in kept] == ["locked"]
    assert [e["key"] for e in gca._read_skipped_keys(record)] == ["locked"]


def test_silence_that_could_not_be_recorded_does_not_outlive_its_chapter(
        runner, monkeypatch, capsys):
    # The record cannot be written (the folder is held by another program).
    # The chapter is still put together, but the unrecorded silence is
    # removed after that, so the next run makes the chunk again instead of
    # keeping silence it cannot tell from speech.
    monkeypatch.setattr(gca.time, "sleep", lambda s: None)

    real_replace = gca.os.replace

    def replace(src, dst):
        if Path(dst).name == gca.SKIPPED_CHUNKS_FILE:
            raise PermissionError("in use")
        return real_replace(src, dst)

    monkeypatch.setattr(gca.os, "replace", replace)
    # A short heading: its 0.7 s of silence would pass the duration check.
    assert runner(_Engine(always_fail={"B."})) == 0
    assert runner.assembled[-1] == ["A.", FIRST, "B.", SECOND]
    monkeypatch.setattr(gca.os, "replace", real_replace)
    capsys.readouterr()

    again = _Engine()
    assert runner(again) == 0
    assert [t for t, _on in again.calls] == ["B."]
