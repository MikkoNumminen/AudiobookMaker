"""Score synthesized takes by what a speech recogniser heard in them.

Shared by the audiobook runner's ``--takes`` mode and
``scripts/voice_pack_say.py``. Pure Python, no models: the caller does the
transcribing and passes text in.

Two findings shape it (docs/FINDINGS.md):

- **F-008.** A single take with a LoRA voice pack sometimes drops the end
  of a sentence. Rendering several takes and keeping the one whose
  transcript matches the text best gives complete lines.
- **F-009.** The recogniser writes dialect as standard Finnish ("mää" is
  heard as "minä"). Scoring by whole words counts each such word as wrong,
  so a complete dialect take scored like one with words missing. Scoring
  by characters counts it as a near miss instead: "mää" and "minä" share
  most of their letters, while a dropped word loses all of its letters.
  When a standard-language gloss of the line exists, the better of the two
  comparisons is used.
"""

from __future__ import annotations

import difflib
import re

_NON_WORD = re.compile(r"[^\w\s]")


def words(text: str) -> list[str]:
    """Lower-case words with punctuation removed."""
    return _NON_WORD.sub(" ", text.lower()).split()


def similarity(expected: str, heard: str) -> float:
    """Character-level similarity of two texts in ``[0, 1]``.

    Case, punctuation and spacing are ignored. Dropped words lower the score
    by their full length; a dialect spelling of a word lowers it only by the
    letters that differ. An empty ``expected`` scores 0.
    """
    a = " ".join(words(expected))
    b = " ".join(words(heard))
    if not a:
        return 0.0
    return difflib.SequenceMatcher(None, a, b, autojunk=False).ratio()


def best_similarity(heard: str, *expected: str | None) -> float:
    """Highest :func:`similarity` of ``heard`` against any non-empty text.

    Pass the line as written and, when there is one, its standard-language
    gloss: whichever the recogniser's spelling sits closer to wins.
    """
    scores = [similarity(e, heard) for e in expected if e]
    return max(scores, default=0.0)
