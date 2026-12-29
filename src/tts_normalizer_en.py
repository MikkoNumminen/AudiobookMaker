"""English text normalizer for TTS audiobook synthesis.

Phase 1 passes (A–K):
    A. Metadata strip — ISBN, DOI, copyright/CC license parens
    B. Whitespace/quote cleanup — smart quotes, NBSP, ellipsis, TOC dot leaders
    C. Abbreviations — Mr./Dr./St./vs./etc./i.e./e.g./a.m./p.m./No./Vol./Ch./pp./p.
    D. Roman numerals in context — Chapter IV, Louis XIV (whitelist-guarded)
    E. Ordinal digit forms — 1st, 2nd, 21st via num2words
    F. Years — 1917 → "nineteen seventeen", 1920s → "nineteen twenties"
    G. Cardinal integers — bare numbers via num2words
    H. Decimals — 3.14 → "three point one four"
    I. Fractions — 1/2 → "one half", 3/4 → "three quarters"
    J. Sentence-terminal period normalisation
    K. Final whitespace collapse

Design notes
------------
- The rules are inspired by NVIDIA NeMo's English text-processing
  grammars (Apache 2.0, https://github.com/NVIDIA/NeMo-text-processing).
  Reimplemented in plain Python — no `pynini`, no FST runtime, no NeMo
  dependency.
- The only external dep is `num2words`, which is already required by the
  Finnish normalizer. If `num2words` is missing the function returns
  text unchanged (graceful degradation, mirroring `tts_normalizer_fi`).
- Phase 2 will add currency, units, dates, telephone, URLs, acronyms.
- The `_lang` kwarg + LanguageMismatchError pattern matches
  `tts_normalizer_fi` exactly so the dispatcher can guard both modules
  identically.
"""

from __future__ import annotations

import functools
import re

from src._en_pass_t_typed import (
    AMOUNT,
    MONTH,
    _pass_t_typed_numbers,
    plural_word,
)
from src.tts_symbols import drop_page_numbers, expand_symbols

# NOTE: _pass_o_dates is imported lazily inside normalize_english_text()
# below to avoid a circular import — _en_pass_o_dates itself imports
# _cardinal_word / _ordinal_word / _year_to_words from this module.

_MY_LANG = "en"


# ---------------------------------------------------------------------------
# Pass A — metadata strip
# ---------------------------------------------------------------------------

# Bare ISBN-13 / ISBN-10 patterns frequently embedded in front matter.
_EN_ISBN_RE = re.compile(
    r"\bISBN(?:-1[03])?:?\s*[\d\-Xx ]{10,17}\b"
)

# DOI patterns: "doi:10.xxxx/..." or "https://doi.org/..."
_EN_DOI_RE = re.compile(
    r"\b(?:doi:|https?://(?:dx\.)?doi\.org/)[\w./()-]+",
    flags=re.IGNORECASE,
)

# Copyright / Creative Commons / All rights reserved noise lines.
# A line of its own goes as a whole. In a PDF the text of the next page may
# follow on the same line, so there only the year and a few names go.
_EN_YEARS = r"©\s*\d{4}(?:\s?[-\u2013,]\s?\d{4})*"
_EN_COPYRIGHT_RE = re.compile(
    rf"^[ \t]*{_EN_YEARS}(?![^.\n]*(?:\b[a-z]+ ){{3}})[^.\n]{{0,90}}\.?[ \t]*$"
    rf"|{_EN_YEARS}(?:,?[ \t]+(?:by|and|of|the|&|[A-Z][\w'()&-]*)(?![\w'])){{0,5}}",
    flags=re.MULTILINE,
)
_EN_CC_LICENSE_RE = re.compile(
    r"\bCC[ -]BY(?:-[A-Z]{2})*(?:[ -]\d(?:\.\d)?)?\b",
)
_EN_ALL_RIGHTS_RE = re.compile(
    r"\bAll rights reserved\.?",
    flags=re.IGNORECASE,
)


def _pass_a_metadata_strip(text: str) -> str:
    text = _EN_ISBN_RE.sub("", text)
    text = _EN_DOI_RE.sub("", text)
    text = _EN_COPYRIGHT_RE.sub("", text)
    text = _EN_CC_LICENSE_RE.sub("", text)
    text = _EN_ALL_RIGHTS_RE.sub("", text)
    return text


# ---------------------------------------------------------------------------
# Pass B — whitespace and quote cleanup
# ---------------------------------------------------------------------------

# Smart-quote → ASCII (TTS engines often mispronounce typographic quotes).
_SMART_QUOTES = {
    "\u2018": "'",  # left single
    "\u2019": "'",  # right single (also apostrophe)
    "\u201c": '"',  # left double
    "\u201d": '"',  # right double
    "\u2013": "-",  # en dash
    # The em dash becomes a spaced hyphen after the ranges, which must see that
    # it is no "to": "in 1998—20 years earlier", "On June 6—20 years after".
    "\u00a0": " ",  # NBSP
}
_EN_EM_DASH_RE = re.compile(r"[ \t]*\u2014[ \t]*")

# "don´t", typed on a Nordic keyboard.
_EN_ACCENT_APOSTROPHE_RE = re.compile(
    r"(?<=[A-Za-z])[\u00b4`\u02bc](?=[A-Za-z])")
# Two hyphens are the typewriter's dash; a line of them is not one.
_EN_TYPED_DASH_RE = re.compile(r"(?<=[^\s-])\s?-{2,3}\s?(?=[^\s-])")

# 3+ ASCII periods surrounded by whitespace → Unicode ellipsis (cleaner
# break for the chunker; matches the FI Pass J1 convention).
_EN_ELLIPSIS_RE = re.compile(r"\.{3,}")


def _pass_b_whitespace_quotes(text: str) -> str:
    for src, dst in _SMART_QUOTES.items():
        text = text.replace(src, dst)
    text = _EN_EM_DASH_RE.sub(" \u2014 ", text)
    text = _EN_ACCENT_APOSTROPHE_RE.sub("'", text)
    text = _EN_TYPED_DASH_RE.sub(" \u2014 ", text)
    text = _EN_YEARS_DASH_RE.sub(
        lambda m: f"{m[1]}-{m[2]}" if m[1] < m[2] else m[0], text)
    text = drop_page_numbers(text, "")
    text = _EN_ELLIPSIS_RE.sub("\u2026", text)
    return text


# ---------------------------------------------------------------------------
# Pass C — abbreviations
# ---------------------------------------------------------------------------

# Order matters: longer/more-specific patterns first so "U.S.A." doesn't get
# half-matched by "U.S.". The table itself lives in data/en_abbreviations.yaml
# so non-developers can curate the lexicon without editing Python. The lookup
# is applied with word-boundary regex.
@functools.lru_cache(maxsize=1)
def _load_abbreviations() -> list[tuple[str, str]]:
    from src._yaml_data import load_yaml
    raw = load_yaml("en_abbreviations")
    if not raw:
        return []
    return [(str(pair[0]), str(pair[1])) for pair in raw]

# St. is context-dependent: "St. Peter" → Saint, "Main St." → Street.
# Heuristic: "St." followed by a capitalized name → Saint; otherwise Street.
_EN_ST_SAINT_RE = re.compile(r"\bSt\.[ \t]+(?=[A-Z][a-zA-Z]+)")
_EN_ST_STREET_RE = re.compile(r"\bSt\.(?!\s+[A-Z])")
# A name in front makes it a street or a drive. The listed words also stand
# in front of a doctor or a saint.
_EN_ROAD_RE = re.compile(
    r"\b(?!(?:The|A|In|At|On|To|From|Of|And|But|Near|By|With|For|Is|Was|When|Pope"
    r"|Then|So|If|As|Mr|Mrs|Ms|Yes|No|Dear|Thank|Ask|Call|See|Sir|Old|New)\b)"
    r"([A-Z][a-z]+|\d+(?:st|nd|rd|th))[ \t]+(St|Dr)\.(?=(\s+[A-Z])?)")
_EN_HOUSE_NUMBER_RE = re.compile(r"\b\d+[A-Za-z]?\s+(?:[A-Z][a-z]*\.?\s+)?$")
# "Has Dr. van Dyke arrived?", "After Dr. and Mrs. Smith left"
_EN_NAME_NEXT_RE = re.compile(
    r"\s+(?:and\s+(?:Mr|Mrs|Ms|Miss)\b"
    r"|(?:von|van|de|der|den|la|le|di|du|da)\s+(?:de[rn]?\s+|la\s+)?[A-Z])")


# Read only in front of a number.
_NUMBERED_ABBREVIATIONS = frozenset({
    "No.", "no.", "Nos.", "nos.", "Vol.", "vol.", "Ch.", "ch.", "Fig.",
    "fig.", "Figs.", "figs.", "Eq.", "eq.", "Sec.", "sec.", "p.", "pp.",
})
# These may end a sentence, whose full stop has to stay. After the names and
# titles a capital is no proof, so there a typical first word is needed.
_ENDS_BEFORE_CAPITAL = frozenset({"etc.", "a.m.", "p.m.", "A.M.", "P.M."})
_EN_STARTER = (
    r"(?:He|She|It|They|We|You|I(?!\.)|A(?!\.)|An|The|This|That|These|Those|There|Then"
    r"|But|And|So|If|In|On|At|As|After|Before|When|While|What|Why|How|His"
    r"|Her|Their|Its|My|Our|No|Yes|Now|Not|One|For|From)\b")
_EN_END_RE = re.compile(r"[\"')]*(?:\s*$|[ \t]*\n)")
_EN_CAPITAL_NEXT_RE = re.compile(r"[\"')]*\s+[\"'(]?[A-Z]")
_EN_STARTER_NEXT_RE = re.compile(r"[\"')]*\s+[\"'(]?" + _EN_STARTER)
# A name follows these, or the other half of a comparison: never a new sentence.
_EN_TITLES = frozenset({
    "Mr.", "Mrs.", "Ms.", "Dr.", "Prof.", "Rev.", "Hon.", "Mt.", "Ft.",
    "Capt.", "Lt.", "Col.", "Gen.", "Sgt.", "Maj.", "Cpl.", "Pvt.", "Cmdr.",
    "Adm.", "Gov.", "Sen.", "Rep.", "Pres.", "MR.", "MRS.", "DR.",
})
_NEVER_LAST = _EN_TITLES | {"vs.", "e.g.", "i.e.", "cf.", "viz."}
# Words themselves in small letters, "col. 2" and "Gen. 1:1".
_TITLES_BEFORE_NAMES = _EN_TITLES - {
    "Mr.", "Mrs.", "Ms.", "Dr.", "Prof.", "Mt.", "Ft."}
# Front matter is numbered in small Roman numerals.
_SMALL_ROMAN = (
    r"(?:(?=[ivxl]{2,}\b)(?:xl|l?x{0,3})(?:ix|iv|v?i{0,3})|[ivx])(?![\w'.])")
_EN_SMALL_ROMAN_RE = re.compile(
    rf"\b(pages?|volume|chapter) ({_SMALL_ROMAN})(?:\s?-\s?({_SMALL_ROMAN}))?")
_EN_COMPANY_RE = re.compile(r"(\b[A-Z][\w.-]+|&|\band) Co\.(?!\w)")
_EN_INITIALS_RE = re.compile(r"\b(?:[A-Z]\.){3,}")


def _ends_sentence(text: str, end: int, abbr: str) -> bool:
    rest = text[end:end + 40]
    if abbr in _NEVER_LAST:
        return not rest.strip("\"') \n")
    pattern = (_EN_CAPITAL_NEXT_RE if abbr in _ENDS_BEFORE_CAPITAL
               else _EN_STARTER_NEXT_RE)
    return bool(_EN_END_RE.match(rest) or pattern.match(rest))


@functools.lru_cache(maxsize=None)
def _get_abbrev_re(abbr: str) -> re.Pattern[str]:
    """Match an abbreviation as a whole token, never as a word's tail.

    A dotted abbreviation used to be matched by its literal text alone.
    The trailing period ends the match, but nothing anchored the START,
    so ``p.`` matched the last two characters of any word ending in p:
    ``gap.`` was narrated as "gapage", and ``wake up.`` as "wake upage".
    Every English word ending in p before a sentence period was corrupted
    — gap, map, cap, top, step, group, trip, stop, help, ship.

    Found by transcribing the audio. No duration check can see this: the
    replacement is about as long as the original, so the chunk stays a
    perfectly normal length while saying a word that does not exist.

    The leading ``\\b`` is conditional because it only means "start of a
    word" in front of a word character. Every entry in the table is
    alphanumeric-initial today; the guard keeps a future symbol-initial
    entry from silently matching nothing.
    """
    lead = r"\b" if abbr[:1].isalnum() else ""
    if abbr in _NUMBERED_ABBREVIATIONS:
        # "No." is an answer unless a number follows it.
        follows = r"\(?\d|[IVXLC]{2,}\b|[VX]\b"
        if abbr[0].isupper() and abbr not in {"No.", "Nos."}:
            follows += r"|[A-HJ-Z]\b(?!')"  # "Fig. A", but "a fig. A bird"
        if abbr in {"Vol.", "Ch.", "Sec."}:  # not "In Vol. I he explains"
            follows += r"|I\b(?!'|\s+[a-z])"
        if abbr in {"p.", "pp.", "vol.", "ch.", "Vol.", "Ch."}:
            follows += "|" + _SMALL_ROMAN
        if abbr == "sec.":  # "30 sec." is a time
            lead = r"(?<!\d)(?<!\d\s)\b"
        # The number may stand on the next line, but not in the next paragraph
        # or list item. An answer may end a line.
        gap = r"[ \t]*" if abbr.lower() in {"no.", "nos."} else (
            r"[ \t]*(?:\n(?!\s*\n|\s*\d+[.)]\s)[ \t]*)?")
        return re.compile(rf"{lead}{re.escape(abbr)}{gap}(?={follows})")
    if abbr in _TITLES_BEFORE_NAMES:
        return re.compile(lead + re.escape(abbr) + r"(?=\s+[A-Z])")
    if abbr.endswith("."):
        # Not the start of a longer one: "U.S." in "U.S.S.R.".
        return re.compile(lead + re.escape(abbr) + r"(?![A-Za-z])")
    return re.compile(lead + re.escape(abbr) + r"\b")


# "The answer was no. 12 people had died."
_EN_ANSWER_RE = re.compile(
    r"\b(?:was|is|said|says?|answer(?:ed)?|vote[ds]?|voting|ruled|whispered"
    r"|replied|repeated|shouted|(?:his|her|their|my|your|the) heads?"
    r"|(?:told|asked) \w+)\s$", re.IGNORECASE)
# "vol. 3, no. 2", but "Oh, no. 12 of them"
_EN_REFERENCE_RE = re.compile(
    r"(?:\d[a-z]?|\b[IVXLC]+|\b(?:op|ser|vol|major|minor)\.?),\s$")
_EN_LATER_RE = re.compile(
    r"\d+\s+(?:second|minute|hour|day|week|month|year)s?\s+(?:later|ago|passed)\b")


def _is_answer(before: str, after: str) -> bool:
    """Is "no." the word no at the end of a sentence?"""
    return bool(
        _EN_ANSWER_RE.search(before) or _EN_LATER_RE.match(after)
        or re.search(r",\s$", before) and not _EN_REFERENCE_RE.search(before))


def _expand_abbreviation(text: str, abbr: str, expansion: str) -> str:
    def _expand(m: re.Match[str]) -> str:
        if abbr == "no." and _is_answer(
                text[max(0, m.start() - 24):m.start()],
                text[m.end():m.end() + 24]):
            return m.group(0)
        if abbr in _NUMBERED_ABBREVIATIONS:
            return expansion + " "
        if abbr.endswith(".") and _ends_sentence(text, m.end(), abbr):
            return expansion + "."
        return expansion

    return _get_abbrev_re(abbr).sub(_expand, text)


def _pass_c_abbreviations(text: str) -> str:
    # Saint/Street disambiguation first so it doesn't fight later passes.
    source = text

    def _road(m: re.Match[str]) -> str:
        name, kind, capital_next = m.groups()
        if capital_next and re.fullmatch(MONTH, name):
            return m.group(0)  # "On 3 May Dr. Smith arrived"
        if _EN_NAME_NEXT_RE.match(source, m.end()):
            return m.group(0)
        # "In 1980 Mount St. Helens erupted": the year is no house number.
        if capital_next and name in {"Mount", "Port", "Fort", "East"} and re.search(
                r"\b(?:1\d{3}|20\d{2})\s+$", source[max(0, m.start() - 8):m.start()]):
            return m.group(0)
        ends = _ends_sentence(source, m.end(), "")
        if capital_next and not ends and not _EN_HOUSE_NUMBER_RE.search(
                source[max(0, m.start() - 24):m.start()]):
            return m.group(0)  # "Visit St. Peter's", "Meet Dr. Smith"
        word = "Street" if kind == "St" else "Drive"
        return f"{name} {word}{'.' if ends else ''}"

    text = _EN_ROAD_RE.sub(_road, text)
    text = _EN_ST_SAINT_RE.sub("Saint ", text)
    text = _EN_ST_STREET_RE.sub("Street", text)

    for abbr, expansion in _load_abbreviations():
        if abbr in text:
            text = _expand_abbreviation(text, abbr, expansion)
    source = text
    text = _EN_COMPANY_RE.sub(
        lambda m: f"{m.group(1)} Company"
        + ("." if _ends_sentence(source, m.end(), "") else ""), text)

    def _small_roman(m: re.Match[str]) -> str:
        numbers = [_cardinal_word(_roman_to_int(r) or 0)
                   for r in m.groups()[1:] if r]
        return f"{m.group(1)} {' to '.join(numbers)}"

    text = _EN_SMALL_ROMAN_RE.sub(_small_roman, text)

    # "U.S.S.R.", "J.R.R.": said letter by letter.
    source = text
    return _EN_INITIALS_RE.sub(
        lambda m: m.group(0).replace(".", " ").strip()
        + ("." if _ends_sentence(source, m.end(), "") else ""), text)


# ---------------------------------------------------------------------------
# Pass D — Roman numerals in context
# ---------------------------------------------------------------------------

# Roman → int, returns None on invalid input.
_ROMAN_VALUES = {
    "I": 1, "V": 5, "X": 10, "L": 50,
    "C": 100, "D": 500, "M": 1000,
}


def _roman_to_int(s: str) -> int | None:
    """Convert a Roman numeral string to int. Returns None if invalid."""
    if not s or not all(c in _ROMAN_VALUES for c in s.upper()):
        return None
    s = s.upper()
    total = 0
    prev = 0
    for ch in reversed(s):
        v = _ROMAN_VALUES[ch]
        if v < prev:
            total -= v
        else:
            total += v
            prev = v
    # Round-trip validate: re-encode and compare. Catches things like "IIII"
    # or "VV" that pass the lenient sum but aren't legal Roman.
    return total if _int_to_roman(total) == s else None


def _int_to_roman(n: int) -> str:
    if n <= 0 or n > 3999:
        return ""
    pairs = [
        (1000, "M"), (900, "CM"), (500, "D"), (400, "CD"),
        (100, "C"),  (90, "XC"),  (50, "L"),  (40, "XL"),
        (10, "X"),   (9, "IX"),   (5, "V"),   (4, "IV"), (1, "I"),
    ]
    out = []
    for val, sym in pairs:
        while n >= val:
            out.append(sym)
            n -= val
    return "".join(out)


# Words that legitimize a following Roman numeral. Without this guard,
# "I" (pronoun), "MIX" (a word), "DID" (a word) all get false-expanded.
# Two flavors:
#   - Cardinal context: "Chapter IV" → "Chapter four"
#   - Regnal context:   "Louis XIV"  → "Louis the fourteenth"
# The actual vocab lives in data/en_roman_contexts.yaml.
@functools.lru_cache(maxsize=1)
def _load_roman_contexts() -> tuple[frozenset[str], frozenset[str]]:
    from src._yaml_data import load_yaml
    raw = load_yaml("en_roman_contexts") or {}
    cardinal = frozenset(str(w) for w in (raw.get("cardinal") or []))
    regnal = frozenset(str(w) for w in (raw.get("regnal") or []))
    return cardinal, regnal

# Roman-numeral token, uppercase only. Single-char tokens (V, X, L, etc.)
# are allowed because they're legitimate in contexts like "Volume V".
# Bare "I" without a context word is filtered by the substitution
# function's context check; with a context word ("Chapter I", "Henry I")
# expansion is the right call.
_EN_ROMAN_TOKEN_RE = re.compile(r"\b([IVXLCDM]+)\b")


def _ordinal_word(n: int) -> str:
    """Return 'first', 'second', ... for n ≥ 1, falling back to num2words."""
    try:
        from num2words import num2words  # type: ignore
        return num2words(n, lang="en", to="ordinal")
    except ImportError:
        # Tiny fallback for the most common cases — survives a missing dep.
        small = {
            1: "first", 2: "second", 3: "third", 4: "fourth",
            5: "fifth", 6: "sixth", 7: "seventh", 8: "eighth",
            9: "ninth", 10: "tenth",
        }
        return small.get(n, str(n))


def _cardinal_word(n: int) -> str:
    try:
        from num2words import num2words  # type: ignore
        return num2words(n, lang="en")
    except (ImportError, OverflowError):
        return str(n)


_EN_TITLE_RE = re.compile(
    r"\b(?:King|Queen|Pope|Emperor|Empress|Tsar|Sultan|Prince|Saint)\s+"
    r"(?:\w+\s+)?\w+$")


_EN_TITLED_NAME_RE = re.compile(
    r"\b(?:King|Queen|Pope|Emperor|Empress|Tsar|Sultan)\s+[A-Z]\w+$")


def _is_regnal(letter: str, before: str, after: str) -> bool:
    """Is a single I, V or X after a first name a number?

    "I told John I was leaving" has a pronoun and "John V. Smith" an
    initial, but "Henry V. He won." ends a sentence with a king.
    """
    if re.match(r"\.\s+[A-Z]", after) and not re.match(
            r"\.\s+" + _EN_STARTER, after):
        return False
    if letter == "I" and re.match(r"'|\s+[a-z]", after):
        if _EN_TITLE_RE.search(before) or _EN_AFTER_KING_RE.match(after):
            return True
        return bool(_EN_FIRST_WORD_RE.search(before)
                    and _EN_KING_DID_RE.match(after))
    return True


# None of these can follow the pronoun ...
_EN_AFTER_KING_RE = re.compile(
    r"'s\b|\s+(?:of|in|and|or|to|by|with|who|were|the)\b")
# ... and these only seldom, when the name opens the sentence.
_EN_KING_DID_RE = re.compile(
    r"\s+(?:was|is|died|ruled|reigned|became|married|succeeded)\b")
_EN_FIRST_WORD_RE = re.compile(r"(?:^|\n|[.!?][\"')]*\s)\s*[\"'(]?[A-Z][a-z]+$")

_ROMAN = r"[IVXLC]+"
# "Chapters IV, V and VI", "Books I-IV", "Louis XIV and XV"
_EN_ROMAN_LIST_RE = re.compile(
    rf"\b([A-Z][A-Za-z]+) ({_ROMAN})((?:(?:,|,? and|,? or| to|\s?-|,? &) ?{_ROMAN}\b)+)"
    r"(?!')")
# A chapter number on a line of its own, "IV. The House"
_EN_ROMAN_LINE_RE = re.compile(
    r"^([ \t]*)([IVXL]+)(?:(\.?)(?=[ \t]*\n\s*\S)|(\.)(?=[ \t]+[A-Z]))",
    flags=re.MULTILINE)


def _roman_lines_and_lists(text: str) -> str:
    cardinal_ctx, regnal_ctx = _load_roman_contexts()

    def _line(m: re.Match[str]) -> str:
        indent, roman, _stop, before_title = m.groups()
        n = _roman_to_int(roman)
        if n is None or (len(roman) == 1 and (
                before_title  # "V. Smith wrote"
                or not re.match(r"[ \t]*\n\s*(?:\n|[\"'(]?[A-Z])",
                                text[m.end():m.end() + 80]))):
            return m.group(0)
        return f"{indent}{_cardinal_word(n)}."

    def _list(m: re.Match[str]) -> str:
        name, first, rest = m.groups()
        word = name.capitalize()
        if first in {"C", "L"} and not re.search("[IVXLC]{2}", rest):
            return m.group(0)  # "Section C, I describe", "Sections C and D"
        # "After World War II, I moved" and "World War II, C. Smith" go on with
        # a person: the list ends before that.
        tail = ""
        singular = word in cardinal_ctx
        for item in re.finditer(rf"\W*(?:(?:and|or|to) )?({_ROMAN})", rest):
            roman, after = item.group(1), m.string[m.start(3) + item.end():]
            if (roman in {"C", "L"}
                    or roman == "I" and re.match(r"\s[a-z]", after)
                    or singular and len(roman) == 1
                    and re.match(r"\.\s[A-Z]", after)
                    and not re.match(r"\.\s+" + _EN_STARTER, after)):
                rest, tail = rest[:item.start()], rest[item.start():]
                break
        if not rest:
            return m.group(0)
        plural = word.endswith("s") and word[:-1] in cardinal_ctx
        regnal = word in regnal_ctx
        if not plural and not regnal and word not in cardinal_ctx:
            return m.group(0)
        if not plural and re.search(r"(?:and|or) I$", rest):
            return m.group(0)  # "World War II and I came home"
        numbers = [_roman_to_int(r) for r in re.findall(_ROMAN, first + " " + rest)]
        if None in numbers:
            return m.group(0)

        def _say(token: re.Match[str]) -> str:
            n = _roman_to_int(token.group(0)) or 0
            return f"the {_ordinal_word(n)}" if regnal else _cardinal_word(n)

        spoken = re.sub(_ROMAN, _say, rest)
        spoken = re.sub(r"\s?-\s?", " to ", spoken) if "-" in rest else spoken
        return f"{name} {re.sub(_ROMAN, _say, first)}{spoken}{tail}"

    return _EN_ROMAN_LIST_RE.sub(_list, _EN_ROMAN_LINE_RE.sub(_line, text))


# Things are numbered, "a Class I felony", or somebody does something, "the
# Class I skipped".
_EN_NUMBER_NOUN_RE = re.compile(
    r"\s+(?:trials?|stud(?:y|ies)|errors?|veterans?|diabetes|felon(?:y|ies)"
    r"|offen[cs]es?|memorials?|uniforms?|trauma|cent(?:er|re)s?|roads?|listed"
    r"|buildings?|era|medals?|survivors?|soldiers?|poster|collagen)\b")
_EN_PERSON_DOES_RE = re.compile(
    r"\s+(?:(?:ever|never|always|once|still|also|just)\s+)?(?:have|am|do|don't"
    r"|didn't|think|thought|believed?|argued?|know|knew|saw|met|loved?|want(?:ed)?"
    r"|need(?:ed)?|wrote|told|said|felt|remember(?:ed)?|prefer(?:red)?|liked?"
    r"|skipped|examined?|described?|discuss(?:ed)?|explain(?:ed)?|suggest(?:ed)?"
    r"|proposed?|tried|fought|played|hated?|missed|built|bought|chose|enjoyed)\b",
    re.IGNORECASE)
# These a thing can do too: only after "the only book", "my first class".
_EN_ANYONE_DOES_RE = re.compile(
    r"\s+(?:(?:ever|never|always|once|still|also|just)\s+\w+|(?:was|had|did|read"
    r"|made|took|found|left|lost|ran|can|could|will|would)\b)", re.IGNORECASE)
_EN_THE_ONE_RE = re.compile(
    r"\b(?:this|that|the|each|every|an?|my|your|his|her|our|their|only|last"
    r"|first)\s+\w+$", re.IGNORECASE)
# "the Civil War I", "Business Class I", "In Second Grade I": no number follows.
_EN_NAMED_THING_RE = re.compile(
    r"\b(?:(?!World\b|The\b|After\b|During\b|Before\b|Since\b|In\b|When\b|A\b)"
    r"[A-Z][\w-]+ War|(?:First|Second|Third) World War"
    r"|(?:Business|Economy|First|Middle|Working|Upper|Lower) Class"
    r"|(?:Youth|Focus|Support|Working|Study) Group"
    r"|(?:First|Second|Third|Fourth|Fifth|Sixth|Seventh|Eighth|Ninth|Tenth"
    r"|Eleventh|Twelfth|Last|Final|Next) [A-Z]\w+)$")


def _is_pronoun(before: str, after: str) -> bool:
    """Is the I after a word such as Chapter or War a person?"""
    # A war or a group saw, needed and preferred things too, so for most verbs
    # the words before the noun have to show that the sentence goes on.
    if _EN_PERSON_DOES_RE.match(after) and (
            _EN_ONLY_PERSON_RE.match(after) or _EN_THE_ONE_RE.search(before)
            or _EN_NAMED_THING_RE.search(before)
            or not before.endswith("World War")
            and _EN_IN_CHAPTER_RE.search(before)):
        return True
    if _EN_THE_ONE_RE.search(before) and _EN_ANYONE_DOES_RE.match(after):
        return True
    if not re.match(r"\s+[a-z]", after) or _EN_NUMBER_NOUN_RE.match(after):
        return False
    return bool(_EN_NAMED_THING_RE.search(before) or re.search(
        r"\b(?:this|that|the|each|every)\s+\w+$", before, re.IGNORECASE))


_EN_ONLY_PERSON_RE = re.compile(r"\s+(?:have|am|do|don't|think|know|believe)\b")
_EN_IN_CHAPTER_RE = re.compile(
    r"\b(?:in|of|at|as|from|after|before|during|since|for|with|on|to)"
    r"\s+(?:\w+\s+)?\w+$", re.IGNORECASE)
# "The war (1939\u20141945)", but "1998\u201420 years earlier"
_EN_YEARS_DASH_RE = re.compile(
    r"(?<![\w.,-])(1\d{3}|20\d{2}) \u2014 (1\d{3}|20\d{2})(?!\w|[.,]\d)"
    r"(?!\s+(?:years|people|men|miles)\b)")


def _pass_d_roman_in_context(text: str) -> str:
    """Expand Roman numerals that are certain or follow a context word."""
    text = re.sub(r"\bWW(I{1,2})\b", r"World War \1", text)
    text = _roman_lines_and_lists(text)

    def repl(m: re.Match[str]) -> str:
        roman = m.group(1)
        # Look at the preceding word.
        start = m.start()
        # Walk back over whitespace + capture the prior word.
        before = text[max(0, start - 64):start].rstrip()
        after = text[m.end():m.end() + 40]
        n = _roman_to_int(roman)
        if n and re.match(r"(?:st|nd|rd|th)?[\s-]+[Cc]entur", after):
            return _ordinal_word(n)
        prev_word_match = re.search(r"([A-Za-z]+)\s*$", before)
        prev_word = prev_word_match.group(1) if prev_word_match else "-"

        # A single C, D, L or M is a letter: "Section C", "John D. Smith".
        if n is None or roman in {"C", "D", "L", "M"}:
            return roman

        cardinal_ctx, regnal_ctx = _load_roman_contexts()
        # Headings are often in capitals: "CHAPTER IV".
        name = prev_word.capitalize()
        titled = (len(roman) > 1 and name not in cardinal_ctx
                  and _EN_TITLED_NAME_RE.search(before))
        if (name in regnal_ctx or titled) and prev_word[0].isupper():
            if len(roman) == 1 and not _is_regnal(roman, before, after):
                return roman
            return f"the {_ordinal_word(n)}"
        # "three phase DC", "part CD": letters after a word in small letters.
        if name in cardinal_ctx and (prev_word[0].isupper() or (
                len(roman) > 1 and set(roman) & set("IVXL"))):
            if roman == "I" and _is_pronoun(before, after):
                return roman  # "In this Chapter I examine ..."
            return _cardinal_word(n)
        # Nothing else is written like these: "Titan III", "III. Methods".
        # IV, VI, IX, XI, XX and XXX may be letters.
        if len(roman) > 1 and set(roman) <= set("IVX") and roman not in {
                "IV", "VI", "IX", "XI", "XX", "XXX"}:
            if prev_word[0].isupper() and re.match(r"\s+of\b|'s\b", after):
                return f"the {_ordinal_word(n)}"  # "Attalus III of Pergamon"
            return _cardinal_word(n)
        return roman  # not a recognized context — leave it

    return _EN_ROMAN_TOKEN_RE.sub(repl, text)


# ---------------------------------------------------------------------------
# Pass E — ordinal digit forms
# ---------------------------------------------------------------------------

_EN_ORDINAL_RE = re.compile(
    r"(?<![\w.,])(\d{1,3}(?:,\d{3})+|\d+)(st|nd|rd|th)\b",
    flags=re.IGNORECASE)


def _pass_e_ordinal_digits(text: str) -> str:
    def repl(m: re.Match[str]) -> str:
        n = int(m.group(1).replace(",", ""))
        if m.group(2) == "st" and (n % 10 != 1 or n % 100 == 11):
            return f"{_cardinal_word(n)} stone"  # "12st 4lb"
        return _ordinal_word(n)
    return _EN_ORDINAL_RE.sub(repl, text)


# ---------------------------------------------------------------------------
# Pass F — years
# ---------------------------------------------------------------------------

# A 4-digit token in the year range, surrounded by token boundaries.
# We only fire if the surrounding context strongly suggests "year":
#   - sentence-initial / preceded by a year preposition
#   - followed by punctuation, end-of-line, or a year-context word
# Ambiguity cases ("1917 pages") are left for Pass G to handle as cardinal.
_EN_YEAR_RANGE = re.compile(
    r"\b(1\d{3}|20\d{2})\s*[\u2013\-]\s*(1\d{3}|20\d{2})\b"
)
_EN_DECADE_S = re.compile(r"\b(1\d{3}|20\d{2})s\b")
_EN_DECADE_APOS = re.compile(r"'(\d{2})s\b")
# What is counted is no year: "1500 people", "between 1200 and 1500 people".
_MEASURES = (
    r"votes|words?|pages?|copies|miles?|met(?:er|re)s?|feet|foot|pounds"
    r"|euros|tons|tonnes|calories?|square|times|days|hours|years|or so|strong"
    r"|horsepower|hp|rpm|seats?|degrees|points|barrels|acres|hectares")
_PERSONS = (
    r"people|men|women|children|persons?|soldiers|troops|members|dollars|more"
    r"|others?|victims|passengers|workers|students|residents|inhabitants"
    r"|villagers|pupils|guests|voters|refugees|prisoners|civilians|employees"
    r"|visitors|spectators|patients|houses|households|homes|books|ships|jobs")
_COUNTED = rf"\s+(?:{_MEASURES}|{_PERSONS})\b"
_NOT_MEASURED = (
    rf"(?![.,]\d)(?!\s+(?:{_MEASURES})\b)"
    rf"(?!\s+(?:and|or|to)\s+[\d,]+\s+(?:{_MEASURES})\b)")
_NOT_A_YEAR = (
    rf"(?![.,]\d)(?!{_COUNTED})(?!\s+(?:and|or|to)\s+[\d,]+{_COUNTED})")
_Y = r"(?:1[1-9]\d{2}|20\d{2})"
# After these a year is meant, and the noun begins the next phrase: "In 1920
# women won the right to vote". After "of" or "from" it may be a count.
_EN_YEAR_PREP_RES = (
    re.compile(
        r"\b((?:in|by|since|until|during|after|before"
        r"|(?:spring|summer|autumn|fall|winter|beginning|end|start|January"
        r"|February|March|April|May|June|July|August|September|October|November"
        r"|December) of)\s+)"
        r"(1\d{3}|20\d{2})\b" + _NOT_MEASURED, flags=re.IGNORECASE),
    re.compile(
        r"((?:^|[.!?][\"')]*\s+)From\s+)(1\d{3}|20\d{2})\b" + _NOT_MEASURED,
        flags=re.MULTILINE),
    re.compile(
        r"\b((?:of|from|to|around|circa|ca\.?|c\.|between)\s+)"
        r"(1\d{3}|20\d{2})\b" + _NOT_A_YEAR, flags=re.IGNORECASE),
)
# "between 1939 and 1945 people starved": exact numbers are years, round ones
# ("between 1200 and 1500 people") a count.
_EN_YEAR_SPAN_RE = re.compile(
    rf"\b((?:between|from)\s+)({_Y})(\s+(?:and|to)\s+)({_Y})\b(?=\s+(?:{_PERSONS})\b)",
    flags=re.IGNORECASE)
# "1914, 1915 and 1916", "1998 to 2002"
_EN_YEAR_LIST_RE = re.compile(
    rf"(?<![\w.,$£€/-]){_Y}(?:(?:, {_Y})+(?:,? (?:and|or) {_Y})?"
    rf"|(?: (?:to|through|until) ){_Y})\b" + _NOT_A_YEAR)
_EN_YEAR_SLASH_RE = re.compile(rf"(?<![\w/])({_Y})/(\d{{2}}|{_Y})(?![\w/])")
_YEAR = rf"({_Y})\b" + _NOT_A_YEAR
_DATED_YEAR = rf"({_Y})\b" + _NOT_MEASURED
_EN_YEAR_SHORT_RANGE_RE = re.compile(r"\b(1[1-9]\d{2})-(\d{2})\b(?!-)")
_EN_YEAR_CONTEXT_RES = (
    # "May 1945", "Spring 1968", "the year 1945", "late 1944", "born 1889"
    re.compile(
        r"(\b(?:January|February|March|April|May|June|July|August|September"
        r"|October|November|December|Jan\.?|Feb\.?|Mar\.?|Apr\.?|Jun\.?|Jul\.?"
        r"|Aug\.?|Sept?\.?|Oct\.?|Nov\.?|Dec\.?|[Ss]pring|[Ss]ummer|[Aa]utumn"
        r"|[Ff]all|[Ww]inter|[Yy]ears?|[Ee]arly|[Ll]ate|[Mm]id|[Pp]re|[Pp]ost"
        r"|Christmas|Easter|Thanksgiving|Halloween|Q ?[1-4]|[Cc]opyright"
        r"|(?:[Bb]orn|[Dd]ied|[Pp]ublished):?),?[ -])" + _DATED_YEAR),
    re.compile(r"(\b(?:and|or),?[ -])" + _YEAR),
    # "(1889)", "(Smith, 1998)", "(Smith 1998: 12)"
    re.compile(r"(\((?:b\. |d\. |c\. )?)" + _YEAR + r"(?=\))"),
    re.compile(rf"(\([^()\n]{{0,80}}?[A-Za-z.],? )({_Y})(?=[a-z]?[),;:])"),
    # "London, 1942."
    re.compile(rf"([A-Za-z]{{2}}, )({_Y})(?=\)|,(?!\d)|\.(?!\d)|;|[ \t]*$)",
               flags=re.MULTILINE),
    # "It was 1945", "the year was 1945", "as early as 1920", "through 1945"
    re.compile(
        r"(\b(?:(?:it|year|date) (?:was|is)|as (?:early|late) as|through) )"
        + _YEAR, flags=re.IGNORECASE),
    # "1945 was a hard year."
    re.compile(
        r"((?:^|[.!?][\"')]*\s+)[\"'(]?)" + _YEAR
        + r"(?=\s+(?:was|is|had|saw|brought|marked|began|ended|would|will"
        r"|turned|came|became)\b)", flags=re.MULTILINE),
    # "the 1929 crash", "his 1932 novel"; a round number is a count
    re.compile(
        r"(\b(?:the|a|his|her|its|their|our|this|that) )(?!\d\d00)" + _YEAR
        + r"(?=\s+[a-zA-Z])", flags=re.IGNORECASE),
)


def _year_to_words(n: int) -> str:
    try:
        from num2words import num2words  # type: ignore
        return num2words(n, lang="en", to="year")
    except ImportError:
        return _cardinal_word(n)


def _pass_f_years(text: str) -> str:
    # Year ranges first so neither endpoint gets eaten by the singleton rule.
    text = _EN_YEAR_RANGE.sub(
        lambda m: f"{_year_to_words(int(m.group(1)))} to "
                  f"{_year_to_words(int(m.group(2)))}",
        text,
    )
    # "the 1914-18 war"
    text = _EN_YEAR_SHORT_RANGE_RE.sub(
        lambda m: f"{_year_to_words(int(m.group(1)))} to "
                  f"{_cardinal_word(int(m.group(2)))}"
        if int(m.group(2)) > int(m.group(1)[2:]) else m.group(0),
        text,
    )
    # Decades: 1920s → "nineteen twenties"
    text = _EN_DECADE_S.sub(
        lambda m: _decade_to_words(int(m.group(1))),
        text,
    )
    # Apostrophe decades: '20s → "twenties"
    text = _EN_DECADE_APOS.sub(
        lambda m: _short_decade_to_words(int(m.group(1))),
        text,
    )

    def _all_years(m: re.Match[str]) -> str:
        return re.sub(r"\d{4}", lambda y: _year_to_words(int(y.group(0))),
                      m.group(0))

    text = _EN_YEAR_SPAN_RE.sub(
        lambda m: _all_years(m)
        if int(m.group(2)) % 10 or int(m.group(4)) % 10 else m.group(0), text)
    text = _EN_YEAR_LIST_RE.sub(_all_years, text)
    text = _EN_YEAR_SLASH_RE.sub(
        lambda m: f"{_year_to_words(int(m.group(1)))} "
                  + (_year_to_words(int(m.group(2))) if len(m.group(2)) == 4
                     else _cardinal_word(int(m.group(2))))
        if int(m.group(2)) % 100 == (int(m.group(1)) + 1) % 100
        else m.group(0), text)
    for pattern in (*_EN_YEAR_PREP_RES, *_EN_YEAR_CONTEXT_RES):
        text = pattern.sub(
            lambda m: m.group(1) + _year_to_words(int(m.group(2))), text)
    return text


def _decade_to_words(year: int) -> str:
    """1920 → 'nineteen twenties', 2000 → 'two thousands'."""
    century = year // 100
    decade = year % 100
    if decade == 0:
        if century % 10:
            return f"{_cardinal_word(century)} hundreds"
        return f"{_cardinal_word(century * 100)}s"
    base = _year_to_words(year)  # 'nineteen twenty'
    # Replace the last token with its plural decade form when possible.
    parts = base.split()
    if not parts:
        return base + "s"
    last = parts[-1]
    plural = _PLURAL_DECADES.get(last)
    if plural is not None:
        parts[-1] = plural
        return " ".join(parts)
    return base + "s"


def _short_decade_to_words(decade: int) -> str:
    """20 → 'twenties', 60 → 'sixties'."""
    if decade % 10 != 0 or decade > 90:
        return f"'{decade:02d}s"
    word = _cardinal_word(decade)
    return _PLURAL_DECADES.get(word, word + "s")


_PLURAL_DECADES = {
    "twenty": "twenties",
    "thirty": "thirties",
    "forty": "forties",
    "fifty": "fifties",
    "sixty": "sixties",
    "seventy": "seventies",
    "eighty": "eighties",
    "ninety": "nineties",
}


# ---------------------------------------------------------------------------
# Pass L — currency
# ---------------------------------------------------------------------------

# Currency symbol → spoken word. Singular/plural decided per-amount.
_EN_CURRENCY_SYMBOLS = {
    "$":  ("dollar", "dollars"),
    "£":  ("pound", "pounds"),
    "€":  ("euro", "euros"),
    "¥":  ("yen", "yen"),
    "₹":  ("rupee", "rupees"),
    "₽":  ("rouble", "roubles"),
}

# ISO codes / suffixes after the amount: "5 USD", "10 GBP".
_EN_CURRENCY_CODES = {
    "USD": ("dollar", "dollars"),
    "GBP": ("pound", "pounds"),
    "EUR": ("euro", "euros"),
    "JPY": ("yen", "yen"),
    "INR": ("rupee", "rupees"),
}

# Magnitude suffix attached to a currency amount: "$1.5M", "€2K".
_EN_AMOUNT_MAGNITUDES = {
    "K": "thousand", "M": "million", "B": "billion", "T": "trillion",
}

_EN_MAGNITUDE_SUFFIXES = {
    "k": "K", "m": "M", "mn": "M", "b": "B", "bn": "B", "t": "T", "tn": "T",
    "thousand": "K", "million": "M", "billion": "B", "trillion": "T",
}

# Number with optional thousands separator and optional decimal part.
_AMOUNT_FRAGMENT = AMOUNT

# "$1,234.56" / "$5" / "$1.5M" / "£3 million" / "US$500"
_EN_CURRENCY_SYMBOL_RE = re.compile(
    r"(?:\b(US|A|C|NZ|HK|S)(?=\$))?([$£€¥₹₽])[ \t]*(" + _AMOUNT_FRAGMENT + r")"
    r"(?:([KkBbTt]|[Mm][Nn]?|[Bb][Nn]|[Tt][Nn])(?![A-Za-z\d])"
    r"|[ -]?((?i:thousand|million|billion|trillion))\b)?"
)
# "5 €" / "50¢"
_EN_CURRENCY_AFTER_RE = re.compile(
    r"(?<![\w.,])(" + _AMOUNT_FRAGMENT
    + r")[ \t]?(?:((?i:thousand|million|billion))[ \t])?([€£$¥¢])(?![ \t]?\d)"
)
_EN_NOTES_RE = re.compile(r"([$£€])(1|5|10|20|50|100)s\b")  # "a wad of $20s"
_EN_DOLLARS = {
    "US": "US", "A": "Australian", "C": "Canadian", "NZ": "New Zealand",
    "HK": "Hong Kong", "S": "Singapore",
}
# "a $10 bill": the amount describes the next word.
_EN_ARTICLE_BEFORE_RE = re.compile(r"\b(?:an?|per)\s$", re.IGNORECASE)
_EN_DESCRIBED_RE = re.compile(
    r"-?\s?(?!(?:of|in|at|from|to|on|and|or|for|by|with|per|an?|the|is|was|are"
    r"|were|away|apart|later|ago|before|after|into|under|over|above|below"
    r"|than|that|which|as|if|but|each|every|when|while)\b)[a-z]{2,}")


# "the 35mm film", but "give me the $5 now": here only certain nouns.
_EN_THE_BEFORE_RE = re.compile(
    r"\b(?:the|this|that|his|her|its|their|our|my)\s$", re.IGNORECASE)
_EN_MEASURED_THING_RE = re.compile(
    r"-?\s?(?:films?|lens(?:es)?|final|race|run|sprint|dash|relay|hurdles|bill"
    r"|note|coin|house|limit|bailout|deal|fee|fine|loan|budget|project)\b")
# "per 100 km driven"
_EN_DONE_RE = re.compile(r"\s(?:driven|sold|[a-z]+ed)\b")


def _describes(text: str, start: int, end: int) -> bool:
    before = text[max(0, start - 7):start]
    after = text[end:end + 30]
    if _EN_THE_BEFORE_RE.search(before):
        return bool(_EN_MEASURED_THING_RE.match(after))
    if before.lower().endswith("per ") and _EN_DONE_RE.match(after):
        return False
    return bool(_EN_ARTICLE_BEFORE_RE.search(before)
                and _EN_DESCRIBED_RE.match(after))


# "5 USD" / "10.50 GBP"
_EN_CURRENCY_CODE_RE = re.compile(
    r"\b(" + _AMOUNT_FRAGMENT + r")(K|M|B|T)?\s+(USD|GBP|EUR|JPY|INR)\b"
)


def _spoken_amount(amount_str: str) -> tuple[str, float]:
    """Return ('one thousand two hundred', 1234.0) for '1,234'."""
    clean = amount_str.replace(",", "")
    try:
        value = float(clean)
    except ValueError:
        return amount_str, 0.0
    if value == int(value):
        return _cardinal_word(int(value)), value
    if clean.startswith("."):
        clean = "0" + clean
    # Decimal — split into whole + fractional digits.
    whole, _, frac = clean.partition(".")
    whole_w = _cardinal_word(int(whole))
    frac_w = " ".join(_cardinal_word(int(d)) for d in frac)
    return f"{whole_w} point {frac_w}", value


def _verbalize_currency(amount_str: str, magnitude: str | None,
                        unit_words: tuple[str, str]) -> str:
    spoken, value = _spoken_amount(amount_str)
    singular, plural = unit_words
    # Magnitude suffix turns it into a count of millions / etc.; the
    # currency unit becomes plural when the multiplier ≠ 1.
    if magnitude:
        mag_word = _EN_AMOUNT_MAGNITUDES[magnitude]
        unit = plural  # "1.5 million dollars"
        return f"{spoken} {mag_word} {unit}"
    # Cents-style decimal: "$5.99" → "five dollars and ninety nine cents".
    # More decimals than that are a rate: "$0.003 per call".
    decimals = amount_str.partition(".")[2]
    if 0 < len(decimals) <= 2 and unit_words in (
            ("dollar", "dollars"), ("pound", "pounds"),
            ("euro", "euros")):
        whole_str, _, frac_str = amount_str.replace(",", "").partition(".")
        whole = int(whole_str or 0)
        # Pad/truncate to 2 fractional digits for cents.
        cents_str = (frac_str + "00")[:2]
        cents = int(cents_str)
        unit = plural if whole != 1 else singular
        sub_unit_singular = {
            ("dollar", "dollars"): "cent",
            ("pound", "pounds"):   "penny",
            ("euro", "euros"):     "cent",
        }[unit_words]
        sub_unit_plural = {
            ("dollar", "dollars"): "cents",
            ("pound", "pounds"):   "pence",
            ("euro", "euros"):     "cents",
        }[unit_words]
        whole_w = _cardinal_word(whole)
        if cents == 0:
            return f"{whole_w} {unit}"
        cents_w = _cardinal_word(cents)
        sub_unit = sub_unit_plural if cents != 1 else sub_unit_singular
        if whole == 0:
            return f"{cents_w} {sub_unit}"
        return f"{whole_w} {unit} and {cents_w} {sub_unit}"
    unit = plural if value != 1 else singular
    return f"{spoken} {unit}"


# "$20/month", "5 mg/kg": after a spoken unit the slash is "per".
_EN_PER_WORDS = {
    "sec": "second", "s": "second", "min": "minute", "hr": "hour",
    "h": "hour", "yr": "year",
}


@functools.lru_cache(maxsize=1)
def _get_per_re() -> re.Pattern[str]:
    spoken = {word.split()[-1] for pair in _load_units().values() for word in pair}
    for pair in _EN_CURRENCY_SYMBOLS.values():
        spoken.update(pair)
    spoken |= {"cent", "cents", "pence"}
    units = "|".join(sorted(map(re.escape, _load_units()), key=len, reverse=True))
    return re.compile(
        rf"\b({'|'.join(sorted(spoken, key=len, reverse=True))})/"
        rf"(second|minute|hour|day|week|month|year|person|unit|sec|yr|h|{units})\b")


def _say_per(text: str) -> str:
    def _repl(m: re.Match[str]) -> str:
        token = m.group(2)
        word = _EN_PER_WORDS.get(token)
        if word is None:
            word = _load_units().get(token, (token,))[0]
        return f"{m.group(1)} per {word}"

    return _get_per_re().sub(_repl, text)


def _pass_l_currency(text: str) -> str:
    def repl_symbol(m: re.Match[str]) -> str:
        country, symbol, amount, suffix, word = m.groups()
        mag = _EN_MAGNITUDE_SUFFIXES.get((suffix or word or "").lower())
        unit = _EN_CURRENCY_SYMBOLS[symbol]
        if country:
            unit = (f"{_EN_DOLLARS[country]} {unit[0]}",
                    f"{_EN_DOLLARS[country]} {unit[1]}")
        if _describes(text, m.start(), m.end()):
            unit = (unit[0], unit[0])
        return _verbalize_currency(amount, mag, unit)

    def repl_after(m: re.Match[str]) -> str:
        amount, word, symbol = m.groups()
        if symbol == "¢":
            spoken, value = _spoken_amount(amount)
            return f"{spoken} {'cent' if value == 1 else 'cents'}"
        return _verbalize_currency(
            amount, _EN_MAGNITUDE_SUFFIXES.get((word or "").lower()),
            _EN_CURRENCY_SYMBOLS[symbol])

    def repl_code(m: re.Match[str]) -> str:
        amount, mag, code = m.group(1), m.group(2), m.group(3)
        unit = _EN_CURRENCY_CODES[code]
        return _verbalize_currency(amount, mag, unit)

    text = _EN_NOTES_RE.sub(
        lambda m: plural_word(_cardinal_word(int(m.group(2)))), text)
    text = _EN_CURRENCY_SYMBOL_RE.sub(repl_symbol, text)
    text = _EN_CURRENCY_CODE_RE.sub(repl_code, text)
    text = _EN_CURRENCY_AFTER_RE.sub(repl_after, text)
    return _say_per(text)


# ---------------------------------------------------------------------------
# Pass M — units / measurements
# ---------------------------------------------------------------------------

# Unit symbol → (singular, plural). Coverage targets common audiobook
# encounters: distance, mass, volume, temperature, time, data, speed.
# The table lives in data/en_units.yaml; temperature units are handled
# separately in Python because they want the "degree" word.
@functools.lru_cache(maxsize=1)
def _load_units() -> dict[str, tuple[str, str]]:
    from src._yaml_data import load_yaml
    raw = load_yaml("en_units") or {}
    return {
        str(sym): (str(pair[0]), str(pair[1]))
        for sym, pair in raw.items()
    }


@functools.lru_cache(maxsize=1)
def _get_unit_re() -> re.Pattern[str]:
    # Build a single pattern. Order longer-first so "kib" wins over "k".
    units = _load_units()
    pattern = "|".join(
        re.escape(u) for u in sorted(units, key=len, reverse=True)
    )
    if not pattern:
        # No units loaded — use an impossible pattern so the regex never
        # fires (the unit pass becomes a no-op).
        pattern = r"(?!x)x"
    return re.compile(
        r"(?<![\w.,])(?<!\d:)(" + _AMOUNT_FRAGMENT + r")([ \t]*)(" + pattern + r")\b"
        r"(?:\.(?=\s+(?-i:[a-z])))?",  # "10 ft. long"
        flags=re.IGNORECASE,
    )


# Temperature needs separate treatment: "32 °F", "100°C".
_EN_TEMP_RE = re.compile(
    r"(?<![\w.,])(" + _AMOUNT_FRAGMENT + r")\s*°\s*([CFK])\b"
)
_TEMP_UNIT = {
    "C": ("degree Celsius", "degrees Celsius"),
    "F": ("degree Fahrenheit", "degrees Fahrenheit"),
    "K": ("kelvin", "kelvin"),
}


_EN_LABEL_RE = re.compile(
    r"\b(?:Room|Gate|Seat|Flat|Apt\.?|Apartment|Row|Unit|Suite|Exit)\s$", re.I)


_EN_RACE_RE = re.compile(
    r"\s(?:dash|race|sprint|final|hurdles|relay|freestyle|butterfly|backstroke"
    r"|breaststroke|run|record|world)\b")
# Read only as written: "a 3 v 3 game" and "In 1950 W. Smith" have no units.
_WRITTEN_UNITS = {
    "h": ("hour", "hours"), "W": ("watt", "watts"), "V": ("volt", "volts"),
    "kW": ("kilowatt", "kilowatts"), "MW": ("megawatt", "megawatts"),
    "kWh": ("kilowatt hour", "kilowatt hours"),
}
_WRITTEN_UNIT_RE = re.compile(
    r"(?<![\w.,-])(?<!\d:)(" + _AMOUNT_FRAGMENT + r")[ \t]?(kWh|kW|MW|W|V|h)\b"
    r"(?!\.?[ \t]+[A-Z]|(?<=W)\.[ \t]+\d|[-'/&])")  # "55 W. 42nd St."
# "In 2019 TB killed", "a 1952 MG": letters behind a year
_EN_AFTER_YEAR_RE = re.compile(
    r"\b(?:in|by|since|after|before|until|during)\s$", re.IGNORECASE)
_EN_THE_YEAR_RE = re.compile(r"\b(?:the|an?|his|her|my)\s$", re.IGNORECASE)


@functools.lru_cache(maxsize=1)
def _hyphen_unit_re() -> re.Pattern[str]:
    """In "a 10-km race" the unit before a noun is singular."""
    units = "|".join(sorted(map(re.escape, _load_units()), key=len, reverse=True))
    return re.compile(
        rf"(?<![\w.,-])({_AMOUNT_FRAGMENT})-({units})(?=[ -](?-i:[a-z]))",
        flags=re.IGNORECASE)


def _pass_m_units(text: str) -> str:
    def repl_temp(m: re.Match[str]) -> str:
        amount, scale = m.group(1), m.group(2)
        spoken, value = _spoken_amount(amount)
        unit = _TEMP_UNIT[scale]
        word = unit[1] if value != 1 else unit[0]
        return f"{spoken} {word}"

    def repl_unit(m: re.Match[str]) -> str:
        amount, space, written = m.groups()
        after = text[m.end():m.end() + 30]
        if written == "HR" or (
                written == "L" and re.match(r"\.\s+[A-Z][a-z]", after)):
            return m.group(0)  # "In 2020 HR departments", "In 1950 L. Smith"
        if written == "M" and _EN_RACE_RE.match(after):
            written = "m"
        if written == "M" and amount == "3" and re.search(
                r"(?:^|[.!?][\"')]*\s)\s*$", text[:m.start()]):
            return m.group(0)  # the company
        if written in {"G", "M", "S"} or (written == "L" and (
                not space or _EN_LABEL_RE.search(text[:m.start()][-12:]))):
            # "10M users" is a count; "5G", "Room 5L" and "Gate 5M" are names.
            if written == "M" and _EN_DESCRIBED_RE.match(
                    text[m.end():m.end() + 30]):
                return f"{_spoken_amount(amount)[0]} million"
            return m.group(0)
        if written.lower() == "ms" and written != "ms":
            return m.group(0)
        if len(written) > 1 and written.isupper() and re.fullmatch(
                r"1\d{3}|20\d{2}", amount):
            before = text[max(0, m.start() - 8):m.start()]
            if (written not in {"KG", "KM", "CM", "MM", "MPH", "KPH"}
                    and _EN_AFTER_YEAR_RE.search(before)
                    or written in {"MG", "FT", "SEC", "MI"}
                    and not amount.endswith("00")
                    and _EN_THE_YEAR_RE.search(before)):
                return m.group(0)
        units = _load_units().get(written.lower())
        if units is None:
            return m.group(0)
        spoken, value = _spoken_amount(amount)
        one = value == 1 or _describes(text, m.start(), m.end())
        return f"{spoken} {units[0] if one else units[1]}"

    text = _EN_TEMP_RE.sub(repl_temp, text)
    text = _hyphen_unit_re().sub(
        lambda m: m.group(0) if m.group(2) in {"M", "G", "S", "L", "HR"}
        else f"{_spoken_amount(m.group(1))[0]} "
             f"{_load_units()[m.group(2).lower()][0]}", text)
    text = _get_unit_re().sub(repl_unit, text)

    def repl_written(m: re.Match[str]) -> str:
        spoken, value = _spoken_amount(m.group(1))
        one, many = _WRITTEN_UNITS[m.group(2)]
        single = value == 1 or _describes(text, m.start(), m.end())
        return f"{spoken} {one if single else many}"

    text = _WRITTEN_UNIT_RE.sub(repl_written, text)
    return _say_per(text)


# ---------------------------------------------------------------------------
# Pass Q2 — colon ratios. Applied after Pass N so clock times are already
# gone; anything still holding a colon between short digit runs is a ratio.
# Pass W — dotted version numbers. Three or more dot-separated groups is
# a version, not a decimal: Pass H claimed the first two of `3.20.0` and
# left `.0` welded on, so it read as "three point two zero.0". Applied
# after Pass O so real dates are already gone.
_EN_VERSION_RE = re.compile(r"\b\d+(?:\.\d+){2,}\b")

# Pass V — numeric ranges written with a hyphen. Applied after the year
# and telephone passes, so this only sees what they did not claim.
# Up to six digits per endpoint. Four left `12345-67890` with a hyphen
# welded between two number words, which is the defect this pass exists
# to remove. ISO dates and phone numbers are already claimed by their own
# passes before this runs, so widening does not reach them.
_EN_RANGE_RE = re.compile(r"\b(\d{1,6})-(\d{1,6})\b")


def _range_words(m: re.Match[str]) -> str:
    """"42-45" and "184-8" have a "to"; "50-50" and "747-400" do not."""
    first, last = int(m.group(1)), int(m.group(2))
    before = m.string[max(0, m.start() - 3):m.start()]
    after = m.string[m.end():m.end() + 2]
    if before[-1:] in {".", ","} or re.match(r"[.,]\d", after):
        return f"{m.group(1)} to {m.group(2)}"  # "4.4-4.8"
    aircraft = last % 100 == 0 and last > 99 and (
        re.fullmatch("7[0-9]7", m.group(1))
        or (first > 99 and re.search(r"\b[A-Z] ?$", before)))
    if first == last or aircraft or (first, last) == (24, 7):
        return f"{m.group(1)} {m.group(2)}"
    return f"{m.group(1)} to {m.group(2)}"


# "9-1-1", "a 4-4-2 formation"; "1-2-3" counts upwards
_EN_DIGIT_CHAIN_RE = re.compile(r"(?<![\w.,-])\d(?:-\d){2,}(?![\w-]|[.,]\d)")


def _chain_words(m: re.Match[str]) -> str:
    digits = m.group(0).split("-")
    rising = all(a < b for a, b in zip(digits, digits[1:]))
    return m.group(0) if rising else " ".join(digits)


# "Figure 3a", "1080p", "H2O": the letters would be welded to a number word.
_EN_DIGIT_LETTER_RE = re.compile(
    r"(?<=\d)(?=[A-Za-z])|(?<=[A-Za-z])(?=\d)")

_EN_RATIO_RE = re.compile(
    r"\b(\d{1,3}):(\d{1,3}(?:,\d{3})+|\d{1,6})\b")  # "1:50,000"

# A colon welded between two lowercase words is a compound the writer built,
# not punctuation: "the input:output price ratio". Left alone it reaches the
# synth inside the token. A space is how the phrase is actually read.
# Requires no space after the colon, so ordinary "Note: something" and the
# "//" of a URL are both out of scope.
_EN_WORD_COLON_RE = re.compile(r"(?<=[a-z]):(?=[a-z])")


# Pass N — time of day
# ---------------------------------------------------------------------------

# Time-of-day pattern: HH:MM with hour 0-23, minute 0-59. Word boundaries
# keep it from eating chapter:verse markers written without a colon, and
# the explicit colon means ratios like "3 to 14" don't trigger here.
_EN_TIME_RE = re.compile(
    r"\b([01]?\d|2[0-3]):([0-5]\d)(?:\b|(?=h\b))(?![.,:]\d)"
    r"(?:\s?(hours|hrs?|h|mins?)\b(?:\.(?=\s+[a-z]))?)?")
# "He ran the mile in 3:59.4."
_EN_RACE_TIME_RE = re.compile(
    r"(?<![\d:.,])(\d{1,2}):([0-5]\d)\.(\d{1,3})(?!\d|[.:]\d)")

# Words for the "teens" part of a minute: 01-09 read as "oh one" ... "oh nine"
# to keep the audiobook cadence natural ("nine oh five" beats "nine five").
_MINUTE_TENS_WORD = {
    2: "twenty", 3: "thirty", 4: "forty", 5: "fifty",
}


def _minute_to_words(minute: int) -> str:
    """Spoken English for the minute half of a time.

    0       → "o'clock"  (caller handles the whole-hour form)
    1–9     → "oh one" ... "oh nine"
    10–59   → "ten", "eleven", ..., "twenty one", ..., "fifty nine"
    """
    if minute == 0:
        return "o'clock"
    if 1 <= minute <= 9:
        return f"oh {_cardinal_word(minute)}"
    # num2words yields "twenty-one" with a hyphen; keep that — it matches
    # the rest of this module (_FRACTION_DENOMINATORS uses "thirty-second"
    # too) and most TTS engines read hyphenated compounds correctly.
    return _cardinal_word(minute)


def _pass_n_time(text: str) -> str:
    """Verbalize HH:MM time-of-day strings.

    Whole hours in the 12-hour range render as "<hour> o'clock" because
    audiobooks almost never want the "twelve hundred hours" military
    phrasing for civilian times — "it was twelve o'clock" reads naturally
    while "twelve hundred hours" drops the listener into a war novel.
    24-hour whole hours (13:00–23:00 and 00:00) keep the military
    "<hour> hundred hours" form since that's the context in which those
    digits appear in prose.
    """
    def repl(m: re.Match[str]) -> str:
        hour = int(m.group(1))
        minute = int(m.group(2))
        # Defensive re-check; the regex already bounds these but be safe.
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            return m.group(0)

        # "14:30 hrs", "a race of 2:45 hrs"; the whole hours say it already.
        unit = {None: "", "min": " minutes", "mins": " minutes"}.get(
            m.group(3), " hours")

        # Whole-hour forms
        if minute == 0 and not unit.startswith(" min"):
            if 1 <= hour <= 12:
                return f"{_cardinal_word(hour)} o'clock"
            # 0:00 and 13:00–23:00 use the military reading.
            return f"{_cardinal_word(hour)} hundred hours"

        # Minute-bearing forms read naturally in both 12- and 24-hour
        # contexts: "three forty-five", "fifteen thirty", "nine oh five".
        spoken = _minute_to_words(minute) if minute else "zero zero"
        return f"{_cardinal_word(hour)} {spoken}{unit}"

    text = _EN_RACE_TIME_RE.sub(
        lambda m: f"{_cardinal_word(int(m.group(1)))} "
                  + (_minute_to_words(int(m.group(2))) if int(m.group(2))
                     else "zero zero")
                  + " point " + " ".join(
                      _cardinal_word(int(d)) for d in m.group(3)), text)
    return _EN_TIME_RE.sub(repl, text)


# ---------------------------------------------------------------------------
# Pass G — cardinal integers
# ---------------------------------------------------------------------------

# Match standalone integers (with optional thousands separator and sign).
# Keep it simple: integer surrounded by word boundaries, no decimal point.
# The leading hyphen is a minus sign only when nothing word-like precedes
# it. Allowing it after a letter turned every hyphenated alphanumeric
# identifier into arithmetic: `COVID-19` was read as "C O V I Dminus
# nineteen", `T-1000` as "Tminus one thousand". The hyphen in those is a
# compound boundary, not a sign.
_MINUS = r"(?:(?<![A-Za-z%°?\-])-)?"
# The number may end a sentence; it must not be cut off inside a longer one.
_NUMBER_END = r"(?!\d|\.\d|,\d{3}(?!\d))"
_EN_CARDINAL_RE = re.compile(
    r"(?<![\d.])" + _MINUS + r"\d{1,3}(?:,\d{3})+" + _NUMBER_END
    + r"|(?<![\d.])" + _MINUS + r"\d+" + _NUMBER_END)


def _pass_g_cardinal(text: str) -> str:
    def repl(m: re.Match[str]) -> str:
        token = m.group(0)
        # Strip thousands separators.
        clean = token.replace(",", "")
        try:
            n = int(clean)
        except ValueError:
            return token
        word = _cardinal_word(abs(n))
        if n < 0:
            return f"minus {word}"
        return word
    return _EN_CARDINAL_RE.sub(repl, text)


# ---------------------------------------------------------------------------
# Pass H — decimals
# ---------------------------------------------------------------------------

_EN_DECIMAL_RE = re.compile(
    r"(?<![\d,])(" + _MINUS + r")(\d{1,3}(?:,\d{3})+|\d+)\.(\d+)(?!\d)")
_EN_BARE_DECIMAL_RE = re.compile(r"(?<![\w.,])\.(\d+)(?!\d)")  # "a .38"


def _pass_h_decimals(text: str) -> str:
    def repl(m: re.Match[str]) -> str:
        sign, whole, frac = m.group(1), m.group(2), m.group(3)
        whole_word = _cardinal_word(int(whole.replace(",", "")))
        frac_words = " ".join(_cardinal_word(int(d)) for d in frac)
        prefix = "minus " if sign == "-" else ""
        return f"{prefix}{whole_word} point {frac_words}"
    text = _EN_BARE_DECIMAL_RE.sub(
        lambda m: "point " + " ".join(_cardinal_word(int(d)) for d in m.group(1)),
        text)
    return _EN_DECIMAL_RE.sub(repl, text)


# ---------------------------------------------------------------------------
# Pass I — fractions
# ---------------------------------------------------------------------------

_FRACTION_DENOMINATORS = {
    2: "half", 3: "third", 4: "quarter", 5: "fifth", 6: "sixth",
    7: "seventh", 8: "eighth", 9: "ninth", 10: "tenth",
    11: "eleventh", 12: "twelfth", 16: "sixteenth", 32: "thirty-second",
    64: "sixty-fourth", 100: "hundredth",
}

_EN_FRACTION_RE = re.compile(r"\b(\d+)/(\d+)\b")


def _pass_i_fractions(text: str) -> str:
    """Read `1/2` as a fraction, but only when it actually is one.

    Any `N/M` used to become a fraction, inventing an ordinal for
    whatever denominator it found: `50/50` was read as "fifty fiftieths"
    and `15/75` as "fifteen seventy-fifths". Neither is a fraction —
    they are a pair (an even split, a price pair) — and a listener has
    no way to recover the real text from what came out.

    A genuine fraction needs a proper numerator AND a denominator with a
    natural spoken name. Everything else is a pair, and the slash is read
    as the separator it is.
    """
    def repl(m: re.Match[str]) -> str:
        num = int(m.group(1))
        den = int(m.group(2))
        if den == 0:
            return m.group(0)

        den_word = _FRACTION_DENOMINATORS.get(den)
        # "8/10" is a score and "5/12" a date; "3/16 inch" is a fraction.
        # Tools and screws are measured in sixteenths.
        if den > 8 and den not in {16, 32, 64} and num != 1 and not re.match(
                r"[ -](?:of|inch|inches|miles?|full|empty)\b|[\"']",
                m.string[m.end():m.end() + 8]):
            den_word = None
        if den_word is None or num >= den:
            # A pair, not a fraction. Separate the halves so the cardinal
            # pass reads each as its own number.
            return f"{m.group(1)} {m.group(2)}"

        if num != 1:
            den_word = den_word + "s"
        return f"{_cardinal_word(num)} {den_word}"
    return _EN_FRACTION_RE.sub(repl, text)


# ---------------------------------------------------------------------------
# Pass J — sentence-terminal period normalization
# ---------------------------------------------------------------------------

# Collapse "word . " → "word. " and " ." → "."
_EN_LOOSE_PERIOD_RE = re.compile(r"\s+\.(?!\d)")


def _pass_j_periods(text: str) -> str:
    return _EN_LOOSE_PERIOD_RE.sub(".", text)


# ---------------------------------------------------------------------------
# Pass K — final whitespace collapse
# ---------------------------------------------------------------------------

_EN_MULTI_WS_RE = re.compile(r"[ \t]+")
_EN_MULTI_NL_RE = re.compile(r"\n{3,}")


def _pass_k_whitespace(text: str) -> str:
    text = _EN_MULTI_WS_RE.sub(" ", text)
    text = _EN_MULTI_NL_RE.sub("\n\n", text)
    return text.strip()


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def normalize_english_text(
    text: str,
    *,
    _lang: str | None = None,
) -> str:
    """Normalize English text for TTS audiobook synthesis.

    Pass ordering invariants:
        The passes below run in a fixed sequence. Each bullet explains WHY
        the earlier pass must finish before the later one — reorder any of
        them and the later pass silently produces wrong output. These are
        load-bearing; do not shuffle them without updating this list.

        - A and B must run before C: Pass A strips ISBN/DOI/license noise
          and Pass B maps smart quotes and ellipses to ASCII. Pass C's
          abbreviation regexes only recognise the ASCII forms, so leaving
          typographic quotes or noise tokens around lets abbreviations
          slip through unexpanded.
        - R (URLs/emails) must run before C: Pass R verbalises ``@``,
          ``.``, and ``/`` inside URL and email spans. If C ran first the
          period inside ``foo.com`` would look exactly like the period in
          ``etc.`` or ``Mr.`` and the abbreviation pass would butcher it.
          Claim URL spans first, expand abbreviations second.
        - C must run before D: Pass D (Roman numerals in context) looks
          at the preceding word to decide cardinal vs. regnal vs. leave
          alone. If C has not yet expanded ``Dr.`` / ``Mr.`` the Roman
          detector sees a garbled context word and misclassifies the
          numeral.
        - D must run before S (acronyms): tokens like ``IV``, ``XII``,
          ``MCM`` are valid Roman numerals AND look like acronyms. Pass D
          gets first crack so ``Chapter IV`` becomes ``Chapter four``
          before the acronym pass would read them letter-by-letter.
        - T (typed numbers) runs after R and before Q: it needs ``-``,
          ``%``, ``+`` and ``½`` as signs, and Q turns them into words.
        - M (units) must run before S, which would spell ``16 GB`` as
          ``16 G B``. O (dates) must run before E, which would take the
          day out of ``June 6th, 1944``.
        - E (ordinal digits) must run before F and G: Pass E owns forms
          like ``1st``, ``21st``, ``2nd``. If F or G ran first the bare
          ``1``/``21``/``2`` would be expanded as a year or cardinal and
          the trailing ``st``/``nd`` would be left dangling.
        - L, M, N, O must run before F and G: Pass L (currency), M
          (units), N (time-of-day), and O (dates) each grab typed digit
          patterns that live inside a specific context — ``$5``,
          ``5 km``, ``12:30``, ``March 3, 2020``. Running the broad year
          or cardinal sweeps first would consume the digits as generic
          numbers and the typed passes would have nothing to match.
        - P must run before T: Pass P (telephone) owns phone-shaped digit
          groups like ``212 555 0199``. Pass T reads ``0199`` as a code, and
          the phone pattern would never fire.
        - F must run before G: Pass F (years) recognises four-digit year
          tokens via surrounding prepositions (``in 1917``). Pass G's
          cardinal regex would otherwise read ``1917`` as "one thousand
          nine hundred seventeen" instead of "nineteen seventeen". Years
          first, cardinals second.
        - I and H must run before G: Pass I (fractions) owns ``1/2`` and
          Pass H (decimals) owns ``3.14``. Pass G's cardinal regex would
          otherwise consume the individual digits and the fraction /
          decimal regexes would never see an intact pattern. This is
          called out explicitly in the code comment above the G call.
        - J and K run last: Pass J (sentence-terminal period cleanup) and
          Pass K (whitespace collapse) tidy up the output. They must run
          after every pass that can inject stray whitespace or periods
          (abbreviation expansion, metadata deletion, etc.), otherwise
          the cleanup leaves artefacts behind.

    Args:
        text: Raw English text.
        _lang: Optional language guard used by the dispatcher. When the
            dispatcher routes a non-English request to this module by
            mistake, a ``LanguageMismatchError`` is raised instead of
            silently rewriting Finnish text with English rules.

    Returns:
        Normalized text ready for the TTS engine.
    """
    if _lang is not None and _lang != _MY_LANG:
        from src.tts_normalizer import LanguageMismatchError
        raise LanguageMismatchError(
            f"normalize_english_text called with _lang={_lang!r}; "
            f"this module only handles {_MY_LANG!r}. "
            f"Use src.tts_normalizer.normalize_text instead."
        )
    if not text:
        return text

    try:
        from num2words import num2words  # noqa: F401
    except ImportError:
        # Without num2words we can't expand numbers — return unchanged
        # rather than emit half-normalised junk.
        return text

    text = _pass_a_metadata_strip(text)
    text = _pass_b_whitespace_quotes(text)
    # URLs/emails before C — verbalising `@`, `.`, `/` only inside matched
    # URL spans avoids confusing the abbreviation pass with patterns like
    # `Mr.` or `etc.` that share the period character.
    from src._en_pass_r_urls import _pass_r_urls_emails
    text = _pass_r_urls_emails(text)
    # Phone numbers before everything that reads a group of digits.
    from src._en_pass_p_telephone import _pass_p_telephone
    text = _pass_p_telephone(text)
    # Pass T: times, decades, fractions, ranges and codes, while their
    # signs are still in the text.
    text = _pass_t_typed_numbers(text)
    # Pass Q — symbol expansion (−, ×, ±, ≈, +, = …). After R so a query
    # string's `=` and `+` are inside an already-verbalised URL span
    # instead of being read as arithmetic; before L/M/G so `−90` reaches
    # the currency, unit and cardinal passes as `minus 90` with its digits
    # still in digit form.
    text = expand_symbols(text, _MY_LANG)
    text = _pass_c_abbreviations(text)
    text = _pass_d_roman_in_context(text)
    # Currency BEFORE acronyms. `USD`, `GBP`, `EUR` are three-letter
    # all-caps tokens, so the acronym sweep spells them out — and once
    # `2.5M USD` has become `2.5M U S D` the currency pass no longer
    # recognises it, leaving `M` to be read as "meters" by Pass M. The
    # typed pattern has to claim its text before the generic sweep runs,
    # which is the same rule the Phase 2 comment below states for F and G.
    text = _pass_l_currency(text)
    # Units before the acronyms, which would spell "16 GB" as "16 G B".
    text = _pass_m_units(text)
    text = _pass_n_time(text)
    # Dates before the ordinals: "June 6th, 1944".
    from src._en_pass_o_dates import _pass_o_dates  # lazy: avoid circular import
    text = _pass_o_dates(text)
    text = _pass_e_ordinal_digits(text)
    text = _EN_DIGIT_LETTER_RE.sub(" ", text)
    # Acronyms after D so `IV`, `XII` etc. (handled by Pass D as Roman
    # numerals when in a regnal/cardinal context) aren't pre-empted.
    from src._en_pass_s_acronyms import _pass_s_acronyms
    text = _pass_s_acronyms(text)
    # Pass Q2 — colon ratios ("the input:output ratio is 1:5"). Pass G
    # would expand each side independently and leave the colon standing
    # between two number words ("one:five"). English reads a ratio as
    # "one to five".
    #
    # MUST run after N and before F/G: N has already claimed every clock
    # time, so a colon still sitting between digits here is a ratio, and
    # the digits are still digits for the cardinal sweep to pick up.
    text = _EN_RATIO_RE.sub(r"\1 to \2", text)
    text = _EN_WORD_COLON_RE.sub(" ", text)
    # Pass W — version numbers, after O (dates) and before H (decimals).
    text = _EN_VERSION_RE.sub(lambda m: m.group(0).replace(".", " point "), text)
    text = _pass_f_years(text)
    # Pass V — numeric ranges. The year pass handles `1914-1918`, but
    # nothing claimed `42-45`, so the hyphen stayed welded between two
    # number words: "pages forty-two-forty-five". Finnish has had a range
    # pass since the beginning; English did not.
    #
    # After P and F so phone numbers and year ranges keep their own
    # readings, and before G so both endpoints are still digits.
    # Applied until stable: the pattern consumes the digits either side of
    # a dash, so a chain like `1-2-3` matches only its first pair and the
    # second dash is left welded between two number words. Two passes
    # clear a three-part chain, and the loop is bounded because every pass
    # removes at least one dash.
    text = _EN_DIGIT_CHAIN_RE.sub(_chain_words, text)
    for _ in range(4):
        rewritten = _EN_RANGE_RE.sub(_range_words, text)
        if rewritten == text:
            break
        text = rewritten
    text = _EN_EM_DASH_RE.sub(" - ", text)
    # Fractions and decimals must run BEFORE the cardinal sweep, otherwise
    # G converts the digits in "1/2" or "3.14" individually and the
    # fraction/decimal regexes no longer match.
    text = _pass_i_fractions(text)
    text = _pass_h_decimals(text)
    text = _pass_g_cardinal(text)
    text = _pass_j_periods(text)
    text = _pass_k_whitespace(text)
    return text
