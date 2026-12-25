"""Tests for bencode parsing and acquisition ledger upserts in pipeline.state_db."""

import hashlib
from pathlib import Path

from pipeline.state_db import init_ledger_db, parse_torrent_bytes, upsert_ledger_record


def test_parse_torrent_bytes_valid_and_malformed() -> None:
    info_dict = (
        b"d6:lengthi1024e4:name8:test.cbz12:piece lengthi16384e6:pieces20:01234567890123456789e"
    )
    torrent_raw = b"d4:info" + info_dict + b"e"
    expected_hash = hashlib.sha1(info_dict).hexdigest()

    parsed = parse_torrent_bytes(torrent_raw)
    assert parsed is not None
    assert parsed["info_hash"] == expected_hash
    assert parsed["name"] == "test.cbz"

    # Reject deeply nested bencode and negative string lengths without crashing
    assert parse_torrent_bytes(b"l" * 100 + b"e" * 100) is None
    assert parse_torrent_bytes(b"-5:hello") is None


def test_ledger_upsert_handles_hash_conflicts_and_preserves_source(tmp_path: Path) -> None:
    conn = init_ledger_db(tmp_path / "ledger.sqlite")
    try:
        ih = "a" * 40
        upsert_ledger_record(
            conn,
            {
                "source": "ehentai",
                "source_id": "1001",
                "info_hash": ih,
                "orig_filename": "book.zip",
                "orig_size": 1000,
                "final_path": "Completed/book.zip",
            },
        )
        # Re-upserting same (source, source_id, info_hash) under another path merges cleanly
        upsert_ledger_record(
            conn,
            {
                "source": "ehentai",
                "source_id": "1001",
                "info_hash": ih,
                "orig_filename": "book.cbz",
                "orig_size": 1020,
                "final_path": "Completed/book.cbz",
            },
        )
        # Re-upserting with weaker source 'local' keeps authoritative 'ehentai'
        upsert_ledger_record(
            conn,
            {
                "source": "local",
                "source_id": "",
                "info_hash": "",
                "orig_filename": "book.zip",
                "orig_size": 1000,
                "final_path": "Completed/book.zip",
            },
        )
        conn.commit()

        rows = conn.execute(
            "SELECT source, source_id, info_hash, final_path FROM acquired;"
        ).fetchall()
        assert len(rows) == 1
        assert rows[0][0] == "ehentai"
        assert rows[0][1] == "1001"
        assert rows[0][2] == ih
    finally:
        conn.close()
