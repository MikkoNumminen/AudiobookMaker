"""Pass O — date expressions for the English TTS normalizer.

Converts common date formats into spoken English:

    Jan 5, 1901        -> "January fifth nineteen oh one"
    5 January 1901     -> "the fifth of January nineteen oh one"
    January 5, 1901    -> "January fifth nineteen oh one"
    1/5/2020           -> "January fifth twenty twenty"    (US: month first)
    2020-01-05         -> "January fifth twenty twenty"    (ISO)
    Jan 5              -> "January fifth"

Must run BEFORE Pass F (years) so the year is consumed together with the
rest of the date rather than half-converted on its own.
"""

from __future__ import annotations

import functools
import re

# Note: the helpers live in `src.tts_normalizer_en`, which itself imports
# `_pass_o_dates` from this module at top-level. To avoid a circular
# import, we defer the helper import until the function actually runs.

__all__ = ["_pass_o_dates"]


# Month abbreviation / full name -> canonical full name + month number.
# The vocabulary lives in data/en_months.yaml.
@functools.lru_cache(maxsize=1)
def _load_months() -> dict[str, tuple[str, int]]:
    from src._yaml_data import load_yaml
    raw = load_yaml("en_months") or {}
    return {
        str(k).lower(): (str(v[0]), int(v[1]))
        for k, v in raw.items()
    }


@functools.lru_cache(maxsize=1)
def _month_num_to_name() -> dict[int, str]:
    # Inverse map built from the YAML; later entries overwrite earlier
    # ones so the canonical full name wins over abbreviated duplicates.
    out: dict[int, str] = {}
    for _, (name, num) in _load_months().items():
        out[num] = name
    return out


@functools.lru_cache(maxsize=1)
def _date_month_first_re() -> re.Pattern[str]:
    alt = "|".join(sorted(_load_months(), key=len, reverse=True))
    return re.compile(
        r"\b(" + alt + r")\.?\s+(\d{1,2})(?:st|nd|rd|th)?"
        r"(?:\s*,?\s*(\d{4}))?\b(?!,\d{3}\b|[.:]\d)",
        flags=re.IGNORECASE,
    )


@functools.lru_cache(maxsize=1)
def _day_range_res() -> tuple[re.Pattern[str], re.Pattern[str]]:
    alt = "|".join(sorted(_load_months(), key=len, reverse=True))
    days = r"(\d{1,2})(?:st|nd|rd|th)?\s?-\s?(\d{1,2})(?:st|nd|rd|th)?"
    return (
        re.compile(rf"(?<![\w.,/-]){days}\s+({alt})\b\.?(?:\s+(\d{{4}})\b)?",
                   flags=re.IGNORECASE),
        re.compile(rf"\b({alt})\.?\s+{days}\b(?!,\d{{3}}\b|-)"
                   r"(?:\s*,?\s*(\d{4})\b)?", flags=re.IGNORECASE),
    )


def _is_verb(month_word: str) -> bool:
    """"20 may have died", "march 15 miles": not a month in lowercase."""
    return month_word in {"may", "march", "mar"}


@functools.lru_cache(maxsize=1)
def _date_day_first_re() -> re.Pattern[str]:
    alt = "|".join(sorted(_load_months(), key=len, reverse=True))
    return re.compile(
        r"\b(\d{1,2})(?:st|nd|rd|th)?\s+(?:of\s+)?"
        r"(" + alt + r")\.?"
        r"(?:\s+(\d{4}))?\b",
        flags=re.IGNORECASE,
    )


# ISO "2020-01-05"
_DATE_ISO_RE = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")

# US-style "1/5/2020" or "01/05/2020" (month first). Year is required so
# we don't eat arbitrary "1/5" fractions.
_DATE_US_SLASH_RE = re.compile(r"\b(\d{1,2})/(\d{1,2})/(\d{4}|\d{2})\b(?!/)")


def _day_ordinal(day: int) -> str:
    from src.tts_normalizer_en import _cardinal_word, _ordinal_word
    if 1 <= day <= 31:
        return _ordinal_word(day)
    return _cardinal_word(day)


def _valid_day(day: int, month: int) -> bool:
    if not (1 <= month <= 12):
        return False
    max_day = (31, 29, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)[month - 1]
    return 1 <= day <= max_day


def _spoken_year(year: int) -> str:
    # num2words renders 1901 as "nineteen oh-one"; the hyphen between "oh"
    # and the digit reads weirdly, so flatten just that one to a space.
    # "forty-five" keeps its own.
    from src.tts_normalizer_en import _year_to_words
    return re.sub(r"\boh-", "oh ", _year_to_words(year))


def _spoken_date(month_name: str, day: int, year: int | None,
                 day_first: bool) -> str:
    day_w = _day_ordinal(day)
    if day_first:
        core = f"the {day_w} of {month_name}"
    else:
        core = f"{month_name} {day_w}"
    if year is not None:
        return f"{core} {_spoken_year(year)}"
    return core


def _pass_o_dates(text: str) -> str:
    """Expand date expressions into spoken English.

    Applied BEFORE Pass F so the year token gets consumed in context
    rather than half-expanded on its own.
    """

    # ISO yyyy-mm-dd first — it's the most unambiguous pattern.
    def repl_iso(m: re.Match[str]) -> str:
        year = int(m.group(1))
        month = int(m.group(2))
        day = int(m.group(3))
        if not _valid_day(day, month):
            return m.group(0)
        return _spoken_date(_month_num_to_name()[month], day, year,
                            day_first=False)

    text = _DATE_ISO_RE.sub(repl_iso, text)

    # US mm/dd/yyyy.
    def repl_us(m: re.Match[str]) -> str:
        month = int(m.group(1))
        day = int(m.group(2))
        year = int(m.group(3))
        if len(m.group(3)) == 2:
            year += 2000 if year < 40 else 1900
        if month > 12:  # "25/12/2020" can only be the day first
            month, day = day, month
        if not _valid_day(day, month):
            return m.group(0)
        return _spoken_date(_month_num_to_name()[month], day, year,
                            day_first=False)

    text = _DATE_US_SLASH_RE.sub(repl_us, text)

    # "3-5 March 2021" / "March 3-5, 2021".
    def spoken_range(first: str, last: str, month: str, year: str | None,
                     whole: str) -> str:
        entry = _load_months().get(month.lower())
        if entry is None or _is_verb(month) or not (
                _valid_day(int(first), entry[1])
                and _valid_day(int(last), entry[1])):
            return whole
        tail = f" {_spoken_year(int(year))}" if year else ""
        return (f"the {_day_ordinal(int(first))} to the "
                f"{_day_ordinal(int(last))} of {entry[0]}{tail}")

    day_range, month_range = _day_range_res()
    text = day_range.sub(lambda m: spoken_range(
        m.group(1), m.group(2), m.group(3), m.group(4), m.group(0)), text)
    text = month_range.sub(lambda m: spoken_range(
        m.group(2), m.group(3), m.group(1), m.group(4), m.group(0)), text)

    # "5 January 1901" / "5th of January".
    def repl_day_first(m: re.Match[str]) -> str:
        if _is_verb(m.group(2)):
            return m.group(0)
        day = int(m.group(1))
        month_token = m.group(2).lower()
        year_tok = m.group(3)
        entry = _load_months().get(month_token)
        if entry is None:
            return m.group(0)
        month_name, month_num = entry
        if not _valid_day(day, month_num):
            return m.group(0)
        year = int(year_tok) if year_tok else None
        spoken = _spoken_date(month_name, day, year, day_first=True)
        # "the 6 June landings" has its own "the".
        if m.string[max(0, m.start() - 4):m.start()].lower().endswith("the "):
            spoken = spoken.removeprefix("the ")
        return spoken

    text = _date_day_first_re().sub(repl_day_first, text)

    # "January 5, 1901" / "Jan 5".
    def repl_month_first(m: re.Match[str]) -> str:
        if _is_verb(m.group(1)):
            return m.group(0)
        month_token = m.group(1).lower()
        day = int(m.group(2))
        year_tok = m.group(3)
        entry = _load_months().get(month_token)
        if entry is None:
            return m.group(0)
        month_name, month_num = entry
        if not _valid_day(day, month_num):
            return m.group(0)
        year = int(year_tok) if year_tok else None
        return _spoken_date(month_name, day, year, day_first=False)

    text = _date_month_first_re().sub(repl_month_first, text)

    return text
