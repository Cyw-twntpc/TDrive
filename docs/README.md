# TDrive Technical Documentation

Welcome to the developer and architecture documentation for **TDrive** — a desktop cloud drive client built on Telegram MTProto storage with local AES-256-GCM encryption, in-memory SQLite indexing, and native media streaming.

> Looking for the end-user guide and Windows installer instructions? See the main [README](../README.md).

---

## Documentation Map

| Document | Scope |
| :--- | :--- |
| [**System Architecture**](ARCHITECTURE.md) | PySide6 + Qt WebEngine shell, `QWebChannel` bridge patterns, `SharedState`, `VideoStreamer` HTTP proxy, preview pipelines, and frontend performance design |
| [**Storage & Transfer Engine**](STORAGE_AND_TRANSFER.md) | Cloud-as-Database (`main_db`, `share_db`, `forward_db`, `transfer_db`), WAL crash recovery, adaptive sync, 64-bit multi-group rotation, `TelegramClientHub`, `TransferDispatcher`, and Worker Bot pooling |
| [**Security & Cryptography**](SECURITY.md) | Zero-server threat model, PBKDF2 + AES-256-GCM key hierarchy, `tdrive://s/` binary share encryption, supply-chain SHA-256 verification, and UI hardening |
| [**Development & Release**](DEVELOPMENT.md) | Source setup, frozen vs dev data paths, PyInstaller Onedir + Inno Setup 6 packaging, `runtime-assets`, pytest test suite, and localization |

### Planned Design Specifications

> Planned technical design specifications are stored in [`design/`](design/).

| Document | Scope |
| :--- | :--- |
| [**VCS, Folder Sync & CLI Design**](design/VCS_AND_SYNC_DESIGN.md) | Tier 1 `file_versions` + collision overwrite policies, Pull-Before-Push UUID-reconciled `main_db`, Git-style Merkle Subtrees + `blob_ref_counts`, native `ReadDirectoryChangesW` + Windows File ID sync with encrypted local cache, interactive hunk-level 3-way merge editor, Zero-Copy Mode A Collab Hub + sharded `tdrive://fork/` Mode B, and zero-Qt `< 50 ms` `tdrive.exe` CLI over authenticated NDJSON Named Pipe with `--daemon` |
| [**Web Media Ingest & Resource Browser Design**](design/MEDIA_INGEST_AND_BROWSER_DESIGN.md) | `QWebEngineView` Resource Browser Workspace, decoupled Telegram Resource Browser, smart URL routing, `yt-dlp` + `FFmpeg` lossless muxing, unbounded zero-disk HTTP Range chunk-resumable streaming, isolated QtWebEngine sniffing + EME DRM limits, `ingestProxy`, default zero-traffic `forward_db` with channel rotation, and Share Package v2 |

---

## Technology Stack

| Layer | Technology / Pinned Dependency | Purpose |
| :--- | :--- | :--- |
| **Desktop Shell & UI** | `PySide6==6.10.1`, `qasync==0.28.0` | Frameless Win32 DWM shell, `QtWebEngineWidgets` view, integrated Qt/asyncio event loop |
| **Web Frontend** | Vanilla ES6+, HTML5, CSS3, `FontAwesome`, `highlight.js`, `PDF.js` | File explorer, Audio Studio, Transfer Queue, Share tree modal, Help & Diagnostics Center |
| **IPC Bridge** | `QWebChannel` (`window.tdrive_bridge`) | Bidirectional signal/slot bridge between JS `ApiService` and Python `Bridge` |
| **Telegram Transport** | `Telethon==1.42.0` | User client and worker bot pool communication over MTProto |
| **Cryptography & Auth** | `cryptography==46.0.3`, `keyring==25.7.0`, `py-machineid==1.0.0` | PBKDF2-HMAC-SHA256, AES-256-GCM / AES-256-CTR, HMAC-SHA256, OS credential storage |
| **Streaming Proxy** | `aiohttp==3.13.3` | Loopback HTTP Range server for decrypted video/audio streaming and media serving |
| **Media & Previews** | `python-vlc==3.0.21203`, `PyMuPDF==1.27.2.3`, `Pillow==12.0.0`, `opencv-python==4.13.0.92`, `pydub==0.25.1`, `chardet==7.4.3`, `pypdf==6.13.2`, `olefile==0.47` | Bundled VLC playback, PDF rendering, thumbnails, headless LibreOffice Office conversion, encoding detection |
| **Packaging** | `pyinstaller==6.17.0`, Inno Setup 6 | Onedir standalone bundle (`TDrive.spec`), full & delta installers (`installer/TDrive.iss`, `installer/TDrive-Update.iss`) |

---

## Repository Layout

```text
TDrive/
├── main.py                              # Entry point -> AppController -> LoginWindow / MainWindow
├── pyproject.toml                       # Project metadata, pinned dependencies, and tool config
├── uv.lock                              # Exact locked dependency tree (replaces requirements.txt)
├── TDrive.spec                          # PyInstaller Onedir build specification & Qt6 pruning rules
├── LICENSE                              # MIT License
├── core_app/
│   ├── core/                            # app_info, crypto_handler, share_crypto, errors, settings_manager, shared_state, utils
│   ├── migrations/                      # v2+ backward-compatibility & migration hooks (schema, crypto, transfer, thumbnail)
│   ├── application/
│   │   ├── auth/                        # AuthService, SessionManager
│   │   ├── file_system/                 # FileService, TrashService, PreviewService, PreviewCacheManager, DefragWorker, thumbnail/
│   │   ├── health/                      # HealthMaintenanceService, media & map-sender repair, pack GC, local DB repair
│   │   ├── ingest/                      # IngestService, URL router, yt-dlp/MSE runners, TelegramBrowserService
│   │   ├── preview/                     # StreamBuffer, audio/, document/, image/, text/, video/
│   │   ├── share/                       # ShareService, share_packager
│   │   ├── sync/                        # SyncManager, FileStatusWatcher
│   │   ├── system/                      # VendorComponentManager, UpdateManager, SettingsCoordinator, resumable_download
│   │   └── transfer/                    # TransferService, TransferController, TransferDispatcher, PrioritySemaphore, strategies/
│   ├── infrastructure/
│   │   ├── database/                    # main_db/, share_db/, forward_db/, transfer_db/
│   │   ├── local_fs/                    # file_processor (8 MB chunking, NTFS sparse I/O)
│   │   └── telegram/                    # client_hub/, BotManager, BotRepository, BotFatherClient, BaseCloudSnapshotManager, telegram_comms
│   └── presentation/
│       ├── native_ui/                   # link_handler, gui_utils, widgets/, windows/, workspace/
│       └── web_bridge/                  # app_service.py (TDriveService), api_bridge.py (Bridge), bridge_mixins/, service_mixins/
├── web/
│   ├── index.html, login.html           # Main workspace & Aurora Slate Glass login views
│   ├── css/                             # base/, components/, layout/, pages/, themes/_dark.css
│   ├── js/                              # core/ (api_service, state, ui_manager), components/, modules/, i18n.js, main.js, login.js
│   ├── locales/                         # 11 locales (en-US.json default, zh-TW.json, zh-CN.json, ja-JP.json, ko-KR.json, etc.)
│   └── vendor/                          # FontAwesome, highlight.js, PDF.js
├── installer/
│   ├── TDrive.iss                       # Inno Setup 6 full installer script (core + optional verified VLC/FFmpeg/LibreOffice)
│   └── TDrive-Update.iss                # Adjacent-version delta updater script
├── scripts/
│   └── build_installer.py               # End-to-end Onedir + checksum + Inno Setup build script
└── docs/                                # Technical documentation, design specs (design/), & README visual assets
```
