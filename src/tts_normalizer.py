"""Language-aware text normalization dispatcher.

Single entry point for all TTS text normalization. Routes to the
per-language module based on the ``lang`` argument and never lets
Finnish rules touch English text or vice versa.

Why this module exists: a previous bug had
``scripts/generate_chatterbox_audiobook.py`` calling the Finnish
normalizer unconditionally on every run, including ``--language en``
runs. Roman numerals got expanded as Finnish ordinals, numbers got
case-inflected, loanwords got respelled. The fix is structural —
every caller goes through ``normalize_text(text, lang)`` and each
backend raises ``LanguageMismatchError`` if invoked with the wrong
language. Cross-contamination becomes architecturally impossible.
"""

from __future__ import annotations

import re

SUPPORTED_LANGS: tuple[str, ...] = ("fi", "en")

# A line that ends a paragraph without terminal punctuation — in practice a
# heading. Reported by a listener, not by any automated check: after the
# title, "the beef starts with no pause".
#
# A blank line means nothing to the synth. The sentence splitter breaks on
# terminal punctuation, so an unpunctuated heading is not a sentence end and
# gets glued to the first line of the body inside one chunk, where no
# inter-chunk gap can reach it. The model then reads title and opening
# sentence as one breath.
#
# A period is the cue the model does respond to, and it is how a human reads
# a heading aloud anyway. Only lines ending in a letter or digit qualify:
# a heading already ending in `.`, `:`, `?` or `!` has its cue, and one
# ending in a comma is a continuation rather than a heading.
# `\r` is allowed either side of the line end. Every caller today reads
# in text mode, where Python normalizes CRLF to LF before this ever runs,
# so the plain form would work — but the corpus files on disk ARE CRLF,
# and one caller opening with newline='' would silently lose the fix
# without failing anything.
_UNPUNCTUATED_PARAGRAPH_END_RE = re.compile(
    r"(?m)(?<=[^\W_])[ \t]*(?=\r?\n[ \t]*\r?\n)",
)


def terminate_paragraphs(text: str) -> str:
    """Give an unpunctuated paragraph-final line a sentence terminator.

    Runs before the language backends so every later pass — sentence
    splitting, chunking, seam-gap selection — sees the heading as the
    sentence it is read as.
    """
    if not text:
        return text
    return _UNPUNCTUATED_PARAGRAPH_END_RE.sub(".", text)


# An invisible hint that a word may be divided here.
_SOFT_HYPHEN_RE = re.compile(r"\u00ad\s*\n?\s*")
# A hyphen (ASCII, U+2010 or U+2011) at a line end, and the next line's word.
_LINE_END_HYPHEN_RE = re.compile(
    r"([^\W_])[-\u2010\u2011][ \t]*\r?\n[ \t]*([^\W_]+)")
# "suomen-\nja ruotsinkielinen": the first half of a pair, not a divided word.
_PAIR_WORDS = frozenset(
    "ja tai eli sekä and or och eller und oder".split())


def fix_hyphenation(text: str) -> str:
    """Put together the words that were divided at a line end."""

    def join(m: re.Match[str]) -> str:
        before, word = m[1], m[2]
        if word in _PAIR_WORDS:
            return f"{before}- {word}"
        if before.isalpha() and word[0].islower():
            return before + word
        return f"{before}-{word}"  # "1200-luvulla", "Austro-Hungarian"

    return _LINE_END_HYPHEN_RE.sub(join, _SOFT_HYPHEN_RE.sub("", text))


# Invisible zero-width / formatting characters that carry no spoken content
# but routinely sneak out of PDFs/EPUBs/DOCX: zero-width space, ZW non-joiner,
# ZW joiner, word joiner, and the BOM / ZW no-break space. Left in, they split
# a word for the chunker (a ZWSP between letters) or get read as nothing. Soft
# hyphen (U+00AD) is deliberately NOT here — fix_hyphenation owns it, since
# stripping it needs the line-join semantics. Written with \u escapes so the
# source stays readable (these glyphs are invisible). Dropped outright.
_ZERO_WIDTH_RE = re.compile("[​‌‍⁠﻿]")

# Every Unicode space separator (category Zs) EXCEPT the ASCII space: NBSP
# (U+00A0), Ogham space, the en/em/thin/hair/figure family (U+2000-U+200A),
# narrow NBSP, medium-math space, and the ideographic space. Real documents are
# full of these (NBSP especially); the downstream passes only collapse literal
# ASCII spaces, so without this they would survive into the audio text.
_UNICODE_SPACE_RE = re.compile(
    "[   -   　]"
)


def fold_unicode_spaces(text: str) -> str:
    """Fold exotic whitespace to plain ASCII so the rest of the pipeline (and
    the TTS engine) only ever see regular spaces and newlines.

    Runs before the hyphenation and whitespace passes, which assume plain
    spaces/newlines: in ``pdf_parser.clean_text`` for books, and in
    :func:`normalize_text` for pasted text and text files. A small
    set of regex passes (not a per-char ``unicodedata`` loop) keeps it cheap
    on book-length text.
    """
    text = _ZERO_WIDTH_RE.sub("", text)
    text = text.replace("\t", " ")
    # Unicode line (U+2028) and paragraph (U+2029) separators become real
    # newlines so the paragraph-break logic downstream applies to them too.
    text = text.replace(" ", "\n").replace(" ", "\n\n")
    text = _UNICODE_SPACE_RE.sub(" ", text)
    return text


class LanguageMismatchError(ValueError):
    """A per-language normalizer was invoked with the wrong language."""


def normalize_text(
    text: str,
    lang: str,
    *,
    year_shortening: str = "radio",
    drop_citations: bool = True,
) -> str:
    """Dispatch to the per-language normalizer.

    Args:
        text: Input text.
        lang: Language code. Must be one of ``SUPPORTED_LANGS``.
        year_shortening: Forwarded to the Finnish normalizer; ignored
            for English.
        drop_citations: Forwarded to the Finnish normalizer; ignored
            for English.

    Returns:
        Normalized text. For English (phase 1 of the rollout) this
        is currently a pass-through — the English normalizer lands
        in PR 2. The pass-through is the *correct* fallback: an
        unnormalized English read is vastly better than one
        mis-normalized through Finnish rules.

    Raises:
        ValueError: If ``lang`` is not in ``SUPPORTED_LANGS``.
    """
    if not text:
        return text

    lang = lang.lower()

    # Text files and pasted text come here with their line ends.
    text = fix_hyphenation(fold_unicode_spaces(text))

    # Before dispatch: a heading with no terminal punctuation is glued to
    # the body text and read without a pause. See terminate_paragraphs.
    text = terminate_paragraphs(text)

    if lang == "fi":
        from src.tts_normalizer_fi import normalize_finnish_text
        out = normalize_finnish_text(
            text,
            drop_citations=drop_citations,
            year_shortening=year_shortening,
            _lang="fi",
        )
    elif lang == "en":
        from src.tts_normalizer_en import normalize_english_text
        out = normalize_english_text(text, _lang="en")
    else:
        raise ValueError(
            f"Unsupported lang {lang!r}; expected one of {SUPPORTED_LANGS}."
        )

    # Final gate — applied here rather than inside each backend so that a
    # language module cannot forget it. Any Unicode symbol still standing
    # after normalization is one the synth cannot phonemize: English drops
    # it silently and mis-narrates the sentence, Finnish early-stops and
    # loses the rest of the chunk. See src/tts_symbols.py.
    from src.tts_symbols import strip_unspeakable
    return strip_unspeakable(out, lang)
