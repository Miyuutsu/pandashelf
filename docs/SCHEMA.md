# SQLite Schema Reference

All database helpers in `modules/database.py` open connections with `WAL` mode, `busy_timeout = 5000`, and `row_factory = sqlite3.Row`.

---

## 1. `local_library.sqlite` (Desktop UI & Metadata Index)

### `items`
One row per indexed file or gallery folder across all configured libraries.

* **Identity & disk state:** `id`, `library_id`, `series_id`, `rel_path` (UNIQUE, portable `<prefix>/<subpath>`), `name`, `is_dir`, `mtime_ns`, `size_bytes`, `fingerprint` (SHA-1 prefix+tail hash), `media_type` (`comic` | `epub` | `pdf`).
* **Metadata:** `source`, `source_id`, `title`, `alt_title`, `series`, `volume`, `number`, `sort_order`, `category`, `summary`, `publisher`, `isbn`, `language_iso`, `rtl` (`NULL`/`0`/`1`), `age_rating`, `posted` (Unix epoch), `rating` (`0.0–5.0`), `filecount`, `artists_text`, `urls_json`, `extra_json`.
* **Legacy EH columns (kept for backward compatibility):** `gid`, `token`, `title_jpn`, `info_hash`. Prefer `source`/`source_id`/`alt_title`/`urls_json` in new code.

### `item_tags`
Normalized many-to-many tags for each item (`PRIMARY KEY (item_id, full_tag)`).

* Columns: `item_id`, `ns`, `tag`, `full_tag` (`"<ns>:<tag>"`, lowercase).

### `libraries`
Synced from `[[libraries]]` in `pandashelf.toml` via `sync_libraries_table()`.

* Columns: `id`, `slug` (UNIQUE), `name`, `root_dir`, `lib_type`, `series_mode`, `enabled`, `last_scanned`, `external_providers_json`.

### `series`
Grouped series records per library (`UNIQUE(library_id, slug)`).

* Columns: `id`, `library_id`, `slug`, `title`, `sort_title`, `alt_title`, `summary`, `publisher`, `status`, `cover_item_id`, `external_ids_json`, `updated_at`.

### User State Tables

* **`user_favorites` (authoritative for favorites):** `user_id`, `item_id`, `folder_id` (`NULL` = Unsorted), `rel_path`, `fingerprint`, `created_at`.
* **`favorite_folders`:** `id`, `user_id`, `name` (`UNIQUE(user_id, name COLLATE NOCASE)`), `sort_order`, `created_at`.
* **`reading_progress` (authoritative for progress/Continue Reading):** `user_id`, `item_id`, `rel_path`, `page` (**1-based**), `total_pages`, `location`, `progress_pct`, `completed`, `updated_at`.
* **`user_flags` (authoritative for `hidden`; mirrors `favorite` & 0-based `last_page`):** `rel_path` (PK), `favorite`, `hidden`, `last_page` (**0-based**), `fingerprint`.
  * *Note:* Always mutate via `set_user_flag()` in `modules/database.py` and `save_last_pages_batch()` in `modules/library_queries.py` so `user_flags`, `user_favorites`, and `reading_progress` stay synchronized.

### Metadata Support Tables

* **`metadata_locks`:** `entity_type` (`item` | `series`), `entity_id`, `field_name`, `locked_at`. Locked fields are preserved across rescans and batch enrichment.
* **`metadata_cache`:** `provider`, `cache_key`, `payload_json`, `fetched_at` (7-day TTL for external API calls).
* **`app_settings`:** `key`, `value` (one-time migration flags such as `migrated_legacy_eh_v1` and `migrated_user_favorites_v1`).

---

## 2. `state/ledger.sqlite` (Permanent Acquisition Ledger)

### `acquired`
Append-focused permanent record of acquired items, immune to renames and `.cbz` repacking.

* **Columns:** `id`, `source`, `source_id`, `lineage_root`, `info_hash`, `orig_filename`, `orig_size`, `orig_file_count`, `final_path` (UNIQUE), `fingerprint`, `packaged` (`0`/`1`), `package_format` (`cbz` | `cbz_series`), `packaged_at`, `acquired_at`, `notes`.
* **Unique partial index:** `(source, source_id, info_hash)` where `info_hash != ''`. Upsert via `pipeline.state_db.upsert_ledger_record()`.

---

## 3. `state/pipeline.sqlite` (Disposable Operational State)

* **`torrent_files`:** Cached bencode metadata for local `.torrent` files (`path` PK, `mtime_ns`, `fsize`, `valid`, `info_hash`, `name`, `payload_size`, `file_count`, `pool_priority`).
* **`queue_items`:** Active download queue (`info_hash` PK, `gid`, `lineage_root`, `torrent_path`, `target_name`, `target_subdir`, `size_bytes`, `file_count`, `priority`, `is_collision`, `status`, `attempts`, `last_error`, `updated_at`).
  * **Statuses:** `pending`, `downloading`, `completed`, `stalled`, `mismatch`, `invalid`, `skipped`.
* **`api_checks`:** Resumable cache for `check-alive` (`gid` PK, `token`, `status` in `dead` | `found_torrent` | `alive_no_torrent`, `torrents_found`, `checked_at`).
* **`package_jobs`:** Records failed packaging attempts (`rel_path` PK, `real_path`, `stage`, `tmp_path`, `error`, `updated_at`).