"""
Behavioral tests for JS modules: ActionModel, TransferModel, TrashModel,
GalleryHandler, SettingsHandler, and misc modules.

Extends the existence-only tests in test_js_modules.py with actual logic verification.
"""

import os
import gc
import asyncio
import json
import threading
import pytest
from PySide6.QtCore import QUrl, QEventLoop, QTimer, QCoreApplication
from PySide6.QtWebEngineCore import QWebEnginePage
from PySide6.QtWebChannel import QWebChannel

from core_app.presentation.web_bridge.api_bridge import Bridge
from core_app.presentation.web_bridge.app_service import TDriveService


# ─── JSEnv Helper (same as test_js_modules.py) ────────────────────────────────


class JSEnv:
    def __init__(self, page: QWebEnginePage):
        self.page = page

    def eval(self, script: str, timeout_ms: int = 5000):
        result = {"val": None}
        loop = QEventLoop()

        def cb(res):
            result["val"] = res
            loop.quit()

        self.page.runJavaScript(script, cb)
        timer = QTimer()
        timer.setSingleShot(True)
        timer.timeout.connect(loop.quit)
        timer.start(timeout_ms)
        loop.exec()
        return result["val"]

    def eval_json(self, script: str, timeout_ms: int = 5000):
        """Evaluate JS and parse the result as JSON (for complex return values)."""
        return self.eval_promise(f"JSON.stringify((function() {{ {script} }})())", timeout_ms)

    def eval_promise(self, script: str, timeout_ms: int = 5000):
        self.eval("window.__eval_done = false; window.__eval_result = null;")
        wrapped = f"""
        (async function() {{
            try {{
                const res = await (async () => {{ {script} }})();
                window.__eval_result = JSON.stringify({{ success: true, value: res !== undefined ? res : null }});
            }} catch (err) {{
                window.__eval_result = JSON.stringify({{ success: false, error: err ? (err.message || String(err)) : "Unknown error" }});
            }} finally {{
                window.__eval_done = true;
            }}
        }})()
        """
        self.page.runJavaScript(wrapped)

        loop = QEventLoop()

        def check():
            QCoreApplication.processEvents()

            def on_done(is_done):
                if is_done:
                    loop.quit()

            self.page.runJavaScript("Boolean(window.__eval_done)", on_done)

        timer_poll = QTimer()
        timer_poll.timeout.connect(check)
        timer_poll.start(30)

        timer_timeout = QTimer()
        timer_timeout.setSingleShot(True)
        timer_timeout.timeout.connect(loop.quit)
        timer_timeout.start(timeout_ms)

        loop.exec()
        timer_poll.stop()

        res_holder = {"val": None}
        loop_get = QEventLoop()
        self.page.runJavaScript("window.__eval_result", lambda val: (res_holder.update({"val": val}), loop_get.quit()))
        loop_get.exec()

        raw_res = res_holder["val"]
        if not raw_res:
            return {"success": False, "error": "Timeout waiting for JS execution"}
        try:
            return json.loads(raw_res)
        except Exception as e:
            return {"success": False, "error": f"JSON parse error: {e}"}


@pytest.fixture(scope="module")
def js_env(qapp):
    loop = asyncio.new_event_loop()
    t = threading.Thread(target=loop.run_forever, daemon=True)
    t.start()

    _orig_new_event_loop = asyncio.new_event_loop
    _created_loops: list = []

    def _tracking_new_event_loop(*args, **kwargs):
        new_loop = _orig_new_event_loop(*args, **kwargs)
        _created_loops.append(new_loop)
        return new_loop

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
    page_main.loadFinished.connect(lambda ok: loop_load.quit())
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
        page_main.setWebChannel(None)
        channel_main.deregisterObject(bridge)
        page_main.deleteLater()
        channel_main.deleteLater()
        QCoreApplication.processEvents()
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
    if not loop.is_closed():
        loop.close()
    del env, page_main, channel_main, bridge
    QCoreApplication.processEvents()
    gc.collect()


# ══════════════════════════════════════════════════════════════════════════════
# 1. ActionModel — pure logic, no bridge
# ══════════════════════════════════════════════════════════════════════════════


class TestActionController:
    def test_isValidMove_empty_items(self, js_env):
        assert js_env.eval("ActionController.isValidMove([], 1)") is False
        assert js_env.eval("ActionController.isValidMove(null, 1)") is False

    def test_isValidMove_self_move(self, js_env):
        """Moving a folder into itself should return false."""
        js_env.eval("""
            window._testFolderMap = new Map([
                [5, { id: 5, parent_id: 1 }]
            ]);
            ActionController._appState = { folderMap: window._testFolderMap };
        """)
        assert js_env.eval("ActionController.isValidMove([{id:5, type:'folder'}], 5)") is False

    def test_isValidMove_file_to_folder(self, js_env):
        """Moving a file to any folder should return true."""
        js_env.eval("""
            window._testFolderMap = new Map([
                [1, { id: 1, parent_id: 0 }]
            ]);
            ActionController._appState = { folderMap: window._testFolderMap };
        """)
        assert js_env.eval("ActionController.isValidMove([{id:10, type:'file'}], 1)") is True

    def test_isValidMove_circular_parent(self, js_env):
        """Moving a parent folder into its own child should be detected as circular."""
        js_env.eval("""
            window._testFolderMap = new Map([
                [1, { id: 1, parent_id: 0 }],
                [2, { id: 2, parent_id: 1 }],
                [3, { id: 3, parent_id: 2 }]
            ]);
            ActionController._appState = { folderMap: window._testFolderMap };
        """)
        # folder 1 is ancestor of 3 → moving 1 into 3 is circular
        assert js_env.eval("ActionController.isValidMove([{id:1, type:'folder'}], 3)") is False

    def test_isValidMove_normal(self, js_env):
        """Moving a folder to an unrelated folder should return true."""
        js_env.eval("""
            window._testFolderMap = new Map([
                [1, { id: 1, parent_id: 0 }],
                [2, { id: 2, parent_id: 0 }]
            ]);
            ActionController._appState = { folderMap: window._testFolderMap };
        """)
        assert js_env.eval("ActionController.isValidMove([{id:1, type:'folder'}], 2)") is True


# ══════════════════════════════════════════════════════════════════════════════
# 2. TransferModel — state machine
# ══════════════════════════════════════════════════════════════════════════════


class TestTransferModel:
    def _setup_mocks(self, js_env):
        """Inject minimal mocks for TransferManager/TransferView dependencies."""
        js_env.eval("""
            window._origTransferManager = window.TransferManager;
            window._origTransferView = window.TransferView;

            window.TransferManager = {
                startUpdater: function() {},
                tick: function() {},
                AppState: { currentPage: 'transfer' },
                ApiService: { removeTransferHistory: function() {} },
                UIManager: { formatBytes: function(b) { return b + ' B'; }, handleBackendError: function() {} }
            };
            window.TransferView = {
                _showCompletedState: false,
                _completedListDirty: false,
                currentTab: 'completed',
                renderDashboard: function() {},
                renderTaskCard: function() {},
                updateSummaryPanel: function() {},
                _renderCompletedList: function() {},
                _getCloudPath: function() { return '/root'; }
            };
        """)

    def _restore_mocks(self, js_env):
        js_env.eval("""
            window.TransferManager = window._origTransferManager;
            window.TransferView = window._origTransferView;
        """)

    def test_findTask_in_uploads(self, js_env):
        self._setup_mocks(js_env)
        js_env.eval("""
            TransferModel.uploads.clear();
            TransferModel.downloads.clear();
            TransferModel.uploads.set('t1', {id:'t1', name:'test.txt', size:100});
        """)
        res = js_env.eval("TransferModel.findTask('t1')")
        assert res is not None
        name = js_env.eval("TransferModel.findTask('t1').task.name")
        assert name == "test.txt"
        self._restore_mocks(js_env)

    def test_findTask_in_downloads(self, js_env):
        self._setup_mocks(js_env)
        js_env.eval("""
            TransferModel.uploads.clear();
            TransferModel.downloads.clear();
            TransferModel.downloads.set('d1', {id:'d1', name:'file.pdf', size:200});
        """)
        res = js_env.eval("TransferModel.findTask('d1')")
        assert res is not None
        name = js_env.eval("TransferModel.findTask('d1').task.name")
        assert name == "file.pdf"
        self._restore_mocks(js_env)

    def test_findTask_not_found(self, js_env):
        self._setup_mocks(js_env)
        js_env.eval("""
            TransferModel.uploads.clear();
            TransferModel.downloads.clear();
        """)
        res = js_env.eval("TransferModel.findTask('nonexistent')")
        assert res is None or res == ""
        self._restore_mocks(js_env)

    def test_addUpload_dedup(self, js_env):
        self._setup_mocks(js_env)
        js_env.eval("""
            TransferModel.uploads.clear();
            TransferModel.uploads.set('u1', {id:'u1', name:'exists.txt'});
            TransferModel.addUpload({task_id:'u1', name:'exists.txt', size:10, localPath:'/tmp/exists.txt', parentFolderId:0});
        """)
        # Should not duplicate
        size = js_env.eval("TransferModel.uploads.size")
        assert size == 1
        self._restore_mocks(js_env)

    def test_updateTask_delta_progress(self, js_env):
        self._setup_mocks(js_env)
        js_env.eval("""
            TransferModel.uploads.clear();
            TransferModel.downloads.clear();
            TransferModel.uploads.set('u2', {id:'u2', name:'big.zip', size:1000, progress:0, status:'transferring',
                feedbackShown:false, alertShown:false, type:'upload'});
        """)
        js_env.eval("TransferModel.updateTask({id:'u2', delta:500})")
        progress = js_env.eval("TransferModel.uploads.get('u2').progress")
        assert progress == 500

        # Delta beyond size should clamp
        js_env.eval("TransferModel.updateTask({id:'u2', delta:9999})")
        progress = js_env.eval("TransferModel.uploads.get('u2').progress")
        assert progress == 1000
        self._restore_mocks(js_env)

    def test_updateTask_status_change(self, js_env):
        self._setup_mocks(js_env)
        js_env.eval("""
            TransferModel.uploads.clear();
            TransferModel.downloads.clear();
            TransferModel.uploads.set('u3', {id:'u3', name:'done.txt', size:100, progress:100,
                status:'transferring', feedbackShown:false, alertShown:false, type:'upload'});
        """)
        js_env.eval("TransferModel.updateTask({id:'u3', status:'completed'})")
        status = js_env.eval("TransferModel.uploads.get('u3').status")
        assert status == "completed"
        dirty = js_env.eval("TransferView._completedListDirty")
        assert dirty is True
        self._restore_mocks(js_env)

    def test_restoreTasks_normalizes_queued_and_pending_to_paused(self, js_env):
        self._setup_mocks(js_env)
        js_env.eval("""
            TransferModel.uploads.clear();
            TransferModel.downloads.clear();
            TransferModel.restoreTasks({
                'rq1': {task_id:'rq1', type:'upload', status:'queued', total_size:100, file_path:'C:/v1.mp4', created_at:1},
                'rq2': {task_id:'rq2', type:'upload', status:'pending', total_size:100, file_path:'C:/v2.mp4', created_at:1},
                'rq3': {task_id:'rq3', type:'upload', status:'transferring', total_size:100, file_path:'C:/v3.mp4', created_at:1},
                'rq4': {task_id:'rq4', type:'upload', status:'failed', total_size:100, file_path:'C:/v4.mp4', created_at:1}
            }, 'upload');
        """)
        assert js_env.eval("TransferModel.uploads.get('rq1').status") == "paused"
        assert js_env.eval("TransferModel.uploads.get('rq2').status") == "paused"
        assert js_env.eval("TransferModel.uploads.get('rq3').status") == "paused"
        assert js_env.eval("TransferModel.uploads.get('rq4').status") == "failed"
        self._restore_mocks(js_env)

    def test_updateTask_promotes_queued_to_transferring_on_progress(self, js_env):
        self._setup_mocks(js_env)
        js_env.eval("""
            TransferModel.uploads.clear();
            TransferModel.downloads.clear();
            TransferModel.uploads.set('qp1', {id:'qp1', name:'vid.mp4', size:1000, progress:0, status:'queued',
                feedbackShown:false, alertShown:false, type:'upload'});
        """)
        js_env.eval("TransferModel.updateTask({id:'qp1', delta:250, speed:125})")
        assert js_env.eval("TransferModel.uploads.get('qp1').status") == "transferring"
        assert js_env.eval("TransferModel.uploads.get('qp1').progress") == 250
        self._restore_mocks(js_env)


# ══════════════════════════════════════════════════════════════════════════════
# 3. TrashModel — async confirmation flow
# ══════════════════════════════════════════════════════════════════════════════


class TestTrashActions:
    def _setup_mocks(self, js_env):
        js_env.eval("""
            window._trashApiCalls = [];
            window._trashConfirmResult = true;
            window._trashLoaded = false;

            // Mock methods on existing objects (const bindings are lexical, not window props)
            window._origRestoreItems = ApiService.restoreItems;
            window._origDeleteItemsPermanently = ApiService.deleteItemsPermanently;
            window._origStartProgress = UIManager.startProgress;
            window._origStopProgress = UIManager.stopProgress;
            window._origSetInteractionLock = UIManager.setInteractionLock;
            window._origHandleBackendError = UIManager.handleBackendError;
            window._origShowConfirm = UIModals.showConfirm;
            window._origLoadTrashItems = TrashHandler.loadTrashItems;

            ApiService.restoreItems = function(items) {
                window._trashApiCalls.push({method:'restore', items:items});
                return Promise.resolve({success:true});
            };
            ApiService.deleteItemsPermanently = function(items) {
                window._trashApiCalls.push({method:'delete', items:items});
                return Promise.resolve({success:true});
            };
            UIManager.startProgress = function() {};
            UIManager.stopProgress = function() {};
            UIManager.setInteractionLock = function() {};
            UIManager.handleBackendError = function(e) { window._trashLastError = e; };
            UIModals.showConfirm = function() { return Promise.resolve(window._trashConfirmResult); };
            TrashHandler.loadTrashItems = function() { window._trashLoaded = true; };
        """)

    def _restore_mocks(self, js_env):
        js_env.eval("""
            ApiService.restoreItems = window._origRestoreItems;
            ApiService.deleteItemsPermanently = window._origDeleteItemsPermanently;
            UIManager.startProgress = window._origStartProgress;
            UIManager.stopProgress = window._origStopProgress;
            UIManager.setInteractionLock = window._origSetInteractionLock;
            UIManager.handleBackendError = window._origHandleBackendError;
            UIModals.showConfirm = window._origShowConfirm;
            TrashHandler.loadTrashItems = window._origLoadTrashItems;
        """)

    def test_restoreItem_success(self, js_env):
        self._setup_mocks(js_env)
        js_env.eval("window._trashApiCalls = []; window._trashLoaded = false;")
        mock_ok = js_env.eval("typeof ApiService.restoreItems")
        assert mock_ok == "function", f"Mock not applied: {mock_ok}"
        res = js_env.eval_promise("await TrashHandler.restoreItem({id:1, type:'file'})")
        assert res["success"] is True
        calls_raw = js_env.eval("JSON.stringify(window._trashApiCalls)")
        calls = json.loads(calls_raw) if calls_raw else []
        assert len(calls) == 1
        assert calls[0]["method"] == "restore"
        assert js_env.eval("window._trashLoaded") is True
        self._restore_mocks(js_env)

    def test_deleteItem_cancelled(self, js_env):
        self._setup_mocks(js_env)
        js_env.eval("window._trashApiCalls = []; window._trashConfirmResult = false;")
        js_env.eval_promise("await TrashHandler.deleteItemPermanently({id:2, type:'file', name:'secret.txt'})")
        calls_raw = js_env.eval("JSON.stringify(window._trashApiCalls)")
        calls = json.loads(calls_raw) if calls_raw else []
        assert len(calls) == 0
        self._restore_mocks(js_env)

    def test_restoreItem_failure(self, js_env):
        self._setup_mocks(js_env)
        js_env.eval("""
            window._trashApiCalls = [];
            window._trashLastError = null;
            ApiService.restoreItems = function() { return Promise.resolve({success:false, error_code:'DB_READ_FAILED'}); };
        """)
        js_env.eval_promise("await TrashHandler.restoreItem({id:3, type:'file'})")
        assert js_env.eval("window._trashLastError") is not None
        self._restore_mocks(js_env)


# ══════════════════════════════════════════════════════════════════════════════
# 4. GalleryHandler — image filtering & navigation
# ══════════════════════════════════════════════════════════════════════════════


class TestGalleryHandler:
    def _setup_gallery(self, js_env):
        """Set up minimal DOM and AppState for gallery testing."""
        js_env.eval("""
            // Ensure gallery DOM elements exist
            if (!document.getElementById('gallery-modal')) {
                const html = `
                <div id="gallery-modal" class="hidden">
                    <img id="gallery-image" />
                    <span id="gallery-filename"></span>
                    <button id="gallery-close-btn"></button>
                    <button id="gallery-prev-btn"></button>
                    <button id="gallery-next-btn"></button>
                    <div id="gallery-spinner" class="hidden"></div>
                    <div id="gallery-filmstrip"></div>
                </div>`;
                document.body.insertAdjacentHTML('beforeend', html);
            }
            GalleryHandler.init();

            AppState.currentFolderContents = {
                files: [
                    {id:1, name:'photo.jpg', type:'file', raw_size:1000, modif_date:'2026-01-01'},
                    {id:2, name:'doc.pdf', type:'file', raw_size:500, modif_date:'2026-01-02'},
                    {id:3, name:'banner.png', type:'file', raw_size:2000, modif_date:'2026-01-03'},
                    {id:4, name:'icon.gif', type:'file', raw_size:300, modif_date:'2026-01-04'},
                    {id:5, name:'logo.webp', type:'file', raw_size:800, modif_date:'2026-01-05'},
                    {id:6, name:'archive.zip', type:'file', raw_size:5000, modif_date:'2026-01-06'},
                ]
            };
            AppState.currentSort = {key:'name', order:'asc'};
            AppState.currentThumbnails = {};

            window._origGetPreview = ApiService.getPreview;
            ApiService.getPreview = function(id) { return Promise.resolve({success:true, preview:'base64data'}); };
        """)

    def _teardown_gallery(self, js_env):
        js_env.eval("""
            ApiService.getPreview = window._origGetPreview;
            GalleryHandler.close();
        """)

    def test_openGallery_filters_images(self, js_env):
        self._setup_gallery(js_env)
        js_env.eval("GalleryHandler.openGallery(1);")
        count = js_env.eval("GalleryHandler.currentImages.length")
        assert count == 4  # jpg, png, gif, webp (not pdf, zip)
        self._teardown_gallery(js_env)

    def test_nav_wrap_around(self, js_env):
        self._setup_gallery(js_env)
        js_env.eval("GalleryHandler.openGallery(1);")
        total = js_env.eval("GalleryHandler.currentImages.length")
        js_env.eval("GalleryHandler.currentIndex = 0;")
        # Mock showImage to avoid async ApiService call, then restore it
        js_env.eval(
            "window._origGalleryShowImage = GalleryHandler.showImage; GalleryHandler.showImage = function(idx) { this.currentIndex = idx; };"
        )
        try:
            js_env.eval("GalleryHandler.nav(1);")  # forward from 0 → 1
            assert js_env.eval("GalleryHandler.currentIndex") == 1
            # Forward from last → 0
            js_env.eval(f"GalleryHandler.currentIndex = {total - 1};")
            js_env.eval("GalleryHandler.nav(1);")
            assert js_env.eval("GalleryHandler.currentIndex") == 0
            # Backward from 0 → last
            js_env.eval("GalleryHandler.nav(-1);")
            assert js_env.eval("GalleryHandler.currentIndex") == total - 1
        finally:
            js_env.eval("GalleryHandler.showImage = window._origGalleryShowImage;")
        self._teardown_gallery(js_env)

    def test_openGallery_no_images(self, js_env):
        self._setup_gallery(js_env)
        js_env.eval("""
            AppState.currentFolderContents = { files: [
                {id:10, name:'doc.pdf', type:'file'},
                {id:11, name:'data.zip', type:'file'}
            ]};
            GalleryHandler.currentImages = [];
        """)
        js_env.eval("GalleryHandler.openGallery(10);")
        assert js_env.eval("GalleryHandler.currentImages.length") == 0
        self._teardown_gallery(js_env)

    def test_openGallery_sorts_by_name(self, js_env):
        self._setup_gallery(js_env)
        js_env.eval("AppState.currentSort = {key:'name', order:'asc'};")
        js_env.eval("GalleryHandler.openGallery(1);")
        names_raw = js_env.eval("JSON.stringify(GalleryHandler.currentImages.map(f => f.name))")
        names = json.loads(names_raw) if names_raw else []
        assert names == sorted(names)
        self._teardown_gallery(js_env)

    def test_image_preview_extensions_aligned_with_gallery(self, js_env):
        self._setup_gallery(js_env)
        exts_raw = js_env.eval("JSON.stringify(FileListView.PREVIEW_EXTENSIONS.image)")
        exts = json.loads(exts_raw) if exts_raw else []
        for expected in ("jpg", "jpeg", "png", "gif", "webp", "bmp", "ico", "tiff", "tif", "jfif"):
            assert expected in exts
        js_env.eval("""
            AppState.currentFolderContents = {
                folders: [],
                files: [
                    {id: 101, name: 'photo.tif', modif_date: '2026-01-01', raw_size: 10},
                    {id: 102, name: 'scan.jfif', modif_date: '2026-01-01', raw_size: 10}
                ]
            };
            AppState.currentSort = {key: 'name', order: 'asc'};
            GalleryHandler.openGallery(101);
        """)
        names_raw = js_env.eval("JSON.stringify(GalleryHandler.currentImages.map(i => i.name))")
        names = json.loads(names_raw) if names_raw else []
        js_env.eval("GalleryHandler.close();")
        self._teardown_gallery(js_env)
        assert names == ["photo.tif", "scan.jfif"]

    def test_preloadImages_deduplicates_and_skips_current(self, js_env):
        self._setup_gallery(js_env)
        counts = js_env.eval("""
            (() => {
                const calls = [];
                ApiService.getPreview = (id) => { calls.push(id); return Promise.resolve({success: true, preview: 'x'}); };

                GalleryHandler.currentImages = [{id: 1, name: 'a.jpg'}];
                GalleryHandler.preloadImages(0);
                const oneImg = calls.slice();

                calls.length = 0;
                GalleryHandler.currentImages = [{id: 1, name: 'a.jpg'}, {id: 2, name: 'b.png'}];
                GalleryHandler.preloadImages(0);
                const twoImgs = calls.slice();

                calls.length = 0;
                GalleryHandler.currentImages = [{id: 1, name: 'a.jpg'}, {id: 2, name: 'b.png'}, {id: 3, name: 'c.webp'}];
                GalleryHandler.preloadImages(0);
                const threeImgs = calls.slice();

                return JSON.stringify({ oneImg, twoImgs, threeImgs });
            })()
        """)
        parsed = json.loads(counts)
        assert parsed["oneImg"] == []
        assert parsed["twoImgs"] == [2]
        assert parsed["threeImgs"] == [2, 3]
        self._teardown_gallery(js_env)

    def test_showImage_ignores_stale_slow_response(self, js_env):
        self._setup_gallery(js_env)
        res = js_env.eval_promise("""
            const slowResolvers = [];
            ApiService.getPreview = (id) => {
                if (id === 1) {
                    return new Promise((resolve) => { slowResolvers.push(resolve); });
                }
                return Promise.resolve({ success: true, preview: 'FAST_IMG_3' });
            };
            GalleryHandler.currentImages = [
                { id: 1, name: 'slow.jpg' },
                { id: 3, name: 'fast.png' }
            ];
            GalleryHandler.modal.classList.remove('hidden');
            GalleryHandler.renderFilmstrip();

            const pSlow = GalleryHandler.showImage(0);
            const pFast = GalleryHandler.showImage(1);
            await pFast;
            slowResolvers.forEach(r => r({ success: true, preview: 'SLOW_IMG_1' }));
            await pSlow;

            return {
                filename: GalleryHandler.filenameEl.textContent,
                src: GalleryHandler.imageEl.src
            };
        """)
        assert res["success"] is True, res
        assert res["value"]["filename"] == "fast.png"
        assert res["value"]["src"].startswith("data:image/png;base64,FAST_IMG_3")
        self._teardown_gallery(js_env)

    def test_document_handler_ignores_stale_response_on_switch_or_close(self, js_env):
        res = js_env.eval_promise("""
            const origGetPreviewFile = ApiService.getPreviewFile;
            const origRender = DocumentHandler._renderBase64Pdf;
            const rendered = [];
            try {
                if (!document.getElementById('document-modal')) {
                    document.body.insertAdjacentHTML('beforeend', `
                        <div id="document-modal" class="hidden">
                            <span id="doc-filename"></span>
                            <div id="doc-empty-state"></div>
                            <div id="doc-loading-state"></div>
                            <div id="doc-render-state"><div id="doc-footer-bar"></div></div>
                            <div id="doc-error-state"><span id="doc-error-msg"></span></div>
                        </div>
                    `);
                }
                let resolveFirst;
                ApiService.getPreviewFile = (id) => {
                    if (id === 10) {
                        return new Promise((resolve) => { resolveFirst = resolve; });
                    }
                    return Promise.resolve({ base64_data: 'UERG', is_full: true, file_name: 'new.pdf' });
                };
                DocumentHandler._renderBase64Pdf = (b64) => { rendered.push(b64); };

                DocumentHandler.openDocument(10);
                DocumentHandler.openDocument(20);
                await new Promise(r => setTimeout(r, 10));
                resolveFirst({ base64_data: 'T0xE', is_full: false, file_name: 'old.pdf' });
                await new Promise(r => setTimeout(r, 10));

                const filenameAfterSwitch = document.getElementById('doc-filename').textContent;
                const renderedAfterSwitch = rendered.slice();
                DocumentHandler.closeDocument();
                return { filenameAfterSwitch, renderedAfterSwitch };
            } finally {
                ApiService.getPreviewFile = origGetPreviewFile;
                DocumentHandler._renderBase64Pdf = origRender;
                DocumentHandler.closeDocument();
            }
        """)
        assert res["success"] is True, res
        assert res["value"]["filenameAfterSwitch"] == "new.pdf"
        assert res["value"]["renderedAfterSwitch"] == ["UERG"]

    def test_document_viewer_css_disables_modal_scale_transform_and_sets_flex_bounds(self):
        from pathlib import Path

        css_text = Path("web/css/components/_document-viewer.css").read_text(encoding="utf-8")
        assert "#document-modal .modal-content" in css_text
        assert "transform: none;" in css_text
        assert "transition: none;" in css_text
        assert "min-height: 0;" in css_text
        assert "flex: 1;" in css_text
        assert "align-items: stretch;" in css_text
        assert "justify-content: stretch;" in css_text

    def test_document_handler_pdf_render_kick_and_timer_cleanup(self, js_env):
        res = js_env.eval_promise("""
            if (!document.getElementById('document-modal')) {
                document.body.insertAdjacentHTML('beforeend', `
                    <div id="document-modal" class="hidden">
                        <span id="doc-filename"></span>
                        <div id="doc-empty-state"></div>
                        <div id="doc-loading-state"></div>
                        <div id="doc-render-state"><div id="doc-footer-bar"></div></div>
                        <div id="doc-error-state"><span id="doc-error-msg"></span></div>
                    </div>
                `);
            }
            const renderState = document.getElementById('doc-render-state');
            const iframe = document.createElement('iframe');
            iframe.id = 'doc-embed';
            renderState.insertBefore(iframe, document.getElementById('doc-footer-bar'));

            let updateCount = 0;
            let forceRenderCount = 0;
            let resizeCount = 0;
            const listeners = {};
            const pageNumEl = {
                _classes: new Set(['loading']),
                classList: {
                    contains: (c) => pageNumEl._classes.has(c),
                },
            };
            let _rawScrollTop = 0;
            const vcEl = {
                scrollHeight: 2000,
                clientHeight: 600,
                offsetHeight: 600,
                get scrollTop() { return _rawScrollTop; },
                set scrollTop(v) {
                    // Simulate Chromium 125% DPI quantization when nudging by 1px from 0.
                    _rawScrollTop = (v === 1) ? 1.600000023841858 : v;
                },
            };
            const fakeApp = {
                initializedPromise: Promise.resolve(),
                eventBus: {
                    _on: (name, cb) => {
                        listeners[name] = listeners[name] || [];
                        listeners[name].push(cb);
                    },
                },
                pdfViewer: {
                    _pages: [{ renderingState: 1 }],
                    update: () => { updateCount += 1; },
                },
                forceRendering: () => { forceRenderCount += 1; },
            };
            const fakeDoc = {
                getElementById: (id) => {
                    if (id === 'viewerContainer') return vcEl;
                    if (id === 'pageNumber') return pageNumEl;
                    return null;
                },
            };
            const frameCallbacks = [];
            const fakeWin = {
                Event: window.Event,
                PDFViewerApplication: fakeApp,
                dispatchEvent: (ev) => {
                    if (ev && ev.type === 'resize') resizeCount += 1;
                },
                requestAnimationFrame: (cb) => {
                    frameCallbacks.push(cb);
                },
            };
            Object.defineProperty(iframe, 'contentWindow', { configurable: true, get: () => fakeWin });
            Object.defineProperty(iframe, 'contentDocument', { configurable: true, get: () => fakeDoc });

            const reqSeq = ++DocumentHandler._loadReqSeq;
            DocumentHandler._attachPdfRenderKick(iframe, reqSeq);
            iframe.dispatchEvent(new Event('load'));
            await new Promise(r => setTimeout(r, 10));

            const timersScheduled = DocumentHandler._renderKickTimers.length;
            (listeners['pagesinit'] || []).forEach(cb => cb());
            const afterPagesInit = {
                updateCount,
                forceRenderCount,
                nudgedScrollTop: vcEl.scrollTop,
            };
            // Flush rAF restore while user has not scrolled
            while (frameCallbacks.length) frameCallbacks.shift()();
            const restoredScrollTop = vcEl.scrollTop;

            // Watchdog should fire at ~150ms and dispatch resize when page 1 is still loading
            await new Promise(r => setTimeout(r, 200));
            const resizeAfterWatchdog = resizeCount;
            while (frameCallbacks.length) frameCallbacks.shift()();

            // Simulate user scrolling before next frame restore: restore must not overwrite 250
            vcEl.scrollTop = 250;
            DocumentHandler._nudgePdfCompositor(iframe, reqSeq);
            const afterUserScrollNudge = vcEl.scrollTop;
            vcEl.scrollTop = 250; // user moved again before rAF
            while (frameCallbacks.length) frameCallbacks.shift()();
            const preservedUserScrollTop = vcEl.scrollTop;

            // Closing clears remaining timers and blocks stale kicks
            DocumentHandler.closeDocument();
            const timersAfterClose = DocumentHandler._renderKickTimers.length;
            const updateBeforeStale = updateCount;
            DocumentHandler._kickPdfViewerRender(iframe, reqSeq, true);

            return {
                timersScheduled,
                afterPagesInit,
                restoredScrollTop,
                resizeAfterWatchdog,
                afterUserScrollNudge,
                preservedUserScrollTop,
                timersAfterClose,
                staleIgnored: updateCount === updateBeforeStale,
            };
        """)
        assert res["success"] is True, res
        val = res["value"]
        assert val["timersScheduled"] == 3
        assert val["afterPagesInit"]["updateCount"] >= 1
        assert val["afterPagesInit"]["forceRenderCount"] >= 1
        assert abs(val["afterPagesInit"]["nudgedScrollTop"] - 1.6) < 0.01
        assert val["restoredScrollTop"] == 0
        assert val["resizeAfterWatchdog"] >= 1
        assert val["afterUserScrollNudge"] == 251
        assert val["preservedUserScrollTop"] == 250
        assert val["timersAfterClose"] == 0
        assert val["staleIgnored"] is True

    def test_document_handler_error_teardown_and_escape_close(self, js_env):
        res = js_env.eval_promise("""
            const origGetPreviewFile = ApiService.getPreviewFile;
            const origT = window.t;
            try {
                if (!document.getElementById('document-modal')) {
                    document.body.insertAdjacentHTML('beforeend', `
                        <div id="document-modal" class="hidden">
                            <span id="doc-filename"></span>
                            <div id="doc-empty-state"></div>
                            <div id="doc-loading-state"></div>
                            <div id="doc-render-state"><div id="doc-footer-bar"></div></div>
                            <div id="doc-error-state" class="hidden"><span id="doc-error-msg"></span></div>
                        </div>
                    `);
                }
                window.t = (k) => (k === 'errors.TIMEOUT' ? '請求逾時，請稍後重試。' : (k === 'preview.err_doc_load_failed' ? '無法載入文件預覽' : k));

                // 1. TIMEOUT error_code surfaces translated message
                ApiService.getPreviewFile = () => Promise.resolve({ success: false, error_code: 'TIMEOUT' });
                DocumentHandler.openDocument(88);
                await new Promise(r => setTimeout(r, 20));
                const timeoutErrMsg = document.getElementById('doc-error-msg').textContent;

                // 2. PDF.js documenterror switches UI into error state
                document.querySelectorAll('#doc-embed').forEach((el) => el.remove());
                const listeners = {};
                const iframe = document.createElement('iframe');
                iframe.id = 'doc-embed';
                document.getElementById('doc-render-state').insertBefore(iframe, document.getElementById('doc-footer-bar'));
                document.getElementById('doc-render-state').classList.remove('hidden');
                document.getElementById('doc-error-state').classList.add('hidden');
                document.getElementById('document-modal').classList.remove('hidden');
                Object.defineProperty(iframe, 'contentWindow', {
                    configurable: true,
                    get: () => ({
                        PDFViewerApplication: {
                            eventBus: { _on: (evt, cb) => { (listeners[evt] = listeners[evt] || []).push(cb); } },
                            pdfViewer: { _pages: [], update: () => {} },
                        },
                        requestAnimationFrame: (cb) => cb(),
                    }),
                });
                const reqSeq = ++DocumentHandler._loadReqSeq;
                DocumentHandler._attachPdfRenderKick(iframe, reqSeq);
                iframe.dispatchEvent(new Event('load'));
                await new Promise(r => setTimeout(r, 10));
                (listeners['documenterror'] || []).forEach(cb => cb({ reason: 'Invalid PDF structure' }));
                const errorVisibleAfterPdfErr = !document.getElementById('doc-error-state').classList.contains('hidden');
                const pdfErrMsg = document.getElementById('doc-error-msg').textContent;

                // 3. Escape keydown closes #document-modal and removes #doc-embed cleanly
                document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
                const closedByEsc = document.getElementById('document-modal').classList.contains('hidden');
                const embedRemoved = document.getElementById('doc-embed') === null;

                return {
                    timeoutErrMsg,
                    errorVisibleAfterPdfErr,
                    pdfErrMsg,
                    closedByEsc,
                    embedRemoved,
                };
            } finally {
                ApiService.getPreviewFile = origGetPreviewFile;
                window.t = origT;
                DocumentHandler.closeDocument();
            }
        """)
        assert res["success"] is True, res
        val = res["value"]
        assert val["timeoutErrMsg"] == "請求逾時，請稍後重試。"
        assert val["errorVisibleAfterPdfErr"] is True
        assert "Invalid PDF structure" in val["pdfErrMsg"]
        assert val["closedByEsc"] is True
        assert val["embedRemoved"] is True


# ══════════════════════════════════════════════════════════════════════════════
# 5. SettingsHandler — settings persistence
# ══════════════════════════════════════════════════════════════════════════════


class TestSettingsHandler:
    def _setup_settings_dom(self, js_env):
        js_env.eval("""
            if (!document.getElementById('default-download-path-display')) {
                const html = `
                <div id="settings-popover" class="hidden">
                    <div id="default-download-path-display"></div>
                    <button id="set-default-download-path-btn"></button>
                    <input type="checkbox" id="use-default-download-path-toggle" />
                    <select id="language-select"></select>
                    <button id="save-settings-btn"></button>
                    <button id="restore-settings-btn"></button>
                </div>`;
                document.body.insertAdjacentHTML('beforeend', html);
            }

            window._origBridge_Settings = window.tdrive_bridge;
            window._origGetSettings_Settings = ApiService.getSettings;
            window._settingsBridgeCalls = [];
            ApiService.getSettings = async () => ({language:'zh-TW', useDefaultDownloadPath:false, defaultDownloadPath:'/downloads'});
            window.tdrive_bridge = {
                save_setting: function(key, val) {
                    window._settingsBridgeCalls.push({key:key, val:val});
                },
                restore_default_settings: function() {}
            };

            window._origUIModals_Settings = window.UIModals;
            window.UIModals = { showAlert: function() {} };
            window._origI18n_Settings = window.i18n;
            window.i18n = { changeLanguage: function() { return Promise.resolve(); }, init: function() { return Promise.resolve(); }, locale: 'zh-TW' };
        """)

    def _teardown_settings(self, js_env):
        js_env.eval("""
            window.tdrive_bridge = window._origBridge_Settings;
            if (window._origGetSettings_Settings) {
                ApiService.getSettings = window._origGetSettings_Settings;
            }
            window.UIModals = window._origUIModals_Settings;
            window.i18n = window._origI18n_Settings;
        """)

    def test_loadAndApply_applies_path(self, js_env):
        self._setup_settings_dom(js_env)
        js_env.eval_promise("await SettingsHandler.loadAndApply()")
        path_text = js_env.eval("document.getElementById('default-download-path-display').textContent")
        assert path_text == "/downloads"
        self._teardown_settings(js_env)

    def test_loadAndApply_no_path(self, js_env):
        self._setup_settings_dom(js_env)
        js_env.eval("""
            ApiService.getSettings = async () => ({language:'en-US', useDefaultDownloadPath:true, defaultDownloadPath:''});
        """)
        res = js_env.eval_promise("await SettingsHandler.loadAndApply()")
        assert res["success"] is True, f"loadAndApply failed: {res}"
        toggle_checked = js_env.eval("document.getElementById('use-default-download-path-toggle').checked")
        assert toggle_checked is True, "useDefaultDownloadPath toggle should be checked"
        self._teardown_settings(js_env)

    def test_save_calls_bridge(self, js_env):
        self._setup_settings_dom(js_env)
        js_env.eval("window._settingsBridgeCalls = [];")
        js_env.eval("SettingsHandler.save();")
        calls_raw = js_env.eval("JSON.stringify(window._settingsBridgeCalls)")
        calls = json.loads(calls_raw) if calls_raw else []
        assert len(calls) >= 1
        assert calls[0]["key"] == "useDefaultDownloadPath"
        self._teardown_settings(js_env)


# ══════════════════════════════════════════════════════════════════════════════
# 6. Misc modules
# ══════════════════════════════════════════════════════════════════════════════


class TestMiscModules:
    def test_fileTreeModel_nested_expansion(self, js_env):
        """BFS traversal for nested folder expansion state."""
        js_env.eval("""
            FileTreeHandler.expandedFolders = {
                children: {
                    1: { children: { 2: { children: {} } } }
                }
            };
        """)
        # Root level
        assert js_env.eval("FileTreeHandler._isFolderExpanded(1)") is True
        # Nested
        assert js_env.eval("FileTreeHandler._isFolderExpanded(2)") is True
        # Not expanded
        assert js_env.eval("FileTreeHandler._isFolderExpanded(999)") is False
        # Find node
        assert js_env.eval("FileTreeHandler._findStateNode(1) !== null") is True

    def test_transferModel_clearCompleted(self, js_env):
        """clearCompleted removes all completed tasks from all maps."""
        # Setup mocks
        js_env.eval("""
            window._origTM = window.TransferManager;
            window._origTV = window.TransferView;
            window.TransferManager = { tick: function(){}, ApiService: { removeTransferHistory: function(){} } };
            window.TransferView = { currentTab: 'completed', _renderCompletedList: function(){} };

            TransferModel.uploads.clear();
            TransferModel.downloads.clear();
            TransferModel.uploadHistory.clear();
            TransferModel.downloadHistory.clear();

            TransferModel.uploads.set('a1', {id:'a1', status:'transferring'});
            TransferModel.uploads.set('a2', {id:'a2', status:'completed'});
            TransferModel.downloads.set('b1', {id:'b1', status:'completed'});
            TransferModel.downloadHistory.set('c1', {id:'c1', status:'completed'});
        """)
        js_env.eval("TransferModel.clearCompleted();")

        assert js_env.eval("TransferModel.uploads.has('a1')") is True
        assert js_env.eval("TransferModel.uploads.has('a2')") is False
        assert js_env.eval("TransferModel.downloads.has('b1')") is False
        assert js_env.eval("TransferModel.downloadHistory.has('c1')") is False

        js_env.eval("""
            window.TransferManager = window._origTM;
            window.TransferView = window._origTV;
        """)

    def test_transferModel_checkAndArchive(self, js_env):
        """checkAndArchive moves completed+feedbackShown tasks to history only when no active tasks remain."""
        js_env.eval("""
            window._origTM2 = window.TransferManager;
            window._origTV2 = window.TransferView;
            window.TransferManager = { AppState: { currentPage: 'transfer' } };
            window.TransferView = { currentTab: 'completed', _showCompletedState: false, _completedListDirty: false, _renderCompletedList: function(){} };

            TransferModel.uploads.clear();
            TransferModel.uploadHistory.clear();
            TransferModel.uploads.set('arc1', {id:'arc1', status:'completed', feedbackShown:true});
            TransferModel.uploads.set('arc2', {id:'arc2', status:'transferring', feedbackShown:false});
        """)
        # With an active task (arc2 transferring), archive should NOT run
        js_env.eval("TransferModel.checkAndArchive();")
        assert js_env.eval("TransferModel.uploads.has('arc1')") is True
        assert js_env.eval("TransferModel.uploadHistory.has('arc1')") is False

        # Remove the active task, leaving only completed+feedbackShown
        js_env.eval("TransferModel.uploads.delete('arc2');")
        js_env.eval("TransferModel.checkAndArchive();")
        assert js_env.eval("TransferModel.uploadHistory.has('arc1')") is True
        assert js_env.eval("TransferModel.uploads.has('arc1')") is False

        js_env.eval("""
            window.TransferManager = window._origTM2;
            window.TransferView = window._origTV2;
        """)

    def test_actionModel_isValidMove_depth_limit(self, js_env):
        """Folder chain deeper than 100 should not cause infinite loop."""
        # Build a 105-deep chain
        js_env.eval("""
            window._deepFolderMap = new Map();
            for (let i = 0; i <= 105; i++) {
                window._deepFolderMap.set(i, { id: i, parent_id: i > 0 ? i - 1 : null });
            }
            ActionController._appState = { folderMap: window._deepFolderMap };
        """)
        # Moving folder 0 into folder 105 should NOT be circular (0 is not ancestor of 105)
        assert js_env.eval("ActionController.isValidMove([{id:0, type:'folder'}], 105)") is True


class TestNewFeatureBehavior:
    def test_settings_handler_theme_and_concurrency_persistence(self, js_env):
        """SettingsHandler loads, applies, and persists theme & maxConcurrentTransfers."""
        res = js_env.eval_promise("""
            const origBridge = window.tdrive_bridge;
            const origModals = window.UIModals;
            const origI18n = window.i18n;
            const origThemeAttr = document.documentElement.getAttribute('data-theme');
            let popover = document.getElementById('settings-popover');
            const createdPopover = !popover;
            if (!popover) {
                document.body.insertAdjacentHTML('beforeend', `
                    <div id="settings-popover" class="hidden">
                        <div id="default-download-path-display"></div>
                        <button id="set-default-download-path-btn"></button>
                        <input type="checkbox" id="use-default-download-path-toggle" />
                        <select id="language-select"><option value="zh-TW">zh-TW</option></select>
                        <button id="save-settings-btn"></button>
                        <button id="restore-settings-btn"></button>
                    </div>
                `);
                popover = document.getElementById('settings-popover');
            }
            const extraNodes = [];
            if (!document.getElementById('theme-select')) {
                popover.insertAdjacentHTML('beforeend', `
                    <select id="theme-select">
                        <option value="light">Light</option>
                        <option value="dark">Dark</option>
                    </select>
                `);
                extraNodes.push(document.getElementById('theme-select'));
            }
            if (!document.getElementById('concurrency-select')) {
                popover.insertAdjacentHTML('beforeend', `
                    <select id="concurrency-select">
                        <option value="3">3</option>
                        <option value="5">5</option>
                    </select>
                `);
                extraNodes.push(document.getElementById('concurrency-select'));
            }

            try {
                const calls = [];
                window.UIModals = { showAlert: function() {} };
                window.i18n = { t: (k) => k, changeLanguage: () => Promise.resolve(), init: () => Promise.resolve(), locale: 'zh-TW' };
                const _origGetSettingsLocal = ApiService.getSettings;
                ApiService.getSettings = async () => ({
                    language: 'zh-TW',
                    theme: 'dark',
                    maxConcurrentTransfers: 5,
                    useDefaultDownloadPath: false,
                    defaultDownloadPath: ''
                });
                window.tdrive_bridge = {
                    save_setting: (k, v) => calls.push({ k, v }),
                    restore_default_settings: () => {}
                };

                await SettingsHandler.loadAndApply();
                const appliedTheme = document.documentElement.getAttribute('data-theme');
                const themeVal = document.getElementById('theme-select').value;
                const concVal = document.getElementById('concurrency-select').value;

                SettingsHandler.save();
                SettingsHandler.applyTheme('light');
                const resetTheme = document.documentElement.getAttribute('data-theme');

                return { appliedTheme, themeVal, concVal, resetTheme, calls };
            } finally {
                window.tdrive_bridge = origBridge;
                window.UIModals = origModals;
                window.i18n = origI18n;
                if (origThemeAttr === null) {
                    document.documentElement.removeAttribute('data-theme');
                    if (document.body) delete document.body.dataset.theme;
                } else {
                    document.documentElement.setAttribute('data-theme', origThemeAttr);
                }
                extraNodes.forEach(n => n && n.remove());
                if (createdPopover && popover) popover.remove();
            }
        """)
        assert res["success"] is True, res
        payload = res["value"]
        assert payload["appliedTheme"] == "dark"
        assert payload["themeVal"] == "dark"
        assert payload["concVal"] == "5"
        assert payload["resetTheme"] == "light"
        calls_map = {c["k"]: c["v"] for c in payload["calls"]}
        assert calls_map["theme"] == '"dark"'
        assert calls_map["maxConcurrentTransfers"] == "5"

    def test_transferModel_reorderQueue(self, js_env):
        """TransferModel.reorderQueue preserves non-queued positions and reorders queued IDs."""
        order = js_env.eval("""
            TransferModel.uploads.clear();
            TransferModel.uploads.set('act1', { id: 'act1', status: 'transferring' });
            TransferModel.uploads.set('q1', { id: 'q1', status: 'queued' });
            TransferModel.uploads.set('q2', { id: 'q2', status: 'queued' });
            TransferModel.uploads.set('q3', { id: 'q3', status: 'queued' });
            const changed = TransferModel.reorderQueue('uploads', ['q3', 'q1', 'q2']);
            const keys = Array.from(TransferModel.uploads.keys());
            TransferModel.uploads.clear();
            JSON.stringify({ changed, keys });
        """)
        parsed = json.loads(order)
        assert parsed["changed"] is True
        assert parsed["keys"] == ["act1", "q3", "q1", "q2"]

    def test_settings_applyTheme_switches_sidebar_logo_src(self, js_env):
        """SettingsHandler.applyTheme toggles sidebar logo between title.png and title_dark.png."""
        res = js_env.eval_promise("""
            let logo = document.querySelector('.logo img');
            let createdLogo = false;
            const origSrc = logo ? logo.getAttribute('src') : null;
            const origTheme = document.documentElement.getAttribute('data-theme');
            if (!logo) {
                document.body.insertAdjacentHTML('beforeend', '<div class="logo"><img src="title.png" alt="TDrive Logo"></div>');
                logo = document.querySelector('.logo img');
                createdLogo = true;
            }
            try {
                SettingsHandler.applyTheme('dark');
                const darkSrc = logo.getAttribute('src');
                SettingsHandler.applyTheme('light');
                const lightSrc = logo.getAttribute('src');
                return { darkSrc, lightSrc };
            } finally {
                if (createdLogo) {
                    logo.closest('.logo').remove();
                } else if (origSrc !== null) {
                    logo.setAttribute('src', origSrc);
                }
                if (origTheme === null) {
                    document.documentElement.removeAttribute('data-theme');
                    if (document.body) delete document.body.dataset.theme;
                } else {
                    document.documentElement.setAttribute('data-theme', origTheme);
                }
            }
        """)
        assert res["success"] is True, res
        payload = res["value"]
        assert payload["darkSrc"] == "title_dark.png"
        assert payload["lightSrc"] == "title.png"

    def test_dark_css_overrides_nav_rail_hover_and_file_tree_scrollbar(self):
        """Dark theme stylesheet must cover .nav-rail:hover and .file-tree-nav on Files page."""
        from pathlib import Path

        css_path = Path(__file__).resolve().parents[2] / "web" / "css" / "themes" / "_dark.css"
        css_text = css_path.read_text(encoding="utf-8")
        assert ':root[data-theme="dark"] .nav-rail:hover' in css_text
        assert ':root[data-theme="dark"] .nav-rail.expanded' in css_text
        assert ':root[data-theme="dark"] .file-tree-nav' in css_text

    def test_audio_studio_3stage_mode_transitions_and_controls(self, js_env):
        """#audio-studio supports mini -> bar -> window -> bar -> mini, auto-minimize, page visibility, and right-aligned loop."""
        res = js_env.eval_promise("""
            const origGetAll = ApiService.getAllAudioFiles;
            const origGetPlaylists = ApiService.getPlaylists;
            const origControl = ApiService.controlAudio;
            const origTimeoutMs = AudioPlayerHandler.BAR_IDLE_TIMEOUT_MS;
            const origPage = AppState.currentPage;
            try {
                AudioPlayerHandler.init();
                ApiService.getAllAudioFiles = () => Promise.resolve({
                    success: true,
                    items: [
                        { id: 101, name: 'TrackA.flac', folder_id: 2, folder_path: 'TDrive / Music', raw_size: 24000, size: '24 MB' },
                        { id: 102, name: 'TrackB.mp3', folder_id: 3, folder_path: 'TDrive / Podcasts', raw_size: 8000, size: '8 MB' },
                    ]
                });
                ApiService.getPlaylists = () => Promise.resolve({
                    success: true,
                    playlists: [{ id: 'pl_1', name: 'Focus', item_count: 1 }]
                });
                ApiService.controlAudio = (action, value) => Promise.resolve({
                    success: true,
                    state: { file_id: 101, state: 'playing', current_ms: value || 0, duration_ms: 120000, volume: 80, muted: false }
                });

                const studio = document.getElementById('audio-studio');
                const backdrop = document.getElementById('audio-studio-backdrop');
                const initialMode = studio.getAttribute('data-mode');
                const minimizeBtnRemoved = document.getElementById('audio-bar-minimize-btn') === null;
                const loopInRightBar = Boolean(document.querySelector('.audio-bar-right #audio-loop-btn'));

                // Item 1: mini hidden on non-files page when queue is empty; visible on files or with queue
                AudioPlayerHandler.updateVisibilityForPage('transfer');
                const hiddenOnTransferEmpty = studio.classList.contains('page-hidden');
                AudioPlayerHandler.updateVisibilityForPage('files');
                const visibleOnFilesEmpty = !studio.classList.contains('page-hidden');

                document.getElementById('audio-mini-expand-bar-btn').click();
                const barMode = studio.getAttribute('data-mode');
                const backdropBarHidden = backdrop.classList.contains('hidden');

                document.getElementById('audio-bar-open-window-btn').click();
                await new Promise(r => setTimeout(r, 40));
                const windowMode = studio.getAttribute('data-mode');
                const backdropWindowHidden = backdrop.classList.contains('hidden');
                const renderedRows = document.querySelectorAll('#audio-studio-track-list .audio-track-row').length;
                const sidebarPlaylists = document.querySelectorAll('#audio-playlist-sidebar-list .audio-sidebar-item').length;

                document.getElementById('audio-window-to-bar-btn').click();
                const backToBar = studio.getAttribute('data-mode');

                // Item 2: Bar queue collapse/expand toggle
                const queuePanel = document.getElementById('audio-bar-queue-panel');
                const collapsedInitially = queuePanel.classList.contains('collapsed');
                document.getElementById('audio-bar-queue-toggle-btn').click();
                const collapsedAfterToggle = queuePanel.classList.contains('collapsed');
                document.getElementById('audio-bar-queue-toggle-btn').click();
                const collapsedAfterSecondToggle = queuePanel.classList.contains('collapsed');

                // Outside mousedown collapses bar -> mini
                document.body.dispatchEvent(new MouseEvent('mousedown', { bubbles: true }));
                const outsideCollapseToMini = studio.getAttribute('data-mode');

                // Item 5: Default idle timeout is extended (>= 15s) and collapses bar -> mini after timeout
                const defaultIdleMsLong = origTimeoutMs >= 15000;
                AudioPlayerHandler.BAR_IDLE_TIMEOUT_MS = 40;
                AudioPlayerHandler.setMode('bar', { skipLoad: true });
                await new Promise(r => setTimeout(r, 90));
                const idleCollapseToMini = studio.getAttribute('data-mode');

                const fmt = AudioPlayerHandler.formatTime(125000);
                return {
                    initialMode,
                    minimizeBtnRemoved,
                    loopInRightBar,
                    hiddenOnTransferEmpty,
                    visibleOnFilesEmpty,
                    barMode,
                    backdropBarHidden,
                    windowMode,
                    backdropWindowHidden,
                    renderedRows,
                    sidebarPlaylists,
                    backToBar,
                    collapsedInitially,
                    collapsedAfterToggle,
                    collapsedAfterSecondToggle,
                    outsideCollapseToMini,
                    defaultIdleMsLong,
                    idleCollapseToMini,
                    fmt,
                };
            } finally {
                AppState.currentPage = origPage;
                AudioPlayerHandler.BAR_IDLE_TIMEOUT_MS = origTimeoutMs;
                ApiService.getAllAudioFiles = origGetAll;
                ApiService.getPlaylists = origGetPlaylists;
                ApiService.controlAudio = origControl;
                AudioPlayerHandler.reset();
            }
        """)
        assert res["success"] is True, res
        payload = res["value"]
        assert payload["initialMode"] == "mini"
        assert payload["minimizeBtnRemoved"] is True
        assert payload["loopInRightBar"] is True
        assert payload["hiddenOnTransferEmpty"] is True
        assert payload["visibleOnFilesEmpty"] is True
        assert payload["barMode"] == "bar"
        assert payload["backdropBarHidden"] is True
        assert payload["windowMode"] == "window"
        assert payload["backdropWindowHidden"] is False
        assert payload["renderedRows"] == 2
        assert payload["sidebarPlaylists"] == 1
        assert payload["backToBar"] == "bar"
        assert payload["collapsedInitially"] is False
        assert payload["collapsedAfterToggle"] is True
        assert payload["collapsedAfterSecondToggle"] is False
        assert payload["outsideCollapseToMini"] == "mini"
        assert payload["defaultIdleMsLong"] is True
        assert payload["idleCollapseToMini"] == "mini"
        assert payload["fmt"] == "02:05"


# ══════════════════════════════════════════════════════════════════════════════
# 9. TextHandler — progress bar & jump cancel regression tests
# ══════════════════════════════════════════════════════════════════════════════


class TestTextHandler:
    def _setup_text_modal_dom(self, js_env):
        js_env.eval("""
            if (!document.getElementById('text-modal')) {
                document.body.insertAdjacentHTML('beforeend', `
                    <div id="text-modal" class="modal-overlay hidden">
                        <div class="modal-content large-modal" style="height: 400px; display: flex; flex-direction: column;">
                            <div class="modal-header" style="height: 60px; flex-shrink: 0;">
                                <h2 id="text-filename"></h2>
                                <button id="text-close-btn" class="close-btn"></button>
                            </div>
                            <div class="modal-body" style="position: relative; flex: 1; overflow: hidden; display: flex; flex-direction: column;">
                                <div id="text-empty-state" class="preview-state hidden"></div>
                                <div id="text-loading-state" class="preview-state hidden"></div>
                                <div id="text-render-state" class="preview-state hidden" style="flex: 1; overflow-y: auto; height: 340px;">
                                    <pre><code id="text-code-block" class="hljs" style="display: block; padding: 16px;"></code></pre>
                                </div>
                                <div id="text-error-state" class="preview-state hidden"><span id="text-error-msg"></span></div>
                            </div>
                        </div>
                    </div>
                `);
            }
        """)

    def test_text_handler_cancel_without_drag_preserves_exact_scroll_with_header_offset(self, js_env):
        self._setup_text_modal_dom(js_env)
        res = js_env.eval_promise("""
            const origGetPreviewText = ApiService.getPreviewText;
            const origGetTextPage = ApiService.getTextPage;
            try {
                const pageContent = Array.from({ length: 40 }, (_, i) => `Line ${i + 1}`).join('\\n') + '\\n';
                ApiService.getPreviewText = () => Promise.resolve({
                    content: pageContent,
                    total_pages: 10,
                    language: 'plaintext',
                });
                ApiService.getTextPage = () => Promise.resolve({ content: pageContent });

                TextHandler.openPreview(501, 'sample.txt');
                await new Promise(r => setTimeout(r, 40));

                const container = document.getElementById('text-render-state');
                const statusBar = document.getElementById('text-status-bar');
                const cancelBtn = document.getElementById('text-jump-cancel');
                const pageEl0 = TextHandler._fragments.get(0);

                // Ensure static header creates positive offsetTop while container is at scrollTop 0
                const page0OffsetTop = pageEl0 ? pageEl0.offsetTop : 0;
                const initialScrollTop = container.scrollTop;
                const initialText = document.getElementById('text-status-text').textContent;

                // Repeatedly click status bar then cancel without moving slider
                statusBar.click();
                cancelBtn.click();
                statusBar.click();
                cancelBtn.click();
                const scrollAfterTopCancel = container.scrollTop;
                const textAfterTopCancel = document.getElementById('text-status-text').textContent;

                // Scroll mid-page, click status bar then cancel repeatedly
                container.scrollTop = 120;
                const midScrollBefore = container.scrollTop;
                const midPctBefore = TextHandler._calculateContinuousProgress();
                TextHandler._updateStatusBarPct(midPctBefore);

                statusBar.click();
                cancelBtn.click();
                statusBar.click();
                cancelBtn.click();

                return {
                    page0OffsetTop,
                    initialScrollTop,
                    scrollAfterTopCancel,
                    initialText,
                    textAfterTopCancel,
                    midScrollBefore,
                    midScrollAfter: container.scrollTop,
                    midPctBefore,
                    midPctAfter: TextHandler._calculateContinuousProgress(),
                };
            } finally {
                ApiService.getPreviewText = origGetPreviewText;
                ApiService.getTextPage = origGetTextPage;
                TextHandler.closePreview();
            }
        """)
        assert res["success"] is True, res
        val = res["value"]
        assert val["page0OffsetTop"] > 0
        assert val["initialScrollTop"] == 0
        assert val["scrollAfterTopCancel"] == 0
        assert val["textAfterTopCancel"] == val["initialText"]
        assert abs(val["midScrollAfter"] - val["midScrollBefore"]) < 1.0
        assert abs(val["midPctAfter"] - val["midPctBefore"]) < 0.05

    def test_text_handler_cancel_after_drag_and_pending_debounce_restores_original_position(self, js_env):
        self._setup_text_modal_dom(js_env)
        res = js_env.eval_promise(
            """
            const origGetPreviewText = ApiService.getPreviewText;
            const origGetTextPage = ApiService.getTextPage;
            try {
                const makePage = (label) => Array.from({ length: 45 }, (_, i) => `${label} line ${i + 1}`).join('\\n') + '\\n';
                let pageRequests = 0;
                let resolvePendingFetch = null;

                ApiService.getPreviewText = () => Promise.resolve({
                    content: makePage('P0'),
                    total_pages: 10,
                    language: 'plaintext',
                });
                ApiService.getTextPage = (id, pageIdx) => {
                    pageRequests += 1;
                    if (pageIdx === 8) {
                        return new Promise((resolve) => { resolvePendingFetch = resolve; });
                    }
                    return Promise.resolve({ content: makePage('P' + pageIdx) });
                };

                TextHandler.openPreview(502, 'novel.txt');
                await Promise.resolve();
                await Promise.resolve();

                const container = document.getElementById('text-render-state');
                const statusBar = document.getElementById('text-status-bar');
                const jumpModal = document.getElementById('text-jump-modal');
                const slider = document.getElementById('text-jump-slider');
                const cancelBtn = document.getElementById('text-jump-cancel');

                container.scrollTop = 100;
                const origScrollTop = container.scrollTop;
                const origPct = TextHandler._calculateContinuousProgress();

                // 1) Drag slider and immediately click cancel inside the 50ms debounce window
                statusBar.click();
                slider.value = '55.00';
                slider.dispatchEvent(new Event('input'));
                const timerPendingBeforeCancel = TextHandler._jumpDebounceTimer !== null;
                const reqsBeforeFastCancel = pageRequests;
                cancelBtn.click();
                const timerClearedOnCancel = TextHandler._jumpDebounceTimer === null;
                await new Promise(r => setTimeout(r, 70));
                const scrollAfterFastCancel = container.scrollTop;
                const reqsAfterFastCancel = pageRequests;

                // 2) Open jump modal, fire real debounced slider jump to page 5, click statusBar while open
                //    (must NOT overwrite original snapshot!), then cancel to restore page 0
                statusBar.click();
                slider.value = '52.00';
                slider.dispatchEvent(new Event('input'));
                await new Promise(r => setTimeout(r, 70));
                await Promise.resolve();
                await Promise.resolve();
                const jumpedPages = TextHandler._renderedPages.slice();

                statusBar.click(); // clicking bar while modal already open
                const origPreserved = Math.abs(TextHandler._originalJumpPct - origPct) < 0.01;
                cancelBtn.click();
                await Promise.resolve();
                await Promise.resolve();

                const restoredPages = TextHandler._renderedPages.slice();
                const restoredScrollTop = container.scrollTop;
                const restoredPct = TextHandler._calculateContinuousProgress();

                // 3) Start an async cross-page jump to page 8, cancel BEFORE it resolves, then resolve stale promise
                container.scrollTop = 90;
                const origScrollBeforeAsync = container.scrollTop;
                statusBar.click();
                slider.value = '82.00';
                TextHandler._hasLiveJumped = true;
                TextHandler._handleLiveJump(82);
                cancelBtn.click();
                if (resolvePendingFetch) {
                    resolvePendingFetch({ content: makePage('P8_STALE') });
                }
                await Promise.resolve();
                await Promise.resolve();

                return {
                    timerPendingBeforeCancel,
                    timerClearedOnCancel,
                    origScrollTop,
                    scrollAfterFastCancel,
                    reqsUnchangedOnFastCancel: reqsBeforeFastCancel === reqsAfterFastCancel,
                    jumpedPages,
                    origPreserved,
                    restoredPages,
                    origPct,
                    restoredPct,
                    restoredScrollTop,
                    modalHidden: jumpModal.classList.contains('hidden'),
                    origScrollBeforeAsync,
                    scrollAfterStaleAsync: container.scrollTop,
                    pagesAfterStaleAsync: TextHandler._renderedPages.slice(),
                };
            } finally {
                ApiService.getPreviewText = origGetPreviewText;
                ApiService.getTextPage = origGetTextPage;
                TextHandler.closePreview();
            }
        """,
            timeout_ms=10000,
        )
        assert res["success"] is True, res
        val = res["value"]
        assert val["timerPendingBeforeCancel"] is True
        assert val["timerClearedOnCancel"] is True
        assert abs(val["scrollAfterFastCancel"] - val["origScrollTop"]) < 1.0
        assert val["reqsUnchangedOnFastCancel"] is True
        assert val["jumpedPages"] == [5]
        assert val["origPreserved"] is True
        assert val["restoredPages"] == [0]
        assert abs(val["restoredPct"] - val["origPct"]) < 0.5
        assert abs(val["restoredScrollTop"] - val["origScrollTop"]) <= 3.0
        assert val["modalHidden"] is True
        assert abs(val["scrollAfterStaleAsync"] - val["origScrollBeforeAsync"]) < 1.0
        assert val["pagesAfterStaleAsync"] == [0]

    def test_text_handler_single_page_progress_and_cancel_at_top(self, js_env):
        self._setup_text_modal_dom(js_env)
        res = js_env.eval_promise("""
            const origGetPreviewText = ApiService.getPreviewText;
            try {
                const longSinglePage = Array.from({ length: 80 }, (_, i) => `Single line ${i + 1}`).join('\\n') + '\\n';
                ApiService.getPreviewText = () => Promise.resolve({
                    content: longSinglePage,
                    total_pages: 1,
                    language: 'plaintext',
                });

                TextHandler.openPreview(503, 'single.txt');
                await new Promise(r => setTimeout(r, 40));

                const container = document.getElementById('text-render-state');
                const initialPct = TextHandler._calculateContinuousProgress();
                const initialScrollTop = container.scrollTop;

                document.getElementById('text-status-bar').click();
                const origCaptured = TextHandler._originalJumpPct;
                document.getElementById('text-jump-cancel').click();

                return {
                    isScrollable: container.scrollHeight > container.clientHeight,
                    initialPct,
                    initialScrollTop,
                    origCaptured,
                    afterCancelScrollTop: container.scrollTop,
                    afterCancelText: document.getElementById('text-status-text').textContent,
                };
            } finally {
                ApiService.getPreviewText = origGetPreviewText;
                TextHandler.closePreview();
            }
        """)
        assert res["success"] is True, res
        val = res["value"]
        assert val["isScrollable"] is True
        assert val["initialPct"] == 0
        assert val["initialScrollTop"] == 0
        assert val["origCaptured"] == 0
        assert val["afterCancelScrollTop"] == 0
        assert val["afterCancelText"] == "0.00%"


class TestShareFrontendBehavior:
    """Behavioral tests for ShareView chunked rendering, pre-import tree preview, and cancellation."""

    def test_share_list_chunked_lazy_rendering(self, js_env):
        res = js_env.eval_promise("""
            const total = 95;
            const shares = Array.from({ length: total }, (_, i) => ({
                id: i + 1,
                title: `Shared Bundle ${i + 1}`,
                share_token: `tdrive://s/Token${i + 1}`,
                created_at_display: '2026-11-28 12:00',
                folder_count: i % 2,
                file_count: 3,
                raw_size: 1024,
                size: '1 KB',
                structure_preview: [{ type: 'file', name: `file_${i + 1}.txt`, size: 1024 }]
            }));

            ShareView.renderShareList(shares, '');
            const listBody = document.getElementById('share-list-body');
            const afterFirstChunk = listBody.querySelectorAll('.share-card').length;

            ShareView._renderNextChunk();
            const afterSecondChunk = listBody.querySelectorAll('.share-card').length;

            ShareView._renderNextChunk();
            const afterThirdChunk = listBody.querySelectorAll('.share-card').length;

            ShareView.renderShareList(shares, 'Bundle 95');
            const filteredCount = listBody.querySelectorAll('.share-card').length;

            ShareController.reset();

            return {
                chunkSize: ShareView.RENDER_CHUNK_SIZE,
                afterFirstChunk,
                afterSecondChunk,
                afterThirdChunk,
                filteredCount
            };
        """)
        assert res["success"] is True, res
        val = res["value"]
        assert val["chunkSize"] == 40
        assert val["afterFirstChunk"] == 40
        assert val["afterSecondChunk"] == 80
        assert val["afterThirdChunk"] == 95
        assert val["filteredCount"] == 1

    def test_share_import_preview_tree_and_cancel(self, js_env):
        res = js_env.eval_promise(
            """
            const origPreview = ApiService.previewShare;
            const origImport = ApiService.importShare;
            const origCancel = ApiService.cancelShareOperation;
            let cancelledReqIds = [];

            ApiService.cancelShareOperation = async (reqId) => {
                cancelledReqIds.push(reqId);
                return true;
            };

            ApiService.previewShare = async (link, opts) => {
                opts?.onRequestId?.('req_preview_1');
                opts?.onProgress?.({ stage: 'parsing', percent: 50 });
                return {
                    success: true,
                    sharer_name: 'Alice',
                    sharer_avatar: null,
                    folder_count: 1,
                    file_count: 2,
                    dedup_count: 1,
                    total_size: 2048,
                    truncated: false,
                    structure_preview: [
                        {
                            type: 'folder',
                            name: 'Photos',
                            folder_count: 0,
                            file_count: 1,
                            size: 1024,
                            children: [{ type: 'file', name: 'vacation_photo.jpg', size: 1024 }]
                        },
                        { type: 'file', name: 'notes.txt', size: 1024 }
                    ]
                };
            };

            let resolveImport;
            ApiService.importShare = (link, opts) => new Promise((resolve) => {
                resolveImport = resolve;
                opts?.onRequestId?.('req_import_cancel');
                opts?.onProgress?.({ stage: 'forwarding', percent: 30, done: 1, total: 3 });
            });

            try {
                ShareController.openImportModal();
                const inputEl = document.getElementById('share-import-input');
                inputEl.value = 'tdrive://s/ValidToken123';

                await ShareController.previewImport();
                const previewStageVisible = !document.getElementById('share-import-preview-stage').classList.contains('hidden');
                const previewHeroText = document.getElementById('share-import-preview-hero')?.textContent || '';
                const initialTreeHtml = document.getElementById('share-import-preview-tree')?.innerHTML || '';

                ShareView.renderImportPreviewTree('vacation');
                const filteredHtml = document.getElementById('share-import-preview-tree')?.innerHTML || '';
                ShareView.renderImportPreviewTree('');
                ShareView.toggleAllPreviewFolders();
                const collapsedCount = document.querySelectorAll('#share-import-preview-tree .share-preview-folder.is-collapsed').length;

                const importPromise = ShareController.submitImport();
                const cancelBtn = document.getElementById('share-import-cancel-btn');
                const cancelBtnEnabledDuringLoad = Boolean(cancelBtn && !cancelBtn.disabled);
                cancelBtn.click();
                await Promise.resolve();

                resolveImport({ success: false, error_code: 'CANCELLED' });
                await importPromise;

                const previewStageVisibleAfterCancel = !document.getElementById('share-import-preview-stage').classList.contains('hidden');
                const errorStageVisible = !document.getElementById('share-import-error-stage').classList.contains('hidden');

                // Verify mixed-case / wrapped link extraction, queued incoming link during active op, copy timer safety, reset cleanup, and zero native titles
                const extractedMixed = ShareController._extractShareLink('Check this: TDRIVE://S/MixedToken9988 !');

                let resolveQueuedPreview;
                ApiService.previewShare = (link, opts) => new Promise((resolve) => {
                    resolveQueuedPreview = () => resolve({
                        success: true,
                        sharer_name: 'Bob',
                        sharer_avatar: null,
                        folder_count: 0,
                        file_count: 1,
                        dedup_count: 0,
                        size: '1 KB',
                        structure_preview: [{ type: 'file', name: 'queued.txt', size: 1024 }],
                    });
                });

                ShareController._isOperating = true;
                ShareController.handleIncomingShareLink('TDRIVE://S/QueuedToken4455');
                const queuedStoredWhileBusy = ShareController._queuedIncomingLink === 'tdrive://s/QueuedToken4455';
                ShareController._isOperating = false;
                ShareController._drainQueuedIncomingLink();
                await new Promise(r => setTimeout(r, 90));
                if (resolveQueuedPreview) resolveQueuedPreview();
                await new Promise(r => setTimeout(r, 10));
                const queuedInputVal = document.getElementById('share-import-input')?.value || '';

                // Double-clicking copy button preserves original HTML and restores cleanly
                const origCopy = ApiService.copyToClipboard;
                ApiService.copyToClipboard = async () => true;
                const copyBtn = document.getElementById('share-copy-link-btn');
                const initialCopyHtml = copyBtn ? copyBtn.innerHTML : '';
                if (copyBtn) {
                    await ShareController.copyShareLink('tdrive://s/ValidToken123', copyBtn);
                    await ShareController.copyShareLink('tdrive://s/ValidToken123', copyBtn);
                }
                const savedOrigHtmlCount = copyBtn ? copyBtn.dataset.originalHtml === initialCopyHtml : false;

                // ShareView uses data-tooltip-truncated="true" instead of native title attributes
                ShareView.renderShareList([{
                    id: 1,
                    title: 'NoNativeTitleShare',
                    share_token: 'tdrive://s/ValidToken123',
                    created_at_display: '2026-12-07 18:00',
                    folder_count: 0,
                    file_count: 1,
                    raw_size: 100,
                    size: '100 B',
                    structure_preview: [{ type: 'file', name: 'a.txt', size: 100 }],
                }], '');
                const nativeTitleCount = document.getElementById('share-list-body')?.querySelectorAll('[title]').length || 0;
                const previewTitleCount = document.getElementById('share-import-preview-modal')?.querySelectorAll('[title]').length
                    || document.getElementById('share-import-modal')?.querySelectorAll('[title]').length || 0;

                // reset() closes modals and disconnects IntersectionObserver
                ShareController.reset();
                const importModalClosedOnReset = document.getElementById('share-import-modal')?.classList.contains('hidden');
                const queuedClearedOnReset = ShareController._queuedIncomingLink === null;
                ApiService.copyToClipboard = origCopy;

                return {
                    previewStageVisible,
                    previewHeroText,
                    hasNotesInitially: initialTreeHtml.includes('notes.txt'),
                    filteredHasVacation: filteredHtml.includes('vacation_photo.jpg'),
                    filteredExcludesNotes: !filteredHtml.includes('notes.txt'),
                    collapsedCount,
                    cancelBtnEnabledDuringLoad,
                    cancelledReqIds,
                    previewStageVisibleAfterCancel,
                    errorStageVisible,
                    isOperatingAfter: ShareController._isOperating,
                    activeRequestIdAfter: ShareController._activeRequestId,
                    extractedMixed,
                    queuedStoredWhileBusy,
                    queuedInputVal,
                    savedOrigHtmlCount,
                    nativeTitleCount,
                    previewTitleCount,
                    importModalClosedOnReset,
                    queuedClearedOnReset,
                };
            } finally {
                ApiService.previewShare = origPreview;
                ApiService.importShare = origImport;
                ApiService.cancelShareOperation = origCancel;
                ShareController._isOperating = false;
                ShareController._activeRequestId = null;
                UIManager.toggleModal('share-import-modal', false);
                ShareController.reset();
            }
        """,
            timeout_ms=5000,
        )
        assert res["success"] is True, res
        val = res["value"]
        assert val["previewStageVisible"] is True
        assert "Alice" in val["previewHeroText"]
        assert val["hasNotesInitially"] is True
        assert val["filteredHasVacation"] is True
        assert val["filteredExcludesNotes"] is True
        assert val["collapsedCount"] == 1
        assert val["cancelBtnEnabledDuringLoad"] is True
        assert val["cancelledReqIds"] == ["req_import_cancel"]
        assert val["previewStageVisibleAfterCancel"] is True
        assert val["errorStageVisible"] is False
        assert val["isOperatingAfter"] is False
        assert val["activeRequestIdAfter"] is None
        assert val["extractedMixed"] == "tdrive://s/MixedToken9988"
        assert val["queuedStoredWhileBusy"] is True
        assert val["queuedInputVal"] == "tdrive://s/QueuedToken4455"
        assert val["savedOrigHtmlCount"] is True
        assert val["nativeTitleCount"] == 0
        assert val["previewTitleCount"] == 0
        assert val["importModalClosedOnReset"] is True
        assert val["queuedClearedOnReset"] is True


class TestUXEnhancementsBehavior:
    """Behavioral tests for desktop UX features: Toast/Undo, shortcuts, ContextMenu, Drop overlay, Empty state, Status bar, Settings autosave, and Details."""

    def test_toast_stack_and_delete_undo(self, js_env):
        res = js_env.eval_promise("""
            const origActionAppState = ActionController._appState;
            const origDelete = ApiService.deleteItems;
            const origRestore = ApiService.restoreItems;
            const origRefresh = ActionController._refreshAllCallback;
            const restoredBatches = [];

            ActionController._appState = AppState;
            ApiService.deleteItems = async (items) => ({ success: true, count: items.length });
            ApiService.restoreItems = async (items) => {
                restoredBatches.push(items);
                return { success: true };
            };
            ActionController._refreshAllCallback = async () => {};

            try {
                ToastManager.dismissAll();
                const shortToast = ToastManager.info('Short notice');
                const shortRemainingMs = ToastManager._activeToasts[ToastManager._activeToasts.length - 1]?.remainingMs || 0;
                const hasVisibleClass = shortToast.classList.contains('toast-visible');
                ToastManager.dismiss(shortToast);
                const hasLeavingClass = shortToast.classList.contains('toast-leaving');
                ToastManager.dismissAll();

                for (let i = 1; i <= 6; i++) {
                    ToastManager.info(`Msg ${i}`, { duration: 10000 });
                }
                const cappedCount = ToastManager._activeToasts.length;
                ToastManager.dismissAll();

                AppState.selectedItems = [{ id: 101, type: 'file', name: 'report.pdf' }];
                await ActionController.handleDelete();

                const undoEntry = ToastManager._activeToasts[ToastManager._activeToasts.length - 1];
                const undoDurationMs = undoEntry?.remainingMs || 0;
                const undoBtn = document.querySelector('#toast-container .toast-action-btn');
                const hasUndoBtn = Boolean(undoBtn);
                undoBtn?.click();
                await new Promise(r => setTimeout(r, 30));

                return {
                    shortRemainingMs,
                    hasVisibleClass,
                    hasLeavingClass,
                    cappedCount,
                    undoDurationMs,
                    hasUndoBtn,
                    restoredBatches,
                };
            } finally {
                ToastManager.dismissAll();
                ActionController._appState = origActionAppState;
                ApiService.deleteItems = origDelete;
                ApiService.restoreItems = origRestore;
                ActionController._refreshAllCallback = origRefresh;
                AppState.selectedItems = [];
            }
        """)
        assert res["success"] is True, res
        val = res["value"]
        assert val["shortRemainingMs"] <= 2200
        assert val["hasVisibleClass"] is True
        assert val["hasLeavingClass"] is True
        assert val["cappedCount"] == 4
        assert val["undoDurationMs"] >= 5000
        assert val["hasUndoBtn"] is True
        assert val["restoredBatches"] == [[{"id": 101, "type": "file"}]]

    def test_sidebar_music_card_position_and_redesign(self, js_env):
        res = js_env.eval_promise("""
            const pill = document.getElementById('audio-mini-pill');
            const insideSidebar = Boolean(pill && pill.closest('#context-sidebar'));
            const afterTree = Boolean(pill && pill.previousElementSibling?.classList.contains('file-tree-nav'));
            const beforeTransfer = Boolean(pill && pill.nextElementSibling?.id === 'sidebar-transfer-status');

            const origTrack = AudioPlayerHandler._currentTrack;
            const origState = AudioPlayerHandler._playbackState;
            const origMs = AudioPlayerHandler._currentMs;
            const origDur = AudioPlayerHandler._durationMs;

            try {
                AudioPlayerHandler._currentTrack = { id: 77, name: 'midnight.flac', size: '18 MB' };
                AudioPlayerHandler._playbackState = 'playing';
                AudioPlayerHandler._currentMs = 30000;
                AudioPlayerHandler._durationMs = 120000;
                AudioPlayerHandler._renderTransportUI();

                const pillHasPlaying = pill.classList.contains('is-playing');
                const subText = document.getElementById('audio-mini-subtitle')?.textContent || '';
                const playLabel = document.getElementById('audio-mini-play-label')?.textContent || '';
                const progressTransform = document.getElementById('audio-mini-progress-fill')?.style.transform || '';

                return {
                    insideSidebar,
                    afterTree,
                    beforeTransfer,
                    pillHasPlaying,
                    subText,
                    playLabelLen: playLabel.length,
                    progressTransform,
                };
            } finally {
                AudioPlayerHandler._currentTrack = origTrack;
                AudioPlayerHandler._playbackState = origState;
                AudioPlayerHandler._currentMs = origMs;
                AudioPlayerHandler._durationMs = origDur;
                AudioPlayerHandler._renderTransportUI();
            }
        """)
        assert res["success"] is True, res
        val = res["value"]
        assert val["insideSidebar"] is True
        assert val["afterTree"] is True
        assert val["beforeTransfer"] is True
        assert val["pillHasPlaying"] is True
        assert val["subText"] == "00:30 / 02:00"
        assert val["playLabelLen"] > 0
        assert val["progressTransform"] == "scaleX(0.25)"

    def test_help_center_tabs_search_actions_and_diagnostics(self, js_env):
        res = js_env.eval_promise("""
            const origGetDiag = ApiService.getSystemDiagnostics;
            const origClearCache = ApiService.clearPreviewCache;
            const origForceSync = ApiService.forceCloudSync;
            const origCopy = ApiService.copyToClipboard;
            const origPage = AppState.currentPage;
            let copiedReport = '';
            let syncCalls = 0;

            ApiService.getSystemDiagnostics = async () => ({
                success: true,
                connected: true,
                relay_ready: true,
                storage_groups_count: 2,
                active_group_index: 1,
                group_msg_count: 120,
                max_group_messages: 995000,
                worker_bots_total: 3,
                worker_bots_connected: 2,
                has_pending_db_sync: false,
                preview_cache_bytes: 2048,
                thumb_cache_bytes: 1024,
                platform: 'Windows 11',
                python_version: '3.12.10'
            });
            ApiService.clearPreviewCache = async () => ({ success: true, cleared_entries: 4, freed_bytes: 2048 });
            ApiService.forceCloudSync = async () => { syncCalls += 1; return { success: true, synced_main: true }; };
            ApiService.copyToClipboard = async (txt) => { copiedReport = String(txt || ''); return true; };

            try {
                HelpCenter.init();
                document.getElementById('help-btn').click();
                await new Promise(r => setTimeout(r, 20));
                const openAfterBtn = HelpCenter.isOpen();

                // Filter content across guides, shortcuts, and FAQ
                const searchInput = document.getElementById('help-search-input');
                searchInput.value = 'F2';
                searchInput.dispatchEvent(new Event('input', { bubbles: true }));
                const matchingShortcuts = document.querySelectorAll('#help-panel-shortcuts .help-shortcut-row:not(.hidden)').length;
                const guidesHiddenForF2 = document.getElementById('help-panel-guides').classList.contains('hidden');

                searchInput.value = 'zzzz_nonexistent_topic_zzzz';
                searchInput.dispatchEvent(new Event('input', { bubbles: true }));
                const emptyVisible = !document.getElementById('help-search-empty').classList.contains('hidden');

                document.getElementById('help-search-clear-btn').click();
                const emptyHiddenAfterClear = document.getElementById('help-search-empty').classList.contains('hidden');

                // Switch to Diagnostics tab -> loads & renders live telemetry + maintenance actions
                document.querySelector('#help-tabs [data-help-tab="diagnostics"]').click();
                await new Promise(r => setTimeout(r, 40));
                const diagText = document.getElementById('help-diag-grid')?.textContent || '';

                document.getElementById('help-sync-now-btn').click();
                await new Promise(r => setTimeout(r, 30));
                document.getElementById('help-clear-cache-btn').click();
                await new Promise(r => setTimeout(r, 30));
                document.getElementById('help-copy-diag-btn').click();
                await new Promise(r => setTimeout(r, 20));

                // Quick action navigates cleanly and closes Help Center
                document.querySelector('#help-tabs [data-help-tab="guides"]').click();
                document.querySelector('[data-help-action="goto-transfer"]').click();
                const closedAfterAction = !HelpCenter.isOpen();
                const navigatedPage = AppState.currentPage;

                // F1 opens Help Center and Escape closes it
                document.dispatchEvent(new KeyboardEvent('keydown', { key: 'F1', bubbles: true }));
                const openedByF1 = HelpCenter.isOpen();
                document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
                const closedByEsc = !HelpCenter.isOpen();

                return {
                    openAfterBtn,
                    matchingShortcuts,
                    guidesHiddenForF2,
                    emptyVisible,
                    emptyHiddenAfterClear,
                    hasBotCountInDiag: diagText.includes('2 / 3'),
                    syncCalls,
                    copiedHasHeader: copiedReport.includes('TDrive Diagnostics Report'),
                    closedAfterAction,
                    navigatedPage,
                    openedByF1,
                    closedByEsc,
                };
            } finally {
                HelpCenter.close();
                ToastManager?.dismissAll?.();
                ApiService.getSystemDiagnostics = origGetDiag;
                ApiService.clearPreviewCache = origClearCache;
                ApiService.forceCloudSync = origForceSync;
                ApiService.copyToClipboard = origCopy;
                if (typeof window.switchPage === 'function') window.switchPage(origPage || 'files');
            }
        """)
        assert res["success"] is True, res
        val = res["value"]
        assert val["openAfterBtn"] is True
        assert val["matchingShortcuts"] == 1
        assert val["guidesHiddenForF2"] is True
        assert val["emptyVisible"] is True
        assert val["emptyHiddenAfterClear"] is True
        assert val["hasBotCountInDiag"] is True
        assert val["syncCalls"] == 1
        assert val["copiedHasHeader"] is True
        assert val["closedAfterAction"] is True
        assert val["navigatedPage"] == "transfer"
        assert val["openedByF1"] is True
        assert val["closedByEsc"] is True

    def test_settings_and_help_diagnostics_live_component_sync(self, js_env):
        res = js_env.eval_promise("""
            const origGetDiag = ApiService.getSystemDiagnostics;
            const origGetTools = ApiService.getIngestToolsStatus;
            const origCopy = ApiService.copyToClipboard;
            let copied = '';

            SystemManager._components = {
                vlc: { id: 'vlc', installed: true, status: 'installed', approx_size_bytes: 1000 },
                LibreOffice: { id: 'LibreOffice', installed: false, status: 'missing', approx_size_bytes: 2000 },
                ffmpeg: { id: 'ffmpeg', installed: false, status: 'missing', approx_size_bytes: 68000000 },
            };
            SystemManager._ingestTools = {
                success: true,
                ytdlp: { installed: false, status: 'missing', version: '' },
                deno: { installed: false, status: 'missing' },
            };
            ApiService.getIngestToolsStatus = async () => ({
                success: true,
                ytdlp: { installed: true, status: 'installed', version: '2026.12.15' },
                deno: { installed: true, status: 'installed' },
            });
            ApiService.getSystemDiagnostics = async () => ({
                success: true,
                app_version: '2.2.2',
                connected: true,
                relay_ready: true,
                storage_groups_count: 1,
                active_group_index: 1,
                group_msg_count: 5,
                max_group_messages: 995000,
                worker_bots_total: 2,
                worker_bots_connected: 2,
                has_pending_db_sync: false,
                preview_cache_bytes: 0,
                thumb_cache_bytes: 0,
                components: SystemManager._components,
                ingest_tools: SystemManager._ingestTools,
                platform: 'Windows 11',
                python_version: '3.12.10',
            });
            ApiService.copyToClipboard = async (txt) => { copied = String(txt || ''); return true; };

            try {
                HelpCenter.init();
                HelpCenter.open('diagnostics');
                await new Promise(r => setTimeout(r, 40));

                // 1. Live forced download progress for FFmpeg, yt-dlp, and Deno updates Settings AND Diagnostics immediately
                SystemManager._applyLiveComponentProgress({
                    component: 'ffmpeg',
                    status: 'downloading',
                    progress: 35,
                    downloaded_bytes: 24000000,
                    total_bytes: 68000000,
                    speed_bps: 2000000,
                });
                SystemManager._applyLiveComponentProgress({
                    component: 'yt-dlp',
                    status: 'downloading',
                    progress: 68,
                    downloaded_bytes: 12000000,
                    total_bytes: 18000000,
                    speed_bps: 1500000,
                    version: '2026.12.15',
                });

                const compHtmlDownloading = document.getElementById('settings-components-list')?.innerHTML || '';
                const toolsHtmlDownloading = document.getElementById('settings-ingest-tools-list')?.innerHTML || '';
                const diagTextDownloading = document.getElementById('help-diag-grid')?.textContent || '';

                // 2. Finish installing ffmpeg, yt-dlp, deno
                SystemManager._applyLiveComponentProgress({
                    component: 'ffmpeg',
                    status: 'installed',
                    progress: 100,
                });
                SystemManager._applyLiveComponentProgress({
                    component: 'yt-dlp',
                    status: 'installed',
                    progress: 100,
                    version: '2026.12.15',
                });
                SystemManager._applyLiveComponentProgress({
                    component: 'deno',
                    status: 'installed',
                    progress: 100,
                });
                await new Promise(r => setTimeout(r, 30));

                await HelpCenter.handleCopyDiagnostics();
                const diagHtmlDone = document.getElementById('help-diag-grid')?.innerHTML || '';

                return {
                    settingsHasFfPct: compHtmlDownloading.includes('35%') && compHtmlDownloading.includes('width:35%'),
                    settingsHasYtPct: toolsHtmlDownloading.includes('68%') && toolsHtmlDownloading.includes('width:68%'),
                    diagShowsLivePct: diagTextDownloading.includes('35%') && diagTextDownloading.includes('68%'),
                    diagHasAllFourEngines:
                        diagHtmlDone.includes('VLC') &&
                        diagHtmlDone.includes('LibreOffice') &&
                        diagHtmlDone.includes('FFmpeg') &&
                        diagHtmlDone.includes('yt-dlp'),
                    copiedHasFfAndYt:
                        copied.includes('FFmpeg Engine Installed: true') &&
                        copied.includes('yt-dlp Engine Installed: true (v2026.12.15)') &&
                        copied.includes('Deno Runtime Installed: true'),
                };
            } finally {
                HelpCenter.close();
                ToastManager?.dismissAll?.();
                ApiService.getSystemDiagnostics = origGetDiag;
                ApiService.getIngestToolsStatus = origGetTools;
                ApiService.copyToClipboard = origCopy;
            }
        """)
        assert res["success"] is True, res
        val = res["value"]
        assert val["settingsHasFfPct"] is True
        assert val["settingsHasYtPct"] is True
        assert val["diagShowsLivePct"] is True
        assert val["diagHasAllFourEngines"] is True
        assert val["copiedHasFfAndYt"] is True

    def test_shift_select_ctrl_a_and_modal_escape(self, js_env):
        res = js_env.eval_promise("""
            const savedFolder = AppState.currentFolderId;
            const savedContents = AppState.currentFolderContents;
            const savedMap = new Map(AppState.folderMap);

            try {
                AppState.folderMap.set(1, { id: 1, name: 'Root', parent_id: null, folder_type: 'normal' });
                AppState.currentFolderId = 1;
                AppState.currentFolderContents = {
                    folders: [],
                    files: [
                        { id: 11, name: 'a.txt', size: '100 B', raw_size: 100, modif_date: '2026-11-29' },
                        { id: 12, name: 'b.txt', size: '200 B', raw_size: 200, modif_date: '2026-11-29' },
                        { id: 13, name: 'c.txt', size: '300 B', raw_size: 300, modif_date: '2026-11-29' },
                        { id: 14, name: 'd.txt', size: '400 B', raw_size: 400, modif_date: '2026-11-29' }
                    ]
                };
                FileListHandler.sortAndRender(AppState);

                const items = Array.from(document.querySelectorAll('#file-list-body .file-item'));
                items[0].dispatchEvent(new MouseEvent('click', { bubbles: true, detail: 1 }));
                items[2].dispatchEvent(new MouseEvent('click', { bubbles: true, detail: 1, shiftKey: true }));
                const afterShiftIds = AppState.selectedItems.map(i => i.id);

                FileListHandler.selectAll(AppState);
                const afterSelectAllCount = AppState.selectedItems.length;

                const confirmPromise = UIModals.showConfirm('Delete?', 'Confirm delete');
                document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
                const confirmResult = await confirmPromise;

                return { afterShiftIds, afterSelectAllCount, confirmResult };
            } finally {
                AppState.folderMap = savedMap;
                AppState.currentFolderId = savedFolder;
                AppState.currentFolderContents = savedContents;
                AppState.selectedItems = [];
                AppState.lastSelectedAnchorKey = null;
                FileListHandler.sortAndRender(AppState);
            }
        """)
        assert res["success"] is True, res
        val = res["value"]
        assert val["afterShiftIds"] == [11, 12, 13]
        assert val["afterSelectAllCount"] == 4
        assert val["confirmResult"] is False

    def test_context_menu_empty_state_drop_overlay_status_bar_and_zip_details(self, js_env):
        res = js_env.eval_promise("""
            const origActionAppState = ActionController._appState;
            const origActionUiModals = ActionController._uiModals;
            const savedFolder = AppState.currentFolderId;
            const savedContents = AppState.currentFolderContents;
            const savedMap = new Map(AppState.folderMap);
            const savedView = AppState.viewMode;
            const savedSort = { ...AppState.currentSort };

            ActionController._appState = AppState;
            ActionController._uiModals = UIModals;
            try {
                // 1. Empty normal folder state + status bar
                AppState.folderMap.set(1, { id: 1, name: 'MyCloud', parent_id: null, folder_type: 'normal' });
                AppState.folderMap.set(2, { id: 2, name: '__SHARED_ROOT__', parent_id: 1, folder_type: 'shared_root' });
                AppState.folderMap.set(3, { id: 3, name: '2026-11-29-Alice', parent_id: 2, folder_type: 'shared_import' });
                AppState.currentFolderId = 1;
                AppState.currentFolderContents = { folders: [], files: [] };
                FileListHandler.sortAndRender(AppState);

                const emptyStateCount = document.querySelectorAll('#file-list-body .file-list-empty-state').length;
                const emptyStatusText = document.getElementById('file-status-summary')?.textContent || '';

                // 2. Populated folder status bar + selection status + zip double-click opens details with Download button
                AppState.currentFolderContents = {
                    folders: [],
                    files: [{ id: 55, name: 'bundle.zip', size: '1.5 KB', raw_size: 1536, modif_date: '2026-11-29' }]
                };
                FileListHandler.sortAndRender(AppState);
                const populatedSummary = document.getElementById('file-status-summary')?.textContent || '';

                const zipEl = document.querySelector('#file-list-body .file-item[data-id="55"]');
                zipEl.dispatchEvent(new MouseEvent('click', { bubbles: true, detail: 1 }));
                const selectionStatus = document.getElementById('file-status-selection')?.textContent || '';

                zipEl.dispatchEvent(new MouseEvent('dblclick', { bubbles: true }));
                const detailsModalOpen = !document.getElementById('alert-modal').classList.contains('hidden');
                const detailsHasExtraDownloadBtn = Boolean(document.getElementById('alert-extra-btn'));
                document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));

                // 3. ContextMenuManager on item (rename enabled in normal folder) & Escape dismissal
                zipEl.dispatchEvent(new MouseEvent('contextmenu', { bubbles: true, cancelable: true, clientX: 120, clientY: 120 }));
                const itemMenuOpen = ContextMenuManager.isOpen();
                const hasRenameItem = Boolean(document.querySelector('#tdrive-context-menu [data-menu-id="rename"]'));
                document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
                const closedAfterEsc = !ContextMenuManager.isOpen();

                // 4. ContextMenuManager & External Drop Overlay inside read-only shared zone
                AppState.currentFolderId = 3;
                AppState.currentFolderContents = { folders: [], files: [] };
                FileListHandler.sortAndRender(AppState);
                document.getElementById('file-list-body').dispatchEvent(
                    new MouseEvent('contextmenu', { bubbles: true, cancelable: true, clientX: 150, clientY: 150 })
                );
                const sharedUploadBtn = document.querySelector('#tdrive-context-menu [data-menu-id="upload-file"]');
                const sharedUploadDisabled = Boolean(sharedUploadBtn && sharedUploadBtn.disabled);
                ContextMenuManager.hide();

                window.updateExternalDropOverlay(true);
                const overlay = document.getElementById('external-drop-overlay');
                const dropVisibleInShared = !overlay.classList.contains('hidden');
                const dropBlockedInShared = overlay.classList.contains('is-blocked');
                window.updateExternalDropOverlay(false);
                const dropHiddenAfter = overlay.classList.contains('hidden');

                return {
                    emptyStateCount,
                    emptyStatusText,
                    populatedSummary,
                    selectionStatus,
                    detailsModalOpen,
                    detailsHasExtraDownloadBtn,
                    itemMenuOpen,
                    hasRenameItem,
                    closedAfterEsc,
                    sharedUploadDisabled,
                    dropVisibleInShared,
                    dropBlockedInShared,
                    dropHiddenAfter
                };
            } finally {
                ContextMenuManager.hide();
                window.updateExternalDropOverlay(false);
                ActionController._appState = origActionAppState;
                ActionController._uiModals = origActionUiModals;
                AppState.folderMap = savedMap;
                AppState.currentFolderId = savedFolder;
                AppState.currentFolderContents = savedContents;
                AppState.viewMode = savedView;
                AppState.currentSort = savedSort;
                AppState.selectedItems = [];
                document.getElementById('alert-modal')?.classList.add('hidden');
                FileListHandler.sortAndRender(AppState);
            }
        """)
        assert res["success"] is True, res
        val = res["value"]
        assert val["emptyStateCount"] == 1
        assert len(val["emptyStatusText"]) > 0
        assert "1.5 KB" in val["populatedSummary"]
        assert "1.5 KB" in val["selectionStatus"]
        assert val["detailsModalOpen"] is True
        assert val["detailsHasExtraDownloadBtn"] is True
        assert val["itemMenuOpen"] is True
        assert val["hasRenameItem"] is True
        assert val["closedAfterEsc"] is True
        assert val["sharedUploadDisabled"] is True
        assert val["dropVisibleInShared"] is True
        assert val["dropBlockedInShared"] is True
        assert val["dropHiddenAfter"] is True


class TestTransferAuditFrontendRegressions:
    """Frontend regression checks for TransferModel, TransferManager, TransferView, and ActionController."""

    def test_transfer_model_defaults_restore_completion_and_reset(self, js_env):
        res = js_env.eval_promise("""
            const origAppState = TransferManager.AppState;
            const origApiService = TransferManager.ApiService;
            const origUIManager = TransferManager.UIManager;
            const origGetAllPaths = window._origGetCloudPath || TransferView._getCloudPath;

            try {
                TransferManager.AppState = { currentFolderId: 1, currentPage: 'files' };
                TransferManager.UIManager = UIManager;

                const defaultChunkSize = TransferModel.chunkSize;
                TransferModel.reset();

                TransferModel.restoreTasks({
                    dl_err: {
                        type: 'download',
                        is_folder: false,
                        status: 'failed',
                        total_size: 1000,
                        error_message: 'TASK_FAILED',
                        save_path: 'C:\\\\Downloads\\\\broken.zip',
                        db_id: 501,
                        file_details: { name: 'broken.zip' },
                        created_at: 1700000000,
                    }
                }, 'download');
                const restored = TransferModel.downloads.get('dl_err');
                const restoredMsg = restored ? restored.message : '';
                const restoredDestDir = restored ? restored.destinationDir : '';

                // Folder completion with transferred: 0 must not reset progress to 0
                TransferModel.uploads.set('ul_dir_1', {
                    id: 'ul_dir_1',
                    name: 'MyFolder',
                    size: 4096,
                    progress: 3500,
                    status: 'transferring',
                    isFolder: true,
                    feedbackShown: false,
                    alertShown: false,
                    type: 'upload',
                });
                TransferModel.updateTask({ id: 'ul_dir_1', transferred: 0, total: 4096, status: 'completed' });
                const folderDoneProgress = TransferModel.uploads.get('ul_dir_1').progress;

                // Folder card and completed history row must use folder tile & icon
                TransferView._getCloudPath = () => '/root';
                const cardEl = TransferView._createActiveCard(TransferModel.uploads.get('ul_dir_1'));
                const activeHasFolderTile = Boolean(cardEl.querySelector('.file-icon-lg.tile-folder'));
                const activeHasFolderIcon = Boolean(cardEl.querySelector('.file-icon-lg i.fa-folder'));

                TransferModel.uploadHistory.set('ul_hist_dir', {
                    id: 'ul_hist_dir',
                    name: 'ArchiveFolder',
                    size: 2048,
                    progress: 2048,
                    status: 'completed',
                    isFolder: true,
                    parentFolderId: 1,
                    completedAt: Date.now(),
                    type: 'upload',
                    targetExists: true,
                });
                TransferView.completedFilter = 'all';
                TransferView._completedListDirty = true;
                TransferView._renderCompletedList();
                const completedHasFolderTile = Boolean(document.querySelector('#list-completed .sm-icon.tile-folder'));
                const completedHasFolderIcon = Boolean(document.querySelector('#list-completed .sm-icon i.fa-folder'));

                // TransferManager.reset() clears all transfer state and intervals
                TransferManager.startUpdater();
                const hadIntervalBeforeReset = Boolean(TransferManager.updateInterval);
                TransferManager.reset();
                const countsAfterReset = {
                    uploads: TransferModel.uploads.size,
                    downloads: TransferModel.downloads.size,
                    uploadHistory: TransferModel.uploadHistory.size,
                    downloadHistory: TransferModel.downloadHistory.size,
                    intervalCleared: TransferManager.updateInterval === null,
                    destCleared: TransferModel.currentDownloadDestination === '',
                };

                return {
                    defaultChunkSize,
                    restoredMsg,
                    restoredDestDir,
                    folderDoneProgress,
                    activeHasFolderTile,
                    activeHasFolderIcon,
                    completedHasFolderTile,
                    completedHasFolderIcon,
                    hadIntervalBeforeReset,
                    countsAfterReset,
                };
            } finally {
                TransferManager.reset();
                TransferManager.AppState = origAppState;
                TransferManager.ApiService = origApiService;
                TransferManager.UIManager = origUIManager;
                TransferView._getCloudPath = origGetAllPaths;
            }
        """)
        assert res["success"] is True, res
        val = res["value"]
        assert val["defaultChunkSize"] == 8 * 1024 * 1024
        assert len(val["restoredMsg"]) > 0
        assert val["restoredDestDir"] == "C:/Downloads"
        assert val["folderDoneProgress"] == 4096
        assert val["activeHasFolderTile"] is True
        assert val["activeHasFolderIcon"] is True
        assert val["completedHasFolderTile"] is True
        assert val["completedHasFolderIcon"] is True
        assert val["hadIntervalBeforeReset"] is True
        assert val["countsAfterReset"] == {
            "uploads": 0,
            "downloads": 0,
            "uploadHistory": 0,
            "downloadHistory": 0,
            "intervalCleared": True,
            "destCleared": True,
        }

    def test_action_controller_download_detects_restored_duplicate_by_parent_dir(self, js_env):
        res = js_env.eval_promise("""
            const origActionAppState = ActionController._appState;
            const origActionApiService = ActionController._apiService;
            const origActionUiModals = ActionController._uiModals;
            const origDownloadItems = ApiService.downloadItems;
            const origSelectDir = ApiService.selectDirectory;
            const origGetSettings = ApiService.getSettings;
            const origShowAlert = UIModals.showAlert;
            const savedSelected = AppState.selectedItems;
            const savedFolder = AppState.currentFolderId;

            window._dupRestoredCalls = [];
            ApiService.downloadItems = function(items, dir) {
                window._dupRestoredCalls.push({ items, dir });
                return Promise.resolve({ success: true });
            };
            ApiService.getSettings = function() {
                return Promise.resolve({ useDefaultDownloadPath: true, defaultDownloadPath: 'C:\\\\Downloads\\\\' });
            };
            UIModals.showAlert = function() { return Promise.resolve(true); };
            ActionController._appState = AppState;
            ActionController._apiService = ApiService;
            ActionController._uiModals = UIModals;

            try {
                TransferModel.reset();
                TransferModel.restoreTasks({
                    restored_dl_1: {
                        type: 'download',
                        is_folder: false,
                        status: 'paused',
                        total_size: 100,
                        save_path: 'C:\\\\Downloads\\\\report.pdf',
                        db_id: 77,
                        file_details: { name: 'report.pdf' },
                        created_at: 1700000000,
                    }
                }, 'download');

                AppState.currentFolderId = 1;
                AppState.selectedItems = [
                    { id: 77, type: 'file', name: 'report.pdf', raw_size: 100 },
                    { id: 78, type: 'file', name: 'fresh.pdf', raw_size: 200 },
                ];

                await ActionController.handleDownload();
                return window._dupRestoredCalls;
            } finally {
                TransferModel.reset();
                ActionController._appState = origActionAppState;
                ActionController._apiService = origActionApiService;
                ActionController._uiModals = origActionUiModals;
                ApiService.downloadItems = origDownloadItems;
                ApiService.selectDirectory = origSelectDir;
                ApiService.getSettings = origGetSettings;
                UIModals.showAlert = origShowAlert;
                AppState.selectedItems = savedSelected;
                AppState.currentFolderId = savedFolder;
            }
        """)
        assert res["success"] is True, res
        calls = res["value"]
        assert len(calls) == 1
        assert len(calls[0]["items"]) == 1
        assert calls[0]["items"][0]["db_id"] == 78

    def test_api_service_timeout_cancels_request_and_reset_cleans_pending_operations(self, js_env):
        res = js_env.eval_promise("""
            const origBridge = window.tdrive_bridge;
            const cancelledReqIds = [];
            const makeSignal = () => {
                const listeners = new Set();
                return {
                    _listeners: listeners,
                    connect(fn) { listeners.add(fn); },
                    disconnect(fn) { listeners.delete(fn); },
                    emit(payload) { for (const fn of Array.from(listeners)) fn(payload); }
                };
            };

            const qReady = makeSignal();
            const shareDone = makeSignal();
            const shareProg = makeSignal();
            window.tdrive_bridge = {
                queryResultReady: qReady,
                share_operation_finished: shareDone,
                share_progress_updated: shareProg,
                slow_test_async: (_arg, reqId) => {},
                create_share_async: (_items, reqId) => {},
                cancel_request: (reqId) => { cancelledReqIds.push(reqId); return true; },
            };

            try {
                // 1. Timeout notifies backend via cancel_request and disconnects listener
                const timeoutRes = await ApiService._callBridgeSignalWithTimeout('slow_test_async', 'queryResultReady', 40, 'x');
                const timeoutListenerCount = qReady._listeners.size;

                // 2. resetPendingOperations() settles in-flight share ops and clears _mediaServerInfo
                ApiService._mediaServerInfo = { port: 12345, token: 'tok' };
                const pendingSharePromise = ApiService.createShare([{ id: 1, type: 'file' }]);
                const listenersBeforeReset = shareDone._listeners.size;
                ApiService.resetPendingOperations();
                const shareResAfterReset = await pendingSharePromise;
                const listenersAfterReset = shareDone._listeners.size;
                const mediaInfoAfterReset = ApiService._mediaServerInfo;

                return {
                    timeoutRes,
                    cancelledCount: cancelledReqIds.length,
                    timeoutListenerCount,
                    listenersBeforeReset,
                    shareResAfterReset,
                    listenersAfterReset,
                    mediaInfoAfterReset,
                };
            } finally {
                ApiService.resetPendingOperations();
                window.tdrive_bridge = origBridge;
            }
        """)
        assert res["success"] is True, res
        val = res["value"]
        assert val["timeoutRes"]["error_code"] == "TIMEOUT"
        assert val["cancelledCount"] == 1
        assert val["timeoutListenerCount"] == 0
        assert val["listenersBeforeReset"] == 1
        assert val["shareResAfterReset"] == {"success": False, "error_code": "CANCELLED"}
        assert val["listenersAfterReset"] == 0
        assert val["mediaInfoAfterReset"] is None

    def test_auto_faststart_toggle_and_hover_prewarm_video(self, js_env):
        res = js_env.eval_promise("""
            const origBridge = window.tdrive_bridge;
            const origModals = window.UIModals;
            const origI18n = window.i18n;
            const origPrewarmVideo = ApiService.prewarmVideo;
            const origGetVideoPreviewUrl = ApiService.getVideoPreviewUrl;
            const origPrewarmedMap = FileListView._prewarmedVideoAt;

            let popover = document.getElementById('settings-popover');
            const createdPopover = !popover;
            if (!popover) {
                document.body.insertAdjacentHTML('beforeend', `
                    <div id="settings-popover" class="hidden">
                        <div id="default-download-path-display"></div>
                        <button id="set-default-download-path-btn"></button>
                        <input type="checkbox" id="use-default-download-path-toggle" />
                        <select id="language-select"><option value="zh-TW">zh-TW</option></select>
                        <button id="save-settings-btn"></button>
                        <button id="restore-settings-btn"></button>
                    </div>
                `);
                popover = document.getElementById('settings-popover');
            }
            const createdToggle = !document.getElementById('auto-faststart-upload-toggle');
            if (createdToggle) {
                popover.insertAdjacentHTML('beforeend', '<input type="checkbox" id="auto-faststart-upload-toggle" />');
            }
            const toggle = document.getElementById('auto-faststart-upload-toggle');
            const itemEl = document.createElement('div');
            itemEl.className = 'file-grid-item';
            document.body.appendChild(itemEl);

            const createdOverlay = !document.getElementById('grid-hover-preview-overlay');
            if (createdOverlay) {
                document.body.insertAdjacentHTML(
                    'beforeend',
                    '<div id="grid-hover-preview-overlay" class="hidden">'
                    + '<img id="grid-hover-preview-thumb" class="hidden" />'
                    + '<img id="grid-hover-preview-media" class="hidden" />'
                    + '<div id="grid-hover-preview-caption"></div>'
                    + '</div>'
                );
            }
            const overlayEl = document.getElementById('grid-hover-preview-overlay');

            try {
                const savedCalls = [];
                window.UIModals = { showAlert: function() {} };
                window.i18n = { t: (k) => k, changeLanguage: () => Promise.resolve(), init: () => Promise.resolve(), locale: 'zh-TW' };
                const _origGetSettingsLocal2 = ApiService.getSettings;
                ApiService.getSettings = async () => ({
                    language: 'zh-TW',
                    autoFaststartOnUpload: false,
                });
                window.tdrive_bridge = {
                    save_setting: (k, v) => savedCalls.push({ k, v }),
                    restore_default_settings: () => {},
                };

                await SettingsHandler.loadAndApply();
                const loadedChecked = Boolean(toggle.checked);
                toggle.checked = true;
                SettingsHandler.save();

                const prewarmCalls = [];
                FileListView._prewarmedVideoAt = new Map();
                ApiService.prewarmVideo = (id) => prewarmCalls.push(id);
                ApiService.getVideoPreviewUrl = (id, ver) => `http://127.0.0.1:9999/preview/${id}?token=t` + (ver ? `&v=${ver}` : '');

                const item = { id: 777, type: 'file', name: 'movie.mp4', preview_msg_id: 99 };
                FileListView._startGridVideoPreview(itemEl, item);
                await new Promise((r) => setTimeout(r, FileListView.GRID_PREVIEW_HOVER_DELAY_MS + 60));
                FileListView._stopGridVideoPreview(itemEl);

                // Re-hover within 5s cooldown must be deduplicated.
                FileListView._startGridVideoPreview(itemEl, item);
                await new Promise((r) => setTimeout(r, FileListView.GRID_PREVIEW_HOVER_DELAY_MS + 60));
                FileListView._stopGridVideoPreview(itemEl);

                return { loadedChecked, savedCalls, prewarmCalls, delayMs: FileListView.GRID_PREVIEW_HOVER_DELAY_MS };
            } finally {
                FileListView._stopGridVideoPreview(itemEl);
                itemEl.remove();
                if (createdOverlay && overlayEl) overlayEl.remove();
                ApiService.prewarmVideo = origPrewarmVideo;
                ApiService.getVideoPreviewUrl = origGetVideoPreviewUrl;
                FileListView._prewarmedVideoAt = origPrewarmedMap;
                window.tdrive_bridge = origBridge;
                window.UIModals = origModals;
                window.i18n = origI18n;
                if (createdToggle && toggle) toggle.remove();
                if (createdPopover && popover) popover.remove();
            }
        """)
        assert res["success"] is True, res
        val = res["value"]
        assert val["loadedChecked"] is False
        assert {"k": "autoFaststartOnUpload", "v": "true"} in val["savedCalls"]
        assert val["prewarmCalls"] == [777]
        assert val["delayMs"] == 450
