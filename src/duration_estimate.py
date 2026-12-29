"""Estimate audio duration and synthesis wall-clock time for TTS jobs.

Pure Python, no GUI dependency. Used by the GUI to show rough ETAs
before a synthesis run starts. Refined live once synthesis begins
and real RTF measurements are available.

Rationale for the numbers
-------------------------
- Based on the v7 Finnish audiobook run and a 723-char English Route-B
  reference clip (723 chars -> 32 s audio == ~22 chars/s in English with
  Chatterbox).
- Chatterbox RTF 1.7 on RTX 3080 Ti: a 6 460 character Finnish text took
  187 s without the model load, re-rolls included, with fast decode on. The
  table below estimates 323 s of audio for it, hence 1.7. (The real audio was
  409 s, so the engine itself ran at about 2.2.)
- Edge-TTS observed at around 2 minutes of wall time per hour of audio
  in the parallel generator; single-threaded GUI calls are slower, so
  we use RTF ~5.0 rather than the parallel ~10x.
- No attempt to self-calibrate yet; these are rough estimates that get
  refined by the live RTF stream once synthesis is actually running.
"""

from __future__ import annotations

from typing import Optional


# Characters per second of spoken audio, by language.
# Finnish is a bit slower than English because words are longer on
# average (agglutinative morphology) but syllables are short.
_CHARS_PER_SECOND_AUDIO = {
    "fi": 20.0,    # ~1200 chars/minute
    "en": 22.5,    # ~1350 chars/minute
}

# Real-time factor = audio_seconds / wall_seconds.
# Higher RTF means faster than realtime synthesis.
_ENGINE_RTF = {
    "edge": 5.0,             # cloud, single-thread GUI call
    "piper": 6.0,            # CPU, Finnish onnx model
    "chatterbox_grandmom": 1.7,    # RTX 3080 Ti with fast decode
    "voxcpm2": 1.0,          # GPU-dependent, rough
}

# When a GPU-only engine runs on CPU we multiply the wall-time estimate
# by this penalty so the ETA honestly reflects how painful the run will
# be. The set of GPU-only engines comes from each engine's
# ``requires_gpu`` class attribute, not from a local duplicate list.
_CPU_PENALTY = 20.0


def estimate_audio_duration(char_count: int, language: str = "fi") -> float:
    """Estimate spoken audio duration in seconds for ``char_count`` characters.

    Unknown language falls back to the Finnish rate.
    """
    if char_count <= 0:
        return 0.0
    rate = _CHARS_PER_SECOND_AUDIO.get(language, _CHARS_PER_SECOND_AUDIO["fi"])
    return char_count / rate


def estimate_wall_time(audio_seconds: float, engine_id: str, device: str = "cuda") -> float:
    """Estimate synthesis wall-clock time in seconds.

    Unknown engine returns ``audio_seconds * 2`` as a safe conservative
    estimate. If ``device='cpu'`` and the engine normally wants a GPU,
    the wall time is multiplied by 20 to flag that the run will be
    painfully slow.

    The GPU-only flag comes from ``engine.requires_gpu`` on the
    registered ``TTSEngine`` class, not from a local duplicate list, so
    a new GPU engine automatically inherits the CPU penalty as soon as
    it is registered.
    """
    if audio_seconds <= 0:
        return 0.0
    # Canonicalise legacy engine ids (e.g. ``chatterbox_fi`` → ``chatterbox_grandmom``)
    # before lookup so the dict keys can stay on the canonical names without
    # losing accuracy for callers passing a back-compat alias.
    from src.tts_base import canonical_engine_id
    rtf = _ENGINE_RTF.get(canonical_engine_id(engine_id))
    if rtf is None:
        return audio_seconds * 2.0
    wall = audio_seconds / rtf
    if device == "cpu":
        # Late import to avoid a circular dep: duration_estimate is
        # imported early from gui_unified, but the engine registry
        # population also happens there.
        from src.tts_base import get_engine
        engine = get_engine(engine_id)
        if engine is not None and engine.requires_gpu:
            wall *= _CPU_PENALTY
    return wall


def format_duration(seconds: Optional[float]) -> str:
    """Format a duration as a short human-readable string.

    - ``< 60 s``    -> ``'45 s'``
    - ``< 3600 s``  -> ``'12 min 34 s'``
    - ``>= 3600 s`` -> ``'1 h 23 min'``
    - ``0``, negative -> ``'0 s'``
    - ``None`` -> ``'?'``
    """
    if seconds is None:
        return "?"
    if seconds <= 0:
        return "0 s"
    if seconds < 60:
        return f"{int(round(seconds))} s"
    if seconds < 3600:
        minutes = int(seconds // 60)
        rem = int(round(seconds - minutes * 60))
        if rem == 60:
            minutes += 1
            rem = 0
        return f"{minutes} min {rem} s"
    hours = int(seconds // 3600)
    rem_min = int(round((seconds - hours * 3600) / 60))
    if rem_min == 60:
        hours += 1
        rem_min = 0
    return f"{hours} h {rem_min} min"


def estimate_job(
    char_count: int,
    engine_id: str,
    language: str,
    device: str = "cuda",
    speed: float = 1.0,
) -> dict:
    """Estimate audio + wall time for a job and return a summary dict.

    ``speed`` is how fast the voice reads: 1.25 makes the audio a fifth
    shorter. The time it takes to make is unchanged.

    Keys:
      - ``audio_seconds``: estimated spoken audio length
      - ``wall_seconds``: estimated synthesis wall time
      - ``chars_per_second_synth``: effective synthesis throughput
      - ``audio_human``: formatted audio duration
      - ``wall_human``: formatted wall time
    """
    audio = estimate_audio_duration(char_count, language)
    wall = estimate_wall_time(audio, engine_id, device)
    cps_synth = (char_count / wall) if wall > 0 else 0.0
    if speed > 0:
        audio /= speed
    return {
        "audio_seconds": audio,
        "wall_seconds": wall,
        "chars_per_second_synth": cps_synth,
        "audio_human": format_duration(audio),
        "wall_human": format_duration(wall),
    }
