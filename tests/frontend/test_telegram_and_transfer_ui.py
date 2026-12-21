"""Phase 5 frontend UI tests for 6-entry nav rail, #page-telegram, file badges, transfer bars, and settings."""

import asyncio
import gc
import json
import threading
from pathlib import Path

import pytest
from PySide6.QtCore import QCoreApplication, QEventLoop, QTimer, QUrl
from PySide6.QtWebChannel import QWebChannel
from PySide6.QtWebEngineCore import QWebEnginePage
from PySide6.QtWidgets import QApplication

from core_app.presentation.web_bridge.api_bridge import Bridge
from core_app.presentation.web_bridge.app_service import TDriveService


class _FrontendEval:
    def __init__(self, page: QWebEnginePage):
        self.page = page

    def eval(self, script: str, timeout_ms: int = 5000):
        result = {"val": None}
        loop = QEventLoop()

        def _cb(res):
            result["val"] = res
            loop.quit()

        self.page.runJavaScript(script, _cb)
        timer = QTimer()
        timer.setSingleShot(True)
        timer.timeout.connect(loop.quit)
        timer.start(timeout_ms)
        loop.exec()
        return result["val"]

    def eval_json(self, expr: str, timeout_ms: int = 5000):
        raw = self.eval(f"JSON.stringify({expr})", timeout_ms=timeout_ms)
        if not raw:
            raise AssertionError(f"Empty JS result for expression: {expr!r}")
        return json.loads(raw)


@pytest.fixture(scope="module")
def ui_env():
    app = QApplication.instance()
    if app is None:
        app = QApplication([])

    loop = asyncio.new_event_loop()
    th = threading.Thread(target=lambda: (asyncio.set_event_loop(loop), loop.run_forever()), daemon=True)
    th.start()

    service = TDriveService(loop=loop)
    bridge = Bridge(tdrive_service=service, loop=loop)
    channel = QWebChannel()
    channel.registerObject("tdrive_bridge", bridge)
    page = QWebEnginePage()
    page.setWebChannel(channel)

    html_path = str((Path(__file__).resolve().parents[2] / "web" / "index.html").resolve()).replace("\\", "/")
    load_loop = QEventLoop()
    page.loadFinished.connect(lambda _ok: load_loop.quit())
    page.setUrl(QUrl.fromLocalFile(html_path))
    load_timer = QTimer()
    load_timer.setSingleShot(True)
    load_timer.timeout.connect(load_loop.quit)
    load_timer.start(5000)
    load_loop.exec()

    env = _FrontendEval(page)
    for _ in range(40):
        QCoreApplication.processEvents()
        if env.eval("Boolean(window.tdrive_bridge && window.TelegramBrowser && window.switchPage)"):
            break

    yield env, bridge

    bridge.detach()
    page.setWebChannel(None)
    channel.deregisterObject(bridge)
    page.deleteLater()
    channel.deleteLater()
    QCoreApplication.processEvents()
    try:
        asyncio.run_coroutine_threadsafe(service.close(), loop).result(timeout=5)
    except Exception:
        pass
    loop.call_soon_threadsafe(loop.stop)
    th.join(timeout=3)
    loop.close()
    gc.collect()


class TestPhase5FrontendContracts:
    def test_i18n_key_parity_between_locales(self):
        root = Path(__file__).resolve().parents[2] / "web" / "locales"
        zh = json.loads((root / "zh-TW.json").read_text(encoding="utf-8"))
        en = json.loads((root / "en-US.json").read_text(encoding="utf-8"))

        def _collect_keys(obj, prefix=""):
            keys = set()
            for k, v in obj.items():
                p = f"{prefix}.{k}" if prefix else k
                if isinstance(v, dict):
                    keys.update(_collect_keys(v, p))
                else:
                    keys.add(p)
            return keys

        assert _collect_keys(zh) == _collect_keys(en)

    def test_six_entry_nav_rail_and_browser_workspace_trigger(self, ui_env):
        env, bridge = ui_env
        nav_pages = env.eval_json(
            "Array.from(document.querySelectorAll('#nav-rail .nav-item')).map(e => e.dataset.page)"
        )
        assert nav_pages == ["files", "transfer", "shared", "trash", "telegram", "browser"]

        opened = []
        bridge.open_workspace_requested.connect(lambda w, p: opened.append((w, p)))
        env.eval("window.switchPage('browser')")
        for _ in range(20):
            QCoreApplication.processEvents()
            if opened:
                break
            import time

            time.sleep(0.01)
        assert len(opened) == 1
        assert opened[0][0] == "browser"

    def test_telegram_page_defaults_and_drawer_toggle(self, ui_env):
        env, _bridge = ui_env
        env.eval("window.switchPage('telegram')")
        QCoreApplication.processEvents()

        state = env.eval_json("""
            ({
                pageHidden: document.getElementById('page-telegram').classList.contains('hidden'),
                isTimeline: document.getElementById('tg-message-container').classList.contains('view-timeline'),
                drawerCollapsed: document.getElementById('tg-ingest-drawer').classList.contains('collapsed'),
            })
        """)
        assert state["pageHidden"] is False
        assert state["isTimeline"] is True
        assert state["drawerCollapsed"] is True

        # Switch to Pure Media Grid and verify container class switches
        env.eval("document.querySelector('#page-telegram [data-tg-view=\"grid\"]').click()")
        assert env.eval("document.getElementById('tg-message-container').classList.contains('view-grid')") is True

        # Switch back to Timeline and simulate selecting an item to auto-expand drawer
        env.eval("""
            (() => {
                document.querySelector('#page-telegram [data-tg-view="timeline"]').click();
                TelegramBrowser._selectedMap.set('1:10', { chat_id: 1, msg_id: 10, noforwards: true, file_name: 'a.mp4' });
                TelegramBrowser.openDrawer();
            })()
        """)
        after = env.eval_json("""
            ({
                drawerCollapsed: document.getElementById('tg-ingest-drawer').classList.contains('collapsed'),
                forwardDisabled: document.querySelector('input[name="tg-ingest-mode"][value="forward"]').disabled,
                encChecked: document.querySelector('input[name="tg-ingest-mode"][value="encrypted"]').checked,
                noticeVisible: !document.getElementById('tg-noforwards-notice').classList.contains('hidden'),
            })
        """)
        assert after["drawerCollapsed"] is False
        assert after["forwardDisabled"] is True
        assert after["encChecked"] is True
        assert after["noticeVisible"] is True

    def test_file_list_forward_badge_and_details_notice(self, ui_env):
        env, _bridge = ui_env
        has_badge = env.eval("""
            (() => {
                const el = FileListView._createItemElement(
                    { id: 77, name: 'clip.mp4', forward_key: 'fwd_key_abc', size: '12 MB', modif_date: '2026-01-01' },
                    false,
                    { folderMap: new Map(), isSearching: false, currentFolderId: 1 }
                );
                return Boolean(el.querySelector('.tg-forward-badge'));
            })()
        """)
        assert has_badge is True

        has_details_notice = env.eval("""
            (() => {
                const fakeState = {
                    selectedItems: [{ id: 77, type: 'file', name: 'clip.mp4', forward_key: 'fwd_key_abc', size: '12 MB' }],
                    folderMap: new Map(),
                    currentFolderId: 1,
                };
                ActionView.showDetailsModal(fakeState, UIModals);
                const btn = document.getElementById('details-jump-tg-btn');
                const notice = document.getElementById('details-forward-notice');
                document.getElementById('alert-modal')?.classList.add('hidden');
                return Boolean(btn && notice);
            })()
        """)
        assert has_details_notice is True

    def test_transfer_web_ingest_uploads_merge_and_segmented_bar(self, ui_env):
        env, _bridge = ui_env
        res = env.eval_json("""
            (() => {
                if (!TransferManager.UIManager) {
                    TransferManager.AppState = AppState;
                    TransferManager.ApiService = ApiService;
                    TransferManager.UIManager = UIManager;
                }
                TransferView._renderedTab = 'uploads';
                TransferView.currentTab = 'uploads';
                window.switchPage('transfer');
                TransferModel.updateTask({
                    id: 'ing_ui_1',
                    task_type: 'web_ingest',
                    ingest_strategy: 'ytdlp_mux',
                    stage: 'muxing',
                    stage_progress: 50,
                    source_domain: 'youtube.com',
                    name: 'demo.mp4',
                    status: 'transferring',
                    progress: 55,
                });
                TransferView.renderDashboard();
                const card = document.querySelector('[data-id="ing_ui_1"]');
                const segs = card ? Array.from(card.querySelectorAll('.ingest-seg')) : [];
                const muxSeg = card ? card.querySelector('.ingest-seg[data-stage="muxing"]') : null;
                return {
                    inUploadsMap: TransferModel.uploads.has('ing_ui_1'),
                    badgeText: card?.querySelector('.ingest-strategy-badge')?.textContent || '',
                    segStages: segs.map(s => s.dataset.stage),
                    muxIndeterminate: Boolean(muxSeg && muxSeg.classList.contains('is-indeterminate')),
                };
            })()
        """)
        assert res["inUploadsMap"] is True
        assert "youtube.com" in res["badgeText"]
        assert res["segStages"] == ["resolving", "fetching", "muxing", "uploading"]
        assert res["muxIndeterminate"] is True

    def test_settings_ingest_controls_present(self, ui_env):
        env, _bridge = ui_env
        ids_exist = env.eval("""
            ['ingest-temp-dir-input', 'ingest-proxy-input', 'clipboard-watch-media-toggle',
             'ytdlp-autoupdate-toggle', 'ingest-subtitle-mode-select', 'settings-ingest-tools-list']
            .every(id => Boolean(document.getElementById(id)))
        """)
        assert ids_exist is True

    def test_unified_page_switch_fade_coalescing_and_native_return_handshake(self, ui_env):
        from PySide6.QtCore import QCoreApplication

        env, bridge = ui_env
        ready_tokens = []
        bridge.page_transition_ready.connect(ready_tokens.append)

        # Rapid consecutive switches must coalesce and clear .is-entering only on settled page
        prep = env.eval_json("""
            (() => {
                window.switchPage('transfer');
                window.switchPage('shared');
                window.switchPage('trash');
                return {
                    currentPage: AppState.currentPage,
                    trashEnteringImmediate: document.getElementById('page-trash')?.classList.contains('is-entering'),
                    filesHidden: document.getElementById('page-files')?.classList.contains('hidden'),
                    trashHidden: document.getElementById('page-trash')?.classList.contains('hidden'),
                };
            })()
        """)
        assert prep["currentPage"] == "trash"
        assert prep["trashEnteringImmediate"] is True
        assert prep["filesHidden"] is True
        assert prep["trashHidden"] is False

        # Wait beyond PAGE_LOAD_BUDGET_MS + double-rAF so fade settles cleanly
        import time

        deadline = time.monotonic() + 1.5
        settled = False
        while time.monotonic() < deadline:
            QCoreApplication.processEvents()
            time.sleep(0.02)
            settled = env.eval("!document.getElementById('page-trash')?.classList.contains('is-entering')")
            if settled:
                break
        assert settled is True

        # Native-return handshake prepares .is-entering behind opaque veil, emits ready token, then clears .is-entering
        ok = env.eval("window.prepareNativePageReturn('shared', 77)")
        assert ok is True
        snap = env.eval_json("""
            ({
                currentPage: AppState.currentPage,
                trashHidden: document.getElementById('page-trash')?.classList.contains('hidden'),
                sharedHidden: document.getElementById('page-shared')?.classList.contains('hidden'),
                sharedEntering: document.getElementById('page-shared')?.classList.contains('is-entering'),
                sharedNavActive: document.querySelector('#nav-rail .nav-item[data-page="shared"]')?.classList.contains('active'),
                trashNavActive: document.querySelector('#nav-rail .nav-item[data-page="trash"]')?.classList.contains('active'),
            })
        """)
        assert snap["currentPage"] == "shared"
        assert snap["trashHidden"] is True
        assert snap["sharedHidden"] is False
        assert snap["sharedEntering"] is True
        assert snap["sharedNavActive"] is True
        assert snap["trashNavActive"] is False

        env.eval("window.commitNativePageReturn(77)")
        deadline = time.monotonic() + 1.5
        shared_cleared = False
        while time.monotonic() < deadline:
            QCoreApplication.processEvents()
            time.sleep(0.02)
            shared_cleared = env.eval("!document.getElementById('page-shared')?.classList.contains('is-entering')")
            if 77 in ready_tokens and shared_cleared:
                break
        assert 77 in ready_tokens
        assert shared_cleared is True

    def test_browser_utility_overlay_preserves_browser_backdrop_and_auto_returns(self, ui_env):
        import time
        from PySide6.QtCore import QCoreApplication

        env, bridge = ui_env
        # Wait for initialize() async bridge poll to attach UIManager.setupPopovers()
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if env.eval("Boolean(window.__tdrivePopoversReady)"):
                break
            QCoreApplication.processEvents()
            time.sleep(0.02)

        workspaces = []
        bridge.open_workspace_requested.connect(lambda name, payload: workspaces.append((name, payload)))

        # Prepare initial state on 'files' page and clear any modal/onboarding left open by earlier ui_env tests
        env.eval(
            "document.querySelectorAll('.modal-overlay, #onboarding-overlay').forEach(m => m.classList.add('hidden')); window.switchPage('files');"
        )
        QCoreApplication.processEvents()

        # Open settings overlay over a synthetic browser snapshot
        tiny_png = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
        ok = env.eval(f"window.openBrowserUtilityOverlay('settings', '{tiny_png}', 9)")
        assert ok is True
        opened = env.eval_json("""
            ({
                bodyHasClass: document.body.classList.contains('native-browser-overlay'),
                snapHidden: document.getElementById('browser-overlay-snapshot')?.classList.contains('hidden'),
                snapSrcSet: Boolean(document.getElementById('browser-overlay-snapshot-img')?.getAttribute('src')),
                settingsHidden: document.getElementById('settings-popover')?.classList.contains('hidden'),
                activeNavPage: document.querySelector('#nav-rail .nav-item.active')?.dataset?.page || '',
                appCurrentPage: AppState.currentPage,
                mainContentBorderLeft: getComputedStyle(document.querySelector('.main-content')).borderLeftWidth,
            })
        """)
        assert opened["bodyHasClass"] is True
        assert opened["snapHidden"] is False
        assert opened["snapSrcSet"] is True
        assert opened["settingsHidden"] is False
        assert opened["activeNavPage"] == "browser"
        assert opened["appCurrentPage"] == "files"
        assert opened["mainContentBorderLeft"] == "0px"

        # Verify window.SettingsHandler export & applyThemeFromNative syncs both root theme and #theme-select
        theme_sync = env.eval_json("""
            (() => {
                window.applyThemeFromNative('dark');
                const darkRoot = document.documentElement.getAttribute('data-theme');
                const darkSelect = document.getElementById('theme-select')?.value;
                window.applyThemeFromNative('light');
                return {
                    hasGlobalSettingsHandler: Boolean(window.SettingsHandler),
                    darkRoot,
                    darkSelect,
                    lightRoot: document.documentElement.getAttribute('data-theme'),
                };
            })()
        """)
        assert theme_sync["hasGlobalSettingsHandler"] is True
        assert theme_sync["darkRoot"] == "dark"
        assert theme_sync["darkSelect"] == "dark"
        assert theme_sync["lightRoot"] == "light"

        # Closing settings popover requests return to Browser while keeping backdrop visible until MainWindow swaps views
        env.eval("document.getElementById('settings-close-btn').click()")
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline and not workspaces:
            QCoreApplication.processEvents()
            time.sleep(0.02)
        assert ("browser", '{"url": ""}') in workspaces
        assert env.eval("document.body.classList.contains('native-browser-overlay')") is True

        # MainWindow triggers cleanupBrowserUtilityOverlay() right after switching stacked_widget back
        env.eval("window.cleanupBrowserUtilityOverlay()")
        closed = env.eval_json("""
            ({
                bodyHasClass: document.body.classList.contains('native-browser-overlay'),
                snapHidden: document.getElementById('browser-overlay-snapshot')?.classList.contains('hidden'),
                activeNavPage: document.querySelector('#nav-rail .nav-item.active')?.dataset?.page || '',
            })
        """)
        assert closed["bodyHasClass"] is False
        assert closed["snapHidden"] is True
        assert closed["activeNavPage"] == "files"

        # Switching to 'files' while overlay is active cleanly reveals #page-files without returning to Browser
        workspaces.clear()
        env.eval(f"window.openBrowserUtilityOverlay('help', '{tiny_png}', 10)")
        env.eval("window.switchPage('files')")
        QCoreApplication.processEvents()
        time.sleep(0.05)
        QCoreApplication.processEvents()
        assert workspaces == []
        after_nav = env.eval_json("""
            ({
                bodyHasClass: document.body.classList.contains('native-browser-overlay'),
                filesHidden: document.getElementById('page-files')?.classList.contains('hidden'),
                activeNavPage: document.querySelector('#nav-rail .nav-item.active')?.dataset?.page || '',
            })
        """)
        assert after_nav["bodyHasClass"] is False
        assert after_nav["filesHidden"] is False
        assert after_nav["activeNavPage"] == "files"
