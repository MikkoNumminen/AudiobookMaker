"""Text chunking for TTS synthesis.

Extracted from ``src/tts_engine.py`` as part of the engine split. Splits
long texts into sentence-aligned chunks small enough for online synthesis
requests. Pure text in / list-of-strings out — no synthesis dependencies.
"""

from __future__ import annotations

import re
from pathlib import Path


# Clause-boundary punctuation. When a single sentence is too long to fit in a
# chunk it MUST be split, but splitting mid-phrase inserts an audible pause
# there (each chunk seam carries a VAD tail-pad + inter-chunk gap). Prefer to
# break right after a comma / semicolon / colon / dash — a place the listener
# already expects a short pause. The split keeps the punctuation on the
# left-hand clause.
_CLAUSE_BOUNDARY_RE = re.compile(r"(?<=[,;:—–])\s+")


# Maximum characters per TTS request. edge-tts has no hard limit but
# large chunks cause timeouts; 3000 chars is reliable in practice.
MAX_CHUNK_CHARS = 3000

# Sentence-ending punctuation used for smart splitting
_SENTENCE_END = {".", "!", "?", "…", "。"}

# Common Finnish/English abbreviations that end in a period but do NOT
# mark the end of a sentence. Matched case-insensitively on the token
# immediately before the period.
_ABBREVIATIONS = {
    # Finnish
    "esim", "ks", "mm", "ym", "yms", "n", "s", "v", "ts", "eli",
    "nk", "ns", "ko", "ao", "ed", "jne", "tms", "vrt", "huom",
    "mr", "mrs", "prof", "tri", "fil", "dos", "toim",
    # English
    "etc", "ie", "eg", "mr", "mrs", "ms", "dr", "vs", "cf", "no",
    "vol", "pp", "p", "ch", "fig", "ed", "al",
}



def read_text_file(path: str | Path) -> str:
    """Text of a .txt file, whatever encoding Windows saved it in.

    UTF-8 and UTF-16 with a byte order mark, UTF-8 without one, and otherwise
    Windows ANSI. A few damaged bytes do not make a UTF-8 file ANSI: only the
    damaged letters are lost. Line ends become "\\n", as in text mode: the
    rules for paragraphs and headings, and the names of cached chunks, depend
    on it.
    """
    data = Path(path).read_bytes()
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        text = data.decode("utf-16", errors="replace")
    else:
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = data.decode("utf-8-sig", errors="replace")
            damaged = text.count("\ufffd")
            if sum(1 for c in text if c > "\x7f") - damaged <= damaged:
                text = data.decode("cp1252", errors="replace")
    return text.replace("\r\n", "\n").replace("\r", "\n")


def split_text_into_chunks(
    text: str, max_chars: int = MAX_CHUNK_CHARS, min_chars: int = 0,
    hard_max: int = 0,
) -> list[str]:
    """Split text into chunks, each at most max_chars characters.

    Splits on sentence boundaries when possible to avoid breaking mid-sentence.
    (A sub-``min_chars`` fragment may be folded into a neighbor and so slightly
    exceed ``max_chars`` — see ``min_chars`` below.)

    Args:
        text: Input text to split.
        max_chars: Maximum characters per chunk.
        min_chars: If > 0, fold any chunk shorter than this into a neighbor
            (see :func:`_merge_short_chunks`). Tiny chunks — a stray clause
            like ``"vuoksi,"`` left over from splitting a long sentence — make
            some neural TTS models behave pathologically (Chatterbox rambles
            for 10+ seconds on a 7-char input). Off by default so the online
            engines (which chunk at 3000 chars and never see fragments this
            small) are unaffected; the Chatterbox runner opts in.
        hard_max: If > 0, folding never makes a chunk longer than this. A
            voice pack's declared limit is a ceiling, not a target: a LoRA
            pack can end an over-long chunk in garbled sound.

    Returns:
        List of text chunks.
    """
    if not text.strip():
        return []

    chunks: list[str] = []
    current = ""

    # Split into sentences by walking character by character
    sentences = _split_sentences(text)

    for sentence in sentences:
        sentence = sentence.strip()
        if not sentence:
            continue

        # A single sentence longer than max_chars must be force-split
        if len(sentence) > max_chars:
            if current:
                chunks.append(current.strip())
                current = ""
            # Force-split on word boundaries
            chunks.extend(_force_split(sentence, max_chars))
            continue

        if len(current) + len(sentence) + 1 <= max_chars:
            current = current + " " + sentence if current else sentence
        else:
            if current:
                chunks.append(current.strip())
            current = sentence

    if current.strip():
        chunks.append(current.strip())

    return _merge_short_chunks([c for c in chunks if c], max_chars, min_chars,
                               hard_max)


def _merge_short_chunks(
    chunks: list[str], max_chars: int, min_chars: int, hard_max: int = 0
) -> list[str]:
    """Fold sub-``min_chars`` chunks into a neighbor.

    A tiny chunk — a stray clause like ``"vuoksi,"`` left over when a long
    sentence is force-split at commas — makes some neural TTS models misbehave:
    Chatterbox rambles for 10+ seconds on a 7-char input, and that audio
    survives VAD-trimming straight into the book as garbage. Merge any chunk
    shorter than ``min_chars`` into the preceding chunk, allowing a modest
    overflow past ``max_chars`` (a 230-char chunk reads fine; a 7-char one does
    not). A short chunk is only left standalone if folding it would exceed the
    overflow ceiling — rare, and the synth-side band guard catches the rest.
    ``hard_max`` (when > 0) caps that ceiling.
    """
    if min_chars <= 0 or len(chunks) <= 1:
        return chunks
    ceiling = max_chars + min_chars
    if hard_max > 0:
        ceiling = min(ceiling, hard_max)
    out: list[str] = []
    for ch in chunks:
        if (
            out
            and (len(out[-1]) < min_chars or len(ch) < min_chars)
            and len(out[-1]) + 1 + len(ch) <= ceiling
        ):
            out[-1] = out[-1] + " " + ch
        else:
            out.append(ch)
    return out


# A blank line.
#
# The `\r?` on both sides is not optional. The corpus files on disk are CRLF,
# and `\n[ \t]*\n` cannot match `\r\n\r\n` because the `\r` between the two
# newlines is neither a space nor a tab. Without it the entire heading feature
# silently disappeared on CRLF input: no headings, no blank-line sentence
# boundary, straight back to pre-fix behaviour with nothing in the log.
# src/tts_normalizer.py writes the same idea as `(?=\r?\n[ \t]*\r?\n)`, and
# the comment above it warns about exactly this input.
#
# Every parser keeps blank lines between paragraphs and around headings.
_BLANK_LINE_RE = re.compile(r"\r?\n[ \t]*\r?\n\s*")

# Closing wrappers that can sit AFTER a sentence terminator. Mirrors
# `_TRAILING_WRAP` in the runner's `_seam_kind`, which already looks through
# these for the very same question.
_TRAILING_WRAP = "\"'»”’)]}"

# A run of this many heading-shaped blocks in a row is a LIST, not a stack of
# titles. a run of short list items is three short capitalised
# unterminated blocks, indistinguishable from three headings, and giving each
# 900 ms on both sides reads a four-item list with nearly two seconds of dead
# air between items. Two in a row stays allowed: a chapter number above its
# title is a real and common shape.
_MAX_CONSECUTIVE_HEADINGS = 2

# A heading is short. Longer than this and it is prose, whatever it looks
# like — an unpunctuated line of 200 characters is a parser artifact or a
# run-on, not a section title.
HEADING_MAX_CHARS = 80


def looks_like_heading(text: str) -> bool:
    """True when a RAW, blank-line-delimited block is a heading.

    Must be applied to the text as the document author wrote it, BEFORE
    ``terminate_paragraphs`` runs. That pass gives every paragraph-final line
    a full stop so the sentence splitter stops gluing headings to the body,
    and in doing so it erases the one reliable difference between a heading
    and a one-sentence paragraph: the heading never carried a terminator of
    its own. Run this after normalization and a title and a one-sentence paragraph are indistinguishable, and every short paragraph in the book
    earns a section-break pause.

    Conservative on purpose. A false positive drops a long silence into the
    middle of prose, which is worse than the missing pause it was meant to fix.

    No attempt is made to work out heading LEVEL. Chapter, section and
    subsection are not distinguishable from shape in the documents this app is
    handed, and guessing wrong is worse than treating them alike: two tiers
    are what a listener actually needs to hear.
    """
    stripped = text.strip()
    if not stripped or len(stripped) > HEADING_MAX_CHARS:
        return False
    if "\n" in stripped:            # more than one line: a paragraph
        return False
    if not any(c.isalpha() for c in stripped):
        return False
    # Must OPEN like a title: a capital, or its own number ("6. Esineoikeus").
    first = stripped[0]
    if not (first.isupper() or first.isdigit()):
        return False
    # And must CLOSE without a terminator. This is the whole signal.
    #
    # Look through a closing quote or bracket first. Without that, a line of
    # dialogue — Hän sanoi: "Ei koskaan." — reads as unterminated because its
    # final character is the quote mark, and every such sentence in the book
    # becomes a heading.
    closed = stripped.rstrip(_TRAILING_WRAP).rstrip()
    if not closed:
        return False
    return closed[-1] not in _SENTENCE_END and closed[-1] not in {
        ",", ";", ":", "—", "–",
    }


def _split_sentences(text: str) -> list[str]:
    """Split text into sentences, preserving punctuation.

    A BLANK LINE is a hard boundary, applied before any punctuation analysis.
    Without it a heading merges into the sentence that follows it: a chapter
    opening came out as the single unit ``"<chapter title>\\n\\n<first body
    sentence>."`` and was synthesized as one continuous utterance. There was no seam to put a pause at, so the narrator read the
    title and ran straight on into the body with nothing to mark the change —
    reported from the field as the reason a listener cannot tell where a new
    chapter begins.

    Within a block, the punctuation rules below are unchanged. They handle
    the hard cases that a naive split-on-period-loses-to:
      * Abbreviations ("esim.", "ks.", "Mr.", "Dr.") — period does not end
        the sentence.
      * Numbered items and decimals ("1100-luvun", "5.2", "I.") — period
        followed by a digit or letter on the same token is not a sentence end.
      * Ellipsis ("...") — treated as a single terminator, not three.
      * A period is only a real sentence end when followed by whitespace and
        then an uppercase letter, digit-uppercase combination, or end of text.
    """
    if not text:
        return []

    # Blank lines first, then punctuation within each block.
    blocks = split_into_blocks(text)
    if len(blocks) > 1:
        out: list[str] = []
        for block in blocks:
            out.extend(_split_sentences_in_block(block))
        return out
    return _split_sentences_in_block(text)


_OPENERS = frozenset("\"'«»„“”‘’([")


def _after_wrap(text: str, i: int) -> int:
    """Index after the closing quotes and brackets that start at *i*."""
    while i < len(text) and text[i] in _TRAILING_WRAP:
        i += 1
    return i


def _split_sentences_in_block(text: str) -> list[str]:
    """Punctuation-based sentence split within one blank-line-delimited block."""
    if not text:
        return []

    sentences: list[str] = []
    n = len(text)
    start = 0
    i = 0
    while i < n:
        char = text[i]

        # Always treat ! and ? and … and 。 as hard sentence enders when
        # followed by whitespace or end of text.
        if char in {"!", "?", "…", "。"}:
            # Consume repeated punctuation (e.g. "?!").
            while i + 1 < n and text[i + 1] in {"!", "?", "…", "."}:
                i += 1
            end = _after_wrap(text, i + 1)
            # '"Really?" he asked.' is one sentence.
            goes_on = end > i + 1 and text[end:].lstrip()[:1].islower()
            if (end >= n or text[end].isspace()) and not goes_on:
                sentences.append(text[start:end])
                i = end
                # Skip whitespace
                while i < n and text[i].isspace():
                    i += 1
                start = i
                continue

        if char == ".":
            # Handle ellipsis "..."
            if i + 2 < n and text[i + 1] == "." and text[i + 2] == ".":
                i += 3
                if i >= n or text[i].isspace():
                    sentences.append(text[start:i])
                    while i < n and text[i].isspace():
                        i += 1
                    start = i
                    continue
                else:
                    continue

            # Look back at the token immediately before the period.
            token_start = i - 1
            while token_start >= start and not text[token_start].isspace():
                token_start -= 1
            token = text[token_start + 1 : i].lower()

            # Abbreviation?  Don't split.
            if token in _ABBREVIATIONS:
                i += 1
                continue

            # Single letter + period (initial like "H. Pihlajamäki") — don't split.
            if len(token) == 1 and token.isalpha():
                i += 1
                continue

            # Lookahead: is this really the end of a sentence?
            # A real sentence end is "."  followed by whitespace and then
            # an uppercase letter or a digit, or end of text.
            j = _after_wrap(text, i + 1)
            if j >= n:
                sentences.append(text[start:j])
                start = n
                i = n
                break
            if not text[j].isspace():
                # e.g. "5.2" or "google.com" — not a sentence end.
                i += 1
                continue
            # Skip whitespace to find the next non-space character.
            k = j
            while k < n and text[k].isspace():
                k += 1
            if k >= n:
                sentences.append(text[start:j])
                start = n
                i = n
                break
            # Accept if next char starts a new sentence-like token.
            opening = text[k].isupper() or text[k].isdigit() or text[k] in _OPENERS
            if not opening and text[k] in "-–—":  # "– Tule sisään."
                opening = text[k + 1:k + 4].strip()[:1].isupper()
            if opening:
                sentences.append(text[start:j])
                i = k
                start = k
                continue
            # Otherwise (lowercase continuation) treat as inline period.
            i += 1
            continue

        i += 1

    if start < n:
        tail = text[start:]
        if tail.strip():
            sentences.append(tail)

    return sentences


def _force_split(text: str, max_chars: int) -> list[str]:
    """Split a too-long sentence, preferring clause boundaries over bare words.

    A sentence longer than max_chars must be broken, but a mid-phrase break
    puts an audible pause there. Pack clauses (split at commas/semicolons/
    colons/dashes) up to max_chars; only fall back to word boundaries when a
    single clause is itself too long. This keeps the seam — and its pause — at
    a place the listener already expects one.
    """
    clauses = _CLAUSE_BOUNDARY_RE.split(text)
    chunks: list[str] = []
    current = ""
    for clause in clauses:
        clause = clause.strip()
        if not clause:
            continue
        if len(clause) > max_chars:
            if current:
                chunks.append(current)
                current = ""
            chunks.extend(_word_split(clause, max_chars))
            continue
        if len(current) + len(clause) + 1 <= max_chars:
            current = current + " " + clause if current else clause
        else:
            if current:
                chunks.append(current)
            current = clause
    if current:
        chunks.append(current)
    return chunks


def _word_split(text: str, max_chars: int) -> list[str]:
    """Last-resort split on word boundaries (a single clause exceeds max_chars).

    A single token longer than ``max_chars`` (a URL, a long compound word,
    run-together text with no spaces) has no word boundary to break on, so it
    is hard-split into ``max_chars``-sized pieces. Without this the oversized
    token was emitted as one chunk that violated the "each chunk at most
    max_chars" contract — a downstream TTS engine could then choke on it.
    """
    max_chars = max(1, max_chars)  # below 1 the hard split never ends
    words = text.split()
    chunks: list[str] = []
    current = ""
    for word in words:
        if len(current) + len(word) + 1 <= max_chars:
            current = current + " " + word if current else word
        else:
            if current:
                chunks.append(current)
                current = ""
            # Hard-split a single oversized word into max_chars pieces; the
            # final remainder (< max_chars, possibly empty) seeds ``current``
            # so the next word can pack onto it.
            while len(word) > max_chars:
                chunks.append(word[:max_chars])
                word = word[max_chars:]
            current = word
    if current:
        chunks.append(current)
    return chunks


def split_blocks_into_chunks(
    blocks: list[tuple[str, bool]],
    max_chars: int = MAX_CHUNK_CHARS,
    min_chars: int = 0,
    hard_max: int = 0,
) -> tuple[list[str], set[int]]:
    """Chunk pre-classified blocks. Returns ``(chunks, heading_indices)``.

    ``blocks`` is ``[(text, is_heading), ...]`` in document order. The caller
    decides what is a heading, because the evidence is destroyed before this
    point: `terminate_paragraphs` gives every paragraph-final line a full
    stop, after which a bare title and a one-sentence paragraph are the same
    shape.
    Only the RAW text, before that pass, distinguishes them — a heading is the
    one that carried no terminator of its own.

    Consecutive non-heading blocks are still packed together exactly as
    before. Chunking each paragraph independently would strand every short
    paragraph as its own chunk, and Chatterbox rambles for ten seconds on a
    tiny input — the failure `_merge_short_chunks` exists to prevent. Only a
    heading forces a boundary.
    """
    chunks: list[str] = []
    heading_indices: set[int] = set()
    pending: list[str] = []

    def _flush() -> None:
        if not pending:
            return
        # Re-joined with the blank line so the sentence splitter still sees
        # the paragraph structure inside this run of blocks.
        joined = "\n\n".join(pending)
        chunks.extend(split_text_into_chunks(joined, max_chars, min_chars,
                                             hard_max))
        pending.clear()

    for text, is_heading in blocks:
        text = text.strip()
        if not text:
            continue
        if is_heading:
            _flush()
            heading_indices.add(len(chunks))
            chunks.append(text)
        else:
            pending.append(text)
    _flush()
    return chunks, heading_indices


def classify_heading_blocks(blocks: list[str]) -> list[bool]:
    """Decide which of ``blocks`` are headings, using their neighbours.

    Shape alone cannot tell a heading from a list item: a list item is short,
    capitalised and unterminated exactly like a title is. What
    separates them is that titles do not come in runs. A stretch of three or
    more heading-shaped blocks is a list, a table of contents, or an index,
    and none of them wants a section-break pause between every entry.

    Two in a row survives on purpose, because a chapter number above its title
    is an ordinary way to write one.
    """
    shaped = [looks_like_heading(b) for b in blocks]
    out = list(shaped)
    run_start = None
    for i, is_shaped in enumerate(shaped + [False]):
        if is_shaped:
            if run_start is None:
                run_start = i
            continue
        if run_start is not None and i - run_start > _MAX_CONSECUTIVE_HEADINGS:
            for j in range(run_start, i):
                out[j] = False
        run_start = None
    return out


def split_into_blocks(text: str) -> list[str]:
    """Split on blank lines. Blank lines survive normalization, so block
    indices line up between the raw and the normalized text."""
    return [b.strip() for b in _BLANK_LINE_RE.split(text) if b.strip()]
