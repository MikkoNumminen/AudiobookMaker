"""Pass T: numbers whose meaning depends on what is written around them.

Runs before the symbol, unit, year and number passes, while signs like
``-``, ``%``, ``+`` and ``½`` are still in the text:

    7:00am          -> seven o'clock a m
    in his 40s      -> in his forties
    2 1/2 cups      -> two and a half cups
    a 5-10 km walk  -> a 5 to 10 km walk
    -20 °C          -> minus 20 °C
    Agent 007       -> Agent zero zero seven

What it leaves as digits is said by the later passes.
"""

from __future__ import annotations

import functools
import re

__all__ = ["_pass_t_typed_numbers", "AMOUNT", "plural_word"]

# "1,234.5", "12", ".38"
AMOUNT = r"(?:(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?|(?<![\d.])\.\d+)"

_MONTHS = (
    r"(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|June?|July?"
    r"|Aug(?:ust)?|Sept?(?:ember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\b")


def _words(n: int) -> str:
    from src.tts_normalizer_en import _cardinal_word
    return _cardinal_word(n)


def _digits(text: str) -> str:
    return " ".join(_words(int(ch)) for ch in text if ch.isdigit())


def plural_word(word: str) -> str:
    """``forty`` -> ``forties``, ``six`` -> ``sixes``."""
    if word.endswith("y"):
        return word[:-1] + "ies"
    return word + ("es" if word.endswith(("x", "s")) else "s")


def _with_article(noun: str) -> str:
    return f"{'an' if noun.startswith(('a', 'e', 'i', 'o', 'hour')) else 'a'} {noun}"


@functools.lru_cache(maxsize=1)
def _unit_alternatives() -> str:
    from src.tts_normalizer_en import _load_units
    return "|".join(sorted(map(re.escape, _load_units()), key=len, reverse=True))


# --- groups of digits -------------------------------------------------------

_SPACED_THOUSANDS_RE = re.compile(
    r"(?<![\w.,+-])(?<!\d )[1-9]\d{0,2}(?:[ \u202f]\d{3})+(?![\w-]|[ ,]?\d)")
_INTERNATIONAL_RE = re.compile(
    r"(?<!\w)\+(\d{1,3}(?:[ -]\(0\))?(?:[ -]\d{2,4}){2,5})(?![\w-])")
_NATIONAL_RE = re.compile(r"(?<![\w.,/:-])0\d{1,3}-\d{5,8}(?![\w-])")
_CODE_RE = re.compile(r"(?<![\w.,/:-])0\d+(?!\w|[.,/:-]\d)")
_MONTH_NEXT_RE = re.compile(r"\s+(?:of\s+)?" + _MONTHS)
_MONTH_BEFORE_RE = re.compile(r"\b" + _MONTHS + r"\.?\s+$")


def _digit_groups(text: str) -> str:
    text = _SPACED_THOUSANDS_RE.sub(
        lambda m: re.sub(r"\D", "", m.group(0)), text)

    def _spoken(number: str) -> str:
        return ", ".join(_digits(g) for g in re.findall(r"\d+", number))

    def _code(m: re.Match[str]) -> str:
        # "05 January" is a day, "007" is not a quantity.
        if len(m.group(0)) == 2 and (
                _MONTH_NEXT_RE.match(source, m.end())
                or _MONTH_BEFORE_RE.search(source[max(0, m.start() - 12):m.start()])):
            return m.group(0)
        return _digits(m.group(0))

    text = _INTERNATIONAL_RE.sub(lambda m: "plus " + _spoken(m.group(1)), text)
    text = _NATIONAL_RE.sub(lambda m: _spoken(m.group(0)), text)
    source = text
    return _CODE_RE.sub(_code, text)


# --- times ------------------------------------------------------------------

_HOUR = r"(?:1[0-2]|0?[1-9])"
_AMPM = r"[AaPp]\.?\s?[Mm]\b"
_AMPM_RANGE_RE = re.compile(
    rf"(?<![\d.,:])({_HOUR}(?:[:.][0-5]\d)?(?:\s?{_AMPM}\.?)?)\s?-\s?"
    rf"(?={_HOUR}(?:[:.][0-5]\d)?\s?{_AMPM})")
_AMPM_RE = re.compile(
    rf"(?<![\d.,:$£€])({_HOUR})(?:[:.]([0-5]\d))?\s?([AaPp])(\.?)\s?[Mm]\b(\.)?")
_CLOCK_RANGE_RE = re.compile(r"(\b\d{1,2}:[0-5]\d)\s?-\s?(?=\d{1,2}:[0-5]\d\b)")
_LONG_TIME_RE = re.compile(
    r"(?<![\d:.])(\d{1,2}):([0-5]\d):([0-5]\d)(?![\d:])")
# A weekday or a time zone goes on with the sentence: "7 a.m. Monday".
_SENTENCE_END_RE = re.compile(
    r"[\"')]*(?:\s*$|\s*\n|\s+[\"'(]?(?!Mon|Tue|Wed|Thu|Fri|Sat|Sun"
    r"|[ECMP][SD]?T\b|GMT|UTC)[A-Z])")


def _minute(minute: int) -> str:
    if minute == 0:
        return "zero"
    return f"oh {_words(minute)}" if minute < 10 else _words(minute)


def _times(text: str) -> str:
    text = _AMPM_RANGE_RE.sub(r"\1 to ", text)
    source = _CLOCK_RANGE_RE.sub(r"\1 to ", text)

    def _ampm(m: re.Match[str]) -> str:
        hour, minute, letter, dotted, stop = m.groups()
        if minute is None:
            spoken = _words(int(hour))
        elif int(minute) == 0:
            spoken = f"{_words(int(hour))} o'clock"
        else:
            spoken = f"{_words(int(hour))} {_minute(int(minute))}"
        # The full stop of "a.m." is also the sentence's when one ends here.
        ends = stop and (not dotted or _SENTENCE_END_RE.match(
            source[m.end():m.end() + 12]))
        return f"{spoken} {letter} {'m' if letter.islower() else 'M'}" + (
            "." if ends else "")

    text = _AMPM_RE.sub(_ampm, source)
    return _LONG_TIME_RE.sub(
        lambda m: f"{_words(int(m.group(1)))} {_minute(int(m.group(2)))} "
                  f"{_minute(int(m.group(3)))}", text)


# "13:4" after one of these is a chapter and a verse.
_VERSE_RE = re.compile(
    r"\b((?:[Cc]hapters?|[Vv]erses?|Genesis|Exodus|Leviticus|Numbers"
    r"|Deuteronomy|Joshua|Judges|Ruth|Samuel|Kings|Chronicles|Ezra|Nehemiah"
    r"|Esther|Job|Psalms?|Proverbs|Ecclesiastes|Isaiah|Jeremiah|Lamentations"
    r"|Ezekiel|Daniel|Hosea|Joel|Amos|Jonah|Micah|Zechariah|Malachi|Matthew"
    r"|Mark|Luke|John|Acts|Romans|Corinthians|Galatians|Ephesians|Philippians"
    r"|Colossians|Thessalonians|Timothy|Titus|Hebrews|James|Peter|Jude"
    r"|Revelation|Matt|Gen|Ps|Cor)\.?\s+\d{1,3}):(?=\d{1,3}(?![\d:]))")


# --- decades and ages -------------------------------------------------------

_FULL_DECADE_RE = re.compile(r"\b(1\d{3}|20\d{2})'?s\b")
_SHORT_DECADE_RE = re.compile(r"'(\d0)'?s\b")
_AGE_RE = re.compile(
    r"\b((?:his|her|their|my|our|your|its|the|early|late|mid|lower|upper|high"
    r"|low)[ -])([2-9]0)'?s\b(?! of\b)", re.IGNORECASE)
_ROUND_PLURAL_RE = re.compile(r"\b(10|100|1000)s(?=\s+of\b)")
_NAMED_PLURAL_RE = re.compile(r"\b([A-Z][A-Za-z]*-?)(\d{1,4})s\b")
_OLD_MONEY_RE = re.compile(r"£(\d+) (\d{1,2})s\b\.?(?: (\d{1,2})d\b\.?)?")
_COUNTS = {"10": "tens", "100": "hundreds", "1000": "thousands"}


def _decades(text: str) -> str:
    from src.tts_normalizer_en import _decade_to_words, _short_decade_to_words

    def _old_money(m: re.Match[str]) -> str:
        spoken = f"£{m.group(1)} {_words(int(m.group(2)))} shillings"
        if m.group(3):
            spoken += f" and {_words(int(m.group(3)))} pence"
        return spoken

    text = _OLD_MONEY_RE.sub(_old_money, text)
    text = _ROUND_PLURAL_RE.sub(lambda m: _COUNTS[m.group(1)], text)
    text = _FULL_DECADE_RE.sub(
        lambda m: _decade_to_words(int(m.group(1))), text)
    text = _SHORT_DECADE_RE.sub(
        lambda m: _short_decade_to_words(int(m.group(1))), text)
    text = _AGE_RE.sub(
        lambda m: m.group(1) + _short_decade_to_words(int(m.group(2))), text)
    return _NAMED_PLURAL_RE.sub(
        lambda m: f"{m.group(1).rstrip('-')} "
                  f"{plural_word(_words(int(m.group(2))))}", text)


# --- fractions --------------------------------------------------------------

_GLYPHS = {"½": (1, 2), "⅓": (1, 3), "⅔": (2, 3), "¼": (1, 4), "¾": (3, 4),
           "⅛": (1, 8), "⅜": (3, 8), "⅝": (5, 8), "⅞": (7, 8), "⅕": (1, 5)}
_GLYPH_CLASS = f"[{''.join(_GLYPHS)}]"
_NINE_ELEVEN_RE = re.compile(r"(?<![\d/])9/11(?![\d/])")
_MIXED_RE = re.compile(
    r"(?<![\w.,/$£€-])(\d{1,3})(?:[ -](\d{1,2})/(\d{1,2})(?![\d/])"
    rf"|[ -]?({_GLYPH_CLASS}))(?:\s?([A-Za-z]{{1,4}})\b)?")
# After these a pair of numbers is a date: "on 5/12".
_DAY_PAIR_RE = re.compile(
    r"\b(on|since|until)\s+(\d{1,2})/(\d{1,2})(?![\d/]|\s+of\b)",
    re.IGNORECASE)
# "1/20 of the voters", "2/3rds"
_BIG_DENOMINATOR_RE = re.compile(
    r"(?<![\d/])(\d{1,2})/(\d{1,3})"
    rf"(?:(?:rd|th)s?\b|(?=\s+of\b)(?!\s+of\s+{_MONTHS}))")


def _part(top: int, bottom: int) -> str:
    from src.tts_normalizer_en import _FRACTION_DENOMINATORS, _ordinal_word
    name = _FRACTION_DENOMINATORS.get(bottom) or _ordinal_word(bottom)
    if top == 1:
        return f"one {name}"
    return f"{_words(top)} {'halves' if name == 'half' else name + 's'}"


@functools.lru_cache(maxsize=1)
def _fraction_of_unit_re() -> re.Pattern[str]:
    return re.compile(
        rf"(?:\b(an?)\s+)?(?<![\w./])(?:(\d)/(\d{{1,2}})|({_GLYPH_CLASS}))"
        rf"\s?({_unit_alternatives()})\b(?:\.(?=\s+[a-z]))?")


def _fractions(text: str) -> str:
    from src.tts_normalizer_en import _load_units

    def _value(top: str, bottom: str, glyph: str) -> tuple[int, int]:
        return _GLYPHS[glyph] if glyph else (int(top), int(bottom))

    def _mixed(m: re.Match[str]) -> str:
        whole, top, bottom, glyph, word = m.groups()
        a, b = _value(top, bottom, glyph)
        if not 0 < a < b:
            return m.group(0)
        part = _part(a, b)
        if a == 1:
            part = _with_article(part.removeprefix("one "))
        spoken = f"{_words(int(whole))} and {part}"
        if not word:
            return spoken
        unit = _load_units().get(word)
        return f"{spoken} {unit[1] if unit else word}"

    def _of_unit(m: re.Match[str]) -> str:
        article, top, bottom, glyph, unit = m.groups()
        a, b = _value(top, bottom, glyph)
        if not 0 < a < b:
            return m.group(0)
        one = _load_units()[unit][0]
        if article:
            return f"{article} {_part(a, b).removeprefix('one ')} {one}"
        if (a, b) == (1, 2):
            return f"half {_with_article(one)}"
        return f"{_part(a, b)} of {_with_article(one)}"

    def _big(m: re.Match[str]) -> str:
        a, b = int(m.group(1)), int(m.group(2))
        return _part(a, b) if 0 < a < b else m.group(0)

    text = _NINE_ELEVEN_RE.sub("nine eleven", text)
    text = _DAY_PAIR_RE.sub(r"\1 \2 \3", text)
    text = _MIXED_RE.sub(_mixed, text)
    text = _fraction_of_unit_re().sub(_of_unit, text)
    return _BIG_DENOMINATOR_RE.sub(_big, text)


# --- ranges and signs -------------------------------------------------------

_MONEY_RANGE_RE = re.compile(rf"([$£€])({AMOUNT})\s?-\s?[$£€]?(?={AMOUNT})")
_PERCENT_RANGE_RE = re.compile(
    rf"(?<![\w.,-])({AMOUNT})\s?%?\s?-\s?(?={AMOUNT}\s?%)")
_SPACED_RANGE_RE = re.compile(rf"(?<![\w.,-])({AMOUNT}) - (?={AMOUNT}\s+[a-z])")
_HEIGHT_RE = re.compile(r"(?<![\w.'])(\d)'\s?(\d|1[01])(?:\"|'')")
_FEET_RE = re.compile(r"(?<![\w.'])(\d)'(?=\s+(?:tall|high|long|wide|deep)\b)")
_DEGREE_ADJECTIVE_RE = re.compile(r"\b(an?\s\d+)\s?°(?=[ -][a-z])")
_MINUS_RE = re.compile(r"(?<![\w%°)\]\-.,'\"])-(?=[$£€]?\.?\d)")


@functools.lru_cache(maxsize=1)
def _unit_range_re() -> re.Pattern[str]:
    return re.compile(
        rf"(?<![\w.,-])({AMOUNT})\s?-\s?"
        rf"(?={AMOUNT}\s?(?:°|(?:{_unit_alternatives()})\b))")


def _ranges(text: str) -> str:
    text = _HEIGHT_RE.sub(
        lambda m: f"{_words(int(m.group(1)))} feet {_words(int(m.group(2)))}",
        text)
    text = _FEET_RE.sub(lambda m: f"{_words(int(m.group(1)))} feet", text)
    text = _MONEY_RANGE_RE.sub(r"\2 to \1", text)
    text = _PERCENT_RANGE_RE.sub(r"\1 to ", text)
    text = _unit_range_re().sub(r"\1 to ", text)
    text = _SPACED_RANGE_RE.sub(r"\1 to ", text)
    text = _DEGREE_ADJECTIVE_RE.sub(r"\1 degree", text)
    return _MINUS_RE.sub("minus ", text)


def _pass_t_typed_numbers(text: str) -> str:
    """Rewrite the typed numbers; see the module docstring."""
    if not re.search(rf"\d|{_GLYPH_CLASS}", text):
        return text
    text = _digit_groups(text)
    text = _times(text)
    text = _VERSE_RE.sub(r"\1, ", text)
    text = _decades(text)
    text = _fractions(text)
    return _ranges(text)
