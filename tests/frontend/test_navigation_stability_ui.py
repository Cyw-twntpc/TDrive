"""Phase 2 frontend stability regression tests (stale requests, null guards, prompt double-submit, cleanup)."""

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


class TestPhase2FrontendStability:
    def test_navigate_to_discards_stale_request_id_for_same_folder(self, js_env):
        res = js_env.eval_promise(
            """
            const origGetContents = ApiService.getFolderContents;
            const origSortRender = FileListHandler.sortAndRender;
            const origTreeCompare = FileTreeHandler.compareAndSwitch;
            const origStartProg = UIManager.startProgress;
            const origStopProg = UIManager.stopProgress;
            try {
                UIManager.startProgress = () => {};
                UIManager.stopProgress = () => {};
                FileTreeHandler.compareAndSwitch = () => {};
                FileListHandler.sortAndRender = () => {};

                AppState.folderTreeData = [
                    { id: 99, name: 'Recycle Bin', parent_id: null },
                    { id: 1, name: 'TDrive', parent_id: null },
                ];
                AppState.folderMap = new Map(AppState.folderTreeData.map(f => [f.id, f]));
                AppState.currentFolderId = 1;

                let resolvers = [];
                ApiService.getFolderContents = () => new Promise(r => resolvers.push(r));

                window.navigateTo(1);
                await new Promise(r => setTimeout(r, 15));
                window.navigateTo(1);

                // Resolve newest request first, then stale request
                resolvers[1]({ success: true, current_folder: { id: 1, name: 'TDrive', parent_id: null, path: [] }, folders: [], files: [{ id: 2, name: 'fresh.txt' }] });
                await Promise.resolve();
                resolvers[0]({ success: true, current_folder: { id: 1, name: 'TDrive', parent_id: null, path: [] }, folders: [], files: [{ id: 1, name: 'stale.txt' }] });
                await Promise.resolve();

                return {
                    files: AppState.currentFolderContents?.files?.map(f => f.name) || []
                };
            } finally {
                ApiService.getFolderContents = origGetContents;
                FileListHandler.sortAndRender = origSortRender;
                FileTreeHandler.compareAndSwitch = origTreeCompare;
                UIManager.startProgress = origStartProg;
                UIManager.stopProgress = origStopProg;
            }
            """
        )
        assert res["success"] is True, res.get("error")
        assert res["value"]["files"] == ["fresh.txt"]

    def test_ui_manager_null_guard_and_dockerfile_preview_spec(self, js_env):
        res = js_env.eval_promise(
            """
            const nullIcon = UIManager.getFileTypeIcon(null);
            const undefIcon = UIManager.getFileTypeIcon(undefined);
            const pptTile = UIManager.getFileTileClass('slides.pptx', false);
            const dockerSpec = FileListView._getFilePreviewEventSpec({ id: 7, name: 'Dockerfile' });
            return { nullIcon, undefIcon, pptTile, dockerEvent: dockerSpec ? dockerSpec[1] : null };
            """
        )
        assert res["success"] is True, res.get("error")
        val = res["value"]
        assert val["nullIcon"] == "fa-solid fa-file"
        assert val["undefIcon"] == "fa-solid fa-file"
        assert val["pptTile"] == "tile-doc"
        assert val["dockerEvent"] == "preview-text"

    def test_show_prompt_ignores_double_enter_while_validating(self, js_env):
        res = js_env.eval_promise(
            """
            let validatorCalls = 0;
            let resolveValidation = null;
            const p = UIModals.showPrompt('Rename', 'Name:', 'hello.txt', () => {
                validatorCalls++;
                return new Promise(r => { resolveValidation = r; });
            });
            const input = document.getElementById('prompt-input');
            input.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }));
            input.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }));
            resolveValidation({ success: true });
            const out = await p;
            return { validatorCalls, out };
            """
        )
        assert res["success"] is True, res.get("error")
        assert res["value"] == {"validatorCalls": 1, "out": "hello.txt"}

    def test_api_search_aborts_on_reset_and_action_controller_handles_reject(self, js_env):
        res = js_env.eval_promise(
            """
            const origSearchBridge = window.tdrive_bridge.search_db_items;
            const origStopProg = ActionController._uiManager.stopProgress;
            const origHandleErr = ActionController._uiManager.handleBackendError;
            try {
                // 1. searchDbItems aborts cleanly via resetPendingOperations
                window.tdrive_bridge.search_db_items = () => {};
                const searchPromise = ApiService.searchDbItems(1, 'query', () => {});
                ApiService.resetPendingOperations();
                const cancelledRes = await searchPromise;

                // 2. handleSearch stops progress and calls handleBackendError on bridge throw
                let stopped = false;
                let errCode = null;
                ActionController._uiManager.startProgress = () => {};
                ActionController._uiManager.stopProgress = () => { stopped = true; };
                ActionController._uiManager.handleBackendError = (e) => { errCode = e?.error_code; };
                window.tdrive_bridge.search_db_items = () => { throw new Error('boom'); };

                ActionController._appState.folderTreeData = [
                    { id: 99, name: 'Recycle Bin', parent_id: null },
                    { id: 1, name: 'TDrive', parent_id: null },
                ];
                ActionController.handleSearch('hello');
                await new Promise(r => setTimeout(r, 20));

                return { cancelledRes, stopped, errCode };
            } finally {
                window.tdrive_bridge.search_db_items = origSearchBridge;
                ActionController._uiManager.stopProgress = origStopProg;
                ActionController._uiManager.handleBackendError = origHandleErr;
                ActionController.exitSearchMode();
            }
            """
        )
        assert res["success"] is True, res.get("error")
        val = res["value"]
        assert val["cancelledRes"]["error_code"] == "CANCELLED"
        assert val["stopped"] is True
        assert val["errCode"] == "SEARCH_FAILED"
