"""
Unit tests for web/js/core/api_service.js, state.js, and ui_manager.js.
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


class JSEnv:
    """Helper wrapper for evaluating JS in a PySide6 QWebEnginePage with QWebChannel."""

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
        """Evaluates an async JS expression/promise and returns the resolved result as Python dict/value."""
        self.eval("window.__eval_done = false; window.__eval_result = null;")
        wrapped = f"""
        (async function() {{
            try {{
                const res = await ({script});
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
def js_page(qapp):
    """
    Module-scoped QWebEnginePage fixture loading web/index.html with Bridge bound to QWebChannel.
    """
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

    channel = QWebChannel()
    channel.registerObject("tdrive_bridge", bridge)

    page = QWebEnginePage()
    page.setWebChannel(channel)

    html_path = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "web", "index.html")).replace(
        "\\", "/"
    )
    html_url = QUrl.fromLocalFile(html_path)

    loop_load = QEventLoop()
    page.loadFinished.connect(lambda ok: loop_load.quit())
    page.setUrl(html_url)

    timer = QTimer()
    timer.setSingleShot(True)
    timer.timeout.connect(loop_load.quit)
    timer.start(5000)
    loop_load.exec()

    env = JSEnv(page)

    # Wait for window.tdrive_bridge initialization
    loop_wait = QEventLoop()

    def check_bridge():
        QCoreApplication.processEvents()
        is_ready = env.eval("Boolean(window.tdrive_bridge)")
        if is_ready:
            loop_wait.quit()
        else:
            QTimer.singleShot(100, check_bridge)

    check_bridge()
    timer_wait = QTimer()
    timer_wait.setSingleShot(True)
    timer_wait.timeout.connect(loop_wait.quit)
    timer_wait.start(5000)
    loop_wait.exec()

    yield env

    try:
        page.setWebChannel(None)
        channel.deregisterObject(bridge)
        page.deleteLater()
        channel.deleteLater()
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
    del env, page, channel, bridge
    QCoreApplication.processEvents()
    gc.collect()


# --- Tests for ApiService ---


def test_api_service_exists(js_page):
    res = js_page.eval("typeof ApiService")
    assert res == "object"


def test_api_service_call_bridge_success(js_page):
    script = "ApiService._callBridge('get_os_sep')"
    res = js_page.eval_promise(script)
    assert res["success"] is True, f"Failed: {res}"
    assert res["value"] in ("/", "\\")


def test_api_service_call_bridge_missing_function(js_page):
    script = "ApiService._callBridge('non_existent_function_12345')"
    res = js_page.eval_promise(script)
    assert res["success"] is False
    assert "not available" in res["error"] or "does not exist" in res["error"]


def test_api_service_fire_and_forget(js_page):
    script1 = "ApiService._fireAndForget('get_os_sep'); 'OK';"
    assert js_page.eval(script1) == "OK"

    script2 = "ApiService._fireAndForget('missing_func'); 'OK';"
    assert js_page.eval(script2) == "OK"


def test_api_service_call_bridge_signal_success(js_page):
    # Test _callBridgeSignal with mock signal or bridge function
    script = """
    new Promise((resolve, reject) => {
        const origSignal = window.tdrive_bridge.queryResultReady;
        let mockListeners = [];
        window.tdrive_bridge.queryResultReady = {
            connect: fn => mockListeners.push(fn),
            disconnect: fn => mockListeners = mockListeners.filter(l => l !== fn)
        };
        const origFunc = window.tdrive_bridge.get_folder_contents;
        window.tdrive_bridge.get_folder_contents = (fid, reqId) => {
            setTimeout(() => {
                mockListeners.forEach(l => l({ request_id: reqId, data: { success: true, files: [] } }));
            }, 10);
        };
        ApiService._callBridgeSignal('get_folder_contents', 'queryResultReady', 0)
            .then(res => {
                window.tdrive_bridge.queryResultReady = origSignal;
                window.tdrive_bridge.get_folder_contents = origFunc;
                resolve(res);
            })
            .catch(err => {
                window.tdrive_bridge.queryResultReady = origSignal;
                window.tdrive_bridge.get_folder_contents = origFunc;
                reject(err);
            });
    })
    """
    res = js_page.eval_promise(script, timeout_ms=5000)
    assert res["success"] is True, f"Failed: {res}"
    assert isinstance(res["value"], dict)
    assert res["value"]["success"] is True


def test_api_service_call_bridge_signal_missing_func_or_signal(js_page):
    script = "ApiService._callBridgeSignal('invalid_func', 'queryResultReady', 0)"
    res = js_page.eval_promise(script)
    assert res["success"] is False
    assert "not available" in res["error"]


def test_api_service_search_db_items_batch_and_done(js_page):
    script = """
    new Promise((resolve, reject) => {
        const origSignal = window.tdrive_bridge.queryResultReady;
        let mockListeners = [];
        window.tdrive_bridge.queryResultReady = {
            connect: fn => mockListeners.push(fn),
            disconnect: fn => mockListeners = mockListeners.filter(l => l !== fn)
        };
        const origFunc = window.tdrive_bridge.search_db_items;
        window.tdrive_bridge.search_db_items = (baseFid, term, reqId) => {
            setTimeout(() => {
                mockListeners.forEach(l => l({ request_id: reqId, type: 'batch', data: { files: [{ id: 1, name: 'f.txt' }] } }));
                mockListeners.forEach(l => l({ request_id: reqId, type: 'done', data: null }));
            }, 10);
        };
        let batches = [];
        ApiService.searchDbItems(0, "test", (b) => batches.push(b))
            .then(res => {
                window.tdrive_bridge.queryResultReady = origSignal;
                window.tdrive_bridge.search_db_items = origFunc;
                resolve({ res: res, batches: batches });
            })
            .catch(err => {
                window.tdrive_bridge.queryResultReady = origSignal;
                window.tdrive_bridge.search_db_items = origFunc;
                reject(err);
            });
    })
    """
    res = js_page.eval_promise(script, timeout_ms=5000)
    assert res["success"] is True, f"Failed: {res}"
    assert res["value"]["res"]["success"] is True
    assert len(res["value"]["batches"]) == 1


def test_api_service_convenience_methods(js_page):
    methods = [
        ("getUserInfo", []),
        ("getUserAvatar", []),
        ("getFolderTreeData", []),
        ("getTrashItems", []),
        ("getIncompleteTransfers", []),
        ("getAllFileStatuses", []),
        ("getInitialStats", []),
    ]
    for method_name, args in methods:
        args_str = ", ".join(repr(a) for a in args)
        script = f"ApiService.{method_name}({args_str})"
        res = js_page.eval_promise(script)
        assert res["success"] is True, f"ApiService.{method_name} failed: {res}"


# --- Tests for AppState ---


def test_app_state_initial_values(js_page):
    current_fid = js_page.eval("AppState.currentFolderId")
    assert current_fid is None or isinstance(current_fid, (int, float, type(None)))
    assert js_page.eval("AppState.currentPage") in ("files", "transfer", "trash")
    assert js_page.eval("AppState.viewMode") in ("list", "grid")
    assert js_page.eval("Array.isArray(AppState.folderTreeData)") is True
    assert js_page.eval("Array.isArray(AppState.selectedItems)") is True
    assert js_page.eval("AppState.currentSort.key") == "name"
    assert js_page.eval("AppState.currentSort.order") == "asc"


def test_app_state_mutation(js_page):
    js_page.eval("AppState.viewMode = 'grid';")
    assert js_page.eval("AppState.viewMode") == "grid"
    js_page.eval("AppState.viewMode = 'list';")
    assert js_page.eval("AppState.viewMode") == "list"


# --- Tests for UIManager ---


def test_ui_manager_escape_html(js_page):
    assert (
        js_page.eval("UIManager.escapeHtml('<script>alert(\"xss\")&</script>')")
        == "&lt;script&gt;alert(&quot;xss&quot;)&amp;&lt;/script&gt;"
    )
    assert js_page.eval("UIManager.escapeHtml(\"Hello 'World'\")") == "Hello &#39;World&#39;"
    assert js_page.eval("UIManager.escapeHtml('')") == ""
    assert js_page.eval("UIManager.escapeHtml(null)") == ""


def test_ui_manager_get_file_type_icon(js_page):
    icon_map = {
        "file.txt": "fa-solid fa-file-lines",
        "file.md": "fa-solid fa-file-lines",
        "doc.pdf": "fa-solid fa-file-pdf",
        "doc.docx": "fa-solid fa-file-word",
        "sheet.xlsx": "fa-solid fa-file-excel",
        "slides.pptx": "fa-solid fa-file-powerpoint",
        "archive.zip": "fa-solid fa-file-zipper",
        "image.png": "fa-solid fa-file-image",
        "audio.mp3": "fa-solid fa-file-audio",
        "video.mp4": "fa-solid fa-file-video",
        "code.py": "fa-solid fa-file-code",
        "unknown_file": "fa-solid fa-file",
        "file.xyz": "fa-solid fa-file",
    }
    for filename, expected_icon in icon_map.items():
        res = js_page.eval(f"UIManager.getFileTypeIcon('{filename}')")
        assert res == expected_icon, f"Mismatch for {filename}: got {res}, expected {expected_icon}"


def test_ui_manager_format_bytes(js_page):
    assert js_page.eval("UIManager.formatBytes(0)") == "0 B"
    assert js_page.eval("UIManager.formatBytes(-100)") == "0 B"
    assert js_page.eval("UIManager.formatBytes(500)") == "500 B"
    assert js_page.eval("UIManager.formatBytes(1024)") == "1 KB"
    assert js_page.eval("UIManager.formatBytes(1536)") == "1.5 KB"
    assert js_page.eval("UIManager.formatBytes(1048576)") == "1 MB"
    assert js_page.eval("UIManager.formatBytes(1073741824)") == "1 GB"
    assert js_page.eval("UIManager.formatBytes(1099511627776)") == "1 TB"


def test_ui_manager_get_file_type_description(js_page):
    desc = js_page.eval("UIManager.getFileTypeDescription('folder', true)")
    assert desc != ""
    assert js_page.eval("UIManager.getFileTypeDescription('doc.txt', false)") != ""


def test_ui_manager_toggle_modal(js_page):
    js_page.eval("UIManager.toggleModal('connection-lost-overlay', true);")
    assert js_page.eval("document.getElementById('connection-lost-overlay').classList.contains('hidden')") is False
    js_page.eval("UIManager.toggleModal('connection-lost-overlay', false);")
    assert js_page.eval("document.getElementById('connection-lost-overlay').classList.contains('hidden')") is True


def test_ui_manager_progress_and_lock(js_page):
    js_page.eval("UIManager.startProgress();")
    assert js_page.eval("document.getElementById('global-progress-bar').classList.contains('visible')") is True
    js_page.eval("UIManager.stopProgress();")
    assert js_page.eval("document.getElementById('global-progress-bar').classList.contains('visible')") is False

    js_page.eval("UIManager.setInteractionLock(true);")
    assert js_page.eval("document.getElementById('interaction-lock-overlay').classList.contains('visible')") is True
    js_page.eval("UIManager.setInteractionLock(false);")
    assert js_page.eval("document.getElementById('interaction-lock-overlay').classList.contains('visible')") is False


def test_ui_manager_handle_connection_status(js_page):
    js_page.eval("AppState.currentPage = 'files'; UIManager.handleConnectionStatus('lost');")
    assert js_page.eval("document.getElementById('connection-lost-overlay').classList.contains('hidden')") is False
    assert js_page.eval("document.getElementById('transfer-offline-banner').classList.contains('hidden')") is False
    # Switching to transfer page hides cloud overlay while keeping offline banner visible
    js_page.eval("UIManager.syncConnectionOverlayForPage('transfer');")
    assert js_page.eval("document.getElementById('connection-lost-overlay').classList.contains('hidden')") is True
    assert js_page.eval("document.getElementById('transfer-offline-banner').classList.contains('hidden')") is False
    # Switching to trash (cloud page) shows overlay again
    js_page.eval("UIManager.syncConnectionOverlayForPage('trash');")
    assert js_page.eval("document.getElementById('connection-lost-overlay').classList.contains('hidden')") is False
    # Restored hides both overlay and banner
    js_page.eval("AppState.currentPage = 'files'; UIManager.handleConnectionStatus('connected');")
    assert js_page.eval("document.getElementById('connection-lost-overlay').classList.contains('hidden')") is True
    assert js_page.eval("document.getElementById('transfer-offline-banner').classList.contains('hidden')") is True


def test_transfer_model_maps_offline_pause_message(js_page):
    res = js_page.eval("""
        (() => {
            TransferModel.reset();
            TransferModel.addUpload({ task_id: 'u_off_1', name: 'movie.mp4', size: 100, localPath: 'C:/movie.mp4', parentFolderId: 1 });
            TransferModel.updateTask({ id: 'u_off_1', status: 'paused', error_code: 'CONNECTION_FAILED' });
            const offlineMsg = TransferModel.uploads.get('u_off_1').message;
            TransferModel.updateTask({ id: 'u_off_1', status: 'paused' });
            const manualMsg = TransferModel.uploads.get('u_off_1').message;
            TransferModel.reset();
            return JSON.stringify({ offlineMsg, manualMsg });
        })()
    """)
    data = json.loads(res)
    assert data["offlineMsg"] and "transfer.paused_offline" not in data["offlineMsg"]
    assert data["manualMsg"] == ""


def test_ui_manager_handle_backend_error_prefers_explicit_message(js_page):
    res = js_page.eval("""
        (() => {
            const origShow = UIModals.showAlert;
            let captured = [];
            UIModals.showAlert = (title, msg) => { captured.push({ title, msg }); };
            UIManager.handleBackendError({ error_code: 'TRANSFER_FAILED', message: 'custom failure detail' });
            UIManager.handleBackendError({ error_code: 'TIMEOUT' });
            UIModals.showAlert = origShow;
            return JSON.stringify(captured);
        })()
    """)
    calls = json.loads(res)
    assert len(calls) == 2
    assert calls[0]["msg"] == "custom failure detail"
    assert calls[1]["msg"] and "errors.TIMEOUT" not in calls[1]["msg"]


def test_ui_manager_bot_limit_reached_notifies_once(js_page):
    res = js_page.eval("""
        (() => {
            const origShow = UIModals.showAlert;
            let count = 0;
            UIManager._botLimitNotified = false;
            UIManager.handleConnectionStatus('lost');
            UIModals.showAlert = () => { count += 1; };
            UIManager.handleConnectionStatus('bot_limit_reached');
            UIManager.handleConnectionStatus('bot_limit_reached');
            const lostStillOpen = !document.getElementById('connection-lost-overlay').classList.contains('hidden');
            UIManager.handleConnectionStatus('connected');
            UIModals.showAlert = origShow;
            return JSON.stringify({ count, lostStillOpen });
        })()
    """)
    data = json.loads(res)
    assert data["count"] == 1
    assert data["lostStillOpen"] is True


def test_locale_files_consistency_and_completeness():
    import pathlib
    import re

    zh_text = pathlib.Path("web/locales/zh-TW.json").read_text(encoding="utf-8")
    en_text = pathlib.Path("web/locales/en-US.json").read_text(encoding="utf-8")

    def find_dups(raw):
        dups = []

        def hook(pairs):
            seen = set()
            for k, _ in pairs:
                if k in seen:
                    dups.append(k)
                seen.add(k)
            return dict(pairs)

        parsed = json.loads(raw, object_pairs_hook=hook)
        return parsed, dups

    zh, zh_dups = find_dups(zh_text)
    en, en_dups = find_dups(en_text)
    assert zh_dups == []
    assert en_dups == []

    def flatten(d, prefix=""):
        keys = set()
        for k, v in d.items():
            nk = f"{prefix}.{k}" if prefix else k
            if isinstance(v, dict):
                keys |= flatten(v, nk)
            else:
                keys.add(nk)
        return keys

    zh_keys, en_keys = flatten(zh), flatten(en)
    assert zh_keys == en_keys

    used = set()
    for p in list(pathlib.Path("web").rglob("*.js")) + list(pathlib.Path("web").rglob("*.html")):
        if "vendor" in p.parts:
            continue
        txt = p.read_text(encoding="utf-8", errors="ignore")
        for m in re.finditer(r"window\.t\(\s*['\"]([a-zA-Z0-9_.-]+)['\"]\s*\)", txt):
            used.add(m.group(1))
        for m in re.finditer(r'data-i18n(?:-[a-z]+)?="([a-zA-Z0-9_.-]+)"', txt):
            used.add(m.group(1))

    assert used.issubset(zh_keys)
    assert used.issubset(en_keys)


def test_api_service_prefer_signal_and_busy_retry(js_page):
    script = """
    (async function() {
        const origBridge = window.tdrive_bridge;
        let busyCalls = 0;
        let asyncCalledWith = null;
        let listeners = [];
        window.tdrive_bridge = {
            queryResultReady: {
                connect: fn => listeners.push(fn),
                disconnect: fn => listeners = listeners.filter(l => l !== fn)
            },
            sample_busy_sync: (val, cb) => {
                busyCalls += 1;
                if (busyCalls === 1) {
                    cb({ success: false, error_code: 'BUSY' });
                } else {
                    cb({ success: true, val });
                }
            },
            create_folder_async: (pid, name, reqId) => {
                asyncCalledWith = { pid, name, reqId };
                setTimeout(() => listeners.forEach(l => l({ request_id: reqId, data: { success: true } })), 5);
            },
            sample_pref_async: (pid, name, reqId) => {
                setTimeout(() => listeners.forEach(l => l({ request_id: reqId, data: { success: true, mode: 'async' } })), 5);
            },
            sample_pref_sync: () => { throw new Error('Should prefer async slot'); }
        };
        try {
            const busyRes = await ApiService._callBridge('sample_busy_sync', 'ok');
            const createRes = await ApiService.createFolder(1, 'DirAsync');
            // Verify _callBridgePreferSignalWithOptions prefers async and falls back when absent
            const prefAsyncRes = await ApiService._callBridgePreferSignalWithOptions('sample_pref_async', 'sample_pref_sync', {}, 1, 'A');
            delete window.tdrive_bridge.sample_pref_async;
            let syncFallbackCalled = false;
            window.tdrive_bridge.sample_pref_sync = (pid, name, cb) => { syncFallbackCalled = true; cb({ success: true }); };
            const fallbackRes = await ApiService._callBridgePreferSignalWithOptions('sample_pref_async', 'sample_pref_sync', {}, 1, 'DirSync');
            return { busyCalls, busyRes, asyncCalledWith, createRes, prefAsyncRes, syncFallbackCalled, fallbackRes, remainingListeners: listeners.length };
        } finally {
            window.tdrive_bridge = origBridge;
        }
    })()
    """
    res = js_page.eval_promise(script, timeout_ms=5000)
    assert res["success"] is True, res
    val = res["value"]
    assert val["busyCalls"] == 2
    assert val["busyRes"] == {"success": True, "val": "ok"}
    assert val["createRes"] == {"success": True}
    assert val["prefAsyncRes"] == {"success": True, "mode": "async"}
    assert val["syncFallbackCalled"] is True
    assert val["fallbackRes"] == {"success": True}
    assert val["remainingListeners"] == 0


def test_api_service_search_db_items_timeout_disconnects(js_page):
    script = """
    (async function() {
        const origBridge = window.tdrive_bridge;
        let listeners = [];
        let cancelledIds = [];
        window.tdrive_bridge = {
            queryResultReady: {
                connect: fn => listeners.push(fn),
                disconnect: fn => listeners = listeners.filter(l => l !== fn)
            },
            search_db_items: () => {},
            cancel_request: (reqId) => cancelledIds.push(reqId)
        };
        try {
            const res = await ApiService.searchDbItems(0, 'timeout_case', null, 50);
            return { res, remainingListeners: listeners.length, cancelledCount: cancelledIds.length };
        } finally {
            window.tdrive_bridge = origBridge;
        }
    })()
    """
    res = js_page.eval_promise(script, timeout_ms=5000)
    assert res["success"] is True, res
    assert res["value"]["res"] == {"success": False, "error_code": "TIMEOUT"}
    assert res["value"]["remainingListeners"] == 0
    assert res["value"]["cancelledCount"] == 1


def test_api_service_long_operation_cleans_up_on_throw_and_times_out(js_page):
    script = """
    (async function() {
        const origBridge = window.tdrive_bridge;
        const origTimeout = ApiService._longOpTimeoutMs;
        let finListeners = [];
        let progListeners = [];
        let cancelledIds = [];
        window.tdrive_bridge = {
            component_operation_finished: {
                connect: fn => finListeners.push(fn),
                disconnect: fn => finListeners = finListeners.filter(l => l !== fn)
            },
            component_progress_updated: {
                connect: fn => progListeners.push(fn),
                disconnect: fn => progListeners = progListeners.filter(l => l !== fn)
            },
            download_component_async: () => { throw new Error('sync bridge boom'); },
            cancel_request: (reqId) => cancelledIds.push(reqId)
        };
        try {
            let throwCaught = false;
            try {
                await ApiService.downloadComponent('vlc');
            } catch (e) {
                throwCaught = e.message === 'sync bridge boom';
            }
            const cleanupsAfterThrow = ApiService._pendingOperationCleanups.size;
            const listenersAfterThrow = finListeners.length + progListeners.length;

            ApiService._longOpTimeoutMs = 40;
            window.tdrive_bridge.download_component_async = () => {};
            const timeoutRes = await ApiService.downloadComponent('vlc');
            return {
                throwCaught,
                cleanupsAfterThrow,
                listenersAfterThrow,
                timeoutRes,
                listenersAfterTimeout: finListeners.length + progListeners.length,
                cancelledCount: cancelledIds.length
            };
        } finally {
            ApiService._longOpTimeoutMs = origTimeout;
            window.tdrive_bridge = origBridge;
        }
    })()
    """
    res = js_page.eval_promise(script, timeout_ms=5000)
    assert res["success"] is True, res
    val = res["value"]
    assert val["throwCaught"] is True
    assert val["cleanupsAfterThrow"] == 0
    assert val["listenersAfterThrow"] == 0
    assert val["timeoutRes"] == {"success": False, "error_code": "TIMEOUT"}
    assert val["listenersAfterTimeout"] == 0
    assert val["cancelledCount"] == 1


def test_api_service_non_idempotent_mutations_do_not_cancel_on_timeout(js_page):
    script = """
    (async function() {
        const origBridge = window.tdrive_bridge;
        let listeners = [];
        let cancelledIds = [];
        window.tdrive_bridge = {
            queryResultReady: {
                connect: fn => listeners.push(fn),
                disconnect: fn => listeners = listeners.filter(l => l !== fn)
            },
            move_items_async: () => {},
            cancel_request: (reqId) => cancelledIds.push(reqId)
        };
        try {
            const res = await ApiService._callBridgeSignalWithOptions(
                'move_items_async', 'queryResultReady', { timeoutMs: 30, cancelOnTimeout: false }, [], 1
            );
            return { res, cancelledCount: cancelledIds.length, remainingListeners: listeners.length };
        } finally {
            window.tdrive_bridge = origBridge;
        }
    })()
    """
    res = js_page.eval_promise(script, timeout_ms=5000)
    assert res["success"] is True, res
    assert res["value"]["res"] == {"success": False, "error_code": "TIMEOUT"}
    assert res["value"]["cancelledCount"] == 0
    assert res["value"]["remainingListeners"] == 0
