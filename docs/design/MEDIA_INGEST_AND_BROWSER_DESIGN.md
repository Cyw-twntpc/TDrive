# TDrive Web Media Ingest and Resource Browser Workspace Design Specification

> **Document Status:** Design Specification (Unimplemented) (`2026-12-14`)  
> **Target Platform:** TDrive Desktop Client (Windows x64 / Python 3.10+ / `PySide6==6.10.1` + `Telethon==1.42.0` + `aiohttp==3.13.3`)

---

## Vision and Product Positioning

This specification defines the complete target architecture for **TDrive** covering web media parsing/downloading, isolated authenticated stream sniffing, and Telegram media ingest, unifying URL downloads, member-site stream sniffing, and Telegram channel/group media migration inside a dedicated **Resource Browser Workspace** integrated with TDrive's storage and streaming core.

### Core Design Pillars

* **Three-stage media pipeline:** `multi-entry parsing` -> `scenario-specific fetch & packaging (lossless muxing / zero-disk Range-resumable memory streaming / isolated sniffing / TG zero-traffic direct forward)` -> `cloud persistence (8 MB AES-256-GCM chunks or dedicated forward channel)`.
* **Full integration with existing storage & streaming:** primary encrypted uploads reuse `crypto_handler.py` (`AES-256-GCM`) and `TransferDispatcher` worker bot pooling; `StreamBuffer` and `VideoStreamer` serve local HTTP Range playback; all schema additions go through `core_app/migrations/schema_migrations.py`.
* **Non-blocking native workspace host:** `MediaWorkspaceWidget` is mounted inside `MainWindow.stacked_widget` alongside `web_view` and `player_widget` (avoiding Windows `QWebEngineView` over-HTML Z-order glitches), while an isolated `QWebEngineProfile` separates browsing cookies and interceptors from the main Cloud Drive UI.

---

## 1. Architecture Decision Summary

| # | Decision Topic | Target Design |
| :--- | :--- | :--- |
| **1** | **Workspace host & player return** | Add a 5th "Resource Browser" entry to `#nav-rail` (`web/index.html`) that switches `MainWindow.stacked_widget` (`core_app/presentation/native_ui/windows/main_window.py`) to `MediaWorkspaceWidget`. Keep loaded tabs resident in memory across page switches, auto-mute/pause background browser media when hidden, and track `_return_widget` in `MainWindow.handle_play_video()` / `close_player()` so closing a preview returns to `MediaWorkspaceWidget` rather than hardcoding `self.web_view`. |
| **2** | **Decoupled Telegram view & Web tabs** | Host the **Telegram Resource Browser** as an **independent switchable view** (`Web Browser` <-> `Telegram Resource Browser`) decoupled from the `QWebEngineView` tab bar, eliminating heterogeneous native-tab edge cases. Web tabs support `Ctrl+T`/`W`/`L`/`Tab`, `createWindow()` interception, a New Tab bookmark grid, and lazy tab restoration via `file/user_data/browser_state.json`. |
| **3** | **Full Telegram Resource Browser** | Provide full dialog browsing (All / Channels / Groups / Private Chats / Saved Messages filters, Forum Topics tree expansion, search, **Chat Timeline** and **Pure Media Grid** dual views, batch selection), auto-hiding TDrive internal storage, share relay, and forward channels. Support preview without ingest via `/tg_preview/{chat_id}/{msg_id}?token=...` Range streaming in `VideoStreamer`. |
| **4** | **Smart omnibox routing (`<10ms`)** | Clear media URLs open the right-side download panel (falling back to loading the web page on parse/auth failure); `t.me/` / `tg://` links switch directly to the **Telegram Resource Browser** and locate the target chat/message; normal URLs or search terms open a web tab immediately and light up a **"Downloadable media (N)"** badge when candidate streams or `downloadRequested` events are captured. |
| **5** | **Strategy 1: `yt-dlp.exe` + `FFmpeg` lossless muxing** | Add `FFmpeg` (LGPL build: `ffmpeg.exe`/`ffprobe.exe`) to `VENDOR_COMPONENTS` in `core_app/core/app_info.py` with SHA-256 verification. Deploy standalone `yt-dlp.exe` + full `deno.exe` (`>= 2.3.0`, passed via `--js-runtimes deno:<path>`) under `vendor/yt-dlp/versions/<ver>/` with atomic `active_version.txt` pointer switching (avoiding Windows locked-`.exe` overwrite failures), `is_trusted_download_url()`, and `SHA2-256SUMS` verification. Default to lossless `-c:v copy -c:a copy` (`.mp4` `+faststart` vs `.mkv`), reuse source thumbnail bytes in `_generate_upload_previews()`, and add VLC audio-track/subtitle menus in `VideoPlayerWidget`. |
| **6** | **Strategy 2: Unbounded zero-disk streaming with Range chunk resume** | Applies to single-track HTTP media with known `Content-Length` (**no 2 GB size cap**; unknown length or streams requiring remuxing/`+faststart` fall back to Strategy 1). Generates a random 256-bit `virtual_hash` (`secrets.token_hex(32)`), persists `(virtual_hash, etag, last_modified, content_length)` in `transfer_history.db` (with placeholder `sub_tasks.local_path`), and streams 8 MB encrypted chunks via `TransferDispatcher.dispatch_upload_stream()`. Resumes from contiguous completed prefix `k * 8 MB` via `Range: bytes=<k * 8MB>-` (`If-Range: <ETag>`); cleans orphan chunks and restarts if Range/ETag validation fails. Uses a dedicated `ingest_history` table in `transfer_history.db` for persistent duplicate-URL prompts. |
| **7** | **Strategy 3: Isolated authenticated sniffing (Qt 6.10.1 verified)** | Uses `QWebEngineProfile("tdrive_browser_profile")` at `file/user_data/browser_profile/` (isolated cache unaffected by `MainWindow`'s startup `clearHttpCache()`, no `QWebChannel`, `LocalContentCanAccessFileUrls=False`, block `file://` and untrusted `tdrive://`, configurable desktop UA override, one-click session clear). Uses non-blocking `QWebEngineUrlRequestInterceptor` candidate capture + secondary `aiohttp` `GET` (<= 64 KB) + injected JS `navigator.requestMediaKeySystemAccess()` EME DRM hook + `downloadRequested` `cancel()`-and-refetch + ephemeral per-task Netscape `cookies.txt` for `yt-dlp.exe` (in-memory cookies for `aiohttp`). |
| **8** | **Strategy 4: Default zero-traffic direct forward + `forward_db` + Share v2** | Zero-traffic direct forward to dedicated private unencrypted forward channels (`TDrive_Forward_Vault_<api_id>_<idx>`) is the **default** ingest mode for Telegram sources (with clear UI labeling/disclosure that forwarded items are stored unencrypted on Telegram and isolated from encrypted primary storage groups), automatically falling back to encrypted download-and-upload on `noforwards` / `ChatForwardsRestrictedError`. Includes independent `forward_db` with `forward_channels` multi-channel rotation, `main_db.files.forward_ref_id` migration, `StreamBuffer`/`DownloadStrategy`/`TrashRepository` ref-count integration, `tg_file_unique_id` dedup, and **Share Package v2** zero-traffic relay sharing. |
| **9** | **Network proxy (`ingestProxy`)** | Provide an optional `ingestProxy` (HTTP/SOCKS5) setting in `SettingsManager`, applied uniformly to `yt-dlp`, `FFmpeg`, `aiohttp`, and isolated browser WebEngine flags. |
| **10** | **Multi-entry triggers & folder target** | Support `tdrive://ingest` in `link_handler.py` with backward-compatible `SingleInstanceBridge` JSON payloads, optional `clipboardWatchMediaUrls` detection, and right-side download panel folder selection (`lastIngestFolderId = null` dynamically resolving to `main_db` root `TDrive`). |

---

## 2. System Architecture and Data Flow

```mermaid
flowchart TD
    subgraph EntryLayer["Multi-entry Triggers"]
        Omnibox["Resource Browser Workspace\n(smart omnibox / new tab / bookmarks)"]
        Clipboard["ClipboardLinkMonitor\n(optional media URL detection)"]
        Protocol["tdrive://ingest protocol\n(SingleInstanceBridge)"]
    end

    Omnibox --> Router["IngestUrlRouter\n(<10ms regex fast decision)"]
    Clipboard --> Omnibox
    Protocol --> Omnibox

    Router -->|Clear media / playlist / direct link| Panel["Right-side slide-out download panel"]
    Router -->|t.me/ or tg://| TgView["Telegram Resource Browser\n(timeline / media grid / /tg_preview/ stream)"]
    Router -->|Normal site / homepage / search| WebTab["QWebEngineView web tab\n(isolated profile + non-blocking capture)"]

    WebTab -->|Non-blocking candidate -> aiohttp inspect / JS EME| Badge["Omnibox badge / downloadRequested cancel+refetch"]
    Badge --> Panel
    TgView -->|Default zero-traffic forward or fallback encrypt| Panel

    subgraph StrategyLayer["Four Ingest Strategy Pipelines"]
        S1["Strategy 1: yt-dlp.exe + FFmpeg lossless muxing"]
        S2["Strategy 2: Unbounded memory stream + HTTP Range chunk resume"]
        S3["Strategy 3: captured headers/cookies -> S2 or yt-dlp/FFmpeg"]
        S4["Strategy 4: TG zero-traffic forward (noforwards -> encrypted upload)"]
    end

    Panel --> S1
    Panel --> S2
    Panel --> S3
    Panel --> S4

    subgraph StorageLayer["Transfer Core & Storage"]
        Queue["TransferService (web_ingest queue + ingest_history)"]
        Disp["TransferDispatcher (dispatch_upload / dispatch_upload_stream)"]
        MainDB["main_db (files + forward_ref_id via migration)"]
        FwdDB["forward_db + rotating unencrypted forward_channels"]
    end

    S1 --> Queue
    S2 --> Queue
    S3 --> Queue
    Queue --> Disp --> MainDB
    S4 -->|Default direct forward| FwdDB --> MainDB
    S4 -->|noforwards fallback| Queue
```

### Smart Omnibox and Sniffing Data Flow

```mermaid
flowchart LR
    Input["User presses Enter in omnibox"] --> CheckUrl{"Is it a valid URL?"}
    CheckUrl -->|No (keyword)| Search["Open web tab with configured search engine"]
    CheckUrl -->|Yes| CheckTg{"Is it t.me / tg:// ?"}
    CheckTg -->|Yes| JumpTg["Switch to TG Resource Browser and locate chat/message"]
    CheckTg -->|No| CheckPattern{"Matches known media pattern\nor suffix? (.mp4/.m4a/.mp3 etc.)"}
    CheckPattern -->|Yes| OpenPanel["Open right-side download panel for parsing"]
    OpenPanel -->|Parse failed / auth needed| FallbackWeb["Load the URL in a web tab"]
    CheckPattern -->|No (normal site)| LoadWeb["Load the web page immediately"]
    LoadWeb --> Sniff["Non-blocking interceptor queues URL + headers\n+ JS hook monitors requestMediaKeySystemAccess"]
    Sniff -->|Secondary aiohttp GET (<=64 KB) confirms non-DRM media| Badge["Omnibox lights up 'Downloadable media (N)' badge"]
    Sniff -->|Widevine / SAMPLE-AES / ContentProtection| DrmMsg["Mark DRM-protected (unsupported)"]
    LoadWeb -->|downloadRequested| CancelRefetch["Cancel browser disk download & refetch via ingest pipeline"]
    Badge --> OpenPanel2["Open right-side download panel"]
    CancelRefetch --> OpenPanel2
```

---

## 3. Codebase Integration Matrix

Every integration point aligns with existing TDrive modules (`core_app/`, `web/`, `TDrive.spec`):

| Component / Contract | Existing Behavior | Required Integration Design |
| :--- | :--- | :--- |
| **`MainWindow.stacked_widget`** | `main_window.py` switches to `player_widget` on `handle_play_video()`, and `close_player()` unconditionally calls `setCurrentWidget(self.web_view)`. | Record `_return_widget` before entering `player_widget` so closing a preview returns to `MediaWorkspaceWidget` when launched from the workspace. |
| **WebEngine cache & interceptor** | `main_window.py` calls `self.web_view.page().profile().clearHttpCache()` at startup and mounts `LocalMediaRequestInterceptor` (local schemes + `127.0.0.1` `/thumb/`, `/preview/`, `/stream/`). | **Do not reuse** `LocalMediaRequestInterceptor` or the default profile. Use an isolated `QWebEngineProfile` with dedicated cache/storage paths, no `QWebChannel`, and `LocalContentCanAccessFileUrls=False`. |
| **Main UI nav switch** | `switchPage()` is an internal frontend JS function. | Workspace left-rail actions call JS via `Bridge` / `runJavaScript` when returning to Cloud Drive views, safely handling hidden `web_view` state. |
| **`TransferDispatcher` upload entry** | `dispatch_upload()` relies on `os.path.getsize()` and `fp.stream_split_and_encrypt(file_path)`. | Add `TransferDispatcher.dispatch_upload_stream(...)` accepting an async 8 MB chunk iterator and starting part offset for Strategy 2. |
| **`transfer_db` schema** | `transfer_database.py` already defines `sub_tasks.stage TEXT DEFAULT 'init'`, while `sub_tasks.local_path` is `TEXT NOT NULL`. | Strategy 2 writes a deterministic placeholder string (e.g., `stream://<task_id>`) into `local_path` and stores stream resume metadata in `file_details_json`. |
| **Thumbnail generation** | `upload_strategy.py` -> `_generate_upload_previews()` extracts frames from a local `file_path` via `VideoThumbnailGenerator`. | Support an optional `external_thumb_bytes` input in `_generate_upload_previews()` (validated/encoded as JPEG) so Strategy 1/2 skip frame extraction when source thumbnails are available. |
| **`VENDOR_COMPONENTS` & packaging** | `core_app/core/app_info.py` defines `vlc` and `LibreOffice` with pinned SHA-256; `vendor_manager.py` handles resumable download + SHA-256 + extraction; `TDrive.spec` excludes `core_app/vendor/`. | Register `ffmpeg` in `VENDOR_COMPONENTS`, update `scripts/build_installer.py --generate-vendor-checksums`, and maintain `TDrive.spec` vendor exclusions. |
| **`SettingsManager` naming** | All `DEFAULT_SETTINGS` keys use `camelCase`. | All new keys follow `camelCase` (`ingestTempDir`, `lastIngestFolderId`, `ingestProxy`, etc.). |
| **`link_handler.py` IPC** | `SingleInstanceBridge` currently sends/parses `{"share_link": ...}` over `QLocalSocket` with `OK\n` ACK. | Preserve backward compatibility for `{"share_link": ...}` alongside new `{"action": "ingest", ...}` payloads. |
| **`main_db.files` schema** | `files` table is created in `database.py` (`hash TEXT UNIQUE NOT NULL`); schema updates belong in `core_app/migrations/schema_migrations.py` (`MAIN_DB_MIGRATIONS`). | Add `forward_ref_id` via an idempotent `SchemaMigration` in `schema_migrations.py` and document it in `core_app/migrations/README.md` — never inline `ALTER TABLE` logic outside `core_app/migrations/`. |
| **Chunk-less forwarded files** | `download_strategy.py` raises `"Unable to retrieve file chunks from cloud."` when `chunks` is empty; `buffer.py` keys streaming on `_get_chunk_map(file_id)`; `share_packager.py` skips rows without `map_msg_id` or `hash`. | Update `DownloadStrategy`, `StreamBuffer`, `TrashRepository` (ref-counting), `UploadStrategy`/dedup (`tg_file_unique_id`), and `ShareService` / `share_packager.py` (Share Package v2). |

---

## 4. Multi-Tab Resource Browser Workspace Design

### 4.1 Visual Host and Main UI Integration

1. **Navigation rail entry:** add a 5th entry (`data-page="browser"`, "Resource Browser") in `#nav-rail` of `web/index.html` that notifies `MainWindow` via `Bridge` to switch `MainWindow.stacked_widget` to `MediaWorkspaceWidget`.
2. **Independent workspace container (`MediaWorkspaceWidget`):**
   - Mounted as a peer of `web_view` and `player_widget` in `MainWindow.stacked_widget`, avoiding `QWebEngineView` Z-order issues over HTML modals/dialogs.
   - **Theme & keep-alive:** follows `MainWindow.apply_theme("light" | "dark")`. Switching back to Cloud Drive or Transfer Center keeps `MediaWorkspaceWidget` and active web sessions resident in memory while muting (`page().setAudioMuted(True)`) or pausing background web media (restoring state on return).
   - **Left navigation strip:** *presentation details marked TBD in §9*.
   - **Player return tracking:** `MainWindow.handle_play_video()` records the active widget (`_return_widget`) before switching to `player_widget`, and `close_player()` returns to `_return_widget`.

### 4.2 View Switcher, Web Tabs, and Lazy Restoration

- **Top-level view switcher (`Web Browser` <-> `Telegram Resource Browser`):**
  - The workspace switches cleanly between the **Web Tabs** area and the **Telegram Resource Browser** panel via a dedicated header switcher (and automatically switches to Telegram when entering a `t.me/` or `tg://` link in the omnibox).
  - Every tab in the Web Tab bar is a homogeneous `QWebEngineView` tab, simplifying drag ordering, keyboard shortcuts, omnibox synchronization, and session persistence.
- **Web tabs:**
  - Support `+` create, close button, middle-click close, favicon, title, loading progress, and shortcuts `Ctrl+T` (new tab), `Ctrl+W` (close current), `Ctrl+L` (focus omnibox), `Ctrl+Tab` (cycle tabs).
  - Intercept `QWebEnginePage.createWindow()` so `target="_blank"` / `window.open()` opens a new workspace tab instead of a standalone OS window.
- **New Tab page:**
  - Centered omnibox supporting single URL / search terms and multi-line batch URL paste (which triggers batch parsing into the right-side download panel).
  - Bookmark shortcut grid (add/edit name/URL/delete) persisted in `file/user_data/browser_state.json`.
- **Lazy tab restoration:**
  - Persist open tab metadata (`tab_id`, `url`, `title`, `active`) to `file/user_data/browser_state.json` (no passwords).
  - On startup, create lightweight placeholder skeletons for inactive tabs and instantiate `QWebEngineView` only when selected; on close, call `view.page().deleteLater()` and `view.deleteLater()`.

### 4.3 Right-Side Slide-Out Download Confirmation Panel

- Resizable/collapsible `QSplitter` right pane (~360–420px wide) sitting alongside the main view without covering web content.
- Displays:
  - **Parse summary card:** thumbnail, title, source domain, duration/estimated size, strategy label (`yt-dlp mux` / `memory stream` / `sniffed stream` / `TG direct forward` / `TG download & encrypt`).
  - **Quality & track selection:** resolution/quality dropdown, audio-only vs muxed mode, multi-language subtitle checklist (`embed` vs `external_srt`).
  - **Playlist controls:** expandable item selection list, select all/invert, and "Create playlist subfolder (default on)".
  - **Telegram source transfer indicator:** defaults to `Zero-traffic direct forward` (shows clear notice when `noforwards` forces fallback to `Download & encrypt upload`).
  - **Cloud destination:** initializes from `SettingsManager.get("lastIngestFolderId")` (`null` dynamically resolves to the `main_db` root folder `TDrive`), embeds a folder-tree quick picker + inline "New Folder", and persists the confirmed folder ID.

---

## 5. Detailed Specifications of the Four Ingest Strategies

### 5.1 Strategy 1: Mainstream Video Platforms and Playlists (Lossless Parsing & Muxing)

1. **Dependencies & locked-EXE-safe updates:**
   - **`FFmpeg` (`VENDOR_COMPONENTS`):** register `"ffmpeg"` (LGPL build containing `ffmpeg.exe` and `ffprobe.exe`) in `core_app/core/app_info.py` with pinned SHA-256 checksum, managed via `VendorComponentManager` under `vendor/ffmpeg/`.
   - **`yt-dlp` + `deno` (`vendor/yt-dlp/`):** deploy standalone `yt-dlp.exe` alongside full `deno.exe` (`>= 2.3.0`, not `denort`) passed via `--js-runtimes deno:<path>` for YouTube EJS execution.
   - **Versioned directory update:** verify download URLs via `app_info.is_trusted_download_url()` and checksums against official `SHA2-256SUMS`. Extract updates into `vendor/yt-dlp/versions/<version>/` and atomically switch `active_version.txt` instead of overwriting a running `.exe` on Windows; clean unused older versions on startup. Throttle background checks (at most once every 12 hours, plus immediate refresh on extractor error).
   - **Proxy (`ingestProxy`):** forward configured HTTP/SOCKS5 proxy URL to `yt-dlp` (`--proxy`), `FFmpeg`, `aiohttp`, and isolated WebEngine startup flags.
2. **Parsing, lossless muxing & thumbnails:**
   - Parse metadata using `yt-dlp --dump-single-json --flat-playlist`.
   - Write temporary files to `<ingestTempDir>/<task_id>/` with `--no-mtime`.
   - Container selection (`-c:v copy -c:a copy`, zero transcoding):
     - Package as **`.mp4`** (`+faststart`) when video is `H.264`/`H.265`, audio is `AAC`/`MP3`, and multi-language subtitles are not embedded. For large multi-GB files where `+faststart` rewrites the container on disk, display an indeterminate packaging status (`Packaging... may take several minutes`).
     - Package as **`.mkv`** for `VP9`/`AV1`/`Opus` or embedded multi-language subtitles.
   - **Thumbnails & upload:** pass downloaded source thumbnail bytes into `_generate_upload_previews(..., external_thumb_bytes=...)`, then compute content SHA-256 and upload via `UploadStrategy` / `TransferDispatcher` with full `main_db` content dedup.
3. **VLC multi-track/subtitle playback:**
   - Extend `VideoPlayerWidget` (`core_app/presentation/native_ui/widgets/video_player_widget.py`) using `python-vlc` (`audio_get_track_description()` / `audio_set_track()`, `video_get_spu_description()` / `video_set_spu()`) to expose Audio Track and Subtitle selectors whenever multiple tracks exist.

### 5.2 Strategy 2: Unbounded Zero-Disk Memory Streaming with Range Chunk Resume

* **Eligibility:** applies to any single-track HTTP media source whose `HEAD` / `Range: bytes=0-0` preflight provides a known `Content-Length > 0` (**no file size upper cap**). Chunked streams without `Content-Length` or sources requiring container muxing/`+faststart` fall back to Strategy 1.
* **Zero-disk streaming pipeline (`TransferDispatcher.dispatch_upload_stream`):**
  1. Generate a random 256-bit `virtual_hash` (`secrets.token_hex(32)`) and derive the AES-256-GCM key via `crypto_handler.generate_key(virtual_hash[:32], virtual_hash[-32:])`.
  2. Persist `virtual_hash`, `etag`, `last_modified`, `content_length`, and placeholder `local_path` (e.g., `stream://<task_id>`) in `transfer_history.db` (`sub_tasks`) before starting transfer.
  3. Stream HTTP body chunks via `aiohttp` into an 8 MB (`file_processor.CHUNK_SIZE`) memory ring buffer and dispatch each completed chunk through `TransferDispatcher.dispatch_upload_stream(async_chunk_iter, start_part_num=...)` across the worker bot pool without local disk writes. Record each uploaded part `(part_num, message_id, part_hash)` in `task_progress`.
* **Zero-disk chunk-boundary resume:**
  1. On resume, query `task_progress` for the longest contiguous prefix `1..k` of completed 8 MB chunks and compute byte offset `offset = k * file_processor.CHUNK_SIZE`.
  2. Send `Range: bytes={offset}-` (with `If-Range: <ETag>` or `Last-Modified` when available).
  3. If the server responds `206 Partial Content` and `Content-Range` / `ETag` / `Content-Length` match, resume encrypting and uploading seamlessly from part `k + 1` using the persisted `virtual_hash`.
  4. If the source does not support `Accept-Ranges: bytes`, responds `200 OK`, or the remote file changed (`ETag` / `Content-Length` mismatch), clean up previously uploaded orphan chunks via `UploadStrategy.delete_orphan_messages()`, clear `task_progress`, and restart cleanly (or offer fallback to Strategy 1 if the URL is non-resumable).
* **Cancellation & persistent source-URL dedup:**
  - On user cancellation, abort the HTTP stream and immediately delete already uploaded orphan chunk messages via `UploadStrategy.delete_orphan_messages()`.
  - Because `virtual_hash` is random rather than a content fingerprint, persist successful ingests in **`ingest_history`** (`transfer_history.db`); if a matching `normalized_url` still maps to an active file in `main_db`, warn the user in the download panel ("This source already exists in the cloud") with jump or forced re-fetch actions.

### 5.3 Strategy 3: Authenticated Sites and Isolated Stream Sniffing

* **Isolated `QWebEngineProfile` & security hardening:**
  - Dedicated `QWebEngineProfile("tdrive_browser_profile")` with isolated storage and cache paths at `file/user_data/browser_profile/`. Never shares `MainWindow.web_view`'s profile or reads system Chrome/Edge DPAPI/App-Bound cookie stores.
  - No `QWebChannel` attached (`setWebChannel` omitted); `LocalContentCanAccessFileUrls = False`; block `file://` navigation and untrusted `tdrive://` triggers from web pages; configurable desktop `User-Agent` override (replacing default `QtWebEngine/<version>`).
  - Toolbar **"Clear Browser Session"** action invokes `profile.cookieStore().deleteAllCookies()` and clears browser HTTP cache/storage.
* **Verified Qt 6.10.1 sniffing architecture:**
  1. **Non-blocking `QWebEngineUrlRequestInterceptor` + secondary fetch:** because `QWebEngineUrlRequestInfo` exposes only `requestUrl()`, `requestMethod()`, `resourceType()`, `firstPartyUrl()`, and partial `httpHeaders()` (with **no response status, response headers, or body**) and stalls Chromium networking while executing, `interceptRequest()` only performs fast URL filtering (`.m3u8`, `.mpd`, `.mp4`, `.webm`, `.m4a`, `.mp3`; ignoring `.ts`/`.m4s` fragments and trackers) and pushes `(url, headers, firstPartyUrl)` to a background worker queue. The worker performs a **secondary `aiohttp` `GET`** (up to 64 KB) using captured headers + `QWebEngineCookieStore` cookies to verify manifests and inspect `#EXT-X-KEY:METHOD=SAMPLE-AES`, `#EXT-X-SESSION-KEY`, or `<ContentProtection>`.
  2. **JS EME DRM hook:** inject a lightweight script hooking `navigator.requestMediaKeySystemAccess()` so Widevine / PlayReady / EME initialization immediately marks the stream as **"DRM-protected (unsupported)"** and stops sniffing without any bypass or cracking.
  3. **`downloadRequested` cancel + refetch:** because `QWebEngineDownloadRequest` only supports `accept()` (disk write) or `cancel()` (no byte-stream callback), the handler extracts `url()`, `suggestedFileName()`, and `mimeType()`, calls `download.cancel()`, and routes the URL + session credentials into the download panel for refetching via Strategy 1 or Strategy 2.
  4. **Ephemeral `cookies.txt` for `yt-dlp.exe`:** Strategy 2 (`aiohttp`) receives cookies in memory; when Strategy 1/3 invokes `yt-dlp.exe`, write an isolated per-task Netscape `cookies.txt` (restricted user permissions, referenced via a temporary config file rather than CLI args), zero-overwrite and unlink it in `finally`, and sweep any stale files on startup.
* **Qt WebEngine media capability boundaries:** Qt WebEngine does not bundle `widevinecdm.dll`, desktop Chromium does not natively play HLS `<video src="*.m3u8">`, `Sec-CH-UA` is generated by Chromium, and H.264/MP3 playback depends on PySide6 wheel build options. Sites relying on Widevine CDM remain unsupported by design.

### 5.4 Strategy 4 and the Built-in Telegram Resource Browser

1. **Telegram Resource Browser (Read-Only Browse & Preview Without Ingest):**
   - **Left chat list:** load dialogs via Telethon `iter_dialogs()`, provide `All / Channels / Groups / Private Chats / Saved Messages` filters and search, expand forum groups (`forum=True`) into Forum Topics tree nodes, and automatically hide TDrive internal storage groups, share relay channels, and forward channels.
   - **Right content view:** provide **Chat Timeline** (context + media bubbles) and **Pure Media Grid** (high-density thumbnails, video/audio/photo/document filters, Shift/Checkbox multi-select, select all).
   - **Preview without ingest:** expose `/tg_preview/{chat_id}/{msg_id}?token=...` in `VideoStreamer` (`core_app/application/preview/video/player.py`) bound to `127.0.0.1` and gated by `session_token` (`hmac.compare_digest`). Serve `206 Partial Content` Range streaming via Telethon `iter_download(..., offset=start, request_size=...)` for direct Seek playback in `VideoPlayerWidget` without cloud writes or local cache creation. Rate-limit `iter_dialogs` / `iter_download` calls to prevent `FloodWaitError`.
2. **Default Zero-Traffic Direct Forward + `forward_db` + Multi-Channel Rotation:**
   - **Default behavior & transparency:** Telegram sources default to **zero-traffic direct forward** into dedicated private unencrypted forward channels (`TDrive_Forward_Vault_<api_id>_<idx>`), while clearly disclosing in the UI (and on first use) that forwarded items are stored unencrypted on Telegram and isolated from encrypted primary storage groups.
   - **`forward_channels` multi-channel rotation:** mirror `storage_groups` rotation semantics in `forward_db` (`channel_index`, `msg_count`, `is_active`) so large forward volumes automatically roll over to a new private forward channel when approaching channel capacity.
   - **Independent `forward_db`:** mirror `ShareDatabaseConnection` / `ShareMetadataManager` (`ForwardDatabaseConnection`, `ForwardMetadataManager`, `file/user_data/forward_pending_ops.bin`, `#tdrive_forward_db_snapshot`, `:memory:` SQLite + `RLock` + `batch_write()` + `TransactionLogger` + `SyncManager`). Wire lifecycle hooks into `auth_service` restore, `app_service` periodic/shutdown sync, `main.py` logout cleanup, and `tests/conftest.py` isolation.
   - **`noforwards` fallback:** detect `chat.noforwards`, `msg.noforwards`, or `ChatForwardsRestrictedError`, display the restriction reason in the download panel, and automatically fall back to encrypted stream download + 8 MB AES-GCM upload to primary storage.
3. **Cross-Module Contract Updates:**
   - **`DownloadStrategy`:** when `main_db.files.forward_ref_id IS NOT NULL`, resolve `(telegram_channel_id, forward_msg_id)` from `forward_db` and download directly from the forward channel (skipping chunk map lookup and decryption).
   - **`StreamBuffer` / `VideoStreamer`:** when `forward_ref_id IS NOT NULL`, stream via Telethon `iter_download` from the forward channel (optionally leveraging `PreviewCacheManager`).
   - **Deduplication:** deduplicate forwarded items by `tg_file_unique_id` (or `(src_chat_id, src_msg_id)`) in `forwarded_media`, reusing existing `forward_ref_id` without duplicate server forwards.
   - **Reference-counted permanent deletion (`TrashRepository`):** multiple `main_db.files` rows may point to one `forwarded_media` row; when permanently deleting `files` after `file_folder_map` references reach zero, decrement/check remaining `files.forward_ref_id` references and delete the `forward_db` row + forward-channel Telegram message only when reference count hits zero.
   - **Zero-traffic sharing (`ShareService` / `share_packager.py` — Share Package v2):** include `package_version = 2` and `is_forwarded_native = True` in share manifests; forward native items with `forward_messages(..., drop_author=True)` into the share relay channel, and re-forward into the recipient's own forward channel on import. Older clients encountering `package_version >= 2` must explicitly reject the package with a clear upgrade prompt rather than failing silently or crashing.

---

## 6. Database Schema, Migrations, and Settings

### 6.1 `main_db` Migration (via `core_app/migrations/schema_migrations.py`)

Add `forward_ref_id` via an idempotent `SchemaMigration` registered in `MAIN_DB_MIGRATIONS` (`core_app/migrations/schema_migrations.py`) and documented in `core_app/migrations/README.md` (never inline schema changes outside `core_app/migrations/`):

```sql
-- Idempotent check via PRAGMA table_info(files)
ALTER TABLE files ADD COLUMN forward_ref_id INTEGER DEFAULT NULL;
CREATE INDEX IF NOT EXISTS idx_files_forward_ref
    ON files(forward_ref_id) WHERE forward_ref_id IS NOT NULL;
```

### 6.2 `forward_db` (`core_app/infrastructure/database/forward_db/`)

```sql
-- Dedicated forward-channel registry (supports multi-channel rotation)
CREATE TABLE IF NOT EXISTS forward_channels (
    channel_index INTEGER PRIMARY KEY,
    telegram_channel_id INTEGER NOT NULL UNIQUE,
    channel_title TEXT NOT NULL,
    created_at REAL NOT NULL,
    msg_count INTEGER DEFAULT 0,
    is_active INTEGER DEFAULT 1
);

-- Forwarded media index; `id` maps to main_db.files.forward_ref_id
CREATE TABLE IF NOT EXISTS forwarded_media (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    channel_index INTEGER NOT NULL,
    forward_msg_id INTEGER NOT NULL,
    src_chat_id INTEGER NOT NULL,
    src_msg_id INTEGER NOT NULL,
    tg_file_unique_id TEXT,
    media_type TEXT NOT NULL,           -- 'video' | 'audio' | 'photo' | 'document'
    mime_type TEXT,
    duration_sec REAL DEFAULT 0,
    width INTEGER DEFAULT 0,
    height INTEGER DEFAULT 0,
    file_size INTEGER NOT NULL,
    created_at REAL NOT NULL,
    FOREIGN KEY (channel_index) REFERENCES forward_channels(channel_index)
);

CREATE INDEX IF NOT EXISTS idx_fwd_unique_id
    ON forwarded_media(tg_file_unique_id) WHERE tg_file_unique_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_fwd_src_msg
    ON forwarded_media(src_chat_id, src_msg_id);
```

### 6.3 `transfer_db` (`core_app/infrastructure/database/transfer_db/transfer_database.py`)

* Add `'web_ingest'` to `main_tasks.type`.
* Use `sub_tasks.stage` states: `queued` -> `resolving` -> `fetching` -> `muxing` -> `encrypting` -> `uploading` -> `completed` / `failed` / `paused` / `cancelled`.
* Store ingest and zero-disk Range-resume metadata in `sub_tasks.file_details_json` (with placeholder `local_path` such as `stream://<task_id>` for Strategy 2):

```json
{
  "ingest_strategy": "ytdlp_mux | memory_stream | sniffed_stream | tg_forward | tg_download_encrypt",
  "source_url": "https://...",
  "normalized_url": "https://...",
  "title": "...",
  "format_id": "137+140",
  "container": "mkv",
  "subtitle_mode": "embed | external_srt | none",
  "subtitle_langs": ["zh-TW", "en"],
  "temp_dir": "file/user_data/ingest_temp/<task_id>",
  "is_virtual_hash": true,
  "virtual_hash": "<64-hex>",
  "resume_etag": "\"abc123\"",
  "resume_last_modified": "...",
  "resume_content_length": 104857600,
  "tg_source": {"chat_id": 0, "msg_id": 0, "topic_id": null}
}
```

* Add persistent source-URL dedup table (`ingest_history`) so duplicate prompts remain available even after clearing Transfer Center cards:

```sql
CREATE TABLE IF NOT EXISTS ingest_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    normalized_url TEXT NOT NULL,
    file_hash TEXT,
    file_name TEXT NOT NULL,
    target_folder_id INTEGER NOT NULL,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ingest_hist_url ON ingest_history(normalized_url);
```

### 6.4 `SettingsManager` Keys (`core_app/core/settings_manager.py`)

| Setting Key | Default | Description |
| :--- | :--- | :--- |
| `ingestTempDir` | `""` (resolves to `file/user_data/ingest_temp`) | Working directory for Strategy 1/3 temp downloads and muxing |
| `lastIngestFolderId` | `null` (dynamically resolves to `main_db` root) | Last confirmed cloud target folder ID in the download panel |
| `ingestProxy` | `""` | Optional HTTP/SOCKS5 proxy URL applied to `yt-dlp`, `FFmpeg`, `aiohttp`, and isolated WebEngine flags |
| `clipboardWatchMediaUrls` | `false` | Opt-in clipboard media URL detection |
| `ytdlpAutoUpdate` | `true` | Enable throttled background `yt-dlp` updates |
| `defaultIngestSubtitleMode` | `"embed"` | Default subtitle handling mode (`"embed"` or `"external_srt"`) |

---

## 7. Multi-Entry and IPC Protocol

1. **System protocol (`core_app/presentation/native_ui/link_handler.py`):**
   - Support **`tdrive://ingest?url=<encoded_url>&source=<src>&title=<encoded_title>`** alongside existing `tdrive://s/...` share links.
   - Keep `SingleInstanceBridge` backward-compatible with `{"share_link": ...}` while accepting `{"action": "ingest", "url": "...", "title": "..."}`.
   - Receiving an `ingest` payload wakes `MainWindow`, switches to `MediaWorkspaceWidget`, and passes the URL through `IngestUrlRouter`.
2. **Clipboard media URL detection (`clipboardWatchMediaUrls`):**
   - Disabled by default. Matches high-confidence media URLs and maintains a recent-ignore list to avoid repeated alerts. (*Visual prompt presentation marked TBD in §9.*)

---

## 8. Transfer Lifecycle, Security, Licensing, and Testing Controls

### 8.1 Temporary Storage & Failure Recovery
* **Free-space precheck:** Strategy 1/3 checks `free_bytes >= 2.2 * estimated_bytes` in `ingestTempDir` before enqueueing.
* **Cleanup & resume:** delete `<ingest_temp>/<task_id>/` immediately on completion/cancellation; preserve `.part` files for resumable Strategy 1 failures (re-resolving expired direct URLs via `yt-dlp` on retry); sweep orphan temp folders and stale temporary `cookies.txt` files at app startup.

### 8.2 Security, Privacy, DRM, and Packaging

| Risk / Topic | Protection / Mitigation |
| :--- | :--- |
| **QWebEngineView memory & teardown** | Lazy tab placeholders; call `view.page().deleteLater()` and `view.deleteLater()` on tab close; mute/pause hidden tabs. |
| **Main UI vs browser tab isolation** | Isolated `QWebEngineProfile("tdrive_browser_profile")`, zero `QWebChannel`, `LocalContentCanAccessFileUrls=False`, block `file://` and untrusted `tdrive://` links. |
| **Ephemeral cookie safety** | Strategy 2 keeps cookies in memory; Strategy 1/3 `yt-dlp` temporary `cookies.txt` uses restrictive user ACLs, config-file reference (not CLI flags), zero-overwrite + delete in `finally`, and startup orphan sweep. |
| **Unencrypted forward vault transparency** | Default zero-traffic Telegram forwarding is isolated to dedicated private forward channels with clear UI disclosure that forwarded items are stored unencrypted on Telegram. |
| **Local proxy protection** | `VideoStreamer` `/tg_preview/{chat_id}/{msg_id}` binds strictly to `127.0.0.1` and validates `session_token` via `hmac.compare_digest`. |
| **Supply-chain & Windows `.exe` lock** | Enforce `is_trusted_download_url()` and SHA-256 verification for `FFmpeg` (`VENDOR_COMPONENTS`), `yt-dlp`, and `deno`; update `yt-dlp` via `versions/<ver>/` + `active_version.txt` pointer switch. |
| **DRM compliance** | Stop sniffing and mark DRM streams (`requestMediaKeySystemAccess`, `SAMPLE-AES`, `<ContentProtection>`) as unsupported; never decrypt, bypass, or crack DRM. |
| **Licensing & packaging** | Prefer LGPL `FFmpeg` builds with license notices; keep `TDrive.spec` `core_app/vendor/` exclusion assertions valid and update `scripts/build_installer.py --generate-vendor-checksums`. Include a user-responsibility statement regarding platform ToS. |

### 8.3 Testing Guardrails
* Respect `tests/conftest.py`'s `strict_network_guard` (blocks non-loopback network calls): verify Strategy 1/2/3 using fake `yt-dlp`/`ffmpeg` executables and a local loopback HTTP test server (testing `206` Range chunk-boundary resume, `ETag` mismatch reset, and cancel orphan cleanup).
* Register `forward_pending_ops.bin`, `browser_profile`, `browser_state.json`, and `ingest_temp` under `isolated_user_data_paths` in `tests/conftest.py`.
* Dispose `QWebEnginePage` / `QWebEngineProfile` objects cleanly in WebEngine tests to avoid Windows IOCP handle leaks (`0x80000003`).
* Cover `schema_migrations.py` (`forward_ref_id`), `forward_db` snapshot round-trips, ref-counted `TrashRepository` deletions, and Share Package v2 compatibility/rejection.

---

## 9. TBD UI Presentation Items

The following three visual presentation choices are intentionally marked **TBD** and left open for UI design finalization without blocking backend architecture:

1. **Workspace left navigation strip:** simplified `"Back to Cloud Drive" + 5 plain icons` vs full live-badge mirroring of `#nav-rail`.
2. **Clipboard URL detection prompt:** existing OS tray toast notification (`TrayManager`) vs in-window lower-right floating prompt widget.
3. **Transfer Center `web_ingest` progress indicator:** single progress bar with stage text label (`resolving` / `fetching` / `muxing` / `encrypting` / `uploading`) vs segmented multi-color progress bar.
