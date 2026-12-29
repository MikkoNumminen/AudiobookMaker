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
import unicodedata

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
# A hyphen at a line end, the word before it and the word after it.
_LINE_END_HYPHEN_RE = re.compile(
    r"([^\W_]+)[-\u2010\u2011][ \t]*\r?\n[ \t]*([^\W_]+)")
# "suomen-\nja ruotsinkielinen": the first half of a pair, not a divided word.
_PAIR_WORDS = frozenset("eli sekä och eller und oder".split())
# "opetta-ja" is one word, "maa- ja metsätalous" is a pair.
_PAIR_PREFIXES = frozenset("""
    ala alku ali elinkeino etelä ilta itä kala kesä keski kevät kieli kone
    koti kulttuuri kunta liha liikunta loppu lähi länsi maa maito metsä osto
    paperi perus pohja päivä puu sisä sosiaali syksy sähkö talvi tele tie
    tieto tuki tuonti tutkimus työ ulko vesi vienti vilja yhteis ylä yli yö
""".split())
_WEEKDAY_STEMS = frozenset("maanan tiis tors perjan lauan sunnun".split())
# The hyphen belongs to the word after these.
_KEPT_HYPHEN_AFTER = frozenset("""
    tv cd dvd pc atk wc well twenty thirty forty fifty sixty seventy eighty
    ninety
""".split())


def fix_hyphenation(text: str) -> str:
    """Put together the words that were divided at a line end."""
    words: set[str] = set()

    def occurs(word: str) -> bool:
        if not words:
            words.update(re.findall(r"[^\W_]+(?:-[^\W_]+)*", text.lower()))
        return word.lower() in words

    def join(m: re.Match[str]) -> str:
        before, word = m[1], m[2]
        low, joined, hyphened = before.lower(), before + word, f"{before}-{word}"
        pair = f"{before}- {word}"
        if word in _PAIR_WORDS:
            return pair
        if word in ("ja", "tai", "and", "or") and not occurs(joined):
            if word == "ja" and (low in _PAIR_PREFIXES or low[-1] == "s"
                                 or low[-1] == "n" and low != "lin"):
                return pair
            if word == "tai" and low not in _WEEKDAY_STEMS:
                return pair
            # "short-\nand long-term"
            if word in ("and", "or") and re.match(
                    r"\s+[^\W_]+-[^\W_]", text[m.end():m.end() + 40]):
                return pair
        if not (before[-1].isalpha() and word[0].islower()):
            return hyphened  # "1200-luvulla", "Austro-Hungarian"
        if (before[-1].isupper() or len(before) == 1  # "EU-maat", "x-akseli"
                or low in _KEPT_HYPHEN_AFTER
                or low[-1] == word[0] and word[0] in "aeiouyäö"  # "linja-auto"
                or low in ("in", "of", "to", "the") and text[:m.start()].endswith("-")
                or occurs(hyphened) and not occurs(joined)):
            return hyphened
        return joined

    # Some programs store the hyphen of "1939-1945" as a hint.
    text = re.sub("(?<=\\d)\u00ad(?=\\d)", "-", text)
    return _LINE_END_HYPHEN_RE.sub(join, _SOFT_HYPHEN_RE.sub("", text))


# What starts a new item or a new speaker, never the rest of a sentence.
_ITEM_START_RE = re.compile(
    r"[-*\u2013\u2014]\s|[\u2022\u00b7\u25aa\u25cf\u25cb\u25e6\u204e\ue000-\uf8ff]|\d{1,3}[.)]\s+(?![a-zäöå])")
# The word goes on in the next line.
_DIVIDED_RE = re.compile("[^\\W\\d_][-\u00ad]$")
_SENTENCE_DONE_RE = re.compile(r"[.!?:;\u2026][\"'\u201d\u2019\u00bb)\]]*$")
_LONGEST_WRAP = 120
_SHORTEST_WRAP = 30


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip())


def _join_wrapped_block(
    lines: list[str], usual: int, all_wrapped: bool,
) -> list[str]:
    """Join the lines of one block that were broken only to fit a width.

    *usual* is the usual line length of the whole text. *all_wrapped* says
    that the text as a whole was broken at that length.
    """
    if len(lines) < 2:
        return lines
    longest = max(map(len, lines))
    width = max(longest, usual) if len(lines) < 4 else longest
    # A program that wraps text breaks a line when the next word does not fit.
    full = [
        len(line) + 1 + len(after.split(None, 1)[0]) > width
        for line, after in zip(lines, lines[1:])
    ]
    fits = _SHORTEST_WRAP <= width <= _LONGEST_WRAP
    # A title may stand right above the paragraph.
    body = full[1:] if len(full) > 1 and len(lines[0]) < 0.7 * width else full
    wrapped = all_wrapped or sum(body) >= 0.7 * len(body)
    has_items = any(_ITEM_START_RE.match(line.lstrip()) for line in lines)
    margin = min(map(_indent, lines))
    out = [lines[0]]
    for is_full, raw in zip(full, lines[1:]):
        line = raw.lstrip()
        if _DIVIDED_RE.search(out[-1]):
            out.append(line)  # fix_hyphenation needs this line break
            continue
        # Outside a list, a line further in than the others opens a paragraph.
        new_paragraph = _ITEM_START_RE.match(line) or (
            _indent(raw) > margin and not has_items)
        unwrap = fits and is_full and (wrapped or line[0].islower())
        # Even in a short text "5." and "joulukuuta" belong together.
        split_number = (re.search(r"\d[.%]?$", out[-1])
                        and re.match(r"[a-zäöå%°\u20ac]", line))
        if (unwrap or split_number) and not new_paragraph:
            out[-1] += " " + line
        else:
            out.append(line)
    return out


def _unwrap_lines(text: str) -> str:
    """Keep only the line breaks that the writer made."""
    lines = [line.rstrip() for line in text.split("\n")]
    lengths = sorted(len(line) for line in lines if line)
    if not lengths:
        return text
    usual = lengths[int(0.9 * (len(lengths) - 1))]
    near = sum(0.85 * usual <= length <= usual + 5 for length in lengths)
    all_wrapped = usual >= 50 and near >= 0.4 * len(lengths)
    out: list[str] = []
    block: list[str] = []
    for line in [*lines, ""]:
        if line:
            block.append(line)
            continue
        out += _join_wrapped_block(block, usual, all_wrapped)
        out.append("")
        block = []
    out.pop()
    # A word processor saves every paragraph as one long line, without blank
    # lines between them. Some books only indent their paragraphs.
    # In wrapped text only the joined lines are that long. There, a line that
    # is about full and does not end a sentence goes on.
    if (all(out) and max(map(len, out)) > _LONGEST_WRAP
            and not (all_wrapped and usual <= _LONGEST_WRAP)):
        def goes_on(before: str, line: str) -> bool:
            return (line.lstrip()[0].islower() or bool(_DIVIDED_RE.search(before))
                    or not (line.lstrip()[0].isupper() and len(line) > _LONGEST_WRAP
                            and len(before) <= _LONGEST_WRAP)
                    and usual >= 50 and len(before) > 0.6 * min(usual, 90)
                    and not _SENTENCE_DONE_RE.search(before))

        return out[0] + "".join(
            ("\n" if goes_on(before, line) else "\n\n") + line
            for before, line in zip(out, out[1:]))
    return "\n".join(out)


def prepare_raw_text(text: str) -> str:
    """The text of any source in the one form the later rules expect.

    Composed letters, plain spaces, hyphens and line ends, no drawn lines, no
    words divided at a line end, and a line break only where the writer made
    one. PDF, EPUB and Word text is in this form already; text files and
    pasted text are not. Applying it twice changes nothing, so the runner can
    find its paragraphs again in the normalized text.
    """
    text = unicodedata.normalize("NFC", text)
    text = re.sub(r"\r\n|[\r\f\v]", "\n", text)
    text = fold_unicode_spaces(text)
    from src.tts_symbols import RULE_LINE_RE
    for _ in range(5):
        before = text
        # The lines first: a word put together makes one line of two, and the
        # width of the text could not be seen any more.
        text = RULE_LINE_RE.sub("", text)
        if "\n" in text:
            text = _unwrap_lines(text)
        text = fix_hyphenation(text)
        if text == before:
            break
    return text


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
    text = re.sub("[\u2010\u2011\u2012]", "-", text)  # other hyphens
    # Unicode line (U+2028) and paragraph (U+2029) separators become real
    # newlines so the paragraph-break logic downstream applies to them too.
    text = text.replace(" ", "\n").replace(" ", "\n\n")
    text = _UNICODE_SPACE_RE.sub(" ", text)
    return text


# "a 500ft2 flat", but "6ft2" is a height
_TYPED_POWER_RE = re.compile(
    r"(?<=\d)(?!(?<![\d.,]\d)ft[23])(\s?(?:(?:\w{1,3}/)?(?:[kcdm]?m|ft|mi|yd|in)|\w{1,3}/s))([23])"
    r"(?![\w-]|[.,]\d)")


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

    text = prepare_raw_text(text)
    text = text.replace("+/-", "\u00b1")
    text = re.sub(r"(?<=\d)(\s?)\u00ba(?=\s?[CF]\b)", "\\1\u00b0", text)
    if lang == "fi":  # "p < .05"
        text = re.sub(r"(?<![^\s(<>=~$\u20ac\u00a3-])\.(?=\d)", "0,", text)
    # "500 km2", typed without the raised figure.
    text = _TYPED_POWER_RE.sub(
        lambda m: m[1] + {"2": "\u00b2", "3": "\u00b3"}[m[2]], text)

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
