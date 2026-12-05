"""Tests for src/take_scoring.py (docs/FINDINGS.md F-008, F-009)."""

from __future__ import annotations

from src.take_scoring import best_similarity, similarity, words

LINE = "kävin pihalla ja se näytti hyvältä"


def test_words_lowercase_and_drop_punctuation():
    assert words("Kävin pihalla, ja se näytti HYVÄLTÄ!") == LINE.split()


def test_identical_text_scores_one_regardless_of_case_and_punctuation():
    assert similarity("Kävin pihalla, ja se näytti hyvältä.", LINE) == 1.0


def test_dropped_end_scores_lower_than_complete():
    assert similarity(LINE, "kävin pihalla") < similarity(LINE, LINE)


def test_empty_expected_or_heard_scores_zero():
    assert similarity("", LINE) == 0.0
    assert similarity(LINE, "") == 0.0


def test_dialect_heard_as_standard_beats_a_dropped_ending():
    """The recogniser writes dialect in standard form. A complete take must
    still outscore one that lost its last words (F-009)."""
    dialect = "mää meen huomenna kauppaan ja ostan maitoo ja leipää sieltä"
    complete = "minä menen huomenna kauppaan ja ostan maitoa ja leipää sieltä"
    dropped = "minä menen huomenna kauppaan ja ostan"
    assert similarity(dialect, complete) > 0.9
    assert similarity(dialect, complete) - similarity(dialect, dropped) > 0.15


def test_best_similarity_takes_the_closer_of_line_and_gloss():
    heard = "minä menen kotiin"
    assert best_similarity(heard, "mää meen kotiin", "minä menen kotiin") == 1.0
    assert best_similarity(heard, "mää meen kotiin", None) == similarity(
        "mää meen kotiin", heard)
    assert best_similarity(heard) == 0.0
