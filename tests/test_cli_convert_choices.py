"""What `convert`, `sample` and `config set` make of the user's choices.

Runs the real CLI in this process, with engines that note what they were asked
for and a Chatterbox runner that writes its files where the real one does.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from src import app_config, synthesis_orchestrator, tts_base
from src.cli._common import (
    EXIT_BAD_INPUT,
    EXIT_INTERNAL,
    EXIT_OK,
    EXIT_RUNTIME,
    decode_piped_text,
)
from src.cli.__main__ import main
from src.launcher_bridge import ChatterboxLineParser, ChatterboxRunner
from src.system_checks import check_disk_space
from src.tts_base import EngineStatus, Voice

TEXT = "This is a short text, and it is long enough to be read aloud. " * 3

RUNNER = '''
import pathlib, sys
arg = lambda name: sys.argv[sys.argv.index(name) + 1]
source = pathlib.Path(arg("--text-file"))
out = pathlib.Path(arg("--out")) / source.stem
out.mkdir(parents=True, exist_ok=True)
(out / "args.txt").write_text("\\n".join(sys.argv), encoding="utf-8")
print(f"[setup] out={out}")
if "BROKEN" in source.read_text(encoding="utf-8"):
    print("Traceback: the engine broke")
    sys.exit(1)
if "NOTHING" not in source.read_text(encoding="utf-8"):
    (out / "01_My text.mp3").write_bytes(b"speech")
    print("[chapter 1/1] wrote 01_My text.mp3 (1.0s)")
    print("[done] 1/1 chunks, 0m01s wall-clock")
'''


class FakeEngine:
    supports_voice_cloning = False
    supports_voice_description = False
    supports_per_chapter = True
    uses_subprocess = False
    requires_gpu = False

    def __init__(self, engine_id: str, **kw):
        self.id = self.display_name = engine_id
        self.asked: dict = {}
        self.__dict__.update(kw)

    def check_status(self):
        return EngineStatus(available=True)

    def supported_languages(self):
        return {"fi", "en"}

    def list_voices(self, language):
        if language not in ("fi", "en"):
            return []
        return [Voice(id=f"{self.id}-{language}", display_name="V",
                      language=language, gender="female")]

    def default_voice(self, language):
        return f"{self.id}-{language}"


@pytest.fixture
def cli(tmp_path, monkeypatch, capsys):
    """Run the CLI in an empty home; returns (exit code, stdout, stderr)."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(app_config, "CONFIG_DIR", home)
    monkeypatch.setattr(app_config, "CONFIG_FILE", home / "config.json")
    monkeypatch.setattr("src.cli.packs._packs_dir", lambda: home / "packs")
    monkeypatch.setattr(app_config, "_default_language_from_locale", lambda: "en")
    monkeypatch.setattr(
        synthesis_orchestrator, "default_output_dir", lambda: tmp_path / "books")
    for name in ("ENGINE", "LANGUAGE", "VOICE", "OUTPUT", "SPEED", "OUTPUT_MODE"):
        monkeypatch.delenv(f"AUDIOBOOKMAKER_{name}", raising=False)
    monkeypatch.chdir(tmp_path)

    engines = {
        "edge": FakeEngine("edge"),
        "piper": FakeEngine("piper", supports_per_chapter=False),
        "chatterbox_grandmom": FakeEngine(
            "chatterbox_grandmom", uses_subprocess=True,
            supports_voice_cloning=True, supports_per_chapter=False),
    }
    monkeypatch.setattr(tts_base, "get_engine", engines.get)

    script = tmp_path / "runner.py"
    script.write_text(RUNNER, encoding="utf-8")

    def plan(req, *_a, **_kw):
        sample = [str(tmp_path / "work")] if req.text_override else []
        out_dir = Path(sample[0] if sample else Path(req.output_path_hint).parent)
        # The runner names its folder after the file it is given.
        text = tmp_path / "in" / f"{Path(req.output_path_hint).stem}.txt"
        text.parent.mkdir(exist_ok=True)
        text.write_text(req.text_override or Path(req.pdf_path).read_text("utf-8"),
                        encoding="utf-8")
        extra = ["--no-resume"] if req.fresh else []
        for flag, value in (("--ref-audio", req.reference_audio),
                            ("--voice-pack", req.voice_pack_path)):
            extra += [flag, value] if value else []
        runner = ChatterboxRunner(
            sys.executable, str(script), text_path=str(text),
            out_dir=str(out_dir), extra_args=extra, language=req.language)
        return synthesis_orchestrator.ChatterboxPlan(
            runner=runner, out_dir=out_dir, input_label="x", cleanup_dirs=sample)

    monkeypatch.setattr(synthesis_orchestrator, "build_chatterbox_runner", plan)

    def synthesize(request, *, on_event):
        from src.launcher_bridge import ProgressEvent
        engines[request.engine_id].asked = vars(request)
        out = Path(request.output_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b"speech")
        on_event(ProgressEvent(kind="done", output_path=request.output_path))

    monkeypatch.setattr(
        synthesis_orchestrator, "run_inprocess_synthesis", synthesize)
    (tmp_path / "book.txt").write_text(TEXT, encoding="utf-8")

    def run(*argv):
        code = main(list(argv))
        captured = capsys.readouterr()
        return code, captured.out, captured.err

    run.engines = engines
    run.home = home
    return run


CHATTERBOX = ("--engine", "chatterbox_grandmom")


class TestChatterboxOutput:
    def test_the_requested_file_is_written_and_named(self, cli, tmp_path):
        target = tmp_path / "out" / "mine.mp3"
        code, out, err = cli("convert", "book.txt", *CHATTERBOX,
                             "--output", str(target), "--quiet")
        assert (code, out.strip()) == (EXIT_OK, str(target)), err
        assert target.read_bytes() == b"speech"

    def test_the_done_event_carries_the_path(self, cli, tmp_path):
        target = tmp_path / "mine.mp3"
        _, out, _ = cli("convert", "book.txt", *CHATTERBOX,
                        "--output", str(target), "--json")
        done = [e for e in map(json.loads, out.splitlines()) if e["kind"] == "done"]
        assert [e["output_path"] for e in done] == [str(target)]

    def test_a_run_without_an_mp3_is_a_failure(self, cli, tmp_path):
        (tmp_path / "book.txt").write_text("NOTHING", encoding="utf-8")
        code, out, err = cli("convert", "book.txt", *CHATTERBOX, "--quiet")
        assert (code, out) == (EXIT_RUNTIME, "")
        assert "without making an MP3" in err

    def test_quiet_still_says_why_the_engine_failed(self, cli, tmp_path):
        (tmp_path / "book.txt").write_text("BROKEN", encoding="utf-8")
        code, _, err = cli("convert", "book.txt", *CHATTERBOX, "--quiet")
        assert code == EXIT_RUNTIME
        assert "the engine broke" in err

    def test_fresh_reaches_the_runner(self, cli, tmp_path):
        args = tmp_path / "books" / "book" / "args.txt"
        cli("convert", "book.txt", *CHATTERBOX)
        assert "--no-resume" not in args.read_text("utf-8")
        cli("convert", "book.txt", *CHATTERBOX, "--overwrite", "fresh")
        assert "--no-resume" in args.read_text("utf-8")

    def test_a_sample_leaves_only_the_sample(self, cli, tmp_path):
        code, _, _ = cli("sample", "book.txt", *CHATTERBOX)
        assert code == EXIT_OK
        assert [p.name for p in (tmp_path / "books").iterdir()] == ["book_sample.mp3"]
        assert not (tmp_path / "work").exists()


class TestVoiceAndLanguage:
    def _save(self, **kw):
        app_config.save(app_config.UserConfig(**kw))

    def test_a_saved_voice_of_the_other_language_is_not_used(self, cli):
        self._save(language="fi", voice_id="edge-fi")
        cli("convert", "book.txt")
        assert cli.engines["edge"].asked["voice_id"] == "edge-fi"
        cli("convert", "book.txt", "--language", "en")
        assert cli.engines["edge"].asked["voice_id"] != "edge-fi"

    @pytest.mark.parametrize("raw", ["EN", "en-US", "en_GB"])
    def test_other_spellings_of_a_language(self, cli, raw):
        cli("convert", "book.txt", "--language", raw)
        assert cli.engines["edge"].asked["language"] == "en"

    def test_an_unknown_language_is_refused(self, cli):
        code, _, err = cli("convert", "book.txt", "--language", "english")
        assert code == EXIT_BAD_INPUT and "english" in err

    def test_the_language_default_is_the_apps(self, cli):
        cli("convert", "book.txt")
        assert cli.engines["edge"].asked["language"] == "en"

    @pytest.fixture
    def pack(self, cli):
        folder = cli.home / "packs" / "my_voice"
        folder.mkdir(parents=True)
        for name in ("sample.wav", "reference.wav"):
            (folder / name).write_bytes(b"RIFF")
        (folder / "meta.yaml").write_text(
            "name: My voice\nlanguage: fi\ntier: few_shot\ntier_reason: x\n"
            "total_source_minutes: 0.3\nemotion_coverage: {}\n"
            "base_model: base\ncreated_at: '2026-01-01'\nformat_version: 1\n",
            encoding="utf-8")
        return folder

    @pytest.mark.parametrize("how", ["name", "folder", "saved", "voice"])
    def test_a_voice_pack_is_found(self, cli, pack, tmp_path, how):
        extra = {"name": ("--voice-pack", "my_voice"),
                 "folder": ("--voice-pack", str(pack)),
                 "voice": ("--voice", "voicepack:my_voice"), "saved": ()}[how]
        if how == "saved":
            self._save(voice_id="voicepack:my_voice", language="fi")
        code, _, err = cli("convert", "book.txt", *CHATTERBOX, *extra)
        assert code == EXIT_OK, err
        used = (tmp_path / "books" / "book" / "args.txt").read_text("utf-8")
        assert str(pack) in used

    def test_a_missing_pack_stops_the_run(self, cli):
        code, _, err = cli("convert", "book.txt", *CHATTERBOX, "--voice-pack", "nope")
        assert code == EXIT_BAD_INPUT and "packs list" in err

    def test_a_saved_pack_that_was_removed_is_only_noted(self, cli):
        """The user did not name it, so the default voice reads the book."""
        self._save(voice_id="voicepack:gone")
        code, _, err = cli("convert", "book.txt", *CHATTERBOX)
        assert code == EXIT_OK and "default voice" in err

    def test_a_pack_with_another_engine_is_refused(self, cli, pack):
        code, _, err = cli("convert", "book.txt", "--voice-pack", "my_voice")
        assert code == EXIT_BAD_INPUT and "chatterbox_grandmom" in err

    def _args(self, tmp_path):
        return (tmp_path / "books" / "book" / "args.txt").read_text("utf-8")

    def test_a_saved_pack_is_used_only_for_its_own_language(
            self, cli, pack, tmp_path):
        """As in the app, which does not list a Finnish pack for English."""
        self._save(voice_id="voicepack:my_voice", language="fi")
        code, _, err = cli("convert", "book.txt", *CHATTERBOX, "--language", "en")
        assert code == EXIT_OK, err
        assert "--voice-pack" not in self._args(tmp_path)

    def test_a_folder_does_not_hide_the_installed_pack(self, cli, pack, tmp_path):
        (tmp_path / "my_voice").mkdir()  # the recordings it was made from
        self._save(voice_id="voicepack:my_voice", language="fi")
        code, _, err = cli("convert", "book.txt", *CHATTERBOX)
        assert code == EXIT_OK and str(pack) in self._args(tmp_path), err

    def test_a_bare_pack_name_is_a_voice_too(self, cli, pack, tmp_path):
        code, _, err = cli("convert", "book.txt", *CHATTERBOX,
                           "--voice", "my_voice")
        assert code == EXIT_OK and str(pack) in self._args(tmp_path), err

    def test_an_unknown_voice_stops_the_run(self, cli, monkeypatch, tmp_path):
        code, _, err = cli("convert", "book.txt", *CHATTERBOX, "--voice", "typo")
        assert code == EXIT_BAD_INPUT
        assert "typo" in err and "chatterbox_grandmom-en" in err
        # The variable may be meant for another engine.
        monkeypatch.setenv("AUDIOBOOKMAKER_VOICE", "edge-fi")
        code, _, err = cli("convert", "book.txt", *CHATTERBOX)
        assert code == EXIT_OK and "edge-fi" in err

    def test_who_speaks_when_the_app_has_a_recording(self, cli, pack, tmp_path):
        clip = tmp_path / "clip.wav"
        clip.write_bytes(b"x")
        self._save(reference_audio=str(clip), voice_id="voicepack:my_voice",
                   language="fi")
        # Nothing named: the recording, before the pack, and it is told.
        _, _, err = cli("convert", "book.txt", *CHATTERBOX)
        args = self._args(tmp_path)
        assert str(clip) in args and "--voice-pack" not in args
        assert str(clip) in err
        # A voice named in the command: neither of the two.
        cli("convert", "book.txt", *CHATTERBOX,
            "--voice", "chatterbox_grandmom-fi")
        args = self._args(tmp_path)
        assert "--ref-audio" not in args and "--voice-pack" not in args

    def test_a_recording_in_the_command_is_not_mixed_with_the_saved_pack(
            self, cli, pack, tmp_path):
        self._save(voice_id="voicepack:my_voice", language="fi")
        clip = tmp_path / "clip.wav"
        clip.write_bytes(b"x")
        cli("convert", "book.txt", *CHATTERBOX, "--ref-audio", str(clip))
        assert "--voice-pack" not in self._args(tmp_path)
        cli("convert", "book.txt", *CHATTERBOX, "--ref-audio", str(clip),
            "--voice-pack", "my_voice")
        assert "--voice-pack" in self._args(tmp_path)

    def test_a_saved_voice_nobody_has_is_told(self, cli):
        self._save(engine_id="edge", voice_id="edge-xx", language="en")
        assert "edge-xx" in cli("convert", "book.txt")[2]
        self._save(engine_id="edge", voice_id="edge-fi", language="en")
        assert "edge-fi" not in cli("convert", "book.txt")[2]

    def test_a_mistyped_reference_file_stops_the_run(self, cli):
        code, _, err = cli("convert", "book.txt", *CHATTERBOX, "--ref-audio", "x.wav")
        assert code == EXIT_BAD_INPUT and "x.wav" in err


class TestWhereTheOutputGoes:
    @pytest.mark.parametrize("given, made", [
        ("folder", "folder/book.mp3"), ("new/", "new/book.mp3"),
        ("mine", "mine.mp3"), ("mine.mp3", "mine.mp3"),
    ])
    def test_single(self, cli, tmp_path, given, made):
        (tmp_path / "folder").mkdir()
        code, out, _ = cli("convert", "book.txt", "--output", given, "--quiet")
        assert code == EXIT_OK
        assert Path(out.strip()) == tmp_path / made

    def test_another_ending_is_refused_before_any_speech(self, cli):
        code, _, _ = cli("convert", "book.txt", "--output", "mine.wav")
        assert code == EXIT_BAD_INPUT
        assert cli.engines["edge"].asked == {}

    def test_chapters_go_into_a_folder_that_is_not_called_mp3(self, cli, tmp_path):
        cli("convert", "book.txt", "--output-mode", "per-chapter")
        assert Path(cli.engines["edge"].asked["output_path"]) == (
            tmp_path / "books" / "book_chapters")

    def test_the_apps_chapter_choice_does_not_stop_other_engines(self, cli):
        app_config.save(app_config.UserConfig(output_mode="chapters"))
        code, _, err = cli("convert", "book.txt", "--engine", "piper")
        assert code == EXIT_OK and "one MP3" in err
        code, _, _ = cli("convert", "book.txt", "--engine", "piper",
                         "--output-mode", "per-chapter")
        assert code == EXIT_BAD_INPUT

    def test_the_default_folder_is_left_alone_when_output_is_given(
            self, cli, tmp_path, monkeypatch):
        def refuse():
            raise PermissionError("System32")
        monkeypatch.setattr(synthesis_orchestrator, "default_output_dir", refuse)
        code, _, err = cli("convert", "book.txt", "--output", "mine.mp3")
        assert code == EXIT_OK, err

    def test_the_folder_chosen_in_the_app(self, cli, tmp_path):
        folder = tmp_path / "My audiobooks"
        folder.mkdir()
        app_config.save(app_config.UserConfig(output_dir=str(folder)))
        cli("convert", "book.txt")
        assert Path(cli.engines["edge"].asked["output_path"]) == folder / "book.mp3"
        shutil.rmtree(folder)
        code, _, err = cli("convert", "book.txt")
        assert code == EXIT_OK and "gone" in err
        assert (tmp_path / "books" / "book.mp3").is_file()

    def test_an_mp3_name_is_never_a_folder_of_chapters(self, cli, tmp_path):
        app_config.save(app_config.UserConfig(output_mode="chapters"))
        code, _, err = cli("convert", "book.txt", "--output", "mine.mp3")
        assert code == EXIT_OK and "one MP3" in err
        assert cli.engines["edge"].asked["output_mode"] == "single"
        code, _, _ = cli("convert", "book.txt", "--output", "mine.mp3",
                         "--output-mode", "per-chapter")
        assert code == EXIT_BAD_INPUT

    def test_the_engines_work_folder_is_not_a_place_for_the_mp3(
            self, cli, tmp_path):
        (tmp_path / "out" / "mine" / ".chunks").mkdir(parents=True)
        code, out, _ = cli("convert", "book.txt", *CHATTERBOX,
                           "--output", "out/mine", "--quiet")
        assert code == EXIT_OK
        assert Path(out.strip()) == tmp_path / "out" / "mine.mp3"

    @pytest.mark.skipif(sys.platform != "win32", reason="Windows names")
    @pytest.mark.parametrize("name", [
        "Book: Part One.mp3", "Who?.mp3", "a*b.mp3", 'My" --quiet'])
    def test_names_windows_cannot_hold_are_refused_first(
            self, cli, tmp_path, name):
        code, _, err = cli("convert", "book.txt", "--output", name, "--dry-run")
        assert code == EXIT_BAD_INPUT and "--output" in err or "allow" in err
        assert not (tmp_path / "Book").exists()

    @pytest.mark.skipif(sys.platform != "win32", reason="Windows names")
    def test_a_folder_whose_closing_quote_was_swallowed(self, cli, tmp_path):
        code, out, err = cli("convert", "book.txt", "--quiet",
                             "--output", str(tmp_path / "My Books") + '"')
        assert code == EXIT_OK, err
        assert Path(out.strip()) == tmp_path / "My Books" / "book.mp3"

    def test_skip_needs_a_finished_book(self, cli, tmp_path):
        target = tmp_path / "mine.mp3"
        target.write_bytes(b"")
        args = ("convert", "book.txt", "--output", str(target),
                "--overwrite", "skip")
        cli(*args)
        assert target.read_bytes() == b"speech"
        assert "Skipped" in cli(*args)[1]

    def test_half_a_folder_of_chapters_is_not_a_finished_book(
            self, cli, tmp_path, monkeypatch):
        from src.pdf_parser import Chapter
        book = type("B", (), {
            "chapters": [Chapter(title=t, content="text", page_start=1, page_end=1, index=i)
                         for i, t in enumerate("ab")], "full_text": "text"})()
        monkeypatch.setattr(synthesis_orchestrator, "parse_book",
                            lambda *_a, **_k: book)
        from src.cli.convert import _is_finished
        (tmp_path / "c").mkdir()
        (tmp_path / "c" / "01_a.mp3").write_bytes(b"x")
        assert not _is_finished(str(tmp_path / "c"), "per-chapter", "book.txt")
        (tmp_path / "c" / "01_other.mp3").write_bytes(b"x")  # chapter 1 again
        assert not _is_finished(str(tmp_path / "c"), "per-chapter", "book.txt")
        (tmp_path / "c" / "02_b.mp3").write_bytes(b"x")
        assert _is_finished(str(tmp_path / "c"), "per-chapter", "book.txt")


class TestBadInput:
    def test_an_empty_text(self, cli, tmp_path):
        (tmp_path / "book.txt").write_text(" \n", encoding="utf-8")
        code, _, err = cli("convert", "book.txt")
        assert code == EXIT_BAD_INPUT and "no text" in err

    def test_a_dry_run_refuses_what_a_real_run_would(self, cli):
        assert cli("convert", "book.txt", "--engine", "nope", "--dry-run")[0] == (
            EXIT_BAD_INPUT)

    @pytest.mark.parametrize("data", [
        "pöllö".encode("utf-8"), "pöllö".encode("utf-8-sig"),
        "pöllö".encode("utf-16"),
    ])
    def test_piped_text(self, data):
        assert decode_piped_text(data) == "pöllö"

    @pytest.mark.skipif(sys.platform != "win32", reason="the console's code page")
    @pytest.mark.parametrize("page", [437, 850])
    def test_piped_ansi_and_typed_text(self, monkeypatch, page):
        import ctypes
        monkeypatch.setattr(
            ctypes.windll.kernel32, "GetConsoleCP", lambda: page)
        for text in ("Hyvää yötä, Älä pelkää.", "\u201cDon\u2019t,\u201d she said."):
            assert decode_piped_text(text.encode("cp1252")) == text
        typed = "Hyvää yötä, Älä pelkää."
        assert decode_piped_text(typed.encode(f"cp{page}")) == typed

    @pytest.mark.parametrize("text, warned", [
        ("Hyv? y?t? kaikille", True), ("?iti tuli kotiin", True),
        ("What? No! See https://x.y/find?q=cats", False)])
    def test_letters_lost_in_powershell_are_noticed(self, capsys, text, warned):
        from src.cli._common import warn_about_lost_letters
        warn_about_lost_letters(text)
        assert bool(capsys.readouterr().err) is warned

    def test_piped_text_in_another_code_page_is_still_text(self):
        assert "ll" in decode_piped_text("pöllö".encode("cp1252"))


class TestConfig:
    @pytest.mark.parametrize("key, value, stored", [
        ("ui_language", "EN", "en"), ("speed", "fast", "+25%"),
        ("speed", "10%", "+10%"), ("output_mode", "per-chapter", "chapters"),
        ("engine_id", "piper", "piper"),
    ])
    def test_values_are_stored_as_the_app_reads_them(self, cli, key, value, stored):
        assert cli("config", "set", key, value)[0] == EXIT_OK
        assert getattr(app_config.load(), key) == stored

    @pytest.mark.parametrize("key, value", [
        ("ui_language", "english"), ("speed", "quick"), ("engine_id", "egde"),
        ("language", "english"), ("output_mode", "both"), ("input_mode", "epub"),
    ])
    def test_values_the_app_cannot_use_are_refused(self, cli, key, value):
        assert cli("config", "set", key, value)[0] == EXIT_BAD_INPUT
        assert not app_config.CONFIG_FILE.exists()

    @pytest.mark.parametrize("data", [
        b"[]", b"null", '{"language": "ä"}'.encode("cp1252"),
        '{"language": "fi"}'.encode("utf-16"), b'{"language": "fi",}',
    ])
    def test_a_broken_file_neither_stops_nor_loses_anything(self, cli, data):
        app_config.CONFIG_FILE.write_bytes(data)
        assert app_config.load() == app_config.UserConfig()
        assert cli("config", "set", "language", "fi")[0] == EXIT_BAD_INPUT
        assert app_config.CONFIG_FILE.read_bytes() == data
        # The app saves its settings on every run; the old file stays beside it.
        assert app_config.save(app_config.UserConfig(language="fi"))
        assert app_config.load().language == "fi"
        assert (cli.home / "config.json.bak").read_bytes() == data

    def test_one_bad_value_does_not_cost_the_others(self, cli):
        app_config.CONFIG_FILE.write_text(json.dumps(
            {"ui_language": "english", "language": "fi", "log_panel_visible": "x"}),
            encoding="utf-8")
        cfg = app_config.load()
        assert (cfg.ui_language, cfg.language, cfg.log_panel_visible) == ("", "fi", True)

    def test_a_failed_write_is_reported(self, cli, monkeypatch):
        monkeypatch.setattr(app_config, "save", lambda _cfg: False)
        code, out, err = cli("config", "set", "language", "fi")
        assert (code, out) == (EXIT_INTERNAL, "") and "not saved" in err


def test_the_bridge_names_files_in_full():
    parser = ChatterboxLineParser()
    parser.parse("[setup] out=/books/my book")
    event = parser.parse("[chapter 1/2] wrote 01_My text.mp3 (1.0s)")
    assert Path(event.output_path) == Path("/books/my book/01_My text.mp3")


def test_disk_space_for_a_bare_file_name(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "book.mp3").write_bytes(b"x")
    assert check_disk_space("book.mp3").total_gb > 0
    assert check_disk_space("not there.mp3").total_gb > 0


def test_pygame_says_nothing_on_stdout():
    pytest.importorskip("pygame")
    code = ("import src._audio_player as p, sys\n"
            "try:\n    p.get_player()._ensure_init()\nexcept Exception:\n    pass\n")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert "pygame" not in out.stdout


def test_doctor_does_not_vouch_for_versions_it_cannot_compare(tmp_path):
    from src import version_manifest
    health = version_manifest.probe_venv(sys.executable, path=tmp_path / "gone.txt")
    assert health.probe_failed and not health.healthy
    for spec in ("audiobookmaker.spec", "audiobookmaker_cli.spec"):
        assert "requirements-chatterbox.txt" in Path(
            __file__).parents[1].joinpath(spec).read_text("utf-8")


class TestJsonAndVoiceVariable:
    @pytest.mark.parametrize("text", ["NOTHING", "BROKEN"])
    def test_a_failed_run_ends_with_an_error_event(self, cli, tmp_path, text):
        (tmp_path / "book.txt").write_text(text, encoding="utf-8")
        code, out, _ = cli("convert", "book.txt", *CHATTERBOX, "--json")
        events = [json.loads(line) for line in out.splitlines()]
        assert code == EXIT_RUNTIME
        assert sum(e["kind"] == "error" for e in events) == 1

    def test_a_recording_in_the_command_beats_the_variables_pack(
            self, cli, tmp_path, monkeypatch):
        clip = tmp_path / "clip.wav"
        clip.write_bytes(b"x")
        monkeypatch.setenv("AUDIOBOOKMAKER_VOICE", "voicepack:my_voice")
        code, _, err = cli("convert", "book.txt", *CHATTERBOX,
                           "--ref-audio", str(clip))
        assert code == EXIT_OK, err
        args = (tmp_path / "books" / "book" / "args.txt").read_text("utf-8")
        assert "--voice-pack" not in args and str(clip) in args
