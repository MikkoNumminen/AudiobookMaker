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

import datetime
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

# In front of these a number agrees in the local cases ("viidessä
# minuutissa"). Any other noun may have nothing to do with the number before
# it: "Meitä oli 5 autossa." is five people in a car.
_MEASURES = """
    metri metrin, kilometri kilometrin, sentti sentin,
    senttimetri senttimetrin, millimetri millimetrin, gramma gramman,
    kilo kilon, kilogramma kilogramman, tonni tonnin, litra litran,
    desilitra desilitran, prosentti prosentin, aste asteen, euro euron,
    markka markan, dollari dollarin, punta punnan, kruunu kruunun,
    rupla ruplan, piste pisteen, miljoona miljoonan, miljardi miljardin,
    henki hengen
"""
_TIMES = """
    sekunti sekunnin, minuutti minuutin, tunti tunnin, päivä päivän,
    vuorokausi vuorokauden, viikko viikon, kuukausi kuukauden, vuosi vuoden,
    vuosikymmen vuosikymmenen, vuosisata vuosisadan
"""
_PLACES_AND_PARTS = """
    maa maan, kaupunki kaupungin, kunta kunnan, kylä kylän,
    maakunta maakunnan, lääni läänin, kieli kielen, osa osan, erä erän,
    yritys yrityksen, kohta kohdan, kappale kappaleen, luokka luokan,
    ryhmä ryhmän, vaihe vaiheen, tapaus tapauksen, jakso jakson,
    kerta kerran, sarja sarjan
"""
# "syntyi 45 000 vuodessa" is a rate and "500 kaupungissa" people in a town,
# so these nouns go with small numbers only.
_LARGEST_TIME, _LARGEST_PLACE = 120, 300

_GENITIVE_NOUNS = frozenset("""
    sekunnin minuutin tunnin päivän vuorokauden viikon kuukauden vuoden
    vuosikymmenen vuosisadan millimetrin senttimetrin sentin metrin kilometrin
    gramman kilon kilogramman tonnin litran desilitran millilitran euron markan
    dollarin punnan prosentin asteen hehtaarin neliömetrin neliön kuution
    tuhannen miljoonan miljardin hengen lapsen ihmisen miehen naisen pisteen
    maalin kappaleen sivun osan maan kerroksen huoneen jakson kierroksen erän
    kohdan luokan kunnan henkilön hevosvoiman watin kerran tähden joukkueen
    oppilaan pelaajan osanottajan asukkaan kruunun ruplan yrityksen kaupungin
    kielen vaiheen kilowatin megawatin kilowattitunnin
""".split())
# The nouns that a number between 1000 and 2100 may belong to. After most
# others it is a year: "Syksyllä 2015 maahan saapui".
_YEAR_SIZED_NOUNS = frozenset("""
    metrin kilometrin euron markan dollarin punnan kruunun ruplan hengen
    litran kilon kilogramman gramman tonnin hehtaarin neliömetrin neliön
    vuoden sivun hevosvoiman watin kilowatin megawatin metriin kilometriin
    euroon markkaan dollariin metristä eurosta markasta kilosta hengestä
    euroksi metriksi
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


def _case_forms(table: str, cases: tuple[str, ...]) -> dict[str, str]:
    forms: dict[str, str] = {}
    for pair in table.split(","):
        nominative, genitive = pair.split()
        for case in cases:
            forms[_inflect(nominative, genitive, case)] = case
    return forms


@functools.lru_cache(maxsize=1)
def _counted_forms() -> tuple[dict[str, str], dict[str, str], dict[str, str]]:
    """The local case forms of measures, of times and of places."""
    cases = ("inessive", "adessive", "ablative", "allative")
    return (_case_forms(_MEASURES, cases), _case_forms(_TIMES, cases),
            _case_forms(_PLACES_AND_PARTS, cases))


def cardinal_case(noun: str, n: int, year: bool = False) -> Optional[str]:
    """The case a cardinal takes in front of ``noun``, or None if unknown.

    ``5 minuutin`` -> genitive, ``12 maassa`` -> inessive. In front of a
    partitive (``5 omenaa``) the number itself is nominative.

    Args:
        noun: The word right after the number, as written.
        n: The number.
        year: Trust only measures. For numbers that look like a year, which
            seldom belong to the next word.
    """
    if not noun or not noun[0].islower():
        return None
    measures, times, places = _counted_forms()
    if year and noun not in _YEAR_SIZED_NOUNS:
        return measures.get(noun)
    for nouns, case in (
        (_GENITIVE_NOUNS, "genitive"), (_ILLATIVE_NOUNS, "illative"),
        (_TRANSLATIVE_NOUNS, "translative"), (_ESSIVE_NOUNS, "essive"),
        (_ELATIVE_NOUNS, "elative"),
    ):
        if noun in nouns:
            return case
    if _ELATIVE_RE.search(noun):
        return "elative"
    if noun in measures:
        return measures[noun]
    if noun in times and n <= _LARGEST_TIME:
        return times[noun]
    if noun in places and n <= _LARGEST_PLACE:
        return places[noun]
    if _PARTITIVE_RE.search(noun) and not noun.endswith(("lta", "ltä")):
        return "nominative"
    return None


# A number after one of these is the thing's name and does not count the next
# word: "Huone 12 hotellissa", "Huoneen 12 ovella".
_LABEL_NOUN_RE = re.compile(
    r"(?:bussi|linja|raitiovaunu|juna|kuva|numero|laituri|portti|kanava"
    r"|arvosana|tehtävä|asunto|tie|valtatie|kantatie|paikka|asema|vuoro|lento"
    r"|ryhmä)n?|(?:huone|liittee|kappalee|portaa|osasto|kuvio|versio)n?"
    r"|taulukko|taulukon|liite|kappale|sivun|luvun|kohdan|luokan|portin|paikan"
    r"|numeron|bussin|junan|linjan|porras", re.IGNORECASE)


def is_label(word: str) -> bool:
    """True for a noun whose number is a name (``huone 12``)."""
    return bool(_LABEL_NOUN_RE.fullmatch(word))


# Nominatives that end like a partitive or a local case. The second group
# only as whole words: "luokassa" ends in "kassa" and "kuvalta" in "valta".
_NOMINATIVE_RE = re.compile(
    r"(?:kerta|vuosisata|sota|kohta|kunta|ranta|hinta|pinta|kanta|suunta"
    r"|lista|kuuta)$"
    r"|^(?:kissa|kassa|massa|villa|(?:koulu|laulu|juhla|joulu|vapaa)?ilta"
    r"|silta|(?:suur|mahti|yli)?valta|kulta|malta|jäsen|avain|puhelin|soitin"
    r"|eläin|(?:vuosi)?kymmen|morsian|lyhty|pöytä|äiti)$"
)
# "sinfonia", "historia"; but "3. korttia" is a partitive.
_IA_NOMINATIVE_RE = re.compile(r"(?<!tt)(?<!kk)(?<!pp)(?<!ss)i[aä]$")
# "-usta" is the partitive of "kokous" and the elative of "ottelu".
_NOUN_PARTITIVE_RE = re.compile(
    r"(?:ous|aus|tus|mus|mys|nus|vuus|yys|tys|dys|kerros|kierros|painos|teos"
    r"|laitos|tulos|muutos|ihmis|nais|jäsen)t[aä]$|(?:^las|mies)t[aä]$"
)
_GENITIVE_LONG_VOWEL_RE = re.compile(
    r"^(?:maan|puun|suun|pään|tien)$|(?:jäsen|isän|koti|naapuri|saari)maan$"
    r"|(?<!k)(?<!lu)kuun$|(?:työn|yön|miehen)$"
    # Nouns in -e and -as: "kappaleen", "oppilaan". Others are illatives.
    r"|(?:kappal|huon|alu|ast|vaih|joukku|laitt|liitt|kokk|kok|laus|virkk"
    r"|taite|näytt|kon|perh|kirj|lähte|ohj|suht|tavoitt|koht|osoitt|hankk"
    r"|tilant|liikk|kansant|miehistö|palvelupist|pist|kiert|tunt|esit|luont"
    r"|osakk)een$"
    r"|(?:ehdokk|asiakk|oppil|hamp|kuningk|kunink|asukk|osakk|vier|sair)aan$"
)
_ILLATIVE_RE = re.compile(
    r"(?:aan|ään|een|iin|oon|öön|uun|yyn|h[aeiouyäö]n)$"
)
_ESSIVE_RE = re.compile(
    r"(?:päivänä|vuonna|vuotena|kertana|iltana|yönä|aamuna|viikkona|taina"
    r"|kuukautena|sijana|osana|(?<!om)ena|enä|jana|jänä|ttin[aä]|aana)$"
)
# "Toukokuun 5. pidettiin", "Kilpailun 1. saa": a verb, which has no case. In
# "2. maailmansotaan" and "5. minuuttiin" the same endings belong to a noun.
_VERB_RE = re.compile(
    r"(?!\w*(?:sotaan|hautaan|lauttaan|minuuttiin|instituuttiin|settiin"
    r"|kabinettiin|[kv]intettiin|kvartettiin|duettiin|sonettiin|balettiin"
    r"|konsulaattiin|pakettiin|bittiin|planeettaan)$)"
    r"(?:\w+(?:[eiou]t(?:aan|ään)|d(?:aan|ään)|[aeiouyäö]ttiin)"
    r"|saa|sai|alkaa|alkoi|voittaa|voitti|ottaa|otti|päättyy|päättyi|tapahtuu"
    r"|tapahtui|järjestetään|syntyi|kuoli|jää|jäi|pääsee|pääsi)")
# The day of a month before these: "toukokuun 31. mennessä".
_CASE_BEFORE_POSTPOSITION = {
    "mennessä": "illative", "asti": "illative", "saakka": "illative",
    "jälkeen": "genitive", "alkaen": "elative", "lähtien": "elative",
}
_MONTH_BEFORE_RE = re.compile(
    r"\b(?:tammi|helmi|maalis|huhti|touko|kesä|heinä|elo|syys|loka|marras"
    r"|joulu)kuun\s+$", re.IGNORECASE)
_MONTH_DAY_RE = re.compile(  # "tammikuun 1 päivänä 2025"
    r"(\b\w+kuun[ \u00a0]+)([1-9]|[12]\d|3[01])[ \u00a0]+"
    r"(?=(päivä(?:nä|stä|än|n|ltä))\b)")
_SUPERLATIVES = frozenset("""
    suurin pienin korkein matalin vanhin nuorin pisin lyhin yleisin tärkein
    nopein hitain paras parhain kallein halvin rikkain eniten
""".split())
_LOCAL_AND_ELATIVE = _LOCAL_ENDINGS + (
    ("sta", "elative"), ("stä", "elative"), ("ksi", "translative"),
)
# "ottelussaan", "vuorollaan", "kaudelleen", "kierroksestaan"
_POSSESSED_LOCAL_RE = re.compile(
    r"(ssa|ssä|lla|llä|sta|stä|lta|ltä)(?:an|än|ni|si|mme|nne|nsa|nsä)$"
    r"|(lle)(?:en|ni|si|mme|nne|nsa|nsä)$")
_ILLATIVE_IN_SSAAN = frozenset({"kassaan", "massaan", "villaan", "iltaan",
                                "siltaan", "valtaan", "kultaan"})


def ordinal_case(noun: str) -> str:
    """The case an ordinal takes in front of ``noun`` (it always agrees)."""
    if noun in _SUPERLATIVES:
        return "translative"  # "2. suurin" is said "toiseksi suurin"
    if noun not in _ILLATIVE_NOUNS and _VERB_RE.fullmatch(noun):
        return "nominative"
    if _NOMINATIVE_RE.search(noun):
        return "nominative"
    if _NOUN_PARTITIVE_RE.search(noun):
        return "partitive"
    if noun in _ILLATIVE_IN_SSAAN:
        return "illative"
    owned = _POSSESSED_LOCAL_RE.search(noun)
    ending = (owned.group(1) or owned.group(2)) if owned else noun
    for local, case in _LOCAL_AND_ELATIVE:
        if ending.endswith(local):
            return case
    if _ESSIVE_RE.search(noun):
        return "essive"
    if _IA_NOMINATIVE_RE.search(noun):
        return "nominative"
    if _PARTITIVE_RE.search(noun):
        return "partitive"
    if noun.endswith("nen"):
        return "nominative"
    if noun.endswith("n"):
        if _GENITIVE_LONG_VOWEL_RE.search(noun):
            return "genitive"
        return "illative" if _ILLATIVE_RE.search(noun) else "genitive"
    return "nominative"


_NOT_PLURAL = frozenset({"kevät", "lyhyt", "olut"})


# ---------------------------------------------------------------------------
# Ordinals: "5. joulukuuta", "2. painos", "1.-6. luokat"
# ---------------------------------------------------------------------------

# A sentence never starts with a small letter, so a full stop between a
# number and one is the ordinal's. Any number of ordinals may share the noun:
# "1., 2. ja 3. luokan". Lists have an upper limit, here and below: without
# one a long run of numbers is searched again from each of its members.
_AND = r"(?:,|-|–|ja|tai|sekä|että|eikä)"
_ORDINAL_RE = re.compile(
    r"(?<![\w.,:/-])"
    rf"(?P<list>(?:[1-9]\d{{0,2}}\.\s*{_AND}\s*){{0,20}})"
    r"(?P<last>[1-9]\d{0,2})\.[ \t\u00a0]+(?P<noun>[a-zäöå]{2,})"
)
_ORDINAL_ITEM_RE = re.compile(rf"(\d+)\.(\s*)({_AND})(\s*)")
_ORDINAL_COMPOUND_RE = re.compile(  # "3.-luokkalainen"
    r"(?<![\w.,:/-])([1-9]\d{0,2})\.-(?=[a-zäö])")
_ORDINAL_IN_COMPOUND = {1: "ensimmäis", 2: "tois"}
# A chapter heading: "1. LUKU", "5. Luku".
_ORDINAL_HEADING_RE = re.compile(
    r"^([1-9]\d{0,2})\.[ \t]+(?=(?:luku|osa|näytös|kappale|kirja|kohtaus)(?![\w-]))",
    re.IGNORECASE | re.MULTILINE)
_NOT_AFTER_ORDINAL = frozenset("""
    ja tai sekä eli mutta vaan kun kuin koska että jos niin on oli ovat olivat
    hän se he ne minä sinä me te ei eivät joka jotka mikä myös sitten
""".split())
# Laws write these ordinals without the full stop: "1 päivänä tammikuuta",
# "6 artiklan 1 kohdan". A point, a chapter and a moment also need a law
# nearby, since "virhe löytyi 3 kohdassa" is a count.
_LEGAL_DAY_RE = re.compile(
    r"(?<![\w.,:/-])([1-9]|[12]\d|3[01])[ \u00a0]+"
    r"(?=(päivä(?:nä|stä|än|n|ltä))\s+\w+kuuta\b)")
_LEGAL_PART_RE = re.compile(
    r"(?<![\w.,:/-])(?:([1-9]\d?)[ \u00a0]+(ja|tai)[ \u00a0]+)?([1-9]\d?)[ \u00a0]+"
    r"(?=(kohdan|kohdassa|kohdasta|kohtaan|kohta|momentin|momentissa"
    r"|momentista|momenttiin|momentti|luvun|luvussa|luvusta|lukuun)\b)")
_LAW_NEARBY_RE = re.compile(
    r"artikla|pykälä|§|\b\w*(?:lain|laissa|laki|asetuksen|asetuksessa"
    r"|direktiivin|direktiivissä|sopimuksen|kaaren)\b", re.IGNORECASE)
_NAMED_BEFORE_RE = re.compile(
    r"(?:pykälät?|artikla|luku|momentti|kohta)\s+$", re.IGNORECASE)

# "1. avaa kansi": the number of a list item, not an ordinal.
_LIST_ITEM_RE = re.compile(
    r"(?<![\w.,:/-])([1-9]\d?)\.[ \t\u00a0]+([a-zäöå]{2,})")
# Nouns that ordinals do stand in front of, one after another.
_ORDINAL_NOUN_RE = re.compile(
    r"(?:sija|luok[ak]|lu[kv]u|kerro[ks]|kierro[ks]|paino[ks]|päivä|osa(?!l)"
    r"|näytö[ks]|kappal|erä|jakso|vuosi|vuote|vuode|viik|kerta|kerra"
    r"|\w*kuu(?:ta|n|ssa)$)")
_LONGEST_ITEM = 300


def _list_items(text: str) -> set[int]:
    """Where the numbers of list items stand that start with a small letter.

    "1. avaa kansi / 2. paina nappia" looks like two ordinals. It is a list
    when the numbers follow each other, each has a text of its own, and they
    start their lines or run from 1 (three or more, or two after a colon).
    """
    found = [
        m for m in _LIST_ITEM_RE.finditer(text)
        if m.group(2) not in _NOT_AFTER_ORDINAL
        and not _ORDINAL_NOUN_RE.match(m.group(2))
    ]
    items: set[int] = set()
    run: list[re.Match[str]] = []

    def _close() -> None:
        if len(run) < 2:
            return
        before = text[:run[0].start()].rstrip(" \t")
        starts = [not text[:m.start()].rstrip(" \t")
                  or text[:m.start()].rstrip(" \t")[-1] == "\n" for m in run]
        if all(starts) or (int(run[0].group(1)) == 1 and (
                len(run) > 2 or before.endswith(":"))):
            items.update(m.start() for m in run)

    for m in found:
        previous = run[-1] if run else None
        if previous is not None and (
                int(m.group(1)) != int(previous.group(1)) + 1
                or m.group(2) == previous.group(2)
                or m.start() - previous.end() > _LONGEST_ITEM
                or re.search(rf"(?:^|\s|\b){_AND}\s*$",
                             text[previous.end():m.start()])
                and not text[previous.end():m.start()].rstrip().endswith(",")):
            _close()
            run = []
        run.append(m)
    _close()
    return items


# "1900-luvun 3. vuosikymmenellä", "Taulukon 2. sarake": a part of it is
# counted, the number is not its name.
_OWNER_BEFORE_RE = re.compile(
    r"(?:-luvun|\b(?:taulukon|luvun|kuvan|liitteen|kappaleen))\s+$",
    re.IGNORECASE)


def expand_ordinals(text: str) -> str:
    """``5. kerroksessa`` -> ``viidennessä kerroksessa``."""
    text = _LEGAL_DAY_RE.sub(
        lambda m: f"{ordinal(int(m.group(1)), ordinal_case(m.group(2)))} ", text)
    text = _MONTH_DAY_RE.sub(
        lambda m: f"{m.group(1)}"
                  f"{ordinal(int(m.group(2)), ordinal_case(m.group(3)))} ", text)

    def _part(m: re.Match[str]) -> str:
        around = text[max(0, m.start() - 60):m.end() + 30]
        if not _LAW_NEARBY_RE.search(around):
            return m.group(0)
        first, joint, last, noun = m.groups()
        case = ordinal_case(noun)
        spoken = f"{ordinal(int(last), case)} "
        if _NAMED_BEFORE_RE.search(text[max(0, m.start() - 20):m.start()]):
            # "pykälä 32 momentti 1", as the legal pass writes it
            return f"{first} {joint} {spoken}" if first else m.group(0)
        if first:
            spoken = f"{ordinal(int(first), case)} {joint} {spoken}"
        return spoken

    text = _LEGAL_PART_RE.sub(_part, text)
    text = _ORDINAL_HEADING_RE.sub(
        lambda m: f"{ordinal(int(m.group(1)))} ", text)
    items = _list_items(text)

    def _sub(m: re.Match[str]) -> str:
        noun = m.group("noun")
        before = text[max(0, m.start() - 24):m.start()]
        if (noun in _NOT_AFTER_ORDINAL or m.start("last") in items
                or not _OWNER_BEFORE_RE.search(before)
                and numbering_before(text, m.start())):
            return m.group(0)
        case = ordinal_case(noun)
        if _MONTH_BEFORE_RE.search(before):
            if noun in _CASE_BEFORE_POSTPOSITION:
                case = _CASE_BEFORE_POSTPOSITION[noun]
            elif noun not in _ILLATIVE_NOUNS and _VERB_RE.fullmatch(noun):
                case = "essive"
        spoken = _ordinal_list(
            m.group("list"), int(m.group("last")), case,
            plural=noun.endswith("t") and noun not in _NOT_PLURAL)
        return f"{spoken} {noun}"

    text = _ORDINAL_RE.sub(_sub, text)
    return _ORDINAL_COMPOUND_RE.sub(
        lambda m: _ORDINAL_IN_COMPOUND.get(
            int(m.group(1)), ordinal(int(m.group(1)))), text)


def _ordinal_list(before: str, last: int, case: str,
                  plural: bool = False) -> str:
    """Say ``1., 2. ja `` + 3 in one case; a range is "from ... to"."""
    items = [(int(n), joint) for n, _, joint, _ in
             _ORDINAL_ITEM_RE.findall(before)]
    numbers = [n for n, _ in items] + [last]
    spoken: list[str] = []
    ends_range = False
    for i, n in enumerate(numbers):
        joint = items[i][1] if i < len(items) else ""
        opens_range = joint in {"-", "–"} and numbers[i + 1] != n + 1
        if opens_range:
            spoken.append(ordinal(n, "elative") + " ")
        elif ends_range:
            spoken.append(ordinal(n, "illative"))
        else:
            spoken.append(ordinal(n, case, plural=plural))
        ends_range = opens_range
        if joint and not opens_range:
            spoken.append(", " if joint == ","
                          else f" {'ja' if joint in '-–' else joint} ")
    return "".join(spoken)


# ---------------------------------------------------------------------------
# Dates
# ---------------------------------------------------------------------------

MONTHS_PARTITIVE: tuple[str, ...] = (
    "tammikuuta", "helmikuuta", "maaliskuuta", "huhtikuuta", "toukokuuta",
    "kesäkuuta", "heinäkuuta", "elokuuta", "syyskuuta", "lokakuuta",
    "marraskuuta", "joulukuuta",
)

_DATE_RANGE_RE = re.compile(
    # The stop after the first month is often left out: "5.12–7.12.2024".
    r"(?<![\w.,])(?P<d1>\d{1,2})\.(?:(?P<m1>\d{1,2})(?:\.(?P<y1>\d{4})?)?)?"
    r"\s*[-–]\s*"
    r"(?P<d2>\d{1,2})\.(?P<m2>\d{1,2})\.(?P<y2>\d{4})?(?!\d)"
)
_DATE_RE = re.compile(
    r"(?<![\w,])(?<!\d\.)(?P<d>\d{1,2})\.(?P<m>\d{1,2})\.(?P<y>\d{4})?(?!\d)"
)
# A noun in the partitive counts: "5.3. 1500 miestä". A participle does not:
# "5.3. 1940 solmittua rauhaa".
_LISTED_NEXT = (
    r"\s+(?:euroa|markkaa|ihmistä|henkeä|metriä|kappaletta|asukasta"
    r"|miestä|naista|lasta|sotilasta)\b")
_COUNTED_NEXT = (
    # No nouns that are counted: "eduskunta", "alkaa", "mutta"
    r"(?!\s+(?:\w*kunta|\w*taa|\w*tää|\w*kaa|mutta|jotta|kohta|monta)\b)"
    rf"(?:-luvu|{_LISTED_NEXT}"
    r"|\s+(?!\w*(?:ttua|ttyä|nutta|nyttä|vaa|vää|tua|tyä)\b)"
    r"[a-zäö]{3,}(?:lla|llä|ssa|ssä|sta|stä)(?!\w)(?<![a-zäö])"
    r"|\s+(?!\w*(?:ttua|ttyä|nutta|nyttä|vaa|vää|tua|tyä|lla|llä|ssa|ssä|sta"
    r"|stä|lta|ltä|osana|päivänä|vuonna)\b)[a-zäö]{3,}(?:[aeiouyäö]a|[aeiouyäö]ä|ta|tä)\b)")
# "6. 12. 1917" and "6.12. 1917", but not "6.12. 2000 ihmistä".
_SPACED_DATE_RE = re.compile(
    r"(?<![\w.,])(\d{1,2})\.(?:[ \u00a0](\d{1,2})\.[ \u00a0]?|(\d{1,2})\.[ \u00a0])"
    r"((?:1\d|20)\d{2})(?![\d.,]\d|\d)"
    # Three numbers with spaces between them are a date before other nouns.
    rf"(?!{_LISTED_NEXT})(?(3)(?!{_COUNTED_NEXT}))")
# "5. ja 6.12.": the days in front share the month.
_DAYS_BEFORE_DATE_RE = re.compile(
    rf"(?<![\w.,])((?:\d{{1,2}}\.\s*(?:,|ja|tai|sekä|että)\s*){{1,20}})"
    r"(?=\d{1,2}\.\d{1,2}\.(?!\d{1,2}(?!\d)))")
# "01.02.24" and "synt. 5.12.24"; "Python 3.10.12" has the same shape.
_SHORT_YEAR_RE = re.compile(
    r"(?P<sign>\b(?:ma|ti|ke|to|pe|la|su|klo|pvm|päiväys|päivätty|syntyi"
    r"|syntynyt|kuoli|kuollut|allekirjoitettu|voimassa|\w+(?:nantai|stai"
    r"|orstai|rjantai|uantai|unnuntai)\w*)\.?:?\s+)?"
    r"(?<![\w.,])(?P<d>\d{1,2})\.(?P<m>\d{1,2})\.(?P<y>\d{2})(?![\d.]*\d)")
# "1.1:stä alkaen", "31.12:een asti"
_DATE_ENDING_RE = re.compile(
    r"(?<![\w.,:-])(\d{1,2})\.([1-9]|1[0-2])\.?:(?:sta|stä|lta|ltä|een|hin|lle)"
    r"(?=\s+(?:alkaen|lähtien|asti|saakka|mennessä)\b)")
# After these the letters above are a matter of the past.
_PAST_RE = re.compile(
    r"\b(?:päivätty|syntyi|syntynyt|kuoli|kuollut|allekirjoitettu)\b",
    re.IGNORECASE)
# "ajassa 2.05.12", "Voittoaika oli 2.08.15"
_RESULT_BEFORE_RE = re.compile(
    # but "Toimitusaika 12.05.24" is a date
    r"(?<!toimitus)(?<!kokous)(?<!tapaamis)(?<!alkamis)(?<!aloitus)(?<!lähtö)"
    r"(?<!saapumis)(?<!määrä)(?:aika|ajassa|ajalla|aikaa|kesto)(?:\s+(?:on|oli|noin|vain))*\s+$",
    re.IGNORECASE)
# "5.12:sta 7.12:een". One alone may be a version ("4.9:n") or an average.
_DATE_PAIR_ENDING_RE = re.compile(
    r"(?<![\w.,:-])(\d{1,2})\.([1-9]|1[0-2])\.?:(?:sta|stä|lta|ltä)(\s+)"
    r"(\d{1,2})\.([1-9]|1[0-2])\.?:(?:een|hin|lle)\b")
# "luku 2.1.", "kuvioissa 3.5. ja 3.6." and "Python 3.11." are numbering, not
# dates. The forms are written out, since "kuvattiin 5.12." is a date.
_NUMBERING_WORD = (
    r"\b(?:luku|luvu(?:n|t|ssa|sta|lla)|luvui(?:ssa|sta)|lukuun|luku(?:ja|jen)"
    r"|koh(?:ta|taa|dan|dat|dassa|dasta|taan|dissa|dista|tia|tien)"
    r"|kuva(?:a|n|t|ssa|sta|an)?|kuvi(?:a|en|ssa|sta)"
    r"|kuvio(?:n|t|ta|ssa|sta|ita|issa|ista|on)?"
    r"|taulu(?:kko|kon|kot|kkoa|kossa|kosta|kkoon|koissa|koista|kot)"
    r"|liit(?:e|teen|teet|että|teessä|teestä|teissä|teistä|teeseen)"
    r"|versio(?:n|t|ta|ssa|sta|on|ita|issa|ista|lla)?"
    r"|osio(?:n|t|ta|ssa|sta|on|issa|ista)?|jakso(?:n|ssa|sta)?"
    r"|tehtäv(?:ä|än|ät|ää|ässä|ästä|issä|iä)|harjoitu(?:s|ksen)"
    r"|esimerk(?:ki|in|it|issä|istä|eissä)|painos|kaava(?:n|ssa|sta)?"
    r"|yhtälö(?:n|ssä|stä)?|kappale(?:en|essa|esta|et|issa)?"
    r"|(?:keskiarvo|indeksi|arvosana|lukema|kerroin)(?:\s+(?:on|oli))?"
    r"|ks\.|katso|windows|android|ios|python|linux|macos|java|http|ubuntu"
    r"|debian|firefox|chrome|office|excel|php|node|django|bluetooth|usb|hdmi)"
)
_NUMBERING_BEFORE_RE = re.compile(
    _NUMBERING_WORD
    # and the numbers of the same list
    + r"\s*(?:\d+(?:\.\d+)*\.?\s*(?:,|ja|tai|sekä|-|–)\s*)*$",
    re.IGNORECASE,
)


def numbering_before(text: str, position: int) -> bool:
    """True when a word such as "luku" owns the number at ``position``."""
    return bool(_NUMBERING_BEFORE_RE.search(
        text[max(0, position - 70):position]))


# A numbered heading: "2.1 Tausta", "2.1. Tausta".
_HEADING_NUMBER_RE = re.compile(
    r"^(?P<num>\d{1,2}(?:\.\d{1,2})+)(?P<stop>\.?)(?=[ \t]+[A-ZÄÖÅ])",
    re.MULTILINE
)


def _headings_are_dates(text: str) -> bool:
    """Tell a diary ("5.12.", "6.12.") from chapters ("2.1", "2.2").

    Both start their lines with N.N. In chapters the second number counts up,
    in a diary the first one does.
    """
    starts = [m.group("num").split(".") for m in _HEADING_NUMBER_RE.finditer(text)]
    pairs = {(int(p[0]), int(p[1])) for p in starts if len(p) == 2}
    chapters = sum((a, b + 1) in pairs for a, b in pairs)
    dates = sum(any((a + step, b) in pairs for step in range(1, 8))
                for a, b in pairs)
    if chapters or dates:
        return dates > chapters
    # Alone: a chapter 2.1 is common, one numbered 6.12 is not.
    return all(b >= 10 for _, b in pairs)


def _say_heading_numbers(text: str) -> str:
    dates = _headings_are_dates(text)

    def _sub(m: re.Match[str]) -> str:
        parts = m.group("num").split(".")
        if len(parts) == 2:
            first, second = int(parts[0]), int(parts[1])
            on_the_quarter = len(parts[1]) == 2 and second % 5 == 0 and (
                second == 0 or second > 12)
            if on_the_quarter and first < 24:  # "9.00 Avaus"
                return number(first) + (f" {number(second)}" if second else "")
            if dates and m.group("stop") and _valid(*parts):
                return m.group(0)
        return dotted_number(m.group("num")) + "."

    return _HEADING_NUMBER_RE.sub(_sub, text)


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
    if re.match(rf"\s+(?:1\d|20)\d\d{_COUNTED_NEXT}", rest):
        return "."  # "Se alkoi 5.3. 1500 miestä ylitti joen."
    return ""


def expand_dates(text: str) -> str:
    """Say dates: ``5.12.``, ``14.4.2026`` and ``1.6.–31.8.2024``.

    Impossible dates are left for the later passes.
    """
    def _spaced(m: re.Match[str]) -> str:
        day, month = m.group(1), m.group(2) or m.group(3)
        if not _valid(day, month):
            return m.group(0)
        return f"{day}.{month}.{m.group(4)}"

    text = _SPACED_DATE_RE.sub(_spaced, text)
    text = _say_heading_numbers(text)

    def _named(m: re.Match[str]) -> bool:
        """After a name, as in "Python 3.11:stä", it is a version."""
        name = re.search(r"(?<![.!?])(?<![.!?\n] )\b[A-ZÅÄÖ]\S*\s+$",
                         text[max(0, m.start() - 40):m.start()])
        return bool(name and name.start()) or numbering_before(text, m.start())

    def _pair(m: re.Match[str]) -> str:
        d1, m1, gap, d2, m2 = m.groups()
        if (not (_valid(d1, m1) and _valid(d2, m2))
                or (int(m1), int(d1)) >= (int(m2), int(d2))
                # "24.12:sta 6.1:een" goes over the new year
                and not (int(m1) >= 11 and int(m2) <= 2
                         and max(int(d1), int(d2)) > 12)
                or _named(m)):
            return m.group(0)
        return f"{d1}.{m1}.{gap}{d2}.{m2}."

    text = _DATE_PAIR_ENDING_RE.sub(_pair, text)

    text = _DATE_ENDING_RE.sub(
        lambda m: m.group(0) if not _valid(m[1], m[2]) or _named(m)
        else f"{m[1]}.{m[2]}.", text)

    def _short_year(m: re.Match[str]) -> str:
        day, month = m.group("d", "m")
        # "2.05.30" is a finishing time: an hour has one digit, its minutes two.
        padded = len(day) == 2 and "0" in (day[0], month[0])
        if (not m.group("sign") and not re.match(r"\s+klo\b", text[m.end():])
                and _RESULT_BEFORE_RE.search(
                    text[max(0, m.start() - 40):m.start()])):
            return m.group(0)
        if not _valid(day, month) or not (m.group("sign") or padded):
            return m.group(0)
        if numbering_before(text, m.start("d")):
            return m.group(0)
        year = int(m.group("y"))
        # Nobody was born in the future, but a card may be valid until 2028.
        last = (datetime.date.today().year % 100
                if _PAST_RE.search(m.group("sign") or "") else 49)
        century = 2000 if year <= last else 1900
        return f"{m.group('sign') or ''}{day}.{month}.{century + year}"

    text = _SHORT_YEAR_RE.sub(_short_year, text)

    def _days(m: re.Match[str]) -> str:
        if numbering_before(text, m.start()):
            return m.group(0)
        return re.sub(r"(\d{1,2})\.", lambda d: ordinal(int(d.group(1))),
                      m.group(1))

    text = _DAYS_BEFORE_DATE_RE.sub(_days, text)

    def _year(year: Optional[str]) -> str:
        return f" {number(int(year))}" if year else ""

    def _range(m: re.Match[str]) -> str:
        d1, m1, d2, m2 = m.group("d1", "m1", "d2", "m2")
        if not (_valid(d1, m1) and _valid(d2, m2)):
            return m.group(0)
        # "Kuvat 2.1.-2.4." are numbers, "Jakso 1.1.-31.3." is a time.
        if (not (m.group("y1") or m.group("y2"))
                and (d1 == d2 or max(int(d1), int(d2)) <= 12)
                and numbering_before(text, m.start())):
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
        if not year and numbering_before(text, m.start()):
            return m.group(0)
        stop = "" if year else _sentence_stop(text, m.end())
        if not year and month[0] == "0" and day[0] != "0":
            # "Bussi lähti 7.05.": a date would have a zero in both.
            return f"{number(int(day))} {digits(month)}{stop}"
        return (f"{ordinal(int(day))} "
                f"{MONTHS_PARTITIVE[int(month) - 1]}{_year(year)}{stop}")

    return _DATE_RE.sub(_date, text)


def dotted_number(token: str) -> str:
    """``3.20.0`` -> ``kolme piste kaksikymmentä piste nolla``."""
    def _part(part: str) -> str:
        value = part.lstrip("0")
        zeros = digits("0" * (len(part) - len(value)))
        return " ".join(filter(None, (zeros, number(int(value)) if value else "")))

    return " piste ".join(_part(part) for part in token.split("."))


# ---------------------------------------------------------------------------
# Telephone numbers
# ---------------------------------------------------------------------------

_PHONE_RE = re.compile(
    r"(?<![\w+./,-])(?<!\d[ \u00a0])"
    r"(?:\+\d{1,3}(?:[ \u00a0-]?\(0\))?(?:[ \u00a0-]?\d{2,4}){2,5}"
    r"|0[1-9]\d{0,2}(?:[ \u00a0-]\d{2,4}){2,4}"
    r"|\(0\d{1,3}\)(?:[ \u00a0-]?\d{2,4}){2,4}"
    r"|0[1-9]\d{0,2}[ \u00a0-]\d{5,8})"
    r"(?![\w/]|[.,-]\d)"
)


# "+150 000 euroa" is an amount. A real number has at least eight digits, and
# no euros after it.
_SIGNED_AMOUNT_RE = re.compile(r"\+\d{1,3}(?:[ \u00a0]\d{3})+")
_COUNTED_AFTER_RE = re.compile(
    r"\s*(?:[€$£%°]|milj|mrd|(?:euro|markka|dollari|punta|kruunu|asukas|ihmi"
    r"|henke|kappale|metri|kilo|tonni|litra|prosentti|yksikkö|työntekij)"
    r"|(?:km|m|kg|t|l|g|kpl)\b)")


def expand_phone_numbers(text: str) -> str:
    """``040 123 4567`` -> digit by digit, with a pause between groups."""

    def _sub(m: re.Match[str]) -> str:
        groups = re.findall(r"\d+", m.group(0))
        if _SIGNED_AMOUNT_RE.fullmatch(m.group(0)) and (
                sum(map(len, groups)) < 8
                or _COUNTED_AFTER_RE.match(text, m.end())):
            return m.group(0)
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
    "aa": "partitive", "ää": "partitive",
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
    "ntena": "essive", "ntenä": "essive", "nteen": "illative",
    # "1:sen" is "ensimmäisen" and "2:sen" "toisen".
    "sen": "genitive", "sena": "essive", "senä": "essive",
    "sessa": "inessive", "sessä": "inessive", "sesta": "elative",
    "sestä": "elative", "sella": "adessive", "sellä": "adessive",
    "selle": "allative", "seksi": "translative",
}

_NUMBER = r"\d+(?:[.,]\d+)?"
_GAP = r"[ \t\u00a0\u202f]*"
# In wrapped text the unit may start the next line.
_UNIT_GAP = rf"{_GAP}(?:\r?\n[ \t]*(?=[^VW]))?"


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
    return re.compile(
        rf"(?<!\d[.,])(?<!\d)(?:(?P<from>{_NUMBER}){_GAP}[-–]{_GAP})?"
        rf"(?P<num>{_NUMBER}){_UNIT_GAP}(?P<unit>{_unit_alternation()})"
        rf"(?:/(?P<per>{_unit_alternation()}))?"
        r"(?::(?P<ending>[a-zäö]{1,4}))?(?![\w²³])"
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
    # "5 min. 30 s", but "Paista 10 min. 2. Lisää vettä"
    r"(?=\s+[a-zäöå]|\s+\d+(?:[.,]\d+)?[ \t\u00a0]*"
    r"(?:v|kk|vk|vrk|kpl|tl|rkl|min|h|s|pv|sek|sekuntia|minuuttia|tuntia|päivää"
    r"|viikkoa|kuukautta)\b|[,;)])"
)
# "25 000 v. 1920" is an amount and a year.
_YEAR_AFTER_V_RE = re.compile(r"\.?\s+(?:1\d|20)\d\d\b")
# "osa 2 s. 45", "1999 s. 45": a page
_PAGE_AFTER_RE = re.compile(r"\.\s*\d")
_PAGED_BEFORE_RE = re.compile(
    r"\b(?:(?:osa|nro|numero|nide|vsk|lehti|liite)\.?\s+"
    r"|(?:luku|luvu\w+|kuva\w*|kuvio\w*|taulukko|tauluko\w+|kaavio\w*|tehtäv\w+"
    r"|teht\.|harjoitu\w+|harj\.|kappale(?:en|essa)?|kpl|koh(?:ta|da\w+)"
    r"|esimerk\w+|esim\.|kart(?:ta|a\w+)|virsi|virret|liittee\w+|sivu\w*"
    r"|kirjan?)\s+(?:\d+(?:\s*[-–,]\s*|\s+(?:ja|sekä)\s+))*)$", re.IGNORECASE)
# "Klo 9.30 V. Virtanen", "Sija 1 W. Virtanen"
_PLACED_BEFORE_RE = re.compile(
    r"\b(?:klo|kello|sija|sivu|huone|nro|numero)\.?\s+(?:\d{1,2}[.:])?$",
    re.IGNORECASE)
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


# "Lämpötila on 5...10 °C": Finnish writes a range with three dots too.
# "3... 2... 1..." counts down.
_DOTTED_RANGE_RE = re.compile(
    r"(?<=\d)[ ]?(?<!\.)(?:\.{3}|…)"
    r"(?:[ ](?!\d+(?:[.,]\d+)?[ ]?(?:\.{3}|…)))?([-–−]?)(?=\d)")
_DEGREE_RE = re.compile(r"(?<=\d)([ \u00a0]?)(?:[º˚](?=[ ]?C\b)|℃)")
# Units that do not stand right after the number.
_PER_100_KM_RE = re.compile(r"/[ ]?100[ ]?km\b")
_PER_100_RE = re.compile(  # "1,2 g/100 g", "250 kcal/100 g", "3 €/100 g"
    r"(?<=[a-zäö€%])[ ]?/[ ]?100[ ]?(kg|ml|dl|g|l)(?![\w²³/])")
_AFTER_SCALE = "km|km²|m²|m³|m|kg|t|l|kWh|MWh|kpl|v|ha"
_UNIT_AFTER_SCALE_RE = re.compile(
    rf"\b({_SCALE}){_GAP}({_AFTER_SCALE})(?![\w²³:/-])"
    r"(?!(?<=v)\.?\s+(?:1\d|20)\d\d\b)")
_UNIT_AFTER_WORD_RE = re.compile(
    r"(?<=[a-zäö]{3}[aä])/(km²|m²|m³|km|kg|min|vrk|vk|kk|ha|kpl|h|v|s|l)(?![\w²³/])")
# "Vuonna 1995 mm. Suomi liittyi": "muun muassa" after a year, and before a
# word that goes on with the sentence.
_YEAR_BEFORE_RE = re.compile(
    r"(?:vuonna|vuosina|vuoden|keväällä|kesällä|syksyllä|talvella"
    r"|kuu(?:ssa|ta|n))\s+$", re.IGNORECASE)
_BOOK_BEFORE_RE = re.compile(
    r"(?:kirja|teos|teokse|romaani|nide|painos|kustan|ISBN)[^.!?]{0,60}$",
    re.IGNORECASE)


def _is_no_unit(text: str, m: re.Match[str]) -> bool:
    """True when the letters after a number are an abbreviation."""
    symbol = m.group("unit")
    after = text[m.end():m.end() + 12]
    before = text[max(0, m.start() - 30):m.start()]
    if symbol == "v" and _YEAR_AFTER_V_RE.match(after):
        return True
    if symbol == "s" and _PAGE_AFTER_RE.match(after):
        return bool(re.fullmatch(r"1\d{3}|20\d{2}", m.group("num"))
                    or re.match(r"\.\s*\d+\s*[-–]\s*\d", after)
                    or before.endswith("/")  # "2019/1 s. 44"
                    or _PAGED_BEFORE_RE.search(before))
    if symbol in {"mm", "ml"} and after.startswith("."):
        return bool(re.match(r"\.\s+[a-zäö]", after) or _YEAR_BEFORE_RE.search(
            text[max(0, m.start() - 16):m.start()]))
    if len(symbol) == 1 and symbol.isupper():  # "Vuonna 1950 W. Virtanen"
        return bool((re.fullmatch(r"[12]\d{3}", m.group("num"))
                     or _PLACED_BEFORE_RE.search(before))
                    and re.match(r"\.\s+[A-ZÅÄÖ]", after))
    return False


def expand_units(text: str) -> str:
    """Say units and currencies, inflected when an ending is written.

    ``5 %`` -> ``5 prosenttia`` (the number is said by the number pass),
    ``5 %:n`` -> ``viiden prosentin``, ``1 dl`` -> ``1 desilitra``.
    """
    text = _APARTMENT_RE.sub(
        lambda m: f"{m.group(1)} huonetta ja {_APARTMENT_WORDS[m.group(2)]}",
        text,
    )
    text = _DOTTED_RANGE_RE.sub(lambda m: " miinus " if m.group(1) else "–", text)
    text = _DEGREE_RE.sub(
        lambda m: m.group(1) + ("°C" if m.group(0)[-1] == "℃" else "°"), text)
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
    text = _PER_100_KM_RE.sub(" sadalla kilometrillä", text)
    text = _PER_100_RE.sub(
        lambda m: f" per 100 {unit_form(m.group(1), None)}", text)
    text = _HOURS_RE.sub(r"\1 h", text)
    text = _ABBREVIATED_UNIT_RE.sub(r"\1", text)

    def _unit(m: re.Match[str]) -> str:
        num, symbol, ending = m.group("num", "unit", "ending")
        if _is_no_unit(text, m):
            return m.group(0)
        if symbol == "s" and not ending and (
                _BOOK_BEFORE_RE.search(text[max(0, m.start() - 80):m.start()])
                or re.match(r"\.?\s*ISBN", text[m.end():m.end() + 12])):
            return f"{num} sivua"
        start, per = m.group("from", "per")
        if per == "t" and symbol in {"km", "m"}:
            per = "h"  # "80 km/t", tunnissa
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
    text = _UNIT_AFTER_SCALE_RE.sub(
        lambda m: f"{m.group(1)} " + unit_form(
            m.group(2), "genitive" if m.group(1).endswith("n") else None), text)
    text = _UNIT_AFTER_WORD_RE.sub(lambda m: _per(m.group(1)), text)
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
# A range that starts with a fraction: "½–1 dl". The dash goes with it.
_TO = rf"(?:{_GAP}[-–]{_GAP}(?=[\d{''.join(_FRACTION_GLYPHS)}]))?"
_GLYPH_RE = re.compile(
    rf"(?:(\d+){_GAP})?([{''.join(_FRACTION_GLYPHS)}]){_TO}"
)
_SLASH_RE = re.compile(
    r"(?<![\w/.,])(?:(\d{1,3})[ \u00a0])?(\d{1,2})/(\d{1,3})"
    rf"(?::([a-zäö]{{1,4}}))?(?![\w/]|[.,]\d){_TO}"
)
# After these the pair is two numbers: "Osa 1/3", "Kauppakatu 5/6". Not when
# it is a share of something: "Osa 1/3 väestöstä".
_PAIR_LABEL_RE = re.compile(
    # "3 kertaa 1/2 tablettia" and "osaa 2/3 sanoista" are shares.
    r"(?:\b(?!kertaa\b|osaa\b)"
    r"(?:osa|vaihe|luento|tehtävä|sivu|huone|lehti|tentti|numero|jakso"
    r"|luku|kausi|erä|kierros|kerta|harjoitus)(?:n|ssa|ssä|a|ä|lla|llä)?"
    r"|\b[A-ZÅÄÖ]\w*(?:katu|tie|kuja|polku|kaari|tori|ranta|mäki|rinne|aukio"
    r"|kadun|tien))\s+$", re.IGNORECASE)
_GRADE_BEFORE_RE = re.compile(
    r"\b(?:arvosana\w*|tulos|pisteet)(?:\s+(?:on|oli))?\s+$", re.IGNORECASE)
# "Hän syntyi 2/3 1918", "Katu 1, 5/6 krs."
_NO_SHARE_AFTER_RE = re.compile(
    r"\s+(?:(?:1[5-9]|20)\d\d\b(?!-luvu|\s+(?:euro|henge|henke|ihmi))|krs|kerro)")
# Fifths are common shares. Near one of these they are a mark: "Annan sille 4/5."
_MARK_NEAR_RE = re.compile(
    r"arvos|arvio|tähte|piste|koke|tentti|testi|tulos|tuomio|kirja|elokuva|annan"
    r"|antoi|\bsai", re.IGNORECASE)
_POINTS_AFTER_RE = re.compile(r"\s+(?:pistettä|tähteä|pisteen|tähden)\b")
_HALF_FORMS = {
    "genitive": "puolen", "partitive": "puolta", "inessive": "puolessa",
    "elative": "puolesta", "illative": "puoleen", "adessive": "puolella",
    "ablative": "puolelta", "allative": "puolelle", "essive": "puolena",
    "translative": "puoleksi",
}


def _fraction(top: int, bottom: int, ending: Optional[str] = None) -> str:
    part = ordinal(bottom) + "osa"
    if ending in CASE_OF_ENDING:
        case = CASE_OF_ENDING[ending]
        if (top, bottom) == (1, 2):
            return _HALF_FORMS[case]
        part = _inflect(part, part + "n", case) if case != "partitive" else part + "a"
        return part if top == 1 else f"{number(top, case)} {part}"
    if (top, bottom) == (1, 2):
        return "puoli"
    return part if top == 1 else f"{number(top)} {part}a"


def expand_fractions(text: str) -> str:
    """``1/2 dl`` -> ``puoli desilitraa``, ``1½`` -> ``1 ja puoli``."""
    text = re.sub(r"(?<=\d)\u2044(?=\d)", "/", text)

    def _join(whole: Optional[str], top: int, bottom: int,
              ending: Optional[str] = None) -> str:
        spoken = _fraction(top, bottom, ending)
        return f" {whole} ja {spoken} " if whole else f" {spoken} "

    def _slash(m: re.Match[str]) -> str:
        whole, top, bottom = m.group(1), int(m.group(2)), int(m.group(3))
        if not 0 < top < bottom or bottom not in _DENOMINATORS:
            return m.group(0)
        before = text[max(0, m.start() - 40):m.start()]
        if not whole and (top, bottom) != (1, 2) or _GRADE_BEFORE_RE.search(before):
            if _GRADE_BEFORE_RE.search(before) or _POINTS_AFTER_RE.match(
                    text, m.end()):
                return f"{top} kautta {bottom}"
        after = text[m.end():m.end() + 40]
        # "Sain kokeesta 80/100", "Kirja on 8/10."
        if not whole and not m.group(4) and (
                _NO_SHARE_AFTER_RE.match(after) or top > 1 and (
                    bottom == 100 or (bottom in {10, 20} or bottom == 5
                                      and _MARK_NEAR_RE.search(before))
                    and re.match(r"\s*(?:[.,;:!?)]|$)", after))):
            return f"{top} {bottom}"
        if not whole and _PAIR_LABEL_RE.search(before) and not re.match(
                r"\s+\w+st[aä]\b", text[m.end():m.end() + 40]):
            return m.group(0)
        return _join(whole, top, bottom, m.group(4))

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
    # "Keskiosa v. 1650" is no share.
    parts = "|".join(ordinal(n) for n in sorted(_DENOMINATORS))
    return re.compile(
        rf"\b(puoli|(?:{parts})osaa?)[ ]+({_unit_alternation()})(?![\w:])"
    )
