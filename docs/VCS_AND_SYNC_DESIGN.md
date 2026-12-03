# TDrive Git-Like Version Control, Folder Sync, CLI & Decentralized Collaboration Design

> **Document Status:** Design Specification / Roadmap (`2026-12-03`, Hardened Revision)  
> **Target Platform:** TDrive Desktop Client (Windows x64 / Python 3.10+ / PySide6 + Telethon)

---

## Vision & Product Positioning

This specification defines the next major architectural expansion of **TDrive**, unifying **automatic folder backup/sync**, **per-file basic version history**, and **Git-like project version control, CLI automation, and decentralized collaboration/forking** into a single cohesive system.

### Positioning Boundary: Complementing Git, Not Replacing It
* **Not a replacement for source-code Git:** Line-level source code workflows and code review remain best served by Git and GitHub.
* **Bridging the "Large Files × Whole-Folder Snapshots × Unlimited Encrypted Storage" gap:** Designed for video editing projects (Premiere / DaVinci), design and 3D assets (PSD / Blender / CAD), game engine workspaces (Unity / Unreal), AI model weights and datasets, research data, and archive backups — delivering **zero-server, zero-subscription, unlimited-size, end-to-end AES-256-GCM encrypted** Git-style workflows.
* **Native fit with TDrive internals:** Directly reuses TDrive's SHA-256 content-addressed `files` table, 8 MB encrypted chunking pipeline (`file_processor.py` and `TransferService`), encrypted relay sharing engine (`ShareService` and `share_crypto.py`), and single-instance local IPC (`link_handler.py`).

---

## 1. Core Architectural Decisions

| # | Area | Finalized Design |
| :--- | :--- | :--- |
| **1** | **Entry Point & Project Sources** | Dedicated top-level **Projects** page; standard cloud drive files support basic version history, and any existing cloud folder can be promoted into a project at any time. Projects support three creation sources: **Existing Cloud Folder**, **Local Folder**, or **Blank Project** — the latter two can be imported/mounted to any cloud path on demand. |
| **2** | **Dual-Source Edit Semantics** | Edits from both the **cloud folder** and the **local workspace** are valid mutations. The **cloud folder** acts as a live projection of its target branch (UI actions automatically create cloud commits advancing that branch); the **local folder** acts as an independent working tree (accumulating edits for manual or scheduled commits) reconciled with the cloud branch via **3-Way Merge** and startup projection reconciliation. |
| **3** | **General Cloud Folder Sync** | Standard (non-project) cloud folders support folder sync, configurable by binding a local folder or enabling sync directly during folder upload. Supports three selectable modes: **One-Way Backup (Local → Cloud, default)**, **Bidirectional Sync**, and **One-Way Pull (Cloud → Local)**. Conflicts preserve both copies and record overwritten versions in file history. Strictly mutually exclusive with Project folders and their subtrees. |
| **4** | **Basic File Version History** | Retains the latest **N versions (default `10`, configurable in Settings or set to unlimited)** keyed by content-addressed `file_hash` (SHA-256). Overwriting an existing filename automatically archives the prior `file_hash`, supporting one-click restore, download, or pruning. When a folder is promoted to a project, its current state becomes the Initial Commit while prior per-file history remains read-only and accessible. |
| **5** | **Project Auto-Backup Policy** | **Configurable per project:** defaults to a dedicated **`autosave/<device>` branch** (keeping `main` clean while allowing instant restore or one-click Squash & Merge); projects may optionally switch to committing directly onto the current branch tagged as `auto-snapshot`. |
| **6** | **Merge Engine & Conflict UI** | **File-level 3-Way Merge (LCA comparison by `file_hash`)**: single-side changes merge automatically; same-path conflicts offer **Keep Ours / Take Theirs / Keep Both**. For plain-text and source files, the UI additionally provides side-by-side Diff previews and line-level manual merge assistance. |
| **7** | **Three-Tier Storage & Cloud Objects** | (1) `file_versions` resides in `main_db` (keyed by `file_hash`); (2) project DAG metadata resides in a dedicated **`vcs_db`** (`VcsMetadataManager` with independent WAL, `#tdrive_vcs_db_snapshot`, optimistic locking, and **Pull-Before-Push** merge to prevent multi-device Last-Write-Wins overwrites), with compressed encrypted **Tree Objects** stored in Telegram as the Single Source of Truth for commit contents and cached locally; (3) machine-local bindings and sync baselines reside in user-partitioned **`local_sync_<tg_user_id>.db`**, preserved across logouts. |
| **8** | **Local Workspace Layout (`.tdrive/`)** | Mirrors Git by placing a hidden **`.tdrive/`** directory inside each managed workspace (`repo.json`, `HEAD`, local `index.sqlite` hash cache, `.tdriveignore`) paired with `(repo_id, canonical_local_path)` tracking in `local_sync_<tg_user_id>.db` to detect copied folders and handle `ReadDirectoryChangesW` overflows safely. |
| **9** | **CLI & Local IPC Control** | Provides a `tdrive` CLI on system `PATH` communicating over local IPC (extending `SingleInstanceBridge`) with the running TDrive daemon. Auto-starts minimized to tray (`--background-daemon`) when stopped, immediately returns **`AUTH_REQUIRED`** if login is needed (with optional `--interactive`), and avoids binary bloat via PyInstaller `MERGE()` or a zero-Qt console shim. |
| **10** | **Deletion Protection & Manual GC** | Adopts an **Append-Only** policy: project history and auto-backups never delete Telegram chunks automatically. Permanent deletion in `TrashRepository` checks `files.hash` across `file_folder_map`, `file_versions.file_hash`, and `vcs_db.blob_refs.file_hash`. **Manual GC** verifies/rebuilds `blob_refs` from Tree Objects before sweeping unreferenced orphan chunks. |
| **11** | **Dual-Mode Collab Hub & Fork** | **Mode A (Project Collab Hub Group):** Control-Plane / Data-Plane separation — a non-anonymous private supergroup stores **only lightweight encrypted control events** (with `key_epoch` rotation on member revocation and graceful `incomplete_history` handling for deleted messages); each collaborator pushes delta blobs to **their own personal Relay Channel** (sharing `invite_hash` + ephemeral key in `COMMIT_PUSH`) while members mirror merged chunks into their private storage.<br>**Mode B (One-Shot Fork Links):** Extends `ShareService` to export `tdrive://fork/...` links (single-branch full history, all branches, or shallow snapshot) and downstream `tdrive://patch/...` delta bundles. |

---

## 2. System Architecture Overview

```mermaid
flowchart TD
    subgraph EntryLayer["Entry Points"]
        GUI["TDrive Web UI\n(Drive / Sync Settings / Projects / Diff & Merge)"]
        CLI["tdrive CLI (PATH)\n(--json / AUTH_REQUIRED / --interactive)"]
        FSWatch["Workspace Watcher & Scheduler\n(Reads .tdrive/ index & ERROR_NOTIFY_ENUM_DIR recovery)"]
    end

    CLI <-->|"Local IPC (QLocalSocket / JSON-RPC)\nAuto-starts tray daemon if stopped"| Daemon["TDriveService (PySide6 + qasync)"]
    GUI <-->|"QWebChannel (api_bridge.py)"| Daemon
    FSWatch --> Daemon

    subgraph EngineLayer["Application Services"]
        SyncEng["FolderSyncEngine\n(Backup / Bidirectional / Mirror Pull)"]
        VcsEng["VcsEngine\n(Commit / Branch / Checkout / 3-Way Merge / Reconcile)"]
        CollabEng["CollabHub & ForkEngine\n(Hub Listener + Per-User Relay Packager)"]
        GCEng["Manual GC & Content-Addressed Ref Guard"]
    end

    Daemon --> SyncEng
    Daemon --> VcsEng
    Daemon --> CollabEng
    Daemon --> GCEng

    subgraph StorageLayer["Three-Tier Storage & Telegram Backend"]
        MainDB["main_db (:memory: + WAL)\nfolders / files(hash) / file_folder_map / file_versions(file_hash)"]
        VcsDB["vcs_db (:memory: + WAL)\nPull-Before-Push snapshots / repos / commits / blob_refs(file_hash)"]
        LocalDB["local_sync_<tg_user_id>.db (Machine-Local)\n(repo_id, canonical_path) / Sync Baselines (Preserved on Logout)"]
        DotDir[".tdrive/ (Workspace Root)\nrepo.json / HEAD / index.sqlite / .tdriveignore"]
        TGStorage["Telegram Private Storage Groups\n8MB AES-GCM Blobs + Compressed Trees (SSOT) + DB Snapshots"]
        TGHub["Telegram Collab Hub & Personal Relays\nEncrypted Control Events + Per-Collaborator Delta Relays"]
    end

    SyncEng --> MainDB
    SyncEng --> LocalDB
    SyncEng --> DotDir
    VcsEng --> MainDB
    VcsEng --> VcsDB
    VcsEng --> LocalDB
    VcsEng --> DotDir
    CollabEng --> VcsDB
    CollabEng --> TGHub
    GCEng --> MainDB
    GCEng --> VcsDB
    GCEng --> TGStorage
    MainDB --> TGStorage
    VcsDB --> TGStorage
```

---

## 3. Three-Tier Database & Object Model

To preserve `main_db` in-memory query speed, support cross-device cloud restoration, eliminate integer primary-key drift across devices, and isolate machine-local filesystem paths, persistence is split across three tiers:

### 3.1 `main_db` Extension: Content-Addressed File Version History (`file_versions`)

Extending [database.py](../core_app/infrastructure/database/main_db/database.py), filename overwrites archive the previous version's **content hash (`file_hash`)** rather than its machine-local `AUTOINCREMENT` `files.id`:

```sql
CREATE TABLE IF NOT EXISTS file_versions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    map_id INTEGER NOT NULL,          -- References file_folder_map.id
    file_hash TEXT NOT NULL,          -- Content-addressed SHA-256 matching files.hash
    file_size REAL NOT NULL,          -- Cached byte size for fast version list rendering
    version_num INTEGER NOT NULL,     -- Monotonic per-file version number (1, 2, 3...)
    created_at REAL NOT NULL,         -- Version creation timestamp
    source TEXT NOT NULL,             -- 'upload_overwrite' | 'sync_conflict' | 'restore' | 'manual'
    note TEXT DEFAULT NULL,
    FOREIGN KEY (map_id) REFERENCES file_folder_map (id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_fv_map_ver ON file_versions(map_id, version_num DESC);
CREATE INDEX IF NOT EXISTS idx_fv_file_hash ON file_versions(file_hash);
```

* **Why `file_hash` instead of `files.id`:** `files.id` is a local SQLite `AUTOINCREMENT` integer that diverges across devices, collaborator imports, and deleted-then-restored entries. Using `file_hash` (matching `files.hash` `UNIQUE`) ensures version references remain globally immutable and never drift.
* **Retention Policy:** Adds `file_version_limit` to `SettingsManager` (default `10`; `0` or `-1` means unlimited). On overwrite (upload replacement, sync update, or conflict resolution), the displaced `file_hash` is recorded in `file_versions`. Exceeding the retention limit prunes only the oldest `file_versions` metadata rows (under the append-only policy, underlying `files` records and Telegram chunks are reclaimed only during Manual GC).
* **Transition to Project:** Promoting a cloud folder to a project creates an Initial Commit from the latest tree state while keeping existing `file_versions` rows intact and readable for single-file restores.

### 3.2 `vcs_db`: Project Metadata, Version DAG & Pull-Before-Push Sync

Following the pattern of [share_database.py](../core_app/infrastructure/database/share_db/share_database.py), a dedicated singleton **`VcsDatabaseConnection`** manages project state (`:memory:` SQLite + `RLock` + `batch_write()` + independent WAL `vcs_pending_ops.bin` + `#tdrive_vcs_db_snapshot`):

| Table | Key Columns | Purpose |
| :--- | :--- | :--- |
| **`repos`** | `repo_id` (UUID), `name`, `root_folder_id` (nullable cloud folder projection), `default_branch`, `active_cloud_branch`, `backup_policy` (`autosave_branch` \| `current_branch`), `autosave_retention`, `collab_hub_id`, `updated_at`, `created_at` | Project registry and per-project auto-backup settings |
| **`branches`** | `repo_id`, `name`, `head_commit_id`, `is_protected`, `owner_only`, `status` (`active` \| `incomplete_history`), `updated_at` | Branch pointers (`main`, `autosave/<device>`, `forks/<uid>/<branch>`) |
| **`tags`** | `repo_id`, `name`, `commit_id`, `message`, `created_at` | Immutable milestone tags |
| **`commits`** | `commit_id` (SHA-256), `repo_id`, `tree_hash`, `tree_msg_id` (64-bit global msg ID), `author_id`, `author_name`, `message`, `kind` (`manual` \| `auto` \| `cloud_auto` \| `merge`), `created_at` | Commit nodes pointing to cloud-stored compressed Tree objects |
| **`commit_parents`** | `commit_id`, `parent_commit_id`, `parent_order` | Supports linear commits (1 parent) and merge commits (2 parents) in the DAG |
| **`blob_refs`** | `repo_id`, `commit_id`, `file_hash` | Derived index of `files.hash` values referenced per commit for fast GC and Fork packaging (reconciled against Tree Objects) |
| **`collab_hubs`** | `repo_id`, `telegram_group_id`, `repo_key_enc`, `key_epoch`, `owner_tg_id`, `role` (`owner` \| `collaborator`), `last_synced_msg_id`, `invite_hash` | Collaboration hub binding, epoch-versioned `repo_key`, and catch-up cursor |
| **`merge_requests`** | `mr_id`, `repo_id`, `source_ref`, `target_branch`, `source_commit_id`, `author_tg_id`, `status` (`open` \| `approved` \| `merged` \| `rejected` \| `incomplete_history`), `hub_msg_id`, `title`, `updated_at`, `created_at` | Tracks collaborator Merge Requests and owner review decisions |

#### Multi-Device Concurrent Snapshot Safety (Optimistic Locking + Pull-Before-Push)
Existing `ShareMetadataManager.sync_db_to_cloud()` ([share_metadata_manager.py](../core_app/infrastructure/telegram/share_metadata_manager.py)) uploads a full snapshot and immediately calls `delete_messages` on older snapshots. In a multi-device VCS setup (e.g., home PC and work PC both running `autosave/<device>` concurrently), naive Last-Write-Wins would silently erase another device's commits and branches.

**`VcsMetadataManager`** replaces naive overwrite with **Optimistic Locking + Pull-Before-Push Merge**:
1. **Snapshot Header Tracking:** Tracks `(last_snapshot_msg_id, snapshot_version)` locally and embeds `snapshot_version` + `parent_snapshot_msg_id` inside each uploaded `#tdrive_vcs_db_snapshot` caption/payload.
2. **Pre-Upload Check (Pull-Before-Push):** Before uploading a new snapshot, `VcsMetadataManager` queries the storage group for the latest `#tdrive_vcs_db_snapshot` message ID.
3. **Deterministic Local Merge on Conflict:** If a newer remote snapshot exists (`remote_msg_id != last_snapshot_msg_id`):
   * Download and decrypt the remote snapshot into a temporary in-memory SQLite connection.
   * **Append-only DAG tables** (`commits`, `commit_parents`, `blob_refs`): union-insert missing rows keyed by immutable `commit_id` / `(commit_id, file_hash)`.
   * **Mutable ref/metadata tables** (`repos`, `branches`, `tags`, `collab_hubs`, `merge_requests`): merge per key (`(repo_id, name)` / `mr_id`) — device-scoped `autosave/<device>` branches never collide; shared branches resolve by fast-forward ancestry first or latest `updated_at` / divergent branch preservation (`<branch>-conflict-<device>`).
4. **Commit & Cleanup Order:** Increment `snapshot_version`, upload the merged snapshot, confirm upload success, and **only then** delete superseded snapshot messages.

#### Compressed & Encrypted Tree Objects (Single Source of Truth)
* Large repositories may contain tens of thousands of files; keeping full directory trees out of `:memory:` SQLite keeps cloud DB snapshots fast and compact.
* Each commit serializes its file manifest (`rel_path`, `file_hash`, `size`, `mtime`, `mode`) into canonical JSON/MsgPack, compresses with `zlib`, encrypts with `AES-256-GCM` using `generate_key_from_api_id(api_id)` (or the project's `repo_key`), and stores it in Telegram (`tree_msg_id`).
* **Single Source of Truth (SSOT):** The compressed **Tree Object** is authoritative for commit contents. `vcs_db.blob_refs` is strictly a derived lookup index; if `blob_refs` is missing or out of sync for any commit, Manual GC reads/rebuilds the exact `file_hash` set directly from the commit's Tree Object during the Mark phase.
* Decrypted trees are cached locally under `user_data/vcs_tree_cache/<tg_user_id>/` (keyed by `tree_hash`) so `log`, `diff`, `checkout`, and `merge` operate locally without redundant network fetches.

### 3.3 Machine-Local `local_sync_<tg_user_id>.db`, Logout Safety & `.tdrive/` Workspaces

Local filesystem paths are strictly excluded from cloud-synced databases so signing in on another PC never breaks path assumptions:

* **Logout Persistence Guard ([auth_service.py](../core_app/application/auth/auth_service.py)):**
  * Currently, `AuthService.perform_logout()` calls `shutil.rmtree('./file/user_data')`, which would destroy all folder sync schedules and `sync_baseline` tables, causing two-way sync resurrection storms or massive conflict duplicates upon re-login.
  * **Required Refactor:** Partition local sync state by Telegram User ID (`file/user_data/sync/local_sync_<tg_user_id>.db`) and update `perform_logout()` to delete only session/credential files (`info.json`, Telethon session, `pending_ops.bin`, `vcs_pending_ops.bin`, and ephemeral preview caches) while **strictly preserving `file/user_data/sync/` and `vcs_tree_cache/`** across logouts.
* **`local_sync_<tg_user_id>.db`** (disk SQLite):
  * `folder_sync_bindings`: Standard folder sync bindings (`cloud_folder_id`, `local_path`, `sync_mode`, `conflict_policy`, `last_sync_at`, `enabled`).
  * `workspace_registry`: Keyed by composite primary key **`(repo_id, canonical_local_path)`** (`device_name`, `watch_enabled`, `autosave_interval_sec`, `last_seen_at`).
  * `sync_baseline`: Last synchronized `(rel_path -> file_hash, size, mtime)` state used by bidirectional sync to distinguish local deletions from remote additions.
* **Workspace Hidden Directory `<workspace>/.tdrive/`:**
  * `repo.json`: Project UUID (`repo_id`), binding type (`vcs_workspace` or `folder_sync`), and device metadata.
  * `HEAD`: Currently checked-out branch name or detached commit ID.
  * `index.sqlite`: Local stat cache `(rel_path, size, mtime_ns) -> sha256` to avoid re-hashing unchanged multi-gigabyte files during status scans.
  * `.tdriveignore`: `.gitignore`-compatible exclusion rules combined with built-in OS and **large-engine presets** (e.g., Windows `Thumbs.db`, `desktop.ini`, `*.tdrive.part`, `~$*`; Unity `Library/`, `Temp/`, `Obj/`; Unreal `Intermediate/`, `Saved/`, `DerivedDataCache/`; Premiere `Media Cache Files/`, `Adobe Premiere Pro Auto-Save/`). In project workspaces, `.tdriveignore` itself can be version-controlled and shared across forks.

---

## 4. Folder Sync Engine & Dual-Source Mutation Flows

### 4.1 Three-Mode Sync for General Cloud Folders

Users can configure sync via **Cloud Folder Context Menu → Sync Settings** or **Upload Folder Dialog → Enable Sync**:

| Sync Mode | Local Create / Modify | Local Delete | Cloud Create / Modify | Cloud Delete | Conflict (Both Modified Since Baseline) |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **`backup` (One-Way Backup, default)** | Upload & archive old `file_hash` in `file_versions` | Keep in cloud by default (optional mirror to Trash) | Ignored (never overwrites local) | Ignored | Keep copy and archive displaced cloud `file_hash` in `file_versions` |
| **`bidirectional` (Two-Way Sync)** | Upload & sync to cloud | Detected via `sync_baseline` → move cloud item to Trash | Download & sync to local | Detected via `sync_baseline` → move local file to OS Recycle Bin / `.tdrive/trash` | **Keep both copies:** retain newer or rename to `<name> (conflict <device> <timestamp>).<ext>`, and record prior cloud `file_hash` in `file_versions` |
| **`mirror_pull` (One-Way Pull)** | Ignored (never uploaded) | Ignored | Download & overwrite local (backing up overwritten local file to `.tdrive/local_backup/` or OS Recycle Bin) | Move local file to OS Recycle Bin | Cloud wins after backing up local modified file |

#### Mutual Exclusion Rule (Loop Prevention)
* **Strict Service-Layer Enforcement:** Any cloud folder promoted to a Project (`repos.root_folder_id`) — along with its entire ancestor and descendant subtree — is **strictly prohibited** from binding to `FolderSyncEngine`.
* Attempting to enable general folder sync on a Project folder (or nested subfolder/parent of a Project) is rejected cleanly in both UI and CLI; `VcsEngine` exclusively owns synchronization and auto-backup for project trees, preventing `local → bidirectional sync → cloud_auto commit → workspace pull → local` ping-pong loops.

### 4.2 Dual-Source Project Workflow (Cloud × Local) & Resilience

1. **Project Creation & Import Paths:**
   * **Promote Existing Cloud Folder:** Binds the existing `folder_id` as `repos.root_folder_id`, snapshots its subtree as the Initial Commit on `main`, and keeps the folder browsable in the drive view.
   * **Import Local Folder / Blank Project:** Creates a `repo_id` and allows mounting/projecting it onto any cloud folder path (`repos.root_folder_id`) immediately or later.
2. **Cloud-Side Mutations:**
   * Uploads, overwrites, renames, moves, or deletions performed inside a project's projected cloud folder via the TDrive UI trigger hooks in `FileService` / `TransferService` that automatically emit a `kind = 'cloud_auto'` commit on `active_cloud_branch` (with short debounce coalescing for batch drag-and-drop uploads).
3. **Local-Side Mutations & Watcher Overflow Resilience:**
   * `WorkspaceWatcher` monitors the local folder via Windows `ReadDirectoryChangesW` (using enlarged ring buffers where supported) paired with periodic reconciliation.
   * **Buffer Overflow Recovery (`ERROR_NOTIFY_ENUM_DIR`):** Because `ReadDirectoryChangesW` drops events if its kernel buffer (default 64 KB) overflows during bulk archive extraction or branch checkout, receiving `ERROR_NOTIFY_ENUM_DIR` immediately schedules a full directory stat reconciliation against `.tdrive/index.sqlite`.
   * **Locked-File Handling:** Files exclusively locked by active renders/compilers (`PermissionError` / sharing violation) are skipped and queued for retry with exponential backoff rather than aborting an entire `autosave` snapshot.
   * **Copied Workspace `repo_id` Collision Guard:** If a directory scan discovers `.tdrive/repo.json` with an existing `repo_id` at a `canonical_local_path` not registered in `workspace_registry`, TDrive prompts the user to choose **"Re-link Moved Workspace"** (updates path) or **"Import as New Project"** (generates a fresh `repo_id` while preserving history or starting clean).
4. **Auto-Backup & Squash:**
   * **`autosave_branch` (default):** Background schedules or debounced file changes commit snapshots to `autosave/<device_id>`, keeping `main` clean. Users can restore any autosave snapshot or run **Squash & Merge** into a target branch.
   * **`current_branch`:** Projects configured for linear history commit `kind = 'auto'` snapshots directly onto the active `HEAD` branch, collapsed by default in the UI timeline.
5. **Reconciling Cloud and Local Branches & Split-Brain Recovery:**
   * **Pull / Push / Merge:** Finds the Lowest Common Ancestor (LCA) between the local branch and cloud branch — fast-forwards when linear, or runs the **3-Way Merge Engine** when diverged before updating both pointers and the cloud folder projection.
   * **Startup Cloud Projection Reconciliation (Split-Brain Guard):** During `initialize_drive()`, `VcsEngine` compares the Tree Hash of each project's `active_cloud_branch` against the computed hash of the `main_db` subtree under `root_folder_id`. If a previous `checkout` or batch upload suffered a split-brain failure (`vcs_db` snapshot succeeded while `main_db` snapshot failed due to `FloodWait` or disconnect), TDrive automatically repairs the `main_db` projection from the authoritative Tree Object (cached locally or fetched from Telegram) before exposing the folder.

---

## 5. Merge Engine & Conflict Resolution (3-Way Merge + Text Diff)

### 5.1 File-Level 3-Way Merge Matrix

Given Lowest Common Ancestor `Base`, target branch `Ours`, and incoming branch `Theirs` compared per relative path by `file_hash`:

| Base | Ours | Theirs | Merge Outcome |
| :--- | :--- | :--- | :--- |
| `X` | `X` | `X` | Keep `X` |
| `X` | `Y` | `X` | Auto-take `Y` (Ours modified) |
| `X` | `X` | `Z` | Auto-take `Z` (Theirs modified) |
| `X` | `Y` | `Y` | Auto-take `Y` (identical change on both sides) |
| `X` | `Deleted` | `X` | Auto-delete |
| `X` | `X` | `Deleted` | Auto-delete |
| `Absent` | `Y` | `Absent` | Auto-keep `Y` |
| `Absent` | `Absent` | `Z` | Auto-add `Z` |
| `X` | `Y` | `Z` (`Y != Z`) | **Conflict (Modify / Modify)** |
| `X` | `Deleted` | `Z` | **Conflict (Delete / Modify)** |
| `Absent` | `Y` | `Z` (`Y != Z`) | **Conflict (Add / Add)** |

### 5.2 Conflict Resolution & Plain-Text Diff Assist

* **Binary & Large Media Files:** The conflict resolver displays filename, size, timestamp, and thumbnail/preview metadata for both sides with three one-click actions:
  1. **Keep Ours**
  2. **Take Theirs**
  3. **Keep Both** (automatically renames the incoming file to `<name> (theirs-<short_commit>).<ext>`)
* **Plain-Text & Source Files (auto-detected via extension and `chardet`/UTF-8, capped at e.g. `<= 5 MB`):**
  * Renders a **Side-by-Side Diff** comparing `Base`, `Ours`, and `Theirs`.
  * Provides a lightweight **line-level merge editor** (accept current hunk / accept incoming hunk / keep both / manual edit), saving the resolved output as the merged blob and marking the conflict resolved.

---

## 6. Dual-Mode Collaboration & Fork Protocol (Control Plane vs. Data Plane)

TDrive supports decentralized collaboration without any central coordination server.

### 6.1 Mode A: Project Collab Hub Group

To enable real-time Merge Request review and automatic offline catch-up without hitting Telegram's 995,000-message storage group limit or risking data loss if members leave a group, Mode A enforces **Control-Plane / Data-Plane separation**:

* **Control Plane (Dedicated Non-Anonymous Private Telegram Supergroup):**
  * Created by the owner via [telegram_comms.py](../core_app/infrastructure/telegram/telegram_comms.py) (TTL disabled, permanently muted, member permissions restricted so collaborators cannot delete others' messages or alter group settings, and **anonymous admin mode strictly disabled (`anonymous=False`)** so every message exposes a real user `sender_id`).
  * Stores **zero 8 MB file chunks** — only lightweight JSON control events encrypted with the project's epoch-versioned 256-bit `repo_key` (`key_epoch`):
    * `REPO_INIT`: Initial branch tree structure, `owner_tg_id`, authorized maintainer IDs, and `key_epoch = 1`.
    * `COMMIT_PUSH`: Commit metadata, compressed Tree reference, and the collaborator's **personal Relay Channel `invite_hash` + per-delta ephemeral decryption key** pointing to delta blobs pushed by that collaborator to `forks/<sender_tg_id>/<branch>`.
    * `MR_OPEN` / `MR_COMMENT`: Merge Request creation (source ref, target branch, description) and review comments.
    * `MR_APPROVE` / `MR_MERGE` / `MR_REJECT` / `REF_UPDATE`: Owner approval/rejection and authoritative updates to protected branches (e.g., `main`), embedding the owner's relay reference for merged delta blobs.
    * `KEY_ROTATE`: Epoch transition notice when a collaborator is revoked (`key_epoch + 1`).
  * **Client-Side Authorization Check:** Every client verifies the Telegram **`msg.sender_id`** of each control event:
    * Messages whose `sender_id` equals the group/channel ID (anonymous admin spoofing) or an unapproved user are **unconditionally rejected**.
    * Collaborators may only advance `forks/<sender_tg_id>/*` refs and emit `MR_OPEN` / `MR_COMMENT`.
    * Only events signed by `msg.sender_id == owner_tg_id` (or an authorized maintainer) are accepted for `REF_UPDATE(main)`, `MR_APPROVE`, `MR_MERGE`, `MR_REJECT`, and `KEY_ROTATE`.
* **Real-Time Listener, Offline Catch-Up & Missing-Parent Tolerance:**
  * While online, Telethon `events.NewMessage(chats=hub_group_ids)` applies incoming events to `vcs_db` in real time and surfaces UI notifications (e.g., new MR submitted or MR merged).
  * On reconnect after being offline, TDrive scans messages newer than `collab_hubs.last_synced_msg_id` sequentially, bringing local project state and MR statuses up to date automatically (pinned checkpoint messages accelerate onboarding for newly joined collaborators).
  * **Deleted-Message DAG Gap Tolerance:** Because Telegram allows users to delete their own past messages, a collaborator deleting an earlier `COMMIT_PUSH` could leave a missing `parent_commit_id` during catch-up replay. Clients handle missing parents gracefully by marking the affected `forks/<uid>/<branch>` or MR as `incomplete_history` (without halting sync of `main` or other healthy branches) and relying on pinned checkpoint snapshots for baseline recovery.
* **Member Revocation & `repo_key` Epoch Rotation:**
  * Removing a collaborator revokes the active supergroup invite link and increments `key_epoch`, generating a fresh `repo_key`.
  * The owner publishes a pinned checkpoint encrypted under the new epoch key and distributes the new `repo_key` out-of-band / via 1-to-1 encrypted key-wrap messages exclusively to remaining authorized members, preventing evicted users from decrypting future control events.
* **Data Plane (Per-Collaborator Personal Relay Channels + Private Storage Groups):**
  * Because `TDrive_Share` is a private broadcast channel writable only by its creator, **each collaborator uploads their own delta blobs to their personal Relay Channel** (using existing `ShareService` relay deduplication) and attaches their relay channel `invite_hash` + ephemeral delta key to the `COMMIT_PUSH` event in the Collab Hub.
  * When the owner reviews/merges an MR—or when collaborators pull updates to `main`—clients fetch delta blobs on demand from the sender's relay reference and immediately re-encrypt/mirror them into **their own private Telegram storage groups** (retaining full Worker Bot Pool acceleration).
  * Even if the Collab Hub group is later disbanded or a member leaves, all synced files and history remain 100% intact in each member's private drive.

```mermaid
sequenceDiagram
    participant C as "Collaborator TDrive"
    participant CRelay as "Collaborator Personal Relay (Data Plane)"
    participant Hub as "Collab Hub Supergroup (Control Plane)"
    participant ORelay as "Owner Personal Relay (Data Plane)"
    participant O as "Owner TDrive"

    C->>CRelay: Upload delta chunks to own Relay Channel (AES-256-GCM)
    C->>Hub: Post COMMIT_PUSH & MR_OPEN (Tree ref + CRelay invite_hash + delta key)
    Hub-->>O: Real-time listener / cursor catch-up on reconnect
    O->>CRelay: Fetch delta chunks on demand for 3-Way Merge preview
    O->>O: Approve merge & mirror new chunks to owner private storage
    O->>ORelay: Publish merged delta chunks to owner Relay Channel
    O->>Hub: Post MR_MERGE & REF_UPDATE(main) (verified non-anonymous sender_id)
    Hub-->>C: Collaborator syncs automatically & pulls merged blobs from ORelay
```

### 6.2 Mode B: One-Shot Fork & Patch Links (`tdrive://fork/...` & `tdrive://patch/...`)

For lightweight sharing without creating a persistent collaboration group, extending [ShareService](../core_app/application/share/share_service.py) and [share_crypto.py](../core_app/core/share_crypto.py):

* **Three Fork Export Scopes:**
  1. **Single-Branch Full History:** Exports the selected branch's commit chain (default `main`) and referenced blobs.
  2. **Full Repository (All Branches & Tags):** Exports the entire DAG, all branches, and tags.
  3. **Shallow Fork (Snapshot Only):** Packages only the target commit's latest file tree and provenance metadata for fastest export.
* **Delta Patch Return (`tdrive://patch/...`):**
  * After committing changes locally, a downstream user can export only commits, trees, and delta blobs created after the common ancestor as an encrypted `tdrive://patch/...` link.
  * The upstream owner opens the link via URL protocol capture or the Projects page to run a 3-Way Merge directly.

---

## 7. CLI & Local IPC Interface

### 7.1 Thin CLI over Single-Instance IPC, Headless Auth & `MERGE()` Packaging

Because the Telethon `StringSession` and in-memory SQLite databases (`main_db` / `vcs_db`) must be owned exclusively by a single process to avoid cloud snapshot races, the CLI uses a **Thin CLI → Local IPC → TDrive Daemon** architecture:

1. **IPC Transport:** Extends `SingleInstanceBridge` (`QLocalServer` / Named Pipe) in [link_handler.py](../core_app/presentation/native_ui/link_handler.py) with an authenticated local JSON-RPC protocol supporting request/response and streamed progress events.
2. **Background Daemon Auto-Launch & `AUTH_REQUIRED` Guard:**
   * Running `tdrive <command>` probes `SingleInstanceBridge`.
   * If TDrive is not running, the CLI spawns it with `--background-daemon` (minimized to the system tray without stealing focus) and waits for IPC readiness.
   * **No Headless Hang on Expired Session:** If the daemon cannot auto-login (missing credentials or expired Telegram session requiring QR/phone OTP), IPC immediately returns an explicit **`AUTH_REQUIRED`** status code. The CLI exits non-zero right away with a clear prompt (or structured `--json` error) instead of blocking indefinitely — unless `--interactive` is passed, in which case the daemon raises the login window and waits.
3. **Packaging (`MERGE()` / Zero-Qt Shim) & `PATH` Integration:**
   * To avoid duplicating PySide6 and QtWebEngine binaries (which would inflate the installer by hundreds of MB), [TDrive.spec](../TDrive.spec) either uses PyInstaller's **`MERGE()`** mechanism so `TDrive.exe` (GUI) and `tdrive.exe` (console) share a single `_internal/` dependency tree, **or** compiles `tdrive.exe` as a lightweight zero-Qt pure-Python IPC shim executable bundled into the same Onedir directory.
   * [installer/TDrive.iss](../installer/TDrive.iss) provides a default-checked task adding the install directory to `HKCU\Environment\Path`.
   * Every command supports **`--json`** (structured output for scripts/CI) and **`--cwd`** (auto-discovering the nearest parent `.tdrive/` directory by default).

### 7.2 Planned CLI Subcommands

| Category | Example Commands | Description |
| :--- | :--- | :--- |
| **Repo Setup & Mounting** | `tdrive repo init [path] [--name N] [--cloud-path P]`<br>`tdrive repo list` / `tdrive repo mount <cloud_path>` | Initialize `.tdrive/` workspace, list projects, mount/import to a cloud folder path |
| **Status & History** | `tdrive status`<br>`tdrive diff [<refA> <refB>]`<br>`tdrive log [-n 20] [--branch B]` | Inspect uncommitted workspace changes, file/text diffs, and commit history |
| **Commit & Restore** | `tdrive commit [-m "msg"] [--files ...]`<br>`tdrive restore <file_or_commit>` | Commit staged/selected workspace changes; restore files or full snapshots |
| **Branches & Merge** | `tdrive branch [name]`<br>`tdrive checkout <branch_or_tag>`<br>`tdrive merge <source_branch>` | List/create branches, delta-sync checkout, perform 3-way merge (`--ours`/`--theirs` or report conflicts) |
| **Auto-Backup & Sync** | `tdrive backup now` / `tdrive backup watch --interval 15m`<br>`tdrive backup squash --to main`<br>`tdrive sync add <local> <cloud> --mode backup`<br>`tdrive sync run [<id>]` | Trigger or watch project auto-backups, squash autosave branches, configure and run 3-mode folder sync |
| **Collab & Fork** | `tdrive collab init` / `tdrive collab join <invite>`<br>`tdrive collab push` / `tdrive collab pull`<br>`tdrive collab mr list` / `tdrive collab mr approve <id>`<br>`tdrive collab revoke <user_id>`<br>`tdrive fork export [--scope single\|all\|shallow]`<br>`tdrive fork import <tdrive://...>` | Manage Collab Hub groups, push/pull updates, review/approve MRs, rotate epoch keys on revocation, and export/import one-shot forks & patches |
| **Maintenance & GC** | `tdrive gc --dry-run` / `tdrive gc --execute` | Preview and execute cross-DB orphan chunk garbage collection |

---

## 8. Reference Protection & Manual Garbage Collection (GC)

To guarantee that Telegram chunks are never prematurely deleted when file versions and project histories share the same deduplicated `files` pool:

1. **Append-Only Default:**
   * New commits, auto-backup pruning of visual history, and file overwrites beyond `file_version_limit` **never trigger immediate `delete_messages` calls**.
   * Deleting a project offers two safe choices: **"Unlink Version Control Only (keep cloud & local files)"** or **"Delete Project & Cloud History (never deletes local disk files)"**.
2. **Content-Addressed Cross-DB Deletion Guard ([TrashRepository](../core_app/infrastructure/database/main_db/repositories/trash_repository.py)):**
   * `TrashRepository.remove_file()` and `remove_folder()` resolve each candidate `files.hash` and verify **zero references across all three locations** before deleting the `files` record or its Telegram chunks:
     1. `main_db.file_folder_map` (`JOIN files` on `file_id` / `hash`)
     2. `main_db.file_versions.file_hash`
     3. `vcs_db.blob_refs.file_hash` (all surviving commits across active projects)
3. **One-Click Manual GC (with Tree SSOT Verification):**
   * Triggered explicitly from Settings, the Projects view, or `tdrive gc`:
     * **Dry-Run Preview:** Reports reclaimable file count, message count, and estimated storage savings.
     * **Mark & Verify Phase:** Locks `main_db` and `vcs_db`, scans active `file_folder_map` entries + non-expired Trash + active `file_versions.file_hash`, and traverses all commits reachable from retained `vcs_db` branches and tags (optionally pruning expired autosave snapshots first if requested). Reconciles `vcs_db.blob_refs` directly against authoritative compressed **Tree Objects** so any missing index row never causes false-orphan deletion, producing the authoritative live `file_hash` set.
     * **Sweep Phase:** Batch-deletes only `files` records whose `hash` is absent from the live `file_hash` set, along with unreferenced orphan `tree_msg_id` objects and their Telegram chunk messages, with progress tracking and crash-safe resumption.

---

## 9. Phased Implementation Roadmap

Each phase is scoped to be independently deliverable and testable without regressing existing TDrive functionality:

| Phase | Scope & Deliverables | Key Dependencies & Acceptance Criteria |
| :--- | :--- | :--- |
| **Phase 1: File Version History × Cross-DB Guard × Folder Sync** | • `main_db.file_versions` (`file_hash`-keyed) + retention setting (default 10) + overwrite archiving & restore UI<br>• Content-addressed cross-DB reference guard in `TrashRepository`<br>• User-partitioned `local_sync_<tg_user_id>.db` + `AuthService.perform_logout()` preservation refactor + `.tdrive/` (`index.sqlite`, `.tdriveignore` with large-engine presets)<br>• 3-mode `FolderSyncEngine` + strict mutual exclusion with Project folders + `ERROR_NOTIFY_ENUM_DIR` reconciliation | • Overwrites and conflicts archive `file_hash` without orphan chunk loss or ID drift<br>• Logout/re-login preserves all local sync bindings and baselines<br>• All three sync modes pass resume, overflow, and conflict tests with zero regressions |
| **Phase 2: VCS Core Engine, Pull-Before-Push & Projects Page** | • `VcsDatabaseConnection` (`vcs_db` + WAL + `#tdrive_vcs_db_snapshot`) + `VcsMetadataManager` Pull-Before-Push optimistic merge + compressed encrypted Tree storage (SSOT)<br>• Dedicated Projects UI, 3 creation sources, `(repo_id, canonical_local_path)` copy guard, and startup Split-Brain projection reconciliation<br>• Cloud-folder auto-commits + local workspace staging/commits + `branch` / `checkout` + per-project auto-backup & Squash | • Concurrent multi-device `autosave` pushes merge cleanly without overwriting remote commits<br>• Split-brain startup test repairs diverged `main_db` projection from Tree SSOT<br>• Cross-device login restores full `vcs_db` and Tree history |
| **Phase 3: 3-Way Merge, Text Diff & Manual GC** | • LCA discovery & file-level 3-Way Merge engine<br>• Conflict resolution UI (Keep Ours / Take Theirs / Keep Both) + side-by-side plain-text Diff & line-level merge editor<br>• Manual GC with Dry-Run summary, Tree SSOT verification of `blob_refs`, and optional autosave pruning | • Non-overlapping edits merge automatically; conflicts resolve cleanly<br>• GC strictly preserves all chunks matching live `file_hash` across `file_folder_map`, `file_versions`, and reachable Trees |
| **Phase 4: CLI & Local IPC Daemon Control** | • Authenticated JSON-RPC IPC on `SingleInstanceBridge` + `--background-daemon` tray auto-launch + `AUTH_REQUIRED` / `--interactive` handling<br>• `tdrive` CLI subcommands & `--json` output<br>• `TDrive.spec` `MERGE()` (or zero-Qt IPC shim) + `installer/TDrive.iss` `PATH` registration | • Running CLI when GUI is closed auto-starts tray daemon or fails fast with `AUTH_REQUIRED` if logged out<br>• No duplicated PySide6/QtWebEngine payloads in installer output |
| **Phase 5: Decentralized Collab Hub & One-Shot Fork** | • **Mode A:** Non-anonymous Collab Hub Control-Plane protocol, per-collaborator personal Relay Channels, Telethon listener + cursor catch-up, `incomplete_history` DAG-gap tolerance, `repo_key` `key_epoch` rotation, MR review, and Data-Plane storage mirroring<br>• **Mode B:** Extend `ShareService` with `tdrive://fork/...` (3 scopes) and `tdrive://patch/...` delta merge | • Owners approve collaborator MRs in real time; offline collaborators catch up automatically and tolerate deleted-message gaps<br>• Member revocation rotates `key_epoch`; disbanding hub leaves all synced files and history intact in each member's private drive |
