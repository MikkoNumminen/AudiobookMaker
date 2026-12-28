"""Finnish number forms: which case a number takes, and how to say it.

Finnish numbers agree with the noun they belong to: ``5 minuutin`` is
"viiden minuutin" and ``5. kerroksessa`` is "viidennessä kerroksessa". This
module reads the case off the noun and builds the spoken form. It holds the
ordinals, dates, fractions, telephone numbers and units; the order in which
they run is decided in :mod:`src.tts_normalizer_fi`.

Pure text in / text out. A form that cannot be decided is left as a plain
cardinal, which a listener understands.
"""

from __future__ import annotations

import functools
import re
from typing import Optional

# ---------------------------------------------------------------------------
# Number words
# ---------------------------------------------------------------------------


def number(n: int, case: str = "nominative") -> str:
    """``5, "genitive"`` -> ``viiden``."""
    from num2words import num2words
    try:
        return num2words(n, lang="fi", case=case)
    except (NotImplementedError, OverflowError, ValueError, TypeError):
        return str(n)


def ordinal(n: int, case: str = "nominative", plural: bool = False) -> str:
    """``5, "inessive"`` -> ``viidennessä``."""
    from num2words import num2words
    if n > 20 and n % 10 and n % 100 > 20:
        # Two words are easier for the engine than one of 40 letters.
        return (f"{ordinal(n - n % 10, case, plural)} "
                f"{ordinal(n % 10, case, plural)}")
    try:
        return num2words(n, lang="fi", to="ordinal", case=case, plural=plural)
    except (NotImplementedError, OverflowError, ValueError, TypeError):
        return number(n)


def digits(text: str) -> str:
    """``040`` -> ``nolla neljä nolla``."""
    return " ".join(number(int(ch)) for ch in text if ch.isdigit())


# ---------------------------------------------------------------------------
# The case of a noun, read off its ending
# ---------------------------------------------------------------------------

_LOCAL_ENDINGS: tuple[tuple[str, str], ...] = (
    ("ssa", "inessive"), ("ssä", "inessive"),
    ("lla", "adessive"), ("llä", "adessive"),
    ("lta", "ablative"), ("ltä", "ablative"),
    ("lle", "allative"),
)

# Words that end like a local case without being one, or that never belong
# to the number before them ("5 muualla", "hän sai 5 kanssani").
_NOT_LOCAL = frozenset("""
    kanssa jossa jolla josta jolta jolle joissa joilla joista joilta joille
    missä millä mistä miltä mille tässä tällä tästä tältä tälle siinä sillä
    siitä siltä sille näissä näillä niissä niillä niille siellä täällä tuolla
    sieltä täältä tuolta muualla muualta minulla sinulla hänellä meillä teillä
    heillä minulta sinulta häneltä meiltä teiltä heiltä minulle sinulle hänelle
    meille teille heille alla alta alle yllä yltä ylle päällä päältä päälle
    ohella keskellä nolla puolta askelta säveltä niveltä kyyneltä vielä
    kissa kassa massa villa ilta silta valta kulta malla halla
""".split())

# Words that do not inflect and may stand between the number and its noun.
_INVARIANT = frozenset({"eri"})

_GENITIVE_NOUNS = frozenset("""
    sekunnin minuutin tunnin päivän vuorokauden viikon kuukauden vuoden
    vuosikymmenen vuosisadan millimetrin senttimetrin sentin metrin kilometrin
    gramman kilon kilogramman tonnin litran desilitran millilitran euron markan
    dollarin punnan prosentin asteen hehtaarin neliömetrin neliön kuution
    tuhannen miljoonan miljardin hengen lapsen ihmisen miehen naisen pisteen
    maalin kappaleen sivun osan maan kerroksen huoneen jakson kierroksen erän
    kohdan luokan kunnan henkilön hevosvoiman watin kerran
""".split())
_ILLATIVE_NOUNS = frozenset("""
    sekuntiin minuuttiin tuntiin päivään vuorokauteen viikkoon kuukauteen
    vuoteen metriin kilometriin senttiin kiloon tonniin litraan euroon
    prosenttiin asteeseen miljoonaan miljardiin osaan maahan ryhmään luokkaan
    henkeen kertaan kaupunkiin kuntaan kohtaan kappaleeseen pisteeseen
""".split())
_TRANSLATIVE_NOUNS = frozenset("""
    sekunniksi minuutiksi tunniksi päiväksi viikoksi kuukaudeksi vuodeksi
    osaksi ryhmäksi luokaksi euroksi prosentiksi metriksi kiloksi litraksi
    miljoonaksi miljardiksi hengeksi kerraksi yöksi
""".split())
_ESSIVE_NOUNS = frozenset("""
    päivänä viikkona kuukautena vuotena yönä iltana aamuna kertana osana
    kappaleena ryhmänä
""".split())
# "-sta" is the partitive of "-nen" and "-s" words (5 ihmistä, 5 tapausta)
# far more often than the elative, so the elative needs a sure sign.
_ELATIVE_NOUNS = frozenset("""
    maasta vuodesta päivästä viikosta kuukaudesta tunnista minuutista
    sekunnista kunnasta kaupungista prosentista eurosta markasta kilosta
    metristä kilometristä osasta kohdasta sivusta luvusta ryhmästä luokasta
    henkilöstä talosta kirjasta miljoonasta miljardista hengestä lapsesta
    miehestä litrasta asteesta pisteestä kappaleesta
""".split())
_ELATIVE_RE = re.compile(r"(?:ks|is|ud|yd|aj|äj|ij)[eaä]st[aä]$")
_PARTITIVE_RE = re.compile(r"(?:aa|ää|oa|öä|ua|yä|ia|iä|ta|tä)$")


def cardinal_case(noun: str, listed_only: bool = False) -> Optional[str]:
    """The case a cardinal takes in front of ``noun``, or None if unknown.

    ``5 minuutin`` -> genitive, ``12 maassa`` -> inessive. In front of a
    partitive (``5 omenaa``) the number itself is nominative.

    Args:
        noun: The word right after the number, as written.
        listed_only: Trust only the listed nouns. For numbers that look like
            a year, which seldom belong to the next word.
    """
    if not noun or not noun[0].islower():
        return None
    for nouns, case in (
        (_GENITIVE_NOUNS, "genitive"), (_ILLATIVE_NOUNS, "illative"),
        (_TRANSLATIVE_NOUNS, "translative"), (_ESSIVE_NOUNS, "essive"),
        (_ELATIVE_NOUNS, "elative"),
    ):
        if noun in nouns:
            return case
    if listed_only or noun in _NOT_LOCAL:
        return None
    if _ELATIVE_RE.search(noun):
        return "elative"
    for ending, case in _LOCAL_ENDINGS:
        if noun.endswith(ending):
            return case
    if _PARTITIVE_RE.search(noun):
        return "nominative"
    return None


# Nominatives that end like a partitive or a local case.
_NOMINATIVE_RE = re.compile(
    r"(?:kerta|vuosisata|sota|kohta|kunta|ranta|hinta|pinta|kanta|ilta|silta|valta|kulta"
    r"|lista|kissa|kassa|massa|villa|asia|historia|oria|edia|emia|ainoa"
    r"|kuuta)$"
)
_NOUN_PARTITIVE_RE = re.compile(
    r"(?:usta|ystä|kerrosta|painosta|ihmistä|naista)$"
)
_GENITIVE_LONG_VOWEL_RE = re.compile(r"(?:maan|kuun|puun|suun|pään|työn|yön)$")
_ILLATIVE_RE = re.compile(
    r"(?:aan|ään|een|iin|oon|öön|uun|yyn|h[aeiouyäö]n)$"
)
_ESSIVE_RE = re.compile(
    r"(?:päivänä|vuonna|vuotena|kertana|iltana|yönä|aamuna|viikkona|taina"
    r"|kuukautena|sijana|isena|isenä)$"
)
_SUPERLATIVES = frozenset("""
    suurin pienin korkein matalin vanhin nuorin pisin lyhin yleisin tärkein
    nopein hitain paras parhain kallein halvin rikkain eniten
""".split())


def ordinal_case(noun: str) -> str:
    """The case an ordinal takes in front of ``noun`` (it always agrees)."""
    if noun in _SUPERLATIVES:
        return "translative"  # "2. suurin" is said "toiseksi suurin"
    if _NOMINATIVE_RE.search(noun):
        return "nominative"
    if _NOUN_PARTITIVE_RE.search(noun):
        return "partitive"
    for ending, case in _LOCAL_ENDINGS + (
        ("sta", "elative"), ("stä", "elative"), ("ksi", "translative"),
    ):
        if noun.endswith(ending):
            return case
    if _ESSIVE_RE.search(noun):
        return "essive"
    if _PARTITIVE_RE.search(noun):
        return "partitive"
    if noun.endswith("nen"):
        return "nominative"
    if noun.endswith("n"):
        if _GENITIVE_LONG_VOWEL_RE.search(noun):
            return "genitive"
        return "illative" if _ILLATIVE_RE.search(noun) else "genitive"
    return "nominative"


def _spoken_ordinal(n: int, noun: str) -> str:
    plural = noun.endswith("t") and noun not in {"kevät", "lyhyt", "olut"}
    return ordinal(n, ordinal_case(noun), plural=plural)


# ---------------------------------------------------------------------------
# Ordinals: "5. joulukuuta", "2. painos", "1.-6. luokat"
# ---------------------------------------------------------------------------

# A sentence never starts with a small letter, so a full stop between a
# number and one is the ordinal's.
_ORDINAL_RE = re.compile(
    r"(?<![\w.,:/-])"
    r"(?:(?P<first>[1-9]\d{0,2})\.\s*(?P<sep>-|–|ja|tai|sekä)\s*)?"
    r"(?P<last>[1-9]\d{0,2})\.[ \t\u00a0]+(?P<noun>[a-zäöå]{2,})"
)
_ORDINAL_COMPOUND_RE = re.compile(  # "3.-luokkalainen"
    r"(?<![\w.,:/-])([1-9]\d{0,2})\.-(?=[a-zäö])")
_NOT_AFTER_ORDINAL = frozenset("""
    ja tai sekä eli mutta vaan kun kuin koska että jos niin on oli ovat olivat
    hän se he ne minä sinä me te ei eivät joka jotka mikä myös sitten
""".split())


def expand_ordinals(text: str) -> str:
    """``5. kerroksessa`` -> ``viidennessä kerroksessa``."""

    def _sub(m: re.Match[str]) -> str:
        noun = m.group("noun")
        if noun in _NOT_AFTER_ORDINAL or _NUMBERING_BEFORE_RE.search(
                text[max(0, m.start() - 20):m.start()]):
            return m.group(0)
        last = int(m.group("last"))
        if m.group("first") is None:
            return f"{_spoken_ordinal(last, noun)} {noun}"
        first, sep = int(m.group("first")), m.group("sep")
        if sep in "-–":
            if last != first + 1:
                return (f"{ordinal(first, 'elative')} "
                        f"{ordinal(last, 'illative')} {noun}")
            sep = "ja"
        return (f"{_spoken_ordinal(first, noun)} {sep} "
                f"{_spoken_ordinal(last, noun)} {noun}")

    text = _ORDINAL_RE.sub(_sub, text)
    return _ORDINAL_COMPOUND_RE.sub(lambda m: ordinal(int(m.group(1))), text)


# ---------------------------------------------------------------------------
# Dates
# ---------------------------------------------------------------------------

MONTHS_PARTITIVE: tuple[str, ...] = (
    "tammikuuta", "helmikuuta", "maaliskuuta", "huhtikuuta", "toukokuuta",
    "kesäkuuta", "heinäkuuta", "elokuuta", "syyskuuta", "lokakuuta",
    "marraskuuta", "joulukuuta",
)

_DATE_RANGE_RE = re.compile(
    r"(?<![\w.,])(?P<d1>\d{1,2})\.(?:(?P<m1>\d{1,2})\.)?(?P<y1>\d{4})?"
    r"\s*[-–]\s*"
    r"(?P<d2>\d{1,2})\.(?P<m2>\d{1,2})\.(?P<y2>\d{4})?(?!\d)"
)
_DATE_RE = re.compile(
    r"(?<![\w.,])(?P<d>\d{1,2})\.(?P<m>\d{1,2})\.(?P<y>\d{4})?(?!\d)"
)
# "luku 2.1." and "kuva 3.5." are numbering, not dates.
_NUMBERING_BEFORE_RE = re.compile(
    r"(?:luku|luvussa|luvun|kohta|kohdassa|kohdan|kuva|kuvassa|taulukko"
    r"|taulukossa|versio|versiossa|liite|kappale|kappaleessa)\s*$",
    re.IGNORECASE,
)
# A numbered heading: "2.1 Tausta", "2.1. Tausta".
_HEADING_NUMBER_RE = re.compile(
    r"^(?P<num>\d{1,2}(?:\.\d{1,2})+)\.?(?=[ \t]+[A-ZÄÖÅ])", re.MULTILINE
)
_PLACE_AFTER_RE = re.compile(
    r"\s+[A-ZÄÖÅ]\w*(?:ssa|ssä|lla|llä|sta|stä|lta|ltä|lle|iin|oon|aan|ään)\b"
)


def _valid(day: str, month: Optional[str]) -> bool:
    return 1 <= int(day) <= 31 and (month is None or 1 <= int(month) <= 12)


def _sentence_stop(text: str, end: int) -> str:
    """The full stop to keep after a date that ends in one."""
    rest = text[end:end + 60]
    if not rest.strip() or re.match(r"[ \t]*\n", rest):
        return "."
    if re.match(r"\s+[A-ZÄÖÅ]", rest) and not _PLACE_AFTER_RE.match(rest):
        return "."
    return ""


def expand_dates(text: str) -> str:
    """Say dates: ``5.12.``, ``14.4.2026`` and ``1.6.–31.8.2024``.

    Impossible dates are left for the later passes.
    """
    text = _HEADING_NUMBER_RE.sub(
        lambda m: dotted_number(m.group("num")) + ".", text
    )

    def _year(year: Optional[str]) -> str:
        return f" {number(int(year))}" if year else ""

    def _range(m: re.Match[str]) -> str:
        d1, m1, d2, m2 = m.group("d1", "m1", "d2", "m2")
        if not (_valid(d1, m1) and _valid(d2, m2)):
            return m.group(0)
        if m.group("y1") and not m1:
            return m.group(0)
        start = ordinal(int(d1), "elative")
        if m1:
            start += f" {MONTHS_PARTITIVE[int(m1) - 1]}{_year(m.group('y1'))}"
        stop = "" if m.group("y2") else _sentence_stop(text, m.end())
        return (f"{start} {ordinal(int(d2), 'illative')} "
                f"{MONTHS_PARTITIVE[int(m2) - 1]}{_year(m.group('y2'))}{stop}")

    text = _DATE_RANGE_RE.sub(_range, text)

    def _date(m: re.Match[str]) -> str:
        day, month, year = m.group("d", "m", "y")
        if not _valid(day, month):
            return m.group(0)
        if not year and _NUMBERING_BEFORE_RE.search(
                text[max(0, m.start() - 20):m.start()]):
            return m.group(0)
        stop = "" if year else _sentence_stop(text, m.end())
        return (f"{ordinal(int(day))} "
                f"{MONTHS_PARTITIVE[int(month) - 1]}{_year(year)}{stop}")

    return _DATE_RE.sub(_date, text)


def dotted_number(token: str) -> str:
    """``3.20.0`` -> ``kolme piste kaksikymmentä piste nolla``."""
    return " piste ".join(number(int(part)) for part in token.split("."))


# ---------------------------------------------------------------------------
# Telephone numbers
# ---------------------------------------------------------------------------

_PHONE_RE = re.compile(
    r"(?<![\w+./,-])(?<!\d[ \u00a0])"
    r"(?:\+\d{1,3}(?:[ \u00a0-]?\(0\))?(?:[ \u00a0-]?\d{2,4}){2,5}"
    r"|0[1-9]\d{0,2}(?:[ \u00a0-]\d{2,4}){2,4}"
    r"|0[1-9]\d{0,2}[ \u00a0-]\d{5,8})"
    r"(?![\w/]|[.,-]\d)"
)


def expand_phone_numbers(text: str) -> str:
    """``040 123 4567`` -> digit by digit, with a pause between groups."""

    def _sub(m: re.Match[str]) -> str:
        groups = re.findall(r"\d+", m.group(0))
        spoken = ", ".join(digits(group) for group in groups)
        return f"plus {spoken}" if m.group(0).startswith("+") else spoken

    return _PHONE_RE.sub(_sub, text)


# ---------------------------------------------------------------------------
# Units
# ---------------------------------------------------------------------------


@functools.lru_cache(maxsize=1)
def _units() -> dict[str, tuple[str, str, str]]:
    """Symbol -> (partitive, nominative, genitive), longest symbols first."""
    from src._yaml_data import load_yaml
    rows = [[str(cell) for cell in row] for row in load_yaml("fi_units") or []]
    rows.sort(key=lambda row: -len(row[0]))
    return {row[0]: (row[1], row[2], row[3]) for row in rows}


@functools.lru_cache(maxsize=1)
def _unit_alternation() -> str:
    return "|".join(re.escape(symbol) for symbol in _units())


_BACK_VOWEL_RE = re.compile(r"[aou]")
_CASE_SUFFIX = {
    "inessive": "ssa", "elative": "sta", "adessive": "lla",
    "ablative": "lta", "allative": "lle", "translative": "ksi",
}


def _inflect(nominative: str, genitive: str, case: str) -> str:
    """``("prosentti", "prosentin", "inessive")`` -> ``prosentissa``."""
    if nominative == genitive:
        return nominative  # "tunnissa" in "kilometriä tunnissa"
    if case == "nominative":
        return nominative
    if case == "genitive":
        return genitive
    # Vowel harmony follows the last part of a compound: "neliömetrissä".
    back = bool(_BACK_VOWEL_RE.search(nominative)) and not (
        nominative.endswith(("metri", "hertsi")))
    weak = genitive[:-1]
    if case in _CASE_SUFFIX:
        suffix = _CASE_SUFFIX[case]
        return weak + (suffix if back else suffix.replace("a", "ä"))
    if genitive.endswith("den") and nominative.endswith("si"):
        strong = nominative[:-2] + "te"          # vuosi -> vuote-
    elif weak.endswith("ee"):
        strong = weak                            # aste -> astee-
    else:
        strong = nominative
    if case == "essive":
        return strong + ("na" if back else "nä")
    if strong.endswith("ee"):
        return strong + "seen"
    return strong + strong[-1] + "n"             # illative


def unit_form(symbol: str, case: Optional[str], one: bool = False) -> str:
    """The word for ``symbol``; partitive unless a case is asked for."""
    partitive, nominative, genitive = _units()[symbol]
    if case is None or case == "partitive":
        return nominative if one else partitive
    return " ".join(
        _inflect(nom, gen, case)
        for nom, gen in zip(nominative.split(), genitive.split())
    )


# The case ending a writer adds after a colon: "5 %:n", "20 %:lla".
CASE_OF_ENDING: dict[str, str] = {
    "n": "genitive",
    "a": "partitive", "ä": "partitive",
    "ta": "partitive", "tä": "partitive",
    "tta": "partitive", "ttä": "partitive",
    "ssa": "inessive", "ssä": "inessive",
    "sta": "elative", "stä": "elative",
    "lla": "adessive", "llä": "adessive",
    "lta": "ablative", "ltä": "ablative",
    "lle": "allative",
    "na": "essive", "nä": "essive",
    "ksi": "translative",
    # The illative varies with the stem (kahteen, viiteen, sataan). It only
    # needs to be recognised; num2words picks the stem.
    "an": "illative", "en": "illative", "in": "illative",
    "on": "illative", "un": "illative", "yn": "illative",
    "än": "illative", "ön": "illative",
    "aan": "illative", "ään": "illative", "een": "illative",
    "iin": "illative", "oon": "illative", "uun": "illative",
    "yyn": "illative", "öön": "illative",
    "hen": "illative", "hin": "illative", "seen": "illative",
}
# "3:s" is "kolmas", "5:nneksi" is "viidenneksi".
ORDINAL_CASE_OF_ENDING: dict[str, str] = {
    "s": "nominative", "nen": "nominative", "nnen": "genitive",
    "tta": "partitive", "ttä": "partitive",
    "nnessa": "inessive", "nnessä": "inessive",
    "nnesta": "elative", "nnestä": "elative",
    "nnella": "adessive", "nnellä": "adessive",
    "nnelta": "ablative", "nneltä": "ablative",
    "nnelle": "allative", "nneksi": "translative", "nnes": "nominative",
}

_NUMBER = r"\d+(?:[.,]\d+)?"
_GAP = r"[ \t\u00a0\u202f]*"


def _amount(token: str, case: str) -> str:
    """A number in ``case``; of a decimal only the last digit inflects."""
    whole, _, fraction = token.replace(".", ",").partition(",")
    if not fraction:
        return number(int(whole), case)
    parts = [number(int(ch)) for ch in fraction[:-1]]
    parts.append(number(int(fraction[-1]), case))
    return f"{number(int(whole))} pilkku {' '.join(parts)}"


@functools.lru_cache(maxsize=1)
def _unit_re() -> re.Pattern[str]:
    # "s" is a page after a year and a second elsewhere, so it must not be
    # followed by a full stop and a number ("1999 s. 45").
    return re.compile(
        rf"(?<![\d.,/])(?:(?P<from>{_NUMBER}){_GAP}[-–]{_GAP})?"
        rf"(?P<num>{_NUMBER}){_GAP}(?P<unit>{_unit_alternation()})"
        rf"(?:/(?P<per>{_unit_alternation()}))?"
        r"(?!(?<=s)\.\s*\d)(?::(?P<ending>[a-zäö]{1,4}))?(?![\w²³])"
    )


_PER_TIME = frozenset({"s", "min", "h", "vrk", "vk", "kk", "v"})


def _per(symbol: Optional[str]) -> str:
    """The second half of ``8 €/h`` or ``5 g/l``."""
    if symbol is None:
        return ""
    if symbol in _PER_TIME:
        return " " + unit_form(symbol, "inessive")
    return f" per {unit_form(symbol, 'nominative')}"


# Units written as abbreviations take a full stop that is not a sentence end.
_ABBREVIATED_UNIT_RE = re.compile(
    r"(\d[ \t\u00a0]*(?:v|kk|vk|vrk|kpl|tl|rkl|min))\."
    r"(?=\s+[a-zäöå\d]|[,;)])"
)
_HOURS_RE = re.compile(r"(\d+)[ \u00a0]*t(?=[ \u00a0]+\d{1,2}[ \u00a0]*min\b)")
_APARTMENT_RE = re.compile(r"(\d)[ ]?h[ ]?\+[ ]?(kk|kt|k)\b")
_APARTMENT_WORDS = {"k": "keittiö", "kk": "keittokomero", "kt": "keittotila"}
_PERCENT_POINT_RE = re.compile(r"%-(?=yksikö|yksikk)")
_CURRENCIES = {
    "€": ("euroa", "euron"), "$": ("dollaria", "dollarin"),
    "£": ("puntaa", "punnan"),
}
_MAGNITUDES = {
    "K": "tuhatta", "k": "tuhatta", "M": "miljoonaa", "B": "miljardia",
    "T": "biljoonaa",
}
_SCALE = r"tuhatta|tuhannen|miljoonaa|miljoonan|miljardia|miljardin|milj\.|mrd\."
_CURRENCY_BEFORE_RE = re.compile(
    rf"([€$£]){_GAP}((?:\d{{1,3}}(?:[ \u00a0]\d{{3}})+|{_NUMBER}))"
    rf"(?:([KkMBT])\b|{_GAP}({_SCALE}))?"
)
_CURRENCY_AFTER_SCALE_RE = re.compile(rf"\b({_SCALE}){_GAP}([€$£])")


def expand_units(text: str) -> str:
    """Say units and currencies, inflected when an ending is written.

    ``5 %`` -> ``5 prosenttia`` (the number is said by the number pass),
    ``5 %:n`` -> ``viiden prosentin``, ``1 dl`` -> ``1 desilitra``.
    """
    text = _APARTMENT_RE.sub(
        lambda m: f"{m.group(1)} huonetta ja {_APARTMENT_WORDS[m.group(2)]}",
        text,
    )
    text = _PERCENT_POINT_RE.sub("prosentti", text)
    text = re.sub(r"(?<=\d)[ \u00a0]*(?=prosenttiyksi)", " ", text)

    def _currency_first(m: re.Match[str]) -> str:
        symbol, amount, letter, scale = m.groups()
        word = _CURRENCIES[symbol][0]
        if letter:
            return f"{amount} {_MAGNITUDES[letter]} {word}"
        return f"{amount} {scale} {word}" if scale else f"{amount} {word}"

    text = _CURRENCY_BEFORE_RE.sub(_currency_first, text)
    text = _CURRENCY_AFTER_SCALE_RE.sub(
        lambda m: f"{m.group(1)} "
                  f"{_CURRENCIES[m.group(2)][m.group(1).endswith('n')]}",
        text,
    )
    text = _HOURS_RE.sub(r"\1 h", text)
    text = _ABBREVIATED_UNIT_RE.sub(r"\1", text)

    def _unit(m: re.Match[str]) -> str:
        num, symbol, ending = m.group("num", "unit", "ending")
        start, per = m.group("from", "per")
        case = CASE_OF_ENDING.get(ending) if ending else None
        if ending and case is None:
            return m.group(0)
        if case is None:
            head = m.group(0)[:m.start("unit") - m.start()].rstrip()
            one = num == "1" and start is None
            return f"{head} {unit_form(symbol, None, one)}{_per(per)}"
        spoken = f"{_amount(num, case)} {unit_form(symbol, case)}{_per(per)}"
        return f"{_amount(start, case)} {spoken}" if start else spoken

    text = _unit_re().sub(_unit, text)
    for symbol, (partitive, _genitive) in _CURRENCIES.items():
        text = text.replace(symbol, f" {partitive} ")
    return text


# ---------------------------------------------------------------------------
# Fractions
# ---------------------------------------------------------------------------

_FRACTION_GLYPHS = {
    "½": (1, 2), "⅓": (1, 3), "⅔": (2, 3), "¼": (1, 4), "¾": (3, 4),
    "⅕": (1, 5), "⅖": (2, 5), "⅗": (3, 5), "⅘": (4, 5), "⅙": (1, 6),
    "⅛": (1, 8), "⅜": (3, 8), "⅝": (5, 8), "⅞": (7, 8),
}
# Anything else with a slash is as likely a score or a file number.
_DENOMINATORS = frozenset({2, 3, 4, 5, 6, 8, 10, 16, 20, 100})
_GLYPH_RE = re.compile(
    rf"(?:(\d+){_GAP})?([{''.join(_FRACTION_GLYPHS)}])"
)
_SLASH_RE = re.compile(
    r"(?<![\w/.,])(?:(\d{1,3})[ \u00a0])?(\d{1,2})/(\d{1,3})"
    r"(?::([a-zäö]{1,4}))?(?![\w/]|[.,]\d)"
)


def _fraction(top: int, bottom: int, ending: Optional[str] = None) -> str:
    part = ordinal(bottom) + "osa"
    if ending in CASE_OF_ENDING:
        case = CASE_OF_ENDING[ending]
        part = _inflect(part, part + "n", case) if case != "partitive" else part + "a"
        return part if top == 1 else f"{number(top, case)} {part}"
    if (top, bottom) == (1, 2):
        return "puoli"
    return part if top == 1 else f"{number(top)} {part}a"


def expand_fractions(text: str) -> str:
    """``1/2 dl`` -> ``puoli desilitraa``, ``1½`` -> ``1 ja puoli``."""

    def _join(whole: Optional[str], top: int, bottom: int,
              ending: Optional[str] = None) -> str:
        spoken = _fraction(top, bottom, ending)
        return f" {whole} ja {spoken} " if whole else f" {spoken} "

    def _slash(m: re.Match[str]) -> str:
        top, bottom = int(m.group(2)), int(m.group(3))
        if not 0 < top < bottom or bottom not in _DENOMINATORS:
            return m.group(0)
        return _join(m.group(1), top, bottom, m.group(4))

    if "/" in text:
        text = _SLASH_RE.sub(_slash, text)
    if any(glyph in text for glyph in _FRACTION_GLYPHS):
        text = _GLYPH_RE.sub(
            lambda m: _join(m.group(1), *_FRACTION_GLYPHS[m.group(2)]), text
        )
    return _unit_after_fraction_re().sub(
        lambda m: f"{m.group(1)} {unit_form(m.group(2), None)}", text
    )


@functools.lru_cache(maxsize=1)
def _unit_after_fraction_re() -> re.Pattern[str]:
    return re.compile(
        rf"\b(puoli|\w+osaa?)[ ]+({_unit_alternation()})(?![\w:])"
    )
