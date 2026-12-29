# System Architecture

TDrive combines a native **PySide6** desktop window (`QtWebEngineWidgets`), an asynchronous Python backend running on **`asyncio` + `qasync`**, and a modular HTML/CSS/JS frontend connected over **`QWebChannel`**.

---

## High-Level Component Architecture

1. **Bootstrap (`main.py`):** Initializes `QApplication`, registers the `tdrive://` Windows protocol handler and `SingleInstanceBridge` (`core_app/presentation/native_ui/link_handler.py`), and coordinates `qasync.QEventLoop` alongside `LoginWindow` and `MainWindow`.
2. **Presentation Layer (`core_app/presentation/`):**
   * `MainWindow` (`native_ui/windows/main_window.py`) renders a frameless Win32 DWM window hosting `QWebEngineView` and native `VideoPlayerWidget` overlays.
   * `Bridge` (`web_bridge/api_bridge.py`) exposes Qt `@Slot` endpoints and `Signal` emitters to JavaScript under `window.tdrive_bridge`.
   * `TDriveService` (`web_bridge/app_service.py`) is the central backend orchestrator wiring databases, `AuthService`, `FileService`, `TransferService`, `ShareService`, `VendorComponentManager`, `UpdateManager`, `StreamBuffer`, `VideoStreamer`, `AudioPlayerManager`, and `PlaylistManager`.
3. **Application & Infrastructure Layers (`core_app/application/`, `core_app/infrastructure/`):** Domain services isolate Telegram MTProto RPCs, encryption, SQLite persistence, caching, and transfers from UI concerns.

### System Flow Diagram

```mermaid
graph TD
    subgraph Frontend_WebUI ["Web-Based Interface (web/)"]
        UI["Main UI, Audio Studio & Help Center"] --> State["AppState & UIManager"]
        UI --> SysJS["SystemManager JS"]
        UI --> API_JS["ApiService JS"]
    end

    subgraph Python_Bridge ["PySide6 Bridge Layer"]
        API_JS -- QWebChannel --> Bridge["api_bridge.py Bridge"]
        Bridge -- Orchestrator --> MS["app_service.py TDriveService"]
    end

    subgraph Core_Services ["Application Services"]
        MS --> AS["AuthService"]
        MS --> FS["FileService, TrashService & DefragWorker"]
        MS --> TS["TransferService & TransferDispatcher"]
        MS --> SS["ShareService"]
        MS --> PS["Preview & Streaming (StreamBuffer, VideoStreamer, AudioPlayerManager)"]
        MS --> SYS["VendorComponentManager & UpdateManager"]
    end

    subgraph Persistence_Layer ["Data, Sync & Worker Pool"]
        FS & TS --> DB[("main_db: In-Memory SQLite + FTS5")]
        DB --> WAL["TransactionLogger + SyncManager"]
        WAL -- AES-GCM Snapshot --> MM["MetadataManager"]
        SS --> SDB[("share_db: In-Memory SQLite + WAL")]
        SDB -- AES-GCM Snapshot --> SMM["ShareMetadataManager"]
        TS --> TDB[("transfer_db: SQLite Queue")]
        TS --> BM["BotManager Worker Pool"]
    end

    subgraph Telegram_Cloud ["Telegram MTProto Storage"]
        MM & SMM & BM -- MTProto --> Telegram["Telegram Servers"]
        Telegram -- Snapshots & Folder Maps --> DB_Snap["Rotated Storage Groups"]
        Telegram -- Document Chunks --> File_Chunks["Encrypted 8 MB Chunks"]
    end

    PS -- Loopback HTTP Range Proxy --> Player["VideoPlayerWidget / AudioPlayerManager / Web UI"]
    File_Chunks -- On-Demand Decrypt --> PS
```

---

## `QWebChannel` Bridge & Concurrency Model

JavaScript (`web/js/core/api_service.js`) communicates with Python (`core_app/presentation/web_bridge/api_bridge.py`) through three distinct dispatch patterns:

| JS Method | Python Mechanism | Behavior & Use Case |
| :--- | :--- | :--- |
| `_callBridge(name, ...args)` | Fast local `@Slot` | Invokes synchronous local helpers (native file dialogs, window controls, clipboard, graphics profile) directly without nested `QtEventLoop` re-entrancy. Retries `ErrorCode.BUSY` up to **2 times** (**80 ms** delay) if a slot explicitly reports it. |
| `_callBridgeSignal(name, signal, ...args)` | `_run_background_task` + `Signal` | Launches work via `SharedState.create_background_task()` and delivers `{data, request_id}` on `queryResultReady` (or dedicated operation signals). File CRUD, settings, folder tree, audio/playlist, and transfer operations dispatch exclusively through this path (`_wait_for_async`, `_async_call`, `Bridge._is_busy`, and `_callBridgePreferSignal` have been retired). Enforces a **30,000 ms** default JS-side timeout (`ErrorCode.TIMEOUT`). |
| `_fireAndForget(name, ...args)` | `_fire_and_forget` | Schedules background preload/telemetry tasks (`preload_image`, `preload_audio`) without awaiting a response. |

#### Transfer Thread-Safety Split

Transfer slots separate event-loop state mutations from blocking SQLite I/O:
* **Event-loop execution (no `asyncio.to_thread`):** Coroutine scheduling (`upload_files_async`, `upload_folder_async`, `download_items_async`, `upload_folder_with_policy_async`, `upload_folder_with_policies_async`, `resume_transfer_async`), `PrioritySemaphore.reorder_waiters` (`reorder_transfers_async`), task cancellation sets (`_cancelled_task_ids`, `_network_paused_task_ids`, `_active_sub_tasks`), and `FileStatusWatcher` mutations.
* **Worker-thread offloading (`asyncio.to_thread`):** Blocking `transfer_db` / `main_db` SQLite reads and writes inside `cancel_transfer_async`, `pause_transfer_async`, `get_incomplete_transfers_async`, `get_all_file_statuses_async`, `get_initial_stats_async`, and conflict checks.

### SharedState & Single-Flight Reconnection

`SharedState` (`core_app/core/shared_state.py`) holds the active Telethon `client`, `clients_pool`, `api_id`, `api_hash`, `group_id` / active rotation state, `loop`, and background task tracking:

* **GC-Safe Background Tasks:** All fire-and-forget tasks must be scheduled via `create_background_task()` so strong references are retained until completion.
* **Single-Flight Reconnect:** `ensure_client_connected()` (`core_app/core/utils.py`) serializes Telegram reconnect attempts behind a per-event-loop `asyncio.Lock` (`_reconnect_lock`) and notifies UI listeners via `connection_emitter('lost' | 'restored')` with exponential backoff (`5s` up to `30s`), mirroring reconnected clients into `TelegramClientHub`.

### Unified `TelegramClientHub` (`core_app/infrastructure/telegram/client_hub/`)

`TelegramClientHub` centralizes Telegram client registration, shared FloodWait cooldowns (`bind_cooldown_store`), per-client concurrency slots, sender-aware routing, priority scheduling, cancellation, and directionally isolated background throttling:

* **Typed Request Form (`request.py`):** Sparse dataclasses (`ClientTarget`, `ClientRouting`, `ClientPayload`, `ClientTraffic`, `ClientReliability`, `ClientObservability`, `ClientRequest`) with strict `from_dict()` / `to_dict()` validation and thread-safe `ClientCancelToken`.
* **Sender-Aware Routing (`sender_cache.py`, `hub.py`, `operations.py`):** Global bounded LRU `SenderMetadataCache` keyed by `(group_id, raw_msg_id)` (write-through from uploads and `MetadataManager.save_map_file`). Under `RoutingPolicy.OWNER_BOT_OR_MAIN`, bot-uploaded messages route to `[owner_bot, main_client]`; any empty response from a non-main bot releases that bot's slot first and automatically retries `main_client` to prevent megagroup bot-to-bot `MessageEmpty` false positives.
* **Priority Scheduler & Cancellation (`scheduler.py`):** 6 FIFO `deque` queues (`P0_CRITICAL_CONTROL` through `P5_BACKGROUND_MAINTENANCE`) computing live dispatch-time aging (capped at `P3_USER_TRANSFER`), skipping saturated candidates (no cross-client Head-of-Line blocking), reserving 1 main-account control slot for `P0` alongside `main_data_slots=2` / `worker_slots_per_bot=4`, and supporting thread-safe `cancel()`, `cancel_group()`, and `cancel_group_prefix()` (marshalled via `loop.call_soon_threadsafe`). Video streams split `stream:prewarm:{file_id}` from `stream:active:{file_id}` so seeking/hover cancels never kill active playback.
* **Directional Auto-Throttling (`throttle.py`):** `DirectionalThrottleController` maintains strictly isolated `DOWNLOAD` and `UPLOAD` lanes triggered by `P1`+`P2` requests (`DOWNLOAD` demand caps only `download_limiter`; `UPLOAD` caps only `upload_limiter`), exposing reusable `reset()` for logout vs. permanent `shutdown()` on app exit. `RealtimeDemandController` delegates to `ThrottleLane.DOWNLOAD` for backward compatibility.

---

## Streaming Proxy & Multi-Format Preview Pipeline

### 1. Local Loopback HTTP Proxy (`VideoStreamer`)

`VideoStreamer` (`core_app/application/preview/video/player.py`) runs an `aiohttp` HTTP server bound strictly to `127.0.0.1` on an ephemeral port (`0`), secured with a per-session `secrets.token_urlsafe(16)` query `token`:

| Route | Response | Purpose |
| :--- | :--- | :--- |
| `GET /stream/{file_id}` | `200 OK` / `206 Partial Content` | Handles HTTP `Range` requests with explicit audio MIME mappings (`AUDIO_MIME_TYPES` for `.mp3`, `.wav`, `.flac`, `.ogg`, `.opus`, `.m4a`, `.wma`, `.aac`) and video streaming for VLC. |
| `GET /thumb/{file_id}` | Image bytes | Serves decrypted gallery thumbnails directly over HTTP rather than base64 over `QWebChannel`. |
| `GET /preview/img/{map_id}` | Image bytes | Serves 1080p progressive image previews or originals for the gallery lightbox. |
| `GET /preview/video/{map_id}` | Video bytes | Serves encrypted/cached video preview clips or thumbnails. |
| `GET /preview/doc/{map_id}?full=0\|1` | PDF bytes | Serves converted/decrypted PDF documents to embedded PDF.js. |
| `OPTIONS /preview/doc/{map_id}` | CORS/Range preflight headers | Handles CORS/Range preflight for embedded PDF.js requests. |
| `GET /tg_thumb/{chat_id}/{msg_id}` | Image bytes | Streams cached Telegram channel/chat message thumbnails for the Telegram Browser. |
| `GET /tg_preview/{chat_id}/{msg_id}` | Media bytes | Streams full Telegram media previews for the Telegram Browser viewer. |
| `GET /tg_avatar/{entity_id}` | Image bytes | Streams cached Telegram user/channel avatars. |

### 2. Chunk Buffering & Two-Tier Preview Caching

* **`StreamBuffer` (`core_app/application/preview/buffer.py`):**
  * Reads virtual byte offsets mapped onto **8 MB** (`file_processor.CHUNK_SIZE`) encrypted Telegram chunks.
  * Maintains a **128 MB** Tier-1 in-memory `OrderedDict` LRU cache (`(file_id, chunk_index) -> decrypted_bytes`), plus an LRU cache of up to 64 chunk maps.
  * Deduplicates concurrent chunk fetches via `_active_downloads` `asyncio.Future` tracking and triggers dynamic readahead on sequential playback.
* **`PreviewCacheManager` (`core_app/application/file_system/preview_cache_manager.py`):**
  * Tier-2 SQLite-indexed encrypted disk cache (`local_previews.db`) shared across video chunks, audio chunks, documents, images, and text previews.
  * Enforces a **3 GB** (`MAX_TOTAL_CACHE_SIZE`) global cap, a **512 MB** minimum free-disk watermark (`MIN_FREE_DISK_BYTES`), and per-category quotas:
    * `video_chunk`: **1.5 GB**
    * `audio_chunk`: **800 MB**
    * `document`: **500 MB**
    * `image`: **300 MB**
    * `text`: **200 MB**

### 3. Media & Document Preview Providers

* **Video & Audio Playback:**
  * `VideoPlayerWidget` (`native_ui/widgets/video_player_widget.py`) embeds `python-vlc` using the externally managed VLC runtime (`vlc/libvlc.dll`), streaming from `VideoStreamer.get_stream_url(file_id)`.
  * `AudioPlayerManager` (`application/preview/audio/player.py`) drives headless `python-vlc` audio playback (`mp3`, `wav`, `flac`, `ogg`, `opus`, `m4a`, `wma`, `aac`) paired with `PlaylistManager` (`playlists.json` scoped per `api_id` and reconciled against `main_db` by `map_id` / `file_hash`).
* **Documents (`DocumentPreviewer`, `application/preview/document/viewer.py`):** Renders PDFs via `PyMuPDF` (`fitz`) and converts Office formats (`.doc`, `.docx`, `.xls`, `.xlsx`, `.ppt`, `.pptx`, `.odt`, `.ods`, `.odp` — `OFFICE_DOCUMENT_EXTENSIONS` in `app_info.py`) using isolated headless LibreOffice (`soffice.exe`).
* **Text & Code (`TextPreviewer`, `application/preview/text/viewer.py`):** Supports 35+ file extensions mapped in `LANGUAGE_MAP` for `highlight.js`, reading in **256 KB** (`WINDOW_SIZE`) windows, with UTF-8 fast-path decoding before bounded `chardet` fallback, a **128 MB** Tier-1 uncompressed memory LRU, and gzip-compressed Tier-2 persistence.
* **Images & Thumbnails (`ImagePreviewer`, `ThumbnailManager`, `ThumbnailPackPublisher`):** `ImagePreviewer` produces 1080p JPEG previews backed by a **100 MB** `LRUCache` (`evict_idle` cleanup). Newly generated static thumbnails are encoded as WebP (`quality=75`, max 400px), cached in `PreviewCacheManager`'s unified `thumbnail_cache` BLOB table inside `local_previews.db` (independent **200 MB** disk quota and **50 MB** in-memory LRU), and uploaded via `ThumbnailPackPublisher` into immutable uncompressed binary `TDTP` packs (<= 1 MB).
* **Derived-Data & Local-DB Health Maintenance (`core_app/application/health/`):** `HealthMaintenanceService` runs tiered L1/L2 maintenance loops backed by `health_state.json` checkpoints and a dedicated rotating `health.json.log`. It routes cloud checks and repairs through `TelegramClientHub` (`P1` foreground / `P4` background & reactive / `P5` L2 & GC) using `OWNER_BOT_OR_MAIN` with main-account fallback instead of lease locking, triggers immediate empty-pack deletion and >50% dead-space compaction on mutations, upgrades legacy `v2` folder `thumbs.db` packages lazily to WebP packs, classifies disguised extensions (`non_media`) by `file_hash`, and supports single-flight reactive wait-then-resume repairs.

---

## Frontend Architecture & Performance

The Web UI (`web/`) uses modular controllers and views coordinated by `AppState` (`web/js/core/state.js`) and `UIManager` (`web/js/core/ui_manager.js`):

* **Virtual Scrolling & Event Delegation:**
  * `FileListView` (`web/js/modules/file_system/file_list_view.js`) switches to virtualized DOM windowing when folder listings exceed `VIRTUAL_SCROLL_THRESHOLD = 100` items and delegates pointer/drag events on `#file-list-body`.
  * `AudioStudioView` (`web/js/modules/audio/audio_studio_view.js`) enables virtualized track rendering above `VIRTUAL_SCROLL_THRESHOLD = 200` tracks.
* **HTTP Media Rendering:** Gallery thumbnails, lightbox images, and PDFs stream from `VideoStreamer` loopback URLs rather than base64 IPC payloads.
* **Idle GPU Optimization:** Continuous idle CSS animations were removed so Qt WebEngine does not burn GPU cycles when the window is static.
* **Interactive Help & System Modules:** `HelpCenter` (`web/js/modules/help/help_center.js`) provides cross-tab search across Guides, Shortcuts, FAQ, and live Diagnostics, while `SystemManager` (`web/js/modules/system/system_manager.js`) handles on-demand runtime component downloads and user-approved update prompts.
