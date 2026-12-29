"""Unit tests for scripts/generate_chatterbox_audiobook.py helpers.

These tests cover the state-reset, observability, and chunk-stats
helpers that were added to fight long-run drift (the "sentence endings
get swallowed after 4+ hours" bug). No torch, no CUDA, no chatterbox —
everything is mocked.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

# Make scripts/ importable as a sibling of src/.
REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import generate_chatterbox_audiobook as gca  # type: ignore  # noqa: E402


# ---------------------------------------------------------------------------
# Helpers for building a mock Chatterbox engine
# ---------------------------------------------------------------------------


def _make_mock_engine(
    n_layers: int = 30,
    with_hooks_on_layer_idxs: tuple[int, ...] = (),
) -> SimpleNamespace:
    """Build a minimal mock engine that mimics the attributes the real
    ChatterboxMultilingualTTS exposes and that _clear_chatterbox_state
    touches.
    """
    layers = []
    for i in range(n_layers):
        self_attn = SimpleNamespace()
        # Real torch modules expose _forward_hooks as an OrderedDict. For
        # our purposes a plain dict with a .clear() method is enough.
        hooks: dict = {}
        if i in with_hooks_on_layer_idxs:
            hooks[f"handle_{i}"] = object()
        self_attn._forward_hooks = hooks
        layers.append(SimpleNamespace(self_attn=self_attn))

    config = SimpleNamespace(
        output_attentions=True,         # mutated state that needs reset
        _attn_implementation="eager",   # mutated state that needs reset
    )
    tfmr = SimpleNamespace(layers=layers, config=config)
    t3 = SimpleNamespace(
        tfmr=tfmr,
        compiled=True,
        patched_model=SimpleNamespace(alignment_stream_analyzer="stale-ref"),
    )
    return SimpleNamespace(t3=t3, sr=24000)


# ---------------------------------------------------------------------------
# _clear_chatterbox_state
# ---------------------------------------------------------------------------


class TestClearChatterboxState:
    """The single most important function in the long-run loop. Every
    assertion here corresponds to a class of state leak that would
    otherwise accumulate across thousands of chunks."""

    def test_clears_forward_hooks_on_every_layer(self) -> None:
        engine = _make_mock_engine(
            n_layers=5,
            with_hooks_on_layer_idxs=(1, 2, 4),
        )
        gca._clear_chatterbox_state(engine)
        for layer in engine.t3.tfmr.layers:
            assert layer.self_attn._forward_hooks == {}

    def test_forces_compiled_false(self) -> None:
        engine = _make_mock_engine()
        assert engine.t3.compiled is True
        gca._clear_chatterbox_state(engine)
        assert engine.t3.compiled is False

    def test_drops_patched_model_reference(self) -> None:
        """If the previous patched_model stays referenced, its
        AlignmentStreamAnalyzer (and any CUDA tensors in its closure) is
        kept alive until the next generate() overwrites the field —
        which is too late in a long run."""
        engine = _make_mock_engine()
        assert engine.t3.patched_model is not None
        gca._clear_chatterbox_state(engine)
        assert engine.t3.patched_model is None

    def test_restores_config_to_canonical_defaults(self) -> None:
        """The analyzer flips these fields during construction and the
        upstream code re-saves the already-mutated values as 'originals'.
        We force them back to known-good values every call."""
        engine = _make_mock_engine()
        # Mutated state that the analyzer would leave behind.
        assert engine.t3.tfmr.config.output_attentions is True
        assert engine.t3.tfmr.config._attn_implementation == "eager"

        gca._clear_chatterbox_state(engine)

        assert engine.t3.tfmr.config.output_attentions is False
        assert engine.t3.tfmr.config._attn_implementation == "sdpa"

    def test_calls_gc_collect(self) -> None:
        """gc.collect() is what actually reclaims the just-dropped
        analyzer's closure — without it the CUDA tensors can linger."""
        engine = _make_mock_engine()
        with patch.object(gca, "gc", create=True):
            # gc is imported locally inside _clear_chatterbox_state, so
            # patch the import target instead.
            pass
        # Simpler: monkeypatch sys.modules' gc.
        import gc as real_gc
        with patch.object(real_gc, "collect") as mock_collect:
            gca._clear_chatterbox_state(engine)
        mock_collect.assert_called_once()

    def test_calls_torch_cuda_empty_cache_when_cuda_available(self) -> None:
        """empty_cache() releases the CUDA allocator's idle cached
        blocks. Without it the reserved-memory figure creeps upward
        over thousands of chunks."""
        engine = _make_mock_engine()
        fake_torch = MagicMock()
        fake_torch.cuda.is_available.return_value = True
        with patch.dict(sys.modules, {"torch": fake_torch}):
            gca._clear_chatterbox_state(engine)
        fake_torch.cuda.empty_cache.assert_called_once()

    def test_no_crash_when_cuda_unavailable(self) -> None:
        engine = _make_mock_engine()
        fake_torch = MagicMock()
        fake_torch.cuda.is_available.return_value = False
        with patch.dict(sys.modules, {"torch": fake_torch}):
            gca._clear_chatterbox_state(engine)
        fake_torch.cuda.empty_cache.assert_not_called()

    def test_no_crash_when_torch_not_importable(self) -> None:
        """The CPU-on-Mac dev path doesn't always have torch; we must
        fall through gracefully rather than break the synth loop."""
        engine = _make_mock_engine()

        original_torch = sys.modules.pop("torch", None)

        class _FakeFinder:
            """Make `import torch` raise ImportError for this test."""

            def find_spec(self, name, path=None, target=None):
                if name == "torch":
                    raise ImportError("torch not installed (test shim)")
                return None

        sys.meta_path.insert(0, _FakeFinder())
        try:
            # Must not raise.
            gca._clear_chatterbox_state(engine)
        finally:
            sys.meta_path.pop(0)
            if original_torch is not None:
                sys.modules["torch"] = original_torch

    def test_no_crash_when_engine_shape_is_unexpected(self) -> None:
        """A stripped-down engine (e.g. a future Chatterbox version that
        removes .t3) must not break the synth loop. We swallow
        AttributeError defensively."""
        gca._clear_chatterbox_state(SimpleNamespace())
        gca._clear_chatterbox_state(SimpleNamespace(t3=SimpleNamespace()))

    def test_is_idempotent(self) -> None:
        engine = _make_mock_engine()
        gca._clear_chatterbox_state(engine)
        # A second call with already-cleaned state must not blow up.
        gca._clear_chatterbox_state(engine)
        assert engine.t3.compiled is False
        assert engine.t3.patched_model is None

    def test_repeated_calls_do_not_accumulate_hooks(self) -> None:
        """The bug this function fights: hooks accumulating across calls.
        We simulate 100 'generate' cycles and check hooks stay at zero
        between calls."""
        engine = _make_mock_engine(n_layers=5)

        def simulate_generate_registers_hooks():
            # Each "generate" would register 3 new hooks on 3 layers.
            engine.t3.tfmr.layers[0].self_attn._forward_hooks["h"] = object()
            engine.t3.tfmr.layers[2].self_attn._forward_hooks["h"] = object()
            engine.t3.tfmr.layers[4].self_attn._forward_hooks["h"] = object()

        for _ in range(100):
            simulate_generate_registers_hooks()
            gca._clear_chatterbox_state(engine)
            assert gca._chatterbox_hook_count(engine) == 0


# ---------------------------------------------------------------------------
# _chatterbox_hook_count
# ---------------------------------------------------------------------------


class TestHookCount:
    def test_sums_hooks_across_all_layers(self) -> None:
        engine = _make_mock_engine(
            n_layers=4,
            with_hooks_on_layer_idxs=(0, 2, 3),
        )
        assert gca._chatterbox_hook_count(engine) == 3

    def test_returns_zero_when_no_hooks(self) -> None:
        engine = _make_mock_engine(n_layers=30)
        assert gca._chatterbox_hook_count(engine) == 0

    def test_returns_sentinel_when_engine_shape_is_unexpected(self) -> None:
        assert gca._chatterbox_hook_count(SimpleNamespace()) == -1


# ---------------------------------------------------------------------------
# _gpu_mem_stats_mb
# ---------------------------------------------------------------------------


class TestGpuMemStats:
    def test_returns_empty_dict_when_torch_missing(self) -> None:
        original_torch = sys.modules.pop("torch", None)

        class _FakeFinder:
            def find_spec(self, name, path=None, target=None):
                if name == "torch":
                    raise ImportError("no torch in test")
                return None

        sys.meta_path.insert(0, _FakeFinder())
        try:
            assert gca._gpu_mem_stats_mb() == {}
        finally:
            sys.meta_path.pop(0)
            if original_torch is not None:
                sys.modules["torch"] = original_torch

    def test_returns_empty_dict_when_cuda_unavailable(self) -> None:
        fake_torch = MagicMock()
        fake_torch.cuda.is_available.return_value = False
        with patch.dict(sys.modules, {"torch": fake_torch}):
            assert gca._gpu_mem_stats_mb() == {}

    def test_converts_bytes_to_mib(self) -> None:
        fake_torch = MagicMock()
        fake_torch.cuda.is_available.return_value = True
        fake_torch.cuda.memory_allocated.return_value = 2 * 1024 * 1024   # 2 MiB
        fake_torch.cuda.memory_reserved.return_value = 10 * 1024 * 1024   # 10 MiB
        with patch.dict(sys.modules, {"torch": fake_torch}):
            stats = gca._gpu_mem_stats_mb()
        assert stats == {"allocated_mb": 2.0, "reserved_mb": 10.0}


# ---------------------------------------------------------------------------
# _append_chunk_stats
# ---------------------------------------------------------------------------


class TestAppendChunkStats:
    def test_writes_one_json_line_per_record(self, tmp_path: Path) -> None:
        stats_path = tmp_path / ".chunk_stats.jsonl"
        gca._append_chunk_stats(stats_path, {"chunk": 1, "audio_s": 12.5})
        gca._append_chunk_stats(stats_path, {"chunk": 2, "audio_s": 13.1})

        lines = stats_path.read_text(encoding="utf-8").strip().split("\n")
        assert len(lines) == 2
        assert json.loads(lines[0]) == {"chunk": 1, "audio_s": 12.5}
        assert json.loads(lines[1]) == {"chunk": 2, "audio_s": 13.1}

    def test_survives_unicode_in_payload(self, tmp_path: Path) -> None:
        stats_path = tmp_path / ".chunk_stats.jsonl"
        gca._append_chunk_stats(stats_path, {"title": "Kääntäjä äänikirja"})
        line = stats_path.read_text(encoding="utf-8").strip()
        assert json.loads(line) == {"title": "Kääntäjä äänikirja"}

    def test_swallows_os_errors_silently(self, tmp_path: Path) -> None:
        """Observability must never crash the synth loop. If the stats
        file can't be written for any reason, the synth loop keeps going."""
        # A directory path where a FILE is expected triggers OSError on open.
        bad_path = tmp_path / "a_directory_not_a_file"
        bad_path.mkdir()
        # Must not raise.
        gca._append_chunk_stats(bad_path, {"chunk": 1})


# ---------------------------------------------------------------------------
# Sanity: the VAD/trim constants from 571c761 are still in place.
# Not strictly related to the 4h-onset fix but ensures the silence-trim
# regression guard didn't get reverted.
# ---------------------------------------------------------------------------


class TestFinnishModelRevisionPin:
    def test_revision_is_a_pinned_commit_sha(self) -> None:
        """The Finnish model must be fetched at an immutable commit SHA, not a
        moving branch — otherwise an upstream rename of the exact T3/ref files
        silently breaks synthesis (the rotated-URL failure class)."""
        rev = gca.FINNISH_REVISION
        assert isinstance(rev, str)
        assert re.fullmatch(r"[0-9a-f]{40}", rev), (
            f"FINNISH_REVISION must be a 40-hex commit SHA, not {rev!r} "
            "(a branch like 'main' would defeat the pin)"
        )


class TestVadConstants:
    def test_tail_pad_is_larger_than_head_pad(self) -> None:
        """Quiet Finnish word endings need extra grace on the tail side."""
        assert gca.VAD_TAIL_PAD_MS > gca.VAD_HEAD_PAD_MS

    def test_fallback_trailing_threshold_is_more_negative(self) -> None:
        """More negative dB → quieter tails survive the trim."""
        assert gca.VAD_FALLBACK_TRAIL_DB < gca.VAD_FALLBACK_HEAD_DB

    def test_mid_join_keep_is_tighter_than_sentence_pads(self) -> None:
        """A mid-phrase join hard-caps silence to far less than a sentence
        end keeps — otherwise the force-split inside a phrase is a pause."""
        assert gca.MID_JOIN_TAIL_KEEP_MS < gca.VAD_TAIL_PAD_MS
        assert gca.MID_JOIN_HEAD_KEEP_MS < gca.VAD_HEAD_PAD_MS


class TestEndsOnPausePunct:
    """_ends_on_pause_punct is the boundary predicate: True at a real
    sentence/clause boundary, False at a mid-phrase force-split. It is now a
    thin wrapper over _seam_kind (the tiering lives there); this class keeps the
    closing-quote/bracket edge cases pinned."""

    @pytest.mark.parametrize("text", [
        "Tämä on lause.",
        "Onko näin?",
        "Varo!",
        "Hän mietti…",
        "ensin yksi asia,",          # clause boundary (comma)
        "seuraavasti:",              # colon
        "kaksi osaa;",               # semicolon
        "ajatus —",                  # em dash
        "toinen –",                  # en dash
        'hän sanoi "kyllä."',        # terminator behind a closing quote
        "(a footnote).",             # terminator behind a closing paren
        "summa (yhteensä),",         # comma behind a closing paren
    ])
    def test_punctuation_endings_warrant_a_pause(self, text: str) -> None:
        assert gca._ends_on_pause_punct(text) is True

    @pytest.mark.parametrize("text", [
        "midwordone",                # synthetic bare-word force-split endings
        "midwordtwo",
        "Capitalword",
        "lowerword",
        "force split mid phrase",
        "trailing spaces   ",
        "ends in a quote with no punct \"",
    ])
    def test_bare_word_endings_are_mid_phrase(self, text: str) -> None:
        assert gca._ends_on_pause_punct(text) is False

    def test_empty_is_not_a_pause(self) -> None:
        assert gca._ends_on_pause_punct("") is False
        assert gca._ends_on_pause_punct("   ") is False


class TestCapSilence:
    """_cap_trailing_silence / _cap_leading_silence collapse absolute silence
    at a mid-phrase join down to a small keep without clipping the speech.
    Pure pydub — no torch/silero needed."""

    @staticmethod
    def _tone(ms: int):
        from pydub.generators import Sine
        return Sine(220).to_audio_segment(duration=ms).apply_gain(-3)

    @staticmethod
    def _sil(ms: int):
        from pydub import AudioSegment
        return AudioSegment.silent(duration=ms)

    def test_trailing_silence_capped_to_keep(self) -> None:
        seg = self._tone(300) + self._sil(800)
        out = gca._cap_trailing_silence(seg, keep_ms=70)
        # 800ms trailing silence collapsed to ~70ms; tone (300ms) preserved.
        assert 360 <= len(out) <= 380

    def test_leading_silence_capped_to_keep(self) -> None:
        seg = self._sil(800) + self._tone(300)
        out = gca._cap_leading_silence(seg, keep_ms=40)
        assert 330 <= len(out) <= 350

    def test_short_silence_left_untouched(self) -> None:
        seg = self._tone(300) + self._sil(30)  # already shorter than keep
        out = gca._cap_trailing_silence(seg, keep_ms=70)
        assert len(out) == len(seg)

    def test_pure_speech_not_clipped(self) -> None:
        seg = self._tone(500)
        assert len(gca._cap_trailing_silence(seg, keep_ms=70)) == len(seg)
        assert len(gca._cap_leading_silence(seg, keep_ms=40)) == len(seg)

    # ---- faint-blip robustness (the reason the caps use a *windowed* scan) ----
    # A faint click/breath in the dead air sits ABOVE absolute zero but BELOW
    # the silence threshold. A sample-exact reverse scan halts at it and leaves
    # the hundreds of ms of near-silence before it; the windowed detect_silence
    # scan absorbs it and collapses to keep_ms. The pure-silence tests above
    # can't tell those two implementations apart — these inject a real
    # sub-threshold blip, so a regression back to a sample-exact scan fails.

    @staticmethod
    def _faint(ms: int):
        """A tone ~15 dB below the silence threshold: loud enough to stop a
        sample-exact scan, quiet enough that detect_silence calls it silence."""
        from pydub.generators import Sine
        loud = Sine(220).to_audio_segment(duration=ms)
        return loud.apply_gain((gca.MID_JOIN_SILENCE_DB - 15) - loud.dBFS)

    def test_faint_blip_in_trailing_dead_air_is_collapsed(self) -> None:
        # 300 speech | 500 dead air | 20 faint blip | 480 dead air.
        # Windowed: collapses the whole tail to ~keep_ms (~370 total).
        # Sample-exact would halt at the blip and leave ~820 — the regression.
        seg = self._tone(300) + self._sil(500) + self._faint(20) + self._sil(480)
        out = gca._cap_trailing_silence(seg, keep_ms=70)
        assert len(out) < 500  # not the ~820 a sample-exact reverse scan leaves
        assert 300 <= len(out) <= 300 + 70 + 2 * gca.SILENCE_SCAN_STEP_MS

    def test_faint_blip_in_leading_dead_air_is_collapsed(self) -> None:
        seg = self._sil(480) + self._faint(20) + self._sil(500) + self._tone(300)
        out = gca._cap_leading_silence(seg, keep_ms=40)
        assert len(out) < 500
        assert 300 <= len(out) <= 300 + 40 + 2 * gca.SILENCE_SCAN_STEP_MS

    def test_loud_blip_is_real_audio_and_preserved(self) -> None:
        # A blip ABOVE the threshold is genuine sound, not dead air: the cap
        # must not eat it. Only the silence AFTER it is trimmed toward keep_ms.
        seg = self._tone(300) + self._sil(500) + self._tone(20) + self._sil(480)
        out = gca._cap_trailing_silence(seg, keep_ms=70)
        assert len(out) >= 300 + 500 + 20  # everything up to the blip survives


class TestSeamKind:
    """_seam_kind tiers the inter-chunk pause: sentence > clause > mid-word."""

    @pytest.mark.parametrize("text", [
        "Tämä on lause.",
        "Onko näin?",
        "Varo!",
        "Hän mietti…",
        '(a footnote).',          # terminator behind a closing paren
        'hän sanoi "kyllä."',     # terminator behind a closing quote
    ])
    def test_sentence_endings(self, text: str) -> None:
        assert gca._seam_kind(text) == "sentence"

    @pytest.mark.parametrize("text", [
        "ensin yksi asia,",       # comma
        "seuraavasti:",           # colon
        "kaksi osaa;",            # semicolon
        "ajatus —",               # em dash
        "toinen –",               # en dash
        "summa (yhteensä),",      # comma behind a closing paren
    ])
    def test_clause_endings(self, text: str) -> None:
        assert gca._seam_kind(text) == "clause"

    @pytest.mark.parametrize("text", [
        "midwordone", "midwordtwo", "force split mid phrase", "trailing spaces   ",
        "", "   ",
    ])
    def test_bare_words_are_mid(self, text: str) -> None:
        assert gca._seam_kind(text) == "mid"

    def test_gap_tiers_are_ordered(self) -> None:
        """A full stop pauses longer than a comma, which pauses longer than a
        mid-phrase rejoin (which adds no gap at all)."""
        assert gca._seam_gap_ms("End of sentence.") == gca.SENTENCE_SEAM_GAP_MS
        assert gca._seam_gap_ms("a clause,") == gca.CLAUSE_SEAM_GAP_MS
        assert gca._seam_gap_ms("bareword") == 0
        assert (
            gca._seam_gap_ms("bareword")
            < gca._seam_gap_ms("a clause,")
            < gca._seam_gap_ms("End of sentence.")
        )


class TestDocumentKind:
    """_document_kind labels a source by its real extension, not a hardcoded
    'PDF'. The non-EPUB branch parses PDF, DOCX and TXT through one PyMuPDF
    path, so the log must report whatever the file actually is."""

    @pytest.mark.parametrize("name,expected", [
        ("book.pdf", "PDF"),
        ("book.docx", "DOCX"),       # the case that mislabelled as "PDF"
        ("notes.txt", "TXT"),
        ("UPPER.PDF", "PDF"),        # extension casing is normalised
        ("dotted.name.docx", "DOCX"),  # only the final suffix counts
        ("no_extension", "document"),  # graceful fallback, never blank
    ])
    def test_label_follows_extension(self, name: str, expected: str) -> None:
        assert gca._document_kind(Path(name)) == expected


class TestHfTokenNagFilter:
    """_HfTokenNagFilter drops ONLY the Hub's server-relayed "set a HF_TOKEN /
    unauthenticated requests" advisory, keeping huggingface_hub's useful
    WARNING diagnostics (rate-limit waits, retries, HTTP errors). A filter is
    used rather than setLevel() because the library resets its namespace level
    to WARNING when utils._http is imported — exactly when a download fires the
    advisory — which would silently undo a top-of-file mute."""

    @staticmethod
    def _record(msg: str):
        import logging
        return logging.LogRecord(
            "huggingface_hub.utils._http", logging.WARNING, __file__, 0, msg, None, None
        )

    def test_drops_the_token_nag(self) -> None:
        nag = ("Warning: You are sending unauthenticated requests to the HF Hub. "
               "Please set a HF_TOKEN to enable higher rate limits and faster downloads.")
        assert gca._HfTokenNagFilter().filter(self._record(nag)) is False

    @pytest.mark.parametrize("msg", [
        "Rate limited. Waiting 30s before retry [Retry 1/5].",
        "Retrying in 5s [Retry 2/5].",
        "HTTP Error 503 thrown while requesting GET https://huggingface.co/...",
        "'ConnectError' thrown while requesting GET https://huggingface.co/...",
    ])
    def test_keeps_useful_download_diagnostics(self, msg: str) -> None:
        # These ride the SAME logger as the nag; a blunt namespace mute would
        # throw them away too, hiding exactly the slow-download signal a
        # rate-limited anonymous user needs.
        assert gca._HfTokenNagFilter().filter(self._record(msg)) is True

    def test_attached_to_emitting_logger_and_survives_library_import(self) -> None:
        import logging
        # Importing utils._http runs huggingface_hub's
        # _configure_library_root_logger(), which resets the namespace level to
        # WARNING — this is what defeats a plain setLevel() mute. The filter
        # must stay attached to the emitting logger and keep dropping the nag
        # while letting a diagnostic through.
        pytest.importorskip("huggingface_hub.utils._http")
        log = logging.getLogger("huggingface_hub.utils._http")
        assert any(isinstance(f, gca._HfTokenNagFilter) for f in log.filters)

        captured: list[str] = []
        handler = logging.Handler()
        handler.emit = lambda record: captured.append(record.getMessage())  # type: ignore[assignment]
        log.addHandler(handler)
        prev_level = log.level
        log.setLevel(logging.WARNING)
        try:
            log.warning("You are sending unauthenticated requests... set a HF_TOKEN ...")
            log.warning("Rate limited. Waiting 30s before retry [Retry 1/5].")
        finally:
            log.removeHandler(handler)
            log.setLevel(prev_level)

        assert not any(
            "hf_token" in m.lower() or "unauthenticated" in m.lower() for m in captured
        )
        assert any("Rate limited" in m for m in captured)


class TestCapInternalSilences:
    """_cap_internal_silences shortens an over-long pause in the MIDDLE of a
    chunk (the Finnish model renders 1–1.5s gaps at some punctuation) without
    touching the surrounding speech."""

    @staticmethod
    def _tone(ms: int):
        from pydub.generators import Sine
        return Sine(220).to_audio_segment(duration=ms).apply_gain(-3)

    @staticmethod
    def _sil(ms: int):
        from pydub import AudioSegment
        return AudioSegment.silent(duration=ms)

    def test_long_internal_silence_capped(self) -> None:
        seg = self._tone(300) + self._sil(1500) + self._tone(300)
        out = gca._cap_internal_silences(seg, max_ms=480)
        # 1500ms gap collapsed to ~480ms; both 300ms tones preserved.
        assert 1060 <= len(out) <= 1110

    def test_short_internal_silence_untouched(self) -> None:
        seg = self._tone(300) + self._sil(300) + self._tone(300)
        out = gca._cap_internal_silences(seg, max_ms=480)
        assert len(out) == len(seg)

    def test_multiple_long_silences_all_capped(self) -> None:
        seg = (self._tone(200) + self._sil(900) + self._tone(200)
               + self._sil(900) + self._tone(200))
        out = gca._cap_internal_silences(seg, max_ms=480)
        # two 900ms gaps → ~480ms each; speech (600ms) preserved.
        assert 1500 <= len(out) <= 1620

    def test_pure_speech_not_clipped(self) -> None:
        seg = self._tone(500)
        assert len(gca._cap_internal_silences(seg, max_ms=480)) == len(seg)


class TestAssembleChunks:
    """_assemble_chunks is the single source of the assembly pause logic: tiered
    seam gaps (sentence > clause > mid-word), internal-silence capping, and
    chapter-edge preservation. This is the integration guard that stops the
    long-pause bug from silently reappearing. Pure pydub — no torch/engine."""

    @staticmethod
    def _tone(ms: int):
        from pydub.generators import Sine
        return Sine(220).to_audio_segment(duration=ms).apply_gain(-3)

    @staticmethod
    def _sil(ms: int):
        from pydub import AudioSegment
        return AudioSegment.silent(duration=ms)

    def _seam_silence(self, left_text: str) -> int:
        """Assemble two interior chunks; return the single seam-silence length."""
        from pydub.silence import detect_silence
        a = self._tone(300) + self._sil(600)
        b = self._sil(600) + self._tone(300)
        out = gca._assemble_chunks([a, b], [left_text, "tail."])
        spans = detect_silence(out, min_silence_len=50, silence_thresh=-40)
        return max(e - s for s, e in spans)

    def test_sentence_seam_is_full(self) -> None:
        # ~70 trail + 370 gap + 40 lead
        assert 430 <= self._seam_silence("A full stop.") <= 540

    def test_clause_seam_is_medium(self) -> None:
        # ~70 trail + 150 gap + 40 lead
        assert 210 <= self._seam_silence("a clause,") <= 320

    def test_midword_seam_is_tight(self) -> None:
        # ~70 trail + 0 gap + 40 lead — a force-split inside a phrase
        assert 80 <= self._seam_silence("bareword") <= 170

    def test_seam_tiers_strictly_ordered(self) -> None:
        assert (
            self._seam_silence("End.")
            > self._seam_silence("mid,")
            > self._seam_silence("bareword")
        )

    def test_long_internal_pause_capped_in_assembly(self) -> None:
        # a 1.5s model pause in the MIDDLE of a chunk is shortened, not shipped
        from pydub.silence import detect_silence
        mid = self._tone(300) + self._sil(1500) + self._tone(300)
        out = gca._assemble_chunks([mid, self._tone(200)], ["one.", "two."])
        worst = max(e - s for s, e in detect_silence(out, min_silence_len=50, silence_thresh=-40))
        assert worst <= gca.MAX_INTERNAL_SILENCE_MS + gca.SILENCE_SCAN_STEP_MS

    def test_chapter_edges_preserved(self) -> None:
        # first chunk's lead-in and last chunk's tail are NOT seam-tightened
        from pydub.silence import detect_leading_silence
        first = self._sil(300) + self._tone(300)
        last = self._tone(300) + self._sil(300)
        out = gca._assemble_chunks([first, last], ["open.", "close."])
        assert detect_leading_silence(out, silence_threshold=-40) >= 200
        assert detect_leading_silence(out.reverse(), silence_threshold=-40) >= 200

    def test_output_is_byte_identical_to_reference_concat(self) -> None:
        # The O(n) frame-accumulation must produce EXACTLY the bytes the old
        # `combined += seg` / `combined += silent(gap)` concat produced, for the
        # uniform-format chunks real runs (and these tests) use. Build a small
        # reference the original way and assert byte-for-byte equality, so the
        # perf rewrite can never silently change the audio.
        from pydub import AudioSegment

        def canon(seg):  # the engine's uniform output format: 24 kHz mono 16-bit
            return seg.set_channels(1).set_frame_rate(24000).set_sample_width(2)

        chunks = [
            canon(self._tone(300) + self._sil(600)),
            canon(self._tone(250) + self._sil(700)),
            canon(self._sil(120) + self._tone(280) + self._sil(500)),
        ]
        texts = ["A full stop.", "a clause,", "last."]

        def reference(seg_list, chunk_texts):  # the original `+=` implementation
            combined = AudioSegment.empty()
            n = len(chunk_texts)
            for chi, seg in enumerate(seg_list):
                seg = gca._cap_internal_silences(seg, gca.MAX_INTERNAL_SILENCE_MS)
                if chi > 0:
                    seg = gca._cap_leading_silence(seg, gca.MID_JOIN_HEAD_KEEP_MS)
                if chi < n - 1:
                    seg = gca._cap_trailing_silence(seg, gca.MID_JOIN_TAIL_KEEP_MS)
                combined += seg
                if chi < n - 1:
                    gap_ms = gca._seam_gap_ms(chunk_texts[chi])
                    if gap_ms:
                        combined += AudioSegment.silent(duration=gap_ms)
            return combined

        ref = reference(list(chunks), texts)
        out = gca._assemble_chunks(list(chunks), texts)

        assert (out.frame_rate, out.sample_width, out.channels) == \
               (ref.frame_rate, ref.sample_width, ref.channels)
        assert len(out) == len(ref)
        assert out.raw_data == ref.raw_data


class TestCachedChunkHealth:
    """_cached_chunk_healthy treats a too-short cached chunk as a miss so the
    runner re-synthesizes Chatterbox's early-stop truncations instead of
    shipping them as silent gaps ('pauses in the middle of a sentence')."""

    @staticmethod
    def _write_wav(path, seconds: float, rate: int = 24000) -> None:
        import wave
        n = int(seconds * rate)
        with wave.open(str(path), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(rate)
            w.writeframes(b"\x00\x00" * n)

    def test_truncated_chunk_is_unhealthy(self, tmp_path) -> None:
        p = tmp_path / "c.wav"
        self._write_wav(p, 0.9)            # 0.9s for 64 chars -> 0.014 s/char
        assert gca._cached_chunk_healthy(p, 64) is False

    def test_rambling_chunk_is_unhealthy(self, tmp_path) -> None:
        p = tmp_path / "c.wav"
        self._write_wav(p, 20.0)           # 20s for 64 chars -> 0.31 > 0.20
        assert gca._cached_chunk_healthy(p, 64) is False

    def test_sub_floor_rambling_chunk_is_unhealthy(self, tmp_path) -> None:
        # The exact bug this branch fixes: a tiny fragment that RAMBLES (12s
        # for 7 chars) must NOT be exempted just for being below the floor.
        p = tmp_path / "c.wav"
        self._write_wav(p, 12.0)
        assert gca._cached_chunk_healthy(p, 7) is False

    def test_sub_floor_brief_chunk_is_healthy(self, tmp_path) -> None:
        # A genuinely brief tiny sentence is fine — truncation is suppressed
        # below the floor; only the rambling edge is enforced there.
        p = tmp_path / "c.wav"
        self._write_wav(p, 1.0)
        assert gca._cached_chunk_healthy(p, 7) is True

    def test_full_chunk_is_healthy(self, tmp_path) -> None:
        p = tmp_path / "c.wav"
        self._write_wav(p, 12.0)           # 12s for 168 chars -> 0.071 s/char
        assert gca._cached_chunk_healthy(p, 168) is True

    def test_just_below_threshold_is_unhealthy(self, tmp_path) -> None:
        p = tmp_path / "c.wav"
        self._write_wav(p, 100 * (gca.MIN_AUDIO_S_PER_CHAR - 0.005))
        assert gca._cached_chunk_healthy(p, 100) is False

    def test_short_chunk_is_exempt(self, tmp_path) -> None:
        p = tmp_path / "c.wav"
        self._write_wav(p, 0.2)            # tiny audio, but text below the floor
        assert gca._cached_chunk_healthy(p, gca.MIN_AUDIO_RETRY_CHAR_FLOOR - 1) is True

    def test_missing_file_is_unhealthy(self, tmp_path) -> None:
        assert gca._cached_chunk_healthy(tmp_path / "nope.wav", 100) is False

    def test_cached_audio_seconds(self, tmp_path) -> None:
        p = tmp_path / "c.wav"
        self._write_wav(p, 2.0)
        assert 1.9 <= gca._cached_audio_seconds(p) <= 2.1


class TestRatioBadness:
    """_ratio_badness is 0 inside the healthy band and grows with distance
    outside it, so the retry loop can pick the least-bad attempt whether the
    failure is truncation (too short) or rambling (too long)."""

    def test_in_band_is_zero(self) -> None:
        assert gca._ratio_badness(5.0, 64) == 0.0          # 0.078 in band

    def test_truncation_has_positive_badness(self) -> None:
        assert gca._ratio_badness(0.9, 64) > 0             # 0.014 < MIN

    def test_rambling_has_positive_badness(self) -> None:
        assert gca._ratio_badness(20.0, 64) > 0            # 0.31 > MAX

    def test_sub_floor_truncation_is_suppressed(self) -> None:
        # A short, low-s/char tiny chunk is NOT flagged truncated (too noisy).
        assert gca._ratio_badness(0.1, 7) == 0.0

    def test_sub_floor_rambling_still_flagged(self) -> None:
        # ...but a tiny chunk that rambles IS flagged at any size.
        assert gca._ratio_badness(12.0, 7) > 0

    def test_less_truncated_attempt_is_preferred(self) -> None:
        assert gca._ratio_badness(2.0, 100) < gca._ratio_badness(1.0, 100)

    def test_less_rambling_attempt_is_preferred(self) -> None:
        assert gca._ratio_badness(25.0, 100) < gca._ratio_badness(40.0, 100)


# ---------------------------------------------------------------------------
# main(): a broken/drifted engine venv must produce an actionable repair
# message and exit code 2 — never a raw traceback.
# ---------------------------------------------------------------------------


class _RaisingFinder:
    """meta_path hook that makes ``import <target>`` raise the given error.

    Mirrors the _FakeFinder pattern used elsewhere in this file. It raises
    from find_spec because Python 3.12 stopped calling the legacy
    find_module/load_module pair, which silently disarmed the fake there.
    """

    def __init__(self, target: str, exc: BaseException) -> None:
        self._target = target
        self._exc = exc

    def find_spec(self, name, path=None, target=None):  # noqa: D401 - import hook protocol
        if name == self._target:
            raise self._exc
        return None


class TestMainEngineLoadFailure:
    def _run_main_with_failing_chatterbox(self, exc: BaseException, capsys):
        """Drive gca.main() with torch/torchaudio present but `import
        chatterbox` raising ``exc``; return (exit_code, stdout)."""
        finder = _RaisingFinder("chatterbox", exc)
        original_chatterbox = sys.modules.pop("chatterbox", None)
        sys.meta_path.insert(0, finder)
        try:
            with patch.dict(
                sys.modules, {"torch": MagicMock(), "torchaudio": MagicMock()}
            ), patch.object(
                gca, "parse_args",
                return_value=SimpleNamespace(
                    dry_run=False, selftest=False, chunk_chars=300,
                    voice_pack=None, ref_audio=None, language="fi"),
            ):
                code = gca.main()
        finally:
            sys.meta_path.remove(finder)
            if original_chatterbox is not None:
                sys.modules["chatterbox"] = original_chatterbox
        return code, capsys.readouterr().out

    def test_version_drift_runtime_error_is_caught_and_actionable(self, capsys):
        """The transformers _LazyModule wrapper raises the LlamaModel failure
        as a RuntimeError, not an ImportError — the old `except ImportError`
        let it escape as a raw traceback. The broadened catch must map it to
        the repair message + exit 2 while preserving the raw signature."""
        exc = RuntimeError(
            "Could not import module 'LlamaModel'. Are this object's "
            "requirements defined correctly?"
        )
        code, out = self._run_main_with_failing_chatterbox(exc, capsys)
        assert code == 2
        assert "[error]" in out
        # Raw signature preserved in the log for diagnosis.
        assert "LlamaModel" in out
        # Actionable: points at the one-click (re)install and names the cause.
        assert "Install engines" in out
        assert "incompatible package versions" in out

    def test_missing_engine_importerror_is_still_handled(self, capsys):
        """A genuinely absent engine (plain ImportError) still maps to the
        same actionable message + exit 2."""
        exc = ImportError("No module named 'chatterbox'")
        code, out = self._run_main_with_failing_chatterbox(exc, capsys)
        assert code == 2
        assert "Install engines" in out


# ---------------------------------------------------------------------------
# --selftest + runner provenance stamp
# ---------------------------------------------------------------------------


class TestSelftest:
    def test_parse_args_accepts_selftest(self, monkeypatch):
        monkeypatch.setattr(sys, "argv", ["gca", "--selftest"])
        args = gca.parse_args()
        assert args.selftest is True

    def test_main_dispatches_to_selftest_and_prints_stamp(
        self, monkeypatch, capsys
    ):
        monkeypatch.setattr(sys, "argv", ["gca", "--selftest"])
        with patch.object(gca, "_selftest", return_value=0) as st:
            code = gca.main()
        st.assert_called_once()
        assert code == 0
        out = capsys.readouterr().out
        # Provenance: every run identifies WHICH copy of the script executed.
        assert f"[runner] build {gca.RUNNER_BUILD} @" in out

    def test_stamp_survives_a_path_the_console_codepage_cannot_encode(
        self, monkeypatch
    ):
        # Field report: the runner lived under "├ä├ñnikirjat" and was launched
        # with a cp1252 stdout pipe. The stamp print raised
        # UnicodeEncodeError before anything else ran.
        import io

        out = io.TextIOWrapper(io.BytesIO(), encoding="cp1252")
        err = io.TextIOWrapper(io.BytesIO(), encoding="cp1252")
        monkeypatch.setattr(sys, "stdout", out)
        monkeypatch.setattr(sys, "stderr", err)
        monkeypatch.setattr(
            gca, "__file__", str(Path("E:/├ä├ñnikirjat/scripts/runner.py"))
        )
        monkeypatch.setattr(sys, "argv", ["gca", "--selftest"])

        # What the script does at startup, before the module-level prints.
        gca._force_utf8_stdio()
        with patch.object(gca, "_selftest", return_value=0):
            code = gca.main()

        assert code == 0
        out.flush()
        assert "├ä├ñnikirjat" in out.buffer.getvalue().decode("utf-8")

    def test_main_prints_stamp_on_normal_runs_too(self, monkeypatch, capsys):
        # No input args -> main exits early with the usage error, but the
        # stamp must already be on stdout (diagnosis works on every log).
        monkeypatch.setattr(sys, "argv", ["gca"])
        code = gca.main()
        assert code == 2
        out = capsys.readouterr().out
        assert "[runner] build" in out

    def test_selftest_failure_unmasks_chained_cause(self, monkeypatch, capsys):
        import builtins

        real_import = builtins.__import__

        def fake_import(name, *args, **kwargs):
            if name == "torch":
                raise RuntimeError(
                    "Could not import module 'LlamaModel'. Are this object's "
                    "requirements defined correctly?"
                )
            return real_import(name, *args, **kwargs)

        with patch.object(builtins, "__import__", side_effect=fake_import):
            code = gca._selftest()
        assert code == 2
        out = capsys.readouterr().out
        assert "[error]" in out
        assert "full selftest traceback" in out
        # The chained traceback is what reveals the REAL failure behind
        # transformers' masked message.
        assert "Traceback" in out

    def test_repo_root_is_appended_not_prepended(self):
        # Load-bearing one-liner: in a frozen install _REPO_ROOT is the app's
        # _internal bundle dir; PREPENDING it lets bundled packages shadow the
        # venv's torch/transformers for the synthesis subprocess. Guard the
        # source so the append can't silently regress to insert(0).
        source = (gca.Path(gca.__file__)).read_text(encoding="utf-8")
        assert "sys.path.append(str(_REPO_ROOT))" in source
        assert "sys.path.insert(0, str(_REPO_ROOT))" not in source


class TestVoicePackReference:
    """_voice_pack_reference picks the clip Chatterbox clones from: a curated
    reference.wav when present, else the preview sample.wav, else None so the
    caller falls back to the language default. Without this the engine
    conditioned on the Finnish default (Isoäiti) and a pack came out sounding
    like the default voice instead of its speaker."""

    def _pack(self, tmp_path, *, reference=False, sample=False):
        d = tmp_path / "pack"
        d.mkdir()
        if reference:
            (d / "reference.wav").write_bytes(b"\x00" * 16)
        if sample:
            (d / "sample.wav").write_bytes(b"\x00" * 16)
        return d

    def test_prefers_reference_over_sample(self, tmp_path):
        d = self._pack(tmp_path, reference=True, sample=True)
        assert gca._voice_pack_reference(d) == str(d / "reference.wav")

    def test_falls_back_to_sample(self, tmp_path):
        d = self._pack(tmp_path, sample=True)
        assert gca._voice_pack_reference(d) == str(d / "sample.wav")

    def test_none_when_no_clip(self, tmp_path):
        d = self._pack(tmp_path)
        assert gca._voice_pack_reference(d) is None


class TestVoicePackHasAdapter:
    """_voice_pack_has_adapter reports whether _apply_lora_adapter can load a
    pack — True for packaged (adapter.pt) and peft-native (config + weights)
    layouts, False for a few-shot pack (reference clip only) or a lone config
    with no weights, so the caller skips the adapter step instead of crashing."""

    def _pack(self, tmp_path):
        d = tmp_path / "pack"
        d.mkdir()
        return d

    def test_packaged_adapter_pt(self, tmp_path):
        d = self._pack(tmp_path)
        (d / "adapter.pt").write_bytes(b"\x00")
        assert gca._voice_pack_has_adapter(d) is True

    def test_peft_native_safetensors(self, tmp_path):
        d = self._pack(tmp_path)
        (d / "adapter_config.json").write_text("{}", encoding="utf-8")
        (d / "adapter_model.safetensors").write_bytes(b"\x00")
        assert gca._voice_pack_has_adapter(d) is True

    def test_peft_native_bin(self, tmp_path):
        d = self._pack(tmp_path)
        (d / "adapter_config.json").write_text("{}", encoding="utf-8")
        (d / "adapter_model.bin").write_bytes(b"\x00")
        assert gca._voice_pack_has_adapter(d) is True

    def test_few_shot_reference_only_is_false(self, tmp_path):
        d = self._pack(tmp_path)
        (d / "reference.wav").write_bytes(b"\x00")
        (d / "sample.wav").write_bytes(b"\x00")
        assert gca._voice_pack_has_adapter(d) is False

    def test_lone_config_without_weights_is_false(self, tmp_path):
        d = self._pack(tmp_path)
        (d / "adapter_config.json").write_text("{}", encoding="utf-8")
        assert gca._voice_pack_has_adapter(d) is False


class TestApplyVoicePackAdapter:
    """_apply_voice_pack_adapter applies a LoRA adapter when present and is a
    safe no-op for few-shot packs — directly covering the 'No LoRA adapter
    found ...' crash when synthesizing a reference-only pack via --voice-pack."""

    def test_none_dir_is_noop(self):
        with patch.object(gca, "_apply_lora_adapter") as m:
            gca._apply_voice_pack_adapter(object(), None)
        m.assert_not_called()

    def test_adapter_pack_applies(self, tmp_path):
        d = tmp_path / "pack"
        d.mkdir()
        (d / "adapter.pt").write_bytes(b"\x00")
        engine = object()
        with patch.object(gca, "_apply_lora_adapter") as m:
            gca._apply_voice_pack_adapter(engine, d)
        m.assert_called_once_with(engine, d)

    def test_few_shot_pack_skips_without_raising(self, tmp_path):
        d = tmp_path / "pack"
        d.mkdir()
        (d / "reference.wav").write_bytes(b"\x00")
        with patch.object(gca, "_apply_lora_adapter") as m:
            gca._apply_voice_pack_adapter(object(), d)  # must NOT raise
        m.assert_not_called()


class TestVoicePackClipWarning:
    """_voice_pack_clip_warning surfaces the 'pack requested but no clone clip'
    case (missing dir, or a pack with no reference.wav/sample.wav) so synthesis
    doesn't silently fall back to the default voice — and stays quiet when a
    clip was found or the caller passed an explicit --ref-audio override."""

    def test_no_warning_without_pack(self):
        assert gca._voice_pack_clip_warning(None, None, has_override=False) is None

    def test_no_warning_when_clip_found(self, tmp_path):
        d = tmp_path / "pack"
        d.mkdir()
        assert gca._voice_pack_clip_warning(
            d, str(d / "sample.wav"), has_override=False
        ) is None

    def test_no_warning_when_override_given(self, tmp_path):
        # User passed --ref-audio: the pack clip is intentionally bypassed.
        d = tmp_path / "pack"
        d.mkdir()
        assert gca._voice_pack_clip_warning(d, None, has_override=True) is None

    def test_warns_missing_directory(self, tmp_path):
        missing = tmp_path / "typo_pack"
        msg = gca._voice_pack_clip_warning(missing, None, has_override=False)
        assert msg is not None and "not found" in msg

    def test_warns_pack_without_clip(self, tmp_path):
        d = tmp_path / "pack"
        d.mkdir()  # exists but no reference.wav / sample.wav
        msg = gca._voice_pack_clip_warning(d, None, has_override=False)
        assert msg is not None and "no reference.wav or sample.wav" in msg


class TestBaseRevisionPinned:
    """_base_revision_pinned flags a chatterbox lib whose base-model
    revision="main" was never patched, so the smoke test (--selftest) fails an
    unpinned venv instead of passing false-green — the blind spot that let an
    unpinned venv read as installed and silently re-download the wrong model."""

    def test_unpinned_source(self):
        assert gca._base_revision_pinned('dl(repo, revision="main")') is False

    def test_pinned_source(self):
        assert gca._base_revision_pinned('dl(repo, revision="ef85ce7")') is True

    def test_no_revision_call_treated_as_pinned(self):
        # No revision="main" present → don't fail the smoke test (conservative).
        assert gca._base_revision_pinned("def from_pretrained(cls): ...") is True


class TestVerifyBaseRevisionPin:
    """_verify_base_revision_pin is the runner smoke test's pin-check glue:
    reads the imported chatterbox.mtl_tts source, returns 2 on a positive
    revision="main" sighting, 0 when pinned, and 0 (best-effort, with a warn)
    when the library can't be imported/read — it never fails-closed on an
    env it merely couldn't verify."""

    def _fake_mtl(self, tmp_path, monkeypatch, body: str) -> None:
        import sys
        import types

        f = tmp_path / "mtl_tts.py"
        f.write_text(body, encoding="utf-8")
        pkg = types.ModuleType("chatterbox")
        mod = types.ModuleType("chatterbox.mtl_tts")
        mod.__file__ = str(f)
        pkg.mtl_tts = mod  # so `import chatterbox.mtl_tts` resolves cleanly
        monkeypatch.setitem(sys.modules, "chatterbox", pkg)
        monkeypatch.setitem(sys.modules, "chatterbox.mtl_tts", mod)

    def test_unpinned_returns_2(self, tmp_path, monkeypatch, capsys):
        self._fake_mtl(tmp_path, monkeypatch, 'x = revision="main"\n')
        assert gca._verify_base_revision_pin() == 2
        assert "not pinned" in capsys.readouterr().out

    def test_pinned_returns_0(self, tmp_path, monkeypatch):
        self._fake_mtl(tmp_path, monkeypatch, 'x = revision="ef85ce7"\n')
        assert gca._verify_base_revision_pin() == 0

    def test_unverifiable_is_best_effort_0(self, monkeypatch, capsys):
        import sys

        # `import chatterbox` halts on a None sys.modules entry → ImportError,
        # which the best-effort branch swallows and returns 0 (does not fail).
        monkeypatch.setitem(sys.modules, "chatterbox", None)
        assert gca._verify_base_revision_pin() == 0
        assert "could not verify" in capsys.readouterr().out
