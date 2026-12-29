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

__all__ = ["_pass_t_typed_numbers", "AMOUNT", "MONTH", "plural_word"]

# "1,234.5", "12", ".38"
AMOUNT = r"(?:(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?|(?<![\d.])\.\d+)"

MONTH = (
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


@functools.lru_cache(maxsize=1)
def _count_of_amounts_re() -> re.Pattern[str]:
    return re.compile(rf"\s?(?:{_unit_alternatives()})\b{_PLURAL_NOUN}")


# --- groups of digits -------------------------------------------------------

_SPACED_THOUSANDS_RE = re.compile(
    r"(?<![\w.,:+-])(?<!\d )[1-9]\d{0,2}(?:[ \u202f]\d{3})+(?![\w-]|[ ,]?\d)")
_INTERNATIONAL_RE = re.compile(
    r"(?<!\w)\+(\d{1,3}(?:[ -]?\(0\)(?:\d{1,4})?)?(?:[ -]\d{2,4}){2,5})(?![\w-])")
# Longer than a number has a name for: a key, or the digits of a constant.
_ENDLESS_RE = re.compile(r"(?:\d{1,3}(?:,\d{3}){12,}|\d{40,})(?:\.\d+)?")
# "Take 2 500 mg tablets" is a count and a dose.
_PLURAL_NOUN = (
    r"\s+(?!(?:was|has|is|as|this|its|his|does|across|always|perhaps|towards"
    r"|less|times|plus|minus|per)\b)[a-z]+s\b")
# Without "000" at the end a small-letter noun, a sign or one of these words
# shows that the groups are one number and not the cells of a table.
_AMOUNT_BEFORE_RE = re.compile(
    r"(?:[$£€]|\b(?:of|about|around|over|nearly|almost|than|to|from|between"
    r"|approximately|some|only|reached)\s)$", re.IGNORECASE)
_ROW_NAME_RE = re.compile(
    r"\b(?!(?:The|A|An|In|At|On|To|From|Of|And|But|Nearly|By|With|For|Is|Was"
    r"|When|Then|So|If|As|All|These|Those|Some|About|Over|Around|Almost|Only"
    r"|Between|Another|More|Up)\b)[A-Z][\w.]*\s$")
# "at 1400 hours", "from 1400 hours to 1600 hours", "before 0600 hrs"
_HOURS = r"\s*(?:hours|hrs?|h)\b(?!\s+(?:of|an?|per|each)\b)(?:\.(?=\s+[a-z]))?"
_MILITARY = r"([01]\d|2[0-3])([0-5]\d)"
_MILITARY_RE = re.compile(
    rf"\b((?:at|by|until|since)\s+){_MILITARY}{_HOURS}", re.IGNORECASE)
_MILITARY_SPAN_RE = re.compile(
    rf"\b((?:from|between)\s+){_MILITARY}{_HOURS}(\s+(?:to|and|until|till)\s+)"
    rf"{_MILITARY}{_HOURS}", re.IGNORECASE)
_MILITARY_ZERO_RE = re.compile(rf"(?<![\w.,/:$£€-])()(0\d)([0-5]\d){_HOURS}")
# "Vol. 01", "Chapter 01": the zero only fills up the column.
_PADDED_NUMBER_RE = re.compile(
    r"\b(?:[Vv]ols?|[Nn]os?|pp?|[Ff]igs?|[Cc]h|[Ss]ec)\.\s$"
    r"|\b(?:Chapter|Volume|Part|Book|Section|Figure|Table|Page|Lesson|Unit)\s$")
_NATIONAL_RE = re.compile(r"(?<![\w.,/:-])0\d{1,3}-\d{5,8}(?![\w-])")
_CODE_RE = re.compile(r"(?<![\w.,/:-])0\d+(?!\w|[.,/:-]\d)")
_MONTH_NEXT_RE = re.compile(r"\s+(?:of\s+)?" + MONTH)
_MONTH_BEFORE_RE = re.compile(r"\b" + MONTH + r"\.?\s+$")


def _digit_groups(text: str) -> str:
    def _endless(m: re.Match[str]) -> str:
        whole, _, part = m.group(0).partition(".")
        return f" {_digits(whole)}{' point ' + _digits(part) if part else ''} "

    def _military(cue: str, hours: str, minutes: str) -> str:
        hour, minute = int(hours), int(minutes)
        spoken = ("zero " if hour < 10 else "") + _words(hour)
        return f"{cue}{spoken} {_minute(minute) if minute else 'hundred'} hours"

    def _thousands(m: re.Match[str]) -> str:
        before = m.string[max(0, m.start() - 24):m.start()]
        after = m.string[m.end():m.end() + 40]
        joined = re.sub(r"\D", "", m.group(0))
        if joined.endswith("000"):
            return joined
        if (_LABEL_RE.search(before) or _MONTH_BEFORE_RE.search(before)
                or re.search(r"\b[Ff]light\s$", before)
                or _count_of_amounts_re().match(after)):
            return m.group(0)
        if _ROW_NAME_RE.search(before) or not (
                _AMOUNT_BEFORE_RE.search(before)
                or re.match(r"\s?[$£€%°]|\s(?!(?:and|or|to|vs)\b)[A-Za-z]", after)):
            return m.group(0)
        return joined

    text = _ENDLESS_RE.sub(_endless, text)
    text = _MILITARY_SPAN_RE.sub(
        lambda m: _military(*m.group(1, 2, 3)) + _military(*m.group(4, 5, 6)),
        text)
    for pattern in (_MILITARY_RE, _MILITARY_ZERO_RE):
        text = pattern.sub(lambda m: _military(*m.groups()), text)
    text = _SPACED_THOUSANDS_RE.sub(_thousands, text)

    def _spoken(number: str) -> str:
        return ", ".join(_digits(g) for g in re.findall(r"\d+", number))

    def _code(m: re.Match[str]) -> str:
        # "05 January" is a day, "007" is not a quantity.
        if len(m.group(0)) == 2 and (
                _MONTH_NEXT_RE.match(source, m.end())
                or _MONTH_BEFORE_RE.search(source[max(0, m.start() - 12):m.start()])):
            return m.group(0)
        if _PADDED_NUMBER_RE.search(source[max(0, m.start() - 9):m.start()]):
            return m.group(0).lstrip("0") or "0"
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
# Only a typical first word begins a sentence here. "At 3 a.m. I woke up" and
# "7 a.m. Monday" go on.
_SENTENCE_END_RE = re.compile(
    r"[\"')]*(?:\s*$|\s*\n|\s+[\"'(]?(?:He|She|It|They|We|You|A(?!\.)|An|The"
    r"|This|That|These|Those|There|Then|But|And|So|If|In|On|At|As|After|Before"
    r"|When|While|What|Why|How|His|Her|Their|Its|My|Our|No|Yes|Now|Not|One|For"
    r"|From)\b)")
# "at 9.30", "the 9.15 train"; "the price stood at 7.30" is a decimal


@functools.lru_cache(maxsize=1)
def _dotted_time_re() -> re.Pattern[str]:
    from src.tts_normalizer_en import _load_units
    # "at 7.30 in the morning", "at 9.30 hrs" and "at 9.30 s" stay times.
    units = {word for unit, names in _load_units().items()
             if unit not in {"s", "hr", "hrs", "min", "mins"}
             for word in (unit, *names)}
    return re.compile(
        r"\b(at|until|till) (1[0-2]|[1-9])\.([0-5][05])(?![\d%]|\.\d)"
        r"(?!\s?(?:[$£€°]|per\b|percent|million|billion|each|a share|stars?"
        r"|dollars|euros|pounds|points|times|degrees|volts|inch(?:es)?|micro\w+"
        r"|\w*met(?:er|re)s?\b|lit(?:er|re)s?\b|kilo\w+|[KkMm]?[WVA]\b"
        rf"|(?i:{'|'.join(sorted(map(re.escape, units), key=len, reverse=True))})\b))")


_TRAIN_TIME_RE = re.compile(
    r"(?<![\w$£€.,])(1\d|2[0-3]|[1-9])\.([0-5]\d)"
    r"(?=\s+(?:train|bus|boat|ferry|flight)\b)")
_PRICE_RE = re.compile(
    r"\b(?:prices?d?|stood|stands?|trad\w+|valued|rated?|rates|ratings?|ratios?"
    r"|shares?|scored?|speeds?|version|average\w*|alpha|measured|peaked|pH)\b",
    re.IGNORECASE)
# "a 2h 30m flight", "in 4m 32s", "1hr 30m"
_DURATION_RE = re.compile(
    r"(?<![\w.,])(\d+)\s?(?:h|hrs?)\.?\s?(\d{1,2})\s?(?:m|mins?)\b"
    r"(?:\s?(\d{1,2})\s?(?:s|secs?)\b)?")
_MINUTES_RE = re.compile(
    r"(?<![\w.,])(\d+)\s?m(?:in)?\s?(\d{1,2})\s?s(?:ec)?\b")


def _minute(minute: int) -> str:
    if minute == 0:
        return "zero"
    return f"oh {_words(minute)}" if minute < 10 else _words(minute)


def _clock(hour: int, minute: int) -> str:
    if minute == 0:
        return f"{_words(hour)} " + ("o'clock" if hour < 13 else "hundred hours")
    return f"{_words(hour)} {_minute(minute)}"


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

    def _dotted(m: re.Match[str]) -> str:
        before = m.string[max(0, m.start() - 40):m.start()]
        if _PRICE_RE.search(re.split(r"[.!?]\s", before)[-1]):
            return m.group(0)
        return f"{m.group(1)} {_clock(int(m.group(2)), int(m.group(3)))}"

    def _length(m: re.Match[str], names: tuple[str, ...]) -> str:
        from src.tts_normalizer_en import _describes
        one = _describes(m.string, m.start(), m.end())
        return " ".join(
            f"{_words(int(n))} {name}{'' if one or int(n) == 1 else 's'}"
            for n, name in zip(m.groups(), names) if n)

    text = _dotted_time_re().sub(_dotted, text)
    text = _TRAIN_TIME_RE.sub(
        lambda m: _clock(int(m.group(1)), int(m.group(2))), text)
    text = _DURATION_RE.sub(
        lambda m: _length(m, ("hour", "minute", "second")), text)
    text = _MINUTES_RE.sub(lambda m: _length(m, ("minute", "second")), text)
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
    r"|Revelation|Gen|Ps|Cor)\.?\s+\d{1,3}):(?=\d{1,3}(?![\d:]))")


_BOOKS = {
    "Gen": "Genesis", "Exod": "Exodus", "Ex": "Exodus", "Lev": "Leviticus",
    "Num": "Numbers", "Deut": "Deuteronomy", "Josh": "Joshua",
    "Judg": "Judges", "Sam": "Samuel", "Chr": "Chronicles",
    "Chron": "Chronicles", "Neh": "Nehemiah", "Ps": "Psalm", "Pss": "Psalms",
    "Prov": "Proverbs", "Eccl": "Ecclesiastes", "Isa": "Isaiah",
    "Jer": "Jeremiah", "Lam": "Lamentations", "Ezek": "Ezekiel",
    "Dan": "Daniel", "Hos": "Hosea", "Mic": "Micah", "Zech": "Zechariah",
    "Mal": "Malachi", "Matt": "Matthew", "Mt": "Matthew", "Mk": "Mark",
    "Lk": "Luke", "Jn": "John", "Rom": "Romans", "Cor": "Corinthians",
    "Gal": "Galatians", "Eph": "Ephesians", "Phil": "Philippians",
    "Col": "Colossians", "Thess": "Thessalonians", "Tim": "Timothy",
    "Tit": "Titus", "Heb": "Hebrews", "Jas": "James", "Pet": "Peter",
    "Rev": "Revelation",
}
_SHORT_BOOK_RE = re.compile(
    rf"\b({'|'.join(sorted(_BOOKS, key=len, reverse=True))})\b\.?"
    r"(?=\s+\d{1,3}:\d{1,3}(?![\d:]))")
# "Lunch with Tim 12:30" names a friend, "2 Tim 3:16" and "Tim. 3:16" a book.
_BOOKS_LIKE_NAMES = frozenset({"Dan", "Tim", "Sam", "Phil", "Josh", "Matt"})


def _short_book(m: re.Match[str]) -> str:
    short = m.group(1)
    if (short in _BOOKS_LIKE_NAMES and not m.group(0).endswith(".")
            and not re.search(r"\b[1-3]\s$",
                              m.string[max(0, m.start() - 3):m.start()])):
        return m.group(0)
    return _BOOKS[short]


# --- decades and ages -------------------------------------------------------

_FULL_DECADE_RE = re.compile(r"\b(1\d{3}|20\d{2})'?s\b")
_SHORT_DECADE_RE = re.compile(r"'(\d0)'?s\b")
# "the 30s rest", "three 30s planks"
_TIMED = (
    r"(?!\s(?:rests?|timers?|planks?|holds?|sprints?|breaks?|intervals?|pauses?"
    r"|bursts?|exposures?|delays?|timeouts?|laps?|clips?|videos?|countdowns?)\b)")
_AGE_RE = re.compile(
    r"\b((?:his|her|their|my|our|your|its|the|early|late|mid|lower|upper|high"
    rf"|low)[ -])([2-9]0)'?s\b(?! of\b){_TIMED}", re.IGNORECASE)
# "the twenties and 30s", "sixties, 70s and 80s": the rest of the list
_NEXT_DECADE_RE = re.compile(
    r"\b((?:twen|thir|for|fif|six|seven|eigh|nine)ties"
    r"(?:,? (?:and|or|to) |, | ?[-/&\u2013] ?))'?([1-9]0)'?s\b", re.IGNORECASE)
_DECADE_THING_RE = re.compile(
    r"\b((?:(?:roaring|swinging|naughty) )?)([2-9]0)'?s\b(?=(?P<thing>\s+(?:music"
    r"|pop|rock|disco|fashions?|styles?|hits?|hair|movies?|films?|songs?"
    r"|sitcoms?|kids?|vibes?|nostalgia|classics?|synth)\b)?)", re.IGNORECASE)
# "two 747s", "a couple of 20s", "in 2s and 3s"
_COUNTED_PLURAL_RE = re.compile(
    r"\b((?:two|three|four|five|six|seven|eight|nine|ten|dozen|several|many|few"
    r"|both|these|those|some|couple of|pair of) )(\d{1,4})s\b(?! (?:of|each)\b)"
    + _TIMED,
    re.IGNORECASE)
_IN_GROUPS_RE = re.compile(r"\b(in )(\d)s( and | or )(\d)s\b")
_ROUND_PLURAL_RE = re.compile(r"\b(10|100|1000)s(?=\s+of\b)")
_NAMED_PLURAL_RE = re.compile(r"\b([A-Z][A-Za-z]*-?)(\d{1,4})s\b")
_OLD_MONEY_RE = re.compile(r"£(\d+) (\d{1,2})s\b\.?(?: (\d{1,2})d\b\.?)?")
# "He paid 10s. for the hat", "It cost 2s. 6d."
_SHILLINGS_RE = re.compile(
    r"\b(?:((?:paid|pays?|costs?|charged|owed|worth|price (?:was|is|of))\s)"
    r"(\d{1,2})s\.|()(\d{1,2})s\.(?=\s?\d{1,2}d\b))(?:\s?(\d{1,2})d\b\.?)?")
_COUNTS = {"10": "tens", "100": "hundreds", "1000": "thousands"}


def _decades(text: str) -> str:
    from src.tts_normalizer_en import _decade_to_words, _short_decade_to_words

    def _old_money(m: re.Match[str]) -> str:
        if m.re is _OLD_MONEY_RE:
            front, shillings, pence = f"£{m.group(1)} ", m.group(2), m.group(3)
        else:
            front = m.group(1) or ""
            shillings, pence = m.group(2) or m.group(4), m.group(5)
        spoken = (f"{front}{_words(int(shillings))} "
                  f"shilling{'' if int(shillings) == 1 else 's'}")
        if pence:
            spoken += f" and {_words(int(pence))} " + (
                "penny" if int(pence) == 1 else "pence")
        # The full stop of "6d." is also the sentence's when one ends here.
        ends = m.group(0).endswith(".") and re.match(
            r"\s*$|\s*\n|\s+[\"'(]?[A-Z]", m.string[m.end():m.end() + 8])
        return spoken + ("." if ends else "")

    text = _OLD_MONEY_RE.sub(_old_money, text)
    text = _SHILLINGS_RE.sub(_old_money, text)
    text = _ROUND_PLURAL_RE.sub(lambda m: _COUNTS[m.group(1)], text)
    text = _FULL_DECADE_RE.sub(
        lambda m: _decade_to_words(int(m.group(1))), text)
    text = _SHORT_DECADE_RE.sub(
        lambda m: _short_decade_to_words(int(m.group(1))), text)
    text = _AGE_RE.sub(
        lambda m: m.group(1) + _short_decade_to_words(int(m.group(2))), text)
    text = _DECADE_THING_RE.sub(
        lambda m: m.group(1) + _short_decade_to_words(int(m.group(2)))
        if m.group(1) or m.group("thing") else m.group(0), text)
    # Each number that is read makes the next one part of the list.
    while (listed := _NEXT_DECADE_RE.sub(
            lambda m: m.group(1) + plural_word(_words(int(m.group(2)))),
            text)) != text:
        text = listed

    def _plural(number: str) -> str:
        return plural_word(_words(int(number)))

    text = _COUNTED_PLURAL_RE.sub(
        lambda m: m.group(1) + _plural(m.group(2)), text)
    text = _IN_GROUPS_RE.sub(
        lambda m: f"{m.group(1)}{_plural(m.group(2))}{m.group(3)}"
                  f"{_plural(m.group(4))}", text)
    return _NAMED_PLURAL_RE.sub(
        lambda m: f"{m.group(1).rstrip('-')} "
                  f"{plural_word(_words(int(m.group(2))))}", text)


# --- fractions --------------------------------------------------------------

_GLYPHS = {"½": (1, 2), "⅓": (1, 3), "⅔": (2, 3), "¼": (1, 4), "¾": (3, 4),
           "⅛": (1, 8), "⅜": (3, 8), "⅝": (5, 8), "⅞": (7, 8), "⅕": (1, 5)}
_GLYPH_CLASS = f"[{''.join(_GLYPHS)}]"
# "2-2½ hours", "2½-3 hours"
_MIXED_NUMBER = rf"\d{{1,3}}(?: \d{{1,2}}/\d{{1,2}}(?![\d/])| ?{_GLYPH_CLASS})"
_MIXED_RANGE_RE = re.compile(
    rf"(?<![\w.,/$£€-])(?:({_MIXED_NUMBER}|{_GLYPH_CLASS}) ?- ?(?=\d|{_GLYPH_CLASS})"
    rf"|(\d{{1,3}}) ?- ?(?={_MIXED_NUMBER}))")
_NINE_ELEVEN_RE = re.compile(r"(?<![\d/])9/11(?![\d/])")
_MIXED_RE = re.compile(
    r"(?<![\w.,/$£€-])(\d{1,3})(?:[ -](\d{1,2})/(\d{1,2})(?![\d/])"
    rf"|[ -]?({_GLYPH_CLASS}))(?:\s?([A-Za-z]{{1,4}})\b)?")
# After these a pair of numbers is a date: "on 5/12". "Until 2/3 full" and
# "on 1/2 the island" are parts.
_DAY_PAIR_RE = re.compile(
    r"\b(on|since|until)\s+"
    r"(?!(?:1/2|[12]/3|[13]/4)\s+(?:full|empty|done|cooked|baked|gone|an?|the|is"
    r"|are|was|were|has|have|had|remains?|remained|voted|majority|his|her|its"
    r"|their|my|our|your)\b)"
    r"(\d{1,2})/(\d{1,2})(?![\d/]|\s+of\b"
    r"|[ -](?:acres?|inch(?:es)?|miles?|cups?|pay|time|hours?|teaspoons?"
    r"|tablespoons?|pounds?|ounces?|scale|power|speed|rations?)\b)",
    re.IGNORECASE)
# "1/20 of the voters", "2/3rds"
_BIG_DENOMINATOR_RE = re.compile(
    r"(?<![\d/])(\d{1,2})/(\d{1,3})"
    rf"(?:(?:rd|th)s?\b|(?=\s+of\b)(?!\s+of\s+{MONTH}))")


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

    def _mixed_range(m: re.Match[str]) -> str:
        before = m.string[max(0, m.start() - 12):m.start()]
        if " - " in m.group(0) and _LABEL_RE.search(before):
            return m.group(0)  # "Step 2 - 2½ cups of flour"
        return f"{m.group(1) or m.group(2)} to "

    def _mixed(m: re.Match[str]) -> str:
        whole, top, bottom, glyph, word = m.groups()
        before = m.string[max(0, m.start() - 24):m.start()]
        if m.group(0)[len(whole)] == " " and (
                _LABEL_RE.search(before) or _MONTH_BEFORE_RE.search(before)):
            return m.group(0)  # "In group 2 1/3 of the patients"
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
    text = _MIXED_RANGE_RE.sub(_mixed_range, text)
    text = _MIXED_RE.sub(_mixed, text)
    text = _fraction_of_unit_re().sub(_of_unit, text)
    return _BIG_DENOMINATOR_RE.sub(_big, text)


# --- ranges and signs -------------------------------------------------------

_DASH = r"[ \t]?-[ \t]?"
_MONEY_RANGE_RE = re.compile(
    rf"([$£€])({AMOUNT})({_DASH})[$£€]?(?=({AMOUNT}))")
_MONEY_AFTER_RANGE_RE = re.compile(
    rf"(?<![\w.,-])({AMOUNT})({_DASH})"
    rf"(?=({AMOUNT})\s?(?:[$£€¢]|(?:USD|GBP|EUR|JPY|INR)\b))")
_PERCENT_RANGE_RE = re.compile(
    rf"(?<![\w.,-])({AMOUNT})[ \t]?%?({_DASH})(?=({AMOUNT})\s?%)")
_SPACED_RANGE_RE = re.compile(
    rf"(?<![\w.,-])({AMOUNT})( - )(?=({AMOUNT})\s+[a-z])")
# The number behind one of these is a name: "Step 2 - 30 minutes of rest".
_LABEL_RE = re.compile(
    r"\b(?:chapter|step|day|part|table|tip|exercise|phase|level|room|round"
    r"|stage|question|page|act|scene|appendix|module|group|class|section|unit"
    r"|lesson|week|month|year|item|figure|rule|volume|book|problem|number|no\."
    r"|version|episode|season|track|test|case|example|game|set|type|grade)\s$",
    re.IGNORECASE)
_FEET_INCHES_RE = re.compile(
    r"(?<![\w.])(\d{1,3})\s?(?:ft\.?|feet|foot) (\d{1,2})"
    r"(?:in\b(?:\.(?=\s+[a-z]))?|\s?in\.(?=\s+[a-z])|\s?in(?=\.)"
    r"|\s?in(?=\s+(?:tall|high|long|wide|deep)\b|,|\s*$))", re.MULTILINE)
_GLUED_INCHES_RE = re.compile(r"(?<![\w.])(\d+(?:\.\d+)?)in\b(?!\.\w)")
_INCH_MARK_RE = re.compile(
    r"(?<![\w.'])(\d+(?:\.\d+)?)\"(?=(?P<noun>[ -][a-z])|[,.;:)]|\s*$)",
    re.MULTILINE)
_GLUED_HEIGHT_RE = re.compile(  # "He was 6ft2"
    r"(?<![\w.,])(\d)ft(\d|1[01])(?:in)?(?![\w\u00b2\u00b3]|[.,]\d)")
_HEIGHT_RE = re.compile(r"(?<![\w.'])(\d)'\s?(\d|1[01])(?:\"|'')")
_FEET_RE = re.compile(r"(?<![\w.'])(\d)'(?=\s+(?:tall|high|long|wide|deep)\b)")
_DEGREE_ADJECTIVE_RE = re.compile(r"\b(an?\s\d+)\s?°(?=[ -][a-z])")
_TIMES_RE = re.compile(
    r"(?<=\d)\s?\u00d7\s?(?=10(?:\^|[\u2070-\u207e\u00b9\u00b2\u00b3])"
    r"|[\d.,]+(?:\s?\u00d7\s?[\d.,]+)*\s?=)")
_MINUS_RE = re.compile(r"(?<![\w%°)\]\-.,'\"^?])-(?=[$£€]?\.?\d)")
# "1939 -1945", set or wrapped with the space on one side only
_LOOSE_RANGE_RE = re.compile(
    rf"(?<![\w.,$£€-])({AMOUNT})([ \t]-)(?=({AMOUNT})(?![\w.,]*\d|[ \t]-\d))")


@functools.lru_cache(maxsize=1)
def _unit_range_re() -> re.Pattern[str]:
    return re.compile(
        rf"(?<![\w.,-])({AMOUNT})({_DASH})"
        rf"(?=({AMOUNT})\s?(?:°|(?:{_unit_alternatives()})\b))")


def _range(m: re.Match[str]) -> str:
    """The first number and "to", unless the dash is punctuation.

    With space around it the dash is a range only between a smaller and a
    larger number that no label stands before.
    """
    first, dash, last = m.groups()[-3:]
    if dash != "-":
        low, high = (float(x.replace(",", "")) for x in (first, last))
        if low >= high or _LABEL_RE.search(
                m.string[max(0, m.start() - 12):m.start()]):
            return m.group(0)
    sign = m.group(1) if m.re is _MONEY_RANGE_RE else ""
    return f"{first} to {sign}"


# "3m people", "7.8bn"; "3m of rope" and "After 100 m people cheered" are lengths
_MILLIONS_RE = re.compile(
    rf"(?<![\w.,$£€¥-])({AMOUNT})(?:\s?(mn|bn)\b|(m)(?=\s(?:new |more |other "
    r"|young |extra |additional )?(?:people|homes|jobs|users|copies|votes|voters"
    r"|women|men|children|residents|viewers|readers|listeners|Americans|Britons"
    r"|Europeans|dead|tonnes|tons|euros|pounds|dollars|barrels|refugees|workers"
    r"|cars|customers|subscribers|visitors|tourists|patients|followers"
    r"|downloads|households|years|passengers|students)\b(?!')))")


def _ranges(text: str) -> str:
    text = _HEIGHT_RE.sub(
        lambda m: f"{_words(int(m.group(1)))} feet {_words(int(m.group(2)))}",
        text)

    def _feet_inches(m: re.Match[str]) -> str:
        feet, inches = int(m.group(1)), int(m.group(2))
        return (f"{_words(feet)} {'foot' if feet == 1 else 'feet'} "
                f"{_words(inches)} {'inch' if inches == 1 else 'inches'}")

    def _inch_mark(m: re.Match[str]) -> str:
        line = m.string[m.string.rfind("\n", 0, m.start()) + 1:m.start()]
        if line.count('"') % 2:
            return m.group(0)  # it closes a quotation
        many = "" if m.group("noun") or m.group(1) == "1" else "es"
        return f"{m.group(1)} inch{many}"

    text = _GLUED_HEIGHT_RE.sub(
        lambda m: f"{_words(int(m.group(1)))} foot {_words(int(m.group(2)))}",
        text)
    text = _FEET_INCHES_RE.sub(_feet_inches, text)
    text = _GLUED_INCHES_RE.sub(
        lambda m: f"{m.group(1)} inch"
                  + ("" if re.match(r"\s+[a-z]", m.string[m.end():m.end() + 3])
                     or m.group(1) == "1" else "es"), text)
    text = _INCH_MARK_RE.sub(_inch_mark, text)
    text = _TIMES_RE.sub(" times ", text)
    text = _MILLIONS_RE.sub(
        lambda m: f"{m.group(1)} "
                  f"{'billion' if m.group(2) == 'bn' else 'million'}", text)
    text = _FEET_RE.sub(lambda m: f"{_words(int(m.group(1)))} feet", text)
    for pattern in (_MONEY_RANGE_RE, _MONEY_AFTER_RANGE_RE, _PERCENT_RANGE_RE,
                    _unit_range_re(), _SPACED_RANGE_RE, _LOOSE_RANGE_RE):
        text = pattern.sub(_range, text)
    text = _DEGREE_ADJECTIVE_RE.sub(r"\1 degree", text)
    return _MINUS_RE.sub("minus ", text)


def _pass_t_typed_numbers(text: str) -> str:
    """Rewrite the typed numbers; see the module docstring."""
    if not re.search(rf"\d|{_GLYPH_CLASS}", text):
        return text
    text = _digit_groups(text)
    text = _times(text)
    text = _SHORT_BOOK_RE.sub(_short_book, text)
    text = _VERSE_RE.sub(r"\1, ", text)
    text = _decades(text)
    text = _fractions(text)
    return _ranges(text)
