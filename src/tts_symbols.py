"""Symbol handling shared by every language normalizer.

Why this module exists: a symbol character that survives normalization
reaches the synth glued to a word — ``0 to −90px`` normalizes to
``zero to −ninetypx``, and ``884×900`` to ``…neljä×yhdeksänsataa``.
Chatterbox cannot phonemize those glyphs, and the two languages fail
differently:

* English drops the glyph silently. ``0 to −90px at 884×900`` was read
  as "0 to 90 pecs at 884 900" — the minus sign gone, so a negative
  offset is narrated as a positive one. The text is wrong, and nothing
  in the pipeline notices.
* Finnish early-stops. The T3 decoder emits EOS at the unphonemizable
  token and the rest of the chunk is never spoken. Observed on a real
  conversion: one chunk lost its closing clause, and all five band-guard
  retries reproduced the same truncation because the cause is the input,
  not sampling noise.

The fix is two layers, because enumerating every glyph a document might
contain is not a thing anyone can finish:

1. :func:`expand_symbols` — a per-language table that turns the symbols
   that actually carry meaning into spoken words. Runs as a normal pass
   inside each language normalizer.
2. :func:`strip_unspeakable` — a catch-all that replaces every remaining
   Unicode *symbol* codepoint with a space, so an unknown glyph can never
   glue itself to a neighbouring word. The dispatcher applies this to
   every language unconditionally, so a future backend cannot forget it.

Layer 2 replaces rather than deletes: deleting ``a×b`` yields ``ab``, one
bogus word. Replacing yields ``a b``, two real ones.
"""

from __future__ import annotations

import logging
import re
import unicodedata

logger = logging.getLogger(__name__)

# Unicode general categories that no TTS engine can pronounce. Math (Sm),
# currency (Sc), modifier (Sk) and other (So) symbols all reach the
# phonemizer as an unmapped token.
#
# `No` (number, other) is in this set for a reason that is easy to miss:
# vulgar fractions (½ ⅓ ⅞) and superscript digits (² ³) are NOT symbols
# by Unicode's reckoning, they are numbers. Without `No` here the gate
# would wave through every fraction outside the table below — the exact
# bug this module exists to prevent, one category over. Ordinary digits
# are `Nd` and are never touched.
#
# Letters, marks, decimal digits, punctuation and separators are all
# speakable and are never touched here.
_UNSPEAKABLE_CATEGORIES = frozenset({"Sm", "Sc", "Sk", "So", "No", "Co", "Cn", "Cc"})

# Signs that Unicode files under punctuation, with no sound of their own.
_UNSPEAKABLE_PUNCTUATION = frozenset("§¶†‡•‣⁃◦*#&%‰_\\|·⁎‧")

# Symbols owned by an earlier, context-aware pass. They are listed here
# only so the reader knows their absence from the tables below is
# deliberate, not an oversight:
#   %  °C  °F  €  $  £     -> Pass M (unit / currency expansion)
#   §                      -> Pass Z (legal citations, Finnish only)
# Each of those runs before the layer-2 gate, so a symbol that survives
# in a context its owning pass did not recognise still becomes a space
# rather than reaching the synth. % and § are punctuation by category, so
# the gate lists them by name.

_SHARED_TABLE: dict[str, tuple[str, str]] = {
    # glyph: (english, finnish)
    "−": ("minus", "miinus"),                 # − MINUS SIGN
    "÷": ("divided by", "jaettuna"),          # ÷
    "±": ("plus or minus", "plus miinus"),    # ±
    "≈": ("approximately", "noin"),           # ≈
    "≠": ("not equal to", "eri suuri kuin"),  # ≠
    "≤": ("at most", "enintään"),             # ≤
    "≥": ("at least", "vähintään"),           # ≥
    "∞": ("infinity", "ääretön"),             # ∞
    "+": ("plus", "plus"),
    "=": ("equals", "yhtä kuin"),
    # Vulgar fractions and superscripts are Unicode *numbers* (category
    # No), not symbols. The gate covers the ones missing here; these are
    # the forms common enough in prose to deserve real words.
    "½": ("one half", "puoli"),
    "¼": ("one quarter", "neljäsosa"),
    "¾": ("three quarters", "kolme neljäsosaa"),
    "⅓": ("one third", "kolmasosa"),
    "⅔": ("two thirds", "kaksi kolmasosaa"),
    "⅛": ("one eighth", "kahdeksasosa"),
    "²": ("squared", "toiseen"),
    "³": ("cubed", "kolmanteen"),
}

# A line of nothing but signs, under a heading or between two sections. The
# paragraph pass may have closed it with a full stop.
RULE_LINE_RE = re.compile(
    r"^[ \t]*(?:[=+*_~#\-–—•][ \t]*)+\.?[ \t]*$",
    re.MULTILINE,
)

# ² and ³ are powers after a number, a unit or a variable. After anything
# else they are note marks, like every other raised digit.
_POWER_RE = re.compile(
    # "σ²", and "r²" also in "πr²"
    r"((?<![\w.,])\d{1,2}(?:[.,]\d+)?|(?<![A-Za-z\u0370-\u03ff])[\u0370-\u03ff]"
    r"|(?<![A-Za-z])(?:[A-Za-z]"
    r"|[kcdm]m|ft|mi|yd|sec|sin|cos|tan|log))"
    r"([²³])(?![⁰¹²³⁴-⁹])"
)
_TEN_POWER_RE = re.compile(r"(?<=\b10)(?:\^(-?\d+)|(⁻?[⁰¹²³⁴-⁹]+))")
_RAISED_RE = re.compile(r"[⁰¹²³⁴-⁹⁻]+")
# "2¹²⁸", "r⁴". After any other number a raised digit is a note mark.
_ANY_POWER_RE = re.compile(
    r"(?<![\w.,/'’-])([2-9]|1[0-26]|[b-hj-z])(⁻[¹²³⁴-⁹][⁰¹²³⁴-⁹]*|[⁴-⁹]|[¹²³⁴-⁹][⁰¹²³⁴-⁹]+)"
    r"(?![⁰¹²³⁴-⁹])")
# "klo 18³⁰", "Open 9³⁰ to 17⁰⁰": the minutes of a clock time
_RAISED_MINUTES = r"(?<![\w.,:])(1?\d|2[0-4])([⁰¹²³⁴⁵][⁰⁵])(?![⁰¹²³⁴-⁹])"
_RAISED_TIME_RES = (
    re.compile(r"(\b(?:klo|kello|kello on|open|avoinna|auki)\.?\s)"
               + _RAISED_MINUTES, re.IGNORECASE),
    # "between 10¹⁵ and 10²⁰ atoms", "from 2¹⁰" are powers.
    re.compile(r"(\b(?:at|from|until|till|by|before|after|between)\s)"
               r"(?!(?:2|10)[⁰¹²³⁴⁵])" + _RAISED_MINUTES, re.IGNORECASE),
    re.compile(r"((?:\d[.:]\d\d)\s?(?:[-–]|to|and|until|till|ja|tai)\s?)"
               + _RAISED_MINUTES),
    re.compile(r"()" + _RAISED_MINUTES.replace("[⁰¹²³⁴⁵][⁰⁵]", "⁰[⁰⁵]")),
    re.compile(r"()" + _RAISED_MINUTES
               + r"(?=\s?(?:[-–]|to|and|until|till|ja|tai)\s?\d{1,2}[.:]\d\d"
                 r"|\s?[ap]\.?m\b)"),
)
_RAISED_DIGITS = str.maketrans("⁰¹²³⁴⁵⁶⁷⁸⁹⁻", "0123456789-")
_LOWERED_DIGITS = str.maketrans("₀₁₂₃₄₅₆₇₈₉", "0123456789")
_POWER_WORDS = {"en": "to the power of", "fi": "potenssiin"}


def _read_powers(text: str, lang: str) -> str:
    """Say powers and drop note marks; CO₂ becomes plain CO2."""
    def ten(m: re.Match) -> str:
        power = m.group(1) or m.group(2).translate(_RAISED_DIGITS)
        return f" {_POWER_WORDS[lang]} {power}"

    idx = 0 if lang == "en" else 1
    text = text.translate(_LOWERED_DIGITS)
    for pattern in _RAISED_TIME_RES:
        text = pattern.sub(
            lambda m: f"{m[1]}{m[2]}{':.'[idx]}{m[3].translate(_RAISED_DIGITS)}",
            text)
    text = _TEN_POWER_RE.sub(ten, text)
    text = _ANY_POWER_RE.sub(
        lambda m: f"{m[1]} {_POWER_WORDS[lang]} "
                  f"{m[2].translate(_RAISED_DIGITS)}", text)
    text = _POWER_RE.sub(
        lambda m: f"{m.group(1)} {_SHARED_TABLE[m.group(2)][idx]}", text)
    return _RAISED_RE.sub("", text)


# "File > Open > Recent" is a path through menus, "length > width" compares.
_MENU_RE = re.compile(r"\b([^\W_][\w.&-]*)[ \t]+>[ \t]+(?=([^\W\d_]\w*))")
# "Love you <3"
_HEART_RE = re.compile(
    r"(\b(?:you|u|it|this|her|him|them|all|guys|sinua|sua|tätä|teitä|kaikille)"
    r"[!.]*)[ \t]*<3+(?=[ \t]*(?:[.!?)]|$))", re.IGNORECASE | re.MULTILINE)


_MENU_NAMES = frozenset(
    "File Edit View Tools Settings Start Insert Format Help Options Preferences"
    " Tiedosto Muokkaa Näytä Työkalut Asetukset Käynnistä Lisää Muotoile Ohje".split())
_MENU_VERB_RE = re.compile(
    r"\b(?:click|choose|open|select|go to|tap|press|use|under|via|menu|see"
    r"|valitse|avaa|napsauta|klikkaa|napauta|paina|siirry|valikko|valikosta|katso)\b",
    re.IGNORECASE)


def _menu_step(m: re.Match[str]) -> str:
    if not any(len(word) > 1 and word[0].isupper() for word in m.groups()):
        return m.group(0)
    # "Women > Men" compares. A menu has more steps, a known name, or a verb.
    text = m.string
    end = text.find("\n", m.end())
    line = text[text.rfind("\n", 0, m.start()) + 1:end if end >= 0 else len(text)]
    if (line.count(" > ") > 1 or m.group(1) in _MENU_NAMES
            or _MENU_VERB_RE.search(text[max(0, m.start() - 60):m.start()])):
        return f"{m.group(1)}, "
    return m.group(0)


# Comparisons, longest first. An arrow is only decoration.
_COMPARISONS = (
    (re.compile(r"<?[-=]{1,2}>|<-{1,2}"), ("", "")),
    (re.compile(r">="), ("≥", "≥")),
    (re.compile(r"<="), ("≤", "≤")),
    (re.compile(r"!="), ("≠", "≠")),
    (re.compile(r"<(?=\s*[-−]?[$£€]?\.?\d)|(?<=\w\s)<(?=\s\w)"), ("less than", "alle")),
    (re.compile(r">(?=\s*[-−]?[$£€]?\.?\d)|(?<=\w\s)>(?=\s\w)"), ("more than", "yli")),
    (re.compile(r"[~∼](?=\s*\d)"), ("about", "noin")),
    (re.compile(r"(?<=\d)\s?°(?!\s?[CFK]\b)"), ("degrees", "astetta")),
    (re.compile(r"(?<=\S)\s*&\s*(?=\S)"), ("and", "ja")),
    (re.compile(r"(?<=[\w)])\s?%"), ("percent", "prosenttia")),
    (re.compile(r"\s?‰"), ("per mille", "promillea")),
    (re.compile(r"#(?=\d)"), ("number", "numero")),
    (re.compile(r"(?<=\b[A-G])[#♯](?!\w)"), ("sharp", "sharp")),
    (re.compile(r"(?<=\b[A-G])♭(?!\w)"), ("flat", "flat")),
    (re.compile(r"(?<=\d)\s*[*·]\s*(?=\d)"), ("times", "kertaa")),
)

# × is the one glyph whose reading depends on context. Between two
# numbers it is a dimension ("884 by 900"), everywhere else it is
# multiplication ("times"). Finnish says "kertaa" for both, but the
# split is kept symmetrical so the two languages stay readable side by
# side.
_TIMES = "×"
# Typed as the letter x too ("10x15 cm"); "0x1F" is a hexadecimal number.
_DIMENSION_RE = re.compile(
    r"(?<=\d)(?<!\b0)\s*[" + _TIMES + r"xX]\s*(?=\d)")

_TIMES_WORDS = {"en": ("by", "times"), "fi": ("kertaa", "kertaa")}

# `5x` — the multiplier idiom of tech prose. The `x` is a letter, so the
# layer-2 gate cannot help: it survives normalization and glues onto the
# spelled-out number as the non-word `viisix` / `fivex`.
#
# The `x` must touch the digit. `3 ≤ x` is an algebraic variable and has
# to stay one.
_MULTIPLIER_RE = re.compile(r"(?<=\d)x\b")

_MULTIPLIER_WORDS = {"en": " times", "fi": " kertaa"}

# `3D`, `2D`, `4K` — a digit fused to a single capital. The number pass
# expands the digit and leaves the letter welded on, giving the non-words
# `threeD` / `kolmeD`. Narrated, the letter is simply swallowed: "solid 3D
# letters" was heard as "solid three letters", which is a different claim.
#
# Splitting them lets the digit expand normally and leaves the letter as
# its own token, read out as a letter. Restricted to ONE capital at a word
# boundary so model numbers and mixed-case identifiers are left alone.
_DIGIT_LETTER_RE = re.compile(r"(?<=\d)([A-Z])\b")

# The mirror: a digit fused AFTER letters. `MP3` became `MPthree`, `A4`
# became `Aneljä`, `H2O` became `Htwo O`. Same defect, opposite order.
#
# Splitting hands each half to the pass that knows what to do with it:
# `MP3` -> `MP 3` lets the acronym pass spell `MP` and the number pass
# say `three`, which is how the token is actually read aloud.
_LETTER_DIGIT_RE = re.compile(r"(?<=[A-Za-zÄÖÅäöå])(?=\d)")

# A currency magnitude must stay welded to its amount. The currency pass
# already reads "$1.5M" as "one point five million dollars", but only
# while the suffix is attached — splitting it first left "one dollar and
# fifty cents M", wrong by a factor of a million.
#
# Detected by looking at the surrounding text rather than by lookbehind,
# because the amount is variable-width and `re` will not accept that.
_CURRENCY_BEFORE_RE = re.compile(r"[$£€¥₹₽]\s*[\d.,]+$")
_CURRENCY_CODE_AFTER_RE = re.compile(r"^\s+(USD|GBP|EUR|JPY|INR)\b")
_MAGNITUDE_SUFFIXES = frozenset("KMBT")


def _split_digit_capital(text: str) -> str:
    def repl(m: re.Match) -> str:
        if m.group(1) in _MAGNITUDE_SUFFIXES:
            before = text[max(0, m.start() - 24):m.start()]
            after = text[m.end():m.end() + 8]
            if (_CURRENCY_BEFORE_RE.search(before)
                    or _CURRENCY_CODE_AFTER_RE.match(after)):
                return m.group(0)
        return " " + m.group(1)

    return _DIGIT_LETTER_RE.sub(repl, text)

_MULTISPACE_RE = re.compile(r"[ \t]{2,}")

# "The Mill ........ 14"
# The number ends the line, or the next row follows in the same line. It is no
# page in "He waited.... 5, he said", "It was .... 1812. Snow fell" and
# "Voltage ........ 230 V".
_LEADER_RE = re.compile(
    r"\s*(?:(?P<long>\.{6,})|\.{4,5})\s*(?P<page>\d+)\b(?=\.?[ \t]*$"
    # A long row of dots is no ellipsis: "The Mill ............ 3. The Bridge"
    r"|(?(long)\.?)[ \t]+(?![VWA]\b|[kKMGT]?[WBV]\b)[A-ZÅÄÖ])", re.MULTILINE)
_CONTENTS_HEADING_RE = re.compile(
    r"^[ \t]*(?:table of contents|contents|sisällys(?:luettelo)?|sisältö)[.:]?[ \t]*$",
    re.IGNORECASE | re.MULTILINE)
# "Coffee ........ 3 €"
_PRICE_NEXT_RE = re.compile(r"\s?(?:[€$£%]|(?:eur|euroa?|mk|kpl)\b)", re.IGNORECASE)




def drop_page_numbers(text: str, fill: str) -> str:
    """Take the page numbers off the lines of a table of contents.

    The rows of a price list or a table look the same, and there the number
    is what the row says. Rows are contents under a heading that says so, one
    or two at a time, or when the numbers only grow.
    """
    rows = list(_LEADER_RE.finditer(text))
    if not rows:
        return text
    pages = [int(m["page"]) for m in rows]
    heading = _CONTENTS_HEADING_RE.search(text)
    growing = pages == sorted(pages) and (
        len(rows) < 3 or len(set(pages)) > 0.7 * len(pages))

    def _drop(m: re.Match[str]) -> str:
        if _PRICE_NEXT_RE.match(text, m.end()):
            return m.group(0)
        return fill if growing or heading and heading.end() <= m.start() + 1 \
            else m.group(0)

    return _LEADER_RE.sub(_drop, text)


def expand_symbols(text: str, lang: str) -> str:
    """Replace meaning-carrying symbols with their spoken words.

    Substitutions are padded with spaces on both sides and the padding is
    collapsed afterwards. That is what keeps ``884×900`` from becoming the
    single unpronounceable token ``884by900``.

    Args:
        text: Text at an early stage of normalization.
        lang: ``"en"`` or ``"fi"``. Any other value returns ``text``
            unchanged, so layer 2 is left to catch what this pass cannot.

    Returns:
        Text with the tabled symbols expanded.
    """
    if not text or lang not in _TIMES_WORDS:
        return text

    idx = 0 if lang == "en" else 1

    text = RULE_LINE_RE.sub("", text)
    if lang == "en":  # Finnish has its own rules for "5 §"
        text = re.sub(r"§§\s*(?=\d)", "sections ", text)
        text = re.sub(r"§\s*(?=\d)", "section ", text)
        # "in" is a word too: "the house he lived in²".
        text = re.sub(r"(?<=\d)\s?in(?=[²³])", " inches", text)
        text = re.sub(r"(?<=inches)([²³])",
                      lambda m: f" {_SHARED_TABLE[m[1]][0]}", text)
    text = _read_powers(text, lang)
    # The old spelling of "etc."; the abbreviations go on from there.
    text = re.sub(r"(?<!\w)&c\b\.?", ("etc.", "jne.")[idx], text)
    text = _HEART_RE.sub(r"\1", _MENU_RE.sub(_menu_step, text))
    for pattern, words in _COMPARISONS:
        text = pattern.sub(f" {words[idx]} ", text)

    dimension_word, times_word = _TIMES_WORDS[lang]
    text = _DIMENSION_RE.sub(f" {dimension_word} ", text)
    text = text.replace(_TIMES, f" {times_word} ")
    text = _MULTIPLIER_RE.sub(_MULTIPLIER_WORDS[lang], text)
    text = _split_digit_capital(text)
    text = _LETTER_DIGIT_RE.sub(" ", text)

    for glyph, words in _SHARED_TABLE.items():
        if glyph in text:
            text = text.replace(glyph, f" {words[idx]} ")

    return _MULTISPACE_RE.sub(" ", text)


def strip_unspeakable(text: str, lang: str = "") -> str:
    """Replace every remaining unpronounceable symbol with a space.

    The final gate. Anything still carrying a Unicode symbol category at
    this point was not claimed by any expansion pass, which means the
    synth would receive a token it cannot phonemize — silently dropped in
    English, an early stop in Finnish. A space is always the safer
    reading, and the dropped glyphs are logged so a codepoint nobody
    anticipated shows up in the run log instead of in the audio.

    Args:
        text: Fully normalized text, straight from a language backend.
        lang: Language code, used only to label the log line.

    Returns:
        Text containing no Unicode symbol codepoints.
    """
    if not text:
        return text

    dropped: dict[str, int] = {}
    out: list[str] = []
    for ch in text:
        category = unicodedata.category(ch)
        if category == "Cf":  # an invisible mark, perhaps inside a word
            dropped[ch] = dropped.get(ch, 0) + 1
        elif ch != "\n" and (category in _UNSPEAKABLE_CATEGORIES
                             or ch in _UNSPEAKABLE_PUNCTUATION):
            dropped[ch] = dropped.get(ch, 0) + 1
            out.append(" ")
        else:
            out.append(ch)

    if not dropped:
        return text

    detail = ", ".join(
        f"U+{ord(ch):04X} {unicodedata.name(ch, '?')} x{n}"
        for ch, n in sorted(dropped.items(), key=lambda kv: -kv[1])
    )
    logger.warning(
        "[normalizer%s] dropped %d unpronounceable symbol(s): %s. "
        "Add a spoken form to src/tts_symbols.py if any of these should "
        "be read aloud.",
        f" {lang}" if lang else "",
        sum(dropped.values()),
        detail,
    )
    return _MULTISPACE_RE.sub(" ", "".join(out))
