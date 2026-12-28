"""Pass S — acronym handling for the English TTS normalizer.

Spells out ALL-CAPS tokens letter-by-letter so the TTS engine says
"F B I" instead of trying to pronounce "FBI" as a word. A small
whitelist of pronounceable acronyms (NASA, NATO, LASER, ...) is left
alone because they are read as words in normal speech.

Rules:
    * Only tokens of 2-5 A-Z letters are considered.
    * Whitelist entries stay as-is.
    * Ordinary words in capitals ("THE END", "It was NOT my fault") stay,
      and so does every word of a line written in capitals.
    * Single letters (A, I) are not touched (regex won't match anyway).
    * If a token sits in the middle of a run of 3+ consecutive
      ALL-CAPS tokens, it is treated as part of a heading and left
      alone.
    * Already-spaced letter sequences (e.g. "F B I") never match the
      2-5 letter pattern in the first place, so they pass through.

The function is idempotent: once a token becomes "F B I", the
individual letters are single characters and no longer match the
2-5 letter token pattern.
"""

from __future__ import annotations

import functools
import re

__all__ = ["_pass_s_acronyms"]


# Pronounceable acronyms that should stay as a single word. The list
# lives in data/en_acronym_whitelist.yaml so non-developers can extend it.
@functools.lru_cache(maxsize=1)
def _load_whitelist() -> frozenset[str]:
    from src._yaml_data import load_yaml
    raw = load_yaml("en_acronym_whitelist") or []
    return frozenset(str(w) for w in raw)

# Words that authors put in capitals for stress, in headings, at the start of
# a chapter or as a speaker's name. Those that are also said letter by letter
# (US, IT, WHO, SAT) are left out of data/en_common_words.yaml on purpose.
@functools.lru_cache(maxsize=1)
def _ordinary_words() -> frozenset[str]:
    from src._yaml_data import load_yaml
    raw = load_yaml("en_common_words") or {}
    return frozenset(" ".join(map(str, raw.values())).upper().split())


# "IT WAS late", "LEAVE US alone", "WHO IS there?": the word beside them says
# that these are words.
_IT_AFTER_RE = re.compile(
    r"\s(?:WAS|IS|HAD|HAS|DID|DOES|WILL|WOULD|CAN|COULD|MAY|MIGHT|MUST|SAID|MADE"
    r"|GOT|TOOK|CAME|WENT|SEEMS|SEEMED|FELT|ALL|ISN|WASN|DOESN|DIDN|WON|JUST)\b")
_VERB_BEFORE = (
    r"(?:LEAVE|LET|GIVE|GAVE|TELL|TOLD|HELP|SAVE|TAKE|TOOK|WANT|NEED|LOVE|HATE"
    r"|MAKE|MADE|PUT|GET|GOT|SEE|SAW|SHOW|KEEP|FOR|OF|TO|WITH|AT|FROM|ABOUT|AND"
    r"|IF|AS|BUT|THAT|KILL|KILLED|KNOW|KNEW)")
_US_BEFORE_RE = re.compile(rf"\b{_VERB_BEFORE}\s$")
_IT_BEFORE_RE = re.compile(
    rf"\b(?:{_VERB_BEFORE}|STOP|DO|DID|DONE|IS|WAS|LIKE|BUY|SAY|SAID|FIND|FOUND"
    r"|FIX|DROP|HOLD|USE|MEAN|ON|IN|BY|OFF|OUT)\s$")
_WHO_AFTER_RE = re.compile(
    r"\s(?:IS|WAS|ARE|WERE|DID|DO|DOES|SAID|HAS|HAD|WILL|WOULD|CAN|COULD|THE|ELSE"
    r"|KNOWS|KNEW|CARES|AM)\b")

# Number words that the earlier passes have put into a line of capitals.
_NUMBER_WORD_RE = re.compile(
    r"\b(?:zero|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve"
    r"|(?:thir|four|fif|six|seven|eigh|nine)teen|(?:twen|thir|for|fif|six|seven"
    r"|eigh|nine)t(?:y|ies)|hundreds?|thousand|and|the|of|to|oh|point|o'clock"
    r"|first|second|third|[a-z]+th)\b")

# 2-5 uppercase letters, bounded by word boundaries.
_TOKEN_RE = re.compile(r"\b[A-Z]{2,5}\b")

# Used for the heading-run heuristic: a whitespace-separated token that
# is entirely uppercase letters (any length >= 2).
_ALLCAPS_NEIGHBOR_RE = re.compile(r"^[A-Z]{2,}$")


def _is_allcaps_neighbor(tok: str) -> bool:
    """Return True if ``tok`` looks like another ALL-CAPS word."""
    if not tok:
        return False
    # Strip trailing punctuation so "CHAPTER," still counts.
    stripped = tok.strip(".,:;!?\"'()[]{}")
    return bool(_ALLCAPS_NEIGHBOR_RE.match(stripped))


def _heading_run_spans(text: str) -> list[tuple[int, int]]:
    """Return (start, end) spans for any run of 3+ consecutive
    ALL-CAPS (length >= 2) whitespace-separated tokens."""
    spans: list[tuple[int, int]] = []
    # Find all whitespace-separated tokens with their positions.
    tokens: list[tuple[int, int, str]] = []
    for m in re.finditer(r"\S+", text):
        tokens.append((m.start(), m.end(), m.group(0)))

    i = 0
    n = len(tokens)
    while i < n:
        if _is_allcaps_neighbor(tokens[i][2]):
            j, words = i, 0
            # "A" and "I" do not end a run, but do not make one either.
            while j < n and (tokens[j][2] in {"A", "I"}
                             or _is_allcaps_neighbor(tokens[j][2])):
                words += tokens[j][2] not in {"A", "I"}
                j += 1
            if words >= 3:
                spans.append((tokens[i][0], tokens[j - 1][1]))
            i = j
        else:
            i += 1
    return spans


def _capital_line_spans(text: str) -> list[tuple[int, int]]:
    """Return the spans of lines that are written in capitals throughout."""
    spans: list[tuple[int, int]] = []
    for m in re.finditer(r"[^\n]+", text):
        line = _NUMBER_WORD_RE.sub("", m.group(0))
        if (len(re.findall(r"\b[A-Z]{2,}\b", line)) >= 2
                and not re.search(r"[a-z]", line)
                and any(len(w) > 5 or w in _ordinary_words()
                        for w in re.findall(r"[A-Z]+", line))):
            spans.append((m.start(), m.end()))
    return spans


def _in_heading_run(spans: list[tuple[int, int]], start: int, end: int) -> bool:
    for s, e in spans:
        if s <= start and end <= e:
            return True
    return False


def _is_pronoun(token: str, before: str, after: str) -> bool:
    if token == "IT":
        return bool(_IT_AFTER_RE.match(after) or _IT_BEFORE_RE.search(before))
    if token == "US":
        return bool(_US_BEFORE_RE.search(before)
                    and not re.match(r"\s[A-Z]{2}", after))
    return token == "WHO" and bool(_WHO_AFTER_RE.match(after))


def _pass_s_acronyms(text: str) -> str:
    """Spell out ALL-CAPS acronyms letter-by-letter.

    See module docstring for rules.
    """
    if not text:
        return text

    heading_spans = _heading_run_spans(text) + _capital_line_spans(text)
    whitelist = _load_whitelist()
    ordinary = _ordinary_words()

    def _sub(m: re.Match[str]) -> str:
        tok = m.group(0)
        # Whitelist: pronounceable acronyms stay as single word.
        if tok in whitelist or tok in ordinary or _is_pronoun(
                tok, text[max(0, m.start() - 9):m.start()],
                text[m.end():m.end() + 9]):
            return tok
        # "DON'T", "YOU'RE"
        if re.match(r"'[A-Z]", text[m.end():m.end() + 2]) or re.search(
                r"[A-Z]'$", text[max(0, m.start() - 2):m.start()]):
            return tok
        # Heading run: leave alone if token is inside a 3+ ALL-CAPS run.
        if _in_heading_run(heading_spans, m.start(), m.end()):
            return tok
        # Spell letter-by-letter.
        return " ".join(tok)

    return _TOKEN_RE.sub(_sub, text)
