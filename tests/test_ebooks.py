"""Tests for ISBN validation and book hierarchy inference in core.ebooks."""

from pathlib import Path

from core.ebooks import (
    _extract_isbn,
    _is_valid_isbn10,
    _is_valid_isbn13,
    infer_book_hierarchy,
)


def test_isbn_validation_and_extraction() -> None:
    assert _is_valid_isbn13("9780306406157") is True
    assert _is_valid_isbn13("9780306406158") is False
    assert _is_valid_isbn10("080442957X") is True
    assert _is_valid_isbn10("0804429579") is False

    assert _extract_isbn("ISBN 978-0-306-40615-7") == "9780306406157"
    assert _extract_isbn("0-8044-2957-x") == "080442957X"
    assert _extract_isbn("urn:uuid:12345678-1234-1234-1234-123456789012") == ""
    assert _extract_isbn("978-0-306-40615-8") == ""


def test_infer_book_hierarchy_part_and_volume(tmp_path: Path) -> None:
    series_dir = tmp_path / "Ascendance of a Bookworm"
    series_dir.mkdir()
    book = series_dir / "Ascendance of a Bookworm Part 2 Vol. 3.epub"
    book.write_bytes(b"")

    hint = infer_book_hierarchy(
        str(book),
        "light_novels/Ascendance of a Bookworm/Ascendance of a Bookworm Part 2 Vol. 3.epub",
        series_mode="auto",
    )
    assert hint["series"] == "Ascendance of a Bookworm"
    assert hint["volume"] == "2.3"
    assert hint["number"] == "3"
    assert hint["sort_order"] == 203.0
    assert "Part 2 Vol. 3" in hint["title"]


def test_infer_book_hierarchy_standard_volume(tmp_path: Path) -> None:
    series_dir = tmp_path / "Spice and Wolf"
    series_dir.mkdir()
    book = series_dir / "Spice and Wolf Vol. 04.epub"
    book.write_bytes(b"")

    hint = infer_book_hierarchy(
        str(book),
        "light_novels/Spice and Wolf/Spice and Wolf Vol. 04.epub",
        series_mode="auto",
    )
    assert hint["series"] == "Spice and Wolf"
    assert hint["volume"] == "4"
    assert hint["sort_order"] == 4.0
