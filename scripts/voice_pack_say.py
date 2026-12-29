"""Say short lines in a voice pack's voice, keeping the best of N takes.

    python scripts/voice_pack_say.py --text-file lines.txt --voice-pack PACK \
        --out .local/voice_runs/say_test --takes 3

A dev-side tool for voice packs, separate from the audiobook runner on
purpose: it loads Whisper, and the runner's command-line surface stays as
it is. It encodes two things learned the hard way with LoRA packs
(docs/FINDINGS.md):

- **One short line per generation** (F-007). A pack that is fine on one
  sentence can end a two-sentence chunk in garbled sound. Every line of
  the input is one generation, and lines over ``--max-chars`` are refused
  rather than silently split.
- **Best of N takes, judged by transcript** (F-008). Single takes still
  drop the end of a sentence now and then. Each line is rendered N times,
  every take is transcribed, and the take whose words match best is kept.

Dialect input (F-009): the recogniser writes dialect as standard Finnish.
Takes are scored by characters, not whole words (``src/take_scoring.py``),
so a dialect word heard in its standard form costs only the letters that
differ. ``--gloss-file`` adds a standard-language version of each line,
given line for line, and each take keeps the better of the two scores. The
dialect itself still has to be judged by ear.

Only one model is on the GPU at a time. All takes are rendered first under
the one-heavy-ML-process lock, the engine is released, and only then is
the recogniser loaded.

Synthesis goes through the runner's own ``_load_engine`` and
``_generate_chunk`` and the shared text normaliser, so a take sounds like
the same line in a normal conversion. Output: every take as a WAV, the
chosen ones joined into ``best.mp3``, and ``report.json`` with each take's
transcript and score.
"""

from __future__ import annotations

import argparse
import gc
import json
import subprocess
import sys
from dataclasses import asdict, dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(REPO_ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "scripts"))

from src.take_scoring import best_similarity, words  # noqa: E402

DEFAULT_MAX_CHARS = 120
DEFAULT_TAKES = 3
GAP_S = 0.35


@dataclass
class Take:
    line: int
    take: int
    path: str
    transcript: str = ""
    score: float = 0.0


def _nonblank_lines(path: Path) -> list[str]:
    return [l.strip() for l in path.read_text(encoding="utf-8").splitlines()
            if l.strip()]


def read_lines(text_file: Path, gloss_file: Path | None, max_chars: int,
               normalize=None) -> tuple[list[str], list[str]]:
    """Return ``(lines, scoring_lines)``; raise ``ValueError`` on bad input.

    Blank lines are skipped. ``scoring_lines`` is the gloss when one is
    given, otherwise the lines themselves. The length limit applies to the
    text the engine will actually get: ``normalize`` (the shared text
    normaliser in real runs) can turn "1984" or "esim." into several
    words, so a short raw line can still be a long generation.
    """
    normalize = normalize or (lambda text: text)
    lines = _nonblank_lines(text_file)
    if not lines:
        raise ValueError(f"{text_file} has no text")
    gloss = _nonblank_lines(gloss_file) if gloss_file is not None else lines
    if len(gloss) != len(lines):
        raise ValueError(
            f"{gloss_file} has {len(gloss)} lines but {text_file} has "
            f"{len(lines)}; the gloss must match line for line")
    wordless = [i + 1 for i, (l, g) in enumerate(zip(lines, gloss))
                if not words(l) or not words(g)]
    if wordless:
        raise ValueError(
            f"lines with no words to say or score: "
            f"{', '.join(str(n) for n in wordless)}")
    too_long = [(i + 1, len(normalize(l))) for i, l in enumerate(lines)
                if len(normalize(l)) > max_chars]
    if too_long:
        where = ", ".join(f"line {n} ({c} chars once normalized)"
                          for n, c in too_long)
        raise ValueError(
            f"lines over {max_chars} characters: {where}. Split them: a long "
            f"line is where voice packs end in garbled sound (FINDINGS F-007)")
    return lines, gloss


def choose_best(takes: list[Take]) -> Take:
    """Highest score; ties go to the earlier take so reruns are stable."""
    return max(takes, key=lambda t: (t.score, -t.take))


def render_takes(lines: list[str], out_dir: Path, *, takes: int, language: str,
                 voice_pack: Path, ref_audio: str | None,
                 device: str) -> tuple[list[Take], int]:
    """Render every line ``takes`` times; return the takes and the sample rate.

    GPU (or CPU); needs the chatterbox venv.
    """
    import torch
    import torchaudio as ta

    import generate_chatterbox_audiobook as gca
    from src.tts_normalizer import normalize_text

    engine, ref_wav = gca._load_engine(device, ref_audio, language=language,
                                       voice_pack_dir=voice_pack)
    sample_rate = int(engine.sr)
    rendered: list[Take] = []
    wav = None
    try:
        for i, line in enumerate(lines):
            text = normalize_text(line, language)
            for k in range(takes):
                wav, secs, _ = gca._generate_chunk(engine, text, language, ref_wav)
                path = out_dir / "takes" / f"line{i:03d}_take{k}.wav"
                ta.save(str(path), wav.detach().cpu(), engine.sr)
                rendered.append(Take(line=i, take=k, path=str(path)))
                print(f"[say] line {i + 1}/{len(lines)} take {k + 1}/{takes}: "
                      f"{secs:.1f} s", flush=True)
    finally:
        # The LoRA-wrapped model sits in reference cycles, so dropping the
        # names is not enough: collect before emptying the cache, or the
        # recogniser loads next to a model that never left the GPU.
        del engine, wav
        gc.collect()
        if torch.cuda.is_available():
            torch.cuda.empty_cache()
    return rendered, sample_rate


def transcribe_takes(rendered: list[Take], lines: list[str],
                     scoring_lines: list[str], *, language: str,
                     whisper_model: str, device: str) -> None:
    """Fill in each take's transcript and score. Loads Whisper.

    The score is the better match against the line as written and against
    its gloss (the same text when there is no gloss).
    """
    from faster_whisper import WhisperModel

    compute = "float16" if device == "cuda" else "int8"
    model = WhisperModel(whisper_model, device=device, compute_type=compute)
    for t in rendered:
        segments, _ = model.transcribe(t.path, language=language)
        t.transcript = " ".join(s.text.strip() for s in segments)
        t.score = best_similarity(t.transcript, lines[t.line],
                                  scoring_lines[t.line])


def concat_list(best: list[Take], gap_wav: Path) -> str:
    """ffmpeg concat-demuxer list: each chosen take, then a short gap.

    A list file instead of one ``-i`` per take, so a long run cannot hit the
    Windows command-line length limit after all the GPU work is done.
    """
    def quote(p) -> str:
        return "'" + Path(p).resolve().as_posix().replace("'", "'\\''") + "'"

    entries = []
    for t in best:
        entries += [f"file {quote(t.path)}", f"file {quote(gap_wav)}"]
    return "\n".join(entries[:-1]) + "\n"


def join_best(best: list[Take], out_dir: Path, sample_rate: int) -> Path:
    """Join the chosen takes, with a short gap between them, into best.mp3."""
    import numpy as np
    import soundfile as sf

    from src.ffmpeg_path import get_ffmpeg_exe

    gap = out_dir / "takes" / "gap.wav"
    # The takes' own format: ffmpeg reads the whole list in the first file's.
    sf.write(str(gap), np.zeros(int(GAP_S * sample_rate), dtype=np.float32),
             sample_rate, subtype=sf.info(best[0].path).subtype)
    listing = out_dir / "takes" / "best.txt"
    listing.write_text(concat_list(best, gap), encoding="utf-8")
    out_mp3 = out_dir / "best.mp3"
    subprocess.run([get_ffmpeg_exe() or "ffmpeg", "-v", "error", "-y",
                    "-f", "concat", "-safe", "0", "-i", str(listing),
                    "-c:a", "libmp3lame", "-q:a", "2", str(out_mp3)], check=True)
    return out_mp3


def resolve_device(requested: str) -> str:
    """Pick the device exactly as the audiobook runner does (GPU choice,
    arch check, CPU fallback), and use it for the recogniser too."""
    import generate_chatterbox_audiobook as gca

    return gca._resolve_device(requested)


def parse_args(argv=None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="voice_pack_say",
        description="Say short lines in a voice pack's voice, keeping the best "
                    "of N takes by transcript.")
    p.add_argument("--text-file", required=True, type=Path,
                   help="one utterance per line, each at most --max-chars")
    p.add_argument("--voice-pack", required=True, type=Path,
                   help="voice-pack directory (its clip and LoRA adapter are used)")
    p.add_argument("--out", required=True, type=Path, help="output directory")
    p.add_argument("--gloss-file", type=Path, default=None,
                   help="standard-language version of each line, used only for "
                        "scoring; each take keeps its better match (helps with "
                        "dialect text)")
    p.add_argument("--takes", type=int, default=DEFAULT_TAKES,
                   help=f"takes per line (default {DEFAULT_TAKES})")
    p.add_argument("--max-chars", type=int, default=DEFAULT_MAX_CHARS,
                   help=f"longest allowed line (default {DEFAULT_MAX_CHARS})")
    p.add_argument("--language", default="fi", choices=("fi", "en"))
    p.add_argument("--ref-audio", default=None,
                   help="override the pack's reference clip")
    p.add_argument("--device", default="auto", choices=("auto", "cuda", "cpu"),
                   help="auto picks the GPU and falls back to the CPU the way "
                        "the audiobook runner does")
    p.add_argument("--whisper-model", default="large-v3")
    args = p.parse_args(argv)
    if args.takes < 1:
        p.error("--takes must be at least 1")
    return args


def main(argv=None) -> int:
    args = parse_args(argv)
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    try:
        from src.tts_normalizer import normalize_text

        lines, scoring = read_lines(
            args.text_file, args.gloss_file, args.max_chars,
            normalize=lambda text: normalize_text(text, args.language))
    except (OSError, ValueError) as exc:
        print(f"voice_pack_say: {exc}", file=sys.stderr)
        return 2
    import generate_chatterbox_audiobook as gca

    problem = gca._voice_problem(args.voice_pack, args.ref_audio, args.language)
    if problem:
        print(f"voice_pack_say: {problem}", file=sys.stderr)
        return 2
    (args.out / "takes").mkdir(parents=True, exist_ok=True)

    from src.process_lock import LockHeld, single_ml_subprocess_lock

    try:
        with single_ml_subprocess_lock():
            device = resolve_device(args.device)
            rendered, sample_rate = render_takes(
                lines, args.out, takes=args.takes, language=args.language,
                voice_pack=args.voice_pack, ref_audio=args.ref_audio,
                device=device)
            transcribe_takes(rendered, lines, scoring, language=args.language,
                             whisper_model=args.whisper_model, device=device)
    except LockHeld as exc:
        print(f"voice_pack_say: {exc}", file=sys.stderr)
        return 1

    best = [choose_best([t for t in rendered if t.line == i]) for i in range(len(lines))]
    report = {
        "voice_pack": str(args.voice_pack),
        "lines": [{"text": lines[i],
                   "scored_against": [lines[i]] + (
                       [scoring[i]] if scoring[i] != lines[i] else []),
                   "chosen_take": best[i].take,
                   "takes": [asdict(t) for t in rendered if t.line == i]}
                  for i in range(len(lines))],
    }
    # Written before joining, so a failing ffmpeg cannot lose the transcripts.
    (args.out / "report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        out_mp3 = join_best(best, args.out, sample_rate)
    except (OSError, subprocess.CalledProcessError) as exc:
        print(f"voice_pack_say: joining the chosen takes failed ({exc}); every "
              f"take and report.json are in {args.out}", file=sys.stderr)
        return 1
    for i, b in enumerate(best):
        print(f"[say] line {i + 1}: take {b.take + 1} score {b.score:.2f}: "
              f"{b.transcript}", flush=True)
    print(f"[say] wrote {out_mp3}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
