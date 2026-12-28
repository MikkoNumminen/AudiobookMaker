"""Tests for scripts/voice_pack_say.py: input rules, scoring, take choice.

No engine, recogniser or GPU: rendering and transcription are the parts
that need hardware, and everything that decides what is kept is pure.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location(
    "voice_pack_say",
    Path(__file__).resolve().parents[1] / "scripts" / "voice_pack_say.py",
)
say = importlib.util.module_from_spec(_spec)
sys.modules["voice_pack_say"] = say
assert _spec.loader is not None
_spec.loader.exec_module(say)


def _write(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    return path


def test_read_lines_skips_blank_lines_and_scores_against_itself(tmp_path):
    f = _write(tmp_path / "t.txt", "Ensimmäinen rivi.\n\n  Toinen rivi.  \n")
    lines, scoring = say.read_lines(f, None, 120)
    assert lines == ["Ensimmäinen rivi.", "Toinen rivi."]
    assert scoring == lines


def test_read_lines_refuses_long_lines_and_names_them(tmp_path):
    f = _write(tmp_path / "t.txt", "lyhyt\n" + "a" * 130 + "\n")
    with pytest.raises(ValueError, match=r"line 2 \(130 chars once normalized\)"):
        say.read_lines(f, None, 120)


def test_read_lines_uses_the_gloss_line_for_line(tmp_path):
    f = _write(tmp_path / "t.txt", "murrerivi yks\nmurrerivi kaks\n")
    g = _write(tmp_path / "g.txt", "yleiskieli yksi\n\nyleiskieli kaksi\n")
    lines, scoring = say.read_lines(f, g, 120)
    assert scoring == ["yleiskieli yksi", "yleiskieli kaksi"]
    assert lines[0] == "murrerivi yks"


def test_read_lines_refuses_a_gloss_of_another_length(tmp_path):
    f = _write(tmp_path / "t.txt", "yksi\nkaksi\n")
    g = _write(tmp_path / "g.txt", "yksi\n")
    with pytest.raises(ValueError, match="line for line"):
        say.read_lines(f, g, 120)


def test_read_lines_refuses_empty_input(tmp_path):
    with pytest.raises(ValueError, match="no text"):
        say.read_lines(_write(tmp_path / "t.txt", "\n \n"), None, 120)


def test_transcribe_takes_keeps_the_better_of_line_and_gloss(monkeypatch):
    import sys
    import types

    class FakeModel:
        def __init__(self, *a, **k):
            pass

        def transcribe(self, path, language):
            return [types.SimpleNamespace(text=" minä menen kotiin ")], None

    monkeypatch.setitem(sys.modules, "faster_whisper",
                        types.SimpleNamespace(WhisperModel=FakeModel))
    takes = [say.Take(0, 0, "a.wav")]
    say.transcribe_takes(takes, ["mää meen kotiin"], ["minä menen kotiin"],
                         language="fi", whisper_model="x", device="cpu")
    assert takes[0].transcript == "minä menen kotiin"
    assert takes[0].score == 1.0
    say.transcribe_takes(takes, ["mää meen kotiin"], ["mää meen kotiin"],
                         language="fi", whisper_model="x", device="cpu")
    assert 0.6 < takes[0].score < 1.0


def test_choose_best_takes_the_highest_score_and_breaks_ties_early():
    takes = [say.Take(0, 0, "a", score=0.8), say.Take(0, 1, "b", score=0.95),
             say.Take(0, 2, "c", score=0.95)]
    assert say.choose_best(takes).take == 1


def test_parse_args_defaults_and_takes_floor(tmp_path):
    args = say.parse_args(["--text-file", "t.txt", "--voice-pack", "p",
                           "--out", "o"])
    assert args.takes == say.DEFAULT_TAKES
    assert args.max_chars == say.DEFAULT_MAX_CHARS
    assert args.gloss_file is None
    with pytest.raises(SystemExit):
        say.parse_args(["--text-file", "t", "--voice-pack", "p", "--out", "o",
                        "--takes", "0"])


def test_main_refuses_bad_input_before_touching_the_gpu(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(say, "render_takes",
                        lambda *a, **k: pytest.fail("must not render"))
    f = _write(tmp_path / "t.txt", "a" * 200 + "\n")
    pack = tmp_path / "pack"
    pack.mkdir()
    (pack / "meta.yaml").write_text("tier: few_shot\n", encoding="utf-8")
    (pack / "sample.wav").write_bytes(b"x")
    rc = say.main(["--text-file", str(f), "--voice-pack", str(pack),
                   "--out", str(tmp_path / "o")])
    assert rc == 2
    assert "F-007" in capsys.readouterr().err


def test_main_refuses_a_missing_voice_pack(tmp_path, monkeypatch):
    monkeypatch.setattr(say, "render_takes",
                        lambda *a, **k: pytest.fail("must not render"))
    f = _write(tmp_path / "t.txt", "lyhyt rivi\n")
    rc = say.main(["--text-file", str(f), "--voice-pack", str(tmp_path / "nope"),
                   "--out", str(tmp_path / "o")])
    assert rc == 2


def test_main_keeps_the_best_take_per_line(tmp_path, monkeypatch):
    f = _write(tmp_path / "t.txt", "yksi kaksi kolme\nneljä viisi\n")
    pack = tmp_path / "pack"
    pack.mkdir()
    (pack / "meta.yaml").write_text("tier: few_shot\n", encoding="utf-8")
    (pack / "sample.wav").write_bytes(b"x")
    heard = {(0, 0): "yksi kaksi", (0, 1): "yksi kaksi kolme",
             (1, 0): "neljä viisi", (1, 1): "neljä"}

    def fake_render(lines, out_dir, *, takes, **kw):
        return [say.Take(line=i, take=k, path=f"l{i}t{k}.wav")
                for i in range(len(lines)) for k in range(takes)], 24000

    def fake_transcribe(rendered, lines, scoring, **kw):
        for t in rendered:
            t.transcript = heard[(t.line, t.take)]
            t.score = say.best_similarity(t.transcript, lines[t.line],
                                          scoring[t.line])

    joined = []
    monkeypatch.setattr(say, "resolve_device", lambda d: "cpu")
    monkeypatch.setattr(say, "render_takes", fake_render)
    monkeypatch.setattr(say, "transcribe_takes", fake_transcribe)
    monkeypatch.setattr(say, "join_best",
                        lambda best, out, sr: joined.extend(best) or out / "best.mp3")
    out = tmp_path / "o"
    rc = say.main(["--text-file", str(f), "--voice-pack", str(pack),
                   "--out", str(out), "--takes", "2"])
    assert rc == 0
    assert [(t.line, t.take) for t in joined] == [(0, 1), (1, 0)]
    import json
    report = json.loads((out / "report.json").read_text(encoding="utf-8"))
    assert [l["chosen_take"] for l in report["lines"]] == [1, 0]


def test_read_lines_measures_the_normalized_text(tmp_path):
    """A short raw line that expands into a long one is still refused."""
    f = _write(tmp_path / "t.txt", "vuonna 1984\n")
    expand = lambda text: text.replace("1984", "tuhatyhdeksänsataakahdeksankymmentäneljä" * 3)
    with pytest.raises(ValueError, match="once normalized"):
        say.read_lines(f, None, 60, normalize=expand)
    assert say.read_lines(f, None, 60)[0] == ["vuonna 1984"]


def test_read_lines_refuses_lines_without_words(tmp_path):
    f = _write(tmp_path / "t.txt", "oikea rivi\n…\n")
    with pytest.raises(ValueError, match="no words"):
        say.read_lines(f, None, 120)
    g = _write(tmp_path / "g.txt", "oikea rivi\n--\n")
    f2 = _write(tmp_path / "t2.txt", "oikea rivi\ntoinen\n")
    with pytest.raises(ValueError, match="no words"):
        say.read_lines(f2, g, 120)


def test_concat_list_puts_a_gap_between_takes_only(tmp_path):
    best = [say.Take(0, 0, str(tmp_path / "a.wav")),
            say.Take(1, 2, str(tmp_path / "it's.wav"))]
    listing = say.concat_list(best, tmp_path / "gap.wav").splitlines()
    assert len(listing) == 3
    assert listing[0].endswith("a.wav'")
    assert listing[1].endswith("gap.wav'")
    assert "it'\\''s.wav" in listing[2]


def test_report_survives_a_failing_join(tmp_path, monkeypatch, capsys):
    import subprocess

    f = _write(tmp_path / "t.txt", "yksi kaksi\n")
    pack = tmp_path / "pack"
    pack.mkdir()
    (pack / "meta.yaml").write_text("tier: few_shot\n", encoding="utf-8")
    (pack / "sample.wav").write_bytes(b"x")
    monkeypatch.setattr(say, "resolve_device", lambda d: "cpu")
    monkeypatch.setattr(say, "render_takes", lambda lines, out, *, takes, **kw: (
        [say.Take(0, k, f"t{k}.wav") for k in range(takes)], 24000))

    def fake_transcribe(rendered, lines, scoring, **kw):
        for t in rendered:
            t.transcript, t.score = "yksi kaksi", 1.0

    def failing_join(best, out, sr):
        raise subprocess.CalledProcessError(1, "ffmpeg")

    monkeypatch.setattr(say, "transcribe_takes", fake_transcribe)
    monkeypatch.setattr(say, "join_best", failing_join)
    out = tmp_path / "o"
    rc = say.main(["--text-file", str(f), "--voice-pack", str(pack),
                   "--out", str(out), "--takes", "2"])
    assert rc == 1
    assert (out / "report.json").is_file()
    assert "joining the chosen takes failed" in capsys.readouterr().err
