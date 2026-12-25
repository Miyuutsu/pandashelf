"""Tests for pipeline.filters.GalleryFilter and tag collection."""

from pipeline.filters import GalleryFilter, collect_gallery_tags


def _gal(gid: int = 1, category: str = "Doujinshi", **extra: object) -> dict[str, object]:
    return {"gid": gid, "category": category, "expunged": 0, "removed": 0, **extra}


def test_category_and_status_filters() -> None:
    gf = GalleryFilter({"include_categories": ["Doujinshi", "Manga"], "exclude_gids": [42]})

    ok, _ = gf.evaluate(_gal(1, "Doujinshi"), set())
    assert ok is True

    ok, reason = gf.evaluate(_gal(2, "Cosplay"), set())
    assert not ok and reason == "excluded_category:Cosplay"

    ok, reason = gf.evaluate(_gal(42, "Manga"), set())
    assert not ok and reason == "excluded_gid"

    ok, reason = gf.evaluate(_gal(3, "Manga", expunged=1), set())
    assert not ok and reason == "gallery_expunged"


def test_tag_and_language_rules_with_case_normalization() -> None:
    gf = GalleryFilter(
        {
            "required_any_tags": ["female:glasses", "maids"],
            "required_all_tags": ["artist:test artist"],
            "exclude_any_tags": ["guro"],
            "exclude_all_tags": [["female:yuri", "male:yaoi"]],
            "require_any_language": ["english"],
        }
    )

    good_tags = {"Artist:Test Artist", "Female:Glasses", "Language:English"}
    assert gf.evaluate(_gal(10), good_tags) == (True, "ok")

    # Missing required language
    ok, reason = gf.evaluate(_gal(11), {"artist:test artist", "female:glasses"})
    assert not ok and reason.startswith("lang_fail:")

    # Bare exclude matches any namespace
    ok, reason = gf.evaluate(_gal(12), good_tags | {"other:guro"})
    assert not ok and reason == "excluded_any_tag"

    # AND-group exclude triggers only when every tag in the group is present
    ok, _ = gf.evaluate(_gal(13), good_tags | {"female:yuri"})
    assert ok is True
    ok, reason = gf.evaluate(_gal(14), good_tags | {"female:yuri", "male:yaoi"})
    assert not ok and reason == "excluded_all_tags"


def test_per_category_override_inherits_and_overrides() -> None:
    gf = GalleryFilter(
        {
            "include_categories": ["Doujinshi", "Non-H"],
            "require_any_language": ["english"],
            "exclude_any_tags": ["ai generated"],
            "categories": {
                "Non-H": {
                    "require_any_language": ["english", "speechless"],
                }
            },
        }
    )

    # Doujinshi rejects speechless; Non-H allows it while still inheriting exclude_any_tags
    ok, _ = gf.evaluate(_gal(1, "Doujinshi"), {"language:speechless"})
    assert not ok

    ok, _ = gf.evaluate(_gal(2, "Non-H"), {"language:speechless"})
    assert ok is True

    ok, reason = gf.evaluate(_gal(3, "Non-H"), {"language:speechless", "other:ai generated"})
    assert not ok and reason == "excluded_any_tag"


def test_collect_gallery_tags_merges_relational_and_columns() -> None:
    gdict = _gal(1, artist="['Artist A']", language="['english', 'translated']")
    tags = collect_gallery_tags(gdict, {"female:witch"})
    assert {"artist:artist a", "language:english", "language:translated", "female:witch"} <= tags
