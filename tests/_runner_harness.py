"""A stand-in for the Chatterbox engine and the audio stack, so tests can run
the real runner main loop (scripts/generate_chatterbox_audiobook.py) with no
torch, no CUDA and no audio. Shared by the runner tests."""

from __future__ import annotations

import sys
import types
from pathlib import Path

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


def make_runner(tmp_path, monkeypatch):
    """Return ``run(engine, name="book.txt")``: the real gca.main() over TEXT,
    read from a text file called *name*, with the engine and audio stubbed.
    *extra* are more runner arguments. ``run.out`` is the --out folder; the runner files a run under
    ``run.out / <stem of name>``."""
    out = tmp_path / "out"

    torch = types.ModuleType("torch")
    torch.cuda = types.SimpleNamespace(is_available=lambda: False,
                                       is_initialized=lambda: False)
    torchaudio = types.ModuleType("torchaudio")

    def save(path, wav, sr):
        # The duration travels with the file, as a real WAV's length does,
        # so a chunk linked or copied to another folder reads the same.
        Path(path).write_text(str(wav.shape[1] / sr), encoding="ascii")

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

    monkeypatch.setattr(gca, "VOICE_RATES_FILE", tmp_path / "voice_rates.json")
    monkeypatch.setattr(gca, "_ensure_flow_token_clamp", lambda: None)
    monkeypatch.setattr(gca, "_resolve_device", lambda d: "cpu")
    monkeypatch.setattr(gca, "_wait_for_gpu_turn", lambda: None)
    monkeypatch.setattr(gca, "_make_vad", lambda: (None, None))
    monkeypatch.setattr(gca, "_clear_chatterbox_state", lambda e: None)
    monkeypatch.setattr(gca, "_assemble_chapter_parts", assemble)
    def cached_seconds(path):
        try:
            return float(Path(path).read_text(encoding="ascii"))
        except (OSError, ValueError):
            return 0.0

    monkeypatch.setattr(gca, "_cached_audio_seconds", cached_seconds)
    monkeypatch.setattr(gca, "_silence_wav",
                        lambda e, ms: _Wav(int(e.sr * ms / 1000)), raising=False)
    monkeypatch.setattr(gca.signal, "signal", lambda *a: None)
    monkeypatch.setattr(gca, "_SHORT_TEXT_NOTED", set(), raising=False)

    def run(engine, name="book.txt", extra=()):
        text_file = tmp_path / name
        text_file.write_text(TEXT, encoding="utf-8")
        monkeypatch.setattr(gca, "_load_engine", lambda *a, **k: (engine, None))
        monkeypatch.setattr(sys, "argv", [
            "generate_chatterbox_audiobook.py", "--text-file", str(text_file),
            "--out", str(out), "--language", "fi", "--device", "cpu", *extra,
        ])
        return gca.main()

    run.out = out
    run.out_root = out / "book"
    run.assembled = assembled
    return run
