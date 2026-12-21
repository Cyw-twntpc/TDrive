"""Phase 3 frontend performance regression tests (Schwartzian sort, virtual scroll cache, transfer summary memoization)."""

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


class TestPhase3FrontendPerformance:
    def test_schwartzian_sort_orders_accurately_with_linear_type_extraction(self, js_env):
        res = js_env.eval_promise(
            """
            const origUpdateDom = FileListView._updateFileListDOM;
            const origGetTypeDesc = UIManager.getFileTypeDescription;
            const origSort = { ...AppState.currentSort };
            const origContents = AppState.currentFolderContents;
            try {
                let captured = null;
                FileListView._updateFileListDOM = (data) => { captured = data; };

                let typeDescCalls = 0;
                UIManager.getFileTypeDescription = function(name, isFolder) {
                    typeDescCalls++;
                    return origGetTypeDesc.call(this, name, isFolder);
                };

                const exts = ['txt', 'pdf', 'jpg', 'mp4', 'zip', 'json'];
                const files = Array.from({ length: 48 }, (_, i) => ({
                    id: i + 1,
                    name: `file_${String(48 - i).padStart(2, '0')}.${exts[i % exts.length]}`,
                    raw_size: (48 - i) * 100,
                    modif_date: `2026-01-${String((i % 28) + 1).padStart(2, '0')} 10:00:00`,
                }));
                const folders = [
                    { id: 100, name: 'Zeta', folder_type: 'normal' },
                    { id: 101, name: '__TDRIVE_SHARED_ROOT__', folder_type: 'shared_root' },
                    { id: 102, name: 'Alpha', folder_type: 'normal' },
                ];
                AppState.currentFolderContents = { folders, files };

                AppState.currentSort = { key: 'type', order: 'asc' };
                FileListHandler.sortAndRender(AppState);
                const callsOnType = typeDescCalls;
                const folderIds = captured.folders.map(f => f.id);

                AppState.currentSort = { key: 'size', order: 'desc' };
                FileListHandler.sortAndRender(AppState);
                const topSizes = captured.files.slice(0, 3).map(f => f.raw_size);

                return {
                    callsOnType,
                    totalItems: files.length + folders.length,
                    sharedPinnedFirst: folderIds[0] === 101,
                    topSizes,
                    hljsLoaded: typeof hljs !== 'undefined',
                };
            } finally {
                FileListView._updateFileListDOM = origUpdateDom;
                UIManager.getFileTypeDescription = origGetTypeDesc;
                AppState.currentSort = origSort;
                AppState.currentFolderContents = origContents;
            }
            """
        )
        assert res["success"] is True, res.get("error")
        val = res["value"]
        # Decorator calls getFileTypeDescription at most once per item (48 + 3 = 51 vs ~300+ in O(N log N))
        assert val["callsOnType"] <= val["totalItems"]
        assert val["sharedPinnedFirst"] is True
        assert val["topSizes"] == [4800, 4700, 4600]
        assert val["hljsLoaded"] is True

    def test_virtual_scroll_caches_measured_mode_and_transfer_summary_memoizes(self, js_env):
        res = js_env.eval_promise(
            """
            // 1. Virtual scroll caches measuredMode across consecutive renders
            FileListView._virtualScroll.measuredMode = null;
            const list = Array.from({ length: 120 }, (_, i) => ({
                id: i + 1,
                name: `item_${i}.txt`,
                raw_size: 10,
                modif_date: '2026/01/01',
            }));
            FileListView._updateFileListDOM({ folders: [], files: list }, AppState);
            const firstMode = FileListView._virtualScroll.measuredMode;
            FileListView._renderVirtualWindow(true);
            const secondMode = FileListView._virtualScroll.measuredMode;
            FileListView._updateFileListDOM({ folders: [], files: [] }, AppState);

            // 2. TransferView memoizes identical summary panel states
            TransferModel.uploads.clear();
            TransferModel.downloads.clear();
            TransferModel.uploads.set('u1', {
                id: 'u1',
                name: 'big.bin',
                size: 1000,
                progress: 200,
                speed: 100,
                status: 'transferring',
            });
            TransferView._lastSummarySig = null;
            TransferView.updateSummaryPanel();
            const sig1 = TransferView._lastSummarySig;
            const badgeEl = document.getElementById('rail-transfer-badge');
            badgeEl.dataset.sentinel = 'keep';
            // Same state & speed but updated progress -> signature unchanged, panel class/badge untouched
            TransferModel.uploads.get('u1').progress = 400;
            TransferView.updateSummaryPanel();
            const sig2 = TransferView._lastSummarySig;
            const keptSentinel = badgeEl.dataset.sentinel;
            delete badgeEl.dataset.sentinel;
            TransferModel.uploads.clear();
            TransferView.setPanelToReadyState();

            return { firstMode, secondMode, sig1, sig2, keptSentinel };
            """
        )
        assert res["success"] is True, res.get("error")
        val = res["value"]
        assert val["firstMode"] == val["secondMode"]
        assert val["sig1"] is not None and val["sig1"] == val["sig2"]
        assert val["keptSentinel"] == "keep"
