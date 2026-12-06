# TDrive 網路影音轉存與多分頁資源瀏覽工作區設計規格

> **文件狀態：** Design Specification / Roadmap (`2026-12-06`)  
> **目標平台：** TDrive Desktop Client（Windows x64 / Python 3.10+ / PySide6 + Telethon）

---

## 願景與產品定位

本規格定義 **TDrive** 的「網路影音解析下載、隔離嗅探與 Telegram 媒體轉存」一體化系統，將原本分散的網址下載、會員網站串流嗅探、以及 Telegram 頻道／群組媒體搬運整合為獨立的 **「資源瀏覽與網路轉存工作區（Resource Browser Workspace）」**，直接接軌 TDrive 現有的加密儲存與串流生態。

### 核心設計原則
* **三階段一體化管線：** `多元入口與解析` → `依場景分流拉取與封裝（規則混流 / 零落地記憶體串流 / 隔離嗅探 / TG 直轉）` → `無縫上雲（加密切塊或專屬直轉頻道）＋ 暫存清理`。
* **無縫整合既有核心：** 主儲存分塊沿用 `crypto_handler.py` AES-256-GCM 加密、`TransferDispatcher` Worker Bot 池並行上傳與 `StreamBuffer` / `VideoStreamer` 本機 HTTP Range 串流播放；同時以獨立 `forward_db` 與專屬未加密轉傳頻道隔離 Telegram 原生直轉檔案，確保主儲存群組 100% 加密純淨。
* **原生瀏覽與下載不互卡：** 以 `MainWindow.stacked_widget` 承載原生多分頁工作區（避免 Windows 上 `QWebEngineView` 遮擋 HTML 彈窗的 Z-order 問題），透過 `<10ms` 本機智慧網址分類器做到「明確影音秒開下載面板、一般網頁秒開瀏覽」。

---

## 1. 核心架構決策總覽

| # | 決策領域 | 定案設計 |
| :--- | :--- | :--- |
| **1** | **三階段交付節奏** | **P1：** 資源瀏覽多分頁工作區骨架（含真實 `QWebEngineView` 分頁、新分頁書籤、懶載入還原、右側下載面板與記憶目標目錄）＋ 策略 1（`yt-dlp` 背景熱更新 ＋ `FFmpeg` `VENDOR_COMPONENTS`）＋ 策略 2（零落地記憶體串流）＋ 傳輸中心 `web_ingest` ＋ `VideoPlayerWidget` 音軌／字幕切換 ＋ `tdrive://ingest` 與可選剪貼簿浮動提示。<br>**P2：** 策略 3（內建隔離嗅探瀏覽器與 DRM 偵測）＋ 固定左側 **Telegram 特殊分頁**（雙視圖＋免轉存試看）與策略 4（專屬未加密轉傳頻道＋獨立 `forward_db`＋零流量分享）。<br>**P3：** Chrome / Edge 瀏覽器外掛（以 Native Messaging 為主、`tdrive://ingest` 為備援）。 |
| **2** | **工作區宿主架構** | 於左側 56px 導航列新增第 5 個「資源瀏覽」圖示，點擊後切換 `MainWindow.stacked_widget`（`core_app/presentation/native_ui/windows/main_window.py`）至專屬原生 `MediaWorkspaceWidget`（維持一致的左側導航列與深淺主題）。主畫布採左右不重疊分欄（左側分頁視圖、右側可滑出收合下載面板），切回雲端硬碟或傳輸中心時所有分頁常駐記憶體不斷線。 |
| **3** | **分頁管理與懶載入還原** | 分頁列最左側固定不可關閉的 **Telegram 特殊分頁**，右側支援多個 `QWebEngineView` 一般網頁分頁（`Ctrl+T`/`W`/`L`、`target="_blank"` 開新分頁）。新分頁首頁提供「置中網址框（支援單條／多條批次貼上）＋ 可自訂網站書籤捷徑」。重啟 TDrive 時保留書籤與獨立瀏覽器登入態，並採**懶載入**還原上次開啟的分頁（點擊該分頁才實際載入網頁）。 |
| **4** | **智慧網址列快速分流** | `<10ms` 本機規則分類器：輸入明確單支影音／播放清單／直連媒體 URL → **直接展開右側下載面板**解析（失敗或需登入自動降級載入網頁）；輸入 `t.me/...` → **自動跳轉至 Telegram 特殊分頁**對應對話或訊息；一般網站／首頁／搜尋關鍵字 → **秒開真實網頁瀏覽**，瀏覽時若偵測到影片頁、攔截 `downloadRequested` 或嗅探到串流，網址列亮起「可下載媒體 (N)」徽章，點擊再展開下載面板。 |
| **5** | **策略 1：主流解析與無損混流** | `FFmpeg` 納入 `core_app/core/app_info.py` 的 `VENDOR_COMPONENTS` 按需下載並驗證 SHA-256；`yt-dlp` 採獨立執行檔置於 `vendor/yt-dlp/`，由背景機制自動靜默即時更新（使用者零決策）。混流預設無損內封單一檔（相容時封 `.mp4`；含 VP9/AV1/Opus 或多語字幕時自動封 `.mkv`），並於 `VideoPlayerWidget`（`core_app/presentation/native_ui/widgets/video_player_widget.py`）補上音軌／字幕切換。封面縮圖直接沿用來源縮圖免抽幀；下載面板提供「字幕內封／另存 `.srt`」、「建立播放清單子資料夾」開關與子集勾選。 |
| **6** | **策略 2：零落地記憶體串流** | 針對單軌直連影音／純音訊，啟動串流時產生隨機 256-bit 虛擬 `file_hash`（`secrets.token_hex(32)`），直接沿用 `crypto_handler.generate_key` 與 `TransferDispatcher` 8 MB 並行切塊加密上傳，完全不落地硬碟且**零更動既有加密與 `main_db` 結構**；改以「來源 URL 歷史去重」提示重複抓取。 |
| **7** | **策略 3：隔離嗅探瀏覽器** | 網頁分頁共用獨立持久化 `QWebEngineProfile`（存於 `file/user_data/browser_profile/`，與主介面完全隔離，不讀取系統 Chrome/Edge Cookie，工具列提供「一鍵清除登入資料」）。透過 `QWebEngineUrlRequestInterceptor` ＋ `QWebEngineCookieStore` 攔截 `.m3u8`／`.mpd`／直連媒體與當下 `Cookie`／`Referer`／`User-Agent`；偵測到 Widevine、`SAMPLE-AES` 或 `<ContentProtection>` 等 DRM 明確標示不支援。 |
| **8** | **策略 4 與 TG 特殊分頁** | **儲存隔離：** 新增**專屬未加密轉傳頻道** ＋ 獨立雲端同步 **`forward_db`**（`ForwardDatabaseConnection`、`ForwardMetadataManager`、`forward_pending_ops.bin`、`#tdrive_forward_db_snapshot`，完全比照 `share_db` 模式），於 `main_db.files` 以可空欄位 `forward_ref_id` 關聯，維持主儲存群組 100% 加密。<br>**特殊分頁與跨模組連動：** 唯讀瀏覽帳號內全部對話（全部／頻道／群組／私聊／儲存的訊息＋論壇子主題展開＋搜尋，自動隱藏 TDrive 內部儲存／中繼／轉傳頻道）；支援「聊天紀錄時間軸 ⇄ 純媒體牆」雙視圖、批次勾選轉存與 Telethon `iter_download` **免轉存線上試看**；轉存可選「零流量直轉／下載加密」，遇 `noforwards` 強制下載加密；`StreamBuffer`、`DownloadStrategy`、`ShareService`（零流量轉發至分享中繼頻道）與 `TrashRepository`（徹底刪除引用歸零時同步清理 `forward_db` 與轉傳頻道訊息）全面連動。 |
| **9** | **下載面板目標資料夾規則** | 記憶上次選擇的雲端儲存目標資料夾（首次預設為根目錄），面板內嵌資料夾樹快選器與即時新建資料夾按鈕。 |
| **10** | **多元入口與 P3 外掛** | 桌面「資源瀏覽」工作區 ＋ `link_handler.py` 擴充 `tdrive://ingest` 系統協議 ＋ 可選剪貼簿一般影音網址偵測（右下角非侵入式浮動提示條）＋ P3 Chrome/Edge 擴充功能（Native Messaging 為主、`tdrive://ingest` 為備援）。 |
| **11** | **傳輸中心與暫存生命週期** | `transfer_history.db`（`transfer_database.py`）新增 `web_ingest` 任務類型，單一卡片依序顯示「下載中 → 混流中 → 加密上傳中」三階段進度；本機暫存預設放 `file/user_data/ingest_temp`（`SettingsManager` 可改路徑），開抓前檢查剩餘磁碟空間（`>= 2.2x` 預估大小）；失敗暫留 `.part` 供一鍵續傳，完成／取消立刻清除，App 啟動時自動掃描清理孤兒暫存檔。 |

---

## 2. 系統整體架構與分流流程

```mermaid
flowchart TD
    subgraph EntryLayer["多元觸發入口"]
        Omnibox["資源瀏覽工作區\n(智慧網址列 / 新分頁 / 書籤)"]
        Clipboard["ClipboardLinkMonitor\n(可選剪貼簿浮動提示)"]
        Protocol["tdrive://ingest 協議\n(SingleInstanceBridge)"]
        Ext["P3 Chrome/Edge 外掛\n(Native Messaging / 備援協議)"]
    end

    Omnibox --> Router["IngestUrlRouter\n(<10ms 本機快速分流)"]
    Clipboard --> Omnibox
    Protocol --> Omnibox
    Ext --> Omnibox

    Router -->|"明確影音 / 清單 / 直連檔"| Panel["右側滑出式下載面板"]
    Router -->|"t.me/ 連結"| TgTab["Telegram 特殊分頁\n(時間軸 / 媒體牆 / 試播)"]
    Router -->|"一般網頁 / 首頁 / 搜尋字"| WebTab["QWebEngineView 網頁分頁\n(隔離持久化 Profile + 串流嗅探)"]

    WebTab -->|"亮起可下載徽章 / downloadRequested"| Panel
    TgTab -->|"單則 / 相簿 / 批次勾選"| Panel

    subgraph StrategyLayer["四大轉存執行管線"]
        S1["策略 1: yt-dlp 解析 + FFmpeg 暫存無損混流"]
        S2["策略 2: 零落地記憶體串流 (虛擬 256-bit hash)"]
        S3["策略 3: 攜帶攔截憑證交由 yt-dlp/FFmpeg 或 S2"]
        S4["策略 4: TG 伺服器端無損直轉 (遇 noforwards 降級加密)"]
    end

    Panel --> S1
    Panel --> S2
    Panel --> S3
    Panel --> S4

    subgraph StorageLayer["儲存與傳輸核心"]
        Queue["TransferService (web_ingest 佇列)"]
        Disp["TransferDispatcher (8MB AES-GCM + Worker Bot 池)"]
        MainDB["main_db (加密分塊索引 / forward_ref_id)"]
        FwdDB["forward_db + 專屬未加密轉傳頻道"]
    end

    S1 --> Queue
    S2 --> Queue
    S3 --> Queue
    Queue --> Disp --> MainDB
    S4 -->|"選擇直轉"| FwdDB --> MainDB
    S4 -->|"選擇或強制下載加密"| Queue
```

### 智慧網址列分流順序

```mermaid
flowchart LR
    Input["使用者於網址列按 Enter"] --> CheckUrl{"是否為有效 URL?"}
    CheckUrl -->|"否 (關鍵字)"| Search["以預設搜尋引擎開啟網頁分頁"]
    CheckUrl -->|"是"| CheckTg{"屬於 t.me / tg:// ?"}
    CheckTg -->|"是"| JumpTg["切換至 TG 特殊分頁並定位對話/訊息"]
    CheckTg -->|"否"| CheckPattern{"匹配已知影音規則\n或副檔名直連 (.mp4/.m4a/.mp3 等)?"}
    CheckPattern -->|"是"| OpenPanel["保留目前視圖並展開右側下載面板解析"]
    OpenPanel -->|"解析失敗或需登入"| FallbackWeb["自動降級於網頁分頁載入該網址"]
    CheckPattern -->|"否 (一般網站/首頁)"| LoadWeb["秒開網頁分頁載入"]
    LoadWeb --> Sniff["背景嗅探串流 / 偵測支援頁面 / downloadRequested"]
    Sniff -->|"偵測成功"| Badge["網址列亮起「可下載媒體 (N)」按鈕"]
    Badge -->|"使用者點擊"| OpenPanel2["展開右側下載面板列出候選資源"]
```

---

## 3. 多分頁資源瀏覽工作區設計

### 3.1 視窗宿主與主介面整合
1. **導航列擴充：** 於 `web/index.html` 左側 56px `#nav-rail` 新增第 5 個頁籤 `data-page="browser"`（「資源瀏覽」），並支援從 JS 透過 `Bridge` 通知 `MainWindow` 切換 `QStackedWidget` 頁面。
2. **原生工作區容器 (`MediaWorkspaceWidget`)：**
   - 掛載於 `MainWindow.stacked_widget`（`core_app/presentation/native_ui/windows/main_window.py`），與 `web_view` 平級，徹底避免原生 `QWebEngineView` 覆蓋主介面 HTML 彈窗／設定頁的 Z-order 問題。
   - **視覺一致性：** 工作區左側繪製與 `#nav-rail` 寬度（56px）、圖示順序、Active 狀態及徽章完全同步的原生導航欄（點擊前 4 個頁籤即切回 `web_view` 並透過 JS 切頁），並跟隨 `MainWindow.apply_theme("light" | "dark")` 即時切換深淺色樣式。
   - **背景保活：** 切回「我的雲端硬碟」或「傳輸中心」時不銷毀 `MediaWorkspaceWidget`，所有已載入的網頁分頁與登入會話持續駐留於記憶體中。

### 3.2 分頁列、新分頁首頁與懶載入還原
- **分頁結構：**
  - **Index 0（固定特殊分頁）：** `Telegram 媒體` 分頁，帶固定鎖定圖示、無關閉按鈕、不可拖曳移出首位。
  - **Index 1..N（一般網頁分頁）：** 支援 `+` 新增分頁、關閉按鈕、分頁標題／Favicon／載入進度指示、中鍵關閉、以及快捷鍵 `Ctrl+T`（開新分頁）、`Ctrl+W`（關閉目前一般分頁）、`Ctrl+L`（聚焦網址列）、`Ctrl+Tab`（切換分頁）。
  - **新視窗攔截：** 網頁分頁的 `QWebEnginePage.createWindow()` 攔截 `target="_blank"` 與 `window.open()`，一律轉為在目前工作區新增分頁開啟，不彈出獨立系統視窗。
- **新分頁首頁（New Tab）：**
  - 置中大型「輸入網址或批次貼上多條連結」輸入框（單條按 Enter 走智慧分流；貼上多行 URL 則自動觸發批次解析佇列於右側下載面板一次勾選轉存）。
  - 下方顯示「常用網站書籤捷徑網格」，支援新增、編輯名稱／網址與刪除，資料持久化於 `file/user_data/browser_state.json`。
- **重啟懶載入還原（Lazy Tab Restoration）：**
  - 關閉 TDrive 或分頁異動時，將分頁清單（`tab_id`、`url`、`title`、`active`）寫入 `file/user_data/browser_state.json`（僅存非敏感瀏覽狀態，不含密碼）。
  - 下次啟動進入工作區時，只為非當前分頁建立「輕量佔位分頁骨架（無 `QWebEngineView` 實體）」；直到使用者首次點擊該分頁，才真正實例化 `QWebEngineView` 並載入目標 `url`，大幅降低啟動記憶體與頻寬消耗。

### 3.3 右側滑出式下載確認面板
- **版面配置：** 位於工作區右側（寬度約 360–420px，可收合／展開），與左側分頁視圖採 `QSplitter` 並排，**不遮擋網頁畫面**。
- **呈現內容：**
  - **解析摘要卡：** 來源縮圖、標題、頻道／來源網域、預估大小／總時長、策略標籤（`yt-dlp 混流` / `記憶體直傳` / `嗅探串流` / `TG 直轉`）。
  - **畫質與軌道選擇：** 最高畫質／指定解析度下拉、音訊軌選擇（無損合併或純音訊抽取）、多語系字幕勾選清單。
  - **封裝與整理開關：**
    - 「字幕處理方式」切換：`內封於影片檔（預設）` vs `另存同名 .srt 檔`。
    - 「播放清單處理」：可展開子集勾選清單、全選／反選、以及「建立播放清單同名子資料夾（預設開啟）」開關。
    - （TG 來源專用）傳輸模式切換：`零流量直轉（預設）` vs `下載並加密上雲`（遇 `noforwards` 自動鎖定為後者並顯示原因提示）。
  - **雲端目標資料夾：** 自動載入上次選擇的資料夾 ID（首次為根目錄 `root`），提供下拉資料夾樹快選與內嵌「新建資料夾」按鈕；確認送出時寫回 `SettingsManager` 的 `lastIngestFolderId`。

---

## 4. 四大轉存策略詳細規格

### 4.1 策略 1：主流影音平台與播放清單（規則解析 ＋ 雙階段暫存混流）
1. **引擎管理與背景自動更新：**
   - **FFmpeg (`VENDOR_COMPONENTS`)：** 於 `core_app/core/app_info.py` 的 `VENDOR_COMPONENTS` 註冊 `"ffmpeg"`（僅含精簡必需執行檔 `ffmpeg.exe`、`ffprobe.exe` 與 SHA-256 校驗值），透過既有 `VendorComponentManager` 按需可續傳下載至 `vendor/ffmpeg/`。
   - **yt-dlp（背景即時熱更新）：** 獨立執行檔（搭配 YouTube EJS 所需精簡 JS runtime 如 `deno.exe`）置於 `vendor/yt-dlp/`。首次使用若缺失則靜默下載官方 Release 並校驗 SHA-256（`SHA2-256SUMS`）；之後於背景非同步檢查版本（例如距離上次檢查超過 12 小時，或解析出現 Extractor 過期錯誤時自動觸發即時更新），全程靜默原子替換，不打擾使用者。
2. **解析與無損混流：**
   - 解析階段呼叫 `yt-dlp --dump-single-json --flat-playlist`（播放清單先拿清單骨架再按需展開細節），擷取標題、縮圖 URL、formats、subtitles／automatic_captions。
   - 下載階段將暫存檔寫入 `<ingest_temp>/<task_id>/`（強制 `--no-mtime` 確保檔案修改時間反映當前寫入），並定期將 JSON 進度轉發至傳輸中心。
   - **容器選擇規則：**
     - 預設優先嘗試 `-c:v copy -c:a copy` 無損封裝；
     - 若視訊為 `H.264`/`H.265` 且音訊為 `AAC`/`MP3` 且不需內封多語 ASS/SRT，封裝為 **`.mp4`**（`+faststart` 確保雲端即時 Range 串流秒開）；
     - 若為 `VP9`/`AV1`＋`Opus` 或使用者勾選多語系字幕內封，自動改封裝為 **`.mkv`**，達成 100% 零轉碼耗時與零畫質損失。
   - **縮圖與上雲：** 若來源提供有效封面圖 URL，直接下載縮圖 bytes 供 `UploadStrategy` 上傳預覽圖，略過 `VideoThumbnailGenerator` 本機抽幀；影片主檔混流完成後直接走 TDrive 內容雜湊去重 → 8 MB 並行切塊加密上傳。
3. **VLC 播放器音軌／字幕切換擴充：**
   - 擴充 `core_app/presentation/native_ui/widgets/video_player_widget.py`，利用 `python-vlc` 的 `audio_get_track_description()` / `audio_set_track()` 與 `video_get_spu_description()` / `video_set_spu()`，於底部控制列新增「音軌」與「字幕」彈出選單（無多軌時自動隱藏）。

### 4.2 策略 2：單軌影音與純音樂下載（零落地記憶體串流管線）
- **適用對象：** 單一 MP4 直連、Podcast RSS 音訊、MP3 / M4A / FLAC / WAV / OGG 直連 URL。
- **零落地加密串流管線：**
  1. 啟動時先透過 HTTP `HEAD` / `Range: bytes=0-0` 取得 `Content-Length`、`Content-Type`、`Accept-Ranges` 與 `Content-Disposition` 檔名。
  2. 以 `secrets.token_hex(32)` 產生**隨機 256-bit 虛擬 `file_hash`（64 位十六進位字串）**，以 `crypto_handler.generate_key(virtual_hash[:32], virtual_hash[-32:])` 推導 AES-256-GCM 金鑰。
  3. 透過 `aiohttp` 串流讀取 HTTP 回應 body，累積於記憶體環形緩衝區，每滿 `8 MB`（`file_processor.CHUNK_SIZE`）即送入 `asyncio.Semaphore` 背壓控制的加密與 Worker Bot 池上傳任務，不寫入本機硬碟。
  4. **來源 URL 去重：** 因虛擬 `file_hash` 無法做內容指紋秒傳，改於 `transfer_history.db` 的 `ingest_history` 記錄標準化 `source_url` 與對應 `file_id`；若同一 URL 曾轉存且檔案仍在 `main_db` 中，面板先提示「雲端已有此來源紀錄」並提供一鍵跳轉或強制重新抓取。
  5. **降級保護：** 若伺服器未回傳 `Content-Length`（Chunked 傳輸）或單片過大需要 `faststart` 重建，或串流中斷不支援 `Range` 續傳，可自動提示並無縫降級改走策略 1 本機暫存模式。

### 4.3 策略 3：需登入驗證或小眾串流網站（內建隔離嗅探瀏覽器）
- **隔離持久化瀏覽環境：**
  - 全域共用獨立的 `QWebEngineProfile("tdrive_browser_profile")`，資料目錄指定為 `file/user_data/browser_profile/`，與主視窗 `MainWindow.web_view` 的 Default Profile 完全分離，亦絕不讀取系統 Chrome／Edge 的外部 Cookie（避開 Windows App-Bound Encryption 限制與防毒誤報）。
  - 工具列提供「一鍵清除登入資料」按鈕，執行 `profile.cookieStore().deleteAllCookies()` 與清除 HTTP Cache／LocalStorage。
- **底層網路嗅探與憑證擷取：**
  - 掛載自訂 `QWebEngineUrlRequestInterceptor`，於每個分頁背景比對請求 URL 與回應特徵：
    - 匹配 `.m3u8`（HLS）、`.mpd`（DASH）、`.mp4`/`.webm`/`.m4a`/`.mp3` 分片或主清單 URL；
    - 排除廣告追蹤域名、極小預覽切片（`.ts`/`.m4s` 單片除非無主清單否則自動歸納為母清單）；
    - 對命中的主清單或媒體 URL，記錄當下的 **`Referer`、`User-Agent`、`Origin` 與請求頭**，並向 `QWebEngineCookieStore` 提取目標網域與上層頁面的即時 Cookies，組裝成暫時性 `Netscape cookies.txt` 記憶體／暫存上下文交給 `yt-dlp`／`FFmpeg` 或策略 2 管線拉取。
  - **下載事件接管：** 連接 `profile.downloadRequested`，攔截網頁內點擊下載按鈕觸發的直接檔案下載，轉導至右側下載面板直接串流進 TDrive（並中止寫入瀏覽器預設下載資料夾）。
  - **DRM 誠實偵測與標示：** 攔截到 Widevine License 請求、或輕量檢查 `.m3u8` 中的 `#EXT-X-KEY:METHOD=SAMPLE-AES` / `#EXT-X-SESSION-KEY`、`.mpd` 中的 `<ContentProtection>` / `edef8ba9-79d6-4ace-a3c8-27dcd51d21ed` 時，於嗅探清單明確標記「🔒 受 DRM 數位版權保護，不支援轉存」，不嘗試繞過。

### 4.4 策略 4 與固定 Telegram 特殊分頁
1. **Telegram 特殊分頁（唯讀瀏覽與免轉存試播）：**
   - **左側對話欄：** 透過 Telethon `iter_dialogs()` 載入帳號對話，提供「全部 / 頻道 / 群組 / 私聊 / 儲存的訊息」篩選膠囊、關鍵字搜尋，以及論壇型群組（`forum=True`）的子主題（Forum Topics）樹狀展開。自動過濾隱藏 TDrive 內部用途的群組（主儲存群組 `storage_groups`、分享中繼頻道與專屬轉傳頻道）。
   - **右側內容視圖：** 支援一鍵切換 **「聊天紀錄時間軸」**（含文字脈絡與媒體氣泡，方便對照課程目錄／備註）與 **「純媒體牆」**（高密度縮圖網格，依影片／圖片／音訊／文件類型篩選），皆支援 Shift/Checkbox 批次勾選與全選。
   - **免轉存即時試看：** 擴充 `VideoStreamer`（`core_app/application/preview/video/player.py`）新增受 `session_token` 保護的本機代理端點 `/tg_preview/{chat_id}/{msg_id}?token=...`，底層使用 Telethon `iter_download(..., offset=start, request_size=...)` 支援 HTTP `206 Partial Content` 位移串流，讓使用者在轉存前即可直接透過 `VideoPlayerWidget` 試播或瀏覽大圖（僅唯讀拉取視窗緩衝，不寫入雲端也不留本機快取）。
2. **專屬未加密轉傳頻道 ＋ 獨立 `forward_db` 架構：**
   - **儲存隔離：** 於使用者首次選擇「零流量直轉」時，由主帳號建立一個專屬私密頻道（例如 `TDrive_Forward_Vault_<api_id>`，比照 `ShareService` 中繼頻道自動靜音與管理），並維護獨立的記憶體資料庫 **`forward_db`**（`ForwardDatabaseConnection`、`ForwardMetadataManager`、`file/user_data/forward_pending_ops.bin`、`#tdrive_forward_db_snapshot`，完全複用 `ShareDatabaseConnection` / `ShareMetadataManager` 的二進位壓縮加密快照同步模型）。
   - **關聯機制：** `main_db.files` 新增可空欄位 `forward_ref_id INTEGER DEFAULT NULL`。一般加密檔 `forward_ref_id` 為 `NULL`；原生直轉檔不寫入 `chunks` 分塊，而是在 `forward_db` 記錄該檔案對應的專屬轉傳頻道與 `forward_msg_id`，並由 `main_db.files.forward_ref_id` 關聯至該紀錄編號。
   - **防轉發保護處理：** 偵測來源對話 `chat.noforwards` 或單則訊息 `msg.noforwards`（或伺服器回傳 `ChatForwardsRestrictedError`）時，在下載面板鎖定並自動切換為「下載並加密上雲」（強制走 Telethon 串流下載 → 8 MB AES-GCM 切塊進主儲存群組），確保功能永遠可用。
   - **跨模組完整連動：**
     - **串流預覽（`StreamBuffer` / `VideoStreamer`）：** 當 `files.forward_ref_id IS NOT NULL` 時，改向 `forward_db` 取得 `(forward_channel_id, forward_msg_id)`，以 Telethon `iter_download` 進行支援 Seek 的 HTTP Range 位移串流（同時支援 `PreviewCacheManager` 本機磁碟快取或直接串流）。
     - **下載至本機（`DownloadStrategy`）：** 偵測 `forward_ref_id` 時直接從轉傳頻道拉取完整原生媒體檔寫入目標路徑，免除解密步驟。
     - **TDrive 分享（`ShareService`）：** 分享清單包含原生直轉檔時，同樣對專屬轉傳頻道執行零流量 `forward_messages(..., drop_author=True)` 進分享中繼頻道，並於分享清單元資料標記 `is_forwarded_native=True`；接收方匯入時，零流量轉發進接收方自己的專屬轉傳頻道並建立 `forward_db` 與 `main_db.files` 關聯。
     - **徹底刪除（`TrashRepository`）：** 徹底清空垃圾桶刪除 `files` 紀錄且確認無其他 `file_folder_map` 引用時，若 `forward_ref_id IS NOT NULL`，同步刪除 `forward_db` 紀錄並向專屬轉傳頻道發送 `delete_messages` 釋放雲端訊息。

---

## 5. 資料庫結構擴充與設定鍵

### 5.1 `main_db` 擴充（`core_app/infrastructure/database/main_db/database.py`）
於 `files` 資料表新增可空關聯欄位（與既有加密檔完全相容）：

```sql
ALTER TABLE files ADD COLUMN forward_ref_id INTEGER DEFAULT NULL;
CREATE INDEX IF NOT EXISTS idx_files_forward_ref
    ON files(forward_ref_id) WHERE forward_ref_id IS NOT NULL;
```

### 5.2 獨立 `forward_db`（`core_app/infrastructure/database/forward_db/`）
採與 `ShareDatabaseConnection` 一致的 `:memory:` SQLite ＋ `TransactionLogger` ＋ `SyncManager` ＋ `#tdrive_forward_db_snapshot` 雲端加密快照架構：

```sql
-- 專屬轉傳頻道中繼資料（支援未來多頻道輪替）
CREATE TABLE IF NOT EXISTS forward_channels (
    channel_index INTEGER PRIMARY KEY,
    telegram_channel_id INTEGER NOT NULL UNIQUE,
    channel_title TEXT NOT NULL,
    created_at REAL NOT NULL,
    msg_count INTEGER DEFAULT 0,
    is_active INTEGER DEFAULT 1
);

-- 原生直轉媒體實體表（透過 id 對應 main_db.files.forward_ref_id）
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

> **原生直轉去重：** 轉存前若 `tg_file_unique_id`（或 `(src_chat_id, src_msg_id)`）已存在於 `forwarded_media` 且該專屬頻道訊息有效，可直接複用該 `forward_ref_id` 建立 `main_db` 秒傳，連伺服器端轉發也可省去重複訊息。

### 5.3 `transfer_db` 擴充（`core_app/infrastructure/database/transfer_db/transfer_database.py`）
- `main_tasks.type` 新增 `'web_ingest'`。
- `sub_tasks.stage` 使用細粒度狀態機：`queued` → `resolving` → `fetching` → `muxing` → `encrypting` → `uploading` → `completed` / `failed` / `paused` / `cancelled`。
- `sub_tasks.file_details_json` 儲存 JSON 中繼參數：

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
  "source_headers": {"Referer": "...", "User-Agent": "..."},
  "is_virtual_hash": true,
  "tg_source": {"chat_id": 0, "msg_id": 0, "topic_id": null}
}
```

- 新增來源 URL 去重索引表（供策略 1／2／3 提示是否重複抓取）：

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

### 5.4 `SettingsManager` 新增設定鍵（`core_app/core/settings_manager.py`）

| 設定鍵 | 預設值 | 用途 |
| :--- | :--- | :--- |
| `ingestTempDir` | `""`（空字串表示使用 `file/user_data/ingest_temp`） | 策略 1／3 本機暫存與混流工作目錄 |
| `lastIngestFolderId` | `-1`（根目錄） | 記憶下載面板上次選擇的雲端目標資料夾 |
| `clipboardWatchMediaUrls` | `false` | 是否啟用剪貼簿一般影音網址偵測（右下角輕量提示條） |
| `ytdlpAutoUpdate` | `true` | 背景靜默熱更新 `yt-dlp` 執行檔 |
| `defaultIngestSubtitleMode` | `"embed"` | 預設字幕處理方式（`embed` / `external_srt`） |

---

## 6. 多元入口、IPC 與瀏覽器外掛通訊協議

### 6.1 系統協議擴充（`core_app/presentation/native_ui/link_handler.py`）
- 在現有 `tdrive://s/...` 分享連結解析之外，擴充支援 **`tdrive://ingest?url=<encoded_url>&source=ext&title=<encoded_title>`**。
- `SingleInstanceBridge` 保留現有向後相容的 JSON 欄位並擴充 `action` 負載：
  ```json
  {"action": "ingest", "url": "https://...", "title": "...", "headers": {}, "cookies": []}
  ```
- 若收到來自命令列或 IPC 的 `ingest` 喚起請求，主視窗自動喚醒至前景、切換至「資源瀏覽」工作區，並直接套用智慧網址列分流。

### 6.2 剪貼簿一般網址監聽（可選非侵入式設計）
- 現有 `ClipboardLinkMonitor` 僅針對 `tdrive://s/` 觸發；新增獨立且預設關閉（可在設定頁開啟）的 `clipboardWatchMediaUrls` 檢測規則（僅比對已知高信心影音網域或直接媒體副檔名，並記錄最近忽略清單避免重複彈跳）。
- 命中時僅於視窗右下角顯示**輕量非侵入式浮動提示條**（「偵測到影音連結，是否轉存至 TDrive？」），點擊後才切換至資源瀏覽工作區並開啟下載面板。

### 6.3 P3 瀏覽器外掛（Chrome / Edge Manifest V3）
- **主通訊通道（Native Messaging）：** 安裝／註冊 Chromium Native Messaging Host manifest（透過極輕量無 Qt 依賴的 stdio shim 腳本或執行檔轉發至 `SingleInstanceBridge` `QLocalSocket`），可直接安全傳遞當前分頁 URL、標題、以及當下頁面必要請求標頭／Cookies，並在 TDrive 未啟動時自動喚起主程式。
- **備援通道：** 若使用者未啟用或尚未註冊 Native Messaging，外掛自動退回呼叫 `tdrive://ingest?url=...` 開啟桌面端。

---

## 7. 傳輸生命週期、暫存空間與失敗復原

1. **前置空間檢查：** 策略 1／3 需要本機暫存時，依解析預估檔案大小檢查 `ingestTempDir` 所在磁碟剩餘空間（至少需 `2.2 × estimated_bytes` 以涵蓋「雙軌暫存＋無損混流輸出」瞬間峰值）；空間不足直接以明確錯誤提示，不盲目開抓。
2. **單一卡片多階段進度：** 傳輸中心（`web/js/modules/transfer/`）擴充識別 `type === 'web_ingest'`，依 `stage` 顯示對應子標籤與雙色進度條（`解析中` → `下載媒體 0–45%` → `無損混流 45–55%` → `加密上雲 55–100%`）。
3. **暫存清理與斷點續傳策略：**
   - **成功完成 / 使用者取消：** 立即遞迴刪除 `<ingest_temp>/<task_id>/`。
   - **網路中斷或解析過期失敗：** 保留 `.part` 暫存分塊供使用者點擊「重試」時續傳（重試前若上游直連 URL 已過期，自動重跑 `yt-dlp` 解析刷新下載連結再接續 `.part`）。
   - **啟動孤兒清理：** TDrive 啟動初始化 `TransferService` 時，比對 `transfer_history.db` 中未處於 `paused` / `failed`（可續傳）狀態的任務目錄，自動掃除殘留的孤兒暫存資料夾。

---

## 8. 安全性、隱私與技術風險對策

| 風險項目 | 防護與緩解機制 |
| :--- | :--- |
| **QWebEngineView 記憶體膨脹** | 重啟採懶載入佔位分頁，點擊才建立實體；關閉分頁立即呼叫 `view.page().deleteLater()` 與 `view.deleteLater()` 釋放 Chromium 渲染行程。 |
| **Cookie 與憑證外洩風險** | 嗅探 Profile 嚴格隔離於 `file/user_data/browser_profile/`，絕不觸碰系統 Chrome/Edge DPAPI／App-Bound 憑證；傳遞給 `yt-dlp` 的暫時性憑證僅保留於記憶體或任務結束立即覆寫刪除。 |
| **本機串流代理未授權存取** | `VideoStreamer` 新增的 `/tg_preview/{chat_id}/{msg_id}` 端點強制校驗 `session_token` 與僅綁定 `127.0.0.1`，防止本機其他程式窺探 Telegram 對話媒體。 |
| **背景自動更新 yt-dlp 完整性** | 下載官方 Release 時必須同步校驗 `SHA2-256SUMS`，校驗失敗立即丟棄並保留現有可用版本；寫入採用暫存檔原子替換（`os.replace`），避開正在執行中的程序鎖定。 |
| **Telegram 頻率限制 (FloodWait)** | 策略 2 與策略 1 上雲階段沿用 `TransferDispatcher` 的 Worker Bot 輪詢與冷卻容錯機制；Telegram 特殊分頁列表載入與 `iter_download` 試播採請求節流與分頁快取，避免觸發帳號 `FloodWait`。 |
| **DRM 數位版權保護內容** | 嚴格遵守平台防護邊界：偵測到 Widevine / `SAMPLE-AES` / `<ContentProtection>` 即時中止嗅探並清楚提示使用者不支援，不實作任何 DRM 破解或繞過機制。 |

---

## 9. 分階段實作路徑（Roadmap）

### Phase 1（P1）：資源瀏覽工作區骨架 ＋ 策略 1 ＋ 策略 2 ＋ 核心入口
- **原生工作區 UI：** `core_app/presentation/native_ui/widgets/media_workspace/`（`MediaWorkspaceWidget`、多分頁列、智慧網址列、新分頁與書籤、`browser_state.json` 懶載入還原、右側滑出下載面板與目標資料夾記憶）。
- **視窗與導航整合：** 修改 `main_window.py`、`web/index.html`、`api_bridge.py`、`app_service.py`，新增第 5 個「資源瀏覽」導航入口。
- **解析與轉檔引擎：** 擴充 `app_info.py`（`ffmpeg` `VENDOR_COMPONENTS`）、實作 `YtdlpManager`（靜默下載與背景熱更新）、策略 1（混流為 MP4/MKV、封面複用、內封／`.srt` 切換、播放清單子資料夾）與策略 2（隨機 256-bit 虛擬 `file_hash` 零落地記憶體串流）。
- **播放與傳輸連動：** `VideoPlayerWidget` 補上音軌／字幕切換選單；`transfer_database.py` 與前端傳輸中心支援 `web_ingest` 三段進度、空間檢查、`.part` 續傳與孤兒清理；`link_handler.py` 支援 `tdrive://ingest` 與可選剪貼簿浮動提示。
- **P1 驗收標準：** 可從網址列、剪貼簿或 `tdrive://ingest` 轉存 YouTube/Bilibili 影片（含多語字幕切換與播放清單）及 Podcast/MP3 直連音訊（全程零硬碟寫入）；一般網頁秒開且不影響雲端硬碟主介面彈窗與效能。

### Phase 2（P2）：策略 3 深度嗅探 ＋ Telegram 特殊分頁 ＋ 策略 4 直轉體系
- **策略 3 隔離嗅探：** 整合 `QWebEngineProfile("tdrive_browser_profile")`、`QWebEngineUrlRequestInterceptor`（`.m3u8`/`.mpd`/直連過濾、防廣告雜訊、DRM 偵測）、`QWebEngineCookieStore` 提取與工具列「一鍵清除登入資料」及「可下載媒體 (N)」徽章。
- **Telegram 特殊分頁：** 固定首分頁 UI（對話分類篩選、論壇子主題展開、搜尋、時間軸 ⇄ 媒體牆雙視圖、批次勾選）、`VideoStreamer` `/tg_preview/` 免轉存 HTTP Range 試看。
- **策略 4 與 `forward_db`：** 實作 `ForwardDatabaseConnection`、`ForwardMetadataManager`、專屬未加密轉傳頻道建立與輪替、`main_db.files.forward_ref_id` 關聯、`noforwards` 自動強制轉加密下載、以及 `StreamBuffer` / `DownloadStrategy` / `ShareService` / `TrashRepository` 全模組連動。
- **P2 驗收標準：** 可登入會員網頁嗅探 `.m3u8` 課程影片上雲並正確識別 DRM 拒絕轉存；可在 TG 特殊分頁瀏覽頻道時間軸並先試播再決定零流量直轉或加密上雲，且直轉檔可於 TDrive 內流暢 Seek 播放、零流量分享與徹底清除。

### Phase 3（P3）：Chrome / Edge 瀏覽器外掛
- **擴充功能套件：** 實作 Manifest V3 瀏覽器擴充功能（支援右鍵選單「轉存至 TDrive」、偵測頁面影音／連結一鍵送出）。
- **Native Messaging 橋接：** 打包輕量 Native Messaging Host shim 與 Windows Registry 註冊腳本，主通道透過 `SingleInstanceBridge` 傳遞網址與標頭，未註冊時自動降級 `tdrive://ingest`。
- **P3 驗收標準：** 在系統 Chrome / Edge 點擊外掛圖示即可免複製網址直接喚起 TDrive 資源瀏覽工作區並開啟下載面板。
