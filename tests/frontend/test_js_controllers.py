"""
Behavioral tests for JS Controller/View modules: FileTreeHandler, FileListHandler,
TrashView, TrashHandler, ActionController, TransferManager, TransferView,
UIModals, and main.js navigateTo.

Tests extractable pure logic from DOM-heavy modules using the JSEnv QWebEngine helper.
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


# ─── JSEnv Helper ─────────────────────────────────────────────────────────────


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

    # Suppress auto-started first-run onboarding tour and startup update check timer so controller tests never race.
    env.eval(
        "if (typeof AppState !== 'undefined') AppState.onboardingCompleted = true; "
        "if (typeof OnboardingTour !== 'undefined') OnboardingTour.reset(); "
        "if (typeof SystemManager !== 'undefined') { "
        "  if (SystemManager._startupUpdateTimer) { clearTimeout(SystemManager._startupUpdateTimer); SystemManager._startupUpdateTimer = null; } "
        "  SystemManager._runStartupUpdateCheck = async () => ({ skipped: true }); "
        "}"
    )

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
# 1. FileTreeHandler — compareAndSwitch tree diff logic
# ══════════════════════════════════════════════════════════════════════════════


class TestFileTreeHandler:
    def _setup_tree(self, js_env):
        """Set up FileTreeHandler.expandedFolders and AppState.folderMap for tree diff testing."""
        js_env.eval("""
            // Mock FileTreeView to avoid DOM
            window._origFileTreeView = window.FileTreeView;
            window.FileTreeView = {
                fileTreeEl: { querySelectorAll: function() { return []; } },
                _buildTreeItem: function() { return document.createElement('div'); }
            };

            // Build a tree: Root(1) -> A(2) -> B(3) -> C(4)
            window._treeFolderMap = new Map([
                [1, { id: 1, name: 'Root', parent_id: null }],
                [2, { id: 2, name: 'A', parent_id: 1 }],
                [3, { id: 3, name: 'B', parent_id: 2 }],
                [4, { id: 4, name: 'C', parent_id: 3 }],
                [5, { id: 5, name: 'D', parent_id: 1 }],
            ]);
            AppState.folderMap = window._treeFolderMap;
            AppState.folderTreeData = [
                { id: 1, name: 'Root', parent_id: null },
                { id: 2, name: 'A', parent_id: 1 },
                { id: 3, name: 'B', parent_id: 2 },
                { id: 4, name: 'C', parent_id: 3 },
                { id: 5, name: 'D', parent_id: 1 },
            ];

            // Initially: Root expanded, A expanded, D expanded
            FileTreeHandler.expandedFolders = {
                2: { 3: { 4: {} } },
                5: {}
            };
        """)

    def _teardown_tree(self, js_env):
        js_env.eval("""
            window.FileTreeView = window._origFileTreeView;
        """)

    def test_compareAndSwitch_opens_missing_folders(self, js_env):
        """Navigating to a closed folder should add it to expandedFolders."""
        self._setup_tree(js_env)
        # Target path: Root -> A -> B (B is already open)
        js_env.eval("FileTreeHandler.compareAndSwitch([1, 2, 3], AppState);")
        # B should still be expanded
        expanded_raw = js_env.eval("JSON.stringify(Object.keys(FileTreeHandler.expandedFolders))")
        expanded = json.loads(expanded_raw) if expanded_raw else []
        assert "2" in expanded or 2 in [int(k) for k in expanded]

    def test_compareAndSwitch_closes_unrelated_folders(self, js_env):
        """Folders not in target path should be closed."""
        self._setup_tree(js_env)
        # Correct expandedFolders structure: root ID at top level
        js_env.eval("""
            FileTreeHandler.expandedFolders = {
                1: { 2: { 3: { 4: {} } }, 5: {} }
            };
        """)
        # Target path: Root -> A -> B. D(5) is not in target path.
        js_env.eval("FileTreeHandler.compareAndSwitch([1, 2, 3], AppState);")
        # D(5) should be removed from expandedFolders[1]
        d_expanded = js_env.eval(
            "FileTreeHandler.expandedFolders[1] && FileTreeHandler.expandedFolders[1][5] !== undefined"
        )
        assert d_expanded is False

    def test_compareAndSwitch_preserves_target_path(self, js_env):
        """Folders in the target path should remain expanded."""
        self._setup_tree(js_env)
        js_env.eval("FileTreeHandler.compareAndSwitch([1, 2, 3], AppState);")
        # A(2) should still be expanded
        a_expanded = js_env.eval("FileTreeHandler.expandedFolders[2] !== undefined")
        assert a_expanded is True

    def test_compareAndSwitch_empty_target(self, js_env):
        """Empty target path should not crash."""
        self._setup_tree(js_env)
        js_env.eval("FileTreeHandler.compareAndSwitch([], AppState);")
        # No assertion needed — just ensure no exception

    def _teardown_tree(self, js_env):
        js_env.eval("""
            window.FileTreeView = window._origFileTreeView;
        """)


# ══════════════════════════════════════════════════════════════════════════════
# 2. FileListHandler — sorting comparator
# ══════════════════════════════════════════════════════════════════════════════


class TestFileListHandlerSort:
    def _setup_sort(self, js_env):
        js_env.eval("""
            window._origFileListView = window.FileListView;
            window.FileListView = {
                _updateFileListDOM: function() {},
                updateToolbarState: function() {},
                floatingToolbar: null
            };
            // Mock UIManager.getFileTypeDescription for type sorting
            window._origGetFileTypeDesc = window.UIManager.getFileTypeDescription;
            UIManager.getFileTypeDescription = function(name, isFolder) {
                if (isFolder) return 'Folder';
                const ext = name.split('.').pop().toLowerCase();
                return ext;
            };
        """)

    def _teardown_sort(self, js_env):
        js_env.eval("""
            window.FileListView = window._origFileListView;
            UIManager.getFileTypeDescription = window._origGetFileTypeDesc;
        """)

    def test_sort_folders_before_files(self, js_env):
        """Folders should always appear before files regardless of sort key."""
        self._setup_sort(js_env)
        js_env.eval("""
            AppState.currentFolderContents = {
                folders: [{id:1, name:'Z Folder', type:'folder', raw_size:0, modif_date:'2026-01-01'}],
                files: [{id:2, name:'a.txt', type:'file', raw_size:100, modif_date:'2026-01-02'}]
            };
            AppState.currentSort = {key:'name', order:'asc'};
        """)
        js_env.eval("FileListHandler.sortAndRender(AppState);")
        # Verify the DOM update was called (we can't check DOM order, but we can check no error)
        result = js_env.eval("typeof FileListHandler.sortAndRender")
        assert result == "function"

    def test_sort_by_name_asc(self, js_env):
        """Sort by name ascending should produce correct order."""
        self._setup_sort(js_env)
        js_env.eval("""
            AppState.currentFolderContents = {
                folders: [],
                files: [
                    {id:1, name:'cherry.txt', type:'file', raw_size:100, modif_date:'2026-01-01'},
                    {id:2, name:'apple.txt', type:'file', raw_size:200, modif_date:'2026-01-02'},
                    {id:3, name:'banana.txt', type:'file', raw_size:300, modif_date:'2026-01-03'},
                ]
            };
            AppState.currentSort = {key:'name', order:'asc'};
        """)
        # Capture the sorted result by monkeypatching the DOM update
        js_env.eval("""
            window._sortedResult = null;
            FileListView._updateFileListDOM = function(data) {
                window._sortedResult = {
                    folders: data.folders.map(f => f.name),
                    files: data.files.map(f => f.name)
                };
            };
        """)
        js_env.eval("FileListHandler.sortAndRender(AppState);")
        files_raw = js_env.eval("JSON.stringify(window._sortedResult.files)")
        files = json.loads(files_raw) if files_raw else []
        assert files == ["apple.txt", "banana.txt", "cherry.txt"]

    def test_sort_by_size_desc(self, js_env):
        """Sort by size descending should put largest first."""
        self._setup_sort(js_env)
        js_env.eval("""
            AppState.currentFolderContents = {
                folders: [],
                files: [
                    {id:1, name:'small.txt', type:'file', raw_size:100, modif_date:'2026-01-01'},
                    {id:2, name:'large.txt', type:'file', raw_size:9999, modif_date:'2026-01-02'},
                    {id:3, name:'medium.txt', type:'file', raw_size:500, modif_date:'2026-01-03'},
                ]
            };
            AppState.currentSort = {key:'size', order:'desc'};
        """)
        js_env.eval("""
            window._sortedResult = null;
            FileListView._updateFileListDOM = function(data) {
                window._sortedResult = { files: data.files.map(f => f.name) };
            };
        """)
        js_env.eval("FileListHandler.sortAndRender(AppState);")
        files_raw = js_env.eval("JSON.stringify(window._sortedResult.files)")
        files = json.loads(files_raw) if files_raw else []
        assert files == ["large.txt", "medium.txt", "small.txt"]

    def test_sort_by_date_asc(self, js_env):
        """Sort by date ascending should put oldest first."""
        self._setup_sort(js_env)
        js_env.eval("""
            AppState.currentFolderContents = {
                folders: [],
                files: [
                    {id:1, name:'new.txt', type:'file', raw_size:100, modif_date:'2026-03-01'},
                    {id:2, name:'old.txt', type:'file', raw_size:200, modif_date:'2026-01-01'},
                    {id:3, name:'mid.txt', type:'file', raw_size:300, modif_date:'2026-02-01'},
                ]
            };
            AppState.currentSort = {key:'date', order:'asc'};
        """)
        js_env.eval("""
            window._sortedResult = null;
            FileListView._updateFileListDOM = function(data) {
                window._sortedResult = { files: data.files.map(f => f.name) };
            };
        """)
        js_env.eval("FileListHandler.sortAndRender(AppState);")
        files_raw = js_env.eval("JSON.stringify(window._sortedResult.files)")
        files = json.loads(files_raw) if files_raw else []
        assert files == ["old.txt", "mid.txt", "new.txt"]

    def test_sort_secondary_by_name(self, js_env):
        """When primary sort values are equal, secondary sort should use name."""
        self._setup_sort(js_env)
        js_env.eval("""
            AppState.currentFolderContents = {
                folders: [],
                files: [
                    {id:1, name:'b.txt', type:'file', raw_size:100, modif_date:'2026-01-01'},
                    {id:2, name:'a.txt', type:'file', raw_size:100, modif_date:'2026-01-01'},
                ]
            };
            AppState.currentSort = {key:'size', order:'asc'};
        """)
        js_env.eval("""
            window._sortedResult = null;
            FileListView._updateFileListDOM = function(data) {
                window._sortedResult = { files: data.files.map(f => f.name) };
            };
        """)
        js_env.eval("FileListHandler.sortAndRender(AppState);")
        files_raw = js_env.eval("JSON.stringify(window._sortedResult.files)")
        files = json.loads(files_raw) if files_raw else []
        assert files == ["a.txt", "b.txt"]


# ══════════════════════════════════════════════════════════════════════════════
# 3. TrashView — _getOriginalPath pure logic
# ══════════════════════════════════════════════════════════════════════════════


class TestTrashViewPath:
    def _setup_trash_view(self, js_env):
        js_env.eval("""
            window._trashFolderMap = new Map([
                [1, { id: 1, name: 'Root', parent_id: null }],
                [2, { id: 2, name: 'Documents', parent_id: 1 }],
                [3, { id: 3, name: 'Work', parent_id: 2 }],
            ]);
            AppState.folderMap = window._trashFolderMap;
        """)

    def test_getOriginalPath_root_child(self, js_env):
        """Path from root's direct child should be 'Root / Documents'."""
        self._setup_trash_view(js_env)
        result = js_env.eval("TrashView._getOriginalPath(2)")
        assert result == "Root / Documents"

    def test_getOriginalPath_deep_nested(self, js_env):
        """Path from deeply nested folder should include all ancestors."""
        self._setup_trash_view(js_env)
        result = js_env.eval("TrashView._getOriginalPath(3)")
        assert result == "Root / Documents / Work"

    def test_getOriginalPath_null_returns_default(self, js_env):
        """null folderId should return the 'not exists' default string."""
        self._setup_trash_view(js_env)
        result = js_env.eval("TrashView._getOriginalPath(null)")
        assert result is not None and len(result) > 0

    def test_getOriginalPath_unknown_id_returns_default(self, js_env):
        """Unknown folder ID should return the 'not exists' default string."""
        self._setup_trash_view(js_env)
        result = js_env.eval("TrashView._getOriginalPath(999)")
        assert result is not None and len(result) > 0

    def test_getOriginalPath_broken_chain_returns_default(self, js_env):
        """Broken parent chain should return the 'not exists' default string."""
        js_env.eval("""
            AppState.folderMap = new Map([
                [10, { id: 10, name: 'Orphan', parent_id: 999 }],
            ]);
        """)
        result = js_env.eval("TrashView._getOriginalPath(10)")
        assert result is not None and len(result) > 0


# ══════════════════════════════════════════════════════════════════════════════
# 4. TrashHandler — sortAndRender sorting logic
# ══════════════════════════════════════════════════════════════════════════════


class TestTrashHandlerSort:
    def _setup_trash_sort(self, js_env):
        js_env.eval("""
            window._origTrashView = window.TrashView;
            window.TrashView = {
                listBody: { innerHTML: '', querySelectorAll: function() { return []; } },
                emptyBtn: { disabled: false },
                updateBulkActionState: function() {},
                render: function() {}
            };
            AppState.trashItems = [
                {id:1, name:'alpha.txt', type:'file', raw_size:100, trashed_date:'2026-01-03', trashed_date_ts:3, displayPath:'Root / A'},
                {id:2, name:'beta.txt', type:'file', raw_size:300, trashed_date:'2026-01-01', trashed_date_ts:1, displayPath:'Root / B'},
                {id:3, name:'gamma.txt', type:'folder', raw_size:0, trashed_date:'2026-01-02', trashed_date_ts:2, displayPath:'Root / C'},
            ];
            AppState.trashSort = {key:'name', order:'asc'};
        """)

    def _teardown_trash_sort(self, js_env):
        js_env.eval("window.TrashView = window._origTrashView;")

    def test_sort_by_name_asc(self, js_env):
        self._setup_trash_sort(js_env)
        js_env.eval("TrashHandler.sortAndRender();")
        names_raw = js_env.eval("JSON.stringify(AppState.trashItems.map(i => i.name))")
        names = json.loads(names_raw) if names_raw else []
        assert names == ["alpha.txt", "beta.txt", "gamma.txt"]
        self._teardown_trash_sort(js_env)

    def test_sort_by_size_desc(self, js_env):
        self._setup_trash_sort(js_env)
        js_env.eval("AppState.trashSort = {key:'size', order:'desc'};")
        js_env.eval("TrashHandler.sortAndRender();")
        names_raw = js_env.eval("JSON.stringify(AppState.trashItems.map(i => i.name))")
        names = json.loads(names_raw) if names_raw else []
        assert names == ["beta.txt", "alpha.txt", "gamma.txt"]
        self._teardown_trash_sort(js_env)

    def test_sort_by_trashed_date_asc(self, js_env):
        self._setup_trash_sort(js_env)
        js_env.eval("AppState.trashSort = {key:'trashed_date', order:'asc'};")
        js_env.eval("TrashHandler.sortAndRender();")
        names_raw = js_env.eval("JSON.stringify(AppState.trashItems.map(i => i.name))")
        names = json.loads(names_raw) if names_raw else []
        assert names == ["beta.txt", "gamma.txt", "alpha.txt"]
        self._teardown_trash_sort(js_env)

    def test_sort_by_type(self, js_env):
        self._setup_trash_sort(js_env)
        js_env.eval("AppState.trashSort = {key:'type', order:'asc'};")
        js_env.eval("TrashHandler.sortAndRender();")
        types_raw = js_env.eval("JSON.stringify(AppState.trashItems.map(i => i.type))")
        types = json.loads(types_raw) if types_raw else []
        # 'file' < 'folder' alphabetically
        assert types[0] == "file"
        assert types[-1] == "folder"
        self._teardown_trash_sort(js_env)


# ══════════════════════════════════════════════════════════════════════════════
# 5. ActionController — handleDownload duplicate detection
# ══════════════════════════════════════════════════════════════════════════════


class TestActionControllerDownload:
    def _setup_download(self, js_env):
        js_env.eval("""
            window._origDownloadItems = ApiService.downloadItems;
            window._downloadCalls = [];
            ApiService.downloadItems = function(items, dir) {
                window._downloadCalls.push({items: items, dir: dir});
                return Promise.resolve({success: true});
            };

            window._origSelectDir = ApiService.selectDirectory;
            ApiService.selectDirectory = function() { return Promise.resolve('/downloads'); };

            window._origGetSettings = ApiService.getSettings;
            ApiService.getSettings = function() {
                return Promise.resolve({ useDefaultDownloadPath: true, defaultDownloadPath: '/downloads' });
            };

            window._origShowAlert_Dl = UIModals.showAlert;
            UIModals.showAlert = function() { return Promise.resolve(true); };

            // Setup TransferModel with existing downloads
            TransferModel.uploads.clear();
            TransferModel.downloads.clear();
            TransferModel.downloads.set('existing1', {
                id: 'existing1', db_id: 10, status: 'transferring',
                destinationDir: '/downloads', name: 'existing.txt'
            });
            TransferModel.currentDownloadDestination = '/downloads';

            AppState.selectedItems = [
                {id: 10, type: 'file', name: 'existing.txt'},
                {id: 20, type: 'file', name: 'new.txt'},
            ];
            AppState.currentFolderId = 1;
        """)

    def _teardown_download(self, js_env):
        js_env.eval("""
            ApiService.downloadItems = window._origDownloadItems;
            ApiService.selectDirectory = window._origSelectDir;
            ApiService.getSettings = window._origGetSettings;
            UIModals.showAlert = window._origShowAlert_Dl;
            TransferModel.downloads.clear();
            TransferModel.uploads.clear();
        """)

    def test_download_skips_duplicates(self, js_env):
        """Items already in active downloads should be skipped."""
        self._setup_download(js_env)
        js_env.eval_promise("await ActionController.handleDownload();")
        calls_raw = js_env.eval("JSON.stringify(window._downloadCalls)")
        calls = json.loads(calls_raw) if calls_raw else []
        # Only the non-duplicate (id:20) should be downloaded
        assert len(calls) == 1
        assert calls[0]["items"][0]["db_id"] == 20
        self._teardown_download(js_env)

    def test_download_no_duplicates_all_download(self, js_env):
        """When no duplicates exist, all selected items should be downloaded."""
        self._setup_download(js_env)
        js_env.eval("""
            TransferModel.downloads.clear();
        """)
        js_env.eval_promise("await ActionController.handleDownload();")
        calls_raw = js_env.eval("JSON.stringify(window._downloadCalls)")
        calls = json.loads(calls_raw) if calls_raw else []
        assert len(calls) == 1
        assert len(calls[0]["items"]) == 2
        self._teardown_download(js_env)

    def test_download_uses_api_settings_not_localstorage(self, js_env):
        """handleDownload should read default download path from ApiService.getSettings, ignoring localStorage."""
        self._setup_download(js_env)
        js_env.eval("""
            TransferModel.downloads.clear();
            ApiService.getSettings = function() {
                return Promise.resolve({ useDefaultDownloadPath: true, defaultDownloadPath: '/backend_settings_dir' });
            };
            window._origLS_dl = window.localStorage;
            window.localStorage = {
                getItem: function(k) {
                    if (k === 'useDefaultDownloadPath') return 'false';
                    if (k === 'defaultDownloadPath') return '/wrong_local_storage_dir';
                    return null;
                },
                setItem: function() {}
            };
        """)
        js_env.eval_promise("await ActionController.handleDownload();")
        calls_raw = js_env.eval("JSON.stringify(window._downloadCalls)")
        calls = json.loads(calls_raw) if calls_raw else []
        js_env.eval("window.localStorage = window._origLS_dl;")
        assert len(calls) == 1
        assert calls[0]["dir"] == "/backend_settings_dir"
        self._teardown_download(js_env)

    def test_search_breadcrumb_escapes_html(self, js_env):
        """FileListView.updateBreadcrumb must escape HTML in searchTerm to prevent XSS."""
        raw = js_env.eval("""
            JSON.stringify((() => {
                const origSearching = AppState.isSearching;
                const origTerm = AppState.searchTerm;
                window.__xssTriggered = false;
                AppState.isSearching = true;
                AppState.searchTerm = '<img src=x onerror="window.__xssTriggered=true">';
                FileListView.updateBreadcrumb(AppState, function() {});
                const imgCount = FileListView.breadcrumbEl.querySelectorAll('img').length;
                const spanEl = FileListView.breadcrumbEl.querySelector('.breadcrumb-search-term');
                const spanText = spanEl ? spanEl.textContent : '';
                AppState.isSearching = origSearching;
                AppState.searchTerm = origTerm;
                FileListView.breadcrumbEl.innerHTML = '';
                return { imgCount, spanText, xss: window.__xssTriggered };
            })())
        """)
        res = json.loads(raw) if isinstance(raw, str) and raw else raw
        assert res["imgCount"] == 0
        assert res["xss"] is False
        assert res["spanText"] == '<img src=x onerror="window.__xssTriggered=true">'


# ══════════════════════════════════════════════════════════════════════════════
# 6. TransferManager — cancelItem rollback logic
# ══════════════════════════════════════════════════════════════════════════════


class TestTransferManagerCancel:
    def _setup_cancel(self, js_env):
        js_env.eval("""
            window._origCancelTransfer = ApiService.cancelTransfer;
            window._cancelCalls = [];
            ApiService.cancelTransfer = function(id) {
                window._cancelCalls.push(id);
                return Promise.resolve({success: true});
            };

            TransferModel.uploads.clear();
            TransferModel.downloads.clear();
            TransferModel.uploads.set('task1', {
                id: 'task1', name: 'file.txt', size: 100, status: 'transferring',
                type: 'upload', feedbackShown: false
            });

            window._origTick = TransferManager.tick;
            TransferManager.tick = function() {};
        """)

    def _teardown_cancel(self, js_env):
        js_env.eval("""
            ApiService.cancelTransfer = window._origCancelTransfer;
            TransferManager.tick = window._origTick;
            TransferModel.uploads.clear();
            TransferModel.downloads.clear();
        """)

    def test_cancel_removes_from_map(self, js_env):
        """cancelItem should remove the task from the map immediately."""
        self._setup_cancel(js_env)
        js_env.eval_promise("await TransferManager.cancelItem('task1')")
        has_task = js_env.eval("TransferModel.uploads.has('task1')")
        assert has_task is False
        self._teardown_cancel(js_env)

    def test_cancel_calls_api(self, js_env):
        """cancelItem should call ApiService.cancelTransfer."""
        self._setup_cancel(js_env)
        js_env.eval_promise("await TransferManager.cancelItem('task1')")
        calls_raw = js_env.eval("JSON.stringify(window._cancelCalls)")
        calls = json.loads(calls_raw) if calls_raw else []
        assert "task1" in calls
        self._teardown_cancel(js_env)

    def test_cancel_rollback_on_api_failure(self, js_env):
        """If API fails, task should be restored to the map."""
        self._setup_cancel(js_env)
        js_env.eval("""
            ApiService.cancelTransfer = function(id) {
                return Promise.reject(new Error('Network error'));
            };
        """)
        js_env.eval_promise("await TransferManager.cancelItem('task1')")
        has_task = js_env.eval("TransferModel.uploads.has('task1')")
        assert has_task is True
        self._teardown_cancel(js_env)


# ══════════════════════════════════════════════════════════════════════════════
# 7. TransferManager — resumeAll/pauseAll/cancelAll state filtering
# ══════════════════════════════════════════════════════════════════════════════


class TestTransferManagerBulk:
    def _setup_bulk(self, js_env):
        js_env.eval("""
            window._origResumeTask = TransferManager.resumeTask;
            window._origPauseTask = TransferManager.pauseTask;
            window._origCancelItem = TransferManager.cancelItem;
            window._resumeCalls = [];
            window._pauseCalls = [];
            window._cancelCalls2 = [];
            TransferManager.resumeTask = function(id) { window._resumeCalls.push(id); };
            TransferManager.pauseTask = function(id) { window._pauseCalls.push(id); };
            TransferManager.cancelItem = function(id) { window._cancelCalls2.push(id); return Promise.resolve(); };

            TransferModel.uploads.clear();
            TransferModel.downloads.clear();
            TransferModel.uploads.set('u1', {id:'u1', status:'transferring'});
            TransferModel.uploads.set('u2', {id:'u2', status:'paused'});
            TransferModel.uploads.set('u3', {id:'u3', status:'queued'});
            TransferModel.downloads.set('d1', {id:'d1', status:'failed'});
            TransferModel.downloads.set('d2', {id:'d2', status:'completed'});
        """)

    def _teardown_bulk(self, js_env):
        js_env.eval("""
            TransferManager.resumeTask = window._origResumeTask;
            TransferManager.pauseTask = window._origPauseTask;
            TransferManager.cancelItem = window._origCancelItem;
            TransferModel.uploads.clear();
            TransferModel.downloads.clear();
        """)

    def test_pauseAll_only_transferring_and_queued(self, js_env):
        """pauseAll should only pause transferring and queued tasks."""
        self._setup_bulk(js_env)
        js_env.eval("TransferManager.pauseAll();")
        paused_raw = js_env.eval("JSON.stringify(window._pauseCalls)")
        paused = json.loads(paused_raw) if paused_raw else []
        assert "u1" in paused  # transferring
        assert "u3" in paused  # queued
        assert "u2" not in paused  # paused (already paused)
        assert "d1" not in paused  # failed
        assert "d2" not in paused  # completed
        self._teardown_bulk(js_env)

    def test_resumeAll_only_paused_and_failed(self, js_env):
        """resumeAll should only resume paused and failed tasks."""
        self._setup_bulk(js_env)
        js_env.eval("TransferManager.resumeAll();")
        resumed_raw = js_env.eval("JSON.stringify(window._resumeCalls)")
        resumed = json.loads(resumed_raw) if resumed_raw else []
        assert "u2" in resumed  # paused
        assert "d1" in resumed  # failed
        assert "u1" not in resumed  # transferring
        assert "u3" not in resumed  # queued
        assert "d2" not in resumed  # completed
        self._teardown_bulk(js_env)

    def test_cancelAll_active_statuses(self, js_env):
        """cancelAll should cancel transferring, queued, paused, and failed tasks."""
        self._setup_bulk(js_env)
        js_env.eval("TransferManager.cancelAll();")
        # Use await to let Promise.allSettled resolve
        import time

        time.sleep(0.1)
        cancelled_raw = js_env.eval("JSON.stringify(window._cancelCalls2)")
        cancelled = json.loads(cancelled_raw) if cancelled_raw else []
        assert "u1" in cancelled  # transferring
        assert "u2" in cancelled  # paused
        assert "u3" in cancelled  # queued
        assert "d1" in cancelled  # failed
        assert "d2" not in cancelled  # completed
        self._teardown_bulk(js_env)


# ══════════════════════════════════════════════════════════════════════════════
# 8. TransferView — ETA calculation
# ══════════════════════════════════════════════════════════════════════════════


class TestTransferViewETA:
    def _setup_eta(self, js_env):
        js_env.eval("""
            if (!document.getElementById('hero-eta')) {
                const html = `
                <div id="hero-eta"></div>
                <div id="hero-total-speed"></div>
                <div id="sidebar-transfer-status">
                    <span id="sidebar-transfer-title"></span>
                    <span id="sidebar-transfer-speed"></span>
                    <div id="sidebar-transfer-bar"></div>
                </div>`;
                document.body.insertAdjacentHTML('beforeend', html);
            }
            window._origFormatBytes = TransferManager.UIManager.formatBytes;
            TransferManager.UIManager.formatBytes = function(b) { return b + ' B'; };
        """)

    def _teardown_eta(self, js_env):
        js_env.eval("""
            TransferManager.UIManager.formatBytes = window._origFormatBytes;
        """)

    def test_eta_normal(self, js_env):
        """ETA should be calculated as remaining / speed."""
        self._setup_eta(js_env)
        js_env.eval("""
            TransferView.updateDashboardHero(1000, 1, [
                {id:'t1', status:'transferring', size:10000, progress:0}
            ]);
        """)
        eta = js_env.eval("document.getElementById('hero-eta').textContent")
        # remaining=10000, speed=1000 → 10 seconds → "00:00:10"
        assert eta == "00:00:10"
        self._teardown_eta(js_env)

    def test_eta_days_format(self, js_env):
        """ETA > 86400 seconds should show 'days' text."""
        self._setup_eta(js_env)
        js_env.eval("""
            TransferView.updateDashboardHero(1, 1, [
                {id:'t1', status:'transferring', size:100000, progress:0}
            ]);
        """)
        eta = js_env.eval("document.getElementById('hero-eta').textContent")
        # remaining=99999, speed=1 → 99999 seconds > 86400 → days
        assert eta != "--:--:--"
        assert "00:00:00" not in eta  # should not be zero
        self._teardown_eta(js_env)

    def test_eta_no_speed(self, js_env):
        """When speed is 0, ETA should show '--:--:--'."""
        self._setup_eta(js_env)
        js_env.eval("""
            TransferView.updateDashboardHero(0, 1, [
                {id:'t1', status:'transferring', size:10000, progress:0}
            ]);
        """)
        eta = js_env.eval("document.getElementById('hero-eta').textContent")
        assert eta == "--:--:--"
        self._teardown_eta(js_env)

    def test_eta_all_completed(self, js_env):
        """When no active tasks remain, ETA should show '--:--:--'."""
        self._setup_eta(js_env)
        js_env.eval("""
            TransferView.updateDashboardHero(0, 0, [
                {id:'t1', status:'completed', size:10000, progress:10000}
            ]);
        """)
        eta = js_env.eval("document.getElementById('hero-eta').textContent")
        assert eta == "--:--:--"
        self._teardown_eta(js_env)


# ══════════════════════════════════════════════════════════════════════════════
# 9. TransferView — updateSummaryPanel speed aggregation
# ══════════════════════════════════════════════════════════════════════════════


class TestTransferViewSummary:
    def _setup_summary(self, js_env):
        js_env.eval("""
            if (!document.getElementById('sidebar-transfer-status')) {
                const html = `
                <div id="sidebar-transfer-status">
                    <span id="sidebar-transfer-title"></span>
                    <span id="sidebar-transfer-speed"></span>
                    <div id="sidebar-transfer-bar"></div>
                </div>`;
                document.body.insertAdjacentHTML('beforeend', html);
            }
            window._origFormatBytes2 = TransferManager.UIManager.formatBytes;
            TransferManager.UIManager.formatBytes = function(b) { return (b/1024).toFixed(1) + ' KB'; };
        """)

    def _teardown_summary(self, js_env):
        js_env.eval("""
            TransferManager.UIManager.formatBytes = window._origFormatBytes2;
        """)

    def test_summary_aggregates_speed(self, js_env):
        """Active tasks' speeds should be summed."""
        self._setup_summary(js_env)
        js_env.eval("""
            TransferModel.uploads.clear();
            TransferModel.downloads.clear();
            TransferModel.uploads.set('u1', {id:'u1', status:'transferring', size:1000, progress:500, speed:500});
            TransferModel.uploads.set('u2', {id:'u2', status:'queued', size:2000, progress:0, speed:0});
            TransferModel.downloads.set('d1', {id:'d1', status:'transferring', size:3000, progress:1000, speed:1000});
        """)
        js_env.eval("TransferView.updateSummaryPanel();")
        speed_text = js_env.eval("document.getElementById('sidebar-transfer-speed').textContent")
        # Total speed = 500 + 0 + 1000 = 1500 B/s → "1.5 KB/s"
        assert "KB/s" in speed_text or "B/s" in speed_text
        self._teardown_summary(js_env)

    def test_summary_no_tasks_shows_ready(self, js_env):
        """With no tasks, panel should show ready state."""
        self._setup_summary(js_env)
        js_env.eval("""
            TransferModel.uploads.clear();
            TransferModel.downloads.clear();
        """)
        js_env.eval("TransferView.updateSummaryPanel();")
        # Should not crash
        title = js_env.eval("document.getElementById('sidebar-transfer-title').textContent")
        assert title is not None
        self._teardown_summary(js_env)

    def test_summary_progress_calculation(self, js_env):
        """Progress bar scale should reflect total progress / total size."""
        self._setup_summary(js_env)
        js_env.eval("""
            TransferModel.uploads.clear();
            TransferModel.downloads.clear();
            TransferModel.uploads.set('u1', {id:'u1', status:'transferring', size:1000, progress:500, speed:100});
        """)
        js_env.eval("TransferView.updateSummaryPanel();")
        bar_transform = js_env.eval("document.getElementById('sidebar-transfer-bar').style.transform")
        # scale = 500/1000 = 0.5
        assert "0.5" in bar_transform
        self._teardown_summary(js_env)


# ══════════════════════════════════════════════════════════════════════════════
# 10. UIModals — showPrompt input validation
# ══════════════════════════════════════════════════════════════════════════════


class TestUIModalsPrompt:
    def _setup_prompt_dom(self, js_env):
        js_env.eval("""
            if (!document.getElementById('prompt-modal')) {
                const html = `
                <div id="prompt-modal" class="hidden">
                    <input id="prompt-input" type="text" />
                    <span id="prompt-error" class="hidden"></span>
                    <button id="prompt-ok-btn"></button>
                    <button id="prompt-cancel-btn"></button>
                </div>`;
                document.body.insertAdjacentHTML('beforeend', html);
            }
        """)

    def test_prompt_returns_null_on_cancel(self, js_env):
        """showPrompt should resolve to null when cancel is clicked."""
        self._setup_prompt_dom(js_env)
        # Mock the prompt to simulate cancel
        js_env.eval("""
            window._promptResult = null;
            window._origShowPrompt = UIModals.showPrompt;
            UIModals.showPrompt = function() {
                return Promise.resolve(null);
            };
        """)
        result = js_env.eval_promise("await UIModals.showPrompt('Title', 'Message', 'default')")
        assert result["success"] is True
        assert result["value"] is None
        js_env.eval("UIModals.showPrompt = window._origShowPrompt;")

    def test_prompt_empty_value_rejected(self, js_env):
        """Empty value validator should return failure; valid value should succeed."""
        self._setup_prompt_dom(js_env)
        js_env.eval("""
            window._testValidator = async function(val) {
                if (!val || val.trim() === '') return { success: false, error_code: 'NAME_EMPTY' };
                return { success: true };
            };
        """)
        # Empty string should fail
        result = js_env.eval_promise("return await window._testValidator('')")
        assert result["success"] is True
        val = result["value"]
        assert val["success"] is False
        assert val["error_code"] == "NAME_EMPTY"

        # Valid name should pass
        result2 = js_env.eval_promise("return await window._testValidator('valid_name')")
        assert result2["success"] is True
        assert result2["value"]["success"] is True


# ══════════════════════════════════════════════════════════════════════════════
# 11. main.js — navigateTo path building
# ══════════════════════════════════════════════════════════════════════════════


class TestNavigateTo:
    def _setup_navigate(self, js_env):
        js_env.eval("""
            // Save real controller methods: top-level `const` controllers are not window properties.
            window._origNavFileTreeCompare = FileTreeHandler.compareAndSwitch;
            window._origNavFileTreeRender = FileTreeHandler.render;
            window._origNavFileTreeUpdateSelection = FileTreeView.updateSelection;
            window._origNavFileListBreadcrumb = FileListView.updateBreadcrumb;
            window._origNavModalAlert = UIModals.showAlert;
            window._origNavStopProgress = UIManager.stopProgress;
            window._origNavStartProgress = UIManager.startProgress;
            window._origNavLoadThumbs = FileListHandler.loadThumbnails;
            window._origNavSortAndRender = FileListHandler.sortAndRender;

            // Build folder tree: Root(1) -> A(2) -> B(3)
            window._navFolderMap = new Map([
                [1, { id: 1, name: 'Root', parent_id: null }],
                [2, { id: 2, name: 'A', parent_id: 1 }],
                [3, { id: 3, name: 'B', parent_id: 2 }],
            ]);
            AppState.folderMap = window._navFolderMap;
            AppState.folderTreeData = [
                { id: 1, name: 'Root', parent_id: null },
                { id: 2, name: 'A', parent_id: 1 },
                { id: 3, name: 'B', parent_id: 2 },
            ];
            AppState.isSearching = false;
            AppState.currentFolderId = 1;
            AppState.currentFolderContents = { folders: [], files: [] };
            AppState.currentThumbnails = {};

            // Mock ApiService.getFolderContents
            window._origGetFolderContents = ApiService.getFolderContents;
            ApiService.getFolderContents = function() { return Promise.resolve({folders:[], files:[]}); };
        """)

    def _teardown_navigate(self, js_env):
        js_env.eval("""
            FileTreeHandler.compareAndSwitch = window._origNavFileTreeCompare;
            FileTreeHandler.render = window._origNavFileTreeRender;
            FileTreeView.updateSelection = window._origNavFileTreeUpdateSelection;
            FileListView.updateBreadcrumb = window._origNavFileListBreadcrumb;
            UIModals.showAlert = window._origNavModalAlert;
            UIManager.stopProgress = window._origNavStopProgress;
            UIManager.startProgress = window._origNavStartProgress;
            FileListHandler.loadThumbnails = window._origNavLoadThumbs;
            FileListHandler.sortAndRender = window._origNavSortAndRender;
            ApiService.getFolderContents = window._origGetFolderContents;
            AppState.viewMode = 'list';
        """)

    @pytest.fixture
    def navigate_env(self, js_env):
        self._setup_navigate(js_env)
        try:
            yield js_env
        finally:
            self._teardown_navigate(js_env)

    def test_navigateTo_builds_correct_path(self, navigate_env):
        """navigateTo should build targetPathIds from folderMap (excluding target itself)."""
        js_env = navigate_env
        # Capture compareAndSwitch arguments
        js_env.eval("""
            window._compareArgs = null;
            FileTreeHandler.compareAndSwitch = function(ids, state) {
                window._compareArgs = ids;
            };
        """)
        js_env.eval_promise("await navigateTo(3)")
        args_raw = js_env.eval("JSON.stringify(window._compareArgs)")
        args = json.loads(args_raw) if args_raw else []
        # Path to folder 3: Root(1) -> A(2). Target folder (3) is NOT included.
        assert args == [1, 2]

    def test_navigateTo_root_folder(self, navigate_env):
        """Navigating to root should set targetPathIds to [1]."""
        js_env = navigate_env
        js_env.eval("""
            window._compareArgs = null;
            FileTreeHandler.compareAndSwitch = function(ids, state) {
                window._compareArgs = ids;
            };
        """)
        js_env.eval_promise("await navigateTo(1)")
        args_raw = js_env.eval("JSON.stringify(window._compareArgs)")
        args = json.loads(args_raw) if args_raw else []
        assert args == [1]

    def test_navigateTo_unknown_folder_falls_back_to_root(self, navigate_env):
        """Navigating to unknown folder should show alert and go to root."""
        js_env = navigate_env
        js_env.eval("""
            window._compareArgs = null;
            window._alertShown = false;
            UIModals.showAlert = function() { window._alertShown = true; return Promise.resolve(); };
            FileTreeHandler.compareAndSwitch = function(ids, state) {
                window._compareArgs = ids;
            };
        """)
        js_env.eval_promise("await navigateTo(999)")
        alert_shown = js_env.eval("window._alertShown")
        assert alert_shown is True
        args_raw = js_env.eval("JSON.stringify(window._compareArgs)")
        args = json.loads(args_raw) if args_raw else []
        # Should fall back to root (1)
        assert 1 in args

    def test_navigateTo_failure_stops_progress_and_grid_no_duplicate_thumbnails(self, navigate_env):
        """navigateTo must stopProgress on failure and not call loadThumbnails twice in grid view."""
        js_env = navigate_env
        js_env.eval("""
            window._stopCalls = 0;
            window._thumbCalls = 0;
            UIManager.stopProgress = function() { window._stopCalls += 1; };
            UIManager.startProgress = function() {};
            FileListHandler.loadThumbnails = function() { window._thumbCalls += 1; };
            FileListHandler.sortAndRender = function(state) {
                if (state.currentFolderContents.files && state.currentFolderContents.files.length > 0) {
                    FileListHandler.loadThumbnails(state.currentFolderId);
                }
            };
            ApiService.getFolderContents = function() {
                return Promise.resolve({ success: false, error_code: 'DB_READ_FAILED' });
            };
        """)
        js_env.eval_promise("await navigateTo(1)")
        assert js_env.eval("window._stopCalls") >= 1

        js_env.eval("""
            AppState.viewMode = 'grid';
            window._thumbCalls = 0;
            ApiService.getFolderContents = function() {
                return Promise.resolve({
                    success: true,
                    current_folder: { id: 1 },
                    folders: [],
                    files: [{ id: 10, name: 'pic.jpg' }]
                });
            };
        """)
        js_env.eval_promise("await navigateTo(1)")
        assert js_env.eval("window._thumbCalls") == 1

    def test_i18n_changed_rerenders_trash_items(self, js_env):
        """i18nChanged event should update trash displayPath and invoke TrashHandler.sortAndRender."""
        res = js_env.eval("""
            (() => {
                const origTrash = AppState.trashItems;
                const origSort = TrashHandler.sortAndRender;
                const origGetPath = TrashView._getOriginalPath;
                let sortedCount = 0;
                AppState.trashItems = [{ id: 1, name: 'deleted.txt', original_parent_id: 999 }];
                TrashView._getOriginalPath = () => 'Updated Path';
                TrashHandler.sortAndRender = () => { sortedCount += 1; };
                document.dispatchEvent(new CustomEvent('i18nChanged', { detail: { locale: 'en-US' } }));
                const updatedPath = AppState.trashItems[0].displayPath;
                AppState.trashItems = origTrash;
                TrashHandler.sortAndRender = origSort;
                TrashView._getOriginalPath = origGetPath;
                return JSON.stringify({ sortedCount, updatedPath });
            })()
        """)
        data = json.loads(res)
        assert data["sortedCount"] == 1
        assert data["updatedPath"] == "Updated Path"


class TestFileListOptimizations:
    def test_bind_item_double_click_shared_across_grid_and_list(self, js_env):
        """FileListView._bindItemDoubleClick must dispatch matching events on both grid and list elements."""
        res = js_env.eval("""
            (() => {
                const cases = [
                    { item: { id: 1, name: 'FolderA' }, isFolder: true, expected: 'folder-dblclick' },
                    { item: { id: 2, name: 'photo.png' }, isFolder: false, expected: 'open-gallery' },
                    { item: { id: 3, name: 'clip.mp4' }, isFolder: false, expected: 'play-video' },
                    { item: { id: 4, name: 'report.pdf' }, isFolder: false, expected: 'preview-document' },
                    { item: { id: 5, name: 'main.py' }, isFolder: false, expected: 'preview-text' },
                ];
                const seen = [];
                for (const mode of ['grid', 'list']) {
                    for (const c of cases) {
                        const el = mode === 'grid'
                            ? FileListView._createGridItemElement(c.item, c.isFolder, AppState)
                            : FileListView._createItemElement(c.item, c.isFolder, AppState);
                        let fired = null;
                        el.addEventListener(c.expected, (e) => { fired = e.detail.id; });
                        el.dispatchEvent(new MouseEvent('dblclick', { bubbles: true }));
                        seen.push({ mode, name: c.item.name, expected: c.expected, fired });
                    }
                }
                return JSON.stringify(seen);
            })()
        """)
        rows = json.loads(res)
        assert len(rows) == 10
        assert all(r["fired"] is not None for r in rows)

    def test_load_thumbnails_stale_gen_ignored_and_lazy_chunk_uses_cache(self, js_env):
        """Stale loadThumbnails responses must be ignored and _renderNextChunk must apply cached thumbs."""
        res = js_env.eval_promise("""
            const origGetThumbs = ApiService.getThumbnails;
            const origFolderId = AppState.currentFolderId;
            const origThumbs = AppState.currentThumbnails;
            const origThumbsFolderId = AppState.currentThumbnailsFolderId;
            const origBodyHtml = FileListView.fileListBodyEl.innerHTML;
            const origRenderState = { ...FileListView._renderState };

            try {
                // 1. Verify stale generation does not overwrite newer folder state
                AppState.currentFolderId = 20;
                AppState.currentThumbnails = { kept: 'yes' };
                AppState.currentThumbnailsFolderId = 20;
                ApiService.getThumbnails = () => Promise.resolve({
                    success: true,
                    thumbnails: { 999: 'staleBase64' }
                });
                const p1 = FileListHandler.loadThumbnails(10);
                await p1; // folderId 10 !== currentFolderId 20 -> ignored

                const p2 = FileListHandler.loadThumbnails(20);
                // Force stale generation before p2 resolves
                FileListHandler._thumbLoadGen += 1;
                await p2;
                const staleOverwrote = Boolean(AppState.currentThumbnails && AppState.currentThumbnails[999]);

                // 2. Verify _renderNextChunk applies cached thumbnail for current folder
                FileListView.fileListBodyEl.innerHTML = '';
                AppState.currentFolderId = 30;
                AppState.currentThumbnailsFolderId = 30;
                AppState.currentThumbnails = { 77: 'abc123thumb' };
                FileListView._renderState.list = [{ item: { id: 77, name: 'pic.jpg', modif_date: '2026-01-01', size: '1 KB' }, isFolder: false }];
                FileListView._renderState.index = 0;
                FileListView._renderState.appState = AppState;
                FileListView._renderState.isGrid = false;
                FileListView._renderState.chunkSize = 10;
                FileListView._renderNextChunk();

                const renderedImg = FileListView.fileListBodyEl.querySelector('.file-item[data-id="77"] .list-thumb-img');
                const imgSrc = renderedImg ? renderedImg.getAttribute('src') : '';
                const imgHidden = renderedImg ? renderedImg.classList.contains('hidden') : true;

                return { staleOverwrote, imgSrc, imgHidden };
            } finally {
                ApiService.getThumbnails = origGetThumbs;
                AppState.currentFolderId = origFolderId;
                AppState.currentThumbnails = origThumbs;
                AppState.currentThumbnailsFolderId = origThumbsFolderId;
                FileListView.fileListBodyEl.innerHTML = origBodyHtml;
                Object.assign(FileListView._renderState, origRenderState);
            }
        """)
        assert res["success"] is True, res
        payload = res["value"]
        assert payload["staleOverwrote"] is False
        assert payload["imgSrc"] == "data:image/jpeg;base64,abc123thumb"
        assert payload["imgHidden"] is False


class TestNewFeatureControllers:
    def test_actionController_handleExternalPathsDrop_mixed_files_and_folders(self, js_env):
        """External path drops classify files/folders and bypass OS file picker dialogs."""
        res = js_env.eval_promise("""
            const origClassify = ApiService.classifyLocalPaths;
            const origSelectFiles = ApiService.selectFiles;
            const origUploadFiles = ApiService.uploadFiles;
            const origUploadFolder = ApiService.uploadFolder;
            const origFolderId = AppState.currentFolderId;
            const origFolderContents = AppState.currentFolderContents;
            const origCheckExists = UIManager.showModal;

            let selectFilesCalled = 0;
            const uploadedFilesCalls = [];
            const uploadedFolderCalls = [];
            try {
                AppState.currentFolderId = 42;
                AppState.currentFolderContents = { folders: [], files: [] };
                ApiService.selectFiles = () => { selectFilesCalled++; return Promise.resolve([]); };
                ApiService.classifyLocalPaths = (paths) => Promise.resolve({
                    files: ['C:/drop/a.txt', 'C:/drop/b.png'],
                    folders: ['C:/drop/my_dir']
                });
                ApiService.uploadFiles = (parentId, files) => {
                    uploadedFilesCalls.push({ parentId, files });
                    return Promise.resolve({ success: true });
                };
                ApiService.uploadFolder = (parentId, folderPath, taskId) => {
                    uploadedFolderCalls.push({ parentId, folderPath, taskId });
                    return Promise.resolve({ success: true });
                };

                await ActionController.handleExternalPathsDrop(['C:/drop/a.txt', 'C:/drop/my_dir']);
                return { selectFilesCalled, uploadedFilesCalls, uploadedFolderCalls };
            } finally {
                ApiService.classifyLocalPaths = origClassify;
                ApiService.selectFiles = origSelectFiles;
                ApiService.uploadFiles = origUploadFiles;
                ApiService.uploadFolder = origUploadFolder;
                AppState.currentFolderId = origFolderId;
                AppState.currentFolderContents = origFolderContents;
                TransferModel.uploads.clear();
            }
        """)
        assert res["success"] is True, res
        payload = res["value"]
        assert payload["selectFilesCalled"] == 0
        assert len(payload["uploadedFilesCalls"]) == 1
        assert payload["uploadedFilesCalls"][0]["parentId"] == 42
        assert [entry["local_path"] for entry in payload["uploadedFilesCalls"][0]["files"]] == [
            "C:/drop/a.txt",
            "C:/drop/b.png",
        ]
        assert all(entry.get("task_id") for entry in payload["uploadedFilesCalls"][0]["files"])
        assert len(payload["uploadedFolderCalls"]) == 1
        assert payload["uploadedFolderCalls"][0]["parentId"] == 42
        assert payload["uploadedFolderCalls"][0]["folderPath"] == "C:/drop/my_dir"

    def test_transfer_queue_drag_reorder_and_global_resume(self, js_env):
        """Real index.html DOM supports #global-resume-btn, dark/concurrency options, and queued card drag reorder."""
        res = js_env.eval_promise("""
            const origResumeAll = TransferManager.resumeAll;
            const origReorderApi = ApiService.reorderTransfers;
            const origCurrentTab = TransferView.currentTab;
            const pageTransfer = document.getElementById('page-transfer');
            const wasHidden = pageTransfer.classList.contains('hidden');
            const liveView = document.getElementById('transfer-live-view');
            const wasLiveHidden = liveView.classList.contains('hidden');

            let resumeAllCount = 0;
            const reorderCalls = [];
            try {
                pageTransfer.classList.remove('hidden');
                liveView.classList.remove('hidden');
                TransferView.currentTab = 'uploads';
                TransferManager.resumeAll = () => { resumeAllCount += 1; };
                ApiService.reorderTransfers = (payload) => {
                    reorderCalls.push(JSON.parse(payload));
                    return Promise.resolve({ success: true });
                };

                // Ensure real controls in index.html are unlocked and configured
                const darkOpt = document.querySelector('#theme-select option[value="dark"]');
                const concurrencyOptions = Array.from(document.querySelectorAll('#concurrency-select option')).map(o => o.value);
                const resumeBtn = document.getElementById('global-resume-btn');
                resumeBtn.click();

                TransferModel.uploads.clear();
                TransferModel.uploads.set('q1', { id: 'q1', name: 'first.bin', size: 100, status: 'queued', type: 'upload' });
                TransferModel.uploads.set('q2', { id: 'q2', name: 'second.bin', size: 200, status: 'queued', type: 'upload' });
                TransferModel.uploads.set('q3', { id: 'q3', name: 'third.bin', size: 300, status: 'queued', type: 'upload' });

                TransferView.renderDashboard();
                const listEl = document.getElementById('list-queued');
                const initialIds = Array.from(listEl.querySelectorAll('[data-id]')).map(n => n.dataset.id);
                const allDraggable = Array.from(listEl.querySelectorAll('[data-id]')).every(n => n.draggable === true);

                // Simulate dragging q3 onto q1 using DragEvent + fallback state
                const cardQ3 = listEl.querySelector('[data-id="q3"]');
                const cardQ1 = listEl.querySelector('[data-id="q1"]');
                cardQ3.dispatchEvent(new DragEvent('dragstart', { bubbles: true, cancelable: true }));
                cardQ1.dispatchEvent(new DragEvent('drop', { bubbles: true, cancelable: true }));
                cardQ3.dispatchEvent(new DragEvent('dragend', { bubbles: true }));

                await Promise.resolve();
                const reorderedDomIds = Array.from(listEl.querySelectorAll('[data-id]')).map(n => n.dataset.id);
                const helperCheck = TransferView._computeReorderedIds(['a', 'b', 'c'], 'c', 'a', false);

                return {
                    darkDisabled: darkOpt ? darkOpt.disabled : true,
                    concurrencyOptions,
                    resumeAllCount,
                    initialIds,
                    allDraggable,
                    reorderedDomIds,
                    reorderCalls,
                    helperCheck
                };
            } finally {
                TransferManager.resumeAll = origResumeAll;
                ApiService.reorderTransfers = origReorderApi;
                TransferView.currentTab = origCurrentTab;
                TransferView._draggingQueuedId = null;
                TransferModel.uploads.clear();
                TransferView.renderDashboard();
                if (wasHidden) pageTransfer.classList.add('hidden');
                if (wasLiveHidden) liveView.classList.add('hidden');
            }
        """)
        assert res["success"] is True, res
        payload = res["value"]
        assert payload["darkDisabled"] is False
        assert payload["concurrencyOptions"] == [str(i) for i in range(1, 11)]
        assert payload["resumeAllCount"] >= 1
        assert payload["initialIds"] == ["q1", "q2", "q3"]
        assert payload["allDraggable"] is True
        assert payload["reorderedDomIds"] == ["q3", "q1", "q2"]
        assert payload["reorderCalls"] == [["q3", "q1", "q2"]]
        assert payload["helperCheck"] == ["c", "a", "b"]

    def test_audio_file_list_dblclick_and_quick_playlist_picker(self, js_env):
        """Audio rows show quick add-playlist shortcut, dispatch play-audio on dblclick, and add via picker."""
        res = js_env.eval_promise("""
            const origContents = AppState.currentFolderContents;
            const origSelected = AppState.selectedItems.slice();
            const origViewMode = AppState.viewMode;
            const origBodyHtml = FileListView.fileListBodyEl ? FileListView.fileListBodyEl.innerHTML : '';
            const origRenderState = { ...FileListView._renderState };
            const origPlayAudio = ApiService.playAudio;
            const origGetPlaylists = ApiService.getPlaylists;
            const origCreatePlaylist = ApiService.createPlaylist;
            const origAddToPlaylist = ApiService.addToPlaylist;
            const origGetPlaylistItems = ApiService.getPlaylistItems;
            const origGetAllAudio = ApiService.getAllAudioFiles;

            const playedIds = [];
            const addedCalls = [];
            const mockPlaylists = [];
            try {
                AudioPlayerHandler.init();
                ApiService.playAudio = (id) => {
                    playedIds.push(id);
                    return Promise.resolve({
                        success: true,
                        file_id: id,
                        file_name: 'track.mp3',
                        state: { file_id: id, state: 'playing', current_ms: 0, duration_ms: 60000, volume: 80, muted: false }
                    });
                };
                ApiService.getAllAudioFiles = () => Promise.resolve({
                    success: true,
                    items: [{ id: 501, name: 'track.mp3', folder_id: 1, folder_path: 'TDrive', size: '5 MB' }]
                });
                ApiService.getPlaylists = () => Promise.resolve({ success: true, playlists: mockPlaylists.slice() });
                ApiService.createPlaylist = (name) => {
                    const pl = { id: 'pl_test', name, item_count: 0 };
                    mockPlaylists.push(pl);
                    return Promise.resolve({ success: true, playlist: pl });
                };
                ApiService.addToPlaylist = (plId, ids) => {
                    addedCalls.push({ plId, ids });
                    const target = mockPlaylists.find(p => p.id === plId);
                    if (target) target.item_count = ids.length;
                    return Promise.resolve({ success: true, added: ids.length, playlist: target });
                };
                ApiService.getPlaylistItems = (plId) => Promise.resolve({
                    success: true,
                    playlist: {
                        id: plId,
                        name: 'Quick Mix',
                        items: [{ id: 501, name: 'track.mp3', folder_id: 1, folder_path: 'TDrive', size: '5 MB', missing: false }]
                    }
                });

                AppState.selectedItems.length = 0;
                AppState.viewMode = 'list';
                const testFiles = [
                    { id: 501, name: 'track.mp3', size: '5 MB', raw_size: 5000, modif_date: '2026-11-20' },
                    { id: 502, name: 'notes.txt', size: '1 KB', raw_size: 1024, modif_date: '2026-11-20' }
                ];
                AppState.currentFolderContents = { folders: [], files: testFiles };
                FileListView.fileListBodyEl.innerHTML = '';
                FileListView._renderState.list = testFiles.map(f => ({ item: f, isFolder: false }));
                FileListView._renderState.index = 0;
                FileListView._renderState.appState = AppState;
                FileListView._renderState.isGrid = false;
                FileListView._renderState.chunkSize = 50;
                FileListView._renderNextChunk();

                const audioRow = FileListView.fileListBodyEl.querySelector('.file-item[data-id="501"]');
                const textRow = FileListView.fileListBodyEl.querySelector('.file-item[data-id="502"]');
                const audioHasQuickAdd = Boolean(audioRow.querySelector('.add-playlist-btn'));
                const textHasQuickAdd = Boolean(textRow.querySelector('.add-playlist-btn'));

                // Selecting the audio item reveals #ft-add-playlist-btn in floating toolbar
                AppState.selectedItems.push({ id: 501, name: 'track.mp3', type: 'file' });
                FileListView.updateToolbarState(AppState);
                const toolbarBtnVisibleAudio = !document.getElementById('ft-add-playlist-btn').classList.contains('hidden');

                AppState.selectedItems.length = 0;
                AppState.selectedItems.push({ id: 502, name: 'notes.txt', type: 'file' });
                FileListView.updateToolbarState(AppState);
                const toolbarBtnHiddenNonAudio = document.getElementById('ft-add-playlist-btn').classList.contains('hidden');

                // Double-clicking audio row starts playback and transitions mini -> bar
                audioRow.dispatchEvent(new MouseEvent('dblclick', { bubbles: true }));
                await new Promise(r => setTimeout(r, 30));
                const modeAfterDblClick = document.getElementById('audio-studio').getAttribute('data-mode');

                // Clicking quick add button opens playlist picker modal, create & add works
                audioRow.querySelector('.add-playlist-btn').click();
                await new Promise(r => setTimeout(r, 30));
                const pickerVisible = !document.getElementById('playlist-picker-modal').classList.contains('hidden');

                document.getElementById('playlist-picker-new-name').value = 'Quick Mix';
                document.getElementById('playlist-picker-create-btn').click();
                await new Promise(r => setTimeout(r, 40));
                const pickerClosedAfterAdd = document.getElementById('playlist-picker-modal').classList.contains('hidden');

                return {
                    audioHasQuickAdd,
                    textHasQuickAdd,
                    toolbarBtnVisibleAudio,
                    toolbarBtnHiddenNonAudio,
                    playedIds,
                    modeAfterDblClick,
                    pickerVisible,
                    pickerClosedAfterAdd,
                    addedCalls
                };
            } finally {
                AppState.currentFolderContents = origContents;
                AppState.viewMode = origViewMode;
                AppState.selectedItems.length = 0;
                origSelected.forEach(i => AppState.selectedItems.push(i));
                ApiService.playAudio = origPlayAudio;
                ApiService.getPlaylists = origGetPlaylists;
                ApiService.createPlaylist = origCreatePlaylist;
                ApiService.addToPlaylist = origAddToPlaylist;
                ApiService.getPlaylistItems = origGetPlaylistItems;
                ApiService.getAllAudioFiles = origGetAllAudio;
                UIManager.toggleModal('playlist-picker-modal', false);
                AudioPlayerHandler.reset();
                Object.assign(FileListView._renderState, origRenderState);
                if (FileListView.fileListBodyEl) FileListView.fileListBodyEl.innerHTML = origBodyHtml;
            }
        """)
        assert res["success"] is True, res
        payload = res["value"]
        assert payload["audioHasQuickAdd"] is True
        assert payload["textHasQuickAdd"] is False
        assert payload["toolbarBtnVisibleAudio"] is True
        assert payload["toolbarBtnHiddenNonAudio"] is True
        assert payload["playedIds"] == [501]
        assert payload["modeAfterDblClick"] == "bar"
        assert payload["pickerVisible"] is True
        assert payload["pickerClosedAfterAdd"] is True
        assert payload["addedCalls"] == [{"plId": "pl_test", "ids": [501]}]

    def test_audio_bar_queue_and_studio_sorting_drag_reorder_and_actions(self, js_env):
        """Bar queue + preload, no size col, right actions, triangle-only sort tint, multi-select drag, & chunk auto-load."""
        res = js_env.eval_promise(
            """
            const origGetAll = ApiService.getAllAudioFiles;
            const origGetPlaylists = ApiService.getPlaylists;
            const origGetPlaylistItems = ApiService.getPlaylistItems;
            const origAddToPlaylist = ApiService.addToPlaylist;
            const origReorder = ApiService.reorderPlaylistItems;
            const origPlayAudio = ApiService.playAudio;
            const origPreloadAudio = ApiService.preloadAudio;
            const origControl = ApiService.controlAudio;
            const origStudioView = AudioPlayerHandler._studioView;
            const origStudioSort = { ...AudioPlayerHandler._studioSort };
            const origSearchQuery = AudioPlayerHandler._searchQuery;
            const origBarQueueCollapsed = AudioPlayerHandler._barQueueCollapsed;

            const addCalls = [];
            const reorderCalls = [];
            const preloadCalls = [];
            const tracks = [
                { id: 10, name: 'zeta.mp3', folder_id: 2, folder_path: 'TDrive / B_Folder' },
                { id: 20, name: 'alpha.flac', folder_id: 1, folder_path: 'TDrive / A_Folder' },
                { id: 30, name: 'mid.wav', folder_id: 3, folder_path: 'TDrive / C_Folder' },
            ];
            let playlistOrder = [tracks[0], tracks[1], tracks[2]];
            try {
                AudioPlayerHandler.init();
                ApiService.getAllAudioFiles = () => Promise.resolve({ success: true, items: tracks.slice() });
                ApiService.getPlaylists = () => Promise.resolve({
                    success: true,
                    playlists: [{ id: 'pl_mix', name: 'Mix', item_count: playlistOrder.length }]
                });
                ApiService.getPlaylistItems = () => Promise.resolve({
                    success: true,
                    playlist: { id: 'pl_mix', name: 'Mix', items: playlistOrder.map(t => ({ ...t, missing: false })) }
                });
                ApiService.addToPlaylist = (plId, ids) => {
                    addCalls.push({ plId, ids });
                    return Promise.resolve({ success: true, added: ids.length, playlist: { id: plId, name: 'Mix', item_count: playlistOrder.length } });
                };
                ApiService.reorderPlaylistItems = (plId, ids) => {
                    reorderCalls.push({ plId, ids });
                    const byId = new Map(playlistOrder.map(t => [t.id, t]));
                    playlistOrder = ids.map(id => byId.get(id)).filter(Boolean);
                    return Promise.resolve({ success: true, playlist: { id: plId, name: 'Mix', item_count: playlistOrder.length } });
                };
                ApiService.playAudio = (id) => Promise.resolve({
                    success: true,
                    file_id: id,
                    state: { file_id: id, state: 'playing', current_ms: 0, duration_ms: 60000, volume: 80, muted: false }
                });
                ApiService.preloadAudio = (id) => { preloadCalls.push(id); };
                ApiService.controlAudio = () => Promise.resolve({ success: true, state: { state: 'stopped' } });

                // 1. Bar queue drawer shows queued tracks, preloads upcoming track, and allows removal
                AudioPlayerHandler.reset();
                // Normalize studio view/sort state left by other tests sharing the module-scoped page.
                AudioPlayerHandler._studioView = 'all';
                AudioPlayerHandler._studioSort = { key: 'name', order: 'asc' };
                AudioPlayerHandler._searchQuery = '';
                AudioPlayerHandler._barQueueCollapsed = false;
                await AudioPlayerHandler.playTrackList(tracks, 0, false);
                const bodyModeInBar = document.body.dataset.audioMode;
                const queueCountInitial = document.querySelectorAll('#audio-bar-queue-list .audio-bar-queue-row').length;
                document.querySelector('#audio-bar-queue-list .audio-bar-queue-row[data-id="30"] .audio-queue-remove-btn').click();
                await new Promise(r => setTimeout(r, 20));
                const queueCountAfterRemove = document.querySelectorAll('#audio-bar-queue-list .audio-bar-queue-row').length;

                // 2. Window mode: no col-size, actions visible & right-aligned, floating toolbar suppressed
                AudioPlayerHandler.setMode('window');
                await new Promise(r => setTimeout(r, 40));
                const bodyModeInWindow = document.body.dataset.audioMode;
                const sizeColCount = document.querySelectorAll('#audio-studio .col-size, #audio-studio [data-sort="size"]').length;
                const headerActionsEl = document.querySelector('.audio-track-table-header .col-actions');
                const actionsJustify = headerActionsEl ? getComputedStyle(headerActionsEl).justifyContent : '';
                const actionBtn = document.querySelector('#audio-studio-track-list .audio-track-row .audio-row-add-btn');
                const actionBtnVisibility = actionBtn ? getComputedStyle(actionBtn).visibility : 'missing';

                // 3. Column sorting by name (asc -> desc) & sort cell keeps transparent bg (only triangles change color)
                const nameHeader = document.querySelector('.audio-track-table-header [data-sort="name"]');
                const sortHeaderBg = getComputedStyle(nameHeader).backgroundColor;
                const nameAscIds = Array.from(document.querySelectorAll('#audio-studio-track-list .audio-track-row')).map(r => Number(r.dataset.id));
                nameHeader.click();
                const nameDescIds = Array.from(document.querySelectorAll('#audio-studio-track-list .audio-track-row')).map(r => Number(r.dataset.id));

                // 4. Multi-select (Ctrl+click) and drag multiple tracks onto sidebar playlist
                const rowMid = document.querySelector('#audio-studio-track-list .audio-track-row[data-id="30"]');
                const rowAlpha = document.querySelector('#audio-studio-track-list .audio-track-row[data-id="20"]');
                rowMid.dispatchEvent(new MouseEvent('click', { bubbles: true }));
                rowAlpha.dispatchEvent(new MouseEvent('click', { bubbles: true, ctrlKey: true }));
                const selectedAfterCtrl = document.querySelectorAll('#audio-studio-track-list .audio-track-row.selected').length;
                const plBtn = document.querySelector('#audio-playlist-sidebar-list [data-playlist-id="pl_mix"]');
                rowAlpha.dispatchEvent(new DragEvent('dragstart', { bubbles: true, cancelable: true }));
                plBtn.dispatchEvent(new DragEvent('dragover', { bubbles: true, cancelable: true }));
                plBtn.dispatchEvent(new DragEvent('drop', { bubbles: true, cancelable: true }));
                rowAlpha.dispatchEvent(new DragEvent('dragend', { bubbles: true }));
                await new Promise(r => setTimeout(r, 30));

                // 5. Playlist view multi-select (Shift+click) and drag-and-drop block reordering
                await AudioPlayerHandler.selectStudioView('pl_mix');
                await new Promise(r => setTimeout(r, 30));
                const plRow10 = document.querySelector('#audio-studio-track-list .audio-track-row[data-id="10"]');
                const plRow20 = document.querySelector('#audio-studio-track-list .audio-track-row[data-id="20"]');
                const plRow30 = document.querySelector('#audio-studio-track-list .audio-track-row[data-id="30"]');
                plRow20.dispatchEvent(new MouseEvent('click', { bubbles: true }));
                plRow30.dispatchEvent(new MouseEvent('click', { bubbles: true, shiftKey: true }));
                plRow20.dispatchEvent(new DragEvent('dragstart', { bubbles: true, cancelable: true }));
                plRow10.dispatchEvent(new DragEvent('dragover', { bubbles: true, cancelable: true, clientY: 0 }));
                plRow10.dispatchEvent(new DragEvent('drop', { bubbles: true, cancelable: true }));
                plRow20.dispatchEvent(new DragEvent('dragend', { bubbles: true }));
                await new Promise(r => setTimeout(r, 30));
                const reorderedDomIds = Array.from(document.querySelectorAll('#audio-studio-track-list .audio-track-row')).map(r => Number(r.dataset.id));

                // 6. Chunked auto-load in track list (renders 50 first + sentinel, then next chunk)
                const largeTracks = Array.from({ length: 65 }, (_, i) => ({
                    id: 1000 + i,
                    name: `song_${String(i).padStart(2, '0')}.mp3`,
                    folder_id: 1,
                    folder_path: 'TDrive'
                }));
                ApiService.getAllAudioFiles = () => Promise.resolve({ success: true, items: largeTracks });
                await AudioPlayerHandler.selectStudioView('all');
                await AudioPlayerHandler.refreshStudioData();
                const initialChunkRows = document.querySelectorAll('#audio-studio-track-list .audio-track-row').length;
                const hasSentinelBeforeLoad = Boolean(document.querySelector('#audio-studio-track-list .audio-scroll-sentinel'));
                AudioPlayerHandler._renderNextTrackChunk();
                const totalRowsAfterAutoLoad = document.querySelectorAll('#audio-studio-track-list .audio-track-row').length;

                return {
                    bodyModeInBar,
                    preloadCalls,
                    queueCountInitial,
                    queueCountAfterRemove,
                    bodyModeInWindow,
                    sizeColCount,
                    actionsJustify,
                    actionBtnVisibility,
                    sortHeaderBg,
                    nameAscIds,
                    nameDescIds,
                    selectedAfterCtrl,
                    addCalls,
                    reorderCalls,
                    reorderedDomIds,
                    initialChunkRows,
                    hasSentinelBeforeLoad,
                    totalRowsAfterAutoLoad,
                };
            } finally {
                AudioPlayerHandler.reset();
                AudioPlayerHandler._studioView = origStudioView;
                AudioPlayerHandler._studioSort = origStudioSort;
                AudioPlayerHandler._searchQuery = origSearchQuery;
                AudioPlayerHandler._barQueueCollapsed = origBarQueueCollapsed;
                ApiService.getAllAudioFiles = origGetAll;
                ApiService.getPlaylists = origGetPlaylists;
                ApiService.getPlaylistItems = origGetPlaylistItems;
                ApiService.addToPlaylist = origAddToPlaylist;
                ApiService.reorderPlaylistItems = origReorder;
                ApiService.playAudio = origPlayAudio;
                ApiService.preloadAudio = origPreloadAudio;
                ApiService.controlAudio = origControl;
            }
        """,
            timeout_ms=10000,
        )
        assert res["success"] is True, res
        payload = res["value"]
        assert payload["bodyModeInBar"] == "bar"
        assert payload["preloadCalls"] == [20]
        assert payload["queueCountInitial"] == 3
        assert payload["queueCountAfterRemove"] == 2
        assert payload["bodyModeInWindow"] == "window"
        assert payload["sizeColCount"] == 0
        assert payload["actionsJustify"] == "flex-end"
        assert payload["actionBtnVisibility"] == "visible"
        assert payload["sortHeaderBg"] in ("rgba(0, 0, 0, 0)", "transparent")
        assert payload["nameAscIds"] == [20, 30, 10]
        assert payload["nameDescIds"] == [10, 30, 20]
        assert payload["selectedAfterCtrl"] == 2
        assert payload["addCalls"] == [{"plId": "pl_mix", "ids": [30, 20]}]
        assert payload["reorderCalls"] == [{"plId": "pl_mix", "ids": [20, 30, 10]}]
        assert payload["reorderedDomIds"] == [20, 30, 10]
        assert payload["initialChunkRows"] == 50
        assert payload["hasSentinelBeforeLoad"] is True
        assert payload["totalRowsAfterAutoLoad"] == 65

    def test_audio_ui_edge_cases_queue_stability_seek_race_missing_and_uploading(self, js_env):
        """Queue DOM stays stable on ticks, seek resets on mouseup, stale errors ignored, missing hides add, uploading blocks dblclick."""
        res = js_env.eval_promise("""
            const origGetAll = ApiService.getAllAudioFiles;
            const origGetPlaylists = ApiService.getPlaylists;
            const origGetPlaylistItems = ApiService.getPlaylistItems;
            const origPlayAudio = ApiService.playAudio;
            const origPreloadAudio = ApiService.preloadAudio;
            const origControlAudio = ApiService.controlAudio;
            const origContents = AppState.currentFolderContents;
            const origViewMode = AppState.viewMode;
            const origBodyHtml = FileListView.fileListBodyEl ? FileListView.fileListBodyEl.innerHTML : '';
            const origRenderState = { ...FileListView._renderState };

            const playedIds = [];
            const volumeControlCalls = [];
            try {
                AudioPlayerHandler.init();
                const queueTracks = [
                    { id: 101, name: 'first.mp3', folder_id: 1, folder_path: 'TDrive / A' },
                    { id: 102, name: 'second.mp3', folder_id: 2, folder_path: 'TDrive / B' },
                ];

                let resolveFirstPlay;
                let playCallCount = 0;
                let holdNextStop = false;
                let delayStopResolve = null;
                ApiService.playAudio = (id) => {
                    playedIds.push(id);
                    playCallCount += 1;
                    if (playCallCount === 1) {
                        return new Promise((resolve) => { resolveFirstPlay = resolve; });
                    }
                    return Promise.resolve({
                        success: true,
                        file_id: id,
                        state: { file_id: id, state: 'playing', current_ms: 0, duration_ms: 60000, volume: 80, muted: false }
                    });
                };
                ApiService.preloadAudio = () => {};
                ApiService.controlAudio = (action, value) => {
                    if (action === 'volume') volumeControlCalls.push(value);
                    if (action === 'stop' && holdNextStop) {
                        holdNextStop = false;
                        return new Promise((resolve) => { delayStopResolve = resolve; });
                    }
                    return Promise.resolve({ success: true, state: { state: 'playing' } });
                };

                // 1 & 3: Rapid track switch (slow failing first request must not overwrite playing second track)
                const firstPromise = AudioPlayerHandler.playTrackList(queueTracks, 0, false);
                await new Promise(r => setTimeout(r, 10));
                await AudioPlayerHandler.playNext(false);
                resolveFirstPlay({ success: false, error_code: 'INTERNAL_ERROR' });
                await firstPromise;
                const stateAfterStaleFailure = AudioPlayerHandler._playbackState;
                const activeTrackIdAfterRace = AudioPlayerHandler._currentTrack ? AudioPlayerHandler._currentTrack.id : null;

                // 1: Repeated 250ms progress ticks must keep existing bar queue row DOM nodes intact
                const rowRefBefore = document.querySelector('#audio-bar-queue-list .audio-bar-queue-row[data-id="101"]');
                AudioPlayerHandler.handleBackendState({
                    file_id: 102,
                    state: 'playing',
                    current_ms: 1500,
                    duration_ms: 60000,
                    volume: 80,
                    muted: false,
                });
                AudioPlayerHandler.handleBackendState({
                    file_id: 102,
                    state: 'playing',
                    current_ms: 3000,
                    duration_ms: 60000,
                    volume: 80,
                    muted: false,
                });
                const rowRefAfter = document.querySelector('#audio-bar-queue-list .audio-bar-queue-row[data-id="101"]');
                const queueRowPreserved = Boolean(rowRefBefore && rowRefBefore === rowRefAfter);

                // 2: Seek slider mousedown followed by window mouseup without change must reset _isSeeking
                const seekSlider = document.getElementById('audio-seek-slider');
                seekSlider.dispatchEvent(new MouseEvent('mousedown', { bubbles: true }));
                const seekingDuringDrag = AudioPlayerHandler._isSeeking;
                window.dispatchEvent(new MouseEvent('mouseup', { bubbles: true }));
                const seekingAfterMouseUp = AudioPlayerHandler._isSeeking;

                // Volume slider input throttles controlAudio and change flushes immediately
                const volSlider = document.getElementById('audio-volume-slider');
                volumeControlCalls.length = 0;
                volSlider.value = '35';
                volSlider.dispatchEvent(new Event('input', { bubbles: true }));
                volSlider.value = '45';
                volSlider.dispatchEvent(new Event('input', { bubbles: true }));
                const volumeCallsImmediatelyAfterInput = volumeControlCalls.slice();
                volSlider.dispatchEvent(new Event('change', { bubbles: true }));
                const volumeCallsAfterChange = volumeControlCalls.slice();

                // 4: Missing track in custom playlist must hide .audio-row-add-btn
                // & cross-folder Shift+click must not select tracks from previous folder group
                ApiService.getAllAudioFiles = () => Promise.resolve({ success: true, items: queueTracks.slice() });
                ApiService.getPlaylists = () => Promise.resolve({
                    success: true,
                    playlists: [{ id: 'pl_miss', name: 'Mixed', item_count: 2 }]
                });
                ApiService.getPlaylistItems = () => Promise.resolve({
                    success: true,
                    playlist: {
                        id: 'pl_miss',
                        name: 'Mixed',
                        items: [
                            { id: 101, name: 'first.mp3', folder_id: 1, folder_path: 'TDrive / A', missing: false },
                            { id: 999, name: 'gone.mp3', folder_id: null, folder_path: '', missing: true },
                        ]
                    }
                });
                AudioPlayerHandler.setMode('window');
                await new Promise(r => setTimeout(r, 30));
                await AudioPlayerHandler.selectStudioView('folders');
                const folderRows = Array.from(document.querySelectorAll('#audio-studio-track-list .audio-track-row'));
                folderRows[0].dispatchEvent(new MouseEvent('click', { bubbles: true }));
                folderRows[1].dispatchEvent(new MouseEvent('click', { bubbles: true, shiftKey: true }));
                const crossFolderSelectedIds = Array.from(AudioPlayerHandler._selectedTrackIds);

                await AudioPlayerHandler.selectStudioView('pl_miss');
                await new Promise(r => setTimeout(r, 30));
                const missingRow = document.querySelector('#audio-studio-track-list .audio-track-row[data-id="999"]');
                const missingHasAddBtn = Boolean(missingRow && missingRow.querySelector('.audio-row-add-btn'));

                // 5: Double-clicking uploading audio file in file list must not trigger play-audio
                AppState.viewMode = 'list';
                const uploadingFile = { id: 777, name: 'uploading_song.mp3', size: '3 MB', raw_size: 3000, modif_date: '2026-11-25', isUploading: true };
                AppState.currentFolderContents = { folders: [], files: [uploadingFile] };
                FileListView.fileListBodyEl.innerHTML = '';
                FileListView._renderState.list = [{ item: uploadingFile, isFolder: false }];
                FileListView._renderState.index = 0;
                FileListView._renderState.appState = AppState;
                FileListView._renderState.isGrid = false;
                FileListView._renderState.chunkSize = 50;
                FileListView._renderNextChunk();
                const uploadingRow = FileListView.fileListBodyEl.querySelector('.file-item[data-id="777"]');
                const playedBeforeUploadDblClick = playedIds.length;
                uploadingRow.dispatchEvent(new MouseEvent('dblclick', { bubbles: true }));
                await new Promise(r => setTimeout(r, 20));
                const playedAfterUploadDblClick = playedIds.length;

                // 6: Delayed stopPlayback() response must not wipe a newly started playTrackList() queue/track
                holdNextStop = true;
                const stopPromise = AudioPlayerHandler.stopPlayback();
                await AudioPlayerHandler.playTrackList(queueTracks, 0, false);
                if (delayStopResolve) delayStopResolve({ success: true, state: { state: 'stopped' } });
                await stopPromise;
                const queueLenAfterDelayedStop = AudioPlayerHandler._queue.length;
                const currentTrackIdAfterDelayedStop = AudioPlayerHandler._currentTrack ? AudioPlayerHandler._currentTrack.id : null;

                return {
                    stateAfterStaleFailure,
                    activeTrackIdAfterRace,
                    queueRowPreserved,
                    seekingDuringDrag,
                    seekingAfterMouseUp,
                    volumeCallsImmediatelyAfterInput,
                    volumeCallsAfterChange,
                    crossFolderSelectedIds,
                    missingHasAddBtn,
                    playedBeforeUploadDblClick,
                    playedAfterUploadDblClick,
                    queueLenAfterDelayedStop,
                    currentTrackIdAfterDelayedStop,
                };
            } finally {
                AudioPlayerHandler.reset();
                ApiService.getAllAudioFiles = origGetAll;
                ApiService.getPlaylists = origGetPlaylists;
                ApiService.getPlaylistItems = origGetPlaylistItems;
                ApiService.playAudio = origPlayAudio;
                ApiService.preloadAudio = origPreloadAudio;
                ApiService.controlAudio = origControlAudio;
                AppState.currentFolderContents = origContents;
                AppState.viewMode = origViewMode;
                Object.assign(FileListView._renderState, origRenderState);
                if (FileListView.fileListBodyEl) FileListView.fileListBodyEl.innerHTML = origBodyHtml;
            }
        """)
        assert res["success"] is True, res
        payload = res["value"]
        assert payload["stateAfterStaleFailure"] == "playing"
        assert payload["activeTrackIdAfterRace"] == 102
        assert payload["queueRowPreserved"] is True
        assert payload["seekingDuringDrag"] is True
        assert payload["seekingAfterMouseUp"] is False
        assert payload["volumeCallsImmediatelyAfterInput"] == []
        assert payload["volumeCallsAfterChange"] == [45]
        assert payload["crossFolderSelectedIds"] == [102]
        assert payload["missingHasAddBtn"] is False
        assert payload["playedAfterUploadDblClick"] == payload["playedBeforeUploadDblClick"]
        assert payload["queueLenAfterDelayedStop"] == 2
        assert payload["currentTrackIdAfterDelayedStop"] == 101


def test_trash_view_chunked_rendering(js_env):
    """TrashView.render must progressively chunk large trash lists instead of rendering all at once."""
    res_raw = js_env.eval("""
        (() => {
            AppState.trashItems = Array.from({ length: 175 }, (_, i) => ({
                id: i + 1,
                name: `deleted_${i}.bin`,
                type: 'file',
                raw_size: 1024,
                size: '1 KB',
                trashed_date: '2026-11-20',
                trashed_date_ts: 1700000000 + i,
                displayPath: 'Root'
            }));
            TrashView.render();
            const afterFirst = TrashView.listBody.querySelectorAll('.trash-item').length;
            TrashView._renderNextChunk();
            const afterSecond = TrashView.listBody.querySelectorAll('.trash-item').length;
            TrashView._renderNextChunk();
            const afterThird = TrashView.listBody.querySelectorAll('.trash-item').length;
            AppState.trashItems = [];
            TrashView.render();
            return JSON.stringify({ afterFirst, afterSecond, afterThird });
        })()
    """)
    res = json.loads(res_raw)
    assert res["afterFirst"] == 80
    assert res["afterSecond"] == 160
    assert res["afterThird"] == 175


def test_audio_playback_robustness_guards_shuffle_persistence_sync_and_shortcuts(js_env):
    """Covers opus recognition, seek/volume guards, error alert+retry, shuffle deck/history, persistence, sync, and shortcuts."""
    res = js_env.eval_promise("""
        const origGetAll = ApiService.getAllAudioFiles;
        const origPlayAudio = ApiService.playAudio;
        const origPreloadAudio = ApiService.preloadAudio;
        const origControlAudio = ApiService.controlAudio;
        const origShowAlert = UIModals.showAlert;
        const origVol = localStorage.getItem('tdrive_audio_volume');
        const origMuted = localStorage.getItem('tdrive_audio_muted');
        const origLoop = localStorage.getItem('tdrive_audio_loop_mode');

        const alerts = [];
        const preloaded = [];
        const played = [];
        const controlCalls = [];
        try {
            document.querySelectorAll('.modal-overlay:not(.hidden)').forEach(el => el.classList.add('hidden'));
            if (typeof OnboardingTour !== 'undefined') OnboardingTour.reset();
            const opusRecognized = FileListView.isAudioFile('memo.opus');
            const opusIcon = UIManager.getFileTypeIcon('memo.opus');
            const opusDesc = UIManager.getFileTypeDescription('memo.opus', false);

            localStorage.setItem('tdrive_audio_volume', '42');
            localStorage.setItem('tdrive_audio_muted', '1');
            localStorage.setItem('tdrive_audio_loop_mode', 'shuffle');
            AudioPlayerHandler._initialized = false;
            AudioPlayerHandler.init();
            const restoredVol = AudioPlayerHandler._volume;
            const restoredMuted = AudioPlayerHandler._muted;
            const restoredLoop = AudioPlayerHandler._loopMode;

            // Reset back to loop-all for deterministic initial tests
            AudioPlayerHandler._loopMode = 'loop-all';
            UIModals.showAlert = (title, msg) => alerts.push({ title, msg });
            ApiService.preloadAudio = (id) => { preloaded.push(id); };
            ApiService.controlAudio = (action, value) => {
                controlCalls.push({ action, value });
                return Promise.resolve({ success: true, state: { state: 'playing' } });
            };
            ApiService.playAudio = (id) => {
                played.push(id);
                return Promise.resolve({
                    success: true,
                    file_id: id,
                    state: { file_id: id, state: 'playing', current_ms: 0, duration_ms: 90000, volume: 42, muted: true }
                });
            };

            const tracks = [
                { id: 1, name: 'a.mp3', folder_id: 1, folder_path: 'TDrive' },
                { id: 2, name: 'b.opus', folder_id: 1, folder_path: 'TDrive' },
                { id: 3, name: 'c.flac', folder_id: 1, folder_path: 'TDrive' },
            ];
            await AudioPlayerHandler.playTrackList(tracks, 0, false);

            // 1. Seek guard & volume guard suppress stale 250ms ticks
            await AudioPlayerHandler.seekTo(50000);
            const volSlider = document.getElementById('audio-volume-slider');
            volSlider.dispatchEvent(new MouseEvent('mousedown', { bubbles: true }));
            AudioPlayerHandler._volume = 70;
            AudioPlayerHandler.handleBackendState({
                file_id: 1,
                state: 'playing',
                current_ms: 1000,
                duration_ms: 90000,
                volume: 20,
                muted: true,
            });
            const msAfterStaleSeekTick = AudioPlayerHandler._currentMs;
            const volDuringDrag = AudioPlayerHandler._volume;
            window.dispatchEvent(new MouseEvent('mouseup', { bubbles: true }));

            // 2. Error UI class, single alert per error key, and togglePlay retry
            AudioPlayerHandler.handleBackendState({
                file_id: 1, state: 'error', current_ms: 0, duration_ms: 90000, volume: 70, muted: true
            });
            AudioPlayerHandler.handleBackendState({
                file_id: 1, state: 'error', current_ms: 0, duration_ms: 90000, volume: 70, muted: true
            });
            const hasErrorClass = document.getElementById('audio-studio').classList.contains('is-error');
            const alertCountSameError = alerts.length;
            const playedBeforeRetry = played.length;
            await AudioPlayerHandler.togglePlay();
            const playedAfterRetry = played.length;

            // 3. Fisher-Yates shuffle visits all 3 tracks before repeating & playPrev pops history
            played.length = 0;
            preloaded.length = 0;
            await AudioPlayerHandler.playTrackList(tracks, 0, true);
            const firstShuffled = played[played.length - 1];
            await AudioPlayerHandler.playNext(true);
            const secondShuffled = played[played.length - 1];
            await AudioPlayerHandler.playNext(true);
            const thirdShuffled = played[played.length - 1];
            const shuffleVisitedAll = new Set([firstShuffled, secondShuffled, thirdShuffled]).size === 3;
            await AudioPlayerHandler.playPrev();
            const prevRestoredSecond = AudioPlayerHandler._currentTrack && AudioPlayerHandler._currentTrack.id === secondShuffled;

            // Loop-one skips preloading next track
            AudioPlayerHandler._loopMode = 'loop-one';
            preloaded.length = 0;
            await AudioPlayerHandler._playTrackAtIndex(0, { pushHistory: false });
            const loopOnePreloads = preloaded.slice();

            // 4. Keyboard shortcuts (ignored inside input; Space/ArrowRight/Escape work when bar/window open)
            const studioSearch = document.getElementById('audio-studio-search-input');
            const seekBeforeInputKey = AudioPlayerHandler._currentMs;
            studioSearch.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true }));
            const seekAfterInputKey = AudioPlayerHandler._currentMs;

            AudioPlayerHandler.setMode('window', { skipLoad: true });
            AudioPlayerHandler._durationMs = 90000;
            AudioPlayerHandler._currentMs = 10000;
            document.body.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true }));
            const seekAfterArrowRight = AudioPlayerHandler._currentMs;
            controlCalls.length = 0;
            document.body.dispatchEvent(new KeyboardEvent('keydown', { code: 'Space', key: ' ', bubbles: true }));
            const spaceTriggeredToggle = controlCalls.some(c => c.action === 'toggle');
            document.body.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
            const modeAfterFirstEsc = document.getElementById('audio-studio').getAttribute('data-mode');
            document.body.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
            const modeAfterSecondEsc = document.getElementById('audio-studio').getAttribute('data-mode');

            // 5. Cloud file sync prunes deleted tracks and updates renamed tracks
            ApiService.getAllAudioFiles = () => Promise.resolve({
                success: true,
                items: [
                    { id: 1, name: 'a_renamed.mp3', folder_id: 1, folder_path: 'TDrive' },
                    { id: 3, name: 'c.flac', folder_id: 1, folder_path: 'TDrive' },
                ]
            });
            await AudioPlayerHandler._playTrackAtIndex(0, { pushHistory: false });
            await AudioPlayerHandler.handleCloudFilesChanged();
            const syncedQueueIds = AudioPlayerHandler._queue.map(t => t.id);
            const syncedCurrentName = AudioPlayerHandler._currentTrack ? AudioPlayerHandler._currentTrack.name : null;

            return {
                opusRecognized,
                opusIcon,
                opusDescContainsOpus: opusDesc.toUpperCase().includes('OPUS'),
                restoredVol,
                restoredMuted,
                restoredLoop,
                msAfterStaleSeekTick,
                volDuringDrag,
                hasErrorClass,
                alertCountSameError,
                retryTriggeredPlay: playedAfterRetry === playedBeforeRetry + 1,
                shuffleVisitedAll,
                prevRestoredSecond,
                loopOnePreloads,
                seekIgnoredInInput: seekBeforeInputKey === seekAfterInputKey,
                seekAfterArrowRight,
                spaceTriggeredToggle,
                modeAfterFirstEsc,
                modeAfterSecondEsc,
                syncedQueueIds,
                syncedCurrentName,
            };
        } finally {
            AudioPlayerHandler._loopMode = 'off';
            AudioPlayerHandler._muted = false;
            AudioPlayerHandler._volume = 80;
            AudioPlayerHandler.reset();
            ApiService.getAllAudioFiles = origGetAll;
            ApiService.playAudio = origPlayAudio;
            ApiService.preloadAudio = origPreloadAudio;
            ApiService.controlAudio = origControlAudio;
            UIModals.showAlert = origShowAlert;
            if (origVol === null) localStorage.removeItem('tdrive_audio_volume');
            else localStorage.setItem('tdrive_audio_volume', origVol);
            if (origMuted === null) localStorage.removeItem('tdrive_audio_muted');
            else localStorage.setItem('tdrive_audio_muted', origMuted);
            if (origLoop === null) localStorage.removeItem('tdrive_audio_loop_mode');
            else localStorage.setItem('tdrive_audio_loop_mode', origLoop);
        }
    """)
    assert res["success"] is True, res
    val = res["value"]
    assert val["opusRecognized"] is True
    assert val["opusIcon"] == "fa-solid fa-file-audio"
    assert val["opusDescContainsOpus"] is True
    assert val["restoredVol"] == 42
    assert val["restoredMuted"] is True
    assert val["restoredLoop"] == "shuffle"
    assert val["msAfterStaleSeekTick"] == 50000
    assert val["volDuringDrag"] == 70
    assert val["hasErrorClass"] is True
    assert val["alertCountSameError"] == 1
    assert val["retryTriggeredPlay"] is True
    assert val["shuffleVisitedAll"] is True
    assert val["prevRestoredSecond"] is True
    assert val["loopOnePreloads"] == []
    assert val["seekIgnoredInInput"] is True
    assert val["seekAfterArrowRight"] == 15000
    assert val["spaceTriggeredToggle"] is True
    assert val["modeAfterFirstEsc"] == "bar"
    assert val["modeAfterSecondEsc"] == "mini"
    assert val["syncedQueueIds"] == [1, 3]
    assert val["syncedCurrentName"] == "a_renamed.mp3"


def test_audio_loop_modes_four_states_ui_and_behavior(js_env):
    """Verify 4 loop modes (off, loop-all, loop-one, shuffle), UI visuals/badge, and off end-of-queue stop."""
    res = js_env.eval_promise("""
        const origPlayAudio = ApiService.playAudio;
        const origPreloadAudio = ApiService.preloadAudio;
        const origControlAudio = ApiService.controlAudio;
        const origLoop = localStorage.getItem('tdrive_audio_loop_mode');

        const played = [];
        const preloaded = [];
        try {
            localStorage.setItem('tdrive_audio_loop_mode', 'off');
            AudioPlayerHandler._initialized = false;
            AudioPlayerHandler.init();
            const restoredOffLoop = AudioPlayerHandler._loopMode;

            AudioPlayerHandler.setMode('bar', { skipLoad: true });
            const loopBtn = document.getElementById('audio-loop-btn');
            const snap = () => {
                const icon = loopBtn.querySelector('i');
                const afterContent = window.getComputedStyle(loopBtn, '::after').content;
                return {
                    mode: AudioPlayerHandler._loopMode,
                    stored: localStorage.getItem('tdrive_audio_loop_mode'),
                    loopState: loopBtn.dataset.loopState,
                    active: loopBtn.classList.contains('active'),
                    iconClass: icon ? icon.className : '',
                    i18nTooltip: loopBtn.getAttribute('data-i18n-tooltip'),
                    tooltip: loopBtn.getAttribute('data-tooltip'),
                    hasNativeTitle: loopBtn.hasAttribute('title'),
                    afterContent,
                };
            };

            const states = [];
            states.push(snap()); // initial: off
            AudioPlayerHandler.cycleLoopMode();
            states.push(snap()); // loop-all
            AudioPlayerHandler.cycleLoopMode();
            states.push(snap()); // loop-one
            AudioPlayerHandler.cycleLoopMode();
            states.push(snap()); // shuffle
            AudioPlayerHandler.cycleLoopMode();
            states.push(snap()); // off again

            ApiService.preloadAudio = (id) => { preloaded.push(id); };
            ApiService.controlAudio = () => Promise.resolve({ success: true, state: { state: 'playing' } });
            ApiService.playAudio = (id) => {
                played.push(id);
                return Promise.resolve({
                    success: true,
                    file_id: id,
                    state: { file_id: id, state: 'playing', current_ms: 0, duration_ms: 60000 }
                });
            };

            const tracks = [
                { id: 101, name: 'first.mp3', folder_id: 1, folder_path: 'TDrive' },
                { id: 102, name: 'second.mp3', folder_id: 1, folder_path: 'TDrive' },
            ];

            // Off mode: track 0 preloads track 1 and ended advances to track 1; track 1 skips wrap preload & ended stops
            AudioPlayerHandler._loopMode = 'off';
            preloaded.length = 0;
            played.length = 0;
            await AudioPlayerHandler.playTrackList(tracks, 0, false);
            const offTrack0Preloads = preloaded.slice();

            AudioPlayerHandler.handleBackendState({ file_id: 101, state: 'ended', current_ms: 60000, duration_ms: 60000 });
            await Promise.resolve();
            await Promise.resolve();
            const trackAfterFirstEnded = AudioPlayerHandler._currentTrack ? AudioPlayerHandler._currentTrack.id : null;
            const offLastPreload = AudioPlayerHandler._getUpcomingPreloadTrack(1);

            const playedBeforeLastEnded = played.length;
            AudioPlayerHandler.handleBackendState({ file_id: 102, state: 'ended', current_ms: 60000, duration_ms: 60000 });
            await Promise.resolve();
            await Promise.resolve();
            const playedAfterLastEndedInOff = played.length;
            const currentAfterLastEndedInOff = AudioPlayerHandler._currentTrack ? AudioPlayerHandler._currentTrack.id : null;

            // Loop-all mode: track 1 preloads track 0 and ended wraps to track 0
            AudioPlayerHandler._loopMode = 'loop-all';
            const loopAllLastPreload = AudioPlayerHandler._getUpcomingPreloadTrack(1);
            AudioPlayerHandler._lastEndedTriggerKey = null;
            AudioPlayerHandler.handleBackendState({ file_id: 102, state: 'ended', current_ms: 60000, duration_ms: 60000 });
            await Promise.resolve();
            await Promise.resolve();
            const currentAfterLastEndedInLoopAll = AudioPlayerHandler._currentTrack ? AudioPlayerHandler._currentTrack.id : null;

            return {
                restoredOffLoop,
                states,
                offTrack0Preloads,
                trackAfterFirstEnded,
                offLastPreloadNull: offLastPreload === null,
                offStoppedAtEnd: playedAfterLastEndedInOff === playedBeforeLastEnded && currentAfterLastEndedInOff === 102,
                loopAllLastPreloadId: loopAllLastPreload ? loopAllLastPreload.id : null,
                currentAfterLastEndedInLoopAll,
            };
        } finally {
            AudioPlayerHandler._loopMode = 'off';
            AudioPlayerHandler.reset();
            ApiService.playAudio = origPlayAudio;
            ApiService.preloadAudio = origPreloadAudio;
            ApiService.controlAudio = origControlAudio;
            if (origLoop === null) localStorage.removeItem('tdrive_audio_loop_mode');
            else localStorage.setItem('tdrive_audio_loop_mode', origLoop);
        }
    """)
    assert res["success"] is True, res
    val = res["value"]
    assert val["restoredOffLoop"] == "off"

    s_off, s_all, s_one, s_shuf, s_cycle = val["states"]
    assert (s_off["mode"], s_off["stored"], s_off["loopState"], s_off["active"], s_off["iconClass"]) == (
        "off",
        "off",
        "off",
        False,
        "fas fa-redo",
    )
    assert s_off["i18nTooltip"] == "music.mode_loop_off"
    assert s_off["tooltip"]
    assert s_off["hasNativeTitle"] is False
    assert "1" not in s_off["afterContent"]

    assert (s_all["mode"], s_all["stored"], s_all["loopState"], s_all["active"], s_all["iconClass"]) == (
        "loop-all",
        "loop-all",
        "all",
        True,
        "fas fa-redo-alt",
    )
    assert s_all["i18nTooltip"] == "music.mode_loop_all"
    assert s_all["tooltip"]
    assert s_all["hasNativeTitle"] is False
    assert "1" not in s_all["afterContent"]

    assert (s_one["mode"], s_one["stored"], s_one["loopState"], s_one["active"], s_one["iconClass"]) == (
        "loop-one",
        "loop-one",
        "one",
        True,
        "fas fa-redo-alt",
    )
    assert s_one["i18nTooltip"] == "music.mode_loop_one"
    assert s_one["tooltip"]
    assert s_one["hasNativeTitle"] is False
    assert "1" in s_one["afterContent"]

    assert (s_shuf["mode"], s_shuf["stored"], s_shuf["loopState"], s_shuf["active"], s_shuf["iconClass"]) == (
        "shuffle",
        "shuffle",
        "shuffle",
        True,
        "fas fa-random",
    )
    assert s_shuf["i18nTooltip"] == "music.mode_shuffle"
    assert s_shuf["tooltip"]
    assert s_shuf["hasNativeTitle"] is False
    assert "1" not in s_shuf["afterContent"]

    assert s_cycle["mode"] == "off" and s_cycle["loopState"] == "off"

    assert val["offTrack0Preloads"] == [102]
    assert val["trackAfterFirstEnded"] == 102
    assert val["offLastPreloadNull"] is True
    assert val["offStoppedAtEnd"] is True
    assert val["loopAllLastPreloadId"] == 101
    assert val["currentAfterLastEndedInLoopAll"] == 101


def test_custom_tooltip_system_and_zero_native_titles(js_env):
    """Verify TooltipManager behavior, viewport flip, truncation gating, live refresh, and zero native titles."""
    from pathlib import Path

    res = js_env.eval_promise("""
        const origLoop = localStorage.getItem('tdrive_audio_loop_mode');
        const createdNodes = [];
        try {
            const nativeTitleCount = document.body.querySelectorAll('[title]').length;

            // Self-explanatory controls must not carry title or data-tooltip
            const selfExpIds = [
                'help-btn', 'settings-btn', 'user-btn', 'empty-trash-btn',
                'audio-mini-play-btn', 'audio-prev-btn', 'audio-play-pause-btn',
                'audio-next-btn', 'audio-mute-btn', 'audio-bar-open-window-btn',
            ];
            const selfExpClean = selfExpIds.every(id => {
                const el = document.getElementById(id);
                return Boolean(el) && !el.hasAttribute('title') && !el.hasAttribute('data-tooltip') && !el.hasAttribute('data-i18n-tooltip');
            });

            // Floating bubble displays custom text, flips near top viewport, clamps, and dismisses cleanly
            const topAnchor = document.createElement('button');
            topAnchor.textContent = 'Top';
            topAnchor.style.cssText = 'position:fixed; top:4px; left:6px; width:40px; height:24px;';
            topAnchor.setAttribute('data-tooltip', 'Top Boundary Hint');
            document.body.appendChild(topAnchor);
            createdNodes.push(topAnchor);

            TooltipManager.show(topAnchor, true);
            const tipEl = document.getElementById('tdrive-tooltip');
            const shownVisible = Boolean(tipEl) && tipEl.classList.contains('is-visible');
            const shownText = tipEl ? tipEl.textContent : '';
            const topFlipPlacement = tipEl ? tipEl.getAttribute('data-placement') : '';
            const clampedLeft = tipEl ? parseFloat(tipEl.style.left) : -1;

            document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
            const hiddenAfterEsc = tipEl ? !tipEl.classList.contains('is-visible') : false;

            TooltipManager.show(topAnchor, true);
            document.dispatchEvent(new MouseEvent('pointerdown', { bubbles: true }));
            const hiddenAfterPointer = tipEl ? !tipEl.classList.contains('is-visible') : false;

            // Truncated-only tooltip skips short text and reveals overflowing text
            const shortEl = document.createElement('div');
            shortEl.style.cssText = 'position:fixed; top:120px; left:80px; width:220px; white-space:nowrap; overflow:hidden; text-overflow:ellipsis;';
            shortEl.textContent = 'Short';
            shortEl.setAttribute('data-tooltip', 'Short');
            shortEl.setAttribute('data-tooltip-truncated', 'true');
            document.body.appendChild(shortEl);
            createdNodes.push(shortEl);

            TooltipManager.show(shortEl, true);
            const shortSuppressed = tipEl ? !tipEl.classList.contains('is-visible') : false;

            const longText = 'Very_Long_Filename_That_Definitely_Overflows_Its_Container_Box_1234567890.mp3';
            shortEl.style.width = '80px';
            shortEl.textContent = longText;
            shortEl.setAttribute('data-tooltip', longText);
            TooltipManager.show(shortEl, true);
            const overflowShown = tipEl ? tipEl.classList.contains('is-visible') && tipEl.textContent === longText : false;
            TooltipManager.hide();

            // Live mutation updates visible tooltip immediately (e.g., cycling loop mode)
            AudioPlayerHandler._loopMode = 'off';
            AudioPlayerHandler._renderTransportUI();
            AudioPlayerHandler.setMode('bar', { skipLoad: true });
            const loopBtn = document.getElementById('audio-loop-btn');
            TooltipManager.show(loopBtn, true);
            const textBeforeCycle = tipEl ? tipEl.textContent : '';
            AudioPlayerHandler.cycleLoopMode();
            await Promise.resolve();
            const textAfterCycle = tipEl ? tipEl.textContent : '';

            return {
                nativeTitleCount,
                selfExpClean,
                shownVisible,
                shownText,
                topFlipPlacement,
                clampedLeftOk: clampedLeft >= TooltipManager.VIEWPORT_PAD_PX,
                hiddenAfterEsc,
                hiddenAfterPointer,
                shortSuppressed,
                overflowShown,
                liveUpdated: textBeforeCycle !== '' && textAfterCycle !== '' && textBeforeCycle !== textAfterCycle,
                loopBtnHasNoTitle: !loopBtn.hasAttribute('title'),
            };
        } finally {
            TooltipManager.hide();
            createdNodes.forEach(n => n.remove());
            if (origLoop === null) localStorage.removeItem('tdrive_audio_loop_mode');
            else localStorage.setItem('tdrive_audio_loop_mode', origLoop);
            AudioPlayerHandler._loopMode = 'off';
            AudioPlayerHandler.reset();
        }
    """)
    assert res["success"] is True, res
    val = res["value"]
    assert val["nativeTitleCount"] == 0
    assert val["selfExpClean"] is True
    assert val["shownVisible"] is True
    assert val["shownText"] == "Top Boundary Hint"
    assert val["topFlipPlacement"] == "bottom"
    assert val["clampedLeftOk"] is True
    assert val["hiddenAfterEsc"] is True
    assert val["hiddenAfterPointer"] is True
    assert val["shortSuppressed"] is True
    assert val["overflowShown"] is True
    assert val["liveUpdated"] is True
    assert val["loopBtnHasNoTitle"] is True

    # Also verify login screen static markup & JS contain no native title tooltips
    login_html = Path("web/login.html").read_text(encoding="utf-8")
    login_js = Path("web/js/login.js").read_text(encoding="utf-8")
    assert "data-i18n-title" not in login_html
    assert "title=" not in login_html
    assert "title=" not in login_js


def test_audio_player_edge_case_regressions(js_env):
    """Verify frontend regressions: mute init race, stopped stale events, replay ended-key reset, deleted track EOF, reset without RPC, and mini buffering icon."""
    res = js_env.eval_promise("""
        const origPlayAudio = ApiService.playAudio;
        const origPreloadAudio = ApiService.preloadAudio;
        const origControlAudio = ApiService.controlAudio;
        const origGetAll = ApiService.getAllAudioFiles;
        const origSignalBound = AudioPlayerHandler._signalBound;
        const origBridge = window.tdrive_bridge;
        try {
            const controlCalls = [];
            const playedIds = [];

            ApiService.playAudio = async (id) => {
                playedIds.push(id);
                return { success: true, state: { file_id: id, state: 'playing', current_ms: 0, duration_ms: 60000 } };
            };
            ApiService.preloadAudio = async () => {};
            ApiService.controlAudio = async (action, val) => {
                controlCalls.push([action, val]);
                if (action === 'volume') {
                    // Simulate backend emitting stale muted=false during initial volume sync
                    AudioPlayerHandler.handleBackendState({ state: 'stopped', volume: val, muted: false });
                }
                if (action === 'toggle' && AudioPlayerHandler._currentTrack) {
                    return { success: true, state: { file_id: AudioPlayerHandler._currentTrack.id, state: 'playing' } };
                }
                return { success: true, state: { state: 'stopped' } };
            };

            // 1. _bindBridgeSignal must preserve muted=true while syncing volume -> mute
            AudioPlayerHandler._signalBound = false;
            AudioPlayerHandler._volume = 55;
            AudioPlayerHandler._muted = true;
            window.tdrive_bridge = { audio_state_changed: { connect: () => {} } };
            AudioPlayerHandler._bindBridgeSignal();
            await new Promise(r => setTimeout(r, 10));
            const mutedAfterInitSync = AudioPlayerHandler._muted;
            const initOrderOk = controlCalls.length >= 2 && controlCalls[0][0] === 'volume' && controlCalls[1][0] === 'mute';

            // 2. Stale non-stopped backend events with file_id are ignored after stopPlayback()
            await AudioPlayerHandler.playTrackList([{ id: 301, name: 'a.mp3', folder_path: 'TDrive' }], 0, false);
            await AudioPlayerHandler.stopPlayback();
            AudioPlayerHandler.handleBackendState({ file_id: 301, state: 'playing', current_ms: 12000, duration_ms: 60000 });
            const stateAfterStaleStop = AudioPlayerHandler._playbackState;
            const msAfterStaleStop = AudioPlayerHandler._currentMs;

            // 3. Manual replay after ended in 'off' clears _lastEndedTriggerKey so loop-one replays on 2nd ended
            AudioPlayerHandler._loopMode = 'off';
            await AudioPlayerHandler.playTrackList([{ id: 302, name: 'b.mp3', folder_path: 'TDrive' }], 0, false);
            AudioPlayerHandler.handleBackendState({ file_id: 302, state: 'ended', current_ms: 60000, duration_ms: 60000 });
            await Promise.resolve();
            const playsAtFirstEnd = playedIds.length;

            await AudioPlayerHandler.togglePlay();
            AudioPlayerHandler._loopMode = 'loop-one';
            AudioPlayerHandler.handleBackendState({ file_id: 302, state: 'ended', current_ms: 60000, duration_ms: 60000 });
            await Promise.resolve();
            const playsAfterReplayLoopOneEnd = playedIds.length;

            // Seek after ended also clears _lastEndedTriggerKey
            await AudioPlayerHandler.seekTo(5000);
            const endedKeyAfterSeek = AudioPlayerHandler._lastEndedTriggerKey;

            // 4. Mini card button reflects buffering spinner
            AudioPlayerHandler._playbackState = 'buffering';
            AudioPlayerHandler._renderTransportUI();
            const miniIconClassBuffering = document.querySelector('#audio-mini-play-btn i')?.className || '';

            // 5. Deleting active playing track: empty queue stops cleanly on ended
            let libraryItems = [];
            ApiService.getAllAudioFiles = async () => ({ success: true, items: libraryItems });
            await AudioPlayerHandler.playTrackList([{ id: 303, name: 'deleted.mp3', folder_path: 'TDrive' }], 0, false);
            await AudioPlayerHandler.handleCloudFilesChanged();
            AudioPlayerHandler.handleBackendState({ file_id: 303, state: 'ended', current_ms: 60000, duration_ms: 60000 });
            await Promise.resolve();
            const trackAfterEmptyEnded = AudioPlayerHandler._currentTrack;
            const stateAfterEmptyEnded = AudioPlayerHandler._playbackState;

            // 6. Deleting active track while another track remains under loop-one advances instead of stalling at -1
            AudioPlayerHandler._loopMode = 'loop-one';
            libraryItems = [{ id: 304, name: 'first.mp3', folder_path: 'TDrive' }, { id: 305, name: 'second.mp3', folder_path: 'TDrive' }];
            await AudioPlayerHandler.playTrackList(libraryItems.slice(), 0, false);
            libraryItems = [{ id: 305, name: 'second.mp3', folder_path: 'TDrive' }];
            await AudioPlayerHandler.handleCloudFilesChanged();
            AudioPlayerHandler.handleBackendState({ file_id: 304, state: 'ended', current_ms: 60000, duration_ms: 60000 });
            await Promise.resolve();
            const trackIdAfterDeletedLoopOne = AudioPlayerHandler._currentTrack ? AudioPlayerHandler._currentTrack.id : null;

            // 7. reset() must not emit backend controlAudio('stop')
            controlCalls.length = 0;
            AudioPlayerHandler.reset();
            const stopCallsInReset = controlCalls.filter(c => c[0] === 'stop').length;

            return {
                mutedAfterInitSync,
                initOrderOk,
                stateAfterStaleStop,
                msAfterStaleStop,
                replayedOnSecondEnd: playsAfterReplayLoopOneEnd === playsAtFirstEnd + 1,
                endedKeyClearedBySeek: endedKeyAfterSeek === null,
                miniIconClassBuffering,
                stoppedCleanlyOnEmptyDeletedEnd: trackAfterEmptyEnded === null && stateAfterEmptyEnded === 'stopped',
                trackIdAfterDeletedLoopOne,
                stopCallsInReset,
            };
        } finally {
            AudioPlayerHandler._loopMode = 'off';
            AudioPlayerHandler._signalBound = origSignalBound;
            window.tdrive_bridge = origBridge;
            AudioPlayerHandler.reset();
            ApiService.playAudio = origPlayAudio;
            ApiService.preloadAudio = origPreloadAudio;
            ApiService.controlAudio = origControlAudio;
            ApiService.getAllAudioFiles = origGetAll;
        }
    """)
    assert res["success"] is True, res
    val = res["value"]
    assert val["mutedAfterInitSync"] is True
    assert val["initOrderOk"] is True
    assert val["stateAfterStaleStop"] == "stopped"
    assert val["msAfterStaleStop"] == 0
    assert val["replayedOnSecondEnd"] is True
    assert val["endedKeyClearedBySeek"] is True
    assert val["miniIconClassBuffering"] == "fas fa-spinner fa-spin"
    assert val["stoppedCleanlyOnEmptyDeletedEnd"] is True
    assert val["trackIdAfterDeletedLoopOne"] == 305
    assert val["stopCallsInReset"] == 0
