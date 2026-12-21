"""Phase 1 frontend security and reliability tests (XSS prevention, MoveModal cleanup, Details HTTP thumbs)."""

import asyncio
import gc
import os
import threading
import pytest
from PySide6.QtCore import QCoreApplication, QEventLoop, QTimer, QUrl
from PySide6.QtWebChannel import QWebChannel
from PySide6.QtWebEngineCore import QWebEnginePage

from core_app.presentation.web_bridge.api_bridge import Bridge
from core_app.presentation.web_bridge.app_service import TDriveService
from tests.frontend.test_js_behavior import JSEnv


@pytest.fixture(scope="module")
def js_env(qapp):
    loop = asyncio.new_event_loop()
    t = threading.Thread(target=loop.run_forever, daemon=True)
    t.start()

    _orig_new_event_loop = asyncio.new_event_loop
    _created_loops: list = []

    def _tracking_new_event_loop(*args, **kwargs):
        created = _orig_new_event_loop(*args, **kwargs)
        _created_loops.append(created)
        return created

    asyncio.new_event_loop = _tracking_new_event_loop
    try:
        service = TDriveService(loop=loop)
    finally:
        asyncio.new_event_loop = _orig_new_event_loop
    for orphan in _created_loops:
        if orphan is not loop and not orphan.is_closed():
            orphan.close()
    _created_loops.clear()

    bridge = Bridge(tdrive_service=service, loop=loop)
    channel_main = QWebChannel()
    channel_main.registerObject("tdrive_bridge", bridge)
    page_main = QWebEnginePage()
    page_main.setWebChannel(channel_main)

    html_main_path = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "web", "index.html")).replace(
        "\\", "/"
    )
    loop_load = QEventLoop()
    page_main.loadFinished.connect(lambda _ok: loop_load.quit())
    page_main.setUrl(QUrl.fromLocalFile(html_main_path))

    timer = QTimer()
    timer.setSingleShot(True)
    timer.timeout.connect(loop_load.quit)
    timer.start(5000)
    loop_load.exec()

    env = JSEnv(page_main)
    loop_wait = QEventLoop()

    def check():
        QCoreApplication.processEvents()
        if env.eval("Boolean(window.tdrive_bridge)"):
            loop_wait.quit()
        else:
            QTimer.singleShot(100, check)

    check()
    timer_w = QTimer()
    timer_w.setSingleShot(True)
    timer_w.timeout.connect(loop_wait.quit)
    timer_w.start(5000)
    loop_wait.exec()

    yield env

    try:
        if hasattr(service, "_file_service") and getattr(service._file_service, "defrag_worker", None):
            service._file_service.defrag_worker.stop()
        if hasattr(service, "db_handler") and getattr(service.db_handler, "sync_manager", None):
            service.db_handler.sync_manager.stop()

        async def _cleanup_loop():
            if service._shared_state:
                pending_tasks = [
                    task for task in list(getattr(service._shared_state, "background_tasks", [])) if not task.done()
                ]
                for task in pending_tasks:
                    task.cancel()
                if pending_tasks:
                    await asyncio.gather(*pending_tasks, return_exceptions=True)
            await service.close()

        asyncio.run_coroutine_threadsafe(_cleanup_loop(), loop).result(timeout=2)
    except Exception:
        pass
    loop.call_soon_threadsafe(loop.stop)
    t.join(timeout=3)
    try:
        channel_main.deregisterObject(bridge)
        page_main.setWebChannel(None)
        QCoreApplication.processEvents()
        page_main.deleteLater()
        channel_main.deleteLater()
        QCoreApplication.processEvents()
    except Exception:
        pass
    if not loop.is_closed():
        loop.close()
    del env, page_main, channel_main, bridge
    QCoreApplication.processEvents()
    gc.collect()


class TestPhase1FrontendSecurityAndReliability:
    def test_modals_use_text_content_by_default_and_require_allow_html(self, js_env):
        res = js_env.eval_promise(
            """
            window.__xssFired = false;
            const p1 = UIModals.showAlert('Title', '<img src=x onerror="window.__xssFired=true">');
            const alertEl = document.getElementById('alert-message');
            const alertImgCountDefault = alertEl.querySelectorAll('img').length;
            const alertTextDefault = alertEl.textContent;
            document.getElementById('alert-ok-btn').click();
            await p1;

            const p2 = UIModals.showConfirm('Confirm', '<b data-x=1>Bold</b><img src=x onerror="window.__xssFired=true">');
            const confirmEl = document.getElementById('confirm-message');
            const confirmChildrenDefault = confirmEl.children.length;
            document.getElementById('confirm-cancel-btn').click();
            await p2;

            const p3 = UIModals.showConfirm('ConfirmHtml', '<b>SafeTrusted</b>', 'btn-danger', { allowHtml: true });
            const confirmHasBoldOptIn = Boolean(document.getElementById('confirm-message').querySelector('b'));
            document.getElementById('confirm-ok-btn').click();
            const ok = await p3;

            return {
                xssFired: Boolean(window.__xssFired),
                alertImgCountDefault,
                alertTextDefault,
                confirmChildrenDefault,
                confirmHasBoldOptIn,
                ok,
            };
            """
        )
        assert res["success"] is True, res.get("error")
        val = res["value"]
        assert val["xssFired"] is False
        assert val["alertImgCountDefault"] == 0
        assert "<img" in val["alertTextDefault"]
        assert val["confirmChildrenDefault"] == 0
        assert val["confirmHasBoldOptIn"] is True
        assert val["ok"] is True

    def test_file_list_and_details_escape_malicious_extension_and_support_http_thumb(self, js_env):
        res = js_env.eval_promise(
            """
            window.__xssExtFired = false;
            const evilItem = {
                id: 9991,
                type: 'file',
                name: 'readme.<img src=x onerror=xss()>',
                size: '12 B',
                raw_size: 12,
                modif_date: '2026/01/01',
                parent_id: 1,
            };
            AppState.folderMap = new Map([[1, { id: 1, name: 'TDrive', parent_id: null }]]);
            AppState.currentFolderId = 1;
            AppState.currentThumbnails = { 9991: 'http://127.0.0.1:45678/thumb/9991?token=abc' };
            AppState.selectedItems = [evilItem];

            const rowEl = FileListView._createItemElement(evilItem, false, AppState);
            const rowImgs = rowEl.querySelectorAll('.file-item-col.type img').length;
            const rowTypeText = rowEl.querySelector('.file-item-col.type').textContent;

            // Prevent background RPC noise in modal
            const origGetDetails = ApiService.getFileExtendedDetails;
            ApiService.getFileExtendedDetails = async () => ({ success: true, metadata: {} });
            try {
                ActionView.showDetailsModal(AppState, UIModals);
                const msgEl = document.getElementById('alert-message');
                const detailImgs = Array.from(msgEl.querySelectorAll('img')).map(img => img.getAttribute('src'));
                document.getElementById('alert-ok-btn').click();
                return {
                    xssExtFired: Boolean(window.__xssExtFired),
                    rowImgs,
                    rowTypeText,
                    detailImgs,
                };
            } finally {
                ApiService.getFileExtendedDetails = origGetDetails;
                AppState.selectedItems = [];
                AppState.currentThumbnails = {};
            }
            """
        )
        assert res["success"] is True, res.get("error")
        val = res["value"]
        assert val["xssExtFired"] is False
        assert val["rowImgs"] == 0
        assert "<IMG" in val["rowTypeText"].upper()
        # Only the valid hero thumbnail img should be present, with raw http:// URL (not data:image/jpeg;base64,http://...)
        assert val["detailImgs"] == ["http://127.0.0.1:45678/thumb/9991?token=abc"]

    def test_show_move_modal_does_not_leak_listeners_across_opens(self, js_env):
        res = js_env.eval_promise(
            """
            const nodes = [
                { id: 1, name: 'TDrive', parent_id: null },
                { id: 2, name: 'FolderA', parent_id: 1 },
                { id: 3, name: 'FolderB', parent_id: 1 },
            ];
            const folderMap = new Map(nodes.map(n => [n.id, n]));
            const appState = {
                folderMap,
                folderTreeData: nodes,
                currentFolderId: 1,
                selectedItems: [{ id: 99, type: 'file', name: 'x.txt' }],
                isSearching: false,
            };
            let calls = [];

            // Open and cancel twice
            for (const keyCancel of ['btn', 'esc']) {
                const p = ActionView.showMoveModal(
                    appState,
                    UIManager,
                    UIModals,
                    (targetId) => { calls.push('leaked_' + targetId); }
                );
                document.querySelector('#move-tree-container .tree-content[data-id="2"]').click();
                if (keyCancel === 'btn') {
                    document.getElementById('move-cancel-btn').click();
                } else {
                    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true }));
                }
                await p;
            }

            // Open a 3rd time, select FolderB (3), and confirm
            const p3 = ActionView.showMoveModal(
                appState,
                UIManager,
                UIModals,
                async (targetId) => { calls.push(targetId); }
            );
            document.querySelector('#move-tree-container .tree-content[data-id="3"]').click();
            document.getElementById('move-confirm-btn').click();
            await p3;

            return { calls };
            """
        )
        assert res["success"] is True, res.get("error")
        assert res["value"]["calls"] == [3]
