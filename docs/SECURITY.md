# Security & Cryptography

TDrive is designed around a **zero-server, client-side encryption** architecture: all cryptographic operations occur locally on the user's machine, and Telegram acts solely as an untrusted encrypted blob transport and storage medium.

---

## Threat Model & Boundaries

* **No TDrive Backend Servers:** TDrive operates no central servers, analytics endpoints, or key-escrow services. Network traffic flows directly between the client and official Telegram MTProto servers (plus user-triggered GitHub Releases checks for updates and optional runtime engines).
* **Untrusted Cloud Storage:** Telegram sees encrypted file chunks, encrypted folder maps, and encrypted SQLite database snapshots. Plaintext file contents and filenames inside TDrive's metadata are encrypted prior to upload.
* **Local Machine Boundary:** Local Telegram sessions and cached credentials are bound to the host OS credential vault and hardware identity so copied config directories cannot be decrypted on another machine.

---

## Key Derivation & Encryption Primitives

All core cryptographic routines reside in `core_app/core/crypto_handler.py` using **`cryptography`** (`AES-256-GCM`, `PBKDF2HMAC` with `SHA-256`):

| Scope | Key Derivation | Cipher & Framing | Purpose |
| :--- | :--- | :--- | :--- |
| **Local Session & Credentials** (`_get_encryption_key`) | Primary (`v2.2+`): `PBKDF2-HMAC-SHA256`, **600,000 iterations** (OWASP 2023+). 32-byte key (LRU-cached). Salt = `SHA-256("tdrive-salt-{api_id}")`. Input = OS `keyring` 256-bit random `crypto_pepper` + `machineid.id()` (with keyring-persisted `crypto_fallback_hwid`). Legacy `v2.0.0` (`500,000`-iteration) fallback and `v3+` key migrations are delegated externally to `core_app/migrations/`. | `AES-256-GCM` (`12B` random IV + ciphertext + `16B` tag), Base64-encoded | Protects local Telegram `StringSession` and API credentials against offline theft or cross-machine copying (`v2.0.0` payloads are seamlessly rewrapped on read via `core_app/migrations/`). |
| **Cross-Device Cloud Metadata** (`generate_key_from_api_id`) | Primary (`v2.2+`): `PBKDF2-HMAC-SHA256`, **600,000 iterations**, domain-separated per-account salt `SHA-256("tdrive-cloud-db-v2:{api_id}")`. Legacy `v2.0.0` (`100,000`-iteration fixed-salt) fallback and `v3+` key transitions are routed via `core_app/migrations/` (`cloud_db` scope). | `AES-256-GCM` (`12B` random IV + ciphertext + `16B` tag) | Default **convenience mode**: encrypts `main_db` snapshots, `share_db` snapshots, and folder map files across devices (`v2.0.0` snapshots remain readable via `core_app/migrations/` and are replaced on next sync). Because the key is derived from `api_id`, anyone who obtains `api_id` or Telegram itself could decrypt cloud database snapshots. |
| **Cross-Device Cloud Databases — Custom Password** (`generate_cloud_db_key`) | Optional opt-in mode: `PBKDF2-HMAC-SHA256`, **600,000 iterations**, salt `SHA-256("tdrive-cloud-db-custom-v1:{api_id}")`, input `"{api_id}:{custom_password}"` (32-byte key, LRU-cached; empty/`None` delegates to `generate_key_from_api_id`). The custom password is stored only in memory and inside the machine-bound AES-GCM `secure_data_blob` of local `info.json`; it never appears in `settings.json`, logs, or Telegram captions. Does not affect `map.bin` / `TDM:` folder maps or file chunks. | `AES-256-GCM` (`12B` random IV + ciphertext + `16B` tag) | Protects `main_db`, `share_db`, and `forward_db` snapshots with a **zero-knowledge** layer so `api_id` leakage or Telegram servers cannot decrypt cloud metadata. A forgotten custom password is unrecoverable by design—TDrive cannot reset or recover cloud data without it. |
| **Local Snapshot Cache (`db_cache/`)** (`snapshot_cache.py`) | Domain-separated sub-key `HMAC-SHA256(get_local_encryption_key(api_id), "tdrive-db-cache-v1:{db_scope}")` derived from the machine-bound local key (pepper + HWID + `api_id`). Zero extra PBKDF2 overhead. | `AES-256-GCM` (`12B` random IV + ciphertext + `16B` tag) wrapping a `TDDB` v1 envelope | Accelerates cold starts for `main_db`, `share_db`, and `forward_db` locally without cross-DB or cross-machine reuse; cleared on logout. |
| **File Chunks & Encrypted Disk Cache** (`generate_key`) | Primary (`v2.2+`): `HMAC-SHA256(key=salt, msg=b"tdrive-file-key-v2:" + password)` over the 64-hex SHA-256 file hash (`file_hash[:32]`, `file_hash[-32:]`). Legacy `v2.0.0` (`SHA-256(password + salt)`) fallback and `v3+` key transitions are routed via `core_app/migrations/` (`file_chunk` scope). | `AES-256-GCM` (`12B` random IV + ciphertext + `16B` tag) | Encrypts each 8 MB file chunk uploaded to Telegram and cached entries in `PreviewCacheManager` (`local_previews.db`). |

> **Cache Metadata Privacy:** `PreviewCacheManager` hashes lookup keys with a one-way digest `SHA-256("tdrive-cache-v2:" + source_hash)` so raw content hashes are never persisted in plaintext inside `local_previews.db`.

> **Custom Cloud Database Password vs. Default Convenience Mode:** In the default mode, cloud database snapshots use the `api_id`-derived key (`generate_key_from_api_id`), which allows seamless multi-device startup without extra input but means anyone who learns `api_id` (or Telegram itself) can decrypt the metadata snapshots. Enabling a custom password in **Settings → System → Cloud Database Encryption** derives a separate key with `generate_cloud_db_key` and marks snapshots with the `FLAG_CUSTOM_PASSWORD` envelope flag plus a `p=1` caption marker. TDrive never logs, persists in settings, or uploads the password itself; only the encrypted local `info.json` blob stores it for this machine. New devices or post-logout sessions must enter the password in the main-window unlock modal. Passwords are validated to be at least 6 non-whitespace characters and require current-password verification before changing or disabling encryption. Migration compatibility is confined to `core_app/migrations/` and never bypasses the custom-password path.

---

## Encrypted TDrive-to-TDrive Sharing (`share_crypto.py`)

`ShareService` (`core_app/application/share/share_service.py`), `share_packager.py`, and `core_app/core/share_crypto.py` implement end-to-end encrypted sharing backed by Telegram relay channels:

1. **Package Encryption:**
   * `generate_package_key()` creates a random **16-byte (128-bit)** package seed (`pkg_key`), expanded via `SHA-256(b"TDrive-Share-PkgKey-v1:" + pkg_key)` into a 256-bit inner key.
   * Share metadata JSON is `zlib`-compressed (`level=6`) and encrypted with `AES-256-GCM` before uploading to the relay channel.
   * Relay deduplication records in `share_db` prevent redundant re-uploads when sharing unchanged content.
2. **Compact Binary `tdrive://s/` Link Format (`encode_share_link` / `decode_share_link`):**
   ```text
   Envelope: [ 4B Nonce ] + [ AES-256-CTR Ciphertext ] + [ 4B HMAC-SHA256 Tag ]
                                  └─ Plaintext:
                                     [ 1B Header (flags | invite_len) ]
                                     [ 1..63B Packed Telegram Invite Hash ]
                                     [ LEB128 Varint pkg_msg_id ]
                                     [ 16B Raw pkg_key ]
   ```
   * Uses `AES-256-CTR` with IV derived from `SHA-256(b"TDrive-Link-CTR:" + nonce4)[:16]` and a **4-byte HMAC-SHA256** integrity tag verified with `hmac.compare_digest()`.
   * Encoded as unpadded URL-safe Base64 prefixed with `tdrive://s/`.
3. **Read-Only Isolation:** Imported share bundles are placed under the special `__TDRIVE_SHARED_ROOT__` (`folder_type = "shared_root"`) hierarchy, blocking in-place uploads, renames, or re-sharing until items are explicitly moved to a normal folder.

### System Link Capture (`link_handler.py`)
`core_app/presentation/native_ui/link_handler.py` manages:
* **Windows HKCU Protocol Registration:** Registers `HKCU\Software\Classes\tdrive` so clicking `tdrive://s/...` links launches TDrive or forwards the link to a running instance.
* **`SingleInstanceBridge`:** Uses `QLocalServer` / `QLocalSocket` to forward incoming share URLs to the active TDrive window instead of spawning duplicate processes.
* **`ClipboardLinkMonitor`:** Optional user-configurable clipboard watcher that detects copied `tdrive://s/` strings (ignoring links copied by TDrive itself via `clipboard_copied_by_app`).

---

## Runtime & Supply-Chain Hardening

### 1. Optional Vendor Engines (`VendorComponentManager`)
Heavy external engines (**VLC** and **LibreOffice**) are excluded from the core installer payload (`TDrive.spec`) and downloaded either during Inno Setup installation or on demand via `VendorComponentManager` (`core_app/application/system/vendor_manager.py`):
* **Resumable HTTP Range Downloads (`resumable_download.py`):** Stages `.zip.part` and `.zip.meta.json` under `.downloads/`.
* **SHA-256 Verification:** Prioritizes build-pinned digests in `core_app/core/app_info.py` (`VENDOR_COMPONENTS`), falling back to GitHub Releases' native `asset.digest` (`sha256:...`) from the `runtime-assets` release API when unpinned. Corrupt archives are immediately discarded (`ErrorCode.COMPONENT_VERIFY_FAILED`).
* **Zip-Slip & Atomic Extraction (`extract_zip_safely` in `core_app/core/utils.py`):** Rejects absolute paths, drive prefixes, and `..` traversal; verifies expected marker files (`libvlc.dll`, `libvlccore.dll`, `App/libreoffice/program/soffice.exe`); and performs an atomic staging directory swap with automatic backup rollback on failure.

### 2. User-Controlled Application Updates (`UpdateManager`)
`UpdateManager` (`core_app/application/system/update_manager.py`) checks GitHub Releases strictly for version notification (never auto-downloading or auto-installing without explicit user consent):
* Filters out drafts, prereleases, and the `runtime-assets` tag, matching strict semantic versions (`vX.Y.Z`).
* Verifies downloaded setup `.exe` installers using GitHub's native **`asset.digest`** (`sha256:...`) (`ErrorCode.UPDATE_VERIFY_FAILED`).
* Restricts `launch_installer()` strictly to `.exe` files residing inside `updates_dir` (`Path.resolve()` containment check).

### 3. Local HTTP Proxy & Web UI Protections
* **Loopback Token Auth:** `VideoStreamer` binds exclusively to `127.0.0.1` and requires a per-process cryptographic `token` (`secrets.token_urlsafe(16)`) on every request.
* **XSS Escaping:** Dynamic folder names, filenames, share titles, and diagnostics in the Web UI are escaped via `UIManager.escapeHtml` (`web/js/core/ui_manager.js`).
