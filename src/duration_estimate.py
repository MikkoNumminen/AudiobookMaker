"""Estimate audio duration and synthesis wall-clock time for TTS jobs.

Pure Python, no GUI dependency. Used by the GUI to show rough ETAs
before a synthesis run starts. Refined live once synthesis begins
and real RTF measurements are available.

Where the numbers come from
---------------------------
Measured on 2026-12-30 with two synthetic texts per language, a story and a
set of instructions, of about 1500 to 1700 characters each. The length is that
of the finished MP3, pauses included. The voices of one engine differ by up to
8 percent, so these are the averages of the ones measured.

No attempt to self-calibrate: once a run is going, the live numbers replace
the estimate.
"""

from __future__ import annotations

from typing import Optional


# Characters of the text per second of finished audio, by engine and language.
_CHARS_PER_SECOND_AUDIO = {
    "edge": {"fi": 13.8, "en": 15.6},
    "piper": {"fi": 14.2, "en": 18.7},
    "chatterbox_grandmom": {"fi": 15.8, "en": 16.9},
}
# For the engines that were not measured.
_CHARS_PER_SECOND_OTHER = {"fi": 14.5, "en": 16.5}

# Real-time factor = audio_seconds / wall_seconds.
# Higher RTF means faster than realtime synthesis.
_ENGINE_RTF = {
    "edge": 7.0,             # cloud, single-thread GUI call
    "piper": 9.0,            # CPU; about 20 on a fast desktop processor
    "chatterbox_grandmom": 2.5,    # RTX 3080 Ti with fast decode
    "voxcpm2": 1.4,          # GPU-dependent, rough
}

# When a GPU-only engine runs on CPU we multiply the wall-time estimate
# by this penalty so the ETA honestly reflects how painful the run will
# be. The set of GPU-only engines comes from each engine's
# ``requires_gpu`` class attribute, not from a local duplicate list.
_CPU_PENALTY = 20.0


def estimate_audio_duration(
    char_count: int, language: str = "fi", engine_id: str = "",
) -> float:
    """Estimate spoken audio duration in seconds for ``char_count`` characters.

    Unknown language falls back to the Finnish rate, an unknown engine to the
    average of the known ones.
    """
    if char_count <= 0:
        return 0.0
    from src.tts_base import canonical_engine_id
    rates = _CHARS_PER_SECOND_AUDIO.get(
        canonical_engine_id(engine_id), _CHARS_PER_SECOND_OTHER)
    return char_count / rates.get(language, rates["fi"])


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
    audio = estimate_audio_duration(char_count, language, engine_id)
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
