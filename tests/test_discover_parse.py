"""Tests for E-Hentai query compilation and HTML parsing in pipeline.discover_parse."""

from types import SimpleNamespace

from pipeline.discover_parse import (
    build_queries_from_rule,
    build_search_url,
    compile_filter_jobs,
    compute_f_cats,
    parse_search_html,
)


def _args(**overrides: object) -> SimpleNamespace:
    base = {"all_categories": False, "f_cats": None}
    base.update(overrides)
    return SimpleNamespace(**base)


def test_compute_f_cats_bitmask() -> None:
    cfg = {"filters": {"include_categories": ["Doujinshi", "Manga"]}}
    # Keep bits 2 (Doujinshi) and 4 (Manga) => exclude 1023 ^ 6 = 1017
    assert compute_f_cats(cfg, {}, _args()) == 1017
    assert compute_f_cats(cfg, {}, _args(all_categories=True)) == 0
    assert compute_f_cats(cfg, {}, _args(f_cats=512)) == 512


def test_build_queries_from_rule_or_expansion_and_length_cap() -> None:
    # Single language + multiple required_any stays in one query
    single = build_queries_from_rule(
        req_all=["artist:test artist"],
        req_any=["female:glasses", "maids"],
        req_lang=["language:english"],
        exc_any=["guro", "ai generated"],
    )
    assert len(single) == 1
    q, omitted = single[0]
    assert omitted == 0
    assert 'artist:"test artist$"' in q
    assert "language:english$" in q
    assert "~female:glasses$" in q
    assert "~maids$" in q
    assert "-guro$" in q
    assert '-"ai generated$"' in q

    # Multiple languages + multiple required_any expands into separate queries (EH allows one '~' group)
    multi = build_queries_from_rule(
        req_all=[],
        req_any=["female:glasses", "female:maids", "female:witch"],
        req_lang=["language:english", "language:japanese"],
        exc_any=["very_long_exclude_tag_name_one", "very_long_exclude_tag_name_two"],
        max_len=75,
    )
    assert len(multi) == 2
    assert all(omitted_cnt > 0 for _, omitted_cnt in multi)


def test_compile_filter_jobs_splits_per_category_overrides() -> None:
    cfg = {
        "filters": {
            "include_categories": ["Doujinshi", "Non-H"],
            "require_any_language": ["english"],
            "categories": {
                "Non-H": {"require_any_language": ["english", "speechless"]},
            },
        }
    }
    jobs = compile_filter_jobs(cfg, {}, _args())
    assert len(jobs) == 2
    by_label = {label: (q, fcats) for label, q, fcats, _ in jobs}
    assert "filters:doujinshi" in by_label
    assert "filters:non-h" in by_label
    assert by_label["filters:doujinshi"][1] == 1021  # 1023 ^ 2
    assert by_label["filters:non-h"][1] == 767  # 1023 ^ 256
    assert "~language:speechless$" in by_label["filters:non-h"][0]


def test_build_search_url_and_parse_search_html() -> None:
    url = build_search_url(
        "exhentai",
        "language:english$",
        f_cats=1017,
        only_torrents=True,
        next_cursor="3123456",
    )
    assert url.startswith("https://exhentai.org/?")
    assert "next=3123456" in url
    assert "f_cats=1017" in url
    assert "f_sto=on" in url

    sample_html = """
    <html><body>
      <a href="https://exhentai.org/g/100001/AABBCCDD11/">First</a>
      <a href="https://exhentai.org/g/100001/aabbccdd11/">Duplicate</a>
      <a href="https://e-hentai.org/g/100002/0123456789/">Second</a>
      <a id="unext" href="https://exhentai.org/?next=99999&amp;f_cats=1017">Next</a>
    </body></html>
    """
    entries, next_cur = parse_search_html(sample_html)
    assert entries == [(100001, "aabbccdd11"), (100002, "0123456789")]
    assert next_cur == "99999"
