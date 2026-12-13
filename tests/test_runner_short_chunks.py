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
