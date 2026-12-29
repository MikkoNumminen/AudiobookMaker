"""Text files and pasted text: line ends, wrapped lines, divided words, signs."""

from __future__ import annotations

import textwrap

import pytest

from src.tts_chunking import split_into_blocks, split_text_into_chunks
from src.tts_normalizer import normalize_text, prepare_raw_text

ENGLISH = [
    "In the spring of 1951 Dr. Harris moved to a small town 12 km north of "
    "the lake. The road was 3.5 m wide and the winter was hard, with -15 °C "
    "on most mornings. He paid $1.5 million for the mill and hired 10 000 men.",
    "By 1960 about 45 % of the people in the town worked there, and World War "
    "II had changed everything. In May 1954 Mr. Lindberg came to see "
    "St. Peter's church, and he left at 6 p.m. and never came back.",
]
FINNISH = [
    "Keväällä 1951 tohtori muutti pieneen kaupunkiin, joka oli 12 km järveltä "
    "pohjoiseen. Tie oli 3,5 m leveä, ja hän maksoi vanhasta myllystä 1,5 "
    "milj. euroa. Hän asui 2. kerroksessa ja tuli töihin 6. joulukuuta klo 7.30.",
    "Vuonna 1960 noin 45 % kaupungin väestä oli siellä töissä, ja II "
    "maailmansota oli muuttanut kaiken. Kuningas Kaarle XII oli käynyt siellä "
    "5. päivänä, ja hinta oli ollut 250 000 euroa.",
]


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
@pytest.mark.parametrize("lang, paragraphs", [("en", ENGLISH), ("fi", FINNISH)])
def test_wrapped_text_is_read_like_unwrapped_text(lang, paragraphs, newline):
    plain = normalize_text("\n\n".join(paragraphs), lang)
    for width in range(50, 100, 3):
        wrapped = "\n\n".join(textwrap.fill(p, width) for p in paragraphs)
        assert normalize_text(wrapped.replace("\n", newline), lang) == plain, width


def test_an_indented_book_without_blank_lines_gets_its_paragraphs():
    paragraphs = [
        "The mill stood by the river and nobody had used it for years, while "
        "the water went on turning the wheel day after day.",
        '"Come in," said the old man, and he opened the door slowly.',
        '"No," said the boy.',
        '"Why not? The road is long and the river is high, and there are at '
        'least 12 miles to go before the night."',
    ] * 4
    text = "\n".join(textwrap.fill(p, 64, initial_indent="    ") for p in paragraphs)
    # Two short remarks in a row may share a paragraph, never a sentence.
    spoken = prepare_raw_text(text)
    assert " ".join(spoken.split()) == " ".join(paragraphs)
    assert all(block.strip()[-1] in '."'
               for block in split_into_blocks(spoken))


def test_one_paragraph_per_line_becomes_paragraphs():
    body = "The mill stood by the river and nobody had used it for years. " * 3
    text = f"Chapter One\nThe Mill\n{body}\n{body}"
    assert len(split_into_blocks(prepare_raw_text(text))) == 4


@pytest.mark.parametrize("text", [
    "Osta:\nmaitoa 2\n500 g jauhoja\nleipää\nkahvia",
    "Rivi 5\n100 ihmistä\nRivi 6\n200 ihmistä",
    "Matti Meikäläinen\nKatu 5\n00100 Helsinki",
    "Contents\nThe Mill ....... 3\nThe River ...... 14\nThe Road ....... 25",
    "The list has all the things you need for a trip:\n"
    "- a warm coat and a pair of good boots for the snow\n"
    "- a map of the area and a compass that really works",
    "The mill stood by the river deep,\nThe miller had gone to sleep,\n"
    "The wheel went round and round all night,\nUntil the morning light.",
])
def test_lines_the_writer_broke_stay(text):
    assert prepare_raw_text(text) == text


def test_a_title_above_a_wrapped_paragraph_stays_a_title():
    text = prepare_raw_text(
        "The Old Mill\nThe mill stood by the river, and nobody had used it for "
        "years,\nwhile the water went on turning the old wheel for 5\nkm.")
    assert text.startswith("The Old Mill\n") and text.endswith("for 5 km.")


@pytest.mark.parametrize("text, joined", [
    ("opetta-\nja", "opettaja"), ("poh-\nja", "pohja"), ("lin-\nja", "linja"),
    ("maanan-\ntai", "maanantai"), ("thous-\nand", "thousand"),
    ("suomen-\nja ruotsinkielinen", "suomen- ja ruotsinkielinen"),
    ("maa-\nja metsätalous", "maa- ja metsätalous"),
    ("short-\nand long-term", "short- and long-term"),
    ("EU-\nmaat", "EU-maat"), ("X-\nray", "X-ray"), ("Tv-\nohjelma", "Tv-ohjelma"),
    ("linja-\nautolla", "linja-autolla"), ("Meri-\nilmasto", "Meri-ilmasto"),
    ("well-\nknown", "well-known"), ("twenty-\nfive", "twenty-five"),
    ("käsit-\ntely", "käsittely"), ("Suoma-\nlainen", "Suomalainen"),
    ("mother-in-\nlaw", "mother-in-law"), ("1200-\nluvulla", "1200-luvulla"),
    ("high-speed trains and a high-\nspeed line",
     "high-speed trains and a high-speed line"),
    ("1939\u00ad1945", "1939-1945"), ("käsit\u00adtely", "käsittely"),
])
def test_words_divided_at_a_line_end(text, joined):
    assert prepare_raw_text(text) == joined


@pytest.mark.parametrize("mark", ["*", "* * *", "=====", "-----", "#"])
def test_a_scene_mark_does_not_move_the_headings(mark):
    raw = prepare_raw_text(f"The Mill\n\nHe left.\n\n{mark}\n\nThe River\n\nShe came.")
    for lang in ("en", "fi"):
        spoken = split_into_blocks(normalize_text(raw, lang))
        assert spoken == ["The Mill.", "He left.", "The River.", "She came."]


@pytest.mark.parametrize("lang, text, spoken", [
    ("en", "p < .05 and p > .05",
     "p less than point zero five and p more than point zero five"),
    ("en", "Mr. & Mrs. Smith came.", "Mister and Misses Smith came."),
    ("en", "50% & 60% of it.", "fifty percent and sixty percent of it."),
    ("en", "C# and F# minor and B♭ major.",
     "C sharp and F sharp minor and B flat major."),
    ("en", "an area of 500 km2", "an area of five hundred kilometers squared"),
    ("en", "1,500 ft² of space",
     "one thousand, five hundred feet squared of space"),
    ("en", "the house he lived in² was sold", "the house he lived in was sold"),
    ("en", "Under § 230 it is safe.",
     "Under section two hundred and thirty it is safe."),
    ("en", "accurate to +/-5 degrees", "accurate to plus or minus five degrees"),
    ("en", "5*3 is 15.", "five times three is fifteen."),
    ("en", "sin² x", "sin squared x"),
    ("en", "wo\u200erd", "word"),
    ("fi", "Prof. & rva tulivat.", "professori ja rva tulivat."),
    ("fi", "Tarkkuus on +/- 5 %.", "Tarkkuus on plus miinus viisi prosenttia."),
    ("fi", "Arvo p < .05 riitti.", "Arvo p alle nolla pilkku nolla viisi riitti."),
    ("fi", "Tilavuus on 3 dm³.", "Tilavuus on kolme kuutiodesimetriä."),
    ("fi", "\uf0b7maksetaan lasku", "maksetaan lasku"),
    ("fi", "vuonna 1950 ha\u0308n",
     "vuonna tuhat yhdeksänsataa viisikymmentä hän"),
])
def test_signs_with_a_meaning_are_read(lang, text, spoken):
    assert normalize_text(text, lang).strip() == spoken


@pytest.mark.parametrize("opening, closing", ["\"\"", "“”", "””", "»»"])
def test_dialogue_is_cut_between_sentences(opening, closing):
    said = [
        f"{opening}I do not think we should go there tonight,{closing} he said.",
        f"{opening}The road is long and the river is high.{closing}",
        f"{opening}Really?{closing} asked the boy.",
        f"{opening}Yes!{closing}", "He sat down by the fire and sighed.",
    ]
    chunks = split_text_into_chunks(" ".join(said * 6), 150)
    assert all(c.rstrip(opening + closing)[-1] in ".!?" for c in chunks)
    assert not any(c.startswith("asked") for c in chunks)


FI_PARAGRAPHS = (
    "Matkustajat saapuivat Tampereelle myöhään illalla. Rautatieasemalla heitä "
    "odotti Kalle Nieminen, joka oli järjestänyt kuljetuksen Hämeenlinnaan asti. "
    "Matka kesti noin kolme tuntia, eikä kukaan valittanut.",
    "Rakennustöiden arvioitiin maksavan 1 250 000 euroa. Kustannukset kuitenkin "
    "ylittyivät, koska perustukset jouduttiin tekemään uudelleen. Lopullinen "
    "hinta oli paljon suurempi, ja velkaa maksettiin pitkään.",
)


@pytest.mark.parametrize("gap", ["\n", "\n\n"])
@pytest.mark.parametrize("width", [62, 66, 70])
def test_a_divided_word_does_not_stop_the_joining(gap, width):
    """One divided word made a line of two, and no other line was joined."""
    def wrapped(paragraph: str) -> str:
        lines, line = [], ""
        for word in paragraph.split():
            if len(line) + len(word) + 1 > width:
                room = width - len(line) - 2
                if len(word) > 8 and room > 3:  # divide it
                    lines.append(f"{line} {word[:room]}-")
                    line = word[room:]
                    continue
                lines.append(line)
                line = word
            else:
                line = f"{line} {word}".strip()
        return "\n".join([*lines, line])

    text = gap.join(map(wrapped, FI_PARAGRAPHS))
    assert "-\n" in text
    prepared = prepare_raw_text(text)
    assert prepared.split() == " ".join(FI_PARAGRAPHS).split()
    assert len(prepared.split("\n\n")) == 2 or gap == "\n"
    assert all(line.rstrip()[-1] == "." for line in prepared.split("\n") if line)
    assert prepare_raw_text(prepared) == prepared


@pytest.mark.parametrize("written, language, number", [
    ("He waited.... 5, he said.", "en", "five"),
    ("Hän odotti.... 5, sanoi hän.", "fi", "viisi"),
    ("Hän odotti.... 5! Sitten hän lähti.", "fi", "viisi"),
])
def test_a_number_after_four_dots_is_read_when_the_sentence_goes_on(
        written, language, number):
    assert number in normalize_text(written, language)


def test_joined_rows_of_contents_lose_their_page_numbers():
    spoken = normalize_text(
        "Contents\nThe Mill ............ 3. The Bridge ............ 14.", "en")
    assert "three" not in spoken and "fourteen" not in spoken


def test_short_lines_of_dialogue_stay_paragraphs():
    said = ["Tule tänne, sanoi äiti", "En tule", "Hän nousi ja avasi oven",
            "Kello löi kuusi", "Ulkona satoi"]
    lines = said * 8 + [" ".join(FI_PARAGRAPHS)] + said * 8
    assert len(split_into_blocks(prepare_raw_text("\n".join(lines)))) == 81


def test_uneven_lines_are_not_cut_inside_a_sentence():
    """Pasted from a PDF viewer: a line may break before a name."""
    text = (
        "In the evening the whole family sat by the fire, and when the\n"
        "clock struck nine my brother went out to the yard to look for\n"
        "Thomas. Nobody had seen him since the morning, although\n"
        "Anna believed that he was only asleep somewhere in the old barn by\n"
        "the river. Then I went to the kitchen, where\n"
        "Maria was making coffee and the dog slept under the table as\n"
        "usual. It was a quiet night.")
    spoken = normalize_text(text, "en")
    assert "although Anna" in spoken.replace("\n", " ")
    assert "for Thomas" in spoken.replace("\n", " ")
