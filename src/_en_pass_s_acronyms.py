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
# a chapter or as a speaker's name. Real acronyms (US, IT, WHO, SAT) are left
# out on purpose.
_ORDINARY_WORDS = frozenset("""
a about above act after again all alone also always am an and angry any are
as ask at away back bad be bed been best big black blood blue book both boy
but by call came can car care child city close cold come cry dad dark day
dead dear death did die do does dog don door down drink drive each earth eat
eight end ends enter epic even ever every exit eye eyes face fact fall far
fast father fear few fifth fight final find fire first five fly food for four
free from full game gave get girl give go god gone good got great green had
half hand hard has hate have he head hear heart hell hello help her here hey
hide high him his hit hold home hope hot hour house how idea if in into is
its joy june july just keep kill king know land last late law leave left less
let lie life light like line list little live long look lord lose loss lost
love low mad made make man many march may me mean men mind mine miss money
month moon more most mother mouth move much must my name near never new news
next nice night nine no noon nor not note notes nothing now of off oh okay old
on once one only onto open or other our out over own page pain part party past
peace place plan play poor power pray press push put queen quick quiet quit
rain read real red rest rich right river road room run sad safe said sale same
save saw say sea see self sell send seven shall she shoot short shot should
show shut side sign sin sir sit six sleep slow small snow so some son song
soon sorry soul sound south north east west speak stand star start stay still
stone stop story such sun sure take talk tell ten test than thank that the
their them then there these they thing think third this those three time tiny
to today told too took town tree true truth try turn two uncle under until up
upon use very voice wait wake walk wall want war was watch water way we week
well went were wet what when where which while white whole whose why wide wife
wild will wind wine wish with woman women wood word words work world worst
would write wrong year yes yet you young your
adam alice anna anne ben bob david emma frank grace harry henry jack james
jane john kate laura lucy luke mark mary max mike nick paul peter romeo rose
ruth sam sarah simon susan tom
""".upper().split())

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
            j = i
            while j < n and _is_allcaps_neighbor(tokens[j][2]):
                j += 1
            # Run is tokens[i..j-1]; length = j - i.
            if j - i >= 3:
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
                and any(len(w) > 5 or w in _ORDINARY_WORDS
                        for w in re.findall(r"[A-Z]+", line))):
            spans.append((m.start(), m.end()))
    return spans


def _in_heading_run(spans: list[tuple[int, int]], start: int, end: int) -> bool:
    for s, e in spans:
        if s <= start and end <= e:
            return True
    return False


def _pass_s_acronyms(text: str) -> str:
    """Spell out ALL-CAPS acronyms letter-by-letter.

    See module docstring for rules.
    """
    if not text:
        return text

    heading_spans = _heading_run_spans(text) + _capital_line_spans(text)
    whitelist = _load_whitelist()

    def _sub(m: re.Match[str]) -> str:
        tok = m.group(0)
        # Whitelist: pronounceable acronyms stay as single word.
        if tok in whitelist or tok in _ORDINARY_WORDS:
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
