"""Tests for scripts/voice_pack_train.py.

These tests must not require torch, peft, Chatterbox, or a GPU. They
exercise the config dataclass, tier policy, manifest loader, run-directory
preparation, and CLI dry-run / error paths. The actual training loop is a
seam (:func:`_run_training`) that raises :class:`NotImplementedError` and
is covered only at that boundary.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

# scripts/ isn't a Python package, so load voice_pack_train.py by path.
_spec = importlib.util.spec_from_file_location(
    "voice_pack_train",
    Path(__file__).resolve().parents[1] / "scripts" / "voice_pack_train.py",
)
voice_pack_train = importlib.util.module_from_spec(_spec)
sys.modules["voice_pack_train"] = voice_pack_train
assert _spec.loader is not None
_spec.loader.exec_module(voice_pack_train)

# Also make src/ importable so we can build manifests in tests.
_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from src.voice_pack.types import DatasetClip, DatasetManifest  # noqa: E402


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _write_manifest(
    tmp_path: Path,
    *,
    total_seconds: float,
    speaker: str = "SPEAKER_00",
    n_clips: int = 2,
) -> Path:
    """Serialise a minimal DatasetManifest to tmp_path/manifest.json."""
    clips = [
        DatasetClip(
            path=f"clip_{i:03d}.wav",
            text=f"Example sentence number {i}.",
            emotion="neutral",
            speaker=speaker,
            duration=total_seconds / max(1, n_clips),
        )
        for i in range(n_clips)
    ]
    manifest = DatasetManifest(
        speaker=speaker,
        root_dir=tmp_path,
        clips=clips,
        total_seconds=total_seconds,
        emotion_counts={"neutral": n_clips},
        sample_rate_hz=24000,
    )
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(
        json.dumps(manifest.to_dict(), indent=2), encoding="utf-8"
    )
    return manifest_path


def _make_config(
    manifest_path: Path, out_dir: Path
) -> "voice_pack_train.TrainConfig":
    return voice_pack_train.TrainConfig(
        manifest_path=manifest_path, out_dir=out_dir
    )


# ---------------------------------------------------------------------------
# TrainConfig
# ---------------------------------------------------------------------------


def test_train_config_defaults_roundtrip(tmp_path: Path) -> None:
    config = voice_pack_train.TrainConfig(
        manifest_path=tmp_path / "manifest.json",
        out_dir=tmp_path / "out",
    )
    data = config.to_dict()

    expected_keys = {
        "manifest_path",
        "out_dir",
        "base_model",
        "lora_rank",
        "lora_alpha",
        "lora_dropout",
        "learning_rate",
        "batch_size",
        "grad_accum_steps",
        "epochs",
        "max_steps",
        "warmup_ratio",
        "weight_decay",
        "mixed_precision",
        "early_stopping_patience",
        "seed",
        "save_every_n_steps",
        "eval_every_n_steps",
        "reduced_mode",
    }
    assert expected_keys.issubset(data.keys())

    # Paths must stringify, and the dict must round-trip through json.
    assert isinstance(data["manifest_path"], str)
    assert isinstance(data["out_dir"], str)
    serialised = json.dumps(data)
    reparsed = json.loads(serialised)
    assert reparsed["base_model"] == "chatterbox-multilingual"
    assert reparsed["lora_rank"] == 16
    assert reparsed["mixed_precision"] == "fp16"


# ---------------------------------------------------------------------------
# apply_tier_policy
# ---------------------------------------------------------------------------


def test_apply_tier_policy_full(tmp_path: Path) -> None:
    config = _make_config(tmp_path / "m.json", tmp_path / "out")
    updated = voice_pack_train.apply_tier_policy(config, 40 * 60)
    # Default 16 bumps to 32 at full tier.
    assert updated.lora_rank in (16, 32)
    assert updated.lora_rank >= 16
    assert updated.reduced_mode is False


def test_apply_tier_policy_reduced(tmp_path: Path) -> None:
    config = _make_config(tmp_path / "m.json", tmp_path / "out")
    updated = voice_pack_train.apply_tier_policy(config, 15 * 60)
    assert updated.lora_rank == 8
    assert updated.lora_alpha == 16
    assert updated.epochs == 2
    assert updated.lora_dropout == pytest.approx(0.1)
    assert updated.early_stopping_patience == 2
    assert updated.reduced_mode is True


def test_apply_tier_policy_few_shot_raises(tmp_path: Path) -> None:
    config = _make_config(tmp_path / "m.json", tmp_path / "out")
    with pytest.raises(ValueError) as excinfo:
        voice_pack_train.apply_tier_policy(config, 5 * 60)
    msg = str(excinfo.value)
    assert "few_shot" in msg
    assert "few-shot" in msg


def test_apply_tier_policy_skip_raises(tmp_path: Path) -> None:
    config = _make_config(tmp_path / "m.json", tmp_path / "out")
    with pytest.raises(ValueError):
        voice_pack_train.apply_tier_policy(config, 30.0)


# ---------------------------------------------------------------------------
# load_manifest
# ---------------------------------------------------------------------------


def test_load_manifest_roundtrip(tmp_path: Path) -> None:
    manifest_path = _write_manifest(
        tmp_path, total_seconds=42 * 60, speaker="SPEAKER_42", n_clips=2
    )
    loaded = voice_pack_train.load_manifest(manifest_path)

    assert loaded.speaker == "SPEAKER_42"
    assert loaded.total_seconds == pytest.approx(42 * 60)
    assert len(loaded.clips) == 2
    first = loaded.clips[0]
    assert isinstance(first, DatasetClip)
    assert first.path == "clip_000.wav"
    assert first.emotion == "neutral"


# ---------------------------------------------------------------------------
# prepare_training_run
# ---------------------------------------------------------------------------


def test_prepare_training_run_writes_files(tmp_path: Path) -> None:
    manifest_path = _write_manifest(tmp_path, total_seconds=40 * 60)
    out_dir = tmp_path / "run_out"
    config = _make_config(manifest_path, out_dir)

    returned = voice_pack_train.prepare_training_run(config)

    assert returned == out_dir
    config_json = out_dir / "config.json"
    manifest_snap = out_dir / "manifest_snapshot.json"
    run_cmd = out_dir / "run_command.txt"
    for path in (config_json, manifest_snap, run_cmd):
        assert path.exists(), f"expected {path} to be written"

    # Config and manifest snapshot must parse as JSON.
    json.loads(config_json.read_text(encoding="utf-8"))
    snap = json.loads(manifest_snap.read_text(encoding="utf-8"))
    assert snap["speaker"] == "SPEAKER_00"

    # run_command.txt should be a reproducible argv command.
    cmd_text = run_cmd.read_text(encoding="utf-8")
    assert "voice_pack_train.py" in cmd_text
    assert "--manifest" in cmd_text
    assert "--out" in cmd_text


def test_prepare_training_run_creates_out_dir(tmp_path: Path) -> None:
    manifest_path = _write_manifest(tmp_path, total_seconds=40 * 60)
    out_dir = tmp_path / "does_not_exist_yet" / "run"
    assert not out_dir.exists()

    config = _make_config(manifest_path, out_dir)
    voice_pack_train.prepare_training_run(config)

    assert out_dir.exists()
    assert out_dir.is_dir()


# ---------------------------------------------------------------------------
# _run_training seam
# ---------------------------------------------------------------------------


def test_run_training_raises_not_implemented(tmp_path: Path) -> None:
    """On test/CI hosts without torch+peft+chatterbox (or without CUDA),
    :func:`_run_training` must raise NotImplementedError with a clear
    message rather than crash-importing GPU-only packages. This is the
    contract the CI relies on.
    """
    manifest_path = _write_manifest(tmp_path, total_seconds=40 * 60)
    manifest = voice_pack_train.load_manifest(manifest_path)
    config = _make_config(manifest_path, tmp_path / "out")

    with pytest.raises(NotImplementedError) as excinfo:
        voice_pack_train._run_training(config, manifest)
    msg = str(excinfo.value)
    # The guard message mentions either the missing dependency or the
    # missing CUDA device, and always points back at the staged run dir.
    assert "GPU" in msg or "CUDA" in msg or "torch" in msg.lower()
    assert str(config.out_dir) in msg


def test_run_training_impl_is_module_level(tmp_path: Path) -> None:
    """Smoke test that the implementation helper exists and is a callable
    distinct from the guarded entry point. Actual execution is only
    exercised on GPU hosts.
    """
    assert hasattr(voice_pack_train, "_run_training_impl")
    assert callable(voice_pack_train._run_training_impl)
    assert voice_pack_train._run_training is not voice_pack_train._run_training_impl


# ---------------------------------------------------------------------------
# main() CLI
# ---------------------------------------------------------------------------


def test_main_dry_run_returns_zero(tmp_path: Path, capfd: pytest.CaptureFixture[str]) -> None:
    manifest_path = _write_manifest(tmp_path, total_seconds=40 * 60)
    out_dir = tmp_path / "run"

    rc = voice_pack_train.main(
        [
            "--manifest",
            str(manifest_path),
            "--out",
            str(out_dir),
            "--dry-run",
        ]
    )
    assert rc == 0
    captured = capfd.readouterr()
    assert "Dry run complete" in captured.out
    assert out_dir.exists()


def test_main_without_dry_run_returns_one_and_reports_not_implemented(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    manifest_path = _write_manifest(tmp_path, total_seconds=40 * 60)
    out_dir = tmp_path / "run"

    rc = voice_pack_train.main(
        ["--manifest", str(manifest_path), "--out", str(out_dir)]
    )
    assert rc == 1
    captured = capfd.readouterr()
    stderr_lower = captured.err.lower()
    assert "gpu" in stderr_lower or "not implemented" in stderr_lower


def test_main_missing_manifest_returns_one(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    missing = tmp_path / "nope.json"
    rc = voice_pack_train.main(
        [
            "--manifest",
            str(missing),
            "--out",
            str(tmp_path / "run"),
            "--dry-run",
        ]
    )
    assert rc == 1
    captured = capfd.readouterr()
    assert "manifest" in captured.err.lower()
    assert "not found" in captured.err.lower() or "nope.json" in captured.err


def test_main_few_shot_tier_returns_one_with_reason(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    manifest_path = _write_manifest(tmp_path, total_seconds=2 * 60)
    rc = voice_pack_train.main(
        [
            "--manifest",
            str(manifest_path),
            "--out",
            str(tmp_path / "run"),
            "--dry-run",
        ]
    )
    assert rc == 1
    captured = capfd.readouterr()
    err_lower = captured.err.lower()
    assert "few_shot" in err_lower or "few-shot" in err_lower
    assert "tier" in err_lower or "does not support" in err_lower


# ---------------------------------------------------------------------------
# --language flag
# ---------------------------------------------------------------------------


def test_language_flag_default_is_fi(tmp_path: Path) -> None:
    """The parser default for --language must be 'fi'."""
    parser = voice_pack_train._build_parser()
    args = parser.parse_args(
        ["--manifest", str(tmp_path / "m.json"), "--out", str(tmp_path / "out")]
    )
    assert args.language == "fi"


def test_language_flag_accepts_fi(tmp_path: Path) -> None:
    parser = voice_pack_train._build_parser()
    args = parser.parse_args(
        [
            "--manifest", str(tmp_path / "m.json"),
            "--out", str(tmp_path / "out"),
            "--language", "fi",
        ]
    )
    assert args.language == "fi"


def test_language_flag_accepts_en(tmp_path: Path) -> None:
    parser = voice_pack_train._build_parser()
    args = parser.parse_args(
        [
            "--manifest", str(tmp_path / "m.json"),
            "--out", str(tmp_path / "out"),
            "--language", "en",
        ]
    )
    assert args.language == "en"


def test_language_flag_rejects_unknown(tmp_path: Path) -> None:
    """An unrecognised language value must exit with code 2 (argparse error)."""
    parser = voice_pack_train._build_parser()
    with pytest.raises(SystemExit) as exc_info:
        parser.parse_args(
            [
                "--manifest", str(tmp_path / "m.json"),
                "--out", str(tmp_path / "out"),
                "--language", "de",
            ]
        )
    assert exc_info.value.code == 2


def test_train_config_language_stored(tmp_path: Path) -> None:
    """TrainConfig stores the language and includes it in to_dict()."""
    config = voice_pack_train.TrainConfig(
        manifest_path=tmp_path / "m.json",
        out_dir=tmp_path / "out",
        language="fi",
    )
    assert config.language == "fi"
    data = config.to_dict()
    assert data["language"] == "fi"


def test_main_language_en_dry_run(tmp_path: Path, capfd: pytest.CaptureFixture[str]) -> None:
    """--language en is accepted and produces a zero exit on dry-run."""
    manifest_path = _write_manifest(tmp_path, total_seconds=40 * 60)
    rc = voice_pack_train.main(
        [
            "--manifest", str(manifest_path),
            "--out", str(tmp_path / "run"),
            "--language", "en",
            "--dry-run",
        ]
    )
    assert rc == 0


# ---------------------------------------------------------------------------
# Finnish base weights: training must start from the same T3 the runner uses
# ---------------------------------------------------------------------------


def test_finnish_checkpoint_constants_match_runner():
    """The trainer and the synthesis runner must name the same checkpoint.

    Synthesis swaps the Finnish T3 in and then applies the adapter, so an
    adapter trained on any other weights lands on weights it never saw.
    """
    import re

    runner = (
        Path(__file__).resolve().parents[1]
        / "scripts"
        / "generate_chatterbox_audiobook.py"
    ).read_text(encoding="utf-8")
    for name in ("FINNISH_REPO", "FINNISH_T3_FILE", "FINNISH_REVISION"):
        m = re.search(rf'^{name} = "([^"]+)"', runner, re.M)
        assert m, f"{name} not found in the runner"
        assert getattr(voice_pack_train, name) == m.group(1), name


def test_load_finnish_t3_strips_prefix_and_loads_non_strict():
    calls = {}

    class _T3:
        def load_state_dict(self, sd, strict):
            calls["sd"] = sd
            calls["strict"] = strict
            return ["a"], ["b"]

    class _Engine:
        t3 = _T3()

    def _download(repo, filename, revision):
        calls["download"] = (repo, filename, revision)
        return "ckpt.safetensors"

    def _load_file(path):
        assert path == "ckpt.safetensors"
        return {"t3.tfmr.w": 1, "speech_head.w": 2}

    counts = voice_pack_train.load_finnish_t3(
        _Engine(), download=_download, load_file=_load_file
    )

    assert counts == (1, 1)
    assert calls["strict"] is False
    assert calls["sd"] == {"tfmr.w": 1, "speech_head.w": 2}
    assert calls["download"] == (
        voice_pack_train.FINNISH_REPO,
        voice_pack_train.FINNISH_T3_FILE,
        voice_pack_train.FINNISH_REVISION,
    )


def test_reconstructed_command_keeps_language(tmp_path):
    """--language now picks the base weights, so a rerun must not lose it."""
    config = voice_pack_train.TrainConfig(
        manifest_path=tmp_path / "m.json", out_dir=tmp_path / "out", language="en"
    )
    cmd = voice_pack_train._reconstruct_run_command(config)
    assert "--language en" in cmd


def test_load_finnish_t3_raises_when_no_key_matches():
    class _T3:
        def load_state_dict(self, sd, strict):
            return [], list(sd)

    class _Engine:
        t3 = _T3()

    with pytest.raises(RuntimeError, match="loaded no weights"):
        voice_pack_train.load_finnish_t3(
            _Engine(),
            download=lambda *a, **k: "x",
            load_file=lambda p: {"renamed.w": 1, "renamed.b": 2},
        )


def test_config_records_the_base_weights(tmp_path):
    """Adapters from before and after the Finnish-base fix must be
    distinguishable from their run config alone (FINDINGS F-002)."""
    fi = voice_pack_train.TrainConfig(
        manifest_path=tmp_path / "m.json", out_dir=tmp_path / "o", language="fi"
    ).to_dict()
    en = voice_pack_train.TrainConfig(
        manifest_path=tmp_path / "m.json", out_dir=tmp_path / "o", language="en"
    ).to_dict()
    assert fi["base_weights"] == (
        f"{voice_pack_train.FINNISH_REPO}/{voice_pack_train.FINNISH_T3_FILE}"
        f"@{voice_pack_train.FINNISH_REVISION}"
    )
    assert en["base_weights"] == "multilingual"


# ---------------------------------------------------------------------------
# what is learned, and from which files
# ---------------------------------------------------------------------------


def test_scores_are_paired_with_the_token_after() -> None:
    np = pytest.importorskip("numpy")
    tokens = np.array([[7, 3, 5, 2]])
    # A model that is always right: position p names token p + 1.
    logits = np.zeros((1, 4, 10))
    for p, token in enumerate([3, 5, 2, 0]):
        logits[0, p, token] = 1.0
    scores, wanted = voice_pack_train.next_token_pairs(logits, tokens)
    assert scores.argmax(-1).tolist() == wanted.tolist() == [[3, 5, 2]]


def test_a_moved_dataset_uses_its_own_clips(tmp_path: Path) -> None:
    (tmp_path / "first").mkdir()
    _write_manifest(tmp_path / "first", total_seconds=600)
    moved = (tmp_path / "first").rename(tmp_path / "moved")
    manifest = voice_pack_train.load_manifest(moved / "manifest.json")
    assert manifest.root_dir == moved


def _effective(tmp_path: Path, minutes: float, *options: str) -> dict:
    manifest = _write_manifest(tmp_path, total_seconds=minutes * 60)
    out = tmp_path / "run"
    assert voice_pack_train.main([
        "--manifest", str(manifest), "--out", str(out), "--dry-run", *options]) == 0
    return json.loads((out / "config.json").read_text(encoding="utf-8"))


def test_typed_options_win_over_the_tier(tmp_path: Path) -> None:
    config = _effective(tmp_path, 22, "--lora-rank", "32", "--epochs", "15")
    assert (config["lora_rank"], config["epochs"]) == (32, 15)
    assert (config["lora_alpha"], config["lora_dropout"]) == (16, 0.1)
    assert config["reduced_mode"] is True


def test_defaults_follow_the_amount_of_audio(tmp_path: Path) -> None:
    assert _effective(tmp_path, 22)["lora_rank"] == 8
    config = _effective(tmp_path, 40)
    assert (config["lora_rank"], config["lora_alpha"], config["epochs"]) == (32, 32, 3)
    assert _effective(tmp_path, 40, "--lora-rank", "16")["lora_rank"] == 16


def test_the_recorded_command_can_be_pasted(tmp_path: Path) -> None:
    folder = tmp_path / "my data"
    folder.mkdir()
    _effective(folder, 40)
    command = (folder / "run" / "run_command.txt").read_text(encoding="utf-8")
    assert f'--out "{folder / "run"}"' in command


def test_another_base_model_is_refused(tmp_path: Path) -> None:
    """Training never used it, and the record named it all the same."""
    with pytest.raises(SystemExit):
        _effective(tmp_path, 40, "--base-model", "my-own-checkpoint")
    _effective(tmp_path, 40, "--base-model", "chatterbox-multilingual",
               "--save-every-n-steps", "500")


def test_a_later_dry_run_does_not_change_what_the_adapter_is(tmp_path: Path) -> None:
    from scripts import voice_pack_package

    class Model:
        def save_pretrained(self, folder):
            Path(folder).mkdir(parents=True, exist_ok=True)
            (Path(folder) / "adapter_model.safetensors").write_bytes(b"x")

    run = tmp_path / "run"
    manifest = _write_manifest(tmp_path, total_seconds=2400)
    config = voice_pack_train.TrainConfig(
        manifest_path=manifest, out_dir=run, language="en")
    voice_pack_train._save_adapter(Model(), run / "adapter", config)
    assert _effective(tmp_path, 40)["language"] == "fi"
    for adapter in (run / "adapter", run / "adapter" / "adapter_model.safetensors"):
        assert voice_pack_package._from_training_run(adapter, "language") == "en"
        assert voice_pack_package.base_model_from_training_run(adapter) == (
            "chatterbox-multilingual")
