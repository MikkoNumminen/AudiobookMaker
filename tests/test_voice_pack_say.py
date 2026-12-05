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
    with pytest.raises(ValueError, match=r"line 2 \(130 chars\)"):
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


def test_score_ignores_case_and_punctuation():
    assert say.score("Kävin pihalla, ja se näytti hyvältä.",
                     "kävin pihalla ja se näytti hyvältä") == 1.0


def test_score_drops_when_the_end_of_the_line_is_missing():
    full = say.score("kävin pihalla ja se näytti hyvältä",
                     "kävin pihalla ja se näytti hyvältä")
    cut = say.score("kävin pihalla ja se näytti hyvältä", "kävin pihalla")
    assert cut < full
    assert say.score("kaksi sanaa", "") == 0.0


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
    heard = {(0, 0): "yksi kaksi", (0, 1): "yksi kaksi kolme",
             (1, 0): "neljä viisi", (1, 1): "neljä"}

    def fake_render(lines, out_dir, *, takes, **kw):
        return [say.Take(line=i, take=k, path=f"l{i}t{k}.wav")
                for i in range(len(lines)) for k in range(takes)]

    def fake_transcribe(rendered, scoring, **kw):
        for t in rendered:
            t.transcript = heard[(t.line, t.take)]
            t.score = say.score(scoring[t.line], t.transcript)

    joined = []
    monkeypatch.setattr(say, "render_takes", fake_render)
    monkeypatch.setattr(say, "transcribe_takes", fake_transcribe)
    monkeypatch.setattr(say, "join_best", lambda best, out: joined.extend(best))
    out = tmp_path / "o"
    rc = say.main(["--text-file", str(f), "--voice-pack", str(pack),
                   "--out", str(out), "--takes", "2"])
    assert rc == 0
    assert [(t.line, t.take) for t in joined] == [(0, 1), (1, 0)]
    import json
    report = json.loads((out / "report.json").read_text(encoding="utf-8"))
    assert [l["chosen_take"] for l in report["lines"]] == [1, 0]
