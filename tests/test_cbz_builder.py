"""Tests for CBZ creation, tail-append, verification, and classification in pipeline.cbz_builder."""

import zipfile
from pathlib import Path

from core.providers import MetadataRecord
from pipeline.cbz_builder import (
    build_comicinfo_xml,
    classify_item,
    has_comicinfo,
    pack_dir_to_cbz,
    package_zip_file,
    verify_cbz,
)


def test_pack_dir_to_cbz_sorts_naturally_and_verifies(tmp_path: Path) -> None:
    src = tmp_path / "gallery_dir"
    src.mkdir()
    (src / "10.jpg").write_bytes(b"img10")
    (src / "2.jpg").write_bytes(b"img2")
    (src / "1.jpg").write_bytes(b"img1")

    xml_bytes = build_comicinfo_xml(
        MetadataRecord(source="local", title="Test Book"), fallback_title="Fallback"
    )
    out_cbz = tmp_path / "out.cbz"
    media_cnt = pack_dir_to_cbz(str(src), str(out_cbz), xml_bytes)

    assert media_cnt == 3
    assert has_comicinfo(str(out_cbz)) is True
    assert verify_cbz(str(out_cbz), check_crc=True) == (True, "ok")

    with zipfile.ZipFile(out_cbz, "r") as zf:
        assert zf.namelist() == ["1.jpg", "2.jpg", "10.jpg", "ComicInfo.xml"]


def test_package_zip_file_append_then_force_replace(tmp_path: Path) -> None:
    src_zip = tmp_path / "sample.zip"
    dst_cbz = tmp_path / "sample.cbz"
    tmp_cbz = tmp_path / "sample.cbz.tmp"

    with zipfile.ZipFile(src_zip, "w") as zf:
        zf.writestr("01.png", b"fake-png-bytes")

    xml_v1 = build_comicinfo_xml(MetadataRecord(title="First Title"), fallback_title="Fallback")
    result_path = package_zip_file(
        str(src_zip),
        str(src_zip),
        str(dst_cbz),
        str(tmp_cbz),
        xml_v1,
        zip_mode="append",
        repack_comp=zipfile.ZIP_STORED,
        verify_crc=True,
        force=False,
    )
    assert result_path == str(dst_cbz)
    assert not src_zip.exists()
    assert dst_cbz.is_file()
    assert verify_cbz(str(dst_cbz), check_crc=True) == (True, "ok")

    # Force-replace overwrites existing ComicInfo.xml via staged rewrite
    xml_v2 = build_comicinfo_xml(MetadataRecord(title="Updated Title"), fallback_title="Fallback")
    package_zip_file(
        str(dst_cbz),
        str(dst_cbz),
        str(dst_cbz),
        str(tmp_cbz),
        xml_v2,
        zip_mode="append",
        repack_comp=zipfile.ZIP_STORED,
        verify_crc=True,
        force=True,
    )
    assert verify_cbz(str(dst_cbz), check_crc=True) == (True, "ok")
    with zipfile.ZipFile(dst_cbz, "r") as zf:
        assert b"<Title>Updated Title</Title>" in zf.read("ComicInfo.xml")


def test_classify_item_kinds(tmp_path: Path) -> None:
    flat_dir = tmp_path / "flat"
    flat_dir.mkdir()
    (flat_dir / "01.jpg").write_bytes(b"x")
    assert classify_item(str(flat_dir), True) == ("dir_flat", [])

    multi_dir = tmp_path / "multi"
    multi_dir.mkdir()
    sub_zip = multi_dir / "vol1.zip"
    with zipfile.ZipFile(sub_zip, "w") as zf:
        zf.writestr("01.jpg", b"x")
    kind, subs = classify_item(str(multi_dir), True)
    assert kind == "dir_multi"
    assert subs == [str(sub_zip)]

    assert classify_item(str(sub_zip), False) == ("zip", [])

    txt = tmp_path / "readme.txt"
    txt.write_text("hi", encoding="utf-8")
    assert classify_item(str(txt), False) == ("unsupported", [])
