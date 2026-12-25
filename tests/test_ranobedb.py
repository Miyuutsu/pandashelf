"""Tests for title/author matching heuristics and alias parsing in metadata.ranobedb."""

import pytest

from metadata.ranobedb import authors_overlap, score_title_and_authors, split_aliases


@pytest.mark.parametrize(
    ("local", "cand", "expected"),
    [
        (["Yuu Kamiya"], ["Kamiya, Yuu"], True),
        (["Yuu Kamiya"], ["Reki Kawahara"], False),
        ([], ["Yuu Kamiya"], None),
        (["Yuu Kamiya"], None, None),
    ],
)
def test_authors_overlap(
    local: list[str] | None, cand: list[str] | None, expected: bool | None
) -> None:
    assert authors_overlap(local, cand) is expected


def test_subtitle_prefix_match_and_wrong_author_penalty() -> None:
    query = ["7th Time Loop"]
    cand = ["7th Time Loop: The Villainess Enjoys a Carefree Life"]

    good_score = score_title_and_authors(query, cand, target="series")
    assert good_score >= 0.90

    wrong_author_score = score_title_and_authors(
        query,
        cand,
        local_authors=["Wrong Author"],
        cand_authors=["Touko Amekawa"],
        target="series",
    )
    assert wrong_author_score < 0.72


def test_item_volume_guard_prevents_volume_mismatch() -> None:
    mismatch = score_title_and_authors(
        ["Spice and Wolf Vol. 2"],
        ["Spice and Wolf Vol. 12"],
        target="item",
    )
    assert mismatch <= 0.45

    exact = score_title_and_authors(
        ["Spice and Wolf Vol. 2"],
        ["Spice and Wolf Vol. 2"],
        target="item",
    )
    assert exact >= 0.95


def test_series_target_prefers_series_title_over_single_volume() -> None:
    series_score = score_title_and_authors(
        ["Spice and Wolf"],
        ["Spice and Wolf"],
        target="series",
    )
    volume_score = score_title_and_authors(
        ["Spice and Wolf"],
        ["Spice and Wolf Vol. 1"],
        target="series",
    )
    assert series_score > volume_score


def test_split_aliases_parses_pg_text_array() -> None:
    raw = '{Alias One,"Alias, Two",NULL,"Alias One"}'
    assert split_aliases(raw) == ["Alias One", "Alias, Two"]
