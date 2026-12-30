"""Speech that ends too soon in a short chapter or a short text."""

from __future__ import annotations

import json
import sys
import types

import pytest

import tests._runner_harness as harness
from tests._runner_harness import _Engine, _Wav, gca, make_runner


# ------------------------------------------------- pauses that stopped the voice

def _analyzer(needed: int, looks_at: int, monkeypatch):
    """The part of the library's analyzer that stops a voice that is stuck."""

    class AlignmentStreamAnalyzer:
        def __init__(self):
            self.generated_tokens = []

        def step(self, logits, next_token=None):
            if next_token is not None:
                self.generated_tokens.append(next_token)
                if len(self.generated_tokens) > 8:
                    self.generated_tokens = self.generated_tokens[-8:]
            stuck = (len(self.generated_tokens) >= needed
                     and len(set(self.generated_tokens[-looks_at:])) == 1)
            return "stop" if stuck else logits

    name = "chatterbox.models.t3.inference.alignment_stream_analyzer"
    parts = name.split(".")
    for n in range(1, len(parts) + 1):
        monkeypatch.setitem(sys.modules, ".".join(parts[:n]),
                            types.ModuleType(".".join(parts[:n])))
    sys.modules[name].AlignmentStreamAnalyzer = AlignmentStreamAnalyzer
    return AlignmentStreamAnalyzer


# 0.1.7 as published, a development version, and 0.1.7 as the installer edits it.
@pytest.mark.parametrize("needed, looks_at", [(3, 2), (3, 3), (10, 10)])
def test_a_pause_does_not_stop_the_voice(monkeypatch, needed, looks_at):
    analyzer = _analyzer(needed, looks_at, monkeypatch)()
    gca._let_pauses_pass()
    speech = [1, 2, 3] + [7] * (gca.STOP_AFTER_REPEATS - 1) + [4, 4, 4, 5]
    assert [analyzer.step("go on", t) for t in speech] == ["go on"] * len(speech)


@pytest.mark.parametrize("needed, looks_at", [(3, 2), (3, 3), (10, 10)])
def test_a_voice_that_is_stuck_is_still_stopped(monkeypatch, needed, looks_at):
    analyzer = _analyzer(needed, looks_at, monkeypatch)()
    gca._let_pauses_pass()
    said = [analyzer.step("go on", t) for t in [1] + [7] * gca.STOP_AFTER_REPEATS]
    assert said == ["go on"] * gca.STOP_AFTER_REPEATS + ["stop"]


def test_the_change_is_made_once(monkeypatch):
    cls = _analyzer(3, 2, monkeypatch)
    gca._let_pauses_pass()
    step = cls.step
    gca._let_pauses_pass()
    assert cls.step is step


def test_an_engine_without_that_check_still_loads(monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "chatterbox", types.ModuleType("chatterbox"))
    gca._let_pauses_pass()
    assert "[warn]" in capsys.readouterr().out


# ------------------------------------------------------- what a chapter is judged by

@pytest.fixture
def rates_file(tmp_path, monkeypatch):
    path = tmp_path / "home" / "voice_rates.json"
    monkeypatch.setattr(gca, "VOICE_RATES_FILE", path)
    return path


def _args(**more):
    return types.SimpleNamespace(
        **{"language": "fi", "voice_pack": None, "ref_audio": None, **more})


def test_a_short_chapter_is_compared_with_the_book_so_far():
    assert gca._reference_rate([0.07] * 8, 0.06) == 0.07
    assert gca._reference_rate([0.07] * 7, 0.06) == 0.06


def test_the_rate_of_a_voice_is_remembered(rates_file):
    pack = _args(voice_pack="pack")
    assert gca._known_voice_rate(pack, "key") == 0.0
    gca._remember_voice_rate("key", "fi", [0.071] * 7)
    assert not rates_file.exists(), "too few to tell"
    gca._remember_voice_rate("key", "fi", [0.071] * 9)
    assert gca._known_voice_rate(pack, "key") == 0.071
    assert gca._known_voice_rate(pack, "other key") == 0.0
    assert gca._known_voice_rate(_args(voice_pack="pack", language="en"), "key") == 0.0


def test_the_built_in_voices_have_a_rate_from_the_start(rates_file):
    assert gca._known_voice_rate(_args(), "key") == gca.BUILT_IN_VOICE_RATES["fi"]
    assert gca._known_voice_rate(_args(ref_audio="own.wav"), "key") == 0.0


@pytest.mark.parametrize("content", ["", "{", "[1]", '{"a": "x"}', '{"a": null}'])
def test_an_unreadable_rates_file_is_ignored(rates_file, content):
    rates_file.parent.mkdir()
    rates_file.write_text(content, encoding="utf-8")
    assert gca._read_voice_rates() == {}
    gca._remember_voice_rate("key", "fi", [0.07] * 8)
    assert list(json.loads(rates_file.read_text("utf-8")).values()) == [0.07]


def test_only_the_newest_rates_are_kept(rates_file, monkeypatch):
    monkeypatch.setattr(gca, "VOICE_RATES_KEPT", 2)
    for name in "abc":
        gca._remember_voice_rate(name, "fi", [0.07] * 8)
    assert len(gca._read_voice_rates()) == 2
    assert gca._known_voice_rate(_args(voice_pack="p"), "a") == 0.0


# --------------------------------------------------------------- the whole run

class _CutsOnce(_Engine):
    """Loses the last sentence of the first paragraph the first time."""

    def generate(self, text, **kwargs):
        first_time = not any(text == said for said, _on in self.calls)
        wav = super().generate(text, **kwargs)
        rate = 0.0595 if first_time and text.startswith("Ens") else 0.069
        return _Wav(int(self.sr * rate * len(text)))


def _times_said(engine, start):
    return sum(text.startswith(start) for text, _on in engine.calls)


def test_a_cut_off_chunk_in_a_short_text_is_made_again(tmp_path, monkeypatch):
    """0.0595 is above the fixed limit, and two paragraphs have no median."""
    run, engine = make_runner(tmp_path, monkeypatch), _CutsOnce()
    assert run(engine) == 0
    assert _times_said(engine, "Ens") == 2
    assert _times_said(engine, "Toinen") == 1


def test_an_unknown_voice_is_not_judged_by_another(tmp_path, monkeypatch):
    clip = tmp_path / "own.wav"
    clip.write_bytes(b"clip")
    run, engine = make_runner(tmp_path, monkeypatch), _CutsOnce()
    monkeypatch.setattr(gca, "_own_copy", lambda path, folder: path)
    assert run(engine, extra=("--ref-audio", str(clip))) == 0
    assert _times_said(engine, "Ens") == 1


def test_a_long_run_teaches_the_rate(tmp_path, monkeypatch):
    run = make_runner(tmp_path, monkeypatch)
    monkeypatch.setattr(harness, "TEXT", "\n\n".join(
        f"{harness.FIRST} {harness.SECOND} Sana on {word}." for word in
        "auto bussi juna laiva lento metro pyora ratikka taksi vene "
        "aamu ilta kesa talvi".split()))
    assert run(_Engine()) == 0
    assert list(gca._read_voice_rates().values()) == [pytest.approx(0.082, abs=0.001)]
