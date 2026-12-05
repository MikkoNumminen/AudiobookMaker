"""Unit tests for the ``scripts/voice_pack_analyze.py`` CLI orchestrator.

Everything is routed through injected ``transcribe_fn`` / ``diarize_fn``
hooks so none of these tests touch faster-whisper, pyannote, a GPU, or a
real audio file.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

# Import scripts/voice_pack_analyze.py by path — scripts/ is not a package.
_SCRIPT_PATH = (
    Path(__file__).resolve().parents[1] / "scripts" / "voice_pack_analyze.py"
)
_spec = importlib.util.spec_from_file_location("voice_pack_analyze", _SCRIPT_PATH)
voice_pack_analyze = importlib.util.module_from_spec(_spec)
sys.modules["voice_pack_analyze"] = voice_pack_analyze
assert _spec.loader is not None
_spec.loader.exec_module(voice_pack_analyze)  # type: ignore[union-attr]

from src.voice_pack.types import AsrSegment, DiarTurn  # noqa: E402


# --- Test fixtures ---------------------------------------------------------


def _fake_segments() -> list[AsrSegment]:
    """A small set of ASR segments with varied durations and confidence."""
    return [
        AsrSegment(start=0.0, end=3.0, text="Hello there friend.", confidence=0.9),
        AsrSegment(start=3.5, end=6.5, text="How are you today?", confidence=0.85),
        AsrSegment(start=7.0, end=10.0, text="I am doing well.", confidence=0.8),
        AsrSegment(start=11.0, end=14.0, text="That is good to hear.", confidence=0.7),
        AsrSegment(start=15.0, end=18.0, text="Indeed it is.", confidence=0.9),
    ]


def _fake_turns() -> list[DiarTurn]:
    """Two speakers, one dominant."""
    return [
        DiarTurn(start=0.0, end=10.5, speaker="SPEAKER_00"),
        DiarTurn(start=10.5, end=14.5, speaker="SPEAKER_01"),
        DiarTurn(start=14.5, end=18.5, speaker="SPEAKER_00"),
    ]


def _make_fakes() -> tuple[Any, Any]:
    def fake_transcribe(audio_path, **kwargs):  # noqa: ARG001 - signature compat
        return _fake_segments()

    def fake_diarize(audio_path, **kwargs):  # noqa: ARG001 - signature compat
        return _fake_turns()

    return fake_transcribe, fake_diarize


@pytest.fixture()
def fake_audio(tmp_path: Path) -> Path:
    audio = tmp_path / "sample_input.wav"
    audio.write_bytes(b"RIFF....WAVEfmt ")  # contents irrelevant for these tests
    return audio


# --- Tests -----------------------------------------------------------------


def test_analyze_writes_three_files(fake_audio: Path, tmp_path: Path) -> None:
    out = tmp_path / "out"
    transcribe, diarize = _make_fakes()

    result = voice_pack_analyze.analyze(
        fake_audio,
        out,
        transcribe_fn=transcribe,
        diarize_fn=diarize,
    )

    assert (out / "transcripts.jsonl").exists()
    assert (out / "speakers.yaml").exists()
    assert (out / "report.md").exists()
    assert result.out_dir == out
    assert len(result.chunks) >= 1
    # At least one speaker survived the quality filter.
    assert len(result.speakers) >= 1


def test_analyze_jsonl_one_per_line_valid_json(
    fake_audio: Path, tmp_path: Path
) -> None:
    out = tmp_path / "out"
    transcribe, diarize = _make_fakes()

    voice_pack_analyze.analyze(
        fake_audio, out, transcribe_fn=transcribe, diarize_fn=diarize
    )

    raw = (out / "transcripts.jsonl").read_text(encoding="utf-8").splitlines()
    assert raw, "expected at least one chunk line"
    expected_keys = {"start", "end", "text", "speaker", "confidence"}
    for line in raw:
        obj = json.loads(line)
        assert isinstance(obj, dict)
        assert expected_keys.issubset(obj.keys())


def test_analyze_speakers_yaml_sorted_desc(
    fake_audio: Path, tmp_path: Path
) -> None:
    out = tmp_path / "out"
    transcribe, diarize = _make_fakes()

    voice_pack_analyze.analyze(
        fake_audio, out, transcribe_fn=transcribe, diarize_fn=diarize
    )

    data = yaml.safe_load((out / "speakers.yaml").read_text(encoding="utf-8"))
    assert isinstance(data, list) and len(data) >= 2
    totals = [entry["total_seconds"] for entry in data]
    assert totals == sorted(totals, reverse=True)
    # SPEAKER_00 is the dominant one in our fixture.
    assert data[0]["speaker"] == "SPEAKER_00"


def test_analyze_report_contains_tier_legend(
    fake_audio: Path, tmp_path: Path
) -> None:
    out = tmp_path / "out"
    transcribe, diarize = _make_fakes()

    voice_pack_analyze.analyze(
        fake_audio, out, transcribe_fn=transcribe, diarize_fn=diarize
    )

    report = (out / "report.md").read_text(encoding="utf-8")
    assert "full_lora" in report
    assert "few_shot" in report
    assert fake_audio.name in report
    assert "| Speaker | Total minutes | Chunks | Mean chunk (s) | Quality tier |" in report


def test_main_returns_zero_on_success(
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
    fake_audio: Path,
    tmp_path: Path,
) -> None:
    out = tmp_path / "out"

    stub_result = voice_pack_analyze.AnalyzeResult(
        chunks=[object(), object(), object()],
        speakers=[object(), object()],
        out_dir=out,
    )

    def stub_analyze(*args: Any, **kwargs: Any):  # noqa: ARG001
        out.mkdir(parents=True, exist_ok=True)
        return stub_result

    monkeypatch.setattr(voice_pack_analyze, "analyze", stub_analyze)

    rc = voice_pack_analyze.main(
        ["--input", str(fake_audio), "--out", str(out)]
    )

    assert rc == 0
    captured = capfd.readouterr()
    assert "Analysis complete" in captured.out
    assert "3 chunks" in captured.out
    assert "2 speakers" in captured.out


def test_main_returns_one_on_failure(
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
    fake_audio: Path,
    tmp_path: Path,
) -> None:
    out = tmp_path / "out"

    def boom(*args: Any, **kwargs: Any):  # noqa: ARG001
        raise RuntimeError("diarization exploded")

    monkeypatch.setattr(voice_pack_analyze, "analyze", boom)

    rc = voice_pack_analyze.main(
        ["--input", str(fake_audio), "--out", str(out)]
    )

    assert rc == 1
    captured = capfd.readouterr()
    assert "diarization exploded" in captured.err
    assert "failed" in captured.err.lower()


def test_analyze_filters_apply(fake_audio: Path, tmp_path: Path) -> None:
    """A filter that drops everything should yield empty artefacts."""
    out = tmp_path / "out"
    transcribe, diarize = _make_fakes()

    result = voice_pack_analyze.analyze(
        fake_audio,
        out,
        transcribe_fn=transcribe,
        diarize_fn=diarize,
        # Unreachable confidence — every chunk gets dropped.
        min_confidence=2.0,
    )

    assert result.chunks == []
    assert result.speakers == []

    jsonl_text = (out / "transcripts.jsonl").read_text(encoding="utf-8")
    assert jsonl_text == ""

    yaml_data = yaml.safe_load((out / "speakers.yaml").read_text(encoding="utf-8"))
    # safe_dump of [] writes "[]\n" which safe_load parses back to [].
    assert yaml_data == [] or yaml_data is None


# ---------------------------------------------------------------------------
# Speaker count hints — pinning pyannote for solo or ensemble audiobooks
# ---------------------------------------------------------------------------


def test_analyze_forwards_num_speakers_to_diarize(
    fake_audio: Path, tmp_path: Path
) -> None:
    """num_speakers=N must reach the diarizer verbatim."""
    captured_kwargs: dict[str, Any] = {}
    transcribe, _ = _make_fakes()

    def capturing_diarize(audio_path, **kwargs):  # noqa: ARG001
        captured_kwargs.update(kwargs)
        return _fake_turns()

    voice_pack_analyze.analyze(
        fake_audio,
        tmp_path / "out",
        transcribe_fn=transcribe,
        diarize_fn=capturing_diarize,
        num_speakers=6,
    )

    assert captured_kwargs.get("num_speakers") == 6
    # When num_speakers is set, min/max should NOT be forwarded.
    assert "min_speakers" not in captured_kwargs
    assert "max_speakers" not in captured_kwargs


def test_analyze_forwards_min_max_when_num_unset(
    fake_audio: Path, tmp_path: Path
) -> None:
    captured_kwargs: dict[str, Any] = {}
    transcribe, _ = _make_fakes()

    def capturing_diarize(audio_path, **kwargs):  # noqa: ARG001
        captured_kwargs.update(kwargs)
        return _fake_turns()

    voice_pack_analyze.analyze(
        fake_audio,
        tmp_path / "out",
        transcribe_fn=transcribe,
        diarize_fn=capturing_diarize,
        min_speakers=2,
        max_speakers=4,
    )

    assert captured_kwargs.get("min_speakers") == 2
    assert captured_kwargs.get("max_speakers") == 4
    assert "num_speakers" not in captured_kwargs


def test_analyze_num_overrides_min_max(fake_audio: Path, tmp_path: Path) -> None:
    """When num_speakers is set, min/max are intentionally dropped so the
    operator-supplied exact count wins."""
    captured_kwargs: dict[str, Any] = {}
    transcribe, _ = _make_fakes()

    def capturing_diarize(audio_path, **kwargs):  # noqa: ARG001
        captured_kwargs.update(kwargs)
        return _fake_turns()

    voice_pack_analyze.analyze(
        fake_audio,
        tmp_path / "out",
        transcribe_fn=transcribe,
        diarize_fn=capturing_diarize,
        num_speakers=1,
        min_speakers=2,
        max_speakers=4,
    )

    assert captured_kwargs.get("num_speakers") == 1
    assert "min_speakers" not in captured_kwargs
    assert "max_speakers" not in captured_kwargs


def test_analyze_no_hints_by_default(fake_audio: Path, tmp_path: Path) -> None:
    """No count hints → diarize is called with just hf_token."""
    captured_kwargs: dict[str, Any] = {}
    transcribe, _ = _make_fakes()

    def capturing_diarize(audio_path, **kwargs):  # noqa: ARG001
        captured_kwargs.update(kwargs)
        return _fake_turns()

    voice_pack_analyze.analyze(
        fake_audio,
        tmp_path / "out",
        transcribe_fn=transcribe,
        diarize_fn=capturing_diarize,
    )

    assert "num_speakers" not in captured_kwargs
    assert "min_speakers" not in captured_kwargs
    assert "max_speakers" not in captured_kwargs


# --- Diarizer selection ---------------------------------------------------


def test_select_diarize_fn_pyannote_returns_pyannote_impl() -> None:
    fn = voice_pack_analyze._select_diarize_fn("pyannote")
    assert fn.__module__ == "src.voice_pack.diarize"
    assert fn.__name__ == "diarize"


def test_select_diarize_fn_ecapa_returns_ecapa_impl() -> None:
    fn = voice_pack_analyze._select_diarize_fn("ecapa")
    assert fn.__module__ == "src.voice_pack.diarize_ecapa"
    assert fn.__name__ == "diarize_ecapa"


def test_select_diarize_fn_unknown_raises() -> None:
    with pytest.raises(ValueError, match="unknown diarizer"):
        voice_pack_analyze._select_diarize_fn("bogus")


def test_analyze_report_uses_pyannote_model_id_by_default(
    fake_audio: Path, tmp_path: Path
) -> None:
    out = tmp_path / "out"
    transcribe, diarize = _make_fakes()
    voice_pack_analyze.analyze(
        fake_audio, out, transcribe_fn=transcribe, diarize_fn=diarize
    )
    report = (out / "report.md").read_text(encoding="utf-8")
    assert "pyannote/speaker-diarization-3.1" in report


def test_analyze_report_uses_ecapa_model_id_when_selected(
    fake_audio: Path, tmp_path: Path
) -> None:
    out = tmp_path / "out"
    transcribe, diarize = _make_fakes()
    voice_pack_analyze.analyze(
        fake_audio,
        out,
        transcribe_fn=transcribe,
        diarize_fn=diarize,
        diarizer="ecapa",
    )
    report = (out / "report.md").read_text(encoding="utf-8")
    assert "speechbrain/spkrec-ecapa-voxceleb" in report
    assert "pyannote/speaker-diarization-3.1" not in report


def test_analyze_rejects_unknown_diarizer(
    fake_audio: Path, tmp_path: Path
) -> None:
    transcribe, diarize = _make_fakes()
    with pytest.raises(ValueError, match="unknown diarizer"):
        voice_pack_analyze.analyze(
            fake_audio,
            tmp_path / "out",
            transcribe_fn=transcribe,
            diarize_fn=diarize,
            diarizer="bogus",
        )


# ---------------------------------------------------------------------------
# Diarization sanity warnings (docs/FINDINGS.md F-005)
# ---------------------------------------------------------------------------


def test_ecapa_without_a_count_warns() -> None:
    warnings = voice_pack_analyze.diarization_warnings(
        diarizer="ecapa", num_speakers=None, chunk_count=40, speaker_count=2)
    assert warnings == [voice_pack_analyze.ECAPA_NO_COUNT_WARNING]


def test_ecapa_with_a_count_and_pyannote_do_not_warn() -> None:
    for diarizer, num in (("ecapa", 2), ("pyannote", None)):
        assert voice_pack_analyze.diarization_warnings(
            diarizer=diarizer, num_speakers=num, chunk_count=40,
            speaker_count=2) == []


def test_nearly_one_speaker_per_chunk_warns() -> None:
    warnings = voice_pack_analyze.diarization_warnings(
        diarizer="pyannote", num_speakers=None, chunk_count=10, speaker_count=9)
    assert len(warnings) == 1
    assert "9 speakers for 10 chunks" in warnings[0]


def test_two_chunks_per_speaker_is_not_degenerate() -> None:
    assert voice_pack_analyze.diarization_warnings(
        diarizer="pyannote", num_speakers=None, chunk_count=10,
        speaker_count=5) == []


def test_tiny_inputs_and_single_speaker_do_not_warn() -> None:
    for chunks, speakers in ((3, 3), (1, 1), (10, 1)):
        assert voice_pack_analyze.diarization_warnings(
            diarizer="pyannote", num_speakers=None, chunk_count=chunks,
            speaker_count=speakers) == []


def test_analyze_writes_warnings_into_report_and_stderr(
    fake_audio: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "out"
    transcribe, diarize = _make_fakes()
    result = voice_pack_analyze.analyze(
        fake_audio, out, transcribe_fn=transcribe, diarize_fn=diarize,
        diarizer="ecapa",
    )
    assert result.warnings == [voice_pack_analyze.ECAPA_NO_COUNT_WARNING]
    report = (out / "report.md").read_text(encoding="utf-8")
    assert "## Warnings" in report
    assert "--num-speakers" in report
    assert "warning:" in capsys.readouterr().err


def test_analyze_report_has_no_warnings_section_when_clean(
    fake_audio: Path, tmp_path: Path
) -> None:
    out = tmp_path / "out"
    transcribe, diarize = _make_fakes()
    result = voice_pack_analyze.analyze(
        fake_audio, out, transcribe_fn=transcribe, diarize_fn=diarize,
        diarizer="ecapa", num_speakers=2,
    )
    assert result.warnings == []
    assert "## Warnings" not in (out / "report.md").read_text(encoding="utf-8")
