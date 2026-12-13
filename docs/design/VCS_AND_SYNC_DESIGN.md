# TDrive Version Control, Folder Sync, Collaboration & CLI Design Specification

> **Document Status:** Design Specification (Unimplemented) (`2026-12-14`)  
> **Target Platform:** TDrive Desktop Client (Windows x64 / Python 3.10+ / `PySide6==6.10.1` + `Telethon==1.42.0`)

---

## Vision and Product Positioning

This specification defines the complete target architecture for **TDrive** covering two-tier file and project version control, real-time local folder synchronization, tiered diff and conflict resolution, decentralized peer collaboration, and a sub-50 ms CLI daemon control interface.

### Positioning Boundary: Complementing Source-Code Git
* **Not a replacement for source-code Git:** Line-level source code workflows and pull-request tooling remain best served by Git and GitHub.
* **Bridging Large Assets, Whole-Folder Snapshots, and Encrypted Storage:** Built for video editing timelines, 3D/CAD assets, game engine workspaces, ML weights and datasets, research archives, and encrypted folder backups—delivering **zero-server, zero-subscription, unlimited-size, end-to-end AES-256-GCM encrypted** workflows.
* **Native Integration with TDrive Core:** Reuses TDrive's SHA-256 content-addressed `files` storage, 8 MB encrypted chunking (`file_processor.py` and `TransferService`), encrypted relay channel sharing (`ShareService` and `share_crypto.py`), and `core_app/migrations/` schema hooks.

### Core Design Invariants
1. **Zero Plaintext at Rest or in Transit:** Every cloud database snapshot, 8 MB blob, Merkle subtree, collaboration control envelope, and local sync index (`local_sync_<tg_user_id>.db` + `vcs_tree_cache`) is AES-256-GCM encrypted.
2. **Strict Tier Separation:** Non-Project cloud folders (with Tier 1 per-file version history and 3-mode folder sync) and Project folders (managed by Tier 2 `vcs_db`) are strictly mutually exclusive across ancestor/descendant subtrees to eliminate recursive sync loops.
3. **`v2+` Backward Compatibility:** All `main_db` schema additions register migration steps under `core_app/migrations/schema_migrations.py` (`MAIN_DB_MIGRATIONS`), preserving `v2` stored data compatibility.

---

## 1. Architecture Decision Summary

| # | Area | Target Design |
| :--- | :--- | :--- |
| **1** | **Same-Name Overwrite & Tier 1 Versioning** | Upgrade `FileRepository.add_file()` and `UploadStrategy` to support configurable same-name collision policies (*Prompt* default, *Auto-Overwrite*, *Keep Both*, *Skip*). Overwrites archive the displaced `file_hash` into `main_db.file_versions`. Deleting to Recycle Bin keeps versions intact for 30 days; permanent deletion cascades `file_versions` cleanup while respecting `vcs_db.blob_ref_counts`. `file_version_limit` uses `-1` for unlimited (default `10`). |
| **2** | **Multi-Device Consistency & Dual-Source Projects** | Add immutable cross-device `folder_uid` / `repo_uid` UUIDs so neither `main_db` nor `vcs_db` relies on device-local `AUTOINCREMENT` integer keys across devices. Upgrade `MetadataManager` (`main_db`) from LWW snapshot overwrite to Pull-Before-Push logical operation reconciliation. Because TDrive's Cloud UI performs only structural/whole-file operations (no in-place byte edits), cloud mutations emit debounced `cloud_auto` commits directly onto the active branch under `silent_project_apply` loop protection. |
| **3** | **Hierarchical Merkle Subtrees & O(1) Ref Counts** | Store commit snapshots as Git-style hierarchical content-addressed Merkle subtrees (`json` + `gzip` + `AES-256-GCM`, NFC-normalized sorted entries, SHA-256 `subtree_hash`) rather than monolithic flat JSON manifests. Track incremental `subtree_ref_counts` and `blob_ref_counts(file_hash, ref_count)` instead of an O(commits × files) `blob_refs` table. Enforce strict write ordering (blobs & subtrees -> `vcs_db` -> `main_db`), single-flight debounced sync, and lock-free background GC with a 15-minute grace period. |
| **4** | **General Folder Sync & Mutual Exclusion** | Support three modes for non-Project folders: **One-Way Backup (default)**, **Bidirectional Sync**, and **One-Way Mirror Pull**. Strictly forbid binding any ancestor or descendant of a Project folder. |
| **5** | **Windows Native Sync Engine & Local Semantics** | Use native Win32 overlapped `ReadDirectoryChangesW` with `ERROR_NOTIFY_ENUM_DIR` full-tree recovery, Windows File ID zero-rehash rename/move detection, `\\?\` extended-length paths, two-scan write stabilization, cloud placeholder skipping (`FILE_ATTRIBUTE_RECALL_*` / `OFFLINE`), NFC + case-collision handling, encrypted `local_sync_<tg_user_id>.db` + `vcs_tree_cache` under `get_app_data_dir()`, and logout allowlist cleanup. Symlinks/junctions are safely skipped with status feedback. Project local deletions emit VCS commits and clear cloud projections directly without entering the 30-day Recycle Bin. |
| **6** | **Tiered Diff & Conflict Resolution UX** | Plain-text/code files (`<= 5 MB`) open an interactive hunk-level 3-way merge editor; images render side-by-side and split-slider visual comparisons; larger or binary files show structured metadata diffs with 3-way actions (*Keep Ours* / *Take Theirs* / *Keep Both*) and optional external merge tool launch. |
| **7** | **Zero-Copy Mode A Collab Hub & Sharded Mode B Fork** | **Mode A** uses a non-anonymous private supergroup for control events (`collab_key_epoch_N`, out-of-band pairing verification on onboarding, epoch rotation on revocation) and **Zero-Copy Shared Chunk References** for O(1) instant MR merges with optional background private-storage consolidation. **Mode B** extends `share_crypto.py` with `tdrive://fork/` across three scopes (*Snapshot*, *Full History*, *Patch*) using sharded manifests to exceed the 32 MB single-package limit. |
| **8** | **Zero-Qt CLI, Named Pipe IPC & Packaging** | Bundle `TDrive.exe` (`console=False`) and zero-Qt pure-Python `tdrive.exe` (`console=True`, `< 50 ms` startup) inside one PyInstaller `COLLECT` sharing `_internal/`. Communicate via dedicated user-scoped Named Pipe (`TDrive_CLI_IPC_v1_<user_hash>`, `UserAccessOption` + per-session 256-bit token, NDJSON streaming), auto-launching `TDrive.exe --daemon` unless `--no-autostart` is set. Register `{app}` on `HKCU\Environment\Path` via `installer/TDrive.iss` (`ChangesEnvironment=yes`). |

---

## 2. System Architecture Overview

```mermaid
flowchart TD
    subgraph EntryLayer["Entry Points"]
        GUI["TDrive Web UI\n(Drive / Sync / Projects / Hunk Merge Editor)"]
        CLI["tdrive.exe CLI (Zero-Qt Pure Python <50ms)\n(NDJSON / Auto-Daemon / --json)"]
        FSWatch["Win32 Overlapped ReadDirectoryChangesW\n(File ID Rename / Placeholder Guard / Oplog)"]
    end

    CLI <-->|"Dedicated Named Pipe + Session Token\n(Auto-starts TDrive.exe --daemon)"| Daemon["TDriveService (PySide6 + qasync)"]
    GUI <-->|"QWebChannel (api_bridge.py)"| Daemon
    FSWatch --> Daemon

    subgraph EngineLayer["Application Services"]
        SyncEng["FolderSyncEngine\n(Backup / Bidirectional / Mirror Pull)"]
        VcsEng["VcsEngine\n(Merkle Commit / Branch / 3-Way Merge / Split-Brain Guard)"]
        CollabEng["CollabHub & ForkEngine\n(Zero-Copy Hub Refs / Sharded tdrive://fork)"]
        GCEng["Lock-Free GC & O(1) Ref Guard"]
    end

    Daemon --> SyncEng
    Daemon --> VcsEng
    Daemon --> CollabEng
    Daemon --> GCEng

    subgraph StorageLayer["Encrypted Three-Tier Storage & Telegram Transport"]
        MainDB["main_db (:memory: + WAL)\nfolders(folder_uid) / files / file_versions / Pull-Before-Push"]
        VcsDB["vcs_db (:memory: + WAL)\nrepos(repo_uid) / commits / subtrees / blob_ref_counts"]
        LocalDB["Encrypted local_sync_<tg_user_id>.db & vcs_tree_cache\n(File ID Index / Oplog / Tree Cache under get_app_data_dir)"]
        DotDir[".tdrive/ (Workspace Root)\nrepo.json / HEAD / .tdriveignore"]
        TGStorage["Telegram Private Storage Groups\n8 MB AES-GCM Blobs + Merkle Subtrees + DB Snapshots"]
        TGCollab["Telegram Collab Hub & Relay Channel\nEpoch-Keyed Events & Sharded Fork Packages"]
    end

    SyncEng --> MainDB
    SyncEng --> LocalDB
    SyncEng --> DotDir
    VcsEng --> MainDB
    VcsEng --> VcsDB
    VcsEng --> LocalDB
    VcsEng --> DotDir
    CollabEng --> VcsDB
    CollabEng --> TGCollab
    GCEng --> MainDB
    GCEng --> VcsDB
    GCEng --> TGStorage
    MainDB --> TGStorage
    VcsDB --> TGStorage
```

---

## 3. Tier 1: Same-Name Overwrite & File Version History (`main_db`)

### 3.1 Same-Name Upload Collision Policies
Currently, `FileRepository.add_file()` raises `ItemAlreadyExistsError` via `_check_name_collision()`, and `UploadStrategy` deletes uploaded orphan chunks on collision. Tier 1 upgrades upload and sync ingestion with a deterministic collision policy parameter (`conflict_policy`):

| Policy | Behavior on Same `(folder_id, name)` Collision |
| :--- | :--- |
| **`prompt` (UI interactive default)** | Prompts the user with *Overwrite (archive previous version)*, *Keep Both*, or *Skip* (with *"Apply to all remaining items"* batch toggle). CLI defaults to fail-fast unless `--overwrite` or `--keep-both` is passed. |
| **`overwrite`** | Archives the active `file_folder_map` target into `file_versions` and atomically swaps `file_folder_map.file_id`, `modif_date`, and recursive folder size delta inside `db.batch_write()`. Reuses `files.id` if content SHA-256 already exists in `files`. |
| **`keep_both`** | Resolves to `<stem> (<n>).<ext>` (or conflict suffix during sync) while keeping the existing file and its version chain untouched. |
| **`skip`** | Aborts upload cleanly before chunk allocation or leaves the existing entry unaltered. |

### 3.2 `file_versions` Schema & Retention Lifecycle
Extending `core_app/infrastructure/database/main_db/database.py`:

```sql
CREATE TABLE IF NOT EXISTS file_versions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    map_id INTEGER NOT NULL,
    file_id INTEGER NOT NULL,
    file_hash TEXT NOT NULL,          -- SHA-256 content key matching files.hash
    file_size REAL NOT NULL,
    version_num INTEGER NOT NULL,     -- Monotonic sequence per map_id
    created_at REAL NOT NULL,
    source TEXT NOT NULL,             -- 'upload_overwrite' | 'sync_conflict' | 'restore' | 'manual'
    note TEXT DEFAULT NULL,
    FOREIGN KEY (map_id) REFERENCES file_folder_map (id) ON DELETE CASCADE,
    FOREIGN KEY (file_id) REFERENCES files (id) ON DELETE RESTRICT
);
CREATE INDEX IF NOT EXISTS idx_fv_map_ver ON file_versions(map_id, version_num DESC);
CREATE INDEX IF NOT EXISTS idx_fv_file_hash ON file_versions(file_hash);
```

* **UUID Anchor on `folders`:** `folders` adds `folder_uid TEXT UNIQUE` (auto-populated for existing folders via schema migration) so cross-device mapping between `main_db` and `vcs_db` never depends on local `AUTOINCREMENT` `folders.id` integers.
* **Retention Limit (`file_version_limit`):** Added to `SettingsManager` with default **`10`**; **`-1` represents unlimited** (aligned with `settings_manager.py` conventions—never `0`). When an overwrite exceeds positive `file_version_limit`, the oldest `file_versions` rows for that `map_id` are pruned FIFO inside the same transaction.
* **Trash & Permanent Deletion Coupling:**
  * Moving a file to the Cloud Recycle Bin (`trash_metadata`) preserves both `file_folder_map` and all linked `file_versions` for the full 30-day retention window, enabling restore of the file or any prior version.
  * Permanently deleting an item (`TrashRepository.remove_file()`, `remove_folder()`, or 30-day auto-purge) removes the `file_folder_map` row; `ON DELETE CASCADE` deletes its `file_versions` rows atomically. The deletion handler then checks:
    1. Remaining references in `main_db.file_folder_map` and `main_db.file_versions`, AND
    2. `vcs_db.blob_ref_counts` (`O(1)` lookup by `files.hash`).
  * Only when **all** references reach zero are the `files` record and Telegram chunk messages deleted.
* **Snapshot & Migration Registration:**
  * `file_versions` is added to `allowed_tables` inside `MetadataManager._apply_snapshot_sql()` so legacy SQL snapshot restores preserve version history.
  * Schema creation and `folder_uid` backfill hooks are registered in `core_app/migrations/schema_migrations.py` (`MAIN_DB_MIGRATIONS`).

---

## 4. Multi-Device `main_db` Reconciliation & Project Dual-Source Model

### 4.1 Upgrading `main_db` from LWW to Pull-Before-Push Reconciliation
Standard TDrive currently overwrites older `#tdrive_db_snapshot` messages in Last-Write-Wins fashion, risking silent data loss when two online devices mutate `main_db` concurrently or when VCS projections update `main_db`. `MetadataManager.sync_db_to_cloud()` adopts **Logical Pull-Before-Push Reconciliation**:

1. **Snapshot Lineage Header:** Every uploaded `#tdrive_db_snapshot` embeds `(device_id, snapshot_seq, parent_snapshot_msg_id)`.
2. **Pre-Push Head Check:** Before publishing a new snapshot, `MetadataManager` queries the storage groups for the current latest `#tdrive_db_snapshot`.
3. **Deterministic Structural Replay on Divergence:** If a newer remote snapshot arrived (`remote_msg_id != _last_snapshot_msg_id`), `MetadataManager`:
   * Loads the remote snapshot into a staging connection and diffs/maps local logical pending operations recorded by `TransactionLogger` (structured ops keyed by `(parent_folder_uid, item_name)` rather than raw local SQL `id` integers).
   * **Non-overlapping paths merge automatically** (creating newly uploaded folders/files and keeping remote additions intact).
   * **Same-path mutations or name collisions** preserve the remote entry and materialize the local colliding mutation as `<stem> (conflict <device> <timestamp>).<ext>` (archiving overwritten versions where applicable), recalculating `folders.total_size` and rebuilding search indexes cleanly.
4. **Commit Ordering:** Uploads the merged snapshot first, verifies message creation, and deletes superseded old snapshots only afterward.

### 4.2 Simplified Cloud/Local Interaction Model for Projects
Because TDrive's Cloud Drive UI supports only **structural and whole-file operations** (upload, overwrite, rename, move, create folder, delete) and performs **no in-place byte editing**, a separate cloud-only branch is unnecessary:

* **Direct Active-Branch `cloud_auto` Commits:** Cloud UI mutations under a Project's `root_folder_uid` emit debounced `cloud_auto` commits directly on `active_cloud_branch` (updating Merkle subtrees and `vcs_db`).
* **Silent Projection Guard (`silent_project_apply`):** Whenever local sync, `checkout`, `pull`, `merge`, or version restore writes changes back into `main_db` under a Project's `root_folder_uid`, `VcsEngine` acquires a scoped `silent_project_apply` context guard on `FileService` / `TrashService` / `TransferService` so `main_db` projection updates never re-trigger `cloud_auto` commits.
* **3-Way Structural & File Merge:** Concurrent cloud structural actions and local edits reconcile cleanly against their Lowest Common Ancestor (`Base`) Merkle root using TDrive's Tree-level 3-Way Merge engine—different paths merge silently without prompt, while only same-path mutations invoke conflict resolution.

---

## 5. Tier 2: Project VCS Storage Architecture (`vcs_db` & Merkle Subtrees)

### 5.1 Dedicated `vcs_db` Schema
Following `ShareDatabaseConnection`, `VcsDatabaseConnection` operates as an in-memory SQLite singleton with `RLock`, `batch_write()`, encrypted WAL (`vcs_pending_ops.bin`), encrypted gzipped `#tdrive_vcs_db_snapshot` cloud snapshots, and Pull-Before-Push DAG reconciliation:

| Table | Key Columns | Responsibility |
| :--- | :--- | :--- |
| **`repositories`** | `repo_uid` (UUID PK), `name`, `root_folder_uid` (nullable UUID linking `main_db.folders.folder_uid`), `default_branch`, `active_cloud_branch`, `backup_policy` (`autosave_branch` \| `current_branch`), `autosave_retention`, `collab_hub_id`, `updated_at`, `created_at` | Project registry and sync/projection binding without device-local integer IDs |
| **`branches`** | `repo_uid`, `name`, `head_commit_id`, `is_protected`, `status` (`active` \| `incomplete_history`), `updated_at` | Mutable branch pointers (`main`, `autosave/<device>`, `forks/<uid>/<branch>`) |
| **`tags`** | `repo_uid`, `name`, `commit_id`, `message`, `created_at` | Immutable named version labels |
| **`commits`** | `commit_id` (SHA-256 PK), `repo_uid`, `root_subtree_hash`, `author_id`, `author_name`, `device_id`, `message`, `trigger_kind` (`manual` \| `autosave` \| `cloud_auto` \| `merge` \| `import`), `created_at` | Commit graph nodes pointing to deduplicated Merkle roots |
| **`commit_parents`** | `commit_id`, `parent_commit_id`, `parent_order` | Parent DAG edges supporting linear history and 2-parent merge commits |
| **`subtrees`** | `subtree_hash` (SHA-256 PK), `msg_id` (64-bit global ID or collab ref), `size_bytes`, `created_at` | Global deduplicated directory Merkle node registry |
| **`subtree_ref_counts`** | `subtree_hash` (PK), `ref_count` (`INTEGER >= 0`) | Live count of commits or live parent subtrees referencing each subtree |
| **`blob_ref_counts`** | `file_hash` (PK), `ref_count` (`INTEGER >= 0`), `storage_scope` (`private` \| `collab_shared`) | Incremental O(1) live count of deduplicated `subtrees` entries referencing each content hash |
| **`collab_hubs`** | `repo_uid` (PK), `telegram_group_id`, `owner_tg_id`, `role`, `current_epoch`, `epoch_keys_json` (AES-wrapped epoch map), `last_synced_msg_id`, `invite_hash` | Collaboration hub binding, epoch key history, and catch-up cursor |
| **`merge_requests`** | `mr_id`, `repo_uid`, `source_ref`, `target_branch`, `source_commit_id`, `author_tg_id`, `status`, `hub_msg_id`, `title`, `updated_at`, `created_at` | Tracks collaborator Merge Requests |

### 5.2 Git-Style Hierarchical Content-Addressed Merkle Subtrees
Storing flat file manifests per commit forces full O(N) uploads and memory pressure for large repositories. Instead, every commit tree is decomposed by directory level:

* **Canonical Node Serialization:** Each directory object contains `{"v":1,"entries":[...]}` sorted lexicographically by Unicode **NFC-normalized** entry `name` (using stdlib `json.dumps(..., ensure_ascii=False, separators=(",", ":"), sort_keys=True)`—no external `msgpack` dependency):
  * File entry: `{"t":"f","name":"<nfc_name>","hash":"<sha256>","size":<bytes>,"mtime":<float>}`
  * Subdirectory entry: `{"t":"d","name":"<nfc_name>","tree":"<child_subtree_hash>"}`
* **Deterministic Content Addressing:** `subtree_hash = SHA-256(canonical_json_bytes)`. Identical subdirectories share the exact same `subtree_hash` across all commits, branches, and projects.
* **Sub-Linear Upload Cost:** Modifying 1 file inside a 50,000-file repository uploads only the modified file's chunks plus O(tree depth) small gzipped AES-256-GCM subtree payloads (typically 2–10 KB total). Unchanged directories are reused with zero Telegram API calls and zero DB duplication.
* **Decrypted Tree Cache:** Local reads (`status`, `diff`, `log`, `checkout`, `merge`) cache fetched subtrees encrypted under `get_app_data_dir()/vcs_tree_cache/<tg_user_id>/` by `subtree_hash`.

### 5.3 Incremental Reference Counting (`blob_ref_counts` & `subtree_ref_counts`)
Instead of materializing an `O(commits × files)` `blob_refs` table inside `:memory:` SQLite (which grows to tens of millions of rows in active workspaces), reference tracking binds directly to Merkle structural deduplication:

* **Merkle Ownership Invariant:**
  * A `subtree` has `subtree_ref_counts.ref_count` equal to the number of live `commits.root_subtree_hash` pointers plus live deduplicated `subtrees` entries that contain it as a child.
  * A content blob has `blob_ref_counts.ref_count` equal to the number of **live deduplicated `subtrees` entries** that directly reference its `file_hash`.
* **O(Changed Nodes) Updates:**
  * Creating a commit increments `subtree_ref_counts` on its `root_subtree_hash`. Only when a new `subtree_hash` is inserted (0 -> 1) does `vcs_db` increment `subtree_ref_counts` on its direct child subtrees and `blob_ref_counts` on its direct file entries!
  * Pruning a commit decrements `subtree_ref_counts` on its `root_subtree_hash`; only when a subtree's count reaches `0` does pruning decrement its direct children recursively.
* **O(1) Deletion Check:** `TrashRepository`, `DefragWorker`, and `FileService` resolve `SELECT ref_count FROM blob_ref_counts WHERE file_hash = ?` in O(1) before deleting any `files` row or Telegram chunk.

### 5.4 Crash-Safe Write Ordering, Single-Flight Sync & Lock-Free GC
To prevent split-brain states between Telegram, `vcs_db`, and `main_db`, mutations obey a strict sequence:

```mermaid
sequenceDiagram
    participant Engine as "VcsEngine"
    participant TG as "Telegram Storage"
    participant VcsDB as "vcs_db (:memory: + WAL)"
    participant MainDB as "main_db (:memory: + WAL)"

    Engine->>TG: "1. Upload new file chunks & new Merkle subtrees (bottom-up)"
    Engine->>VcsDB: "2. batch_write(): insert commit, new subtrees, update branch HEAD & ref_counts"
    VcsDB-->>TG: "Single-flight debounced #tdrive_vcs_db_snapshot (Pull-Before-Push)"
    Engine->>MainDB: "3. Under silent_project_apply: update cloud projection under root_folder_uid"
    MainDB-->>TG: "Single-flight debounced #tdrive_db_snapshot (Pull-Before-Push)"
```

* **Startup Split-Brain Projection Guard:** During `initialize_drive()`, `VcsEngine` compares the computed Merkle root of each project's `main_db` subtree under `root_folder_uid` against `branches[active_cloud_branch].head_commit_id -> root_subtree_hash`. If an earlier crash split Step 2 and Step 3, TDrive automatically heals the `main_db` projection from the authoritative Merkle tree.
* **Lock-Free Garbage Collection & Grace Period:**
  * Autosave compaction respects project retention policy (e.g., collapsing high-frequency `autosave/<device>` snapshots into hourly/daily checkpoints while keeping `manual` commits, tags, and branch heads).
  * GC executes **outside DB write locks** in two asynchronous stages:
    1. **Mark & Reconcile Stage:** Snapshots reachable roots from `vcs_db` and live `main_db` files/versions, fetches missing remote subtrees asynchronously if verification is enabled, repairs any `subtree_ref_counts` / `blob_ref_counts` drift, and filters candidates against a **15-minute grace period** (protecting concurrent uploads from other devices).
    2. **Sweep Stage:** Batch-deletes confirmed zero-ref orphan subtrees (`subtree_msg_id`) and unreferenced `files` chunk messages in resumable batches.

---

## 6. Local Real-Time Sync Engine & Windows Filesystem Architecture

### 6.1 Encrypted Local State, Paths & Logout Isolation
Local bindings, sync baselines, stat caches, and Merkle tree caches must never be stored in plaintext on disk or synced across machines:

* **Path Resolution:** Uses `utils.get_app_data_dir()` exclusively (never hardcoded `./file/user_data/`):
  * Frozen runtime: `%LOCALAPPDATA%\TDrive\sync\local_sync_<tg_user_id>.db` and `%LOCALAPPDATA%\TDrive\vcs_tree_cache\<tg_user_id>\`.
  * Source runtime: `./file/user_data/sync/local_sync_<tg_user_id>.db` and `./file/user_data/vcs_tree_cache/<tg_user_id>/`.
* **At-Rest Encryption:** Both `local_sync_<tg_user_id>.db` (encrypted SQLite wrapper / encrypted record payload fields + HMAC integrity) and cached Merkle subtrees under `vcs_tree_cache/<tg_user_id>/` are AES-256-GCM encrypted using the active user's derived key (`crypto_handler`).
* **Logout Allowlist Guard (`AuthService.perform_logout()`):** Replaces blanket `shutil.rmtree('./file/user_data')` with an explicit cleanup routine removing only active credentials (`info.json`, Telethon session, `pending_ops.bin`, `vcs_pending_ops.bin`, ephemeral preview caches) while preserving `sync/` and `vcs_tree_cache/` across logouts and multi-account switches.

### 6.2 `.tdrive/` Workspace Layout & Ignored Files
Each bound Project workspace contains `<workspace_root>/.tdrive/`:
* `repo.json`: Project `repo_uid`, binding mode (`vcs_workspace`), device ID, and schema version.
* `HEAD`: Active branch name or detached `commit_id`.
* `.tdriveignore`: `.gitignore`-compatible rules shipped with OS and large-asset defaults (Windows `Thumbs.db`, `desktop.ini`, `*.tdrive.part`, `~$*`; Unity `Library/`, `Temp/`, `Obj/`; Unreal `Intermediate/`, `Saved/`, `DerivedDataCache/`; Adobe `Media Cache Files/`, `Adobe Premiere Pro Auto-Save/`).
* **Copied Workspace Guard:** If a scanner detects `.tdrive/repo.json` whose `repo_uid` belongs to another `(repo_uid, canonical_local_path)` entry in `local_sync_<tg_user_id>.db`, TDrive prompts the user to **"Re-link Moved Workspace"** or **"Initialize as New Project"**.

### 6.3 General Cloud Folder Sync Modes & Mutual Exclusion
Non-Project folders can bind local directories via Context Menu -> **Sync Settings** or Upload Folder -> **Enable Sync**:

| Sync Mode | Local Create / Modify | Local Delete | Cloud Create / Modify | Cloud Delete | Concurrent Both-Side Edit |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **`backup` (Default)** | Upload & archive old `file_hash` in `file_versions` | Preserved in cloud (optional trash sync) | Ignored | Ignored | Keep newer / archive prior cloud `file_hash` in `file_versions` |
| **`bidirectional`** | Upload & update baseline | Move cloud item to 30-day Recycle Bin (via baseline) | Download & update baseline | Move local file to OS Recycle Bin (via baseline) | Keep both: `<stem> (conflict <device> <ts>).<ext>`, archive overwritten cloud `file_hash` |
| **`mirror_pull`** | Ignored | Ignored | Download & overwrite local (backup displaced file to OS Recycle Bin) | Move local file to OS Recycle Bin | Cloud wins (local backed up to OS Recycle Bin) |

* **Mutual Exclusion Rule:** Service-layer guards reject enabling `FolderSyncEngine` on any folder that is a Project `root_folder_uid`, any ancestor containing a Project folder, or any descendant inside a Project subtree.

### 6.4 Windows Native Filesystem Hardening
The sync watcher (`WorkspaceWatcher`) and local indexer (`LocalFsIndex`) implement Windows-specific protections:

1. **Native Overlapped `ReadDirectoryChangesW`:** Streams filesystem notifications without polling overhead. On kernel ring-buffer overflow (`ERROR_NOTIFY_ENUM_DIR`)—such as extracting large ZIPs or switching branches—TDrive immediately triggers an asynchronous stat scan against `local_sync_<tg_user_id>.db`.
2. **Zero-Rehash Rename/Move Detection via Windows File IDs:** Stores `(dwVolumeSerialNumber, nFileIndexHigh, nFileIndexLow)` obtained from `GetFileInformationByHandle` alongside `(size, mtime_ns, sha256)` in `local_sync_<tg_user_id>.db`. Renaming or moving a 50 GB file updates the relative path in O(1) without recomputing SHA-256.
3. **Extended-Length Paths (`\\?\`):** Reuses `_to_extended_path()` across directory walking, File ID queries, chunking, and materialization so nested paths exceeding 260 characters (`MAX_PATH`) succeed cleanly.
4. **Two-Scan Write Stabilization:** Requires identical `(size, mtime_ns)` across two consecutive debounce windows and a non-exclusive read open probe before ingesting actively written renders or compiler outputs; sharing violations queue in the persistent oplog rather than failing a snapshot.
5. **Cloud Placeholder Guard:** Inspects Win32 file attributes and skips dehydrated OneDrive/Dropbox/iCloud placeholders (`FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS`, `FILE_ATTRIBUTE_RECALL_ON_DATA_OPEN`, `FILE_ATTRIBUTE_OFFLINE`), preventing unintended third-party hydration storms.
6. **Unicode NFC & Windows Case-Insensitivity:** All Merkle tree keys normalize to Unicode **NFC**. On Windows case-insensitive volumes, incoming trees containing distinct entries differing only by case (e.g., `Readme.md` vs `README.md`) are surfaced cleanly as path-case conflicts instead of silently overwriting one file.
7. **Persistent Local Oplog:** Queued operations persist in `local_sync_<tg_user_id>.db` (`queued`, `running`, `failed`, `retrying`) with exponential backoff and automatic crash recovery on daemon restart.
8. **Symlinks & Deletion Policy:**
   * **Symlinks / NTFS Junctions / Reparse Points:** Safely skipped during scans (never followed) to avoid infinite directory cycles, workspace escapes, and Windows unprivileged `ERROR_PRIVILEGE_NOT_HELD` failures, with non-intrusive status indicators in the Sync Activity panel.
   * **Project Local Deletion Semantics:** Deleting a tracked file in a synced Project workspace records a VCS deletion commit and removes the cloud projection entry directly—**never** routing deleted project files into the global 30-day Cloud Recycle Bin (preventing trash clutter on refactors or branch switches and avoiding stale resurrection conflicts; prior states remain one click away in VCS history).

---

## 7. Merge Engine, Diff & Conflict Resolution UX

### 7.1 Merkle 3-Way Merge Engine
Using Lowest Common Ancestor `Base`, target `Ours`, and incoming `Theirs`:
* Identical `subtree_hash` branches skip entire subtrees immediately in O(1) without descending.
* Single-side additions, modifications, renames (detected via matching `file_hash` when unique), and deletions merge automatically.
* Same-path divergences (**Modify/Modify**, **Delete/Modify**, **Add/Add**, **Case Collision**) pause and emit actionable conflict items (`vcs_conflicts` / UI conflict queue).

### 7.2 Tiered Conflict Resolution & Interactive Diff UX
Resolution UI adapts automatically to content type:

| Content Class | Detection | Built-In UI Experience | Resolution Output |
| :--- | :--- | :--- | :--- |
| **Plain-Text & Code (`<= 5 MB`)** | Extension + `chardet` / valid UTF-8 check | **Interactive Hunk-Level 3-Way Merge Editor** (`Base` / `Ours` / `Theirs`, `highlight.js` syntax highlighting, per-hunk *Accept Ours*, *Accept Theirs*, *Accept Both*, inline text editing) | Saves merged UTF-8 file, uploads encrypted blob, marks conflict resolved |
| **Images** | `.png`, `.jpg`, `.jpeg`, `.webp`, `.bmp`, `.gif`, `.tiff` | **Side-by-Side & Interactive Split-Slider Visual Comparison** with dimensions/EXIF size diff | *Keep Ours*, *Take Theirs*, or *Keep Both* (`<stem> (theirs-<short_id>).<ext>`) |
| **Binary & Large Media (`> 5 MB`)** | Size > 5 MB or non-text binary MIME | **Structured Metadata Diff Card** (byte size, `mtime`, SHA-256 prefix, video/document preview thumbnails when cached) | *Keep Ours*, *Take Theirs*, or *Keep Both*; optional **"Open in External Merge Tool"** button if configured |

---

## 8. Decentralized Collaboration & Fork Protocol

TDrive enables peer project collaboration with zero central coordinator.

### 8.1 Mode A: Collab Hub Group (Control Plane × Zero-Copy Data Plane)

```mermaid
sequenceDiagram
    participant C as "Collaborator TDrive"
    participant Hub as "Collab Hub Private Supergroup"
    participant O as "Owner TDrive"
    participant OPriv as "Owner Private Storage Group"

    C->>Hub: "Upload delta blobs encrypted with collab_key_epoch_N"
    C->>Hub: "Post COMMIT_PUSH & MR_OPEN (Merkle root ref + epoch_id)"
    Hub-->>O: "Telethon NewMessage listener / cursor catch-up"
    O->>Hub: "Inspect Merkle diff & preview delta blobs"
    O->>O: "Approve MR -> O(1) Zero-Copy reference (collab_group, epoch_N, msg_id)"
    O->>Hub: "Post MR_MERGE & REF_UPDATE(main) signed by owner sender_id"
    opt "Optional background ownership consolidation"
        O->>OPriv: "Re-encrypt & mirror shared chunks into private group (background)"
    end
```

* **Control Plane & Sender Authentication:**
  * Uses a dedicated private, permanently muted Telegram supergroup with TTL disabled and **`anonymous=False`** (anonymous admin mode strictly forbidden so every event carries an authentic `msg.sender_id`).
  * Events (`REPO_INIT`, `COMMIT_PUSH`, `MR_OPEN`, `MR_COMMENT`, `MR_APPROVE`, `MR_MERGE`, `MR_REJECT`, `REF_UPDATE`, `KEY_ROTATE`) verify `msg.sender_id`: collaborators may mutate only `forks/<sender_tg_id>/*` and MR discussion threads; only `owner_tg_id` (or appointed maintainers) may emit protected branch `REF_UPDATE`, `MR_*` decisions, or `KEY_ROTATE`.
* **Key Isolation & Epoch Rotation (`collab_key_epoch_N`):**
  * **Zero Personal Key Exposure:** No participant ever shares their personal `api_id` storage key. The owner generates an isolated 256-bit project key (`collab_key_epoch_1`).
  * **Verified Key Onboarding:** Delivered inside an encrypted key envelope verified via an **out-of-band pairing passphrase / verification code** so standard non-E2E Telegram DMs cannot trivially intercept project keys silently.
  * **Member Revocation:** Removing a collaborator evicts them from the supergroup, rotates the project key to `collab_key_epoch_(N+1)`, distributes the new key to remaining members, and encrypts all subsequent commits/chunks with the new epoch. **Explicit Security Boundary:** Telegram message deletion cannot erase keys already cached locally by an evicted member; key rotation guarantees forward secrecy for all future commits and epochs after revocation, while historical pre-revocation epochs remain subject to the user's prior access.
* **Zero-Copy Shared Chunk References + Optional Private Consolidation:**
  * Merging a collaborator MR into `main` records chunk pointers referencing `(collab_group_id, epoch_id, msg_id)` in `blob_ref_counts` (`storage_scope = 'collab_shared'`). **Merging a 50 GB media MR completes in milliseconds with zero duplicate download/re-upload traffic.**
  * Users who want permanent independence from the Collab Hub group can trigger an optional **"Consolidate to Private Storage"** background job that streams and re-encrypts shared chunks into their personal Storage Group cleanly.
* **Offline Catch-Up & Deleted-Message DAG Gap Tolerance:** Telethon cursor tracking (`last_synced_msg_id`) replays missed events upon reconnect; if a deleted message breaks a collaborator branch's parent chain, only that affected ref marks `incomplete_history` without halting `main` or other collaborators.

### 8.2 Mode B: Sharded One-Shot Fork & Patch Links (`tdrive://fork/` & `tdrive://patch/`)
Extending `core_app/application/share/share_service.py` and `core_app/core/share_crypto.py` for asynchronous sharing without persistent collaboration groups:

* **Three Export Scopes:**
  1. **`Snapshot` (Shallow):** Exports only the selected commit's Merkle root, files, and provenance (stripping history).
  2. **`Full History`:** Exports one or all branches, tags, and reachable Merkle subtrees.
  3. **`Patch` (`tdrive://patch/`):** Exports delta commits, trees, and changed blobs relative to a specified common ancestor commit for clean upstream 3-Way Merge import.
* **Ephemeral Cryptography & Sharded Package Manifest:**
  * Each export generates a single-use 128-bit `pkg_key` (`derive -> AES-256-GCM`), leaving personal `api_id` keys untouched.
  * Because `share_crypto.py` enforces `MAX_SHARE_PACKAGE_BYTES = 32 MB` per metadata package (`zlib` bomb guard), large histories/manifests automatically split across a **Sharded Package Manifest**: a root manifest enumerating ordered encrypted shard message IDs in the Relay Channel, each bounded cleanly below 32 MB, downloaded and verified sequentially before import.

---

## 9. CLI (`tdrive.exe`), Authenticated Local IPC & Packaging

### 9.1 Single-`COLLECT` Dual-EXE Packaging (`TDrive.spec`) & `< 50 ms` CLI
* **Why Single Shared `COLLECT` (Not `MERGE()`):** Under PyInstaller (`6.17.0`), `MERGE()` targets separate one-folder outputs with cross-referencing dependencies, which breaks `installer/TDrive.iss` (`Source: "..\dist\TDrive\*"`) and `_internal` isolation assertions. Instead, `TDrive.spec` passes two `EXE` targets into **one shared `COLLECT`**:
  1. **`TDrive.exe` (`console=False`)**: Full PySide6 + QtWebEngine desktop application + background daemon/tray mode (`--daemon`).
  2. **`tdrive.exe` (`console=True`)**: **Pure-Python zero-Qt CLI client** (imports only stdlib + `ctypes` + lightweight JSON CLI parser, excluding PySide6/Qt6/Telethon/cryptography) sharing the same `_internal/` directory—achieving **< 50 ms cold-start latency** with negligible installer size overhead.
* **Installer `PATH` Integration (`installer/TDrive.iss`):** Adds a default-checked `[Tasks]` item (`addtopath`) appending `{app}` to `HKCU\Environment\Path` with `ChangesEnvironment=yes` (broadcasting `WM_SETTINGCHANGE` immediately) and removing `{app}` cleanly on uninstall.

### 9.2 Dedicated Authenticated Local IPC & Auto-Daemon Lifecycle
Rather than overloading `SingleInstanceBridge` (which enforces 16 KB max payloads, 2 s idle timeouts, and one-way `OK\n` URL forwarding), `TDrive.exe` hosts a dedicated CLI IPC listener when running in GUI or `--daemon` mode:

* **Transport & Security:**
  * Server side binds `QLocalServer` on `TDrive_CLI_IPC_v1_<user_hash>` configured with `QLocalServer.SocketOption.UserAccessOption` (restricting Windows Named Pipe access strictly to the current OS user across elevated/non-elevated same-user contexts).
  * On startup, the server writes a **per-session random 256-bit secret token** into `get_app_data_dir()/ipc_session.token` protected by user-only OS ACLs. Every new CLI client connection authenticates with that token before dispatching commands.
  * Client side (`tdrive.exe`) opens `\\.\pipe\TDrive_CLI_IPC_v1_<user_hash>` directly via Python Win32 file/ctypes calls (zero Qt initialization).
* **Bidirectional NDJSON Streaming Protocol:** Newline-delimited JSON frames support progress streaming (live terminal progress bars for `commit`, `sync`, `fork`, `gc`), `Ctrl+C` cancellation propagation, `--json` machine-readable responses, and typed `ErrorCode.*` errors.
* **Auto-Daemon & Verified Auth Check:**
  * If no live pipe responds, `tdrive.exe` spawns `TDrive.exe --daemon` in the background (headless/tray mode sharing the single Telegram `StringSession` and in-memory SQLite DBs without lock contention), awaits pipe readiness, and runs the command transparently. Passing **`--no-autostart`** disables background launching and returns `DAEMON_NOT_RUNNING`.
  * Commands execute a real session-liveness check before mutating cloud state; unauthenticated or expired sessions immediately return **`AUTH_REQUIRED`** (or open the login UI if `--interactive` is supplied).

### 9.3 CLI Subcommands & Web Bridge Alignment

| Category | Commands | Behavior |
| :--- | :--- | :--- |
| **Workspace & Init** | `tdrive init [path] [--name N] [--cloud-path P]`<br>`tdrive sync add <local> <cloud> --mode backup\|bidirectional\|mirror_pull`<br>`tdrive sync run [<id>]` | Bind `.tdrive/` Project or 3-mode non-Project sync folder |
| **Status, History & Diff** | `tdrive status [--json]`<br>`tdrive log [-n 20] [--branch B]`<br>`tdrive diff [<refA> <refB>]` | Workspace changes, commit DAG history, and file/text diffs |
| **Commit & Branching** | `tdrive commit [-m "msg"] [--files ...]`<br>`tdrive branch [name]`<br>`tdrive checkout <branch_or_tag>` | Create Merkle commits, switch branches, update cloud projection silently |
| **Merge & Resolve** | `tdrive merge <source>`<br>`tdrive resolve <path> --ours\|--theirs\|--file <merged>` | Run 3-way merge and resolve pending conflicts |
| **File Versions & Maintenance** | `tdrive versions list <cloud_path>`<br>`tdrive versions restore <cloud_path> <ver>`<br>`tdrive gc [--dry-run \| --execute]`<br>`tdrive daemon status\|stop` | Manage Tier 1 `file_versions`, audit/sweep orphan chunks, control `--daemon` |
| **Collaboration & Forking** | `tdrive collab init\|join\|push\|pull\|mr\|revoke`<br>`tdrive fork export [--scope snapshot\|history\|patch]`<br>`tdrive fork import <tdrive://...>` | Drive Mode A Collab Hub and Mode B sharded `tdrive://fork/` workflows |

* **UI Web Bridge Conformance:** All Project, Sync, Merge, Collab, and GC UI calls adhere to `web/js/core/api_service.js` and `core_app/presentation/web_bridge/api_bridge.py` (`_callBridgePreferSignal` / `_callBridgeSignalWithTimeout` for long-running sync/merge/fork/GC jobs; never nesting synchronous `_callBridge`). All new UI labels and error keys align with `web/locales/zh-TW.json` and `en-US.json`.
