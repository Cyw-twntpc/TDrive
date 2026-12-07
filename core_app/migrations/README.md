# TDrive 資料遷移與向下相容說明（`core_app/migrations/`）

本資料夾集中管理 TDrive 的資料結構遷移（Schema Migration）與金鑰／加密格式向下相容（Cryptographic Migration）邏輯。**應用程式主體禁止直接內嵌舊版相容程式碼**；所有跨版本相容邏輯均須定義於此處，並由主體透過公開介面呼叫。

---

## 1. 相容性政策與最低支援版本

- **最低支援資料版本（`MIN_SUPPORTED_DATA_VERSION`）：`v2`**
- **目前資料格式版本（`CURRENT_DATA_VERSION`）：`v2`**
- **v1 資料處理原則：** 所有 `v1` 舊格式（本地 `500,000` 次迭代憑證、雲端 `100,000` 次迭代與固定鹽 `b"TDRIVE_FIXED_SALT_V1"` 快照／Map 檔、單純字串串接 `SHA-256(password + salt)` 檔案區塊與快取、早期缺少 `folder_type`／`icon_data`／`thumb_src_folder_id` 等欄位的 SQLite 快照）**已正式停止支援**，不再保留於主體程式或遷移清單中。

---

## 2. `v2` 基準格式規格（Current Baseline）

| 資料類別 | 現行 (`v2`) 規格 | 主體呼叫入口 |
| :--- | :--- | :--- |
| **本地憑證與 Session** (`local`) | `PBKDF2-HMAC-SHA256`、`600,000` 次迭代、Salt = `SHA-256("tdrive-salt-{api_id}")`、Pepper + HWID、`AES-256-GCM` | `crypto_handler.decrypt_secure_data` -> `try_decrypt_legacy_secure_payload()` |
| **雲端資料庫快照與 Map 檔** (`cloud_db`) | `PBKDF2-HMAC-SHA256`、`600,000` 次迭代、Per-account domain salt `SHA-256("tdrive-cloud-db-v2:{api_id}")`、`AES-256-GCM` | `MetadataManager` / `ShareMetadataManager` -> `decrypt_with_migrations(..., scope="cloud_db")` |
| **檔案區塊與加密快取** (`file_chunk`) | `HMAC-SHA256(key=salt, msg=b"tdrive-file-key-v2:" + password)`、`AES-256-GCM`；`PreviewCacheManager` 雜湊索引 `SHA-256("tdrive-cache-v2:" + hash)` | `telegram_comms` / `file_processor` / `StreamBuffer` / `PreviewCacheManager` -> `decrypt_with_migrations(..., scope="file_chunk")` |
| **全域訊息 ID** | 64-bit `(group_index << 32) | raw_msg_id`（`group_index >= 1`） | `core_app/core/utils.py` |
| **SQLite Schema** (`main_db` / `share_db`) | 包含 `folders.folder_type`、`folders.icon_data`、`folders.thumbs_db_*`、`files.thumb_src_folder_id`、`files.has_thumb` 與 `idx_trash_type_item` | `DatabaseConnection._create_tables` -> `migrate_main_db(cursor)`；`ShareDatabaseConnection._create_tables` -> `migrate_share_db(cursor)` |
| **WAL 備份日誌** | 二進位長度＋CRC32 幀格式，搭配 `PRAGMA user_version` 與 `.bak.epoch` | `TransactionLogger.replay()` |

---

## 3. 模組結構與擴充規範（未來 `v2 -> v3+`）

- [registry.py](file:///d:/python_project/TDrive/core_app/migrations/registry.py)：定義 `MIN_SUPPORTED_DATA_VERSION`、`CURRENT_DATA_VERSION`、`SchemaMigration` 資料結構與執行器 `run_schema_migrations()`（僅執行 `version > MIN_SUPPORTED_DATA_VERSION` 之步驟）。
- [schema_migrations.py](file:///d:/python_project/TDrive/core_app/migrations/schema_migrations.py)：存放 `MAIN_DB_MIGRATIONS` 與 `SHARE_DB_MIGRATIONS`，所有 SQL 遷移函式皆須具**冪等性（idempotent）**（例如先檢查 `PRAGMA table_info` 再執行 `ALTER TABLE`）。
- [crypto_migrations.py](file:///d:/python_project/TDrive/core_app/migrations/crypto_migrations.py)：依領域（`local`、`cloud_db`、`file_chunk`）管理舊金鑰派生提供者。未來若將演算法升級至 `v3` 時，須將現行 `v2` 金鑰派生函式移入此處註冊為 fallback provider，嚴禁直接把 fallback 分支寫進 `crypto_handler.py`、`metadata_manager.py` 或 `dispatcher.py`。

> 每次新增遷移函式或調整 `MIN_SUPPORTED_DATA_VERSION` 時，請同步更新下方「兼容歷程紀錄」。

---

## 4. 兼容歷程紀錄（Compatibility & Migration History）

| 資料版本 | 發布／異動日期 | 相容範圍與核心格式 | 狀態 | 備註 |
| :--- | :--- | :--- | :--- | :--- |
| **`v1`** | 2025 – 2026-12 | 本地 PBKDF2 `500,000` 次迭代；雲端 PBKDF2 `100,000` 次迭代 ＋ 固定鹽 `b"TDRIVE_FIXED_SALT_V1"`；區塊 `SHA-256(password + salt)`；無 `folder_type`／`thumb_src_folder_id` 欄位之早期快照與無 `.bak.epoch` 舊 WAL | **已退役／停止支援（Dropped）** | 自 2026-12-08 專案最低相容基準調整為 `v2` 起移除所有 `v1` 兼容實作。 |
| **`v2`** | 2026-12-08 | 本地／雲端均採 PBKDF2 `600,000` 次迭代、雲端改用 `tdrive-cloud-db-v2:{api_id}` 帳號網域鹽、區塊／快取改用 `HMAC-SHA256`（`tdrive-file-key-v2:`）、完整 `folders`/`files`/`trash_metadata` 索引與 `VACUUM` + WAL epoch 機制 | **現行基準暨最低相容版本（Current Floor）** | 主體統一透過 `core_app/migrations/` 掛鉤呼叫，為未來 `v3+` 保留擴充介面。 |
