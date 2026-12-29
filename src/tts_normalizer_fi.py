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
from src.tts_normalizer_fi_forms import (
    CASE_OF_ENDING,
    ORDINAL_CASE_OF_ENDING,
    cardinal_case,
    digits,
    dotted_number,
    expand_dates,
    expand_fractions,
    expand_ordinals,
    expand_phone_numbers,
    expand_units,
    is_label,
    number,
    numbering_before,
    ordinal,
    ordinal_case,
)
from src.tts_normalizer_fi_legal import expand_legal_citations
from src.tts_symbols import drop_page_numbers, expand_symbols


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


# Pass A: bibliographic citations. The parenthesis is found first, on one
# line and of limited length, so an unclosed "(" can neither swallow the text
# after it nor make the search slow. Then the content has to be author, year
# and at most a page: "(Suomessa vuodesta 1906)" is part of the sentence.
_FI_PAREN_RE = re.compile(r"[ \t]*\(([^()\n]{1,200})\)")
_FI_AUTHOR = r"[A-ZÅÄÖ][\w.'’-]*"
_FI_CITE_ITEM = (
    r"(?:(?:ks|vrt|esim|mm)\.\s+)?"
    rf"{_FI_AUTHOR}(?:(?:,\s*|\s+(?:ja|sekä|and|&)\s+|\s+){_FI_AUTHOR})*"
    r"(?:,?\s+(?:et\s+al\.?|ym\.|toim\.|\(toim\.\)))?"
    # A year of printing. "(Nokia 3310)" and "(Kekkonen 1956–1982)" are read.
    r",?\s+(?:1[5-9]|20)\d{2}(?!\d)[a-z]?(?:/\d{2,4}(?!\d))?(?!\s*[-–]\s*\d{4})"
    # Each page starts with a separator and takes whole numbers. With all of
    # that optional, a list of ten years took hours to refuse.
    # "sivut" is what the legal pass has made of "s. 12–14".
    r"(?:\s*(?:[,:]\s*(?:(?:ss?|pp?)\.\s*|sivut?\s+)?|\s(?:(?:ss?|pp?)\.\s*|sivut?\s+))"
    r"\d+(?!\d)(?:\s*[-–]\s*\d+(?!\d))?)*"
)
_FI_CITE_RE = re.compile(rf"{_FI_CITE_ITEM}(?:\s*;\s*{_FI_CITE_ITEM})*\.?")
# "(Oxford: Oxford University Press, 1996)"
_FI_PUBLISHER_RE = re.compile(
    r"[A-ZÅÄÖ][^:]{1,60}:\s*[A-ZÅÄÖ][^:]{1,120},\s*\d{4}(?:\s*[-–\[]\s*\d{4}\]?)?")
_FI_PLACE_OR_TIME_RE = re.compile(
    r"^(?:Vuo\w*|Syn\w*|Kuol\w*|Noin|Kevät|Kesä|Syksy|Talvi|Joulu|Agenda"
    r"|[A-ZÅÄÖ]{2,}|\w+(?:ssa|ssä|lla|llä|sta|stä|lta|ltä|kuu\w*))\b"
)
# "(Helsinki 1952)" has the shape of an author and a year.
_FI_PLACE_AND_YEAR_RE = re.compile(
    r"(?:Helsinki|Tampere|Turku|Oulu|Lahti|Viipuri|Suomi|Ruotsi|Norja|Tanska"
    r"|Viro|Venäjä|Neuvostoliitto|Saksa|Ranska|Italia|Espanja|Englanti|Japani"
    r"|Kiina|Yhdysvallat|Tukholma|Oslo|Kööpenhamina|Tallinna|Tartto|Riika"
    r"|Moskova|Pietari|Berliini|München|Pariisi|Versailles|Lontoo|Rooma"
    r"|Ateena|Wien|Praha|Budapest|Varsova|Jalta|Potsdam|Geneve|Bryssel"
    r"|Amsterdam|Antwerpen|Barcelona|Madrid|Torino|Tokio|Soul|Peking|Sydney"
    r"|Melbourne|Montreal|Atlanta|Calgary|Nagano|Sotši|Rio de Janeiro"
    r"|Los Angeles|New York|Salt Lake City|Mexico|México|Lillehammer"
    r"|Sarajevo|Innsbruck|Grenoble|Sapporo)\s+\d{4}")


def _drop_citations(text: str) -> str:
    """Remove "(Virtanen 2005, 12-14)"; keep every other parenthesis."""
    def _sub(m: re.Match[str]) -> str:
        inner = m.group(1).strip()
        if _FI_PUBLISHER_RE.fullmatch(inner):
            return ""
        if _FI_CITE_RE.fullmatch(inner) and not (
                _FI_PLACE_OR_TIME_RE.match(inner)
                or _FI_PLACE_AND_YEAR_RE.fullmatch(inner)):
            return ""
        return m.group(0)

    return _FI_PAREN_RE.sub(_sub, text)


# Pass A extension — metadata paren drop (ISBN/DOI/CC license/etc.)
_FI_METADATA_PAREN_RE = re.compile(
    r"[ \t]*\([^()\n]{0,200}?\b(?:e?ISBN|DOI|Creative Commons|CC\s*BY|CC0|CC\s*4\.0)\b"
    r"[^()\n]{0,200}\)",
    re.IGNORECASE,
)

# Pass J1 — ellipsis collapse.
# Replace 3+ ASCII periods surrounded by whitespace/boundary with Unicode ellipsis.
_FI_ELLIPSIS_RE = re.compile(r"(?<!\S)\.{3,}(?!\S)")

# Pass J3 — ISBN strip.
# Thirteen digits from 978 or 979, or a number after the word ISBN. A shorter
# number is an amount: "9 785 000 henkeä".
_FI_ISBN_RE = re.compile(
    # After a sentence end the number's own full stop goes too.
    r"(?P<end>(?<=[.!?])[ \t]+)?"
    r"(?:\b(?:ISBN(?:-1[03])?[\s:]*)?97[89](?:[- ]?\d){10}(?!\d)"
    r"|\bISBN(?:-1[03])?[\s:]*(?:\d[- ]?){9}[\dX](?![\dX]))(?(end)\.?)",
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
    # Not after a colon: "EU:n." ends in a case ending, not in "noin". Nor
    # after a hyphen: "MS-DOS." is no "dosentti".
    return re.compile(
        r"(?<![\w:-])(" + "|".join(re.escape(k) for k in keys) + r")",
        re.IGNORECASE,
    )

# "V. Mäkinen" is a person: these need a number after them.
_FI_BEFORE_NUMBER = frozenset({"n.", "v."})
# "jaa" is also a word: the era needs a year or a century before it.
_FI_ERAS = frozenset({"eaa.", "jaa."})
_FI_ERA_BEFORE_RE = re.compile(
    r"(?:\d|\blu[kv]u\w*|\bvuosisa\w+|\bvuosituha\w+|kau(?:della|den|tta)"
    r"|\bvuotta)(?:\s+(?:lopu\w*|alu\w*|alku\w*|loppu\w*|puoliväli\w*"
    r"|puolel\w*|aikana|välillä|tienoi\w*|vaihtee\w*))?\s*$")
# These often end a sentence, whose full stop has to stay.
_FI_SENTENCE_ENDERS = frozenset({
    "yms.", "tms.", "jne.", "ym.", "ekr.", "jkr.", "eaa.", "jaa.", "kpl.",
    "kk.", "milj.", "mrd.",
})
_FI_SENTENCE_END_RE = re.compile(r"\s*$|[ \t]*\n|\s+[\"”»(–-]?\s*[A-ZÅÄÖ]")
# "5 milj. Yhdysvaltain dollaria" is one sentence, and so is "Vuonna 44 eKr.
# Rooma oli suuri".
_FI_AMOUNTS = frozenset({"milj.", "mrd."})
_FI_FOREIGN_MONEY_RE = re.compile(
    r"\s+[A-ZÅÄÖ]\w+n\s+(?:dollari|kruunu|punta|puntaa|punnan|frangi|rupla"
    r"|euro|markka|markan|jeni|liira|peso|rupia)")
_FI_ERA_ENDINGS = frozenset({"ekr.", "jkr.", "eaa.", "jaa."})
_FI_OPENING_YEAR_RE = re.compile(
    r"(?:^|[.!?\n])\s*(?:Vuonna|Vuosina|Vuoden|Noin|Ennen vuotta)\s+"
    r"[\d\s–-]+$")
# "5 milj. euron voitto": the scale takes the case of the currency.
_FI_GENITIVE_SCALE_RE = re.compile(
    r"(?<=\d)(\s*)(milj|mrd)\.(?=\s+(?:euron|markan|dollarin|punnan|kruunun"
    r"|ruplan|asukkaan|ihmisen|vuoden|kilometrin)\b)")
# "Virtanen v. Suomi" names the two sides of a court case.
_FI_VERSUS_RE = re.compile(r"(?<=[a-zäöå] )v\.(?=\s+[A-ZÅÄÖ])")
_FI_NUMBER_SIGN_RE = re.compile(r"\b(?:[Nn]:o|[Nn]ro)\.?\s*(?=\d)")
# "(s. 1950, k. 2010)": born and died, not a page.
_FI_BORN_RE = re.compile(
    r"\((?:s|synt)\.\s*(?=(?:1\d|20)\d\d\b|\d{1,2}\.\s*(?:\d|\w+kuuta))")
_FI_DIED_RE = re.compile(r"(\(syntynyt [^()\n]{4,60}?|\()\bk\.\s*(?=\d)")
# The same between commas: "Matti Virtanen, s. 1950, on kirjailija".
_FI_BORN_IN_COMMAS_RE = re.compile(
    r"(?<=[a-zäöå]), s\.\s*(?=(?:1[4-9]|20)\d\d\s*(?:[,.)–-]|$))", re.MULTILINE)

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
        before, after = text[max(0, m.start() - 24):m.start()], text[m.end():m.end() + 40]
        if key in _FI_BEFORE_NUMBER and not re.match(r"\s*\d", after) and not (
                m.group(1) == "n." and re.match(r"\s+[a-zäö]", after)):
            return m.group(1)  # but "n. tunnin" is "noin tunnin"
        # "eaa." is no other word, but "EAA." may be a name.
        if key in _FI_ERAS and m.group(1) != "eaa." and not (
                _FI_ERA_BEFORE_RE.search(text[max(0, m.start() - 48):m.start()])):
            return m.group(1)
        ends = bool(_FI_SENTENCE_END_RE.match(after))
        if m.group(1) == "MM." and ends:
            return m.group(1)  # "kultaa MM."
        # eKr. and jKr. have mixed case keys — look up both variants
        expansion = abbrev_map.get(key)
        if expansion is None:
            # Try original capitalisation (for eKr. / jKr.)
            expansion = abbrev_map.get(m.group(1))
        if expansion is None:
            return m.group(1)
        if key in _FI_SENTENCE_ENDERS and ends and not (
                key in _FI_AMOUNTS and _FI_FOREIGN_MONEY_RE.match(after)
                or key in _FI_ERA_ENDINGS and _FI_OPENING_YEAR_RE.search(
                    text[max(0, m.start() - 60):m.start()])
                and re.match(r"\s+[A-ZÅÄÖ]", after)):
            return expansion + "."
        # "v.1950" and "mm.Virtanen" are written without the space.
        return expansion + (" " if re.match(r"\w", after) else "")

    text = _FI_VERSUS_RE.sub("vastaan", text)
    text = _FI_GENITIVE_SCALE_RE.sub(
        lambda m: " miljoonan" if m.group(2) == "milj" else " miljardin", text)
    text = _FI_BORN_IN_COMMAS_RE.sub(", syntynyt ", text)
    text = _FI_BORN_RE.sub("(syntynyt ", text)
    text = _FI_DIED_RE.sub(r"\1kuollut ", text)
    text = _FI_NUMBER_SIGN_RE.sub("numero ", text)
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
#
# Finnish writes the time with a full stop ("klo 14.30"); the prefix keeps
# decimals out.
# A colon may follow ("klo 9.30: Aamiainen"), but not more of the number.
_FI_TIME_END = r"(?!\d|[:.]\d)"
_FI_ONE_TIME = r"\d{1,2}(?::\d{2}(?::\d{2})?|\.\d{2})" + _FI_TIME_END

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
    r"\s+(?P<times>(?:\d{1,2}\s*[-–]\s*)?"
    rf"{_FI_ONE_TIME}(?:\s*(?:[-–]|ja|tai|,(?!\s*\d{{1,2}}\.(?:0?[1-9]|1[0-2])\.))"
    rf"\s*{_FI_ONE_TIME})*"
    rf"(?:\s*[-–]\s*\d{{1,2}}{_FI_TIME_END})?)",
    re.IGNORECASE,
)
# "Avoinna 9.00–17.00", "ma–pe 8.15–16.45": two times need no prefix when
# both have minutes on a multiple of five and the hours go up. Prices and
# sections have something else around them.
_FI_TIME_PAIR_RE = re.compile(
    r"(?<![\w.,:–-])(\d{1,2})\.([0-5][05])\s*[-–]\s*(\d{1,2})\.([0-5][05])"
    r"(?!\d|[:.,]\d|\s*(?:[€$£%°]|euro|mark|dollari|prosent|\w*metri|\w*gramm"
    r"|\w*litra|aste|celsius|tonni|kilo))")
# "Aika oli 1.45,3": minutes, seconds and tenths.
_FI_RACE_TIME_RE = re.compile(
    r"(?<![\d.,:])(\d{1,2})\.([0-5]\d),(\d{1,2})(?![\d,]|\.\d)")
# "Kello 20.30:n uutiset": the ending has nothing left to hang on.
_FI_TIME_ENDING_RE = re.compile(
    r"(\b(?:klo|\w*kello)\s+\d{1,2}[.:]\d{2}):[a-zäö]{1,4}\b", re.IGNORECASE)
_FI_KLO_RE = re.compile(r"\bklo\b(?=\s*\d{1,2}(?!\d|:\d))", re.IGNORECASE)
# A duration or a finishing time needs no prefix: "2:05:30".
_FI_DURATION_RE = re.compile(r"(?<![\d:.,])\d{1,2}:[0-5]\d:[0-5]\d(?![\d:])")
# "Joh. 3:16" is chapter and verse, not a ratio.
_FI_BIBLE_RE = re.compile(
    r"\b((?:Matt|Mark|Luuk|Joh|Ap\. ?t|Room|Kor|Gal|Ef|Fil|Kol|Tess|Tim|Tit"
    r"|Hepr|Jaak|Piet|Juud|Ilm|Moos|Ps|Sananl|Saarn|Jes|Jer|Hes|Dan)\.?\s+\d+)"
    r":(?=\d)"
)

# Splits a run of times into times and the separators between them.
_FI_TIME_SPLIT_RE = re.compile(r"\s*([-–,]|ja|tai)\s*")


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

    Date format: ``D.M.YYYY`` → ``{day-ordinal} {month-partitive} {year}``;
    see :func:`src.tts_normalizer_fi_forms.expand_dates`.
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

    def _clock_words(token: str):
        """One HH:MM[:SS] as spoken Finnish, or None if it is not a time."""
        parts = [int(x) for x in re.split("[:.]", token)]
        hour = parts[0]
        minute = parts[1] if len(parts) > 1 else 0
        second = parts[2] if len(parts) > 2 else None
        if not (0 <= hour <= 23 and 0 <= minute <= 59) and (
                hour != 24 or minute or second):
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
            if piece in {"ja", "tai", ","}:
                spoken.append(", " if piece == "," else f" {piece} ")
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

    def _pair_sub(m: re.Match[str]) -> str:
        h1, m1, h2, m2 = m.groups()
        words = _clock_words(f"{h1}.{m1}"), _clock_words(f"{h2}.{m2}")
        if None in words or int(h1) >= int(h2) or numbering_before(
                text, m.start()):
            return m.group(0)
        return " ".join(words)

    def _duration_sub(m: re.Match[str]) -> str:
        # Not a time of day: "25:40:12" is the length of a recording.
        hours, rest = m.group(0).split(":", 1)
        words = _clock_words(f"0:{rest}")
        return f"{num2words(int(hours), lang='fi')} {words.split(' ', 1)[1]}"

    def _race_sub(m: re.Match[str]) -> str:
        minutes, seconds, rest = m.groups()
        zero = "nolla " if seconds[0] == "0" and seconds != "00" else ""
        return (f"{num2words(int(minutes), lang='fi')} {zero}"
                f"{num2words(int(seconds), lang='fi')} pilkku {digits(rest)}")

    # Times first: "klo 16.05." would also do as the 16th of May.
    text = _FI_TIME_ENDING_RE.sub(r"\1", text)
    text = _FI_TIME_RE.sub(_time_sub, text)
    text = _FI_TIME_PAIR_RE.sub(_pair_sub, text)
    text = _FI_RACE_TIME_RE.sub(_race_sub, text)
    text = expand_dates(text)
    text = _FI_KLO_RE.sub(lambda m: _match_case(m.group(0), "kello"), text)
    text = _FI_DURATION_RE.sub(_duration_sub, text)
    return _FI_BIBLE_RE.sub(r"\1, ", text)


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
        r"\b(" + "|".join(re.escape(k) for k in keys) + r")\b(-(?=[^\W\d]))?"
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
        if m.group(2):
            # "EU-maat" is said "ee uu -maat"; the written-out name does not
            # form compounds.
            word = value if value.upper() == key else _fi_spell_letters(key)
            return f"{word}-"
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
    # Spoken Finnish, for emphasis.
    "MUN", "SUN", "SEN", "SUA", "MUA", "HEI", "VOI", "TOI", "NOI", "OK",
    # Short words of headings and signs that the shape below does not cover.
    "TIE", "KUU", "SUO", "KOE", "TEE", "VIE", "VEI", "LOI", "SOI", "LUE",
    "SAA", "MAA", "PUU", "SUU", "LUU", "JOO", "JUO", "TUO", "NUO", "SUU",
    "HE", "ME", "NE", "NO", "ET", "OI", "HUOM", "STOP",
    # Said as words, not letter by letter.
    "PIN", "SIM", "LED", "RAM", "ZIP", "VIP", "AIDS", "SARS", "MERS",
    "FIFA", "UEFA", "OPEC", "NASA", "ABBA", "SWOT",
})
# "ME-kisat" is spelled; "ME LÄHDEMME" is not.
_FI_SPELLED_BEFORE_HYPHEN = frozenset({"ME", "NE", "ET", "NO"})

# A token built like a Finnish word is one: "LUKU 1", "KOTI", "APUA". The
# consonants are those that Finnish words use, and the word needs two
# syllables or one with a double vowel (NIIN, KUIN).
_FI_WORD_SHAPE_RE = re.compile(
    r"(?:[DHJKLMNPRSTV]?[AEIOUY]{1,2}(?:[DHJKLMNPRSTV]{1,2}[AEIOUY]{1,2})+[NSTLR]?"
    r"|[HJKLMNPRSTV](?:AA|EE|II|OO|UU|YY|AI|EI|OI|UI|AU|EU|OU|IE|UO)[NSTLR])"
)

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

    def _join_word(word: str, ending: str) -> str:
        if word[-1] not in "aeiouyäö" and ending[0] not in "aeiouyäö":
            return f"{word}i{ending}"  # Husissa
        return word + ending

    def _sub(m: re.Match[str]) -> str:
        token, ending = m.groups()
        value = lookup.get(token)
        if value is not None and value.upper() == token:
            return _join_word(value, ending)  # said as a word, e.g. "Nato"
        if value is None and not _FI_ACRONYM_FALLBACK_RE.fullmatch(token):
            return m.group(0)
        if value is None and token != "HE" and (token in _FI_NONACRONYM_WORDS
                              or _FI_WORD_SHAPE_RE.fullmatch(token)):
            return _join_word(token.capitalize(), ending)  # "YLE:n" is "Ylen"
        last = token[-1]
        if last in _FI_LONG_LETTER_NAMES and re.search("[aou]", ending):
            # The writer heard a word with back vowels ("HUS:ssa"), not the
            # letter "ässä".
            return _join_word(token.capitalize(), ending)
        name = _FI_LONG_LETTER_NAMES.get(last) or _FI_LETTER_NAMES[last]
        if ending[0] in "aeiouyäö":
            if last not in _FI_LONG_LETTER_NAMES or ending[0] not in "äi":
                return m.group(0)
            name = name[:-1]  # "PDF:ää" -> "äffää", "PDF:iä" -> "äffiä"
        return f"{_fi_spell_letters(token[:-1])} {name}{ending}"

    return _FI_INFLECTED_ACRONYM_RE.sub(_sub, text)


_FI_DIGIT_LETTER_RE = re.compile(r"(?<=\d)([a-zäö])(?![\w:])")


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
        if tok in _FI_SPELLED_BEFORE_HYPHEN and re.match(
                r"-\w", text[m.end():m.end() + 2]):
            return _fi_spell_letters(tok)
        if tok == "HE" and re.match(r"\s+\d", text[m.end():m.end() + 3]):
            return _fi_spell_letters(tok)  # a government bill, "HE 123/2010"
        if tok in _FI_NONACRONYM_WORDS or _FI_WORD_SHAPE_RE.fullmatch(tok):
            return tok
        if _fi_in_heading_run(heading_spans, m.start(), m.end()):
            return tok
        return _fi_spell_letters(tok)

    return _FI_ACRONYM_FALLBACK_RE.sub(_sub, text)


# Pass M: measurement units and currencies. See expand_units in
# src/tts_normalizer_fi_forms.py; the table is data/fi_units.yaml.

# Section sign (§) precedes the number: § 242 → pykälä 242.
_FI_SECTION_SIGN_RE = re.compile(r"§\s*")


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
_FI_PAGE_RE = re.compile(r"\bs(s?)\.[ \t\u00a0]*(?:[ \t\u00a0]|\n[ \t]*)(?=\d)")

_FI_ENDLESS_DIGITS_RE = re.compile(r"\d{40,}")

# "Paikkoja on 5. Esim. kuljettaja": the abbreviation, the date, the fraction
# or the sign becomes a word in small letters, and then the number before it
# would look like an ordinal. A mark keeps them apart until the ordinals are
# read.
_SENTENCE_MARK = "\u2063"
_FI_NEXT_SENTENCE_RE = re.compile(
    # but "1. Luku." is a heading
    r"(?<=\d)\.(?=[ \t]+(?:(?!(?:Luku|Osa|Kirja)\.)[A-ZÅÄÖ][a-zäö]{0,4}\.\s"
    r"|\d{1,2}\.\d{1,2}\."
    r"|\d{1,2}/\d|[½¼¾⅓⅔+±≈~#<>−]))")

# Pass F: decimals (comma or dot separator).
_FI_DECIMAL_RE = re.compile(r"(\d+)[.,](\d+)")
_FI_NUMBERED_BEFORE_RE = re.compile(
    r"\b(?:luku|luvu\w+|kohta|kohda\w+|kuva\w*|kuvio\w*|taulukko|tauluko\w+"
    r"|versio\w*|liite|liittee\w+|kappale\w*)\s+$", re.IGNORECASE)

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
#
# Written before a colon, the ending gives the case: "Kustaa III:n".
_FI_ROMAN_RE = re.compile(r"(?<![\w-])([IVXLCDM]+)\b(?::([a-zäö]{1,7})\b)?")
# "Luvut I-III", "XVII-XVIII vuosisadan"
_FI_ROMAN_PAIR_RE = re.compile(r"(?<![\w-])([IVX]+)-([IVX]+)(?![\w:-])")
# Without a ruler or a chapter next to them, "CD", "MM", "DI", "LVI" and "XL"
# are abbreviations. Numerals of I, V and X, and long ones, are numbers.
_FI_PLAIN_ROMAN_RE = re.compile(r"[IVX]{2,}|[IVXLCDM]{4,}|MCM|MM[IVX]")
# "XX-kromosomi" is two letters, "II-luokka" is a number.
_FI_ROMAN_BEFORE_HYPHEN_RE = re.compile(r"(?:I{2,3}|VI{1,3}|IX|XI{1,3})")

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


@functools.lru_cache(maxsize=1)
def _fi_ordinal_after_re() -> re.Pattern[str]:
    # Whole inflected words: "osallistui" is no form of "osa".
    stems = "|".join(sorted(map(re.escape, _fi_roman_contexts()["ordinal_after"]),
                            key=len, reverse=True))
    return re.compile(
        rf"(?:{stems})(?:n|[aä]|t|[eiou]n|[aä]n|t[aä]|tt[aä]|ss[aä]|st[aä]"
        r"|ll[aä]|lt[aä]|lle|ksi|seen|en|on)?(?:ns[aä]|[aä]n|en)?")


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

    ctx = _fi_roman_contexts()

    def _pair(m: re.Match[str]) -> str:
        first, last = (_roman_to_int(r) for r in m.group(1, 2))
        if not first or not last or first >= last:
            return m.group(0)
        after = re.match(r"[ \t]+([^\W\d_]+)", text[m.end():m.end() + 40])
        noun = after.group(1).lower() if after else ""
        if noun and _fi_ordinal_after_re().fullmatch(noun):
            case = ordinal_case(noun)
            return f"{ordinal(first, case)}–{ordinal(last, case)}"
        return f"{first}–{last}"  # the ranges go on from there

    text = _FI_ROMAN_PAIR_RE.sub(_pair, text)

    def _sub(m: re.Match[str]) -> str:
        token, ending = m.groups()
        n = None if token in ctx["blacklist"] else _roman_to_int(token)
        if n is None:
            return m.group(0)
        before = re.search(r"([^\W\d_]+)[ \t]+$", text[max(0, m.start() - 40):m.start()])
        after = re.match(r"[ \t]+([^\W\d_]+)", text[m.end():m.end() + 40])
        previous = before.group(1) if before else ""
        following = after.group(1) if after else ""
        ruler = previous in ctx["regnal_names"] or previous in ctx["titles"]
        section = previous.lower() in ctx["ordinal_before"]
        counted = bool(_fi_ordinal_after_re().fullmatch(following.lower()))
        if previous.lower() == "kehä":  # a road: "Kehä III:lla"
            return number(n, CASE_OF_ENDING.get(ending or "", "nominative"))
        if len(token) == 1:
            if token not in "IVX":
                return m.group(0)  # "kohta C", "vitamiini D", "Maria L."
            # "Maria V. Korhonen" is an initial, "Elisabet I" a queen.
            initial = re.match(r"\.\s+[A-ZÅÄÖ]", text[m.end():m.end() + 4])
            if initial or not (ruler or section or counted):
                return m.group(0)
        if ending:
            case = ORDINAL_CASE_OF_ENDING.get(ending) or CASE_OF_ENDING.get(ending)
            if case is None or not (
                    ruler or section or _FI_PLAIN_ROMAN_RE.fullmatch(token)):
                return m.group(0)
            return ordinal(n, case)
        if ruler:
            return ordinal(n)
        if section:
            return ordinal(n, ordinal_case(previous.lower()))
        if counted:
            return ordinal(n, ordinal_case(following.lower()))
        if not _FI_PLAIN_ROMAN_RE.fullmatch(token):
            return m.group(0)
        if re.match(r"-\w", text[m.end():m.end() + 2]) and not (
                _FI_ROMAN_BEFORE_HYPHEN_RE.fullmatch(token)):
            return m.group(0)
        return num2words(n, lang="fi")

    return _FI_ROMAN_RE.sub(_sub, text)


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
    "nelj",  # neljä (4), neljän (4 gen), neljää (4 part)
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
# The endings are in CASE_OF_ENDING, shared with the unit pass.

# Digits, a colon, then 1-7 Finnish letters. Requiring letters after the
# colon keeps clock times (`20:30`) and ratios (`1:5`) out of scope —
# those belong to Pass T and to Pass G respectively.
_FI_COLON_SUFFIX_RE = re.compile(r"\b(\d+):([a-zäöåA-ZÄÖÅ]{1,7})\b")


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
        case = CASE_OF_ENDING.get(suffix)
        if case is None and suffix in ORDINAL_CASE_OF_ENDING:
            return ordinal(n, ORDINAL_CASE_OF_ENDING[suffix])  # "3:s"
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
#
# Word processors turn it into an en dash. A dash in a sentence has a space
# after it, and one after a full stop is a range ("5.-7.").
#
# Runs before the units and decimals, which turn the digits into words; a dash
# after a number and a space ("2,5 -3,5") is left for the ranges.
# After a sign or a bracket it is one too: "5 €–10 €", "kohdat 1)–3)".
_FI_ASCII_MINUS_RE = re.compile(
    r"(?<![\w.\-–€$£%‰°§)\]])(?<!\d )[-–](?=\d)")
# "–12 vuotta." is a line of dialogue and "-2 leipää" an item of a list. Only
# a temperature or a percentage starts a line with a minus.
_FI_MINUS_AT_START_RE = re.compile(
    r"[\d.,  ]+(?:[-–]\s*[-–]?[\d.,]+)?\s*(?:°|º|℃|%|‰|ast(?:e|etta|een)\b"
    r"|celsius|prosent|$|\n|[+*/=×·<>])")
# "Syksyllä –39" is the year 1939.
_FI_SHORT_YEAR_BEFORE_RE = re.compile(
    r"(?:keväällä|kesällä|syksyllä|talvella|jouluna|vuonna|vuoden|kuu(?:ssa|ta))\s+$",
    re.IGNORECASE)


def _say_minus_signs(text: str) -> str:
    def _sub(m: re.Match[str]) -> str:
        before = text[max(0, m.start() - 20):m.start()]
        line = before.rsplit("\n", 1)[-1]
        at_start = not line.strip() and (m.start() < 20 or "\n" in before)
        if at_start and not _FI_MINUS_AT_START_RE.match(text, m.end()):
            return "– "
        if _FI_SHORT_YEAR_BEFORE_RE.search(before) and re.match(
                r"\d\d(?!\d|[.,]\d|\s*(?:°|ast|%|prosent))", text[m.end():]):
            return ""
        return "miinus "

    return _FI_ASCII_MINUS_RE.sub(_sub, text)


# "Lasku on 5 – 3 = 2.": before an equals sign the dash, the slash and the
# colon are sums. A plain fraction stays one ("1/2 = 0,5").
_FI_SUM_RE = re.compile(
    r"(?<![\w.,/:])\d+(?:,\d+)?(?:\s*[-–−/:+*×·]\s*\d+(?:,\d+)?){1,20}(?=\s*=)")

_FI_DIFFERENCE_RE = re.compile(r"(?<==)(\s*\d+(?:,\d+)?)\s+[-–−]\s+(?=\d)")


def _say_sums(text: str) -> str:
    def _divided(m: re.Match[str]) -> str:
        top, sign, bottom = m.group(1), m.group(2), int(m.group(3))
        if sign == "/" and int(top) < bottom:
            return m.group(0)
        return f"{top} jaettuna {number(bottom, 'adessive')}"

    def _sum(m: re.Match[str]) -> str:
        spoken = re.sub(r"(?<![\d,])(\d{1,9})\s*([/:])\s*(\d{1,9})(?![\d,])",
                        _divided, m.group(0))
        return re.sub(r"(?<=[\wäö])\s*[-–−]\s*(?=\d)", " miinus ", spoken)

    return _FI_DIFFERENCE_RE.sub(r"\1 miinus ", _FI_SUM_RE.sub(_sum, text))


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
        lambda m: dotted_number(m.group(0)), text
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
#
# Older books separate the groups with a full stop ("10.000 markkaa"). A
# leading zero means a code or a telephone number.
_FI_THOUSANDS_RE = re.compile(
    r"(?<![\w,])(?<!\d\.)([1-9]\d{0,2}(?:[ \u00a0\u202f]\d{3})+)\b(?!\d)")
_FI_DOTTED_THOUSANDS_RE = re.compile(
    r"(?<![\w.,])([1-9]\d{0,2}(?:\.\d{3})+)\b(?!\.?\d)")


def _join_thousands_groups(text: str) -> str:
    """Glue `24 000` into `24000` so the number pass reads one number."""
    def _join(m: re.Match[str]) -> str:
        return re.sub(r"\D", "", m.group(1))

    return _FI_DOTTED_THOUSANDS_RE.sub(_join, _FI_THOUSANDS_RE.sub(_join, text))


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


# The zero only fills up the column.
_FI_PADDED_AFTER = frozenset({
    "luku", "osa", "kohta", "kuva", "kuvio", "sivu", "kappale", "taulukko",
    "liite", "jakso", "nide",
})

# Marks that the passes before G leave for the case detection, always between
# spaces. They come from the private use area and are gone after G.
_RANGE, _SCORE, _DECADE = "\ue000", "\ue001", "\ue002"
_FI_MARKS_RE = re.compile(f" ?[{_RANGE}{_SCORE}{_DECADE}] ?")


_FI_YEARS_BEFORE_RE = re.compile(
    r"\bvuo(?:sina|sista|sien|sia|det)\s+$", re.IGNORECASE)


def _mark_range(m: re.Match[str]) -> str:
    """``42-45`` -> two numbers with a mark: a range, or a score if it falls."""
    first, last = m.groups()
    falls = int(last) <= int(first) and not (
        len(first) == 4 and len(last) == 2  # "1939–45"
        # "vuosina 384–322 eaa."
        or _FI_YEARS_BEFORE_RE.search(m.string[max(0, m.start() - 12):m.start()]))
    return f"{first} {_SCORE if falls else _RANGE} {last}"


_FI_BEFORE_YEAR_RE = re.compile(
    r"(?:\w*(?:kevät|kevää|kesä|syksy|talv|vuo[nds])\w*|\w*kuu(?:ta|n|ssa|lta|hun|sta)"
    r"|jouluna|juhannuksena|pääsiäisenä)")


def _fi_detect_case(
    tokens: list[tuple[str, str, int, int]],
    idx: int,
    n: int,
    year_shortening: str,
) -> str:
    """Return the num2words `case=` kwarg for the number at token `idx`.

    In order: a governor right before the number (`sivulla 42`), the noun
    right after it (`5 minuutin`, `12 maassa`), then a governor up to three
    words back. The search back stops at a sentence break and at another
    number: in "Sivulla 5 on 12 kuvaa" the page has its number already.
    Numbers in one list share the governor (`sivuilla 3, 5 ja 7`).

    `year_shortening` controls the radio-style shortening convention:
    when set to "radio" (default) and `n` is a plausible 4-digit year
    (1000–2100) governed by a year lemma, the return case is forced to
    `"nominative"` regardless of what the governor would normally
    demand. Set to "full" to honor the full case-agreement table.
    """
    is_year = 1000 <= n <= 2100
    if n < 100 and idx > 1 and tokens[idx - 1][1] in (_RANGE, _SCORE):
        year = tokens[idx - 2][1]  # "1939–45"
        is_year = year.isdecimal() and len(year) == 4 and 1000 <= int(year) <= 2100
    before, after, year_governors = _fi_governors()

    def _governed(lemma: str) -> str:
        if year_shortening == "radio" and is_year and lemma in year_governors:
            return "nominative"
        return before[lemma]

    def _is_decade(k: int) -> bool:
        # "1950-luvulla 70 prosenttia": that "luvulla" has its number.
        return k > 0 and tokens[k - 1][1] == _DECADE

    if idx and tokens[idx - 1][0] == "word":
        lemma = tokens[idx - 1][1].lower()
        if lemma in before and not _is_decade(idx - 1):
            return _governed(lemma)

    # Only separated by space: "(1900) Turussa" is not a pair.
    j = idx + 1
    if j + 1 < len(tokens) and tokens[j][1] == _RANGE:
        j += 2  # "2–3 viikon": both ends agree
    while j < len(tokens) and tokens[j][1] == "eri":
        j += 1
    if j < len(tokens) and tokens[j][0] == "word":
        noun = tokens[j][1]
        if _owns_no_noun(tokens, idx, n, is_year, noun):
            return "nominative"
        case = cardinal_case(noun, n, year=is_year)
        if case is None and noun in after:
            case = after[noun]
        if case is not None:
            return case

    words = 0
    listed = True  # only numbers, commas and "ja" so far
    for k in range(idx - 1, max(-1, idx - 41), -1):
        kind, value, _, _ = tokens[k]
        if kind == "word":
            lemma = value.lower()
            if _is_decade(k):
                break
            if lemma in before:
                return _governed(lemma)
            words += 1
            if words == 3:
                break
            listed = listed and lemma in {"ja", "tai", "sekä"}
        elif kind == "num":
            if not listed:
                break
        elif value in ".!?;:()":
            break
    return "nominative"


def _owns_no_noun(
    tokens: list[tuple[str, str, int, int]], idx: int, n: int, is_year: bool,
    noun: str,
) -> bool:
    """True when the number at ``idx`` does not count the noun after it."""
    if idx == 0:
        return False
    kind, value, _, _ = tokens[idx - 1]
    if value == _SCORE:
        return not is_year  # "voitti 2–1 erässä"
    if kind == "num":
        return False
    if kind != "word":
        return False
    if is_year and (_FI_BEFORE_YEAR_RE.fullmatch(value.lower())
                    or value.lower() == "jo" and n % 50):
        return True  # "Syksyllä 1992 markan arvo"
    if noun in {"hengen", "hengelle"}:
        return False  # "Huone 2 hengelle"
    return is_label(value)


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
        - Telephone numbers and U (thousands groups) come right after O.
          "040 123 4567" must not be joined into thousands, and every later
          pass should see ``24 000`` as one number. D turns ``100-200`` into
          ``100 200``, which would look like a thousands group to U.
        - The minus signs and sums come before M and F, which turn digits
          into words: "-1,5 °C" has no digit after its dash any more by then.
          A dash between two numbers is left for D.
        - M (fractions, units) runs before Q, K and L. The symbol table
          would read ``m²`` and ``½`` on their own, and the abbreviations
          would read ``5 mm.`` as "muun muassa". M leaves the digits in
          place for G, except where the unit has a case ending (``5 %:n``).
        - The ordinals (``5. kerroksessa``) come after T, which owns full
          dates, and before F and G, which would read a cardinal and leave
          the full stop in the sentence.
        - K must run before L: "luku" and "vuosisata" next to a Roman
          numeral decide how it is read, and abbreviations expand to words.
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

    # Telephone numbers, before the "+" becomes a word and the groups are
    # joined into thousands.
    text = expand_phone_numbers(text)

    # Pass U — join thousands groups, so every later pass sees one number.
    # Before the range pass above all: that one turns `100-200` into
    # `100 200`, which looks like a Finnish thousands group.
    text = _join_thousands_groups(text)

    # Hundreds of digits in a row are no number; int() and float() refuse them.
    text = _FI_ENDLESS_DIGITS_RE.sub(lambda m: digits(m.group(0)), text)

    # Sums and minus signs, while the numbers still are digits.
    text = _say_sums(text)
    text = _say_minus_signs(text)

    # Fractions and Pass M (units). Before the symbol pass, which would read
    # "m²" and "½" on their own, and before the abbreviations, so that
    # "5 mm." is a length and not "muun muassa".
    text = _FI_NEXT_SENTENCE_RE.sub("." + _SENTENCE_MARK, text)
    text = expand_fractions(text)
    text = expand_units(text)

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
        text = _drop_citations(text)
        text = _FI_METADATA_PAREN_RE.sub("", text)

    # Pass J2 — TOC dot-leader drop (4+ dots followed by page number).
    # Before J1, which would take the dots alone.
    text = drop_page_numbers(text, " ")

    # Pass J1 — ellipsis collapse (3+ dots surrounded by whitespace → …).
    text = _FI_ELLIPSIS_RE.sub("…", text)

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

    # Ordinals ("5. kerroksessa"), after T has taken the full dates.
    text = expand_ordinals(text).replace(_SENTENCE_MARK, "")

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

    # A section sign that no citation claimed.
    text = _FI_SECTION_SIGN_RE.sub("pykälä ", text)

    # "3a-luokka", "kohta 5a": the letter is said by its name. The units
    # have been read already.
    text = _FI_DIGIT_LETTER_RE.sub(
        lambda m: f" {_FI_LETTER_NAMES[m.group(1).upper()]}", text)

    # Pass C — century expressions.
    def _century_sub(m: re.Match) -> str:
        return f"{_w(int(m.group(1)))} {_DECADE} {m.group(2)}"

    text = _fi_century_re().sub(_century_sub, text)

    # Pass D — numeric ranges. Split the endpoints on the dash and let
    # Pass G's tokenizer + governor detection handle each endpoint
    # independently. `vuosina 1914-1918` under year_shortening="full"
    # inflects both endpoints in essive; under "radio" both stay
    # nominative. The regex only matches 3-4 digit ranges to avoid
    # collision with short math expressions (a session 2 concern).
    text = _FI_RANGE_RE.sub(_mark_range, text)

    # A slash that is no fraction or file number: "24/7", "2024/12/25".
    text = re.sub(r"(?<=\d)\s*/\s*(?=\d)", " ", text)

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
        if "." in m.group(0) and not (m.group(1) == "0") and (
                frac_str.endswith("0") or _FI_NUMBERED_BEFORE_RE.search(
                    text[max(0, m.start() - 24):m.start()])):
            # "Kuva 3.10" and "Python 3.10" are not 3.1.
            return dotted_number(m.group(0))
        try:
            return num2words(float(f"{whole}.{frac_str}"), lang="fi")
        except (NotImplementedError, OverflowError, ValueError):
            return f"{_w(whole)} pilkku {' '.join(_w(int(d)) for d in frac_str)}"

    text = _FI_DECIMAL_RE.sub(_decimal_sub, text)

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
        if (len(value) > 1 and value[0] == "0" and n and i
                and tokens[i - 1][1].lower() in _FI_PADDED_AFTER):
            parts.append(_w(n, case))  # "Luku 01"
        elif len(value) > 1 and value[0] == "0":
            parts.append(digits(value))  # a code: "00100", "0042"
        else:
            parts.append(_w(n, case))
        cursor = end
    parts.append(text[cursor:])
    text = _FI_MARKS_RE.sub(" ", "".join(parts))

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
