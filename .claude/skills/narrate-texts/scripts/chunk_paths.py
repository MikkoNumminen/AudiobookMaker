"""Which audio file holds which text, for the narration checks."""
from __future__ import annotations

import argparse
import json
from pathlib import Path


def narrated_chunks(work, make_texts, gca, language):
    """``[(text, wav path)]`` in reading order.

    The runner lists them in ``chunk_order.json``. The file names are hashes
    that include the voice and the settings, so working them out here found
    nothing and every good narration read as unverifiable.

    A narration made before that file existed is matched by cutting the text
    again (``make_texts()``) and assuming the built-in voice. Paths that do
    not exist are returned too: the caller must report them.
    """
    work = Path(work)
    chunks = work / ".chunks"
    try:
        rows = json.loads((work / "chunk_order.json").read_text(encoding="utf-8"))
        return [(row["text"], chunks / row["file"]) for row in rows]
    except FileNotFoundError:
        pass
    texts = list(make_texts())
    voice = gca._voice_key(argparse.Namespace(voice_pack="", ref_audio="", takes=1))
    paths = [gca._chunk_cache_path(chunks, key)
             for key in gca._chunk_keys(texts, language, voice)]
    if not any(p.exists() for p in paths):  # the oldest naming scheme
        paths = [chunks / f"ch01_chunk{i:04d}.wav" for i in range(len(texts))]
    return list(zip(texts, paths))


def chunk_wavs(work):
    """Every cached chunk WAV, either naming scheme."""
    chunks = Path(work) / ".chunks"
    return sorted(chunks.glob("chunk_*.wav")) + sorted(
        chunks.glob("ch[0-9]*_chunk[0-9]*.wav")
    )
