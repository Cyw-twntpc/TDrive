# Implementation Plan: Custom Cloud DB Encryption Password

## 1. Scope (Goals & Non-Goals)

- **Goal**: Add an optional user-defined custom encryption password (default: empty/disabled) protecting all three cloud SQLite databases (`main_db`, `share_db`, `forward_db`) across TDDB v1 Base and Delta snapshots; expose enable/change/disable controls in the Settings `system` tab (with current-password verification, immediate full-Base re-encryption, and immediate purge of old-key cold backups/deltas); support unlocking password-protected cloud DBs via a blocking modal right after entering the main window on a new machine or after logout; and add a dedicated security-risk step in `OnboardingTour` explaining `api_id` leakage and Telegram server decryption risk with a one-click jump to Settings.
- **Non-Goals**:
  - Do **not** change encryption keys or re-upload existing `map.bin` / `TDM:` folder map files or 8 MB file chunks (maps contain only internal `file_id`, chunk IDs, and streaming metadata—no filenames, paths, or `file_hash`).
  - Do **not** store the custom password in plaintext inside `settings.json` or any log file.
  - Do **not** modify `login.html` or `web/js/login.js` (unlock happens inside `index.html` after entering the main window).
  - Do **not** add new third-party dependencies or change `TDrive.spec` bundling rules.

---

## 2. Impact Scope & Modification List (File-by-File Plan)

### 1. `core_app/core/errors.py` (`Modify`)
- **Dependencies**: None.
- **Target Location**: `ErrorCode` class (approx. lines 16–71).
- **Modification Details**:
  - Add standardized error codes under `# Auth & Initialization`:
    - `DB_PASSWORD_REQUIRED = "DB_PASSWORD_REQUIRED"`
    - `DB_PASSWORD_INVALID = "DB_PASSWORD_INVALID"`
    - `DB_PASSWORD_MISMATCH = "DB_PASSWORD_MISMATCH"`
    - `DB_PASSWORD_TOO_SHORT = "DB_PASSWORD_TOO_SHORT"`
- **Do Not Change**: Existing `ErrorCode` constants or exception classes.
- **Edge Cases**: None.

### 2. `core_app/core/crypto_handler.py` (`Modify`)
- **Dependencies**: Step 1.
- **Target Location**: `generate_key_from_api_id(api_id: str) -> bytes` (approx. lines 139–149), `clear_key_caches() -> None` (approx. lines 45–54).
- **Modification Details**:
  - Add cached helper `generate_cloud_db_key(api_id: str, custom_password: Optional[str] = None) -> bytes` (decorated with `@functools.lru_cache(maxsize=32)`):
    - When `not custom_password`: delegate directly to `generate_key_from_api_id(str(api_id))` (preserves 100% backward compatibility when disabled).
    - When `custom_password` is a non-empty string: derive a 32-byte key via `PBKDF2HMAC(algorithm=SHA256, length=32, salt=SHA-256(f"tdrive-cloud-db-custom-v1:{api_id}".encode("utf-8")), iterations=PBKDF2_ITERATIONS)` using `f"{api_id}:{custom_password}".encode("utf-8")` as the KDF input.
  - Update `clear_key_caches()` to also call `generate_cloud_db_key.cache_clear()`.
- **Do Not Change**: Existing `generate_key_from_api_id(api_id: str) -> bytes` signature and derivation (still used by `MetadataManager` map files and when custom password is empty).
- **Edge Cases**:
  - Treat `None` and `""` identically as disabled (do not strip leading/trailing spaces from non-empty user passwords; reject whitespace-only passwords at service validation layer).
  - Never log `custom_password` or derived key bytes.

### 3. `core_app/core/shared_state.py` (`Modify`)
- **Dependencies**: None.
- **Target Location**: `SharedState.__init__(self, loop: Optional[asyncio.AbstractEventLoop] = None)` (approx. lines 17–73).
- **Modification Details**:
  - Add runtime fields:
    - `self.db_encryption_password: Optional[str] = None` (in-memory active custom password; `None` when disabled/not yet unlocked).
    - `self.db_locked: bool = False` (set `True` when `initialize_drive()` detects a password-protected remote snapshot that cannot be decrypted with the default/saved key).
    - `self.db_unlock_pending_groups: list[tuple[int, int, str]] = []` (cached discovered storage groups so post-unlock initialization can call `_sync_storage_groups_table()` without re-scanning dialogs).
- **Do Not Change**: Existing `SharedState` properties and `create_background_task()`.
- **Edge Cases**: Must be cleared in `AuthService.perform_logout()`.

### 4. `core_app/infrastructure/telegram/snapshot_codec.py` (`Modify`)
- **Dependencies**: None.
- **Target Location**:
  - `FLAG_CUSTOM_PASSWORD = 0x0001` (`NEW` constant alongside `HEADER_SIZE`, approx. lines 11–26).
  - `ParsedCaption` dataclass (approx. lines 45–53): add `password_protected: bool = False`.
  - `_CAPTION_KV_RE` (approx. line 27): support optional trailing `(?:\s+p=([01]))?`.
  - `encode_base_envelope(...)` (approx. lines 93–122) and `pack_delta_envelope(...)` (approx. lines 125–165): add optional keyword `flags: int = 0` (validate `flags in (0, FLAG_CUSTOM_PASSWORD)`).
  - `encode_delta_envelope(...)` (approx. lines 168–190): forward `flags: int = 0`.
  - `parse_envelope_header(envelope: bytes)` (approx. lines 193–240): allow `flags in (0, FLAG_CUSTOM_PASSWORD)` instead of `flags != 0`.
  - `format_snapshot_caption(tag: str, *, kind: int, epoch_id: int, seq: int, password_protected: bool = False) -> str` (approx. lines 327–333): append `" p=1"` when `password_protected=True` (omit `p=` when `False` so default captions remain byte-identical to existing format).
  - `parse_snapshot_caption(...)` (approx. lines 336–378): populate `password_protected=(match.group(5) == "1")`.
- **Do Not Change**: 96-byte `_HEADER_STRUCT` binary layout, magic `b"TDDB"`, version `1`, SHA-256 verification, and legacy caption parsing.
- **Edge Cases**:
  - Unknown flag bits (`flags & ~FLAG_CUSTOM_PASSWORD != 0`) must still raise `ValueError`.
  - Existing captions without `p=...` parse cleanly with `password_protected=False`.

### 5. `core_app/infrastructure/telegram/snapshot_chain.py` (`Modify`)
- **Dependencies**: Step 4.
- **Target Location**: `RestoreCandidate` dataclass (approx. lines 25–39), `build_restore_plan(...)` (approx. lines 73–153).
- **Modification Details**:
  - Add `password_protected: bool = False` to `RestoreCandidate`.
  - In `build_restore_plan()`, set `password_protected = bool(base_parsed.password_protected or any(d_parsed.password_protected for ...))` for each TDDB candidate.
- **Do Not Change**: `detect_remote_conflict()`, `should_publish_base()`, `plan_compaction_gc()`, gap detection (`has_gap`).
- **Edge Cases**: Legacy candidates always have `password_protected=False`.

### 6. `core_app/infrastructure/telegram/snapshot_restore.py` (`Modify`)
- **Dependencies**: Steps 2, 3, 4, 5.
- **Target Location**:
  - `RestoreOutcome` dataclass (approx. lines 30–44): add `password_required: bool = False`.
  - `SnapshotRestoreHelper.restore_from_candidate(...)` (approx. lines 305–399) and `reconstruct_tddb_candidate(...)` (approx. lines 155–246).
- **Modification Details**:
  - Resolve cloud DB key using `cr.generate_cloud_db_key(str(api_id), getattr(self.manager.shared_state, "db_encryption_password", None))`.
  - When `candidate.password_protected` is `True` and `not getattr(self.manager.shared_state, "db_encryption_password", None)`:
    - Immediately return `RestoreOutcome(succeeded=False, password_required=True, ...)` without downloading media or falling back to an older unencrypted cold backup.
  - When decryption of a `candidate.password_protected` Base/Delta fails with `ValueError` (AES-GCM `InvalidTag`):
    - Return `RestoreOutcome(succeeded=False, password_required=True, ...)` so `BaseCloudSnapshotManager.initialize_db()` signals a password-required/invalid-password state instead of silently downgrading to a stale cold backup or resetting to an empty DB.
  - Note: Only call `decrypt_with_migrations(..., "cloud_db", ...)` when `not custom_password`; when a custom password is active, decrypt strictly with `cr.decrypt(enc, custom_key)` so v2.0.0 `api_id`-only legacy providers cannot silently bypass password verification.
- **Do Not Change**: Fast-path 1/2 cache logic, `apply_binary_to_live_conn()`, `apply_snapshot_sql()`, `handle_startup_wal()`, `replay_pending_transactions()`.
- **Edge Cases**:
  - If local `db_cache/` exists from before a password change, `read_cached_snapshot()` still validates `(epoch_id, seq)` against the remote candidate and will miss cleanly once a new epoch is created.

### 7. `core_app/infrastructure/telegram/base_snapshot_manager.py` (`Modify`)
- **Dependencies**: Steps 2, 3, 4, 5, 6.
- **Target Location**:
  - `BaseCloudSnapshotManager.initialize_db(self, client, group_id=None, api_id=None) -> bool` (approx. lines 224–269)
  - `BaseCloudSnapshotManager._capture_and_encode_sync(self, group_id: int, api_id: int, force_base: bool)` (approx. lines 387–533)
  - `BaseCloudSnapshotManager._run_compaction_gc(self, client, group_id: int, new_msg_id: int, *, purge_all_previous: bool = False)` (approx. lines 535–573)
  - `BaseCloudSnapshotManager.sync_db_to_cloud(self, client, group_id: int, api_id: int, *, force_base: bool = False, purge_old_bases: bool = False) -> bool` (approx. lines 575–699)
  - `BaseCloudSnapshotManager._trigger_background_sync(self) -> bool | None` (approx. lines 155–190)
- **Modification Details**:
  - Track `self.last_init_password_required: bool = False` (reset at start of `initialize_db()` and in `reset_state()`).
  - In `initialize_db()`: if any newest candidate returns `outcome.password_required is True`, set `self.last_init_password_required = True` and immediately return `False` without calling `self.db._init_db()` or replaying WAL.
  - In `_trigger_background_sync()` and `sync_db_to_cloud()`: immediately return `None` / `False` when `getattr(self.shared_state, "db_locked", False)` is `True` (prevents background sync from ever overwriting a locked remote DB with an empty in-memory DB).
  - In `_capture_and_encode_sync()`:
    - Read `custom_pw = getattr(self.shared_state, "db_encryption_password", None)`.
    - Derive `key = cr.generate_cloud_db_key(str(api_id), custom_pw)`.
    - Set `env_flags = FLAG_CUSTOM_PASSWORD if custom_pw else 0` and pass `flags=env_flags` to `encode_base_envelope()` / `pack_delta_envelope()`, and `password_protected=bool(custom_pw)` to `format_snapshot_caption()`.
  - In `_run_compaction_gc(..., purge_all_previous: bool = False)` and `sync_db_to_cloud(..., purge_old_bases: bool = False)`:
    - When `purge_old_bases=True` (used exclusively during password enable/change/disable): after the new Base upload succeeds, delete **all** previous Base refs (`old_base_ref`, `prev_base_ref`), all `old_delta_refs`, and force a clutter sweep of `SNAPSHOT_TAG`/`DELTA_TAG` with `mid < new_msg_id` keeping **only** `new_base_ref`, and set `self._prev_base_msg_ref = None`.
- **Do Not Change**: Normal 2-Base cold-backup retention when `purge_old_bases=False`, O(1) no-op skip, Pre-Push Guard, conflict WAL quarantine.
- **Edge Cases**:
  - If `sync_db_to_cloud(..., force_base=True, purge_old_bases=True)` fails during upload, old messages MUST NOT be deleted and caller must roll back `shared_state.db_encryption_password` to its previous value.

### 8. `core_app/application/auth/auth_service.py` (`Modify`)
- **Dependencies**: Steps 3, 6, 7.
- **Target Location**:
  - `_get_saved_api_credentials(self) -> tuple[Optional[int], Optional[str]]` (approx. lines 82–98) — add helper `_get_saved_credentials_full(self) -> tuple[Optional[int], Optional[str], Optional[str]]` returning `(api_id, api_hash, db_password)`.
  - `_save_api_credentials(self)` (approx. lines 100–132) — persist `"db_encryption_password"` inside `secure_data` (encrypted in `info.json` `secure_data_blob` using machine-bound local key) when `self.shared_state.db_encryption_password` is set, or omit/delete the key when `None`. Add public helper `save_db_encryption_password(self, password: Optional[str]) -> bool` that updates `self.shared_state.db_encryption_password` and atomically rewrites `info.json` `secure_data_blob` without disconnecting Telegram.
  - `check_startup_login(self)` (approx. lines 136–198) — load saved `db_password` into `self.shared_state.db_encryption_password` before calling `initialize_drive()`.
  - `initialize_drive(self)` (approx. lines 540–580) — inspect `metadata_manager.last_init_password_required`, `share_metadata_manager.last_init_password_required`, and `forward_metadata_manager.last_init_password_required`:
    - If any is `True`: set `self.shared_state.db_locked = True`, store `self.shared_state.db_unlock_pending_groups = groups`, do NOT call `_sync_storage_groups_table(db, groups)`, and return `{"success": True, "db_locked": True}` so the app transitions into the main window where the unlock modal will appear.
    - Otherwise set `self.shared_state.db_locked = False` and proceed normally.
  - `unlock_cloud_db(self, password: str) -> Dict[str, Any]` (`NEW` async method):
    - Validate non-empty `password`; temporarily set `self.shared_state.db_encryption_password = password`.
    - Re-run `asyncio.gather(...)` across `metadata_manager`, `share_metadata_manager`, `forward_metadata_manager` `initialize_db(...)`.
    - If any reports `last_init_password_required` or returns `False`: restore `self.shared_state.db_encryption_password = None`, keep `self.shared_state.db_locked = True`, return `{"success": False, "error_code": ErrorCode.DB_PASSWORD_INVALID}`.
    - On success: call `_sync_storage_groups_table(db, self.shared_state.db_unlock_pending_groups)`, set `self.shared_state.db_locked = False`, clear `db_unlock_pending_groups`, persist `password` into `info.json` via `await asyncio.to_thread(self.save_db_encryption_password, password)`, and return `{"success": True}`.
  - `perform_logout(self)` (approx. lines 698–749) — clear `self.shared_state.db_encryption_password = None`, `self.shared_state.db_locked = False`, `self.shared_state.db_unlock_pending_groups = []`.
- **Do Not Change**: QR login, phone code login, Telegram 2FA flow, `_cleanup_local_user_data()` (already wipes `info.json` and `db_cache/`).
- **Edge Cases**:
  - Startup login with a saved password that was changed on another PC: `initialize_drive()` sees `last_init_password_required=True`, clears the stale in-memory password, sets `db_locked=True`, and opens the main window with the unlock modal instead of kicking the user back to Telegram login.

### 9. `core_app/presentation/web_bridge/service_mixins/system_ingest_mixin.py` (`Modify`)
- **Dependencies**: Steps 2, 7, 8.
- **Target Location**: `SystemIngestServiceMixin` (approx. lines 22–75).
- **Modification Details**:
  - Add `get_db_encryption_status(self) -> Dict[str, Any]`:
    - Returns `{"success": True, "enabled": bool(getattr(self._shared_state, "db_encryption_password", None)), "locked": bool(getattr(self._shared_state, "db_locked", False))}`.
  - Add `async def unlock_db_encryption(self, password: str) -> Dict[str, Any]`:
    - Calls `res = await self._auth_service.unlock_cloud_db(password)`.
    - If `res.get("success")`: invokes `await self.start_background_services()` so worker bots, health maintenance, trash cleanup, and compat repairs start cleanly after unlock.
    - Returns `res`.
  - Add `async def update_db_encryption_password(self, enabled: bool, new_password: str = "", current_password: str = "") -> Dict[str, Any]`:
    - Require logged-in, connected client and `not self._shared_state.db_locked`.
    - Verify `current_password` matches `self._shared_state.db_encryption_password` whenever encryption is currently enabled (`ErrorCode.DB_PASSWORD_INVALID` on mismatch).
    - When `enabled=True`: require `isinstance(new_password, str) and len(new_password) >= 6 and new_password.strip() != ""` (`ErrorCode.DB_PASSWORD_TOO_SHORT`).
    - Snapshot `prev_password = self._shared_state.db_encryption_password`; set `self._shared_state.db_encryption_password = new_password if enabled else None`.
    - Immediately re-encrypt and upload fresh Bases with `force_base=True, purge_old_bases=True` for `metadata_manager`, plus `share_metadata_manager` (if initialized/has data or `_base_msg_ref`) and `forward_metadata_manager` (if initialized/has data or `_base_msg_ref`).
    - If any upload fails: roll back `self._shared_state.db_encryption_password = prev_password` and return `{"success": False, "error_code": ErrorCode.INTERNAL_ERROR}`.
    - On all uploads succeeding: persist new password to `info.json` via `await asyncio.to_thread(self._auth_service.save_db_encryption_password, self._shared_state.db_encryption_password)`, clear & rewrite local `db_cache/` (already refreshed by `sync_db_to_cloud`), and return `{"success": True, "enabled": bool(enabled)}`.
- **Do Not Change**: `force_cloud_sync()`, `clear_preview_cache()`, component/update/ingest methods.
- **Edge Cases**:
  - Disconnected client during enable/change/disable: fail fast with `ErrorCode.CLIENT_NOT_CONNECTED` without mutating `db_encryption_password` or `info.json`.
  - Setting `enabled=False` when already disabled: no-op returning `{"success": True, "enabled": False}`.

### 10. `main.py` and `core_app/presentation/web_bridge/service_mixins/files_transfer_mixin.py` (`Modify`)
- **Dependencies**: Step 8.
- **Target Location**:
  - `main.py`: `AppController.start(self)` (approx. lines 286–319).
  - `core_app/presentation/web_bridge/service_mixins/files_transfer_mixin.py`: `FilesTransferServiceMixin.perform_post_login_initialization(self)` (approx. lines 30–55).
- **Modification Details**:
  - Guard `start_background_services()` in both locations with `if not getattr(self._shared_state, "db_locked", False):` (or `self.tdrive_service._shared_state.db_locked` in `main.py`), so background health repairs, trash cleanup, and bot sync never execute against an empty un-unlocked DB; `unlock_db_encryption()` will invoke `start_background_services()` immediately upon successful unlock.
- **Do Not Change**: Main window creation, tray initialization, login window transitions.
- **Edge Cases**: `db_locked=False` (default) preserves exact existing startup path.

### 11. `core_app/presentation/web_bridge/bridge_mixins/system_mixin.py` and `web/js/core/api_service.js` (`Modify`)
- **Dependencies**: Step 9.
- **Target Location**:
  - `system_mixin.py`: `SystemBridgeMixin` (approx. lines 170–190).
  - `web/js/core/api_service.js`: `ApiService` object (alongside `forceCloudSync`).
- **Modification Details**:
  - Add 3 non-blocking signal-based `@Slot` methods to `SystemBridgeMixin`:
    - `@Slot(str) def get_db_encryption_status_async(self, request_id: str)`
    - `@Slot(str, str) def unlock_db_encryption_async(self, password: str, request_id: str)`
    - `@Slot(bool, str, str, str) def update_db_encryption_password_async(self, enabled: bool, new_password: str, current_password: str, request_id: str)`
  - Add matching JS methods in `ApiService` using `_callBridgeSignal`:
    - `getDbEncryptionStatus()`
    - `unlockDbEncryption(password)`
    - `updateDbEncryptionPassword(enabled, newPassword, currentPassword)`
- **Do Not Change**: Existing bridge slots or `_callBridgeSignal` timeout/cancellation logic.
- **Edge Cases**: Never log `password`, `new_password`, or `current_password` in Python or JS.

### 12. `web/index.html`, `web/js/modules/settings/settings_handler.js`, `web/js/modules/onboarding/onboarding_tour.js`, and `web/js/main.js` (`Modify`)
- **Dependencies**: Step 11.
- **Target Location**:
  - `web/index.html`:
    1. Inside `data-settings-panel="system"` (after `#gpu-rendering-setting-row`, approx. line 1254): add a new settings group `"Cloud Database Encryption"` with status badge (`Enabled` / `Disabled`), enable/disable toggle (`#db-encryption-toggle`), action button (`#db-encryption-change-btn`), and concise risk/warning description (`data-i18n`).
    2. Add two modals in `web/index.html`:
       - `#db-encryption-config-modal`: set/change/disable custom password modal (current password input when already enabled, new password + confirm password inputs, irreversible-loss warning banner, submit/cancel).
       - `#db-unlock-modal`: non-dismissible blocking overlay modal shown on startup when `db_locked === true` (password input, error message slot, "Unlock" primary button, "Log Out" secondary button).
  - `web/js/modules/settings/settings_handler.js`:
    - Add `refreshDbEncryptionStatus()`, `openDbEncryptionModal(mode)`, `openToSecuritySetting()` (switches to `system` tab and pulses the encryption card), and wire `#db-encryption-toggle` / `#db-encryption-change-btn` / modal submit to `ApiService.updateDbEncryptionPassword(...)`.
    - Call `SettingsHandler.refreshDbEncryptionStatus()` inside `switchTab('system')` and `loadAndApply()`.
  - `web/js/modules/onboarding/onboarding_tour.js`:
    - Insert a new spotlight step in `OnboardingTour.STEPS` (between `share_trash` and `settings_help`, or as a dedicated centered/settings-targeted security step `id: 'security_encryption'`, `icon: 'fa-shield-alt'`) with `titleKey: 'onboarding.step_security_title'`, `descKey: 'onboarding.step_security_desc'` (clearly explaining that by default `api_id` is known to Telegram and an `api_id` leak or Telegram itself could decrypt cloud metadata unless a custom DB password is enabled), `tipKey: 'onboarding.step_security_tip'`, and show `#onboarding-open-settings-btn` on this step too (clicking it closes/persists the tour and calls `SettingsHandler.openToSecuritySetting()`).
  - `web/js/main.js`:
    - Inside `initialize()` (approx. line 385, right before `await refreshAll()`): call `const encStatus = await ApiService.getDbEncryptionStatus()`.
    - If `encStatus && encStatus.locked`: show `#db-unlock-modal` and pause `refreshAll()`, share-link consumption, and `OnboardingTour.maybeAutoStart()` until `ApiService.unlockDbEncryption(pw)` succeeds; once unlocked, hide modal and resume `refreshAll()` + `OnboardingTour.maybeAutoStart()`.
- **Do Not Change**: Existing settings tabs, `settings.json` keys, other onboarding steps (`welcome`, `upload`, `preview`, `music`, `transfer`, `share_trash`, `settings_help`).
- **Edge Cases**:
  - Confirm password mismatch in `#db-encryption-config-modal` must fail client-side before invoking the bridge.
  - Pressing `Escape` or clicking backdrop on `#db-unlock-modal` must NOT dismiss it while `db_locked === true`.
  - Clearing input fields (`value = ''`) immediately after submit/close so passwords do not linger in DOM inputs.

### 13. `web/locales/*.json` (All 11 Locale Files) (`Modify`)
- **Dependencies**: Step 12.
- **Target Location**: `web/locales/{en-US,zh-TW,zh-CN,ja-JP,ko-KR,de-DE,fr-FR,es-ES,pt-PT,ru-RU,hi-IN}.json`.
- **Modification Details**:
  - Add parity-aligned i18n keys under `dialog.*`, `onboarding.*`, and `errors.*` (`DB_PASSWORD_REQUIRED`, `DB_PASSWORD_INVALID`, `DB_PASSWORD_MISMATCH`, `DB_PASSWORD_TOO_SHORT`) across all 11 locale files so existing locale-parity contract tests pass.
  - Ensure `onboarding.step_security_title`, `onboarding.step_security_desc`, and `onboarding.step_security_tip` explicitly state the risk that `api_id` leakage or Telegram servers can decrypt default cloud DB snapshots, and recommend enabling a custom DB password in Settings -> System.
- **Do Not Change**: Existing locale keys or placeholder syntax.
- **Edge Cases**: All 11 files must contain the exact same key set (verified by `tests/unit/core/test_architecture_contracts.py` / locale parity tests).

### 14. Documentation & Tests (`Add` / `Modify`)
- **Dependencies**: Steps 1–13.
- **Target Locations**:
  - `docs/SECURITY.md` (`Modify`): document `generate_cloud_db_key` optional custom password KDF (`tdrive-cloud-db-custom-v1:{api_id}`) and zero-knowledge guarantee vs default convenience mode.
  - `docs/STORAGE_AND_TRANSFER.md` (`Modify`): document `FLAG_CUSTOM_PASSWORD` (`0x0001`), caption `p=1`, `purge_old_bases=True`, and post-login main-window unlock flow.
  - `tests/unit/infrastructure/telegram/test_custom_db_password.py` (`Add`): comprehensive unit tests covering KDF, `FLAG_CUSTOM_PASSWORD` + `p=1` caption roundtrip, locked startup detection (`db_locked=True`), wrong-password rejection without cold-backup downgrade, `unlock_cloud_db()` + persistence in `info.json`, `update_db_encryption_password()` enable/change/disable with `purge_old_bases=True` and upload-failure rollback, and logout cleanup.
  - `tests/unit/infrastructure/telegram/test_snapshot_codec.py` (`Modify`): update invalid-header test vector from `flags=1` (now valid `FLAG_CUSTOM_PASSWORD`) to `flags=2`.
  - `core_app/presentation/web_bridge/service_mixins/lifecycle_mixin.py` (`Modify`): short-circuit pre-logout cloud sync when `shared_state.db_locked` is `True` (in addition to `sync_db_to_cloud()` hard-guard) to avoid misleading sync logs.
  - `tests/frontend/test_onboarding_flow.py` (`Modify`): update expected `OnboardingTour.STEPS.length` (from 7 to 8) and assert the new `security_encryption` step renders and jumps to Settings -> System.

---

## 3. Cross-Module Contracts & Edge Cases

- **Affected Callers**:
  - `MetadataManager` (`metadata_manager.py`): inherits `BaseCloudSnapshotManager` for DB snapshots (uses custom password when set); its `save_map_file()` / `fetch_map_file()` / `_fetch_map_files_batch()` continue calling `generate_key_from_api_id(str(api_id))` unchanged.
  - `ShareMetadataManager` (`share_metadata_manager.py`) & `ForwardMetadataManager` (`forward_metadata_manager.py`): inherit `BaseCloudSnapshotManager` and automatically use `generate_cloud_db_key(str(api_id), shared_state.db_encryption_password)`.
  - `AuthService.check_startup_login()` & `initialize_drive()` (`auth_service.py`): load saved `db_encryption_password` from encrypted `info.json` and return `{"success": True, "db_locked": True}` when remote DB requires unlock.
  - `AppController.start()` (`main.py`) & `FilesTransferServiceMixin.perform_post_login_initialization()` (`files_transfer_mixin.py`): defer `start_background_services()` while `shared_state.db_locked` is `True`.
  - `TDriveService.logout()` (`lifecycle_mixin.py`): skips cloud sync if `db_locked` is `True`, wipes `db_cache/` and `info.json` via `AuthService.perform_logout()`.
- **Potential Regression Risks**:
  - **Locked-DB empty-overwrite risk**: If any background task or shutdown handler calls `sync_db_to_cloud()` while `shared_state.db_locked` is `True`, it could overwrite the encrypted cloud DB with an empty `:memory:` DB. Mitigated by hard-guarding both `sync_db_to_cloud()` and `_trigger_background_sync()` on `shared_state.db_locked`.
  - **Locale parity & bridge contract tests**: Adding bridge slots and i18n keys is validated by architecture contract tests (`tests/unit/core/` and `tests/frontend/`); all 11 locale files and `ApiService` wrappers must stay strictly aligned.
  - **Password change rollback**: If Telegram disconnects mid-re-encryption when enabling/changing password, `shared_state.db_encryption_password` must roll back to `prev_password` and `info.json` must remain untouched.

---

## 4. Verification & Acceptance Criteria

- **Test Commands**:
  1. `uv run --frozen pytest tests/unit/infrastructure/telegram/test_custom_db_password.py tests/unit/infrastructure/telegram/test_snapshot_codec.py tests/unit/infrastructure/telegram/test_snapshot_chain.py tests/unit/infrastructure/telegram/test_incremental_snapshot_manager.py tests/unit/infrastructure/telegram/test_snapshot_cache.py -v --tb=short` — Expected: exit code `0`, all tests pass.
  2. `uv run --frozen pytest tests/unit/application/auth/ tests/unit/core/ -v --tb=short` — Expected: exit code `0`, locale parity and bridge contract tests pass.
  3. `uv run --frozen ruff check core_app tests` — Expected: exit code `0`, `All checks passed!`.
  4. `uv run --frozen mypy core_app/core/crypto_handler.py core_app/core/shared_state.py core_app/core/errors.py core_app/infrastructure/telegram/snapshot_codec.py core_app/infrastructure/telegram/snapshot_chain.py core_app/infrastructure/telegram/snapshot_restore.py core_app/infrastructure/telegram/base_snapshot_manager.py core_app/application/auth/auth_service.py` — Expected: exit code `0`, `0` errors.
  5. `uv run --frozen pytest tests/ --ignore=tests/frontend -q --tb=short` — Expected: exit code `0`, `0` failures.
  6. `uv run --frozen pytest tests/frontend/test_onboarding_flow.py -p no:randomly -v --tb=short` — Expected: exit code `0`, all onboarding & security-step tests pass.
- **New/Modified Test Cases**:
  - `test_custom_db_password.py`: default empty password byte-identical to `generate_key_from_api_id`; custom password KDF isolation; `FLAG_CUSTOM_PASSWORD` + `p=1` caption encode/parse; startup `db_locked=True` detection without cold-backup downgrade; wrong password rejection (`DB_PASSWORD_INVALID`); successful `unlock_db_encryption()` persisting into `info.json` and starting background services; enable/change/disable with `purge_old_bases=True` deleting old-key cold backup and deltas; rollback on upload failure; logout wiping saved password.
  - `test_onboarding_flow.py`: verifies 8 steps including `security_encryption` risk explanation and jump-to-Settings action.
- **Definition of Done**:
  - All 6 verification commands pass with exit code `0`.
  - No plaintext password appears in `settings.json`, logs, or Telegram captions.
  - Executor reports every verification command **run** (with exact pass counts/exit codes) and any command **skipped** (with reason).

---

## 5. Executor Guardrails

- Strictly limit modifications to the files listed in Section 2.
- If the actual codebase deviates from the plan's assumptions (e.g., a specified symbol cannot be found, or a signature differs), **stop immediately and report the discrepancy**. Do not guess intent or expand scope.
- After completing edits, run `git diff --stat` (or `git status`) to confirm no unintended files were modified.
