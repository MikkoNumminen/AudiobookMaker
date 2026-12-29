"""What the engine script reuses from an earlier run, and which voices it takes."""

from __future__ import annotations

import os
import pickle
import subprocess
import sys
import types
from pathlib import Path

import pytest

import tests._runner_harness as harness
from tests._runner_harness import _Engine, _Wav, gca, make_runner


@pytest.fixture
def run(tmp_path, monkeypatch):
    return make_runner(tmp_path, monkeypatch)


def _paragraphs(words: list[str]) -> str:
    return "\n\n".join(
        " ".join([f"Kappale {w} kertoo tarinasta, ja siinä on tekstiä yhdeksi "
                  f"kokonaiseksi osaksi."] * 3) for w in words)


class TestReuse:
    def test_failures_far_apart_do_not_stop_the_next_run(self, run, monkeypatch):
        monkeypatch.setattr(harness, "TEXT", _paragraphs(
            ["punainen", "a", "b", "sininen", "c", "d", "vihreä", "e"]))
        bad = ("punainen", "sininen", "vihreä")
        assert run(_Engine(always_fail=bad)) == 0
        # The failed ones are the only chunks to make now; the rest is cached.
        assert run(_Engine(always_fail=bad)) == 0

    def test_a_settled_chunk_is_not_made_again(self, run):
        class Short(_Engine):
            def generate(self, text, **kw):
                super().generate(text, **kw)
                return _Wav(int(self.sr * 0.03 * len(text)))

        first = Short()
        assert run(first) == 0
        assert len(first.calls) > 4  # it did try
        again = Short()
        assert run(again) == 0
        assert again.calls == []
        fresh = Short()
        assert run(fresh, extra=("--no-resume",)) == 0
        assert len(fresh.calls) == len(first.calls)

    def test_a_moved_clip_is_the_same_voice(self, run, tmp_path):
        clips = [tmp_path / "a.wav", tmp_path / "b.wav"]
        for clip in clips:
            clip.write_bytes(b"the same recording")
        os.utime(clips[1], (1, 1))
        assert run(_Engine(), extra=("--ref-audio", str(clips[0]))) == 0
        second = _Engine()
        assert run(second, extra=("--ref-audio", str(clips[1]))) == 0
        assert second.calls == []
        clips[1].write_bytes(b"another recording!")
        third = _Engine()
        assert run(third, extra=("--ref-audio", str(clips[1]))) == 0
        assert third.calls

    def test_chunks_of_an_older_version_are_found(self, run, tmp_path, monkeypatch):
        clip = tmp_path / "a.wav"
        clip.write_bytes(b"recording")
        new_key = gca._voice_key
        with monkeypatch.context() as m:
            m.setattr(gca, "_voice_key",
                      lambda args, **_k: new_key(args, old_style=True))
            assert run(_Engine(), extra=("--ref-audio", str(clip))) == 0
        engine = _Engine()
        assert run(engine, extra=("--ref-audio", str(clip))) == 0
        assert engine.calls == []

    def test_the_full_book_of_another_document_is_removed(self, run):
        assert run(_Engine()) == 0
        stale = run.out_root / "00_full.mp3"
        stale.write_bytes(b"another book")
        assert run(_Engine()) == 0
        assert not stale.exists()


class TestFolderNames:
    @pytest.mark.parametrize("stem, folder", [
        ("Book", "Book"), ("Calm ", "Calm"), ("What Next..", "What Next"),
        ("...", "book"),
    ])
    def test_endings_windows_drops(self, tmp_path, stem, folder):
        assert gca._work_folder(tmp_path, stem) == tmp_path / folder

    def test_a_long_name_is_shortened_but_stays_unique(self, tmp_path):
        a, b = (gca._work_folder(tmp_path, "x" * 220 + end) for end in "ab")
        assert a != b
        assert len(str(a)) + gca._LONGEST_FILE_IN_FOLDER < 260 or (
            len(a.name) <= 24)

    def test_an_existing_folder_keeps_its_name(self, tmp_path, monkeypatch):
        monkeypatch.setattr(gca, "_LONGEST_FILE_IN_FOLDER", 5000)
        name = "a name that is a little too long"
        assert gca._work_folder(tmp_path, name).name != name
        (tmp_path / name / ".chunks").mkdir(parents=True)
        assert gca._work_folder(tmp_path, name).name == name


def test_a_line_that_is_not_read_keeps_the_other_headings():
    chapter = types.SimpleNamespace(content=(
        "Chapter One\n\nThe first paragraph is long enough to be read as one.\n\n"
        "***\n\nISBN 978-951-0-12345-6\n\n"
        "Chapter Two\n\nThe second paragraph is long enough to be read as well."))
    _chunks, headings = gca._prepare_chapter_chunks(chapter, 300, 0, "en")
    assert len(headings) == 2


def test_nothing_to_say_is_a_failure(run, monkeypatch):
    monkeypatch.setattr(harness, "TEXT", "* * *\n")
    assert run(_Engine()) == 1


class TestVoiceProblem:
    @pytest.fixture
    def pack(self, tmp_path):
        folder = tmp_path / "pack"
        folder.mkdir()
        (folder / "meta.yaml").write_text(
            "name: x\nlanguage: fi\ntier: few_shot\n", encoding="utf-8")
        (folder / "sample.wav").write_bytes(b"x")
        return folder

    def test_a_usable_pack(self, pack):
        assert gca._voice_problem(str(pack), None, "fi") is None
        # A clip can speak both languages.
        assert gca._voice_problem(str(pack), None, "en") is None

    def test_a_trained_pack_speaks_its_own_language_only(self, pack):
        (pack / "adapter.pt").write_bytes(b"x")
        assert gca._voice_problem(str(pack), None, "fi") is None
        assert "'fi'" in gca._voice_problem(str(pack), None, "en")

    def test_a_folder_from_training_needs_no_meta(self, tmp_path):
        (tmp_path / "adapter_config.json").write_text("{}")
        (tmp_path / "adapter_model.safetensors").write_bytes(b"x")
        assert gca._voice_problem(str(tmp_path), None, "fi") is None

    def test_what_is_refused(self, pack, tmp_path):
        assert "not found" in gca._voice_problem(None, "nope.wav", "fi")
        assert "not found" in gca._voice_problem(str(tmp_path / "no"), None, "fi")
        assert "not a voice pack" in gca._voice_problem(str(tmp_path), None, "fi")
        (pack / "sample.wav").unlink()
        assert "reference.wav" in gca._voice_problem(str(pack), None, "fi")
        (pack / "meta.yaml").write_text("tier: 'full_lora'\n", encoding="utf-8")
        assert "adapter.pt" in gca._voice_problem(str(pack), None, "fi")

    def test_the_run_stops_before_the_engine(self, run):
        engine = _Engine()
        assert run(engine, extra=("--voice-pack", "nope")) == 2
        assert engine.calls == []


class _Payload:
    def __init__(self, marker):
        self.marker = marker

    def __reduce__(self):
        return (open, (self.marker, "w"))


def test_a_shared_pack_cannot_run_code(tmp_path, monkeypatch):
    """adapter.pt comes from whoever made the pack."""
    marker = tmp_path / "ran"
    (tmp_path / "adapter.pt").write_bytes(pickle.dumps(_Payload(str(marker))))

    def load(path, *, weights_only, map_location):
        # torch: the restricted reader unless asked otherwise.
        if weights_only:
            raise pickle.UnpicklingError("Unsupported global")
        return pickle.loads(Path(path).read_bytes())

    def refuse(_path):
        raise ValueError("HeaderTooLarge")

    peft = types.ModuleType("peft")
    peft.LoraConfig = lambda **_k: None
    peft.get_peft_model = lambda model, _cfg: model
    utils = types.ModuleType("peft.utils")
    utils.set_peft_model_state_dict = lambda *_a: None
    torch = types.ModuleType("torch")
    torch.load = load
    st = types.ModuleType("safetensors")
    st_torch = types.ModuleType("safetensors.torch")
    st_torch.load_file = refuse
    for name, mod in {"peft": peft, "peft.utils": utils, "torch": torch,
                      "safetensors": st, "safetensors.torch": st_torch}.items():
        monkeypatch.setitem(sys.modules, name, mod)
    engine = types.SimpleNamespace(t3=types.SimpleNamespace(tfmr=None))
    with pytest.raises(pickle.UnpicklingError):
        gca._apply_lora_adapter(engine, tmp_path)
    assert not marker.exists()


def test_the_script_still_starts_on_its_own():
    out = subprocess.run([sys.executable, gca.__file__, "--help"],
                         capture_output=True, text=True)
    assert out.returncode == 0
