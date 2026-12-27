"""Finnish text normalizer for TTS.

Extracted from ``src/tts_engine.py`` as part of the engine split. The
normalizer runs a fixed sequence of passes (A, B, C, ..., N) that rewrite
Finnish-specific patterns so any downstream TTS engine reads them
correctly. Entry point: :func:`normalize_finnish_text`.

Pure text in / text out. No audio or synthesis dependencies.
"""

from __future__ import annotations

import functools
import re
from typing import Optional

from src.fi_loanwords import apply_loanword_respellings
from src.tts_normalizer_fi_legal import expand_legal_citations
from src.tts_symbols import expand_symbols


# ---------------------------------------------------------------------------
# Finnish text normalization
# ---------------------------------------------------------------------------
#
# Raw PDF text often contains Finnish-specific patterns that TTS engines
# read poorly: bare years ("1500"), century expressions ("1500-luvulla"),
# numeric ranges, page abbreviations, decimals, and elided-hyphen compounds
# ("keski-ja" instead of "keski- ja"). Edge-TTS Noora handles some cases
# server-side but not all; Chatterbox-TTS has no number normalization at
# all. Normalizing before chunking benefits every engine we plug in.
#
# Passes run in a fixed order because earlier patterns must consume their
# digits before the generic "bare integer" fallback rewrites them. For
# example, "1500-luvulla" MUST be handled by pass C before pass G sees a
# loose 1500.

# Pass O — emoji strip.
#
# Removes Unicode emoji from text before any other pass touches it. TTS
# engines either skip them silently, mispronounce them, or (worst case)
# read out the Unicode codepoint name. We strip them entirely because
# audiobook prose almost never uses emoji intentionally; when it does,
# losing them is preferable to hearing "unicorn face" mid-sentence.
#
# The character ranges below cover the main emoji blocks plus their
# modifiers (skin tones, variation selector-16, ZWJ, regional indicators).
# Sourced from Unicode 15.1 "Emoji" property; conservative — Latin-1
# punctuation and dingbats commonly used in books (©, ®, ™, ★) are NOT
# stripped because they often carry meaning.
_FI_EMOJI_RE = re.compile(
    "["
    "\U0001F300-\U0001F5FF"   # Misc symbols & pictographs
    "\U0001F600-\U0001F64F"   # Emoticons (smileys)
    "\U0001F680-\U0001F6FF"   # Transport & map symbols
    "\U0001F700-\U0001F77F"   # Alchemical
    "\U0001F780-\U0001F7FF"   # Geometric shapes extended
    "\U0001F800-\U0001F8FF"   # Supplemental arrows-C
    "\U0001F900-\U0001F9FF"   # Supplemental symbols & pictographs
    "\U0001FA00-\U0001FA6F"   # Chess symbols
    "\U0001FA70-\U0001FAFF"   # Symbols & pictographs extended-A
    "\U0001F1E6-\U0001F1FF"   # Regional indicator symbols (flags)
    "\U0001F3FB-\U0001F3FF"   # Skin tone modifiers
    "\U00002702-\U000027B0"   # Dingbats (✂ ✈ ✉ ✏ ✨ ❌ ❤ etc.)
    "\u2600-\u26FF"           # Misc symbols (☀ ☁ ☎ ⚡ ♻ etc.)
    "\uFE0F"                  # Variation selector-16 (emoji presentation)
    "\u200D"                  # Zero-width joiner (ZWJ sequences)
    "]+",
    flags=re.UNICODE,
)


def _strip_emoji(text: str) -> str:
    """Strip emoji and emoji-related codepoints (Pass O).

    Replaces consecutive emoji runs with a single space so adjacent words
    do not get glued together (`hello👍world` → `hello world`). The final
    whitespace cleanup pass collapses any double spaces.
    """
    return _FI_EMOJI_RE.sub(" ", text)


# Pass A: bibliographic citations — parens containing a 4-digit year and a
# Capitalized publisher-ish token. Conservative: requires BOTH.
_FI_CITE_RE = re.compile(
    r"\s*\(([^()]*?\b[A-ZÅÄÖ][\wäöåÄÖÅ]+[^()]*?\b\d{4}[a-z]?\b[^()]*?)\)"
)

# Pass A extension — metadata paren drop (ISBN/DOI/CC license/etc.)
_FI_METADATA_PAREN_RE = re.compile(
    r"\s*\([^()]*(?:ISBN|DOI|Creative Commons|CC\s*BY|CC0|CC\s*4\.0|eISBN)[^()]*\)",
    re.IGNORECASE,
)

# Pass J1 — ellipsis collapse.
# Replace 3+ ASCII periods surrounded by whitespace/boundary with Unicode ellipsis.
_FI_ELLIPSIS_RE = re.compile(r"(?<!\S)\.{3,}(?!\S)")

# Pass J2 — TOC dot-leader drop.
# Matches 4+ consecutive dots followed by optional whitespace and a digit.
_FI_TOC_DOT_LEADER_RE = re.compile(r"\s*\.{4,}\s*\d+\b")

# Pass J3 — ISBN strip.
# Matches ISBN-13 with or without prefix, with/without hyphens/spaces.
_FI_ISBN_RE = re.compile(
    r"\b(?:ISBN[\s:-]*)?97[89][- ]?\d{1,5}[- ]?\d{1,7}[- ]?\d{1,7}[- ]?\d\b",
    re.IGNORECASE,
)

# Pass B: elided-hyphen Finnish compounds (e.g. "keski-ja" → "keski- ja").
_FI_ELIDED_HYPHEN_RE = re.compile(
    r"(\w+)-(ja|tai|eli|sekä)\b", re.IGNORECASE
)

# Final-pass whitespace tidy (run once per chunk).
_FI_WHITESPACE_CLEANUP_RE = re.compile(r"[ \t]+")
_FI_SPACE_BEFORE_PUNCT_RE = re.compile(r" +([.,;:!?])")

# Pass K: Finnish abbreviation expansion.
#
# Expands common Finnish abbreviations to their full spoken forms.
# Must run before Pass C (century expressions) so that abbreviation
# periods do not interfere with period-sensitive downstream patterns.
# All expansions are emitted in lowercase regardless of input case.
#
# The `tri` trigger is special — it has no trailing period and only
# expands before a space + capital letter (a person's name).

# Abbreviation table — lexicon lives in data/fi_abbreviations.yaml.
@functools.lru_cache(maxsize=1)
def _fi_abbrev_map() -> dict[str, str]:
    from src._yaml_data import load_yaml
    raw = load_yaml("fi_abbreviations") or {}
    return {str(k): str(v) for k, v in raw.items()}


@functools.lru_cache(maxsize=1)
def _fi_abbrev_re() -> re.Pattern[str]:
    # Build one regex alternation sorted longest-first to prevent partial matches.
    keys = sorted(_fi_abbrev_map(), key=len, reverse=True)
    if not keys:
        return re.compile(r"(?!x)x")
    return re.compile(
        r"\b(" + "|".join(re.escape(k) for k in keys) + r")",
        re.IGNORECASE,
    )

# `tri` without period: only expand when followed by space + capital letter
# (i.e. a person's name). Word boundary at start; lookahead for the name.
_FI_TRI_RE = re.compile(r"\btri(?=\s+[A-ZÄÖÅ])")


def _expand_abbreviations(text: str) -> str:
    """Expand Finnish abbreviations to their full spoken forms (Pass K).

    Uses a case-insensitive match and always emits the lowercase expansion.
    The special case `tri` (without a period) is expanded to `tohtori` only
    when immediately followed by a space and a capital letter (a person's name).
    """
    abbrev_map = _fi_abbrev_map()

    def _abbrev_sub(m: re.Match) -> str:
        key = m.group(1).lower()
        # eKr. and jKr. have mixed case keys — look up both variants
        expansion = abbrev_map.get(key)
        if expansion is None:
            # Try original capitalisation (for eKr. / jKr.)
            expansion = abbrev_map.get(m.group(1))
        return expansion if expansion is not None else m.group(1)

    text = _fi_abbrev_re().sub(_abbrev_sub, text)
    text = _FI_TRI_RE.sub("tohtori", text)
    return text


# Pass T: Finnish date and clock-time expansion.
#
# Catches two common formats that downstream digit passes (D/F/G) would
# otherwise mangle:
#
#   - Numeric date `D.M.YYYY` or `DD.MM.YYYY` (Finnish convention) →
#     "{day-ordinal} {month-name-partitive} {year-cardinal}".
#     Example: "14.4.2026" → "neljästoista huhtikuuta kaksituhatta
#     kaksikymmentäkuusi". Requires a 4-digit year so we don't eat
#     decimal numbers like "3.14" or version strings like "1.0.2".
#
#   - Clock time: a `klo` / `kello` prefix (including a compound such as
#     `herätyskello`), optionally with up to two words in between, then one
#     or more `HH:MM[:SS]` joined by a dash or `ja`.
#     Example: "Kello on nyt 20:30" → "Kello on nyt kaksikymmentä
#     kolmekymmentä"; "klo 20:05" → "kello kaksikymmentä nolla viisi".
#     A minute is not a bare cardinal: the leading zero is spoken, and a
#     whole hour drops the minutes entirely.
#     Standalone `HH:MM` without a prefix is NOT touched, to avoid mangling
#     sports scores, ratios, or chapter numbering.
#
# Must run BEFORE Pass C (centuries: `1500-luvulla` doesn't collide here
# but date passes care about period-separated digits), Pass D (numeric
# ranges: would split the day-month-year on the dots... actually D only
# touches dashes, so no conflict — but ordering kept conservative), Pass
# F (decimals: `14.4.2026` looks like decimal `14.4` to F), and Pass G
# (cardinal expansion: would expand each digit run independently).
# Order relative to Pass K is irrelevant — Pass K targets word
# abbreviations like `klo.`, while this pass matches `klo` with no
# trailing period (the in-time form). Both `klo` and `kello` are
# accepted as the prefix here for robustness.

# Finnish month names — partitive form ("of June", "of April"). The
# partitive is the form used after an ordinal day in spoken date
# readouts ("neljäs huhtikuuta", "kolmas tammikuuta").
_FI_MONTH_PARTITIVE: tuple[str, ...] = (
    "tammikuuta",   # 1
    "helmikuuta",   # 2
    "maaliskuuta",  # 3
    "huhtikuuta",   # 4
    "toukokuuta",   # 5
    "kesäkuuta",    # 6
    "heinäkuuta",   # 7
    "elokuuta",     # 8
    "syyskuuta",    # 9
    "lokakuuta",    # 10
    "marraskuuta",  # 11
    "joulukuuta",   # 12
)

# Date: `D.M.YYYY` or `DD.MM.YYYY`. 4-digit year is mandatory so the
# regex doesn't accidentally swallow decimal numbers or version strings.
_FI_DATE_RE = re.compile(r"\b(\d{1,2})\.(\d{1,2})\.(\d{4})\b")

# Clock time: `klo` / `kello`, optionally with a linking verb, then HH:MM.
# The prefix stays mandatory to avoid eating ratios, sports scores and
# chapter ranges, but requiring it to sit IMMEDIATELY before the digits was
# too strict for ordinary Finnish: "Kello on 20:30" fell through to the
# colon-ratio pass and was read "kaksikymmentä kolmeenkymmeneen", i.e.
# "twenty to thirty". The linking verb is captured and preserved so the
# sentence still reads as written. The hour and minute are validated in the
# substitution function (0–23, 0–59).
# One clock time, optionally with seconds. The seconds group matters: without
# it `(\d{2})\b` stopped at the second colon of HH:MM:SS and left the seconds
# stranded, where a later pass welded them on with a hyphen.
_FI_ONE_TIME = r"\d{1,2}:\d{2}(?::\d{2})?"

# A clock time, its prefix, and any further times joined to it.
#
# The prefix stays mandatory: a bare `HH:MM` is genuinely ambiguous with a
# sports score, a ratio or a chapter range, and guessing wrong there is worse
# than missing a time.
#
# What it allows has widened three times over, because each narrower version
# left ordinary Finnish falling through to the colon-ratio pass and being read
# as "twenty TO thirty":
#
#   * `\w*kello` matches a compound noun, so "Herätyskello on 7:00" and
#     "Seinäkello on 20:30" work. The trailing `\b` keeps "kellotaulu" out,
#     since the word must END in kello.
#   * Up to two intervening words, so "Kello on nyt 20:30" and "Kello oli
#     tasan 20:30" match. Enumerating verb forms did not survive contact with
#     real sentences.
#   * A run of times joined by a dash or "ja", so "Kello on 12:30 ja 13:45"
#     and "kello 20:30-21:45" convert BOTH. Claiming only the first left half
#     the sentence reading as a ratio.
_FI_TIME_RE = re.compile(
    r"\b(?P<prefix>\w*kello|klo)\b"
    r"(?P<mid>(?:\s+\w+){0,2}?)"
    rf"\s+(?P<times>{_FI_ONE_TIME}(?:\s*(?:[-–]|ja)\s*{_FI_ONE_TIME})*)",
    re.IGNORECASE,
)

# Splits a run of times into times and the separators between them.
_FI_TIME_SPLIT_RE = re.compile(r"\s*([-–]|ja)\s*")


def _match_case(source: str, word: str) -> str:
    """Give ``word`` the capitalisation ``source`` was written with.

    `klo` is spoken in full as "kello", and lower-casing it unconditionally
    started sentences with a lower-case word: "Klo 20:30 alkaa esitys" became
    "kello ... alkaa esitys". The same sentence got two different treatments
    depending on which spelling the writer used.
    """
    if source.isupper():
        return word.upper()
    if source[:1].isupper():
        return word[:1].upper() + word[1:]
    return word


def _expand_dates_and_times(text: str) -> str:
    """Expand Finnish dates and clock times to spoken form (Pass T).

    Date format: ``D.M.YYYY`` → ``{day-ordinal} {month-partitive} {year}``.
    Time format: a ``klo`` / ``kello`` prefix, optionally with up to two
    words after it, then one or more ``HH:MM[:SS]`` joined by a dash or
    ``ja``. The prefix and any intervening words are echoed back so the
    sentence still reads as written.

    Invalid dates (day > 31, month > 12) and invalid times (hour > 23,
    minute > 59) are left unchanged so that pathological inputs fall
    through to the later passes unmolested.
    """
    try:
        from num2words import num2words  # type: ignore
    except ImportError:
        return text

    def _date_sub(m: re.Match[str]) -> str:
        day = int(m.group(1))
        month = int(m.group(2))
        year = int(m.group(3))
        if not (1 <= day <= 31 and 1 <= month <= 12):
            return m.group(0)
        try:
            day_word = num2words(day, lang="fi", to="ordinal")
            year_word = num2words(year, lang="fi")
        except (NotImplementedError, OverflowError, ValueError, TypeError):
            return m.group(0)
        month_word = _FI_MONTH_PARTITIVE[month - 1]
        return f"{day_word} {month_word} {year_word}"

    def _clock_words(token: str):
        """One HH:MM[:SS] as spoken Finnish, or None if it is not a time."""
        parts = [int(x) for x in token.split(":")]
        hour, minute = parts[0], parts[1]
        second = parts[2] if len(parts) > 2 else None
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            return None
        if second is not None and not (0 <= second <= 59):
            return None
        try:
            words = [num2words(hour, lang="fi")]
            # A minute is NOT a bare cardinal. "20:05" read as "kaksikymmentä
            # viisi" is twenty-five, and "20:00" as "kaksikymmentä nolla" is
            # "twenty zero". Finnish says the leading zero out loud and drops
            # the minutes entirely on the hour.
            if minute or second is not None:
                if minute < 10:
                    words.append("nolla")
                words.append(num2words(minute, lang="fi"))
            if second is not None:
                if second < 10:
                    words.append("nolla")
                words.append(num2words(second, lang="fi"))
        except (NotImplementedError, OverflowError, ValueError, TypeError):
            return None
        return " ".join(words)

    def _time_sub(m: re.Match[str]) -> str:
        prefix, mid, times = m.group("prefix"), m.group("mid"), m.group("times")
        pieces = _FI_TIME_SPLIT_RE.split(times)
        spoken = []
        for piece in pieces:
            if piece in {"-", "–"}:
                # A range. Rendered as a plain gap rather than a word: nothing
                # here knows whether the writer meant "from ... to" or a list,
                # and inventing either would be worse than leaving the pause.
                spoken.append(" ")
                continue
            if piece == "ja":
                spoken.append(" ja ")
                continue
            words = _clock_words(piece)
            if words is None:
                # An impossible time. Leave the WHOLE match untouched so the
                # input falls through unmolested rather than half-converted.
                return m.group(0)
            spoken.append(words)
        spoken_prefix = (
            _match_case(prefix, "kello") if prefix.lower() == "klo" else prefix
        )
        return f"{spoken_prefix}{mid} " + "".join(spoken).strip()

    text = _FI_DATE_RE.sub(_date_sub, text)
    text = _FI_TIME_RE.sub(_time_sub, text)
    return text


# Pass N: Finnish acronym expansion (known whitelist + letter-by-letter fallback).
#
# Step 1 — expand a fixed set of acronyms to their Finnish spoken forms
# (``_expand_acronyms``). Matching is exact-case and word-boundary anchored so
# that:
#   - lowercase `eu` (negative prefix) is NOT expanded
#   - inflected forms like `NATOn` or `EU:n` may or may not match depending
#     on whether the boundary falls (see _expand_acronyms docstring)
#
# Step 2 — letter-by-letter fallback (``_expand_acronym_fallback``) for
# 2–5 letter ALL-CAPS tokens that survived step 1. Spells them with spaces
# between letters so Chatterbox reads "XKJ" as three separate letters
# instead of trying to pronounce it as a garbled word. Accented Finnish
# uppercase (Ä, Ö, Å) stays out of ``[A-Z]`` so real Finnish all-caps
# words like "SÄÄ" and "TYÖ" are naturally excluded. Headings (a run of
# 3+ all-caps tokens) are left alone to keep chapter titles readable.
#
# Run AFTER Pass K (abbreviations) and BEFORE Pass M (units).

# Acronym lookup — lexicon lives in data/fi_acronyms.yaml.
@functools.lru_cache(maxsize=1)
def _fi_acronym_lookup() -> dict[str, str]:
    from src._yaml_data import load_yaml
    raw = load_yaml("fi_acronyms") or {}
    return {str(k): str(v) for k, v in raw.items()}


@functools.lru_cache(maxsize=1)
def _fi_acronym_re() -> re.Pattern[str]:
    # Build a regex alternation sorted longest-first so `ABGB` matches
    # before `BGB`, etc. Case-sensitive: `EU` ≠ `eu` (negative prefix).
    keys = sorted(_fi_acronym_lookup(), key=len, reverse=True)
    if not keys:
        return re.compile(r"(?!x)x")
    return re.compile(
        r"\b(" + "|".join(re.escape(k) for k in keys) + r")\b"
    )


def _expand_acronyms(text: str) -> str:
    """Expand known Finnish/legal acronyms to their spoken forms (Pass N).

    Matching is exact-case and word-boundary anchored (\\b). Consequences:
    - ``EU:n`` — the colon is a non-word character so ``\\b`` fires between
      ``EU`` and ``:``, meaning ``EU`` IS matched and expanded.
    - ``NATOn`` — ``O`` and ``n`` are both word characters so no ``\\b``
      boundary exists inside the token; ``NATO`` is NOT matched.
    - ``ABGB-laki`` — the hyphen is a non-word character so ``\\b`` fires
      between ``ABGB`` and ``-``; ``ABGB`` IS matched and expanded.
    - Unknown all-caps tokens are left unchanged (no heuristic fallback).
    """
    lookup = _fi_acronym_lookup()

    def _sub(m: re.Match) -> str:
        key = m.group(1)
        value = lookup[key]
        # Spell-out entries — the value is the key's letters written as
        # space-separated SINGLE letters (e.g. "WTO": "W T O", "PDF": "P D F").
        # Read these as Finnish letter names so the model doesn't mispronounce
        # bare letters. A word value like "Nato" is NOT a spell-out (its tokens
        # aren't all single letters), so it passes through unchanged.
        parts = value.split()
        if (
            len(parts) >= 2
            and all(len(p) == 1 for p in parts)
            and value.replace(" ", "").upper() == key.upper()
        ):
            return _fi_spell_letters(key)
        return value
    return _fi_acronym_re().sub(_sub, text)


# --- Pass N step 2: letter-by-letter fallback for unknown all-caps tokens ---
#
# 2-4 uppercase A-Z letters, bounded by word boundaries. The upper bound is
# 4 (not 5) so real Finnish words commonly written in all caps in headings
# or emphasis (e.g. "RAJAT", "HÄNEN") are not spelled out. Accented letters
# (Ä, Ö, Å) are also excluded — all-caps Finnish words that contain them
# (SÄÄ, TYÖ, PÄÄ) are real words that the TTS model can already read.
_FI_ACRONYM_FALLBACK_RE = re.compile(r"\b[A-Z]{2,4}\b")

# Common short Finnish words that sometimes appear in all-caps inside
# prose (emphasis, OCR artifacts, contrived test fixtures). These must
# NOT be spelled letter-by-letter. This list is intentionally small —
# grow it when a real audiobook flags a regression.
_FI_NONACRONYM_WORDS: frozenset[str] = frozenset({
    "JA", "JO", "ON", "OS", "SE", "EI", "EN",
    "JOS", "KUN", "NYT", "MUT", "TAI", "MIT", "NIN",
    # Technical acronyms that Finnish speakers say as words rather than
    # spell. Without these a post about software gets "jii äs oo än"
    # where every reader says "json".
    "JSON", "YAML", "JPEG", "GIF", "CUDA", "LORA",
})

# Used for the heading-run heuristic: a whitespace-separated token that is
# entirely uppercase Latin letters (any length >= 2). Accented chars are
# allowed here because a heading like "VAARALLISIA SÄÄTILOJA" still reads
# as a heading even though it contains Ä.
_FI_ALLCAPS_NEIGHBOR_RE = re.compile(r"^[A-ZÅÄÖ]{2,}$")


def _fi_is_allcaps_neighbor(tok: str) -> bool:
    """Return True if ``tok`` looks like another ALL-CAPS word."""
    if not tok:
        return False
    # Strip trailing punctuation so "LUKU," still counts as a heading token.
    stripped = tok.strip(".,:;!?\"'()[]{}")
    return bool(_FI_ALLCAPS_NEIGHBOR_RE.match(stripped))


def _fi_heading_run_spans(text: str) -> list[tuple[int, int]]:
    """Return (start, end) spans for runs of 3+ consecutive ALL-CAPS
    (length >= 2) whitespace-separated tokens. Tokens inside these spans
    are treated as headings and left alone by the fallback."""
    spans: list[tuple[int, int]] = []
    tokens: list[tuple[int, int, str]] = []
    for m in re.finditer(r"\S+", text):
        tokens.append((m.start(), m.end(), m.group(0)))

    i = 0
    n = len(tokens)
    while i < n:
        if _fi_is_allcaps_neighbor(tokens[i][2]):
            j = i
            while j < n and _fi_is_allcaps_neighbor(tokens[j][2]):
                j += 1
            if j - i >= 3:
                spans.append((tokens[i][0], tokens[j - 1][1]))
            i = j
        else:
            i += 1
    return spans


def _fi_in_heading_run(spans: list[tuple[int, int]], start: int, end: int) -> bool:
    for s, e in spans:
        if s <= start and end <= e:
            return True
    return False


# Finnish names of the letters. An acronym like "GDPR" must be spelled as the
# spoken letter NAMES ("gee dee pee är"), not left as bare letters "G D P R" —
# the TTS model guesses the wrong sounds for bare letters (it read "P" as
# "paa" and "R" as "ar" instead of "pee"/"är"). Reading real words fixes the
# whole class of acronym mispronunciation, known or unknown.
_FI_LETTER_NAMES: dict[str, str] = {
    "A": "aa", "B": "bee", "C": "see", "D": "dee", "E": "ee", "F": "äf",
    "G": "gee", "H": "hoo", "I": "ii", "J": "jii", "K": "koo", "L": "äl",
    "M": "äm", "N": "än", "O": "oo", "P": "pee", "Q": "kuu", "R": "är",
    "S": "äs", "T": "tee", "U": "uu", "V": "vee", "W": "kaksoisvee",
    "X": "äks", "Y": "yy", "Z": "tseta", "Å": "ruotsalainen oo",
    "Ä": "ää", "Ö": "öö",
}


def _fi_spell_letters(token: str) -> str:
    """Spell an acronym as Finnish letter-name words ("GDPR" -> "gee dee pee är").

    A letter with no known name (a digit, say) is read on its own; the digit
    passes through to num2words downstream.
    """
    return " ".join(_FI_LETTER_NAMES.get(ch.upper(), ch) for ch in token)


# Letters whose names end in a consonant take a vowel before an ending
# ("PDF:n" is said "pee dee äffän"), so they inflect from the long name.
_FI_LONG_LETTER_NAMES: dict[str, str] = {
    "F": "äffä", "L": "ällä", "M": "ämmä", "N": "ännä", "R": "ärrä",
    "S": "ässä", "X": "äksä",
}

# At least two letters, first and last upper-case ("EU", "StGB"), then the
# colon and a short ending. `M:n` and `README:en` are left to Pass Y.
_FI_INFLECTED_ACRONYM_RE = re.compile(r"\b([A-Z][A-Za-z]*[A-Z]):([a-zäö]{1,7})\b")


def _inflect_acronyms(text: str) -> str:
    """Join a colon ending to a spoken acronym (``EU:n`` -> ``ee uun``).

    The writer picks the ending to fit the way the acronym is SAID, letter by
    letter (``EU:hun`` = "ee uuhun", ``USA:ssa`` = "uu äs aassa"). So the
    ending attaches to the last letter's name and never to a written-out form:
    "Euroopan unioni" plus "n" is not a Finnish word. Acronyms read as words
    take the ending directly (``NATO:n`` -> ``Naton``).

    Runs before :func:`_expand_acronyms`. What it cannot join is left for the
    later passes.
    """
    lookup = _fi_acronym_lookup()

    def _sub(m: re.Match[str]) -> str:
        token, ending = m.groups()
        value = lookup.get(token)
        if value is not None and value.upper() == token:
            return value + ending  # said as a word, e.g. "Nato"
        if value is None and (
            not _FI_ACRONYM_FALLBACK_RE.fullmatch(token)
            or token in _FI_NONACRONYM_WORDS
        ):
            return m.group(0)
        last = token[-1]
        name = _FI_LONG_LETTER_NAMES.get(last) or _FI_LETTER_NAMES[last]
        if ending[0] in "aeiouyäö":
            if last not in _FI_LONG_LETTER_NAMES or ending[0] not in "äi":
                return m.group(0)
            name = name[:-1]  # "PDF:ää" -> "äffää", "PDF:iä" -> "äffiä"
        return f"{_fi_spell_letters(token[:-1])} {name}{ending}"

    return _FI_INFLECTED_ACRONYM_RE.sub(_sub, text)


def _expand_acronym_fallback(text: str) -> str:
    """Spell unknown 2-5 letter ALL-CAPS tokens as Finnish letter names.

    Runs after :func:`_expand_acronyms`, so any token listed in
    ``data/fi_acronyms.yaml`` has already been replaced with its Finnish
    spoken form and won't reach this pass. Idempotent: once a token
    becomes ``X K J``, the individual letters are length 1 and no longer
    match the 2-5 letter pattern.

    Caveats:
    - Common short Finnish words (``JA``, ``ON``, ``NYT`` etc.) are
      protected by ``_FI_NONACRONYM_WORDS``; grow that set if a new
      regression surfaces.
    - A single all-caps token inside a 3+ all-caps heading run is left
      alone via :func:`_fi_heading_run_spans`.
    - Tokens of 5+ characters (often Finnish words written as chapter
      headings, e.g. ``RAJAT``) never match the regex and are always
      left alone.
    """
    if not text:
        return text

    heading_spans = _fi_heading_run_spans(text)

    def _sub(m: re.Match[str]) -> str:
        tok = m.group(0)
        if tok in _FI_NONACRONYM_WORDS:
            return tok
        if _fi_in_heading_run(heading_spans, m.start(), m.end()):
            return tok
        return _fi_spell_letters(tok)

    return _FI_ACRONYM_FALLBACK_RE.sub(_sub, text)


# Pass M: measurement unit / currency symbol expansion.
#
# Replaces numeric-prefixed unit symbols with their Finnish partitive forms
# so Pass G's governor detection sees `5 prosenttia` and picks nominative
# from `_FI_GOVERNOR_AFTER["prosenttia"]`.  Must run before Pass C/D/F/G.
#
# Units are ordered longest-first in the alternation to avoid partial matches
# (e.g. `°C` before bare `C`, `km` before bare `m`).

# Unit/currency table — lexicon lives in data/fi_units.yaml. The order
# of entries in the YAML is preserved by safe_load because it is written
# as a YAML sequence; we rely on that order for multi-char-first regex
# alternation (e.g. `km` before `m`, `°C` before `C`).
@functools.lru_cache(maxsize=1)
def _fi_unit_map() -> list[tuple[str, str]]:
    from src._yaml_data import load_yaml
    raw = load_yaml("fi_units") or []
    return [(str(pair[0]), str(pair[1])) for pair in raw]


@functools.lru_cache(maxsize=1)
def _fi_unit_re() -> re.Pattern[str]:
    # Build a single regex: (-?\d+(?:[.,]\d+)?)\s*(<unit>) followed by a
    # negative lookahead for word characters so word-character units like
    # `km` are not greedily matched mid-word, while symbol units like
    # `%` and `€` (which are non-word chars and don't support `\b`) still
    # match correctly. Units follow the YAML order (longest-first).
    units = _fi_unit_map()
    if not units:
        return re.compile(r"(?!x)x")
    return re.compile(
        r"(-?\d+(?:[.,]\d+)?)\s*("
        + "|".join(re.escape(sym) for sym, _ in units)
        + r")(?!\w)",
    )


@functools.lru_cache(maxsize=1)
def _fi_unit_lookup() -> dict[str, str]:
    return {sym: word for sym, word in _fi_unit_map()}


# Dollar sign precedes the number: $5 → 5 dollaria
_FI_DOLLAR_RE = re.compile(r"\$\s*(\d+(?:[.,]\d+)?)")

# Section sign (§) precedes the number: § 242 → pykälä 242. The output
# `pykälä` then acts as a before-governor for Pass G, which emits the
# number in nominative by default. In the rare case the surrounding
# prose already contains `pykälässä` or similar, both governors are
# visible to Pass G's ±3-word scan; the nearer one wins (typically the
# inserted `pykälä` at distance 1).
_FI_SECTION_SIGN_RE = re.compile(r"§\s*(?=\d)")


def _expand_unit_symbols(text: str) -> str:
    """Expand numeric unit symbols to Finnish partitive forms (Pass M).

    Keeps the digit token in place so Pass G's governor table can still
    detect the unit word and assign nominative case to the numeral.
    """
    # Dollar sign: prefix form — convert first.
    text = _FI_DOLLAR_RE.sub(r"\1 dollaria", text)

    # Section sign (§): prefix form — `§ 242` → `pykälä 242`.
    text = _FI_SECTION_SIGN_RE.sub("pykälä ", text)

    lookup = _fi_unit_lookup()

    def _unit_sub(m: re.Match) -> str:
        number = m.group(1)
        sym = m.group(2)
        word = lookup.get(sym, sym)
        return f"{number} {word}"

    return _fi_unit_re().sub(_unit_sub, text)


# Pass C: century/era expressions — digit + "-luku" declension suffix.
# Suffix list lives in data/fi_century_suffixes.yaml.
@functools.lru_cache(maxsize=1)
def _fi_century_suffixes() -> tuple[str, ...]:
    from src._yaml_data import load_yaml
    raw = load_yaml("fi_century_suffixes") or []
    return tuple(str(s) for s in raw)


@functools.lru_cache(maxsize=1)
def _fi_century_re() -> re.Pattern[str]:
    suffixes = _fi_century_suffixes()
    if not suffixes:
        return re.compile(r"(?!x)x")
    return re.compile(r"(\d+)-(" + "|".join(suffixes) + r")\b")

# Pass D: numeric ranges. Matches 1–4 digit numbers on both sides of
# a hyphen or en-dash so short ranges like `sivuilta 42-45` also get
# their endpoints inflected by Pass G's governor detection. The dash
# is replaced with a space so Pass G's tokenizer sees two separate
# `num` tokens and each one independently looks up ±3 word tokens for
# a governor. Ranges without a governor (bare `5-2` arithmetic) fall
# back to nominative on both endpoints, which is acceptable for TTS.
# Up to six digits per endpoint. Four left a longer range with its dash
# welded between two number words. Safe to widen now that Pass U joins
# thousands groups BEFORE this runs — a joined `24000-30000` is six
# digits a side and would otherwise never be split.
_FI_RANGE_RE = re.compile(r"(\d{1,6})\s*[-–]\s*(\d{1,6})\b")

# Pass E: "s. 42" / "ss. 42-45" page abbreviation. Expand ONLY the
# abbreviation; leave the digits for Pass G so governor-aware case
# detection can inflect the number via `sivu`/`sivut` context.
_FI_PAGE_RE = re.compile(r"\bs(s?)\.\s+(?=\d)")

# Pass F: decimals (comma or dot separator).
_FI_DECIMAL_RE = re.compile(r"(\d+)[.,](\d+)")

# Pass G: tokenizer for governor-aware integer expansion. Matches either
# a digit run (number), a word (letters incl. Finnish diacritics), or a
# single non-space character (punctuation). We walk the tokens and look
# ±3 WORD tokens around each number for a grammatical governor.
_FI_TOKEN_RE = re.compile(
    r"(?P<num>\d+)|(?P<word>[^\W\d_]+)|(?P<other>[^\s])",
    re.UNICODE,
)

# Governor-word → num2words case. "Before" governors sit left of the
# number (`vuonna 1905`, `sivulta 42`); "after" governors sit right
# (`5 prosenttia`, `3 kertaa`). All keys are lowercase. The tables live
# in data/fi_governors.yaml and are the machine-readable form of
# `docs/finnish_governor_cases.md` and `docs/finnish_normalizer_design.md`
# §1. Add new entries by lemma, not by surface form — morphology is
# handled by listing each case form we care about as its own key.
@functools.lru_cache(maxsize=1)
def _fi_governors() -> tuple[dict[str, str], dict[str, str], frozenset[str]]:
    from src._yaml_data import load_yaml
    raw = load_yaml("fi_governors") or {}
    before = {str(k): str(v) for k, v in (raw.get("before") or {}).items()}
    after = {str(k): str(v) for k, v in (raw.get("after") or {}).items()}
    year_g = frozenset(str(w) for w in (raw.get("year_governors") or []))
    return before, after, year_g



# Pass L: Roman numeral expansion.
#
# Matches sequences of 2+ Roman-numeral capital letters at word boundaries.
# The lookahead `(?=[IVXLCDM]{2,}\b)` excludes standalone `I`, `V`, `X`, etc.
# so the English pronoun "I" and single-letter abbreviations are never touched.
_FI_ROMAN_RE = re.compile(
    r"\b(?=[IVXLCDM]{2,}\b)(M{0,4}(?:CM|CD|D?C{0,3})(?:XC|XL|L?X{0,3})(?:IX|IV|V?I{0,3}))\b"
)

# Roman numeral context sets — vocabulary lives in data/fi_roman_contexts.yaml.
#
# blacklist         — modern acronyms that also look Roman (DC, LCD, ...).
# regnal_names      — royal first names (ordinal reading when they precede).
# titles            — regnal/ecclesial titles (ordinal reading when they precede).
# ordinal_before    — section keywords (ordinal when before).
# ordinal_after     — century/chapter keywords (ordinal when after).
@functools.lru_cache(maxsize=1)
def _fi_roman_contexts() -> dict[str, frozenset[str]]:
    from src._yaml_data import load_yaml
    raw = load_yaml("fi_roman_contexts") or {}
    return {
        "blacklist": frozenset(str(w) for w in (raw.get("blacklist") or [])),
        "regnal_names": frozenset(
            str(w) for w in (raw.get("regnal_names") or [])
        ),
        "titles": frozenset(str(w) for w in (raw.get("titles") or [])),
        "ordinal_before": frozenset(
            str(w) for w in (raw.get("ordinal_before") or [])
        ),
        "ordinal_after": frozenset(
            str(w) for w in (raw.get("ordinal_after") or [])
        ),
    }


def _roman_to_int(s: str) -> Optional[int]:
    """Convert a Roman numeral string to an integer, or None if invalid.

    Uses the standard subtractive algorithm. Returns None for the empty
    string (which the regex may produce for a zero-valued match) or for
    sequences that are not canonical standard Roman numerals (e.g. IIII).
    Validation: round-trip the result back through a canonical encoder and
    compare — if they differ, the input was non-canonical.
    """
    if not s:
        return None
    val_map = {"I": 1, "V": 5, "X": 10, "L": 50,
               "C": 100, "D": 500, "M": 1000}
    total = 0
    prev = 0
    for ch in reversed(s):
        v = val_map.get(ch)
        if v is None:
            return None
        if v < prev:
            total -= v
        else:
            total += v
        prev = v
    if total <= 0:
        return None
    # Validate canonicity: re-encode and compare.
    n = total
    parts: list[str] = []
    for arabic, roman in (
        (1000, "M"), (900, "CM"), (500, "D"), (400, "CD"),
        (100, "C"), (90, "XC"), (50, "L"), (40, "XL"),
        (10, "X"), (9, "IX"), (5, "V"), (4, "IV"), (1, "I"),
    ):
        while n >= arabic:
            parts.append(roman)
            n -= arabic
    canonical = "".join(parts)
    return total if canonical == s else None


def _expand_roman_numerals(text: str) -> str:
    """Expand Roman numerals to Finnish spoken forms (Pass L).

    For each Roman numeral token (2+ letters, word-boundary anchored):
    - Skip blacklisted acronyms (DC, LCD, CV, etc.).
    - Classify as ORDINAL when preceded by a regnal name/title or
      section keyword, or followed by century/chapter keywords.
    - Fall back to CARDINAL in all other cases.
    - If _roman_to_int returns None (invalid/non-canonical), leave unchanged.
    """
    try:
        from num2words import num2words  # type: ignore
    except ImportError:
        return text

    # Tokenize once to allow ±2 word-token look-around.
    tokens: list[tuple[str, str, int, int]] = []
    for m in _FI_TOKEN_RE.finditer(text):
        if m.group("num") is not None:
            kind = "num"
        elif m.group("word") is not None:
            kind = "word"
        else:
            kind = "other"
        tokens.append((kind, m.group(0), m.start(), m.end()))

    # Map character position → token index for fast lookup.
    pos_to_tok: dict[int, int] = {tok[2]: i for i, tok in enumerate(tokens)}

    def _nearby_words(tok_idx: int, step: int, limit: int = 2) -> list[str]:
        """Return up to `limit` word-token values in direction `step`."""
        result: list[str] = []
        j = tok_idx + step
        while 0 <= j < len(tokens) and len(result) < limit:
            if tokens[j][0] == "word":
                result.append(tokens[j][1])
            j += step
        return result

    parts: list[str] = []
    cursor = 0
    ctx = _fi_roman_contexts()

    for m in _FI_ROMAN_RE.finditer(text):
        token_str = m.group(0)
        # Blacklist check (case-sensitive on upper form).
        if token_str.upper() in ctx["blacklist"]:
            continue
        n = _roman_to_int(token_str)
        if n is None:
            continue

        # Find token index for context look-around.
        tok_idx = pos_to_tok.get(m.start())
        is_ordinal = False
        if tok_idx is not None:
            before_words = _nearby_words(tok_idx, -1)
            after_words = _nearby_words(tok_idx, +1)
            # Regnal name or title immediately before → ordinal.
            if before_words and (
                before_words[0] in ctx["regnal_names"]
                or before_words[0] in ctx["titles"]
            ):
                is_ordinal = True
            # Section keyword before → ordinal.
            elif before_words and before_words[0] in ctx["ordinal_before"]:
                is_ordinal = True
            # Century/chapter keyword after → ordinal.
            elif after_words and after_words[0] in ctx["ordinal_after"]:
                is_ordinal = True

        if is_ordinal:
            try:
                replacement = num2words(n, lang="fi", to="ordinal")
            except (NotImplementedError, OverflowError, ValueError, TypeError):
                replacement = num2words(n, lang="fi")
        else:
            replacement = num2words(n, lang="fi")

        parts.append(text[cursor:m.start()])
        parts.append(replacement)
        cursor = m.end()

    parts.append(text[cursor:])
    return "".join(parts)


# Pass H: split glued Finnish compound-number morphemes.
#
# num2words 0.5.14 emits Finnish compound numbers with the hundreds and
# tens morphemes glued to whatever follows — e.g. 1889 nominative
# "tuhat kahdeksansataakahdeksankymmentäyhdeksän". Chatterbox-TTS then
# tokenizes the glued word as one giant token and mispronounces it.
# We insert a space after every case-inflected form of `sata` and
# `kymmenen` when another morpheme is glued on. Standalone teens like
# "viisitoista" (15) are unaffected — they do not contain these stems.
#
# ORDERING MATTERS. The alternation must try partitive forms
# (`sataa`, `kymmentä`) BEFORE illative forms (`sataan`,
# `kymmeneen`) because inside a nominative compound number like
# `kaksisataaneljäkymmentäkaksi` the literal substring `sataan`
# appears (the `n` belongs to the following `neljäkymmentä`
# morpheme). If the regex tried `sataan` first it would steal that
# `n` and emit `kaksisataan eljäkymmentäkaksi` — clearly wrong.
# Trying `sataa` first matches and splits correctly. Do NOT resort
# by length here; the order below is the correctness guarantee.
_FI_MORPHEME_STEMS: tuple[str, ...] = (
    # Partitive (base) — most common in compound numbers, must win.
    "sataa",
    "kymmentä",
    # Genitive.
    "sadan",
    "kymmenen",
    # Inessive.
    "sadassa",
    "kymmenessä",
    # Elative.
    "sadasta",
    "kymmenestä",
    # Adessive.
    "sadalla",
    "kymmenellä",
    # Ablative.
    "sadalta",
    "kymmeneltä",
    # Allative.
    "sadalle",
    "kymmenelle",
    # Essive.
    "satana",
    "kymmenenä",
    # Translative.
    "sadaksi",
    "kymmeneksi",
    # Plural partitive.
    "satoja",
    # Illative forms LAST — risky inside compound numbers (see above).
    "sataan",
    "kymmeneen",
)
# Restrict the split to cases where a digit (1-9) or a further tens
# stem (`kymmen*`) actually follows. Any-letter lookahead was too
# permissive — it would match e.g. the malformed ordinal
# `viidenkymmenennen` and split off the trailing `nen` as a spurious
# token (`viidenkymmenen nen`), which then gets mispronounced.
# Finnish digit forms (nominative, genitive, partitive, and oblique
# cases 1-9) all start with one of these three-letter prefixes. A
# bare three-letter token that is NOT a digit stem (`nen`, `sta`,
# etc.) will fail the lookahead and leave the compound untouched.
_FI_COMPOUND_DIGIT_PREFIXES: tuple[str, ...] = (
    "yks",  # yksi (1)
    "yhd",  # yhden (1 gen), yhdeksän (9), yhdeksää (9 part)
    "yht",  # yhtä (1 part)
    "kak",  # kaksi (2)
    "kah",  # kahden (2 gen), kahta (2 part), kahdeksan (8)
    "kol",  # kolme (3)
    "nel",  # neljä (4), neljän (4 gen), neljää (4 part)
    "vii",  # viisi (5), viiden (5 gen), viittä (5 part)
    "kuu",  # kuusi (6), kuuden (6 gen), kuutta (6 part)
    "sei",  # seitsemän (7), seitsemää (7 part)
    "kym",  # middle-tens kymmen* (e.g. sadankahden|kymmenen|viiden)
)
# Pass V — colon-suffixed numerals (`20:een`, `1990:n`, `5:llä`).
#
# Finnish writes a numeral's case ending after a colon. Without this pass
# Pass G expands the digits in nominative and leaves the colon glued on,
# producing non-words: `0:sta` → `nolla:sta`, `10:ssä` → `kymmenen:ssä`.
# num2words already knows every case form, so all this pass has to do is
# read the intended case off the suffix and let num2words spell it.
#
# The table lives in code rather than data/*.yaml on purpose: the YAML
# tables exist for lists a contributor may want to tune (units, acronyms,
# loanwords). The Finnish case system is not a tuning surface.
#
# Longest-first: `ssa` must be tested before `sa` would be, `lle` before
# `lla`. The regex captures up to 4 letters and the lookup walks down.
_FI_COLON_CASE: dict[str, str] = {
    "n": "genitive",
    "a": "partitive", "ä": "partitive",
    "ta": "partitive", "tä": "partitive",
    "ssa": "inessive", "ssä": "inessive",
    "sta": "elative", "stä": "elative",
    "lla": "adessive", "llä": "adessive",
    "lta": "ablative", "ltä": "ablative",
    "lle": "allative",
    "na": "essive", "nä": "essive",
    "ksi": "translative",
    # Illative endings vary with the numeral stem (kahteen, viiteen,
    # sataan, kymmeneen). We only need to RECOGNISE the ending as
    # illative — num2words picks the right stem itself.
    "an": "illative", "en": "illative", "in": "illative",
    "on": "illative", "un": "illative", "yn": "illative",
    "än": "illative", "ön": "illative",
    "aan": "illative", "ään": "illative", "een": "illative",
    "iin": "illative", "oon": "illative", "uun": "illative",
    "yyn": "illative", "öön": "illative",
    "hen": "illative", "hin": "illative", "seen": "illative",
}

# Digits, a colon, then 1-4 Finnish letters. Requiring letters after the
# colon keeps clock times (`20:30`) and ratios (`1:5`) out of scope —
# those belong to Pass T and to Pass G respectively.
_FI_COLON_SUFFIX_RE = re.compile(r"\b(\d+):([a-zäöåA-ZÄÖÅ]{1,4})\b")


def _expand_colon_suffixed_numerals(text: str, w) -> str:
    """Expand `<digits>:<case ending>` into the inflected number word.

    Args:
        text: Text after Pass T, before Pass G.
        w: The ``_w(n, case)`` num2words wrapper from the caller.

    Returns:
        Text with colon-suffixed numerals spelled out. An unrecognised
        suffix falls back to nominative and the colon is still removed —
        a slightly wrong case reads far better than a literal colon
        wedged into the middle of a word.
    """
    def _sub(m: re.Match) -> str:
        n = int(m.group(1))
        suffix = m.group(2).lower()
        # Case is read off the lowercased suffix so that an ALL-CAPS heading
        # ("VUONNA 1990:N MUKAAN") still inflects. A colon followed by an
        # uppercase letter is not always a case ending — `KM 1965:A 3` is a
        # committee report series — but that shape is claimed by the legal
        # pass long before this one runs, so it never reaches here.
        case = _FI_COLON_CASE.get(suffix)
        if case is None:
            return f"{w(n)} {m.group(2)}"
        return w(n, case)

    return _FI_COLON_SUFFIX_RE.sub(_sub, text)


# Pass Å — an ASCII hyphen used as a minus sign.
#
# The symbol pass reads U+2212 MINUS SIGN, but almost nobody types that:
# real text writes `-19`, and Finnish had no rule for it, so the hyphen
# reached the synth welded to the number word ("-yhdeksäntoista").
#
# Only when nothing word-like precedes it. `COVID-19` and `1500-luvulla`
# use the same character as a compound boundary, and reading those as
# arithmetic is the exact mistake English was making in reverse.
# Runs after Pass D so a numeric range has already claimed its dash.
_FI_ASCII_MINUS_RE = re.compile(r"(?<![\w-])-(?=\d)")


# Pass W — dotted version numbers (`3.20.0`, `1.2.3`).
#
# Three or more dot-separated groups is a version, not a decimal. Pass F
# claimed the first two and left the rest welded on: `3.20.0` became
# `kolme pilkku kaksi.nolla`, with a period stranded inside the token and
# the last component never read as a number at all.
#
# `piste`, not `pilkku`: Finnish separates decimals with a comma, so a
# dot in a version is a dot, and calling it a comma would be wrong even
# if it happened to sound fine.
#
# MUST run after Pass T. A real date is the same shape — `3.5.2026` —
# and T claims those first; only what T leaves behind is a version.
_FI_VERSION_RE = re.compile(r"\b\d+(?:\.\d+){2,}\b")


def _expand_versions(text: str) -> str:
    return _FI_VERSION_RE.sub(
        lambda m: m.group(0).replace(".", " piste "), text
    )


# Pass X — ratios written with a colon (`1:5`, `1:20`).
#
# Pass V only claims a colon followed by LETTERS, so a digit:digit ratio
# fell through to Pass G, which expanded each side independently and left
# the colon standing between two number words: `yksi:viisi`. Finnish reads
# a ratio with the second number in the illative — "yksi viiteen" — which
# num2words can spell directly.
#
# Clock times are already gone by the time this runs: Pass T consumes
# `klo 20:30` earlier, so a colon still sitting between digits here is a
# ratio rather than a time.
_FI_RATIO_RE = re.compile(r"\b(\d{1,3}):(\d{1,3})\b")


def _expand_ratios(text: str, w) -> str:
    """`1:5` → `yksi viiteen`."""
    return _FI_RATIO_RE.sub(
        lambda m: f"{w(int(m.group(1)))} {w(int(m.group(2)), 'illative')}",
        text,
    )


# Pass Y — case endings attached to a letter or acronym with a colon.
#
# Finnish glues an ending to a non-word token through a colon: `README:en`,
# `M:n`. Pass V handles the digit form and `_inflect_acronyms` the spelled
# acronyms (`EU:n`); this takes what they left, and without it the colon
# reached the synth wedged inside the token.
#
# The colon becomes a hyphen rather than vanishing. Deleting it fuses the
# ending onto the stem ("READMEen"), while a hyphen is the boundary marker
# the loanword pass already uses to steer pronunciation, and the engine
# reads both halves. Runs AFTER acronym expansion.
#
# Requires a lowercase letter after the colon, which keeps `http://` and
# `Note: something` out of scope.
_FI_COLON_CLITIC_RE = re.compile(r"(?<=[A-Za-zÄÖÅäöå]):(?=[a-zäöå])")


# Pass U — Finnish thousands separator.
#
# Finnish writes large numbers with a SPACE between groups of three:
# `24 000`, `231 369`, `3 755 242`. Nothing joined them, so Pass G saw two
# or three independent integers and read them out one after another:
# `24 000` became "kaksikymmentä neljä nolla" — twenty-four, zero — and
# `3 755 242` became three separate numbers in a row. Every large figure
# in a Finnish text was narrated as gibberish that still sounded fluent.
#
# The leading \b and the 1-3 digit first group together keep this off
# genuinely adjacent numbers: in `vuonna 1917 500 ihmistä` the first group
# would have to be four digits, so no match, and `1917` and `500` stay
# apart. A non-breaking space counts as a separator — word processors
# emit them here and they are invisible in a diff.
_FI_THOUSANDS_RE = re.compile(r"\b(\d{1,3}(?:[  ]\d{3})+)\b")


def _join_thousands_groups(text: str) -> str:
    """Glue `24 000` into `24000` so the number pass reads one number."""
    return _FI_THOUSANDS_RE.sub(
        lambda m: m.group(1).replace(" ", "").replace(" ", ""), text
    )


_FI_MORPHEME_BOUNDARY_RE = re.compile(
    r"(" + "|".join(_FI_MORPHEME_STEMS) + r")"
    r"(?=(?:" + "|".join(_FI_COMPOUND_DIGIT_PREFIXES) + r"))"
)


def _fi_split_number_compounds(text: str) -> str:
    """Insert spaces at morpheme boundaries in Finnish compound numbers.

    See :data:`_FI_MORPHEME_BOUNDARY_RE` for the rationale. Operates on
    already-normalized text (post num2words expansion).
    """
    return _FI_MORPHEME_BOUNDARY_RE.sub(r"\1 ", text)


def _fi_detect_case(
    tokens: list[tuple[str, str, int, int]],
    idx: int,
    n: int,
    year_shortening: str,
) -> str:
    """Return the num2words `case=` kwarg for the number at token `idx`.

    Walks up to 3 WORD tokens in each direction looking for a governor.
    Nearest governor wins; "before" governors are preferred over "after"
    governors because Finnish attributive structures usually place the
    case-demanding head to the left (`vuonna 1905`, `sivulta 42`).

    `year_shortening` controls the radio-style shortening convention:
    when set to "radio" (default) and `n` is a plausible 4-digit year
    (1000–2100) governed by a year lemma, the return case is forced to
    `"nominative"` regardless of what the governor would normally
    demand. Set to "full" to honor the full case-agreement table.
    """
    def _word_iter(start: int, step: int):
        j = start
        count = 0
        while 0 <= j < len(tokens) and count < 3:
            kind, value, _, _ = tokens[j]
            if kind == "word":
                yield value.lower()
                count += 1
            j += step

    is_year = 1000 <= n <= 2100
    before, after, year_governors = _fi_governors()

    # Nearest "before" governor wins.
    for lemma in _word_iter(idx - 1, -1):
        if lemma in before:
            if year_shortening == "radio" and is_year \
                    and lemma in year_governors:
                return "nominative"
            return before[lemma]

    # Otherwise look for a partitive-head "after" governor.
    for lemma in _word_iter(idx + 1, 1):
        if lemma in after:
            return after[lemma]

    return "nominative"


_MY_LANG = "fi"


def normalize_finnish_text(
    text: str,
    drop_citations: bool = True,
    year_shortening: str = "radio",
    *,
    _lang: str | None = None,
) -> str:
    """Expand Finnish-specific patterns so TTS engines read them correctly.

    Rewrites numbers, century expressions, numeric ranges, page abbreviations,
    and elided-hyphen compounds into plain word-form Finnish. Uses num2words
    (lazy import) for the actual digit → word conversion with
    ``case=`` set from governor-word detection (±3 word tokens of
    context). If num2words is not installed the function degrades
    gracefully and returns the input unchanged.

    Pass ordering invariants:
        The passes below run in a fixed sequence. Each bullet explains WHY
        the earlier pass must finish before the later one — reorder any of
        them and the later pass silently produces wrong output. These are
        load-bearing; do not shuffle them without updating this list.

        - O must run first: Pass O strips emoji codepoints. Done before
          everything else so no later regex has to consider whether a
          random pictograph could fall inside its character class. Cheap,
          and isolates emoji handling to one place.
        - T must run before C, D, F, G: Pass T expands `D.M.YYYY` dates
          and `klo HH:MM` clock times into spoken form. Without it, F
          would misread `14.4.2026` as the decimal `14.4` followed by
          another decimal `.2026`, and G would expand each digit run as
          an independent cardinal. Run after K so abbreviation periods
          (which T does not touch) are already gone.
        - K must run before C, D, F, G: Pass K expands abbreviations like
          ``esim.`` / ``ks.`` whose trailing periods would otherwise look
          like sentence-terminal dots to the later passes. Finish the
          abbreviations first, then the later passes only see real periods.
        - K must run before L: Pass L's Roman-numeral detector uses
          surrounding word context (``luku XIV``) to decide ordinal vs.
          cardinal. If abbreviation periods are still present they can
          shift the tokenizer's view of "the word before/after" and the
          classifier picks the wrong form.
        - L must run before M: Pass M rewrites ``5 %`` as ``5 prosenttia``
          and injects partitive head nouns. If Roman numerals were still
          around, a token like ``XIV %`` would leave the Roman pass with a
          head noun it never expected. Roman first, then units.
        - M must run before D: Pass M emits the governor words
          (``prosenttia``, ``kertaa``, ``euroa``) that Pass G will later
          use to pick case. If D ran first it would split any number range
          neighboring a unit symbol before M could attach the governor,
          and G would miss the case signal.
        - M must run before F: Pass M expects bare ``5,0 %`` forms so it
          can rewrite the unit symbol. If F ran first and converted the
          decimal to ``viisi pilkku nolla``, the digit prefix M needs to
          anchor on is gone.
        - M must run before G: this is the load-bearing one — M writes the
          governor word (``prosenttia``) right next to the digit. Pass G's
          ±3-word scan then spots that governor and emits the number in
          the correct case. Flip the order and G sees a naked digit with
          no governor nearby, falls back to nominative, and readers hear
          ungrammatical Finnish.
        - C must run before D and G: Pass C owns century expressions like
          ``1500-luvulla``. It eats the digit together with its suffix. If
          D ran first it would see ``1500-luvulla`` as a range (``1500``
          to ``luvulla``) and split it wrong. If G ran first the bare
          ``1500`` would be read as a cardinal before C got a chance.
        - E must run before G: Pass E rewrites ``s. 42`` as ``sivu 42`` so
          Pass G's governor table can match ``sivu`` and inflect the
          digit. Without E the abbreviation never becomes the governor
          word G needs.
        - D must run before F: Pass D normalizes ranges like ``42-45`` by
          replacing the dash with a space. If F ran first the dot/comma
          inside ``3,14`` is fine, but if a range contained a decimal
          endpoint the regex tangles with F's decimal matcher. D first
          keeps the two concerns separate.
        - F must run before G: Pass F consumes any digit-dot-digit
          pattern. Pass G's cardinal regex would otherwise eat the whole
          number and the fractional digits would vanish. Decimals first,
          cardinals second.
        - I and H must run after G: Pass I (loanword respelling) and
          Pass H (compound-number morpheme split) both operate on the
          num2words output produced by Pass G. They need the expanded
          Finnish word form, not the raw digits, so they can only run
          once G has already written words to the text.
        - I must run before H: Pass I may insert its own hyphens (e.g.
          ``instituu-tio``). Running H first on a compound that later
          gets respelled would double-split the token. Loanwords first,
          morpheme boundaries second.

    Also applies Pass L (Roman numeral expansion) which converts Roman
    numerals to Finnish spoken forms with context-aware ordinal vs. cardinal
    selection (e.g. ``Kustaa II`` → ``Kustaa toinen``,
    ``XIX vuosisata`` → ``yhdeksästoista vuosisata``).
    Also applies Pass N (acronym expansion) which replaces a fixed whitelist
    of known acronyms (``EU``, ``YK``, ``NATO``, legal codes, etc.) with
    their Finnish spoken forms before unit/number processing.

    Also applies Pass I (Finnish loanword respelling) which fixes common
    mispronunciations of loanword suffixes like ``-ismi`` and ``-tio`` by
    inserting hyphens that guide the TTS engine's pronunciation
    (e.g. ``humanismi`` → ``humanis-mi``, ``instituutio`` → ``instituu-tio``).

    Args:
        text: Raw Finnish text.
        drop_citations: If True, strip bibliographic citations like
            "(Pihlajamäki 2005)" — they are distracting when read aloud.
        year_shortening: ``"radio"`` (default) follows the Kielikello
            radio convention where 4-digit years are read in nominative
            regardless of the governing year preposition
            (`vuodesta 1917` → "vuodesta tuhat yhdeksänsataa
            seitsemäntoista"). ``"full"`` emits the full case agreement
            (`vuodesta 1917` → "vuodesta tuhannesta
            yhdeksästäsadastaseitsemästätoista"). Only affects year
            literals in the 1000–2100 range; other integers always
            follow the governor table.

    Returns:
        Normalized text ready for TTS synthesis.
    """
    if _lang is not None and _lang != _MY_LANG:
        from src.tts_normalizer import LanguageMismatchError
        raise LanguageMismatchError(
            f"normalize_finnish_text called with _lang={_lang!r}; "
            f"this module only handles {_MY_LANG!r}. "
            f"Use src.tts_normalizer.normalize_text instead."
        )
    if not text:
        return text
    try:
        from num2words import num2words  # type: ignore
    except ImportError:
        return text

    def _w(n: int, case: str = "nominative") -> str:
        try:
            return num2words(n, lang="fi", case=case)
        except (NotImplementedError, OverflowError, ValueError, TypeError):
            return str(n)

    # Pass O — strip emoji. Runs first so no later regex needs to worry
    # about pictographs sneaking through character classes.
    text = _strip_emoji(text)

    # Pass Q — symbol expansion (−, ×, ±, ≈, +, = …). Runs before M and G
    # so the words it emits become governors the case detector can see:
    # `884×900` → `884 kertaa 900`, and `kertaa` is already in the
    # governor table. Runs after O so pictographs are gone first.
    text = expand_symbols(text, _MY_LANG)

    # Pass Z — legal-citation expansion (§, law abbreviations, statute numbers,
    # articles, moments, page ranges). Runs before Pass A so that statute
    # numbers are turned into spoken "NNN kautta YYYY" and survive (a
    # substantive law reference should be read), while genuine bibliographic
    # citations (author names, journal refs) still match Pass A and are
    # dropped. Context-aware: a no-op on text that has no legal citation
    # shapes, so it is safe to run on every Finnish document.
    text = expand_legal_citations(text)

    # Pass A — drop bibliographic citations and metadata parens.
    if drop_citations:
        text = _FI_CITE_RE.sub("", text)
        text = _FI_METADATA_PAREN_RE.sub("", text)

    # Pass J1 — ellipsis collapse (3+ dots surrounded by whitespace → …).
    text = _FI_ELLIPSIS_RE.sub("…", text)

    # Pass J2 — TOC dot-leader drop (4+ dots followed by page number).
    text = _FI_TOC_DOT_LEADER_RE.sub(" ", text)

    # Pass J3 — ISBN strip (bare ISBN-13 numbers in prose).
    text = _FI_ISBN_RE.sub("", text)

    # Pass B — elided-hyphen compounds (just insert a space).
    text = _FI_ELIDED_HYPHEN_RE.sub(r"\1- \2", text)

    # Pass K — Finnish abbreviation expansion. Must run before Pass C so
    # abbreviation periods do not interfere with period-sensitive patterns.
    text = _expand_abbreviations(text)

    # Pass T — date and clock-time expansion. Runs after K (so any `klo.`
    # abbreviation form is already `kello`, although the time regex also
    # accepts the bare `klo` form) and before C/D/F/G (whose digit
    # handlers would otherwise mangle `14.4.2026` and `klo 20:30`).
    text = _expand_dates_and_times(text)

    # Pass W — version numbers. Immediately after T so real dates have
    # already been claimed, and well before F so the decimal pass never
    # sees a three-part version.
    text = _expand_versions(text)

    # Pass L — Roman numerals (regnal ordinals, chapter ordinals, cardinal fallback).
    # Runs after Pass K (abbreviation expansion) so periods in abbreviations
    # don't bleed into Roman numeral detection; before Pass M so unit expansion
    # doesn't consume context the ordinal classifier needs.
    text = _expand_roman_numerals(text)
    # Pass N — acronym expansion: first those with a case ending (`EU:n`),
    # then the known whitelist (exact-case), then the letter-by-letter
    # fallback for unknown all-caps tokens.
    text = _inflect_acronyms(text)
    text = _expand_acronyms(text)
    text = _expand_acronym_fallback(text)

    # Pass M — measurement unit / currency symbol expansion. Must run
    # before Pass D/F/G so the digit prefix stays intact for governor
    # detection (e.g. `5 prosenttia` → Pass G picks nominative).
    text = _expand_unit_symbols(text)

    # Pass C — century expressions.
    def _century_sub(m: re.Match) -> str:
        return f"{_w(int(m.group(1)))} {m.group(2)}"

    text = _fi_century_re().sub(_century_sub, text)

    # Pass U — join space-separated thousands groups. MUST run before D.
    #
    # D splits a range on its dash by replacing it with a SPACE, and
    # `100-200` then becomes `100 200` — which is indistinguishable from
    # a Finnish thousands group. U ran after D and duly joined it, so
    # `sivut 100-200` was read as "satatuhatta kaksisataa", one hundred
    # thousand two hundred, instead of two separate numbers.
    #
    # Running U first removes the ambiguity entirely: a real thousands
    # group is separated by a space in the source, a range by a dash, and
    # U only ever sees the source form.
    text = _join_thousands_groups(text)

    # Pass D — numeric ranges. Split the endpoints on the dash and let
    # Pass G's tokenizer + governor detection handle each endpoint
    # independently. `vuosina 1914-1918` under year_shortening="full"
    # inflects both endpoints in essive; under "radio" both stay
    # nominative. The regex only matches 3-4 digit ranges to avoid
    # collision with short math expressions (a session 2 concern).
    text = _FI_RANGE_RE.sub(r"\1 \2", text)

    # Pass E — abbreviation expansion only. "s. 42" → "sivu 42",
    # "ss. 42-45" → "sivut 42-45". The digit is left for Pass G so
    # governor-aware case inflection picks up `sivu` / `sivut`.
    def _page_sub(m: re.Match) -> str:
        return "sivut " if m.group(1) else "sivu "

    text = _FI_PAGE_RE.sub(_page_sub, text)

    # Pass F — decimals. Decimals rarely participate in
    # governor-cased constructions in prose, so we keep them simple
    # (nominative float expansion).
    def _decimal_sub(m: re.Match) -> str:
        whole = int(m.group(1))
        frac_str = m.group(2)
        try:
            return num2words(float(f"{whole}.{frac_str}"), lang="fi")
        except (NotImplementedError, ValueError):
            return f"{_w(whole)} pilkku {' '.join(_w(int(d)) for d in frac_str)}"

    text = _FI_DECIMAL_RE.sub(_decimal_sub, text)

    # Pass Å — ASCII hyphen as a minus sign. After D so a numeric range
    # has already had its dash replaced, before G so the number is still
    # a digit when the word lands next to it.
    text = _FI_ASCII_MINUS_RE.sub("miinus ", text)

    # Pass V — colon-suffixed numerals (`20:een` → `kahteenkymmeneen`).
    # Must run before G: G expands bare integers in nominative and would
    # leave the colon and its ending stranded as a separate token.
    text = _expand_colon_suffixed_numerals(text, _w)

    # Pass X — colon ratios (`1:5` → `yksi viiteen`). After V so a
    # digit:letter clitic is already claimed, before G so both sides are
    # still digits.
    text = _expand_ratios(text, _w)

    # Pass G — governor-aware integer expansion. Tokenize the text,
    # walk the tokens, and for every bare integer detect the governing
    # word within ±3 word tokens to pick the correct num2words case.
    tokens: list[tuple[str, str, int, int]] = []
    for m in _FI_TOKEN_RE.finditer(text):
        if m.group("num") is not None:
            kind = "num"
        elif m.group("word") is not None:
            kind = "word"
        else:
            kind = "other"
        tokens.append((kind, m.group(0), m.start(), m.end()))

    parts: list[str] = []
    cursor = 0
    for i, (kind, value, start, end) in enumerate(tokens):
        if kind != "num":
            continue
        n = int(value)
        case = _fi_detect_case(tokens, i, n, year_shortening)
        parts.append(text[cursor:start])
        parts.append(_w(n, case))
        cursor = end
    parts.append(text[cursor:])
    text = "".join(parts)

    # Pass I — Finnish loanword respelling (post num2words, pre morpheme split).
    # Fixes mispronunciations of loanword suffixes (-ismi, -tio) and substitutes
    # foreign names / Latin phrases with phonetically correct Finnish spellings.
    # Loanwords contain no digits so num2words cannot collide; running before
    # Pass H prevents double-splitting a respelled form that already has a hyphen.
    text = apply_loanword_respellings(text)

    # Pass H — split glued compound-number morphemes (post num2words).
    text = _fi_split_number_compounds(text)

    # Pass Y — colon clitics on letters/acronyms (`README:en` → `README-en`).
    # Last of the colon passes: V and X have already taken every colon that
    # belongs to a numeral, so whatever is left is the letter form.
    text = _FI_COLON_CLITIC_RE.sub("-", text)

    # Collapse whitespace introduced by deletions/substitutions.
    text = _FI_WHITESPACE_CLEANUP_RE.sub(" ", text)
    text = _FI_SPACE_BEFORE_PUNCT_RE.sub(r"\1", text)
    return text
