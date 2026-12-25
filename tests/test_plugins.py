"""Tests for ComicInfo.xml round-trips and sidecar metadata parsers."""

from core.providers import MetadataRecord
from pipeline.package import build_comicinfo_xml
from plugins.comicinfo import parse_comicinfo_xml
from plugins.sidecar import _parse_gallery_dl_json, _parse_galleryinfo_txt


def test_comicinfo_build_and_parse_roundtrip() -> None:
    rec = MetadataRecord(
        source="ehentai",
        source_id="123456",
        title="Sample Doujin",
        alt_title="サンプル同人",
        series="Sample Series",
        category="Doujinshi",
        summary="Short description.",
        language_iso="en",
        rtl=True,
        posted=1704067200,  # 2024-01-01T00:00:00Z
        rating=4.5,
        page_count=32,
        age_rating="Adults Only 18+",
        urls=["https://e-hentai.org/g/123456/abcdef0123/"],
        tags={
            ("artist", "kuro"),
            ("group", "circle alpha"),
            ("character", "alice"),
            ("female", "glasses"),
        },
    )

    xml_bytes = build_comicinfo_xml(rec, fallback_title="Fallback", volume="2", number="2")
    parsed = parse_comicinfo_xml(xml_bytes)
    assert parsed is not None
    assert parsed.source == "ehentai"
    assert parsed.source_id == "123456"
    assert parsed.title == "Sample Doujin"
    assert parsed.alt_title == "サンプル同人"
    assert parsed.series == "Sample Series"
    assert parsed.volume == "2"
    assert parsed.rtl is True
    assert parsed.rating == 4.5
    assert parsed.page_count == 32
    assert ("artist", "kuro") in parsed.tags
    assert ("group", "circle alpha") in parsed.tags
    assert ("female", "glasses") in parsed.tags


def test_comicinfo_fallback_title_gtin_and_rating_clamp() -> None:
    raw_xml = b"""<?xml version="1.0" encoding="utf-8"?>
    <ComicInfo>
      <Series>Example Manga</Series>
      <Volume>3</Volume>
      <Publisher>Seven Seas</Publisher>
      <GTIN>978-0-306-40615-7</GTIN>
      <CommunityRating>9.9</CommunityRating>
      <Manga>yesandrighttoleft</Manga>
    </ComicInfo>
    """
    parsed = parse_comicinfo_xml(raw_xml)
    assert parsed is not None
    assert parsed.title == "Example Manga Vol. 3"
    assert parsed.series == "Example Manga"
    assert parsed.publisher == "Seven Seas"
    assert parsed.isbn == "9780306406157"
    assert parsed.rating == 5.0
    assert parsed.rtl is True


def test_sidecar_galleryinfo_txt_parses_eh_source() -> None:
    txt = "\n".join(
        [
            "Title:       Test Gallery",
            "Upload Time: 2024-06-15 12:30",
            "Uploaded By: uploader1",
            "Category:    Doujinshi",
            "Source:      https://exhentai.org/g/987654/0123456789/",
            "Tags:        artist:foo, female:witch, language:english",
            "",
            "Uploader's Comments:",
            "Hello world",
        ]
    )
    rec = _parse_galleryinfo_txt(txt)
    assert rec is not None
    assert rec.source == "ehentai"
    assert rec.source_id == "987654"
    assert rec.extra["gid"] == 987654
    assert rec.extra["token"] == "0123456789"
    assert rec.title == "Test Gallery"
    assert rec.summary == "Hello world"
    assert ("artist", "foo") in rec.tags


def test_sidecar_gallery_dl_json_normalizes_ehentai() -> None:
    data = {
        "category": "exhentai",
        "gallery_id": 555123,
        "gallery_token": "ABCDEF1234",
        "title": "Gallery DL Test",
        "gallery_category": "Manga",
        "date": "2024-01-01T00:00:00",
        "tags": ["artist:bar", "language:english"],
        "count": 24,
    }
    rec = _parse_gallery_dl_json(data)
    assert rec is not None
    assert rec.source == "ehentai"
    assert rec.source_id == "555123"
    assert rec.extra["gid"] == 555123
    assert rec.extra["token"] == "abcdef1234"
    assert rec.page_count == 24
    assert rec.posted == 1704067200
