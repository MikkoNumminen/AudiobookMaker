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
import types
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
for p in (REPO_ROOT / "scripts", REPO_ROOT):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import generate_chatterbox_audiobook as gca  # type: ignore  # noqa: E402

FIRST = ("Ensimmäinen kappale kertoo tarinan alun, ja siinä on tarpeeksi "
         "tekstiä yhdeksi osaksi.")
SECOND = ("Toinen kappale jatkaa samaa tarinaa toisin sanoin ja on myös "
          "riittävän pitkä tähän.")
# Two headings, each a chunk of its own, around two ordinary paragraphs.
TEXT = f"A\n\n{FIRST}\n\nB\n\n{SECOND}\n"


class _Wav:
    def __init__(self, n):
        self.shape = (1, n)


class _Tokens:
    def __init__(self, n):
        self.shape = (1, n)


class _Tokenizer:
    """One token per word, plus the language token the real one prepends."""

    def text_to_tokens(self, text, language_id=None):
        return _Tokens(len(text.split()) + 1)


class _Hp:
    is_multilingual = True
    start_text_token = 255


class _Engine:
    """Stands in for ChatterboxMultilingualTTS.

    Like the real engine, a text below ANALYZER_MIN_TEXT_TOKENS raises the
    analyzer's IndexError while the analyzer is on. Texts in ``always_fail``
    fail whatever the settings.
    """

    sr = 1000

    def __init__(self, always_fail=()):
        self.t3 = types.SimpleNamespace(hp=_Hp())
        self.tokenizer = _Tokenizer()
        self.always_fail = set(always_fail)
        self.calls: list[tuple[str, bool]] = []

    def generate(self, text, **kwargs):
        analyzer_on = self.t3.hp.is_multilingual
        self.calls.append((text, analyzer_on))
        n_tokens = self.tokenizer.text_to_tokens(text).shape[-1] + 2
        if analyzer_on and n_tokens < gca.ANALYZER_MIN_TEXT_TOKENS:
            raise IndexError(
                "max(): Expected reduction dim 1 to have non-zero size."
            )
        if any(bad in text for bad in self.always_fail):
            raise RuntimeError("engine failure")
        # A healthy duration for the text.
        return _Wav(int(self.sr * (0.5 + 0.08 * len(text))))


@pytest.fixture
def runner(tmp_path, monkeypatch):
    """Run the real gca.main() over TEXT with the engine and audio stubbed."""
    text_file = tmp_path / "book.txt"
    text_file.write_text(TEXT, encoding="utf-8")
    out = tmp_path / "out"
    durations: dict[str, float] = {}

    torch = types.ModuleType("torch")
    torch.cuda = types.SimpleNamespace(is_available=lambda: False,
                                       is_initialized=lambda: False)
    torchaudio = types.ModuleType("torchaudio")

    def save(path, wav, sr):
        Path(path).write_bytes(b"wav")
        durations[str(path)] = wav.shape[1] / sr

    torchaudio.save = save
    chatterbox = types.ModuleType("chatterbox")
    mtl_tts = types.ModuleType("chatterbox.mtl_tts")
    mtl_tts.punc_norm = lambda t: t if t.endswith(".") else t + "."
    chatterbox.mtl_tts = mtl_tts
    pydub = types.ModuleType("pydub")
    pydub.AudioSegment = object
    for name, mod in {"torch": torch, "torchaudio": torchaudio,
                      "chatterbox": chatterbox, "chatterbox.mtl_tts": mtl_tts,
                      "pydub": pydub}.items():
        monkeypatch.setitem(sys.modules, name, mod)

    assembled: list[list[str]] = []

    def assemble(chunks_dir, keys, chunks, chapter_mp3, *a, **k):
        for key in keys:
            assert gca._chunk_cache_path(chunks_dir, key).exists()
        assembled.append(list(chunks))
        chapter_mp3.write_bytes(b"mp3")
        return [(chapter_mp3, 1000)]

    monkeypatch.setattr(gca, "_ensure_flow_token_clamp", lambda: None)
    monkeypatch.setattr(gca, "_resolve_device", lambda d: "cpu")
    monkeypatch.setattr(gca, "_wait_for_gpu_turn", lambda: None)
    monkeypatch.setattr(gca, "_make_vad", lambda: (None, None))
    monkeypatch.setattr(gca, "_clear_chatterbox_state", lambda e: None)
    monkeypatch.setattr(gca, "_assemble_chapter_parts", assemble)
    monkeypatch.setattr(gca, "_cached_audio_seconds",
                        lambda p: durations.get(str(p), 0.0))
    monkeypatch.setattr(gca, "_silence_wav",
                        lambda e, ms: _Wav(int(e.sr * ms / 1000)), raising=False)
    monkeypatch.setattr(gca.signal, "signal", lambda *a: None)
    monkeypatch.setattr(gca, "_SHORT_TEXT_NOTED", set(), raising=False)

    def run(engine):
        monkeypatch.setattr(gca, "_load_engine", lambda *a, **k: (engine, None))
        monkeypatch.setattr(sys, "argv", [
            "generate_chatterbox_audiobook.py", "--text-file", str(text_file),
            "--out", str(out), "--language", "fi", "--device", "cpu",
        ])
        return gca.main()

    run.out_root = out / "book"
    run.assembled = assembled
    return run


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
