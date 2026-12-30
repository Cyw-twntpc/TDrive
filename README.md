<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="web/title_dark.png">
  <source media="(prefers-color-scheme: light)" srcset="web/title.png">
  <img src="web/title.png" alt="TDrive" width="280">
</picture>

<h3>Your Private, Unlimited Desktop Cloud Drive — Powered by Telegram</h3>

<p>
  <a href="https://github.com/Cyw-twntpc/TDrive/releases/latest"><img src="https://img.shields.io/github/v/release/Cyw-twntpc/TDrive?label=version&color=2563eb&style=flat-square" alt="Version"></a>
  <a href="https://github.com/Cyw-twntpc/TDrive/releases"><img src="https://img.shields.io/badge/platform-Windows%2010%20%2F%2011%20(x64)-0ea5e9?style=flat-square&logo=windows" alt="Platform"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-10b981?style=flat-square" alt="License"></a>
  <a href="https://www.tdriveapp.workers.dev"><img src="https://img.shields.io/badge/website-tdriveapp.workers.dev-0284c7?style=flat-square&logo=cloudflare" alt="Website"></a>
</p>
<p>
  <a href="https://www.virustotal.com/gui/file/fe5580df75b639bd209793e0d6542feff374046b11194b2c23ab97c1fe6dae01"><img src="https://img.shields.io/badge/VirusTotal-0%2F69%20Clean-10b981?style=flat-square&logo=virustotal&logoColor=white" alt="VirusTotal"></a>
  <a href="https://scorecard.dev/viewer/?uri=github.com/Cyw-twntpc/TDrive"><img src="https://api.scorecard.dev/projects/github.com/Cyw-twntpc/TDrive/badge?style=flat-square" alt="OpenSSF Scorecard"></a>
  <a href="https://github.com/Cyw-twntpc/TDrive/actions/workflows/codeql.yml"><img src="https://github.com/Cyw-twntpc/TDrive/actions/workflows/codeql.yml/badge.svg" alt="CodeQL"></a>
  <a href="docs/README.md"><img src="https://img.shields.io/badge/docs-Architecture%20%26%20Specs-6366f1?style=flat-square" alt="Docs"></a>
</p>

<p>
  <a href="https://www.tdriveapp.workers.dev">Website</a> ·
  <a href="#why-tdrive">Features</a> ·
  <a href="#screenshots">Screenshots</a> ·
  <a href="#quick-start">Quick Start</a> ·
  <a href="#privacy--security">Privacy</a> ·
  <a href="#keyboard-shortcuts">Shortcuts</a> ·
  <a href="#faq">FAQ</a> ·
  <a href="docs/README.md">Technical Docs</a>
</p>

</div>

---

**TDrive** turns your own private Telegram groups into an **unlimited, end-to-end encrypted desktop cloud drive**. Upload files of any size, organize folders just like a native file explorer, stream HD videos and lossless music on demand, preview documents instantly, and share encrypted folders with friends — all without subscription fees or third-party servers.

## Screenshots

<table>
  <tr>
    <td width="72%" align="center" valign="top">
      <img src="docs/images/ui-main-light.png" alt="TDrive Desktop Workspace" width="100%"><br>
      <sub><b>Desktop Workspace</b> — Folder tree, instant search &amp; Light / Dark themes</sub>
    </td>
    <td width="28%" align="center" valign="top">
      <img src="docs/images/ui-login.png" alt="TDrive Login Window" width="100%"><br>
      <sub><b>Aurora Slate Sign-In</b> — QR &amp; Phone</sub>
    </td>
  </tr>
</table>

---

## Why TDrive?

| | Highlight | What It Means for You |
| :---: | :--- | :--- |
| ☁️ | **No Storage Caps** | Store photos, videos, archives, and backups across your private Telegram storage groups with no monthly quota. |
| 🔐 | **Private by Design** | Every file is encrypted locally on your computer with AES-256-GCM before it is uploaded. Only you hold the keys. |
| 🎬 | **Stream & Preview Instantly** | Watch HD videos, play lossless music, and read PDFs, Word, Excel, PowerPoint, or code files without downloading first. |
| 🖥️ | **Built for Desktop** | Drag-and-drop uploads from Windows Explorer, Light & Dark themes, 30-day Trash with Undo, and keyboard shortcuts. |

---

## Key Features

### 📂 Unlimited Storage & Effortless File Management
* **Store Any File Size:** Large files are automatically split into encrypted 8 MB parts during upload and reassembled seamlessly when you download them. Even empty (0-byte) files and deep folder structures are preserved faithfully.
* **Instant Deduplication:** Uploading a file that already exists in your drive links immediately without wasting time or bandwidth re-uploading it.
* **Resilient Transfer Queue:** Pause, resume, cancel, or drag-and-drop to reorder uploads and downloads. Adjust how many transfers run at once (`1–10` concurrent tasks) and add optional helper bots to accelerate large batches.
* **Drag-and-Drop & Fast Search:** Drop files or entire folders straight from Windows Explorer into TDrive, navigate with browser-style Back/Forward history (`Alt+←` / `Alt+→`), and search across the current folder or your entire drive (`Ctrl+F`).

### 🎬 Instant Media Streaming & Built-in Previews
* **On-Demand Video Streaming:** Double-click any video (`.mp4`, `.mkv`, `.avi`, `.mov`, `.webm`, and more) to stream it directly in the built-in player with instant timeline seeking — no need to wait for the whole file to download.
* **Audio Studio & Sidebar Mini Player:** Listen to `.flac`, `.opus`, `.mp3`, `.wav`, `.m4a`, `.ogg`, `.aac`, or `.wma` tracks from the sidebar mini music card, expand into the floating playback bar, or open the full **Audio Studio** to organize local playlists and choose between off, loop-all, loop-one, and shuffle modes.
* **Documents, Images & Code:**
  * **Documents:** View PDFs and Office files (`.docx`, `.xlsx`, `.pptx`, `.odt`, `.ods`, `.odp`) directly inside TDrive.
  * **Photos & Gallery:** Browse image thumbnails smoothly with full-resolution preview preloading.
  * **Text & Source Code:** Read logs, Markdown, JSON, and 35+ programming languages with automatic encoding detection and syntax highlighting.

### 🔗 Encrypted TDrive-to-TDrive Sharing
* **One-Click Share Links:** Share files or entire folders as compact `tdrive://s/...` links. Everything inside a share remains end-to-end encrypted.
* **Preview Before Importing:** Inspect a shared folder tree and pick what you are receiving before adding it to your drive.
* **Smart Link Capture:** Clicking a `tdrive://s/` link launches TDrive automatically. Even if a chat app like Discord or LINE displays it as plain text, copying the link lets TDrive detect it from your clipboard (configurable in Settings).
* **Protected Imported Zone:** Received bundles live in a dedicated **Imported Shares** section so accidental edits don't break shared sources; move items into any normal folder whenever you want to edit or re-share them.

### ✨ Thoughtful Desktop Experience
* **30-Day Trash & Undo Toast:** Accidentally deleted something? Click **Undo** in the toast notification within 5.5 seconds, or restore it later from Trash.
* **Multi-Language & Theme-Aware:** Switch between **11 bundled languages** (including English and Traditional Chinese), and toggle **Light** or **Dark** mode in one click.
* **Interactive Help & Diagnostics (`F1` / `?`):** Built-in Help Center with searchable guides, keyboard shortcuts, FAQ, one-click cloud sync, preview cache cleanup, and sanitized health diagnostics.
* **Safe, User-Controlled Updates:** TDrive checks for new releases in the background and lets you review release notes before choosing whether to download and install.

---

## Privacy & Security

```text
  [ Your Windows PC ]                     [ Direct MTProto ]              [ Your Private Telegram Groups ]
  Encrypts files, folder maps             Zero TDrive servers             Stores opaque encrypted
  & DB snapshots with AES-256-GCM   ───►  No telemetry or relays   ───►   8 MB chunks & snapshots only
```

| Layer | Protection |
| :--- | :--- |
| **Zero TDrive Servers** | TDrive runs 100% locally on your Windows PC. All transfers go directly between your computer and official Telegram servers. |
| **Local AES-256-GCM Encryption** | File contents, folder structures, and drive indexes are encrypted on your machine before upload. Telegram only sees encrypted data chunks. |
| **Device-Bound Local Credentials** | Your Telegram login session and API credentials are protected locally using Windows Credential Manager (`keyring`) paired with your hardware ID. |
| **Verified Supply Chain** | Release installers are built transparently on GitHub Actions with SHA-256 manifests, scanned with [VirusTotal (0/69 clean)](https://www.virustotal.com/gui/file/fe5580df75b639bd209793e0d6542feff374046b11194b2c23ab97c1fe6dae01), and audited continuously via CodeQL and OpenSSF Scorecard. |

---

## Quick Start

### 1. Install TDrive on Windows
1. Download [**`TDrive-Setup-2.13.0.exe`**](https://github.com/Cyw-twntpc/TDrive/releases/download/v2.13.0/TDrive-Setup-2.13.0.exe) (or browse all versions on the [**Latest Release**](https://github.com/Cyw-twntpc/TDrive/releases/latest) page).
2. Run the installer and choose an installation mode:
   * **Full Installation (Recommended):** Installs TDrive along with the optional **VLC Media Engine** (~51 MB) for video/audio playback, **FFmpeg Media Engine** (~69 MB) for lossless audio/video container packaging, and **LibreOffice Document Engine** (~178 MB) for Word/Excel/PowerPoint previews.
   * **Compact Installation:** Installs only the lightweight core app. If you preview an Office document or play media later, TDrive will offer to download the needed engine automatically on demand (with pause/resume and SHA-256 integrity checks).

### 2. Get Your Free Telegram API Credentials
TDrive connects directly to Telegram on your behalf using your own official API keys:
1. Visit [**my.telegram.org**](https://my.telegram.org) and sign in with your Telegram phone number.
2. Click **API development tools**.
3. Fill in an **App title** and **Short name** (e.g., `MyTDrive`) — you can leave URL/Platform at defaults — and submit.
4. Copy your **`App api_id`** (numbers) and **`App api_hash`** (32-character code).

### 3. Sign In & Start Using TDrive
1. Launch **TDrive**, paste your **API ID** and **API Hash**, and click **Connect to Telegram**.
2. Sign in by scanning the **QR Code** with your Telegram mobile app or entering your **Phone Number** (with built-in country code search) and 2FA password if enabled.
3. Drag and drop any file or folder straight into the TDrive window to start uploading!

---

## Keyboard Shortcuts

<details>
<summary><b>Click to expand all keyboard shortcuts (also accessible anytime via <code>F1</code> or <code>?</code> in TDrive)</b></summary>

| Category | Action | Shortcut |
| :--- | :--- | :--- |
| **Selection** | Select all items in current folder | `Ctrl` + `A` |
| | Toggle single item selection | `Ctrl` + `Click` |
| | Select contiguous range | `Shift` + `Click` |
| | Clear selection | `Esc` |
| **Files & Navigation** | Open folder / Preview file | `Enter` |
| | Rename selected item | `F2` |
| | Move selected items to Trash (with Undo) | `Del` |
| | Navigate Back / Forward | `Alt` + `←` / `→` (or mouse side buttons) |
| | Go to parent folder | `Backspace` |
| **Search & Help** | Focus search bar | `Ctrl` + `F` |
| | Toggle Help & Diagnostics Center | `F1` or `?` |
| **Audio Playback** | Play / Pause (when bar or Studio is open) | `Space` |
| | Seek backward / forward 5 seconds | `←` / `→` |
| | Collapse Audio Studio / floating bar | `Esc` |

</details>

---

## FAQ

<details>
<summary><b>Is TDrive really free and unlimited?</b></summary>

Yes. TDrive is open-source software (MIT License) with no subscription fees or storage tiers. It uses your own private Telegram groups via the official Telegram API, so there is no artificial cap imposed by TDrive. Keep in mind that Telegram's standard fair-use rate limits (such as temporary `FloodWait` pauses during heavy bulk transfers) still apply.

</details>

<details>
<summary><b>Can anyone else (including Telegram or TDrive's author) see my files?</b></summary>

No. All files, filenames, folder maps, and database snapshots are encrypted locally with AES-256-GCM before leaving your PC. TDrive has no backend servers of its own.

</details>

<details>
<summary><b>What happens if I skip VLC, FFmpeg, or LibreOffice during installation?</b></summary>

TDrive still works normally for uploading, downloading, organizing files, viewing images, reading PDFs, and viewing text/code. Whenever you want video/audio streaming, audio/video container packaging, or Word/Excel/PowerPoint conversion, you can download those verified engines in one click from **Settings** or directly from the preview prompt.

</details>

<details>
<summary><b>How do I speed up large uploads and downloads?</b></summary>

Open **Settings** to raise **Max Concurrent Transfers** (3–6 is recommended for most connections) and configure **Worker Bots** so TDrive can spread file chunks across multiple helper bots in parallel.

</details>

<details>
<summary><b>How do I open a <code>tdrive://s/</code> link sent over Discord or LINE?</b></summary>

If the app makes the link clickable, clicking it launches TDrive directly. If it appears as plain text, simply copy the link — TDrive's optional clipboard monitor detects valid `tdrive://s/` links automatically and opens the import preview dialog.

</details>

<details>
<summary><b>What if a large transfer or component download gets interrupted?</b></summary>

TDrive saves partial progress cleanly on disk (`.tdrive.part` for file downloads and resumable HTTP Range staging for runtime engines & app updates) so you can resume right where you left off.

</details>

---

## For Developers & Technical Documentation

Looking to understand TDrive's internals, security model, or build it from source? Browse the public docs site at [**www.tdriveapp.workers.dev**](https://www.tdriveapp.workers.dev) or check [`docs/`](docs/README.md):

| Document | Contents |
| :--- | :--- |
| [**Technical Index**](docs/README.md) | Tech stack matrix, repository layout, and documentation map |
| [**System Architecture**](docs/ARCHITECTURE.md) | Hybrid PySide6 + Qt WebEngine shell, `QWebChannel` bridge patterns, streaming proxy, and preview pipelines |
| [**Storage & Transfer Engine**](docs/STORAGE_AND_TRANSFER.md) | Cloud-as-Database SQLite model, WAL recovery, adaptive sync, 64-bit multi-group rotation, and bot-pool transfers |
| [**Security & Cryptography**](docs/SECURITY.md) | Threat model, PBKDF2 + AES-256-GCM encryption, `tdrive://s/` share cryptography, and SHA-256 supply-chain checks |
| [**Development & Release**](docs/DEVELOPMENT.md) | Source setup, PyInstaller + Inno Setup packaging, `runtime-assets`, pytest suite, and localization guide |

Quick source launch (Python 3.12 on Windows with [uv](https://docs.astral.sh/uv/)):

```powershell
uv sync --frozen --group dev
uv run --frozen python main.py
```

---

## License

This project is licensed under the **MIT License**. See [LICENSE](LICENSE) for details.
