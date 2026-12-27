# Implementation Plan: Immutable WebP Thumbnail Packs, Unified Cache & Derived-Data Health Maintenance

## 1. Scope (Goals & Non-Goals)

### Goal
Replace folder-coupled SQLite JPEG thumbnail packages (`folders.thumbs_db_msg_id` / `local_thumbs.db`) with immutable, uncompressed binary WebP (`quality=75`, <= 1 MB) thumbnail packs tracked in `main_db` (`thumb_packs` table + `files.thumb_pack_msg_id`, `thumb_offset`, `thumb_length`) with lazy >50% dead-space compaction triggered immediately on deletions/overwrites; unify local thumbnail caching inside `PreviewCacheManager` (`local_previews.db` `thumbnail_cache` BLOB table, independent 200 MB disk quota, 50 MB in-memory LRU); and introduce an independent `core_app/application/health/` maintenance subsystem with tiered scheduling, dynamic client leasing (up to 2 worker bots + main user account), reactive block-until-repaired triggers, disguised-extension (`non_media`) classification, atomic JSON checkpointing (`health_state.json`), and a dedicated rotating log (`health.json.log`).

### Non-Goals
- Do **not** modify `file/user_data/` runtime files, `.env`, or upgrade third-party dependencies in `pyproject.toml` / `uv.lock`.
- Do **not** alter `v2` minimum compatibility floor (`MIN_SUPPORTED_DATA_VERSION = 2`), 64-bit global message ID encoding, AES-256-GCM encryption primitives, or `share_db` / `forward_db` schemas.
- Do **not** embed ongoing health checks, backfills, or compaction logic inside `core_app/migrations/`; `core_app/migrations/` remains strictly limited to schema migrations and backward-compatible read/import hooks.
- Do **not** redesign frontend grid/list UI layouts, hover preview CSS, or QWebChannel slot names (`get_thumbnail_urls`, `get_thumbnails`, `refresh_video_thumbnail` signatures remain backward-compatible).
- Do **not** add UI controls or i18n keys for health maintenance settings in this change (background/automatic operation only).

---

## 2. Impact Scope & Modification List (File-by-File Plan)

Execute strictly in the order listed below.

### Phase A: Binary Pack Codec, WebP Encoding & Schema Migrations

1. `core_app/application/file_system/thumbnail/pack_codec.py` (`Add`)
- **Dependencies**: None
- **Target Location**: `NEW` module exporting:
  - `PACK_MAGIC: bytes = b"TDTP"`
  - `PACK_FORMAT_VERSION: int = 1`
  - `MAX_PACK_BYTES: int = 1 * 1024 * 1024`
  - `PACK_HEADER_STRUCT = struct.Struct("<4sHHI")` (12 bytes: `magic[4]`, `version: uint16`, `flags: uint16`, `entry_count: uint32`)
  - `PACK_DIR_ENTRY_STRUCT = struct.Struct("<QII")` (16 bytes per entry: `file_id: uint64`, `offset: uint32`, `length: uint32`)
  - `@dataclass(frozen=True) class PackEntrySpan: file_id: int; offset: int; length: int`
  - `@dataclass(frozen=True) class BuiltPack: payload: bytes; pack_hash: str; spans: dict[int, PackEntrySpan]; total_entries: int; total_bytes: int`
  - `def encode_pack(entries: Mapping[int, bytes]) -> BuiltPack`
  - `def slice_packs(entries: Mapping[int, bytes], max_pack_bytes: int = MAX_PACK_BYTES) -> list[BuiltPack]`
  - `def decode_pack_directory(payload: bytes) -> dict[int, PackEntrySpan]`
  - `def decode_pack_all(payload: bytes) -> dict[int, bytes]`
  - `def extract_pack_slice(payload: bytes, offset: int, length: int) -> bytes`
  - `def validate_thumbnail_bytes(data: bytes) -> bool`
  - `def classify_media_decode_failure(raw_prefix: bytes, ext: str, exc: Optional[BaseException] = None) -> bool`
- **Modification Details**:
  - Layout: `[12B header][16B * N directory sorted by file_id ascending][concatenated raw WebP payloads, no extra compression]`. Every `offset` is an absolute byte offset from byte 0 of `payload`.
  - `slice_packs` deterministically iterates `sorted(entries.items())`, packing entries until adding the next entry (`16 + len(blob)`) would exceed `max_pack_bytes` (1 MB); a single entry larger than `max_pack_bytes - 28` is still placed alone in its own pack so no valid thumbnail is dropped.
  - `pack_hash` is computed via `crypto_handler.hash_bytes(payload)`.
  - `decode_pack_directory` validates `len(payload) >= 12`, `magic == b"TDTP"`, `version == 1`, `data_start = 12 + 16 * entry_count <= len(payload)`, and for every entry `offset >= data_start`, `length > 0`, `offset + length <= len(payload)`, and non-overlapping monotonically increasing spans. Raise `ValueError` on any violation.
  - `validate_thumbnail_bytes(data)` verifies non-empty bytes with valid WebP (`RIFF....WEBP`) or legacy JPEG (`\xff\xd8\xff`) magic AND verifies decode via `PIL.Image.open(io.BytesIO(data)).verify()`.
  - `classify_media_decode_failure(raw_prefix, ext, exc)` returns `True` (terminal `non_media`) when `raw_prefix` is non-empty and matches known non-media magic (plain ASCII/UTF-8 text without NUL bytes, ZIP `PK\x03\x04`, PDF `%PDF-`, ELF `\x7fELF`, PE `MZ`) or `isinstance(exc, PIL.UnidentifiedImageError)`; returns `False` for empty data or I/O/network exceptions.
- **Do Not Change**: None (`NEW`).
- **Edge Cases**: Empty `entries` returns `[]` from `slice_packs` and raises `ValueError` in `encode_pack`; negative/zero `file_id` raises `ValueError`; truncated header/directory or out-of-bounds `offset + length` raises `ValueError`.

2. `core_app/migrations/schema_migrations.py` (`Modify`)
- **Dependencies**: Step 1
- **Target Location**:
  - `NEW` `def _migrate_main_add_thumb_packs(cursor: sqlite3.Cursor) -> None`
  - `MAIN_DB_MIGRATIONS: Tuple[SchemaMigration, ...]` (lines 28–39)
- **Modification Details**:
  - Append `SchemaMigration(version=5, name="main_add_thumb_packs", apply=_migrate_main_add_thumb_packs)` to `MAIN_DB_MIGRATIONS`.
  - `_migrate_main_add_thumb_packs` idempotently:
    1. Creates `thumb_packs` table:
       ```sql
       CREATE TABLE IF NOT EXISTS thumb_packs (
           msg_id INTEGER PRIMARY KEY,
           pack_hash TEXT NOT NULL,
           total_entries INTEGER NOT NULL,
           total_bytes INTEGER NOT NULL,
           created_at REAL NOT NULL
       )
       ```
    2. Checks `PRAGMA table_info(files)` and adds missing columns: `thumb_pack_msg_id INTEGER DEFAULT NULL`, `thumb_offset INTEGER DEFAULT NULL`, `thumb_length INTEGER DEFAULT NULL`.
    3. Creates partial index `CREATE INDEX IF NOT EXISTS idx_files_thumb_pack ON files(thumb_pack_msg_id) WHERE thumb_pack_msg_id IS NOT NULL`.
- **Do Not Change**: Existing migrations `version=3` (`main_add_files_forward_key`), `version=4` (`main_add_files_preview_ver`), and `TRANSFER_DB_MIGRATIONS`. Keep `folders.thumbs_db_msg_id`, `folders.thumbs_db_hash`, and `files.thumb_src_folder_id` columns intact for `v2` snapshot compatibility.
- **Edge Cases**: Must remain fully idempotent when executed against fresh DBs (where `_create_tables` already creates the columns/table) and upgraded `v2` snapshots.

3. `core_app/infrastructure/database/main_db/database.py` (`Modify`)
- **Dependencies**: Step 2
- **Target Location**: `DatabaseConnection._create_tables(self)` (lines 61–168)
- **Modification Details**:
  - Add `thumb_pack_msg_id INTEGER DEFAULT NULL`, `thumb_offset INTEGER DEFAULT NULL`, `thumb_length INTEGER DEFAULT NULL` to the `CREATE TABLE IF NOT EXISTS files (...)` DDL (lines 83–96).
  - Add `CREATE TABLE IF NOT EXISTS thumb_packs (...)` matching Step 2 before `migrate_main_db(cursor)`.
  - Add `CREATE INDEX IF NOT EXISTS idx_files_thumb_pack ON files(thumb_pack_msg_id) WHERE thumb_pack_msg_id IS NOT NULL;` alongside existing index creation (lines 147–154).
- **Do Not Change**: Singleton `__new__`, WAL `TransactionLogger`, FTS5 `search_index`, `_seed_default_data`, and `_create_triggers`.
- **Edge Cases**: `InMemorySqliteMixin` snapshot replay of older `v2` DBs runs `migrate_main_db(cursor)` so missing columns/tables are added transparently.

4. `core_app/migrations/thumbnail_compat.py`, `core_app/migrations/__init__.py`, and `core_app/migrations/README.md` (`Modify`)
- **Dependencies**: Step 1, Step 2
- **Target Location**:
  - `core_app/migrations/thumbnail_compat.py`:
    - `NEW` `def read_legacy_folder_thumbs_package(db_bytes: bytes) -> dict[int, bytes]`
    - `NEW` `def migrate_local_thumbs_db_to_preview_cache(legacy_db_path: str, preview_cache: Any) -> dict[str, int]`
    - `async def run_v230_post_login_compat_repairs(service: Any) -> Dict[str, Any]` (lines 1219–1351)
  - `core_app/migrations/__init__.py`: export `read_legacy_folder_thumbs_package` and `migrate_local_thumbs_db_to_preview_cache`.
  - `core_app/migrations/README.md`: rewrite the `thumbnail_compat.py` module description and history table to reflect the new responsibility split.
- **Modification Details**:
  - `read_legacy_folder_thumbs_package(db_bytes)` deserializes an in-memory SQLite `thumbs.db` (`SELECT file_id, thumb_data FROM thumbnails`), returns `{int(fid): bytes(blob)}` for non-empty blobs, closes the temp connection in `finally`, and returns `{}` on invalid SQLite payloads.
  - `migrate_local_thumbs_db_to_preview_cache(legacy_db_path, preview_cache)` checks if `legacy_db_path` exists; if already migrated (`.migrated` marker or missing), returns `{"migrated": 0, "skipped": 0}`. Otherwise opens `file:<path>?mode=ro&immutable=1`, salvages readable `(file_id, thumb_data)` rows into `preview_cache.put_thumbnails_batch(...)` in batches of 200, and renames `legacy_db_path` (plus `-wal`/`-shm`) to `<path>.migrated.<ts>`.
  - **`run_v230_post_login_compat_repairs(service)` stops generating new thumbnails or video animations itself**: it runs only structural/version compatibility steps (`repair_cross_folder_dedup_thumb_links`, `recover_orphaned_task_thumbnails`, and Pass 3 `video_subblock_compat`), **detects** whether any legacy/missing thumbnails or video previews need attention, and **hands them off** to `health_service.schedule_post_login_pass()` (when `getattr(service, "health_service", None)` is wired). It does **not** invoke `VideoThumbnailGenerator`, `ImagePreviewer`, or Telegram preview uploads directly on the production runtime path.
  - Update `core_app/migrations/README.md` (Section 3 `Module Structure & Extension Rules` and Section 4 `Compatibility & Migration History`) to explicitly state the new boundary: `core_app/migrations/` handles **only** version-format differences (schema migrations, legacy crypto read providers, read-only legacy folder `thumbs.db` decoding, one-time `local_thumbs.db` import, and structural DB link repair), and **never** generates, encodes, uploads, or compacts thumbnails or video animations; all such work is handed off to `core_app/application/health/`.
- **Do Not Change**: Preserve existing exported helper signatures (`backfill_missing_video_thumbnails`, `backfill_missing_media_thumbnails`, `backfill_legacy_video_thumbs_and_previews`, `backfill_dedup_video_preview_if_missing`, `IMAGE_THUMBNAIL_EXTENSIONS`, `VIDEO_THUMBNAIL_EXTENSIONS`) only as dormant legacy hooks until existing unit tests are retired, ensuring zero runtime calls from `run_v230_post_login_compat_repairs` when `health_service` is present.
- **Edge Cases**: Corrupt `local_thumbs.db` during one-time import skips bad rows individually (never aborts entire migration) and still renames the source file to `.migrated.<ts>`. When `health_service` is `None` (isolated unit tests calling `run_v230_post_login_compat_repairs` directly without wiring `HealthMaintenanceService`), preserve backward-compatible delegation so existing unit tests do not break.

5. Static Thumbnail WebP (`quality=75`) Encoders (`Modify`)
- **Dependencies**: Step 1
- **Target Locations**:
  - `core_app/application/file_system/thumbnail/image_generator.py`:
    - `ImageThumbnailGenerator._generate_thumbnail(image: QImage) -> Optional[bytes]` (lines 51–75)
    - `ImageThumbnailGenerator._qimage_to_bytes(image: QImage, format_str: str, quality: int = -1) -> Optional[bytes]` (lines 78–88)
  - `core_app/application/preview/image/viewer.py`:
    - `ImagePreviewer._encode_with_pillow(file_path: str, *, include_preview: bool = True, include_thumbnail: bool = True) -> tuple[Optional[bytes], Optional[bytes]]` (lines 78–122)
  - `core_app/application/file_system/thumbnail/video_generator.py`:
    - `_encode_rgb_frame_fallback(rgb_frame) -> Optional[bytes]` (lines 72–84)
    - `_capture_ffmpeg_frame(source: str, exe: str, seek_sec: str, max_dim: int, timeout: int) -> Optional[bytes]` (lines 167–202)
    - `_generate_with_ffmpeg(...) -> Optional[bytes]` (lines 296–341)
  - `core_app/application/preview/document/viewer.py`:
    - `generate_pdf_preview(file_path: str, ext: str, include_source_hash: bool = True) -> tuple` (lines 22–57)
  - `core_app/application/transfer/strategies/upload/previews.py`:
    - `UploadPreviewsMixin._encode_external_thumbnail(raw_bytes: bytes) -> Optional[bytes]` (lines 29–45)
- **Modification Details**:
  - Encode all newly generated static thumbnails (max 400px, preserving aspect ratio; external thumbnails max 480px) as **WebP (`format="WEBP", quality=75, method=4`)**:
    - `ImageThumbnailGenerator._generate_thumbnail`: encode via `QImage` `"WEBP"` with `quality=75`, falling back to Pillow `Image.save(..., format="WEBP", quality=75, method=4)` if Qt's WebP imageformat plugin is unavailable in the runtime environment.
    - `ImagePreviewer._encode_with_pillow`: keep 1080p `preview_bytes` as JPEG (`quality=85`); change `thumb_bytes` output from `format="JPEG", quality=80` to `format="WEBP", quality=75, method=4`.
    - `video_generator._encode_rgb_frame_fallback`: save as `format="WEBP", quality=75, method=4`.
    - `video_generator._generate_with_ffmpeg`: convert captured MJPEG frame bytes via Pillow to WebP (`quality=75, method=4`) so FFmpeg fallback also emits WebP.
    - `document/viewer.py generate_pdf_preview`: convert `pix` to Pillow `Image.frombytes("RGB", [pix.width, pix.height], pix.samples)` and save as `format="WEBP", quality=75, method=4`.
    - `UploadPreviewsMixin._encode_external_thumbnail`: save as `format="WEBP", quality=75, method=4`.
- **Do Not Change**: Keep 1080p full image preview (`preview_bytes`) as JPEG, keep Animated WebP video strip (`_encode_animated_webp`, 480px, `quality=75`, `VIDEO_PREVIEW_SPEC_VERSION = 2`) unchanged, and keep all method signatures unchanged.
- **Edge Cases**: RGBA/palette/LA inputs flatten transparency over white `(255, 255, 255)` before RGB WebP save; corrupt/unreadable inputs return `None` without raising unhandled exceptions.

---

### Phase B: Unified Thumbnail Cache inside `PreviewCacheManager`

6. `core_app/application/file_system/preview_cache_manager.py` (`Modify`)
- **Dependencies**: Step 1, Step 4
- **Target Locations**:
  - Module constants (lines 27–57)
  - `PreviewCacheManager.__init__(...)` (lines 74–120)
  - `PreviewCacheManager._init_db(self) -> None` (lines 219–285)
  - `PreviewCacheManager.delete_many(self, content_ids: list[int]) -> None` (lines 1122–1148)
  - `PreviewCacheManager.clear_all(self) -> dict[str, int]` (lines 1166–1187)
  - `PreviewCacheManager.close(self) -> None` / `reopen(self) -> None` (lines 1241–1265)
  - `NEW` thumbnail methods on `PreviewCacheManager`:
    - `get_thumbnail_bytes(self, content_id: int) -> Optional[bytes]`
    - `get_thumbnails_batch(self, content_ids: Sequence[int]) -> dict[int, bytes]`
    - `get_existing_thumbnail_ids(self, content_ids: Sequence[int]) -> set[int]`
    - `put_thumbnail(self, content_id: int, thumb_bytes: bytes, *, pack_msg_id: Optional[int] = None) -> bool`
    - `put_thumbnails_batch(self, items: Mapping[int, bytes], *, pack_msg_id: Optional[int] = None) -> int`
    - `delete_thumbnails(self, content_ids: Sequence[int]) -> int`
    - `evict_idle_thumbnail_memory(self, max_idle_seconds: float = 300.0) -> int`
    - `clear_thumbnail_memory_cache(self) -> None`
    - `get_thumbnail_cache_stats(self) -> dict[str, int]`
    - `quarantine_and_rebuild(self) -> dict[str, int]`
    - `quick_check(self) -> tuple[bool, str]`
- **Modification Details**:
  - Add independent quota constants: `DEFAULT_THUMBNAIL_DISK_QUOTA_BYTES = 200 * 1024 * 1024` (200 MB, independent of `self._max_total_cache_bytes` so video/audio/doc chunks in `preview_cache` NEVER evict thumbnails) and `DEFAULT_THUMBNAIL_MEMORY_LRU_BYTES = 50 * 1024 * 1024` (50 MB).
  - Add optional constructor kwargs `thumbnail_disk_quota_bytes: Optional[int] = None` and `thumbnail_memory_lru_bytes: Optional[int] = None` (defaulting to the constants above; preserves backward compatibility for all existing callers).
  - Create dedicated SQLite table inside `local_previews.db` in `_init_db()`:
    ```sql
    CREATE TABLE IF NOT EXISTS thumbnail_cache (
        content_id INTEGER PRIMARY KEY,
        thumb_data BLOB NOT NULL,
        byte_size INTEGER NOT NULL,
        pack_msg_id INTEGER DEFAULT NULL,
        last_accessed_at REAL NOT NULL
    )
    ```
    plus index `idx_thumbnail_cache_lru ON thumbnail_cache(last_accessed_at ASC)`.
  - Maintain an in-memory `OrderedDict[int, tuple[bytes, float]]` (`_thumb_mem_lru`, tracked byte total `_thumb_mem_bytes`, cap `_thumb_mem_cap_bytes`) under `self._lock`. Reads hit `_thumb_mem_lru` first (moving to end & refreshing monotonic timestamp), then SQLite `thumbnail_cache` (populating `_thumb_mem_lru` and debouncing `last_accessed_at` updates in `_pending_thumb_touches`, flushed every 50 hits or 30s).
  - On `put_thumbnail` / `put_thumbnails_batch`: enforce `MIN_FREE_DISK_BYTES` reserve and independent `thumbnail_disk_quota_bytes` LRU eviction strictly within `thumbnail_cache` (never touching `preview_cache`), and update `_thumb_mem_lru`.
  - `delete_many(content_ids)` also removes `content_ids` from `thumbnail_cache` and `_thumb_mem_lru`.
  - `clear_all()` clears `thumbnail_cache` and `_thumb_mem_lru` and includes freed thumbnail bytes in `freed_bytes`.
  - `quick_check()` runs `PRAGMA quick_check` under lock; `quarantine_and_rebuild()` closes `self._conn`, moves `local_previews.db` (+ `-wal`/`-shm`) to `.corrupt.<ts>`, rebuilds schema, salvages readable rows from `thumbnail_cache` and `chunk_map_cache` via `mode=ro&immutable=1`, and removes orphan files in `preview_cache_blobs/`.
  - On startup (`_init_db`), catch `sqlite3.DatabaseError` corruption tokens (`malformed`, `not a database`, `corrupt`) and invoke `quarantine_and_rebuild()` automatically.
- **Do Not Change**: Existing `preview_cache` table schema, `CATEGORY_QUOTAS`, `HEAD_CHUNK_QUOTA_RATIO`, `put`/`get`/`get_chunk`/`get_chunk_slice`/`put_chunk_map`/`get_chunk_map` contracts.
- **Edge Cases**: Concurrent reads/writes across asyncio threadpool workers; empty/zero-byte blobs rejected on write; `close()` flushes `_pending_thumb_touches` and clears `_thumb_mem_lru`; `reopen()` re-initializes schema cleanly.

7. `core_app/application/file_system/thumbnail/manager.py` (`Modify`)
- **Dependencies**: Step 4, Step 6
- **Target Location**: `ThumbnailManager` class (lines 19–693)
- **Modification Details**:
  - Refactor `ThumbnailManager` into a thin facade delegating all local thumbnail CRUD (`save_thumbnails`, `get_existing_file_ids`, `get_thumbnail_bytes`, `get_thumbnails`, `delete_thumbnails`, `evict_idle_memory`, `clear_memory_cache`, `close`, `reopen`) to an attached `PreviewCacheManager` instance (accepting optional `preview_cache: Optional[PreviewCacheManager] = None` in `__init__`).
  - When constructed with the default production `db_path` and a `preview_cache` is supplied, invoke `migrate_local_thumbs_db_to_preview_cache(legacy_path, preview_cache)` once so existing `local_thumbs.db` rows seamlessly move into `local_previews.db`.
  - When constructed in isolated unit tests with an explicit custom `db_path` and `preview_cache=None`, instantiate a dedicated `PreviewCacheManager(db_path=db_path, thumbnail_disk_quota_bytes=max_cache_bytes)` so existing `ThumbnailManager(str(tmp_path / "x.db"))` unit tests keep working without touching shared paths.
  - Keep `import_package_bytes(db_bytes)` capable of importing **both** new binary `TDTP` packs (via `pack_codec.decode_pack_all`) and legacy SQLite `thumbs.db` blobs (via `migrations.read_legacy_folder_thumbs_package`).
  - Keep `build_package_bytes(file_ids)` for backward-compatible callers/tests while new code uses `pack_codec.slice_packs` directly.
- **Do Not Change**: Preserve public method names/signatures used across existing services and tests (`save_thumbnails`, `get_existing_file_ids`, `get_thumbnail_bytes`, `get_thumbnails`, `delete_thumbnails`, `get_folder_thumbs_versions`, `set_folder_thumbs_version`, `close`, `reopen`).
- **Edge Cases**: `get_thumbnails` returns base64-encoded strings (for QWebChannel fallback) using raw bytes regardless of JPEG/WebP format.

---

### Phase C: Metadata Repositories, Pack Service & Client Reservation Lease

8. `core_app/infrastructure/database/main_db/repositories/file_repository.py` (`Modify`)
- **Dependencies**: Step 2, Step 3
- **Target Locations**:
  - `FileRepository.add_file(...)` (lines 136–229)
  - `NEW` `FileRepository.register_thumb_pack(self, msg_id: int, pack_hash: str, total_entries: int, total_bytes: int, file_spans: Mapping[int, tuple[int, int]]) -> int`
  - `NEW` `FileRepository.get_thumb_pack_info(self, pack_msg_ids: Sequence[int]) -> dict[int, dict[str, Any]]`
  - `NEW` `FileRepository.compute_pack_liveness(self, pack_msg_ids: Optional[Sequence[int]] = None) -> list[dict[str, Any]]`
  - `NEW` `FileRepository.delete_thumb_packs(self, pack_msg_ids: Sequence[int]) -> int`
  - `NEW` `FileRepository.clear_legacy_folder_thumbs_if_migrated(self, folder_ids: Sequence[int]) -> list[int]`
- **Modification Details**:
  - Add optional keyword args `thumb_pack_msg_id: int | None = None`, `thumb_offset: int | None = None`, `thumb_length: int | None = None` to `add_file` (default `None`, preserving all existing positional/keyword callers) and persist them on `INSERT INTO files`.
  - `register_thumb_pack` runs inside `with self.db.batch_write(): with self.db.transaction()` to `INSERT OR REPLACE INTO thumb_packs` and update each `file_id` with `thumb_pack_msg_id = ?, thumb_offset = ?, thumb_length = ?, has_thumb = 1, thumb_src_folder_id = NULL`, returning the list of previously referenced `old_pack_msg_ids` (for immediate dead-space evaluation when thumbnails were overwritten).
  - `compute_pack_liveness(pack_msg_ids=None)` runs a single grouped SQL query joining `thumb_packs p LEFT JOIN files f ON f.thumb_pack_msg_id = p.msg_id` returning `[{msg_id, pack_hash, total_entries, total_bytes, live_entries, live_bytes, dead_ratio}]` where `dead_ratio = 1.0 - (live_bytes / total_bytes)` (or `1.0` when `live_entries == 0` or `total_bytes <= 0`).
  - `delete_thumb_packs(pack_msg_ids)` deletes rows from `thumb_packs` only when `NOT EXISTS (SELECT 1 FROM files WHERE thumb_pack_msg_id = thumb_packs.msg_id)`.
  - `clear_legacy_folder_thumbs_if_migrated(folder_ids)` checks each folder with `thumbs_db_msg_id IS NOT NULL`: if zero active files still rely on that folder's legacy package (i.e., no file in that folder or with `thumb_src_folder_id = folder_id` has `has_thumb = 1 AND thumb_pack_msg_id IS NULL`), clears `folders.thumbs_db_msg_id = NULL, thumbs_db_hash = NULL` and returns the old global `msg_id`s eligible for Telegram deletion.
- **Do Not Change**: Existing `add_file` behavior when the new kwargs are omitted; `move_file` continues to preserve `thumb_src_folder_id` only for legacy files where `thumb_pack_msg_id IS NULL` (files with `thumb_pack_msg_id IS NOT NULL` do NOT set `thumb_src_folder_id` on move).
- **Edge Cases**: Chunk all `IN (...)` queries at 900 items; handle `total_bytes == 0` without `ZeroDivisionError`.

9. `core_app/infrastructure/database/main_db/repositories/trash_repository.py` (`Modify`)
- **Dependencies**: Step 8
- **Target Locations**:
  - `TrashRepository.remove_file(self, map_id: int) -> dict | None` (lines 17–75)
  - `TrashRepository.remove_folder(self, folder_id: int) -> list` (lines 80–231)
  - `TrashRepository.soft_delete_item(self, item_id: int, item_type: str)` (lines 233–296)
- **Modification Details**:
  - In `remove_file`: include `f.thumb_pack_msg_id` in the `SELECT`, and when the file becomes an orphan (`not still_referenced`) and `f.thumb_pack_msg_id` is not `None`, include `"affected_thumb_pack_ids": [int(map_info['thumb_pack_msg_id'])]` in the returned result dict (do **not** append `thumb_pack_msg_id` to `msg_ids_to_delete`).
  - In `remove_folder`: include `f.thumb_pack_msg_id` in `files_by_id` query and emit `"affected_thumb_pack_ids": [int(finfo['thumb_pack_msg_id'])]` on each orphan file result entry.
  - In `soft_delete_item`: only set `thumb_src_folder_id` when `files.thumb_pack_msg_id IS NULL` (immutable packs do not depend on folder location).
- **Do Not Change**: Existing `msg_ids_to_delete` (for `preview_msg_id` and legacy `thumbs_db_msg_id`), `map_msg_id_to_delete`, `forward_keys_to_delete`, folder size updates, and trash metadata cleanup.
- **Edge Cases**: Non-orphan deduplicated files (still mapped in another folder) must NOT report `affected_thumb_pack_ids`.

10. `core_app/application/preview/ports.py` and `core_app/infrastructure/media_metadata_adapter.py` (`Modify`)
- **Dependencies**: Step 8
- **Target Locations**:
  - `MediaChunkMetadataPort` (`ports.py`, lines 23–76)
  - `DefaultMediaChunkMetadataAdapter` (`media_metadata_adapter.py`, lines 15–318)
- **Modification Details**:
  - Update `get_folder_files_for_thumbnails(folder_id, *, only_with_thumb=False)` SQL to also select `f.thumb_pack_msg_id, f.thumb_offset, f.thumb_length`.
  - Add `get_thumb_packs(self, pack_msg_ids: list[int]) -> list[Any]` (`SELECT msg_id, pack_hash, total_entries, total_bytes FROM thumb_packs WHERE msg_id IN (...)`) to both the protocol and default adapter.
  - Update `get_refresh_video_info(map_id)` to also return `"thumb_pack_msg_id": row["thumb_pack_msg_id"]`.
- **Do Not Change**: Existing legacy methods (`get_folder_thumbs_versions`, `get_folder_thumb_packages`) remain intact for legacy `v2` fallback reads.
- **Edge Cases**: Handle `pack_msg_ids == []` by returning `[]`.

11. `core_app/application/file_system/thumbnail/pack_publisher.py` (`Add`)
- **Dependencies**: Step 1, Step 6, Step 8
- **Target Location**: `NEW` class `ThumbnailPackPublisher`:
  - `__init__(self, main_db: DatabaseConnection, preview_cache: PreviewCacheManager, shared_state: SharedState, health_notifier: Optional[Callable[[Sequence[int]], Any]] = None, *, max_pack_bytes: int = MAX_PACK_BYTES)`
  - `async def publish_thumbnails(self, client: Any, thumbs_by_file_id: Mapping[int, bytes], *, sync_cloud_db: bool = False) -> dict[int, int]`
  - `async def enqueue_buffered_thumbnail(self, file_id: int, thumb_bytes: bytes, *, flush_delay_sec: float = 15.0) -> None`
  - `async def flush_buffer(self, client: Optional[Any] = None) -> dict[int, int]`
  - `def stop(self) -> None`
- **Modification Details**:
  - `publish_thumbnails` validates every blob (`validate_thumbnail_bytes`), calls `pack_codec.slice_packs(valid_thumbs, max_pack_bytes)` to create <= 1 MB immutable binary packs, uploads each pack via `telegram_comms.upload_data_as_file(client, target_gid, pack.payload, pack.pack_hash)` using `utils.get_upload_target`, increments `shared_state.current_group_msg_count` and checks rotation, persists `thumb_packs` + `files` columns via `FileRepository.register_thumb_pack(...)`, saves blobs into `preview_cache.put_thumbnails_batch(..., pack_msg_id=global_msg_id)`, collects all overwritten `old_pack_msg_ids`, and invokes `health_notifier(old_pack_msg_ids)` to evaluate dead space immediately.
  - `enqueue_buffered_thumbnail` writes immediately to `preview_cache.put_thumbnail(file_id, thumb_bytes)` so UI unblocks at once, buffers `(file_id, thumb_bytes)` in memory under an `asyncio.Lock`, and flushes into an immutable pack once buffered bytes >= `max_pack_bytes` OR after `flush_delay_sec` (15s) of inactivity (used by single-item reactive repairs / single-file ingests / `refresh_video_thumbnail` to prevent tiny 1-entry pack fragmentation while guaranteeing durability).
  - Returns `{file_id: pack_global_msg_id}` for every persisted file.
- **Do Not Change**: None (`NEW`).
- **Edge Cases**: If Telegram upload fails partway through a multi-pack batch, already-uploaded packs are committed cleanly and remaining files are omitted from the returned map (never leaving dangling `thumb_pack_msg_id` pointers); `flush_buffer` is called during graceful shutdown (`LifecycleServiceMixin.close`).

12. `core_app/core/shared_state.py`, `core_app/application/health/client_lease.py`, and `core_app/application/transfer/dispatcher.py` (`Modify` / `Add`)
- **Dependencies**: None
- **Target Locations**:
  - `core_app/application/health/client_lease.py` (`Add`): `NEW` class `HealthClientLeaseManager`:
    - `__init__(self, shared_state: SharedState, *, max_reserved_workers: int = 2)`
    - `@contextlib.asynccontextmanager async def acquire_repair_lease(self, *, need_main_account: bool = True, max_workers: int = 2) -> AsyncIterator[list[Any]]`
    - `def is_client_reserved(self, client: Any) -> bool`
    - `def get_reserved_client_ids(self) -> frozenset[int]`
    - `def release_all(self) -> None`
  - `core_app/core/shared_state.py`: add `self.health_client_lease: Optional[Any] = None` and `self.health_service: Optional[Any] = None` in `SharedState.__init__` (lines 62–72).
  - `core_app/application/transfer/dispatcher.py`:
    - `TransferDispatcher._select_failover_clients(shared_state: 'SharedState', start_index: int = 0) -> list` (lines 72–97)
    - `TransferDispatcher._resolve_preferred_download_clients(shared_state: 'SharedState', start_index: int, msg_obj: Any = None) -> list` (lines 122–172)
- **Modification Details**:
  - `HealthClientLeaseManager.acquire_repair_lease` selects up to `min(max_workers, len(connected_bots))` healthy (not in FloodWait cooldown) worker bots from `shared_state.clients_pool` plus `shared_state.client` (when `need_main_account=True` and connected), marks their object `id()`s in a reference-counted reserved set under a `threading.Lock`, and yields the leased client list `[workers..., main_client]`. Releases on context exit (including cancellation).
  - In `TransferDispatcher._select_failover_clients` and `_resolve_preferred_download_clients`: query `lease = getattr(shared_state, "health_client_lease", None)`. When `lease` has active reservations, filter out reserved clients from normal transfer candidate lists first. If **at least one** unreserved connected bot remains, normal transfers run exclusively on the unreserved pool without touching the reserved 2 workers + main account. If a bot-owned download chunk can only be fetched by a reserved bot or reserved main account (or zero unreserved clients exist), await a bounded release check (`await lease.wait_until_released(timeout=...)`) rather than stealing the reserved client or raising spurious `ConnectionError`.
- **Do Not Change**: Bot FloodWait cooldown tracking, megagroup sender-routing semantics (`_resolve_preferred_download_clients` Cases 1–3), and `MAX_INFLIGHT_UPLOAD_CHUNKS` / `MAX_INFLIGHT_DOWNLOAD_CHUNKS` semaphores.
- **Edge Cases**: Fewer than 2 worker bots connected (reserve whatever connected bots exist up to `max_workers` + main client); client disconnects mid-lease (filtered out on next acquisition); cancellation during `acquire_repair_lease` always decrements refcounts in `finally`.

---

### Phase D: Independent Derived-Data & Local-DB Health Maintenance Subsystem

13. `core_app/core/logger_config.py` (`Modify`)
- **Dependencies**: None
- **Target Location**:
  - `NEW` `HEALTH_LOG_FILENAME = "health.json.log"`
  - `NEW` `HEALTH_LOG_MAX_BYTES = 5 * 1024 * 1024`
  - `NEW` `HEALTH_LOG_BACKUP_COUNT = 3`
  - `NEW` `def get_health_logger() -> logging.Logger`
  - `setup_logging()` (lines 84–144)
- **Modification Details**:
  - `get_health_logger()` configures and returns a dedicated logger `"tdrive.health"` with `propagate = False` and a `logging.handlers.RotatingFileHandler` writing `JSONFormatter` lines to `os.path.join(resolve_log_dir(), "health.json.log")` (`maxBytes=5 MB`, `backupCount=3`, UTF-8).
  - Ensure `setup_logging()` cleanup glob (`tdrive_*.log`) does **not** touch `health.json.log*`, keeping health logs completely independent of the 5-session main log rotation cap.
  - Add a helper `reset_health_logger()` for test teardown so isolated temp log dirs never leak handlers across tests.
- **Do Not Change**: Main `tdrive_*.json.log` and `tdrive_*_info.json.log` handlers, `MAX_LOG_FILES = 5`, `OneTimeFilter`, `get_active_log_path()`.
- **Edge Cases**: Calling `get_health_logger()` multiple times must not duplicate handlers; if `LOG_DIR` changes (e.g., under `isolated_user_data_paths`), reconfigure the handler target path safely.

14. `core_app/infrastructure/database/transfer_db/transfer_database.py` (`Modify`)
- **Dependencies**: Step 13
- **Target Locations**:
  - `TransferDatabaseConnection._ensure_pool_entry(self)` (lines 32–65)
  - `TransferDatabaseConnection._init_db_on_conn(self, conn: sqlite3.Connection)` (lines 83–102)
  - `NEW` `TransferDatabaseConnection.quick_check(self) -> tuple[bool, str]`
  - `NEW` `TransferDatabaseConnection.quarantine_and_salvage(self) -> dict[str, int]`
  - `NEW` `TransferDatabaseConnection.is_corruption_error(exc: BaseException) -> bool`
- **Modification Details**:
  - `is_corruption_error` returns `True` for `sqlite3.DatabaseError` containing `"malformed"`, `"not a database"`, or `"corrupt"`.
  - `quick_check()` executes `PRAGMA quick_check` under `self._lock` and returns `(True, "ok")` or `(False, detail)`.
  - `quarantine_and_salvage()` acquires `_POOL_LOCK` + `self._lock`, closes and removes the broken pooled connection, renames `transfer_history.db` (+ `-wal`/`-shm`) to `.corrupt.<ts>`, opens a fresh DB with initialized schema, opens the quarantined file with `file:<path>?mode=ro&immutable=1`, and salvages intact rows in parent-before-child FK order:
    1. `main_tasks` (normalizing `queued`/`pending`/`transferring` -> `paused`)
    2. `sub_tasks` (only rows whose `main_task_id` exists in salvaged `main_tasks`, normalizing active states -> `paused`)
    3. `task_progress` (only rows whose `sub_task_id` exists in salvaged `sub_tasks`)
    4. `created_artifacts` & `task_thumbnails` (only rows whose `task_id` exists in salvaged `main_tasks`)
    5. `traffic_stats` & `ingest_history`
  - Marks the quarantined backup `.recovered`, updates `_DB_POOL[self._abs_db_path]` with the new healthy connection, and returns per-table salvaged/skipped counts.
  - On `_ensure_pool_entry` / `_init_db_on_conn`: if `is_corruption_error(exc)` triggers on startup, invoke `quarantine_and_salvage()` automatically and log via `get_health_logger()`.
- **Do Not Change**: `SCHEMA_DEFINITION`, `_sync_table_schema`, `_rebuild_table`, `locked_connection`, `close_all`.
- **Edge Cases**: Unreadable/0-byte corrupt file salvages 0 rows cleanly and still yields a fresh usable DB; `:memory:` paths skip file quarantine.

15. `core_app/application/ingest/telegram_history_cache.py` (`Modify`)
- **Dependencies**: Step 13
- **Target Locations**: `TelegramHistoryCache` (lines 18–95)
- **Modification Details**:
  - Add `quick_check(self) -> tuple[bool, str]` and `quarantine_and_rebuild(self) -> bool` (closes `self._conn`, moves corrupt files to `.corrupt.<ts>`, recreates empty schema, logs to `get_health_logger()`).
- **Do Not Change**: Encryption key derivation, LRU bounds (`MAX_TOTAL_BYTES`, `MAX_ENTRIES`), existing public read/write APIs.
- **Edge Cases**: Safe no-op when DB file does not exist yet on disk.

16. `core_app/application/health/state_store.py` (`Add`)
- **Dependencies**: Step 13
- **Target Location**: `NEW` class `HealthStateStore`:
  - Default path: `get_user_data_dir() / "health_state.json"` (explicit `state_path` supported for tests).
  - Schema version `1` JSON structure:
    ```json
    {
      "schema_version": 1,
      "verified_watermarks": {
        "thumbnail_file_id": 0,
        "video_preview_file_id": 0
      },
      "cursors": {
        "legacy_thumb_file_id": 0,
        "missing_thumb_file_id": 0,
        "video_preview_file_id": 0,
        "pack_gc_msg_id": 0
      },
      "last_run_at": {
        "l1_local_dbs": 0.0,
        "l1_pack_gc": 0.0,
        "l2_media_scan": 0.0
      },
      "pending_pack_gc": [],
      "pending_empty_pack_deletes": [],
      "item_issues": {
        "<kind>:<file_hash>": {
          "status": "retry_backoff | quarantined | non_media",
          "attempts": 1,
          "next_retry_at": 0.0,
          "last_error": "...",
          "updated_at": 0.0
        }
      }
    }
    ```
  - Methods: `load()`, `save_atomic()`, `get_cursor(name)`, `set_cursor(name, value)`, `is_item_skipped(kind, file_hash, now)`, `record_transient_failure(kind, file_hash, error, now)`, `record_non_media(kind, file_hash, reason, now)`, `clear_item_issue(kind, file_hash)`, `enqueue_pack_gc(pack_msg_ids)`, `enqueue_empty_pack_delete(pack_msg_ids)`, `pop_pending_packs(limit)`.
- **Modification Details**:
  - Thread-safe via `threading.RLock`. `save_atomic()` writes to `<path>.tmp` and calls `os.replace`.
  - If `health_state.json` is corrupt JSON on load, quarantine to `.corrupt.<ts>`, log to `get_health_logger()`, and initialize clean defaults.
  - Backoff schedule for transient failures: attempt 1 -> +600s (10 min), attempt 2 -> +3600s (1 hr), attempt 3 -> +21600s (6 hr), attempt >= 4 -> `status="quarantined"`.
  - `record_non_media` immediately sets `status="non_media"` (zero retries unless `file_hash` changes).
- **Do Not Change**: None (`NEW`).
- **Edge Cases**: Prune `item_issues` entries > 50,000 oldest `retry_backoff` keys only if ever unbounded; never prune `non_media` entries while referenced.

17. `core_app/application/health/repair_executors.py` (`Add`)
- **Dependencies**: Step 1, Step 4, Step 5, Step 6, Step 8, Step 11, Step 12, Step 13, Step 14, Step 15, Step 16
- **Target Location**: `NEW` module containing cohesive repair handlers invoked by `HealthMaintenanceService`:
  - `async def check_and_repair_local_dbs(preview_cache, transfer_db, tg_history_cache, health_logger) -> dict[str, Any]`
  - `async def compact_or_delete_packs(main_db, preview_cache, pack_publisher, shared_state, clients, pack_msg_ids, health_logger, *, max_compactions: int = 2) -> dict[str, int]`
  - `async def migrate_legacy_folder_thumbs_batch(main_db, preview_cache, pack_publisher, shared_state, clients, file_rows, state_store, health_logger) -> dict[str, int]`
  - `async def repair_missing_thumbnails_batch(main_db, preview_cache, pack_publisher, stream_buffer, video_player, shared_state, clients, file_rows, state_store, health_logger, *, immediate_local_only: bool = False) -> dict[str, int]`
  - `async def repair_video_previews_batch(main_db, preview_cache, pack_publisher, stream_buffer, video_player, shared_state, clients, file_rows, state_store, health_logger) -> dict[str, int]`
- **Modification Details**:
  - **Local DB check/repair**: runs `quick_check()` on `transfer_db`, `preview_cache`, `tg_history_cache`; runs `preview_cache.cleanup_orphan_blobs()` and removes broken `preview_cache` rows whose `.enc` file is missing; triggers `quarantine_and_salvage()` / `quarantine_and_rebuild()` on failure and logs structured JSON events to `health.json.log`.
  - **Pack GC / Compaction (>50% dead space)**:
    - Calls `FileRepository.compute_pack_liveness(pack_msg_ids)`.
    - For `live_entries == 0`: deletes Telegram message via `telegram_comms.delete_messages_batched`, then `FileRepository.delete_thumb_packs([msg_id])` (zero download).
    - For `dead_ratio > 0.50` (up to `max_compactions` per scheduled slice): loads surviving `file_id`s from `preview_cache.get_thumbnails_batch` first; for any surviving entry not cached locally, downloads the old pack once via `download_data_as_bytes` + `pack_codec.decode_pack_all`; merges surviving WebP thumbnails across all compacting packs in this slice and publishes into new <= 1 MB Pack(s) via `pack_publisher.publish_thumbnails(...)`; syncs cloud DB (`metadata_manager.sync_db_to_cloud`); **only after cloud DB sync succeeds**, deletes old Telegram Pack message(s) and removes old `thumb_packs` rows.
  - **Legacy folder `thumbs.db` -> WebP Pack batch upgrade**:
    - Groups legacy candidate files (`has_thumb = 1 AND thumb_pack_msg_id IS NULL`) by source folder (`COALESCE(thumb_src_folder_id, folder_id)`), pulls each source folder's legacy `thumbs.db` via `migrations.read_legacy_folder_thumbs_package`, re-encodes legacy JPEG entries to WebP (`quality=75`, keeping valid WebP as-is), accumulates up to 1 MB / batch cap, publishes via `pack_publisher.publish_thumbnails(...)`, and calls `FileRepository.clear_legacy_folder_thumbs_if_migrated(touched_folders)` + deletes obsolete cloud `thumbs_db_msg_id` messages once zero files still reference them.
  - **Missing/corrupt thumbnail repair batch**:
    - Downloads minimal bytes (image full bytes up to 16 MB; video leading prefix / HTTP Range stream with `readahead=0&background=1` and `finally` cleanup), encodes 400px WebP (`quality=75`).
    - On decode failure, calls `pack_codec.classify_media_decode_failure(raw_prefix, ext, exc)`:
      - `True` (disguised extension / non-media) -> `state_store.record_non_media("thumbnail", file_hash, reason, now)` and log `WARNING` to `health.json.log`; leave `has_thumb = 0`.
      - `False` (transient network/disconnect/FloodWait) -> `state_store.record_transient_failure("thumbnail", file_hash, str(exc), now)`.
    - Collects all newly generated WebP thumbnails in the batch and publishes them together in <= 1 MB Pack(s) via `pack_publisher.publish_thumbnails(...)` (or for single-item reactive trigger, calls `pack_publisher.enqueue_buffered_thumbnail` so local cache + UI unblock immediately while pack upload coalesces).
  - **Video Animated WebP preview repair batch**:
    - Streams via `video_player` (`readahead=0&background=1`), calls `VideoThumbnailGenerator.generate_with_preview(stream_url)` (which now produces WebP static cover + 480px Animated WebP), uploads WebP preview, updates `preview_msg_id`, `preview_hash`, `preview_ver = 2` (only marking `has_thumb = 1` if static cover also succeeded and was published into a pack), updates `preview_cache` (`video_preview`), and best-effort deletes unreferenced replaced preview messages. Classifies non-media videos as `non_media` in `state_store`.
- **Do Not Change**: None (`NEW`).
- **Edge Cases**: Shared Zone and Recycle Bin files are excluded from all cloud mutations (`preview_msg_id` / `thumb_pack_msg_id` upgrades), matching existing invariants. If Telegram disconnects mid-batch, commit already-published packs, save exact cursor, and exit slice cleanly.

18. `core_app/application/health/maintenance_service.py` and `core_app/application/health/__init__.py` (`Add`)
- **Dependencies**: Step 12, Step 13, Step 16, Step 17
- **Target Location**: `NEW` class `HealthMaintenanceService`:
  - Constants:
    - `L1_INTERVAL_SEC = 1800.0` (30 minutes: local DBs, pending Pack GC queue, orphan `task_thumbnails`)
    - `L2_INTERVAL_SEC = 1800.0` (30 minutes: SQL-filtered unverified/missing/legacy items)
    - `L2_SCAN_LIMIT = 500` (SQL candidate rows scanned per slice)
    - `L2_REPAIR_IMAGE_LIMIT = 50` (or cumulative ~1 MB WebP batch per slice)
    - `L2_REPAIR_VIDEO_LIMIT = 10` (heavy video stream captures per slice)
    - `L2_PACK_COMPACT_LIMIT = 2` (pack compactions per slice)
    - `REACTIVE_REPAIR_TIMEOUT_SEC = 60.0`
  - Public API:
    - `start() -> None`
    - `async def stop() -> None`
    - `set_priority_folder(folder_id: Optional[int]) -> None`
    - `schedule_post_login_pass() -> None`
    - `notify_packs_mutated(pack_msg_ids: Sequence[int]) -> None`
    - `async def request_reactive_repair(kind: str, target_id: Any, *, reason: str = "", timeout: float = REACTIVE_REPAIR_TIMEOUT_SEC) -> dict[str, Any]`
      - Supported `kind` values: `"transfer_db"`, `"preview_cache_db"`, `"tg_history_db"`, `"thumbnail"`, `"video_preview"`, `"thumb_pack"`.
- **Modification Details**:
  - Runs a single coordinator loop (`_coordinator_loop`) fed by a priority queue (`reactive` priority `0`, `pack_gc_empty` priority `1`, `l1_local_db` priority `2`, `l2_current_folder` priority `3`, `l2_scheduled_slice` priority `4`) plus a periodic wakeup timer.
  - **Deduplication for reactive triggers**: multiple concurrent callers hitting the same broken `(kind, target_id)` await the **same** in-flight `asyncio.Future` (single-flight).
  - **Exclusive repair lease**: whenever a task requires Telegram RPCs (not pure local DB check), acquires `async with self.lease_manager.acquire_repair_lease(need_main_account=True, max_workers=2) as clients:` for the duration of the batch/reactive repair, releasing immediately afterward.
  - **Tiered frequency & verify-once**:
    - L1 runs every 30 min + on startup + on `notify_packs_mutated` / `request_reactive_repair`.
    - L2 queries ONLY unverified/non-compliant rows (`WHERE f.size > 0 AND (f.thumb_pack_msg_id IS NULL OR (is_video AND (f.preview_msg_id IS NULL OR COALESCE(f.preview_ver, 0) < 2)))`), prioritizing `folder_id == self._priority_folder_id` first, then resuming from `state_store` cursor (`file_id > cursor`). Files already healthy (`thumb_pack_msg_id IS NOT NULL` and video `preview_ver >= 2`) are skipped by SQL and never re-scanned; once a full pass finishes cleanly, `verified_watermarks` advance so steady-state L2 slices cost O(new/errored rows).
  - **Error-triggered wait-then-resume**: `request_reactive_repair` places a priority-0 job on the queue and awaits its `Future` (bounded by `timeout`); callers (preview/thumbnail serving, transfer DB access, upload thumbnail finalization) await this call before retrying/continuing their task.
  - Persists `state_store.save_atomic()` after every completed slice/reactive repair and during `stop()`.
- **Do Not Change**: None (`NEW`).
- **Edge Cases**: Offline/disconnected client still runs pure-local DB repairs (D1/D2/D3) immediately while deferring remote Telegram repairs until reconnect; `stop()` cancels timers, flushes `pack_publisher.flush_buffer()`, saves `health_state.json`, and resolves any waiting reactive futures with `{"success": False, "error": "shutting_down"}`.

---

### Phase E: Upstream Callers, Serving, Upload, Ingest, Share, Trash & Lifecycle Wiring

19. `core_app/application/file_system/preview_service.py` (`Modify`)
- **Dependencies**: Step 1, Step 4, Step 6, Step 10, Step 11, Step 18
- **Target Locations**:
  - `PreviewService.__init__(...)` (lines 29–52): accept optional `pack_publisher=None, health_service=None`.
  - `PreviewService.get_thumbnails(self, folder_id: int, return_file_id_keys: bool = False) -> Dict[str, Any]` (lines 62–104)
  - `PreviewService.prepare_folder_thumbnail_map_ids(self, folder_id: int) -> Dict[int, int]` (lines 106–135)
  - `PreviewService._download_missing_thumb_packages(...)` (lines 172–223)
  - `PreviewService.get_video_preview_bytes(self, map_id: int) -> Optional[bytes]` (lines 437–518)
  - `PreviewService.refresh_video_thumbnail(self, map_id: int, stream_url: str) -> Dict[str, Any]` (lines 524–616)
  - `PreviewService.evict_idle_memory_caches(self, max_idle_seconds: float = 300.0) -> int` (lines 736–742)
  - `PreviewService.clear_memory_caches(self) -> None` (lines 744–749)
  - `NEW` `PreviewService._download_missing_thumb_packs(self, files_info, missing_file_ids: set[int]) -> set[int]`
- **Modification Details**:
  - In `get_thumbnails` & `prepare_folder_thumbnail_map_ids`:
    1. Notify `health_service.set_priority_folder(folder_id)` when wired.
    2. Split `missing_file_ids` into:
       - **Pack-backed files** (`row['thumb_pack_msg_id'] IS NOT NULL`): deduplicate `pack_msg_ids`, fetch `(msg_id, pack_hash)` via `port.get_thumb_packs(...)`, download each pack once (semaphore 4, `_realtime_demand("thumb_package")`), decode via `pack_codec.decode_pack_all` (validating bytes), import all entries in the pack into `preview_cache.put_thumbnails_batch(..., pack_msg_id=msg_id)` (warms neighboring files too!). If pack download/decrypt/decode fails, trigger `health_service.request_reactive_repair("thumb_pack", pack_msg_id, reason=...)` (fire-and-forget for folder listing so browsing stays snappy, or await on single-item `/thumb/` miss).
       - **Legacy `v2` files** (`row['has_thumb'] == 1 AND row['thumb_pack_msg_id'] IS NULL`): keep existing `_download_missing_thumb_packages` fallback reading legacy `folders.thumbs_db_msg_id` via `migrations.read_legacy_folder_thumbs_package`.
  - In `get_video_preview_bytes`: validate downloaded/cached bytes start with `RIFF....WEBP`; on corrupt/missing cloud payload, trigger `health_service.request_reactive_repair("video_preview", content_id)` and re-read once before returning `None`.
  - In `refresh_video_thumbnail`: generate WebP cover via `VideoThumbnailGenerator.generate_at_ratio(stream_url, ratio)` -> publish via `pack_publisher.publish_thumbnails(client, {content_id: thumb_bytes})` (which registers a new immutable pack, updates `files.thumb_pack_msg_id/offset/length/has_thumb=1`, and notifies `health_service.notify_packs_mutated([old_pack_msg_id])` if overwritten), rolling back local cache on upload failure.
  - In `evict_idle_memory_caches` / `clear_memory_caches`: also call `preview_cache.evict_idle_thumbnail_memory(max_idle_seconds)` / `preview_cache.clear_thumbnail_memory_cache()`.
- **Do Not Change**: `get_preview_bytes`, `get_preview`, `download_full_file`, `get_file_info`, `get_file_extended_details`, `invalidate_deleted_caches` contracts.
- **Edge Cases**: Mixed folders containing both new pack-backed files and legacy `v2` folder-packaged files must resolve both seamlessly in one call.

20. `core_app/application/preview/video/player.py` (`Modify`)
- **Dependencies**: Step 5, Step 6, Step 18
- **Target Location**: `VideoStreamer.handle_thumb(self, request: web.Request)` (lines 580–613)
- **Modification Details**:
  - Replace hardcoded `'Content-Type': 'image/jpeg'` with `self._detect_image_mime(raw_bytes)` so both new `image/webp` and legacy `image/jpeg` thumbnails serve with accurate MIME headers.
  - If `raw_bytes` is missing or fails quick magic check while `health_service` is wired on `fs`: trigger `await health_service.request_reactive_repair("thumbnail", int(file_info['content_id']), reason="http_thumb_miss_or_corrupt", timeout=15.0)` and re-read `thumb_mgr.get_thumbnail_bytes(...)` once before returning 404.
- **Do Not Change**: Token auth (`hmac.compare_digest`), ETag / 304 `If-None-Match` handling, `handle_preview_image`, `handle_preview_video`, `handle_stream`, `handle_preview_document`, `handle_tg_thumb`.
- **Edge Cases**: Do not trigger reactive repair for files already marked `non_media` in `HealthStateStore` or with `has_thumb == 0` for non-media extensions (return 404 immediately).

21. `core_app/application/file_system/trash_service.py` and `core_app/application/file_system/defrag_worker.py` (`Modify`)
- **Dependencies**: Step 9, Step 18
- **Target Locations**:
  - `TrashService._finalize_permanent_deletion(self, client, deletion_results: List[Dict[str, Any]], log_prefix: str) -> None` (`trash_service.py`, lines 124–180)
  - `DefragWorker` (`defrag_worker.py`, lines 10–170)
- **Modification Details**:
  - In `TrashService._finalize_permanent_deletion`: collect all unique `affected_thumb_pack_ids` from `deletion_results` and call `health_service.notify_packs_mutated(affected_pack_ids)` (if wired on `self.shared_state.health_service`) immediately after `handle_deletion` so empty packs delete at once and >50% dead packs enter compaction without waiting for the 30-min timer.
  - Deprecate `DefragWorker` folder thumbnail defragmentation for pack-backed files: `DefragWorker.evaluate_folders` becomes a legacy-only check (ignoring files with `thumb_pack_msg_id IS NOT NULL`) or delegates cleanly to `health_service` when `shared_state.health_service` is active, preventing redundant legacy `thumbs.db` rewrites.
- **Do Not Change**: `TrashService.delete_items`, `restore_items`, `delete_items_permanently`, `empty_trash`, `cleanup_expired_trash` signatures and response shapes.
- **Edge Cases**: `deletion_results` without `affected_thumb_pack_ids` (e.g., legacy or non-thumbnail files) skips notification cleanly.

22. Upload, Ingest & Share Thumbnail Publishers (`Modify`)
- **Dependencies**: Step 11, Step 18
- **Target Locations**:
  - `core_app/application/transfer/strategies/upload/previews.py`:
    - `UploadPreviewsMixin._finalize_thumbnails(self, client, main_task_id: str)` (lines 145–183)
    - `UploadPreviewsMixin._finalize_thumbnails_batch(self, client, main_task_ids: List[str]) -> None` (lines 185–254)
  - `core_app/application/transfer/strategies/upload/file_batch.py`:
    - `UploadFileBatchMixin._upload_single_file(...)` (lines 520–540)
  - `core_app/application/ingest/forward_ingest_service.py`:
    - `ForwardIngestService._persist_forwarded_thumbnail(self, client, target_folder_id: int, file_id: int, thumb_bytes: bytes) -> None` (lines 62–112)
  - `core_app/application/ingest/stream_ingest.py`:
    - `StreamIngestPipeline.run_stream_ingest(...)` (lines 444–475)
  - `core_app/application/share/relay_helpers.py`:
    - `ShareRelayMixin._resolve_file_thumbnails(self, client, unique_files: Dict[str, Dict[str, Any]]) -> Dict[str, str]` (lines 85–153)
  - `core_app/application/share/share_service.py`:
    - `ShareService.import_share(...)` (lines 490–510)
- **Modification Details**:
  - `_finalize_thumbnails` and `_finalize_thumbnails_batch`: flatten queued `task_thumbnails` across all target folders into `{file_id: thumbnail_blob}` (no longer grouped by `folder_id`!), call `pack_publisher.publish_thumbnails(client, all_thumbs_map)` which slices into <= 1 MB immutable packs, and delete `task_thumbnails` rows ONLY for `file_id`s returned as persisted. If `TransferDatabaseConnection.is_corruption_error(exc)` occurs reading `task_thumbnails`, await `health_service.request_reactive_repair("transfer_db", "transfer_history.db")` and retry once.
  - `ForwardIngestService._persist_forwarded_thumbnail` and `StreamIngestPipeline`: publish via `pack_publisher.enqueue_buffered_thumbnail(file_id, thumb_bytes)` (or `publish_thumbnails` when `pack_publisher` is wired) instead of `metadata_manager.update_folder_thumbnails`.
  - `ShareRelayMixin._resolve_file_thumbnails`: resolve missing thumbnails from `files.thumb_pack_msg_id` via `thumb_packs` + `pack_codec.decode_pack_all` first, falling back to legacy `folders.thumbs_db_msg_id` when `thumb_pack_msg_id IS NULL`.
  - `ShareService.import_share`: publish imported share thumbnails via `pack_publisher.publish_thumbnails(client, imported_thumbs_map)` instead of per-folder `update_folder_thumbnails`.
- **Do Not Change**: `UploadStrategy` public API, share package JSON format (already accepts JPEG/PNG/WebP base64 thumbnails — verified at `share_service.py` lines 104–107), and `MetadataManager.update_folder_thumbnails` (retained for legacy tests/fallback).
- **Edge Cases**: `task_thumbnails` containing legacy JPEG blobs from pre-upgrade paused uploads are still accepted and re-encoded/validated before packing.

23. `core_app/infrastructure/database/transfer_db/queue_repository.py` (`Modify`)
- **Dependencies**: Step 14, Step 18
- **Target Location**: `QueueRepository` DB access wrappers (e.g., `load_all_tasks`, `get_active_uploads`, `add_task_thumbnail`, `get_task_thumbnails`)
- **Modification Details**:
  - Add a reactive-repair hook callback on `TransferDatabaseConnection` (`set_corruption_handler(cb)`): when a `sqlite3.DatabaseError` matching `is_corruption_error(exc)` is raised during runtime queue operations, trigger synchronous/async `quarantine_and_salvage()` (coordinated through `HealthMaintenanceService` when attached so concurrent tasks wait on the single-flight repair `Future`), then retry the read/write once before surfacing an error.
- **Do Not Change**: Public method signatures and SQL table names.
- **Edge Cases**: Avoid recursive retry loops (max 1 retry per call after repair completes).

24. `core_app/presentation/web_bridge/service_factory.py`, `app_service.py`, and `service_mixins/lifecycle_mixin.py` (`Modify`)
- **Dependencies**: Step 6, Step 7, Step 11, Step 12, Step 18, Step 19, Step 21, Step 22
- **Target Locations**:
  - `build_service_dependencies(loop)` (`service_factory.py`, lines 66–168)
  - `ServiceDependencies` dataclass (`service_factory.py`, lines 37–63)
  - `TDriveService.__init__(self, loop)` (`app_service.py`, lines 26–65)
  - `LifecycleServiceMixin.start_background_services(self)` (`lifecycle_mixin.py`, lines 495–555)
  - `LifecycleServiceMixin.close(self)` / `logout(self)` (`lifecycle_mixin.py`, lines 755–990)
- **Modification Details**:
  - In `build_service_dependencies`:
    1. Construct `preview_cache = PreviewCacheManager()` **before** `thumb_manager`.
    2. Construct `thumb_manager = ThumbnailManager(preview_cache=preview_cache)`.
    3. Construct `health_client_lease = HealthClientLeaseManager(shared_state)` and attach `shared_state.health_client_lease = health_client_lease`.
    4. Construct `pack_publisher = ThumbnailPackPublisher(db_handler, preview_cache, shared_state)`.
    5. Construct `health_service = HealthMaintenanceService(shared_state, db_handler, preview_cache, transfer_db, tg_history_cache, pack_publisher, metadata_manager, buffer, video_player, lease_manager=health_client_lease)` and wire `shared_state.health_service = health_service` and `pack_publisher._health_notifier = health_service.notify_packs_mutated`.
    6. Inject `pack_publisher` and `health_service` into `PreviewService` and `UploadStrategy` context.
  - In `LifecycleServiceMixin.start_background_services`: call `self.health_service.start()` and `self.health_service.schedule_post_login_pass()` after worker bots are ready (or timeout).
  - In `LifecycleServiceMixin.close` & `logout`: call `await self.health_service.stop()` (which flushes buffered packs & saves `health_state.json`) **before** `preview_cache.close()`, `TransferDatabaseConnection.close_all()`, and final `metadata_manager.sync_db_to_cloud()`.
  - On `logout`: also reset/clear `health_state.json` (since `user_data` is cleared on logout) and release all leases.
- **Do Not Change**: Startup order of `AuthService`, `VideoStreamer`, `AudioPlayerManager`, `IngestService`, and graceful shutdown timeout guards.
- **Edge Cases**: Repeated `close()` calls remain idempotent (`_closed` guard); `reopen()` after same-process re-login re-enables `preview_cache` and `health_service`.

---

### Phase F: Tests & Documentation

25. `tests/conftest.py` (`Modify`)
- **Dependencies**: Step 13, Step 16
- **Target Location**: `isolated_user_data_paths()` (lines 122–370)
- **Modification Details**:
  - Ensure `HealthStateStore` default path resolves via patched `core_utils.get_user_data_dir()` (already patched at line 142!) and reset `get_health_logger()` handlers in fixture teardown (`reset_health_logger()`).
- **Do Not Change**: Existing `backup_and_restore_guard` (read-only warning), `strict_network_guard`, and all other fixture patches.
- **Edge Cases**: None.

26. New & Updated Test Files (`Add` / `Modify`)
- **Dependencies**: Steps 1–25
- **Files**:
  - `tests/unit/application/file_system/test_thumb_pack_codec.py` (`Add`): pack encoding/decoding, <= 1 MB slicing, oversized single-entry pack, corrupt magic/version/offset/length rejection, WebP validation, disguised-extension `classify_media_decode_failure`.
  - `tests/unit/application/file_system/test_preview_cache_unified_thumbs.py` (`Add`): `thumbnail_cache` BLOB CRUD, 50 MB memory LRU hit/eviction, independent 200 MB disk quota isolated from `preview_cache` video chunks, `delete_many`/`clear_all`, `quick_check` & `quarantine_and_rebuild` salvage, one-time migration from legacy `local_thumbs.db`.
  - `tests/unit/application/health/test_health_maintenance.py` (`Add`): `HealthStateStore` atomic persistence & corrupt reset, `HealthClientLeaseManager` exclusive 2-worker + main-account reservation & `TransferDispatcher` failover exclusion, tiered L1/L2/L3 scheduling, verify-once watermarks, Pack GC (0% empty immediate delete, >50% compaction + old msg delete only after DB sync, <=50% untouched), legacy folder `thumbs.db` -> WebP Pack upgrade & old `thumbs_db_msg_id` cleanup, disguised-extension (`fake.jpg` containing plain text) marked `non_media` without retry, reactive `request_reactive_repair` single-flight deduplication + caller wake-up, `TransferDatabaseConnection.quarantine_and_salvage` FK-safe row recovery, dedicated `health.json.log` isolation from `MAX_LOG_FILES`.
  - `tests/unit/application/file_system/test_image_video_generators.py` & `tests/unit/application/preview/test_preview_runtime_paths.py` (`Modify`): update static thumbnail format assertions from JPEG magic (`\xff\xd8`) to WebP magic (`RIFF....WEBP`) where new thumbnails are generated; verify `/thumb/` serves `image/webp` for WebP and `image/jpeg` for legacy cached JPEG.
  - `tests/unit/migrations/test_v230_transfer_and_thumbnail_compat.py` (`Modify`): add migration v5 (`thumb_packs` + `files.thumb_pack_msg_id/offset/length`) idempotency test and `read_legacy_folder_thumbs_package` test.
- **Documentation Updates (`Modify`)**:
  - `docs/ARCHITECTURE.md` and `docs/STORAGE_AND_TRANSFER.md`: document immutable WebP thumbnail packs, binary format, >50% Pack GC, unified `PreviewCacheManager` thumbnail tier, and `core_app/application/health/` maintenance architecture (in English).

---

## 3. Cross-Module Contracts & Edge Cases

### Affected Callers
- **Main DB schema & `FileRepository.add_file`**:
  - `core_app/application/transfer/strategies/upload/file_batch.py` (`_insert_or_dedup_uploaded_file`)
  - `core_app/application/transfer/strategies/upload/dedup.py` (`_try_dedup_upload`)
  - `core_app/application/ingest/stream_ingest.py` (`_commit_main_db`)
  - `core_app/application/ingest/forward_ingest_service.py`
  - `core_app/application/share/forward_importer.py`
  - All preserve compatibility because new `thumb_pack_msg_id`/`thumb_offset`/`thumb_length` kwargs default to `None`.
- **`PreviewService` / `ThumbnailManager` / `PreviewCacheManager`**:
  - `core_app/presentation/web_bridge/service_mixins/media_preview_mixin.py` (`get_thumbnail_urls`, `get_thumbnails`, `refresh_video_thumbnail`)
  - `core_app/application/preview/video/player.py` (`handle_thumb`)
  - `core_app/application/file_system/file_service.py` (`get_thumbnails`, `invalidate_deleted_caches`, `evict_idle_memory_caches`, `clear_memory_caches`)
  - `core_app/application/share/relay_helpers.py` (`_resolve_file_thumbnails`) & `core_app/application/share/share_service.py` (`import_share`)
  - `core_app/application/preview/document/viewer.py` (`DocumentPreviewer.get_preview`)
- **`TrashRepository` / `TrashService`**:
  - `core_app/application/file_system/trash_service.py` (`delete_items_permanently`, `empty_trash`, `cleanup_expired_trash` -> `_finalize_permanent_deletion` -> `health_service.notify_packs_mutated`)
- **`TransferDispatcher` client selection**:
  - `TransferDispatcher.dispatch_upload` / `dispatch_download` -> `_select_failover_clients` & `_resolve_preferred_download_clients` (respect `shared_state.health_client_lease`).
- **`web/js/` frontend**:
  - `web/js/modules/file_system/file_list_controller.js` (`_applyThumbnailToElement`): note that base64 fallback currently prepends `data:image/jpeg;base64,`; for HTTP `/thumb/{id}` (primary path), Chromium decodes `Content-Type: image/webp` natively. Update `_applyThumbnailToElement` only if base64 fallback needs WebP sniffing (`UklGR` prefix -> `data:image/webp;base64,`, else `data:image/jpeg;base64,`) — include this 2-line MIME prefix check in `file_list_controller.js` and `trash_controller.js`!
    *(Note: Add `web/js/modules/file_system/file_list_controller.js` lines 429–431 and `web/js/modules/trash/trash_controller.js` line 213 to Phase E edits so QWebChannel base64 fallback renders WebP properly when local HTTP proxy is absent.)*

### Potential Regression Risks
1. **Deleting old Pack Telegram message before cloud DB sync commits**: If a compacted Pack is deleted on Telegram before `main_db` snapshot syncs `files.thumb_pack_msg_id` to the new Pack, another device/restart would see dangling `thumb_pack_msg_id`. **Mitigation**: `compact_or_delete_packs` MUST await `metadata_manager.sync_db_to_cloud(...)` and confirm success before deleting old Telegram Pack messages.
2. **Qt WebP image plugin availability on frozen PyInstaller builds**: `TDrive.spec` prunes Qt6 plugins; `imageformats/qwebp.dll` may be absent in frozen builds. **Mitigation**: `ImageThumbnailGenerator._generate_thumbnail` automatically falls back to Pillow (`WEBP`, always bundled), and `scripts/verify_frozen_build.py` / unit tests verify WebP generation with and without Qt's WebP plugin.
3. **Client lease deadlock when only 1–2 worker bots exist**: If a reactive repair is triggered by a transfer task while all bots are leased to health maintenance, waiting forever would deadlock. **Mitigation**: Normal transfers only wait with a bounded timeout; reactive repair uses the leased clients directly and never waits on normal transfer completion.
4. **SQLite WAL lock contention during `TransferDatabaseConnection.quarantine_and_salvage`**: All pooled connections share `_POOL_LOCK` + per-DB `RLock`; quarantine must close the broken connection under both locks before `os.replace`, and must never run against `:memory:` DBs.
5. **Legacy `v2` snapshot compatibility**: Existing `v2` snapshots have `folders.thumbs_db_msg_id` and `files.thumb_src_folder_id` without `thumb_packs`. Schema migration `version=5` adds the new table/columns idempotently, `PreviewService` reads both new packs and legacy folder `thumbs.db` seamlessly, and Health L2 progressively converts legacy entries to WebP packs.
6. **Disguised extension false positives**: Truncated network downloads must NOT be misclassified as `non_media`. `classify_media_decode_failure` requires complete/prefix non-empty bytes with recognized non-media magic or explicit codec/format rejection (`UnidentifiedImageError` / FFprobe invalid data), never classifying `TimeoutError` / `ConnectionError` / empty bytes as `non_media`.

---

## 4. Verification & Acceptance Criteria

### Test Commands
1. **Fast Unit Suite (excluding slow/integration/frontend/e2e/gui/os_real)**:
   ```powershell
   uv run --frozen pytest -m "not integration and not slow and not frontend and not e2e and not gui and not os_real" -q
   ```
   - **Expected outcome**: Exit code `0`, zero failures, zero unhandled warnings.
2. **New & Targeted Pack / Cache / Health / Migration Suites**:
   ```powershell
   uv run --frozen pytest tests/unit/application/file_system/test_thumb_pack_codec.py tests/unit/application/file_system/test_preview_cache_unified_thumbs.py tests/unit/application/health/test_health_maintenance.py tests/unit/migrations/test_v230_transfer_and_thumbnail_compat.py tests/unit/application/test_concurrency_reliability.py tests/unit/application/transfer/test_transfer_and_share_guards.py -v --tb=short
   ```
   - **Expected outcome**: Exit code `0`, all new and existing tests pass.
3. **Full Non-Frontend Suite (unit + integration + e2e + property)**:
   ```powershell
   uv run --frozen pytest tests/ --ignore=tests/frontend -v --tb=short
   ```
   - **Expected outcome**: Exit code `0`, zero regressions.
4. **Frontend JS Unit Tests (Node.js)**:
   ```powershell
   node --test tests/frontend_js/*.test.mjs
   ```
   - **Expected outcome**: Exit code `0`, all tests pass.
5. **Frontend QtWebEngine Tests (run separately without `--cov`)**:
   ```powershell
   uv run --frozen pytest tests/frontend/ -p no:randomly -v --tb=short
   ```
   - **Expected outcome**: Exit code `0`, all tests pass.
6. **Static Type Check (if mypy is configured in dev group)**:
   ```powershell
   uv run --frozen mypy core_app/application/health core_app/application/file_system/thumbnail/pack_codec.py core_app/application/file_system/thumbnail/pack_publisher.py core_app/application/file_system/preview_cache_manager.py core_app/migrations/schema_migrations.py
   ```
   - **Expected outcome**: Exit code `0`, zero type errors.

### New/Modified Test Cases
- **Pack Codec**: roundtrip encode/decode; 1 MB multi-pack slicing boundary; single oversized entry; invalid magic/version/truncated/out-of-bounds offset rejection; WebP vs JPEG validation; disguised `.jpg` containing UTF-8 text / ZIP / PDF classified as `non_media` while empty/network error is transient.
- **Unified PreviewCacheManager**: `thumbnail_cache` write/read/batch/delete; 50 MB in-memory LRU hit avoids SQLite read & evicts oldest; filling `preview_cache` past 3 GB global cap does **not** evict any `thumbnail_cache` entry; filling `thumbnail_cache` past 200 MB evicts only oldest thumbnails; `quick_check` & `quarantine_and_rebuild` salvages intact `thumbnail_cache` and `chunk_map_cache` rows; one-time `local_thumbs.db` migration moves rows and renames source to `.migrated.<ts>`.
- **Schema Migration v5 & Repositories**: `migrate_main_db` idempotency on `v2` snapshot; `register_thumb_pack` returns overwritten old pack IDs; `compute_pack_liveness` accuracy (0%, 49%, 51%, 100% dead); `TrashRepository.remove_file` & `remove_folder` emit `affected_thumb_pack_ids` only for orphan files and never add pack IDs to `msg_ids_to_delete`.
- **Health Maintenance & Client Lease**:
  - `HealthClientLeaseManager` reserves 2 worker bots + main account while `TransferDispatcher` continues routing normal transfers on remaining unreserved bots.
  - Permanent delete of all files in a pack -> immediate empty-pack Telegram message deletion (0 downloads); >50% dead pack -> compacted into new <= 1 MB pack, cloud DB synced BEFORE old Telegram message deleted; <=50% dead pack -> untouched.
  - Legacy folder `thumbs.db` files upgraded to WebP immutable pack -> old `folders.thumbs_db_msg_id` deleted only after last referencing file migrates.
  - Disguised extension (`notes.txt` renamed to `fake.jpg`) -> recorded `non_media` by `file_hash`, skipped on subsequent passes (even after rename), retried automatically if overwritten with valid image (new hash).
  - Reactive trigger (`request_reactive_repair`) deduplicates concurrent callers, blocks caller until repair completes, then caller succeeds on retry; `TransferDatabaseConnection.quarantine_and_salvage` rescues intact parent/child rows and pauses active tasks.
  - Interrupted mid-slice run resumes from `health_state.json` cursor without re-processing completed IDs; `health.json.log` rotates independently of main `tdrive_*.json.log`.

### Definition of Done
- [ ] All Phase A–F files implemented in execution order with zero unintended edits (`git diff --stat` verified).
- [ ] Zero migration/compatibility logic embedded directly in main application modules; `core_app/migrations/thumbnail_compat.py` no longer generates thumbnails or video animations itself on the production path and hands off detected items to `core_app/application/health/`; `core_app/migrations/README.md` updated to document the new responsibility split.
- [ ] Static thumbnails generated as WebP (`quality=75`) and packed into <= 1 MB uncompressed `TDTP` binary packs; legacy `v2` JPEG / folder `thumbs.db` remains readable and lazily upgradable.
- [ ] Local thumbnails stored in `local_previews.db` `thumbnail_cache` with independent 200 MB disk quota + 50 MB memory LRU.
- [ ] `core_app/application/health/` runs independently with tiered L1/L2/L3 scheduling, dynamic 2-worker + main-account lease, reactive wait-then-resume triggers, `health_state.json` checkpoints, and `health.json.log`.
- [ ] Executor explicitly reports every verification command **run** (with exact pass/fail counts) and any command **skipped** (with concrete reason).

---

## 5. Executor Guardrails
- Strictly limit modifications to the files listed in Section 2 (plus the two 2-line base64 MIME sniffing checks noted in Section 3 for `web/js/modules/file_system/file_list_controller.js` and `web/js/modules/trash/trash_controller.js`).
- If the actual codebase deviates from the plan's assumptions (e.g., a specified symbol cannot be found, or a signature differs), **stop immediately and report the discrepancy**. Do not guess intent or expand scope.
- Never touch `.env`, `file/user_data/` runtime data, or upgrade package versions.
- Keep all code comments, system logs, and documentation in English; communicate with the user in Traditional Chinese.
- After completing edits, run `git diff --stat` and `git status` to confirm no unintended files were modified or created.
