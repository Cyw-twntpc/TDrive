"""
Unit tests for web/js/modules/*, login.js, main.js, i18n.js, and qwebchannel.js.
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

    def eval_promise(self, script: str, timeout_ms: int = 5000):
        self.eval_raw("window.__eval_done = false; window.__eval_result = null;")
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

    def eval_raw(self, script: str):
        loop = QEventLoop()
        self.page.runJavaScript(script, lambda res: loop.quit())
        loop.exec()

    def eval(self, script: str, timeout_ms: int = 5000):
        res = self.eval_promise(script if "return" in script else f"return {script}", timeout_ms)
        if isinstance(res, dict) and "success" in res:
            if res["success"]:
                return res["value"]
            raise RuntimeError(f"JS eval error: {res.get('error')}")
        return res


@pytest.fixture(scope="module")
def js_env(qapp):
    """
    Module-scoped fixture providing js_main (index.html) and js_login (login.html).
    """
    loop = asyncio.new_event_loop()
    t = threading.Thread(target=loop.run_forever, daemon=True)
    t.start()

    # Track all event loops created during TDriveService construction.
    # SharedState.__init__ calls asyncio.new_event_loop() which creates a
    # ProactorEventLoop that is immediately overwritten by the passed `loop`.
    # On Windows, this orphaned loop's GC triggers a fatal IOCP collision.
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

    # Close orphaned loops created by SharedState.__init__ (all except our daemon loop)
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

    env_main = JSEnv(page_main)

    channel_login = QWebChannel()
    channel_login.registerObject("tdrive_bridge", bridge)
    page_login = QWebEnginePage()
    page_login.setWebChannel(channel_login)

    html_login_path = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "web", "login.html")).replace(
        "\\", "/"
    )
    loop_load_login = QEventLoop()
    page_login.loadFinished.connect(lambda ok: loop_load_login.quit())
    page_login.setUrl(QUrl.fromLocalFile(html_login_path))

    timer_login = QTimer()
    timer_login.setSingleShot(True)
    timer_login.timeout.connect(loop_load_login.quit)
    timer_login.start(5000)
    loop_load_login.exec()

    env_login = JSEnv(page_login)

    # Wait for bridges
    loop_wait = QEventLoop()

    def check():
        QCoreApplication.processEvents()
        if env_main.eval("Boolean(window.tdrive_bridge)") and env_login.eval("Boolean(window.tdrive_bridge)"):
            loop_wait.quit()
        else:
            QTimer.singleShot(100, check)

    check()
    timer_w = QTimer()
    timer_w.setSingleShot(True)
    timer_w.timeout.connect(loop_wait.quit)
    timer_w.start(5000)
    loop_wait.exec()

    yield {"main": env_main, "login": env_login}

    try:
        page_main.setWebChannel(None)
        page_login.setWebChannel(None)
        channel_main.deregisterObject(bridge)
        channel_login.deregisterObject(bridge)
        page_main.deleteLater()
        page_login.deleteLater()
        channel_main.deleteLater()
        channel_login.deleteLater()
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
    del env_main, page_main, channel_main, env_login, page_login, channel_login, bridge
    QCoreApplication.processEvents()
    gc.collect()


# --- 1. i18n tests ---


def test_i18n_translation(js_env):
    main = js_env["main"]
    assert main.eval("typeof window.i18n") == "object"
    assert main.eval("typeof window.t") == "function"

    assert main.eval("window.t('non_existent.key.xyz')") == "non_existent.key.xyz"
    assert main.eval("window.t('')") == ""

    title = main.eval("window.t('main.window_title')")
    assert isinstance(title, str)

    script = """
    document.body.insertAdjacentHTML('beforeend', '<span id="test-i18n-el" data-i18n="main.nav_files"></span>');
    window.i18n.translateDOM();
    return document.getElementById('test-i18n-el').textContent;
    """
    res = main.eval(script)
    assert res != ""


# --- 2. qwebchannel tests ---


def test_qwebchannel_structure(js_env):
    main = js_env["main"]
    assert main.eval("typeof QWebChannel") == "function"
    assert main.eval("typeof QWebChannelMessageTypes") == "object"
    assert main.eval("QWebChannelMessageTypes.signal") == 1
    assert main.eval("QWebChannelMessageTypes.response") == 10


# --- 3. login.js tests ---


def test_login_screens_and_navigation(js_env):
    login = js_env["login"]
    assert login.eval("typeof showScreen") == "function"
    assert login.eval("typeof selectMethod") == "function"

    login.eval("showScreen('methodScreen');")
    assert login.eval("document.getElementById('methodScreen').classList.contains('active')") is True
    assert login.eval("document.getElementById('apiScreen').classList.contains('active')") is False

    login.eval("selectMethod('phone');")
    assert (
        login.eval("document.querySelector('.method-btn[data-method=\"phone\"]').classList.contains('active')") is True
    )

    login.eval("window.prefill_api_credentials('12345', 'hash123');")
    assert login.eval("document.getElementById('apiId').value") == "12345"
    assert login.eval("document.getElementById('apiHash').value") == "hash123"


def test_login_validation_errors(js_env):
    login = js_env["login"]
    login.eval("showScreen('apiScreen');")
    login.eval("document.getElementById('apiId').value = '';")
    login.eval("document.getElementById('apiHash').value = '';")
    login.eval("submitApiCredentials();")

    assert login.eval("document.getElementById('apiIdError').classList.contains('show')") is True
    assert login.eval("document.getElementById('apiHashError').classList.contains('show')") is True


def test_login_country_picker_prefix_stripping_and_ip_match(js_env):
    login = js_env["login"]
    script = """
    showScreen('phoneScreen');
    userSelectedCountryManually = false;
    setSelectedCountry('TW', false);

    // 1. Country dropdown opens, filters with relevance ranking, and updates selection
    openCountryDropdown();
    if (!document.getElementById('countryDropdownMenu').classList.contains('open')) {
        throw new Error('Dropdown failed to open');
    }
    const searchInput = document.getElementById('countrySearchInput');
    renderCountryOptions('c');
    const cIsos = Array.from(document.querySelectorAll('#countryOptionsList .country-option')).map(el => el.dataset.iso);
    if (cIsos[0] !== 'CA' || cIsos[1] !== 'CN') {
        throw new Error('Expected CA, CN first for query "c", got ' + JSON.stringify(cIsos.slice(0, 5)));
    }
    if (cIsos.includes('MO')) {
        throw new Error('Single-letter query "c" should not match MO (Macau)');
    }

    renderCountryOptions('1');
    const oneIsos = Array.from(document.querySelectorAll('#countryOptionsList .country-option')).map(el => el.dataset.iso);
    if (oneIsos[0] !== 'US' || oneIsos[1] !== 'CA') {
        throw new Error('Expected US, CA first for query "1", got ' + JSON.stringify(oneIsos.slice(0, 5)));
    }
    if (oneIsos.includes('JP')) {
        throw new Error('Single-digit query "1" should not match JP (+81)');
    }

    renderCountryOptions('灣');
    const cjkIsos = Array.from(document.querySelectorAll('#countryOptionsList .country-option')).map(el => el.dataset.iso);
    if (!cjkIsos.includes('TW')) {
        throw new Error('Expected CJK query "灣" to match TW');
    }

    renderCountryOptions('macau');
    const macauIsos = Array.from(document.querySelectorAll('#countryOptionsList .country-option')).map(el => el.dataset.iso);
    if (macauIsos[0] !== 'MO') {
        throw new Error('Expected "macau" query to rank MO first, got ' + JSON.stringify(macauIsos));
    }

    searchInput.value = 'Japan';
    renderCountryOptions('Japan');
    const jpOption = document.querySelector('#countryOptionsList .country-option[data-iso="JP"]');
    if (!jpOption) throw new Error('Japan option missing after search filter');
    jpOption.click();
    if (document.getElementById('selectedCountryIso').textContent !== 'JP') throw new Error('ISO badge not updated to JP');
    if (document.getElementById('selectedCountryDial').textContent !== '+81') throw new Error('Dial text not updated to +81');
    if (document.getElementById('countryCode').value !== '+81') throw new Error('Hidden countryCode not updated to +81');

    // 2. Typing keeps the displayed input untouched (including leading 0 and formatting)
    setSelectedCountry('TW', false);
    const phoneInput = document.getElementById('phoneNumber');
    phoneInput.value = '0912-345-678';
    phoneInput.dispatchEvent(new Event('input', { bubbles: true }));
    if (phoneInput.value !== '0912-345-678') {
        throw new Error('Expected displayed input to stay 0912-345-678, got ' + phoneInput.value);
    }

    // 3. sanitizePhoneInput strips leading zeros, formatting, and international prefixes
    const s1 = sanitizePhoneInput('0912-345-678', 'TW');
    if (s1.nationalNumber !== '912345678' || s1.matchedCountry !== null) {
        throw new Error('Failed local sanitize: ' + JSON.stringify(s1));
    }
    const s2 = sanitizePhoneInput('000912345678', 'TW');
    if (s2.nationalNumber !== '912345678') {
        throw new Error('Failed multi-zero strip: ' + JSON.stringify(s2));
    }
    const s3 = sanitizePhoneInput('+81 090-1234-5678', 'TW');
    if (!s3.matchedCountry || s3.matchedCountry.iso !== 'JP' || s3.nationalNumber !== '9012345678') {
        throw new Error('Failed +81 international parse: ' + JSON.stringify(s3));
    }
    const s4 = sanitizePhoneInput('008860912345678', 'US');
    if (!s4.matchedCountry || s4.matchedCountry.iso !== 'TW' || s4.nationalNumber !== '912345678') {
        throw new Error('Failed 00886 international parse: ' + JSON.stringify(s4));
    }

    // 4. Shared dial code (+1) preserves already selected CA country
    const s5 = sanitizePhoneInput('+1 415-555-0199', 'CA');
    if (!s5.matchedCountry || s5.matchedCountry.iso !== 'CA' || s5.nationalNumber !== '4155550199') {
        throw new Error('Shared dial code did not preserve CA: ' + JSON.stringify(s5));
    }

    // 5. IP detection applies only before manual selection
    userSelectedCountryManually = false;
    setSelectedCountry('US', false);
    pendingIpCountryRequestId = 'ip_req_1';
    onQueryResultReady({ request_id: 'ip_req_1', data: { success: true, country_code: 'KR' } });
    if (document.getElementById('selectedCountryIso').textContent !== 'KR') {
        throw new Error('IP detection did not update country to KR');
    }

    setSelectedCountry('SG', true);
    pendingIpCountryRequestId = 'ip_req_2';
    onQueryResultReady({ request_id: 'ip_req_2', data: { success: true, country_code: 'US' } });
    if (document.getElementById('selectedCountryIso').textContent !== 'SG') {
        throw new Error('IP detection overwrote manual selection SG');
    }

    // 6. submitPhoneNumber applies normalization before sending while keeping display untouched
    setSelectedCountry('TW', false);
    phoneInput.value = '0912-345-678';
    const origSendCode = window.tdrive_bridge.send_code_request_async;
    let capturedPhone = null;
    window.tdrive_bridge.send_code_request_async = function(fullPhone, reqId) {
        capturedPhone = fullPhone;
        onQueryResultReady({ request_id: reqId, data: { success: true } });
    };
    try {
        submitPhoneNumber();
        if (capturedPhone !== '+886912345678') {
            throw new Error('Expected E.164 +886912345678, got ' + capturedPhone);
        }
        if (phoneInput.value !== '0912-345-678') {
            throw new Error('submitPhoneNumber mutated displayed input: ' + phoneInput.value);
        }

        // International input sends matched country E.164 without mutating displayed country or input
        phoneInput.value = '+81 090-1234-5678';
        submitPhoneNumber();
        if (capturedPhone !== '+819012345678') {
            throw new Error('Expected E.164 +819012345678, got ' + capturedPhone);
        }
        if (phoneInput.value !== '+81 090-1234-5678' || document.getElementById('selectedCountryIso').textContent !== 'TW') {
            throw new Error('submitPhoneNumber mutated displayed country or input');
        }
    } finally {
        window.tdrive_bridge.send_code_request_async = origSendCode;
    }
    return true;
    """
    assert login.eval(script) is True


def test_login_qr_back_and_reenter_waits_for_reset_and_ignores_stale_events(js_env):
    login = js_env["login"]
    script = """
    const origReset = window.tdrive_bridge.reset_client_for_new_login_method_async;
    const origStartQr = window.tdrive_bridge.start_qr_login_async;
    let resetCalls = 0;
    let startQrCalls = 0;
    let resolveReset = null;
    let resolveStartQr = null;

    window.tdrive_bridge.reset_client_for_new_login_method_async = function(reqId) {
        resetCalls += 1;
        resolveReset = (data) => onQueryResultReady({ request_id: reqId, data });
    };
    window.tdrive_bridge.start_qr_login_async = function(reqId) {
        startQrCalls += 1;
        resolveStartQr = (data) => onQueryResultReady({ request_id: reqId, data });
    };

    try {
        // 1. Enter QR screen initially
        selectMethod('qr');
        document.getElementById('proceedBtn').click();
        if (!document.getElementById('qrScreen').classList.contains('active')) {
            throw new Error('Expected qrScreen to be active after proceed');
        }
        if (startQrCalls !== 1 || typeof resolveStartQr !== 'function') {
            throw new Error('Expected initial start_qr_login call');
        }
        resolveStartQr({ success: true, qr_url: 'data:image/png;base64,FIRST' });
        if (!document.querySelector('#qrCodeContainer img')) {
            throw new Error('Expected initial QR image to render');
        }

        // 2. Click back to methodScreen while reset stays pending
        document.querySelector('#qrScreen [data-target="methodScreen"]').click();
        if (!document.getElementById('methodScreen').classList.contains('active')) {
            throw new Error('Expected methodScreen to be active after clicking back');
        }
        if (resetCalls !== 1 || typeof resolveReset !== 'function') {
            throw new Error('Expected reset_client_for_new_login_method to be called');
        }

        // Stale failure event arriving off-screen must not redirect to errorScreen
        on_login_event({ status: 'failed', error_code: 'INTERNAL_ERROR' });
        if (document.getElementById('errorScreen').classList.contains('active')) {
            throw new Error('Stale login_event hijacked methodScreen to errorScreen');
        }

        // 3. Re-enter QR screen immediately before reset completes
        document.getElementById('proceedBtn').click();
        if (!document.getElementById('qrScreen').classList.contains('active')) {
            throw new Error('Expected qrScreen to become active on re-enter');
        }
        if (startQrCalls !== 1) {
            throw new Error('start_qr_login should wait for pending reset, got calls=' + startQrCalls);
        }

        // Resolve reset and flush microtasks
        resolveReset({ success: true });
        await Promise.resolve();
        await Promise.resolve();

        if (startQrCalls !== 2) {
            throw new Error('Expected start_qr_login after reset resolved, got calls=' + startQrCalls);
        }
        resolveStartQr({ success: true, qr_url: 'data:image/png;base64,SECOND' });
        const img = document.querySelector('#qrCodeContainer img');
        if (!img || !img.src.includes('SECOND')) {
            throw new Error('Expected second QR image to render after reset');
        }

        // 4. Start a third QR request, navigate away while in-flight, and resolve stale failure
        document.getElementById('centerRefreshQrBtn').click();
        if (startQrCalls !== 3) {
            throw new Error('Expected refresh to trigger 3rd start_qr_login call');
        }
        const staleCallback = resolveStartQr;
        showScreen('methodScreen');
        staleCallback({ success: false, error_code: 'CLIENT_NOT_CONNECTED' });
        if (document.getElementById('errorScreen').classList.contains('active')) {
            throw new Error('Stale start_qr_login callback opened errorScreen after leaving qrScreen');
        }
        return true;
    } finally {
        window.tdrive_bridge.reset_client_for_new_login_method_async = origReset;
        window.tdrive_bridge.start_qr_login_async = origStartQr;
        pendingClientResetPromise = null;
        showScreen('apiScreen');
    }
    """
    res = login.eval_promise(script)
    assert res.get("success") is True, res.get("error")
    assert res.get("value") is True


# --- 4. main.js & Page Routing tests ---


def test_main_page_routing(js_env):
    main = js_env["main"]
    assert main.eval("typeof switchPage") == "function"
    assert main.eval("typeof navigateTo") == "function"

    main.eval("switchPage('transfer');")
    assert main.eval("AppState.currentPage") == "transfer"
    assert main.eval("document.getElementById('page-transfer').classList.contains('hidden')") is False
    assert main.eval("document.getElementById('page-files').classList.contains('hidden')") is True

    main.eval("switchPage('files');")
    assert main.eval("AppState.currentPage") == "files"
    assert main.eval("document.getElementById('page-files').classList.contains('hidden')") is False


# --- 5. File System Module tests ---


def test_file_list_handler_sorting(js_env):
    main = js_env["main"]
    script = """
    AppState.selectedItems = [];
    AppState.currentSort = { key: 'name', order: 'asc' };
    AppState.currentFolderContents = {
        folders: [{ id: 2, name: 'a_dir', type: 'folder' }],
        files: [
            { id: 1, name: 'b.txt', type: 'file', raw_size: 200, modif_date: '2026-01-01' },
            { id: 3, name: 'a.txt', type: 'file', raw_size: 100, modif_date: '2026-01-02' }
        ]
    };
    FileListHandler.sortAndRender(AppState);
    return true;
    """
    assert main.eval(script) is True


def test_file_list_handler_thumbnail_onerror_restores_icon(js_env):
    main = js_env["main"]
    script = """
    const listItem = document.createElement('div');
    listItem.innerHTML = '<div class="icon-tile tile-video"><i class="fas fa-film list-thumb-icon"></i><img class="list-thumb-img hidden" /></div>';
    const gridItem = document.createElement('div');
    gridItem.innerHTML = '<div class="grid-thumb-container"><div class="icon-tile tile-video"><i class="fas fa-film grid-thumb-icon"></i></div><img class="grid-thumb-img hidden" /></div>';

    FileListHandler._applyThumbnailToElement(listItem, 'http://127.0.0.1:9999/thumb/1?token=t');
    FileListHandler._applyThumbnailToElement(gridItem, 'http://127.0.0.1:9999/thumb/1?token=t');

    const listImg = listItem.querySelector('.list-thumb-img');
    const listIcon = listItem.querySelector('.list-thumb-icon');
    const gridImg = gridItem.querySelector('.grid-thumb-img');
    const gridIcon = gridItem.querySelector('.grid-thumb-icon');

    if (listImg.classList.contains('hidden') || !listIcon.classList.contains('hidden')) {
        throw new Error('Expected list thumbnail img visible and icon hidden before error');
    }
    if (gridImg.classList.contains('hidden') || !gridIcon.classList.contains('hidden')) {
        throw new Error('Expected grid thumbnail img visible and icon hidden before error');
    }

    listImg.onerror();
    gridImg.onerror();

    if (!listImg.classList.contains('hidden') || listIcon.classList.contains('hidden') || listImg.hasAttribute('src')) {
        throw new Error('Expected list onerror to hide img, clear src, and restore icon');
    }
    if (!gridImg.classList.contains('hidden') || gridIcon.classList.contains('hidden') || gridImg.hasAttribute('src')) {
        throw new Error('Expected grid onerror to hide img, clear src, and restore icon');
    }
    return true;
    """
    assert main.eval(script) is True


def test_file_tree_model(js_env):
    main = js_env["main"]
    assert main.eval("typeof FileTreeHandler") == "object"
    assert main.eval("typeof FileTreeHandler._isFolderExpanded") == "function"
    assert main.eval("FileTreeHandler._isFolderExpanded(9999)") is False


def test_action_model_validation(js_env):
    main = js_env["main"]
    assert main.eval("typeof ActionController") == "object"
    assert main.eval("typeof ActionController.isValidMove") == "function"
    assert main.eval("ActionController.isValidMove([], 1)") is False
    assert main.eval("ActionController.isValidMove([{ id: 1, type: 'folder' }], 1)") is False


# --- 6. Gallery Module tests ---


def test_gallery_handler(js_env):
    main = js_env["main"]
    assert main.eval("typeof GalleryHandler") == "object"
    assert main.eval("typeof GalleryHandler.openGallery") == "function"
    assert main.eval("typeof GalleryHandler.close") == "function"


# --- 7. Preview Module tests ---


def test_preview_handlers(js_env):
    main = js_env["main"]
    assert main.eval("typeof TextHandler") == "object"
    assert main.eval("typeof TextHandler.openPreview") == "function"
    assert main.eval("typeof TextHandler.closePreview") == "function"

    assert main.eval("typeof DocumentHandler") == "object"
    assert main.eval("typeof DocumentHandler.openDocument") == "function"
    assert main.eval("typeof DocumentHandler.closeDocument") == "function"


# --- 8. Settings Module tests ---


def test_settings_handler(js_env):
    main = js_env["main"]
    assert main.eval("typeof SettingsHandler") == "object"
    assert main.eval("typeof SettingsHandler.setupEventListeners") == "function"
    assert main.eval("typeof SettingsHandler.loadAndApply") == "function"

    res = main.eval("""
    return (async function() {
        await SettingsHandler.loadAndApply();
        const swOn = document.getElementById('minimize-to-tray-toggle');
        const labelOn = swOn.closest('.switch');
        const swOff = document.getElementById('auto-pause-audio-toggle');
        const labelOff = swOff.closest('.switch');

        const origOn = Boolean(swOn.checked);
        const origOff = Boolean(swOff.checked);
        const initHasOn = labelOn.classList.contains('is-checked');
        const initHasOff = labelOff.classList.contains('is-checked');

        // Toggle ON -> OFF
        swOn.checked = false;
        swOn.dispatchEvent(new Event('change', { bubbles: true }));
        const afterOnToOff = labelOn.classList.contains('is-checked');

        // Toggle OFF -> ON
        swOff.checked = true;
        swOff.dispatchEvent(new Event('change', { bubbles: true }));
        const afterOffToOn = labelOff.classList.contains('is-checked');

        // Toggle back
        swOn.checked = origOn;
        swOn.dispatchEvent(new Event('change', { bubbles: true }));
        const restoredOn = labelOn.classList.contains('is-checked');

        swOff.checked = origOff;
        swOff.dispatchEvent(new Event('change', { bubbles: true }));
        const restoredOff = labelOff.classList.contains('is-checked');

        // Workspace select sync (viewModeScope preserves saved folderViewModes across switches)
        const origScope = AppState.viewModeScope;
        const origFolders = AppState.folderViewModes;
        AppState.viewModeScope = 'global';
        AppState.folderViewModes = { default: { '1': 'grid' } };
        SettingsHandler._syncWorkspaceSelects();
        const syncedView = document.getElementById('view-mode-scope-select').value;
        const preservedFolderModes = JSON.stringify(AppState.folderViewModes);
        AppState.viewModeScope = origScope;
        AppState.folderViewModes = origFolders;
        SettingsHandler._syncWorkspaceSelects();

        // Custom .tdrive-select enhancement and interactive menu flow
        const popover = document.getElementById('settings-popover');
        popover.classList.remove('hidden');
        SettingsHandler.switchTab('general');
        const sortKeySel = document.getElementById('default-sort-key-select');
        const wrapper = sortKeySel.closest('.tdrive-select');
        const trigger = wrapper ? wrapper.querySelector('.tdrive-select-trigger') : null;
        const labelEl = wrapper ? wrapper.querySelector('.tdrive-select-label') : null;
        const origSortKey = sortKeySel.value;
        const initLabelText = labelEl ? labelEl.textContent : '';
        const expectedInitText = (sortKeySel.options[sortKeySel.selectedIndex]?.textContent || '').trim();

        let changeFired = 0;
        const onSortChange = () => { changeFired += 1; };
        sortKeySel.addEventListener('change', onSortChange);

        trigger.click();
        const menu = document.getElementById('tdrive-select-menu');
        const menuOpenVisible = Boolean(menu && !menu.classList.contains('hidden') && wrapper.classList.contains('is-open'));
        const sizeOption = menu ? menu.querySelector('.tdrive-select-option[data-value="size"]') : null;
        if (sizeOption) sizeOption.click();

        const afterVal = sortKeySel.value;
        const afterLabel = labelEl ? labelEl.textContent : '';
        const menuClosedAfterSelect = Boolean(menu && menu.classList.contains('hidden') && !wrapper.classList.contains('is-open'));
        const popoverStillOpen = !popover.classList.contains('hidden');

        // Restore original sort key and hide popover cleanly
        sortKeySel.value = origSortKey;
        sortKeySel.dispatchEvent(new Event('change', { bubbles: true }));
        sortKeySel.removeEventListener('change', onSortChange);

        // Speed limit toggle, dependent MB/s inputs, clamping, and prevent-sleep toggle
        const speedToggle = document.getElementById('speed-limit-enabled-toggle');
        const ulInput = document.getElementById('upload-speed-limit-input');
        const dlInput = document.getElementById('download-speed-limit-input');
        const sleepToggle = document.getElementById('prevent-sleep-transfer-toggle');
        const initSpeedDisabled = Boolean(ulInput.disabled && dlInput.disabled);

        speedToggle.checked = true;
        speedToggle.dispatchEvent(new Event('change', { bubbles: true }));
        const afterSpeedEnabled = Boolean(!ulInput.disabled && !dlInput.disabled);

        ulInput.value = '2048.789';
        ulInput.dispatchEvent(new Event('change', { bubbles: true }));
        dlInput.value = '-3';
        dlInput.dispatchEvent(new Event('change', { bubbles: true }));
        const clampedUl = ulInput.value;
        const clampedDl = dlInput.value;

        sleepToggle.checked = false;
        sleepToggle.dispatchEvent(new Event('change', { bubbles: true }));
        const sleepDisabled = !sleepToggle.checked;

        // Restore defaults cleanly
        ulInput.value = '0';
        ulInput.dispatchEvent(new Event('change', { bubbles: true }));
        dlInput.value = '0';
        dlInput.dispatchEvent(new Event('change', { bubbles: true }));
        speedToggle.checked = false;
        speedToggle.dispatchEvent(new Event('change', { bubbles: true }));
        sleepToggle.checked = true;
        sleepToggle.dispatchEvent(new Event('change', { bubbles: true }));

        popover.classList.add('hidden');

        return {
            origOn, origOff,
            initHasOn, initHasOff,
            afterOnToOff, afterOffToOn,
            restoredOn, restoredOff,
            syncedView,
            preservedFolderModes,
            hasWrapper: Boolean(wrapper && trigger && labelEl),
            initLabelMatches: initLabelText === expectedInitText,
            menuOpenVisible,
            changeFired,
            afterVal,
            afterLabelMatchesSize: afterLabel === (sortKeySel.querySelector('option[value="size"]')?.textContent || '').trim(),
            menuClosedAfterSelect,
            popoverStillOpen,
            initSpeedDisabled,
            afterSpeedEnabled,
            clampedUl,
            clampedDl,
            sleepDisabled,
        };
    })()
    """)
    assert res["initHasOn"] is res["origOn"]
    assert res["initHasOff"] is res["origOff"]
    assert res["afterOnToOff"] is False
    assert res["afterOffToOn"] is True
    assert res["restoredOn"] is res["origOn"]
    assert res["restoredOff"] is res["origOff"]
    assert res["syncedView"] == "global"
    assert res["preservedFolderModes"] == '{"default":{"1":"grid"}}'
    assert res["hasWrapper"] is True
    assert res["initLabelMatches"] is True
    assert res["menuOpenVisible"] is True
    assert res["changeFired"] >= 1
    assert res["afterVal"] == "size"
    assert res["afterLabelMatchesSize"] is True
    assert res["menuClosedAfterSelect"] is True
    assert res["popoverStillOpen"] is True
    assert res["initSpeedDisabled"] is True
    assert res["afterSpeedEnabled"] is True
    assert res["clampedUl"] == "1024"
    assert res["clampedDl"] == "0"
    assert res["sleepDisabled"] is True


# --- 9. Transfer Module tests ---


def test_transfer_model_and_manager(js_env):
    main = js_env["main"]
    assert main.eval("typeof TransferModel") == "object"
    assert main.eval("typeof TransferModel.addDownload") == "function"
    assert main.eval("typeof TransferModel.addUpload") == "function"
    assert main.eval("typeof TransferModel.updateTask") == "function"
    assert main.eval("typeof TransferModel.findTask") == "function"


# --- 10. Trash Module tests ---


def test_trash_handler_and_model(js_env):
    main = js_env["main"]
    assert main.eval("typeof TrashHandler") == "object"
    assert main.eval("typeof TrashHandler.init") == "function"
    assert main.eval("typeof TrashHandler.loadTrashItems") == "function"
    assert main.eval("typeof TrashHandler.restoreItem") == "function"
    assert main.eval("typeof TrashHandler.deleteItemPermanently") == "function"


def test_system_manager_release_notes_markdown(js_env):
    main = js_env["main"]
    res = main.eval("""
    return (() => {
        const md = [
            '## Highlights',
            '',
            'TDrive **v2.1.0** with *smooth* UX, `snake_case_id`, and `**literal**`.',
            '',
            '---',
            '',
            '### Details',
            '- **Speed Limits**: Use [Guide](https://example.com/guide) or https://example.com/changelog.',
            '- Unsafe [bad](javascript:alert(1)) and <script>alert(1)</script>',
            '',
            '1. First step',
            '2. Second step',
            '',
            '> Quoted note',
            '',
            '```',
            'APP_VERSION = "2.1.0"',
            '```',
        ].join('\\n');

        SystemManager.openUpdateModal({
            current_version: '2.0.0',
            latest_version: '2.1.0',
            published_at: '2026-12-03T00:00:00Z',
            release_notes: md,
            is_frozen: false,
            release_url: 'https://github.com/Cyw-twntpc/TDrive/releases/tag/v2.1.0',
        });

        const notesEl = document.getElementById('update-release-notes');
        const html = notesEl.innerHTML;
        const text = notesEl.textContent;
        const modalContent = document.querySelector('#app-update-modal .modal-content');
        const modalBody = document.querySelector('#app-update-modal .modal-body');
        const modalCs = getComputedStyle(modalContent);
        const bodyCs = getComputedStyle(modalBody);
        const boxCs = getComputedStyle(notesEl);
        const modalRect = modalContent.getBoundingClientRect();
        const footerRect = document.querySelector('#app-update-modal .modal-footer').getBoundingClientRect();
        const boxRect = notesEl.getBoundingClientRect();
        const inlineRectGap = Math.round(footerRect.top - boxRect.bottom);
        const innerH = window.innerHeight || 0;

        // Close modal so subsequent tests start cleanly
        SystemManager.closeUpdateModal();

        return {
            html,
            text,
            h2Count: notesEl.querySelectorAll('h3.update-md-h2').length,
            h3Count: notesEl.querySelectorAll('h4.update-md-h3').length,
            hrCount: notesEl.querySelectorAll('hr.update-md-hr').length,
            ulCount: notesEl.querySelectorAll('ul').length,
            olCount: notesEl.querySelectorAll('ol').length,
            strongCount: notesEl.querySelectorAll('strong').length,
            emCount: notesEl.querySelectorAll('em').length,
            codeCount: notesEl.querySelectorAll('code.update-md-code').length,
            preCount: notesEl.querySelectorAll('pre.update-md-pre').length,
            quoteCount: notesEl.querySelectorAll('blockquote.update-md-quote').length,
            linkUrls: Array.from(notesEl.querySelectorAll('a.update-md-link')).map((a) => a.getAttribute('data-external-url')),
            hasScriptTag: notesEl.querySelectorAll('script').length > 0,
            modalHeightStyle: modalCs.height,
            modalMaxWidth: modalCs.maxWidth,
            bodyDisplay: bodyCs.display,
            boxFlexGrow: boxCs.flexGrow,
            inlineRectGap,
            innerH,
            modalH: modalRect.height,
        };
    })()
    """)
    assert res["h2Count"] == 1
    assert res["h3Count"] == 1
    assert res["hrCount"] == 1
    assert res["ulCount"] == 1
    assert res["olCount"] == 1
    assert res["strongCount"] >= 2
    assert res["emCount"] == 1
    assert res["codeCount"] == 2
    assert res["preCount"] == 1
    assert res["quoteCount"] == 1
    assert res["linkUrls"] == ["https://example.com/guide", "https://example.com/changelog"]
    assert res["hasScriptTag"] is False
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in res["html"]
    assert 'href="javascript:' not in res["html"]
    assert "**v2.1.0**" not in res["text"]
    assert "---" not in res["text"]
    assert "[Guide](" not in res["text"]
    assert "`snake_case_id`" not in res["text"]
    assert "**literal**" in res["text"]
    assert res["modalMaxWidth"] == "600px"
    assert res["bodyDisplay"] == "flex"
    assert res["boxFlexGrow"] == "1"
    if res["innerH"] > 200:
        assert 0 <= res["inlineRectGap"] <= 48
        assert res["modalH"] < res["innerH"] * 0.85


def test_system_manager_release_notes_gfm_edge_cases(js_env):
    main = js_env["main"]
    res = main.eval("""
    return (() => {
        const md = [
            '<!-- hidden release note comment -->',
            'Heading Setext',
            '==============',
            '',
            '#### Trailing Hashes ####',
            '',
            '- - -',
            '',
            '> [!WARNING]',
            '> **Breaking Changes:**',
            '> - Legacy format is removed.',
            '> - Use **new _nested_ tokens** safely.',
            '',
            '| Feature | Status | Score |',
            '| :--- | :---: | ---: |',
            '| Streaming | Ready | 100 |',
            '| Offline | Planned | 50 |',
            '',
            '- Parent bullet',
            '  - Nested **child** item',
            '  1) Sub-step one',
            '- [x] Completed task',
            '- [ ] Pending task',
            '',
            'Links: [**Bold Guide**](https://example.com/wiki/Foo_(bar) "Wiki Title"), ![Demo](https://example.com/demo.png), <https://example.com/auto>, [Ref Link][r1], and bare https://example.com/path_(1).',
            'Inline: `` code with `tick` ``, **bold *italic* bold**, ~~deprecated~~, \\\\*escaped\\\\*, <kbd>F1</kbd><br>Next line',
            '',
            '    ~~~text',
            '    indented_fence_line = true',
            '    ~~~',
            '',
            '<details>',
            '<summary>More **Details**</summary>',
            '- Secret item with [BadRef][jsref]',
            '</details>',
            '',
            '<img src=x onerror=alert(1)><svg onload=alert(1)>',
            '',
            '[r1]: https://example.com/ref',
            '[jsref]: javascript:alert(1)',
        ].join('\\n');

        SystemManager.openUpdateModal({
            current_version: '2.2.0',
            latest_version: '2.3.0',
            published_at: '2026-12-07T00:00:00Z',
            release_notes: md,
            is_frozen: false,
            release_url: 'https://github.com/Cyw-twntpc/TDrive/releases/tag/v2.3.0',
        });

        const notesEl = document.getElementById('update-release-notes');
        const html = notesEl.innerHTML;
        const text = notesEl.textContent;
        const summary = {
            html,
            text,
            h2Texts: Array.from(notesEl.querySelectorAll('h3.update-md-h2')).map(e => e.textContent),
            h3Texts: Array.from(notesEl.querySelectorAll('h4.update-md-h3')).map(e => e.textContent),
            hrCount: notesEl.querySelectorAll('hr.update-md-hr').length,
            quoteCount: notesEl.querySelectorAll('blockquote.update-md-quote').length,
            warningQuoteCount: notesEl.querySelectorAll('blockquote.update-md-alert-warning').length,
            quoteUlLiCount: notesEl.querySelectorAll('blockquote.update-md-quote ul li').length,
            tableCount: notesEl.querySelectorAll('table.update-md-table').length,
            thAligns: Array.from(notesEl.querySelectorAll('table.update-md-table th')).map(th => th.style.textAlign),
            tdRowCount: notesEl.querySelectorAll('table.update-md-table tbody tr').length,
            nestedListCount: notesEl.querySelectorAll('ul ul, ul ol').length,
            checkedTaskCount: notesEl.querySelectorAll('.update-md-task-item .update-md-checkbox.is-checked').length,
            uncheckedTaskCount: notesEl.querySelectorAll('.update-md-task-item .update-md-checkbox:not(.is-checked)').length,
            linkUrls: Array.from(notesEl.querySelectorAll('a.update-md-link')).map(a => a.getAttribute('data-external-url')),
            boldLinkHasStrong: Boolean(notesEl.querySelector('a.update-md-link strong')),
            nestedEmInsideStrong: Boolean(notesEl.querySelector('strong em')),
            delTexts: Array.from(notesEl.querySelectorAll('del')).map(d => d.textContent),
            kbdTexts: Array.from(notesEl.querySelectorAll('kbd.update-md-kbd')).map(k => k.textContent),
            codeTexts: Array.from(notesEl.querySelectorAll('code.update-md-code')).map(c => c.textContent),
            preTexts: Array.from(notesEl.querySelectorAll('pre.update-md-pre code')).map(c => c.textContent),
            detailsCount: notesEl.querySelectorAll('details.update-md-details').length,
            summaryStrongText: notesEl.querySelector('details.update-md-details > summary strong')?.textContent || '',
            imgCount: notesEl.querySelectorAll('img').length,
            svgCount: notesEl.querySelectorAll('svg').length,
            scriptCount: notesEl.querySelectorAll('script').length,
        };

        SystemManager.closeUpdateModal();
        return summary;
    })()
    """)
    assert res["h2Texts"] == ["Heading Setext"]
    assert res["h3Texts"] == ["Trailing Hashes"]
    assert res["hrCount"] == 1
    assert res["quoteCount"] == 1
    assert res["warningQuoteCount"] == 1
    assert res["quoteUlLiCount"] == 2
    assert res["tableCount"] == 1
    assert res["thAligns"] == ["left", "center", "right"]
    assert res["tdRowCount"] == 2
    assert res["nestedListCount"] >= 2
    assert res["checkedTaskCount"] == 1
    assert res["uncheckedTaskCount"] == 1
    assert res["linkUrls"] == [
        "https://example.com/wiki/Foo_(bar)",
        "https://example.com/demo.png",
        "https://example.com/auto",
        "https://example.com/ref",
        "https://example.com/path_(1)",
    ]
    assert res["boldLinkHasStrong"] is True
    assert res["nestedEmInsideStrong"] is True
    assert res["delTexts"] == ["deprecated"]
    assert res["kbdTexts"] == ["F1"]
    assert res["codeTexts"] == ["code with `tick`"]
    assert res["preTexts"] == ["indented_fence_line = true"]
    assert res["detailsCount"] == 1
    assert res["summaryStrongText"] == "Details"
    assert res["imgCount"] == 0
    assert res["svgCount"] == 0
    assert res["scriptCount"] == 0
    assert "hidden release note comment" not in res["text"]
    assert "[!WARNING]" not in res["text"]
    assert "*escaped*" in res["text"]
    assert "![Demo]" not in res["text"]
    assert 'href="javascript:' not in res["html"]
    assert "&lt;img src=x onerror=alert(1)&gt;" in res["html"]


def test_p0_avatar_xss_and_external_folder_drop_upload(js_env):
    """P0 1.1 & 1.8: UIManager/ShareView sanitize avatar_b64 and OS folder drop uses TransferModel."""
    js_main = js_env["main"]
    res = js_main.eval("""
    return (async function() {
        const xssPayload = '" onerror="window.__xssTriggered=true';
        const safeB64 = 'AAAA';
        window.__xssTriggered = false;

        const cleanBad = UIManager.sanitizeBase64Image(xssPayload);
        const cleanGood = UIManager.sanitizeBase64Image('  ' + safeB64 + ' ');
        const tileBad = UIManager.getFolderIconTileHtml({ id: 9, folder_type: 'shared_import', icon_data: xssPayload }, 'list');
        const tileGood = UIManager.getFolderIconTileHtml({ id: 9, folder_type: 'shared_import', icon_data: safeB64 }, 'list');

        ShareView.renderImportPreview({
            sharer_name: 'Tester',
            sharer_avatar: xssPayload,
            title: 'TestShare',
            folder_count: 1,
            file_count: 0,
            dedup_count: 0,
            size: '0 B',
            structure_preview: [],
        });
        const heroHtml = document.getElementById('share-import-preview-hero')?.innerHTML || '';

        // P0 1.8: Test OS folder drop upload using TransferModel (no TransferManager global)
        TransferModel.uploads.clear();
        const savedTransferMgr = window.TransferManager;
        const origClassify = ActionController._apiService.classifyLocalPaths;
        const origUploadFolder = ActionController._apiService.uploadFolder;
        const origNotify = ActionController._notify;
        const origConflictDialog = ActionController._uiModals.showConflictDialog;
        const origFolderId = AppState.currentFolderId;
        const origContents = AppState.currentFolderContents;
        const origFolderMap = AppState.folderMap;

        const uploadCalls = [];
        try {
            window.TransferManager = undefined;
            AppState.currentFolderId = null;
            AppState.folderMap = new Map([[1, { id: 1, parent_id: null, name: 'TDrive' }]]);
            AppState.currentFolderContents = { files: [], folders: [{ name: 'DupDir' }] };
            ActionController._notify = () => true;
            ActionController._uiModals.showConflictDialog = async () => ({ action: 'skip', applyToAll: false });
            ActionController._apiService.classifyLocalPaths = async () => ({
                files: [],
                folders: ['C:\\\\drop\\\\DropDirA', 'C:\\\\drop\\\\DupDir', 'C:\\\\drop\\\\FailDir']
            });
            ActionController._apiService.uploadFolder = async (folderId, folderPath, taskId) => {
                uploadCalls.push({ folderId, folderPath, taskId });
                if (folderPath.endsWith('FailDir')) {
                    return { success: false, error_code: 'INVALID_OPERATION' };
                }
                return { success: true };
            };

            await ActionController.handleExternalPathsDrop(['C:\\\\drop\\\\DropDirA', 'C:\\\\drop\\\\DupDir', 'C:\\\\drop\\\\FailDir']);

            const recorded = Array.from(TransferModel.uploads.values()).map(t => ({
                name: t.name,
                parentFolderId: t.parentFolderId,
                status: t.status,
            }));
            return {
                cleanBad,
                cleanGood,
                tileBadHasImg: tileBad.includes('<img'),
                tileGoodHasImg: tileGood.includes('data:image/jpeg;base64,AAAA'),
                heroHasImg: heroHtml.includes('<img'),
                xssTriggered: window.__xssTriggered,
                uploadCalls,
                recorded,
            };
        } finally {
            window.TransferManager = savedTransferMgr;
            ActionController._apiService.classifyLocalPaths = origClassify;
            ActionController._apiService.uploadFolder = origUploadFolder;
            ActionController._notify = origNotify;
            ActionController._uiModals.showConflictDialog = origConflictDialog;
            AppState.currentFolderId = origFolderId;
            AppState.currentFolderContents = origContents;
            AppState.folderMap = origFolderMap;
            TransferModel.uploads.clear();
        }
    })()
    """)
    assert res["cleanBad"] == ""
    assert res["cleanGood"] == "AAAA"
    assert res["tileBadHasImg"] is False
    assert res["tileGoodHasImg"] is True
    assert res["heroHasImg"] is False
    assert res["xssTriggered"] is False
    assert len(res["uploadCalls"]) == 3
    assert all(c["folderId"] == 1 for c in res["uploadCalls"])
    assert [r["name"] for r in res["recorded"]] == ["DropDirA", "DupDir", "FailDir"]
    assert res["recorded"][0]["status"] == "queued"
    assert res["recorded"][1]["status"] == "queued"
    assert res["recorded"][2]["status"] == "failed"


def test_p1_text_gallery_updater_and_switch_page(js_env):
    """P1 2.2, 2.3, 2.5, 2.7: TextPreview safe fallback & token guard, Gallery key/src handling, SystemManager TransferModel Map count, switchPage clears selection."""
    js_main = js_env["main"]
    res = js_main.eval("""
    return (async function() {
        // 2.2 TextPreview unsupported language fallback + monotonic token guard
        const prevGetText = ApiService.getPreviewText;
        let resolveSlow = null;
        ApiService.getPreviewText = () => new Promise((r) => { resolveSlow = r; });
        TextHandler.openPreview(10, 'script.unsupported_xyz_lang');
        const tokenFirst = TextHandler._livePreviewToken;
        TextHandler.closePreview();
        resolveSlow({ content: 'hello', total_pages: 1, language: 'nonexistent_lang_abc' });
        await new Promise((r) => setTimeout(r, 20));
        const stayedClosed = document.getElementById('text-modal').classList.contains('hidden');
        TextHandler._isPlainText = false;
        TextHandler._language = 'nonexistent_lang_abc';
        const fallbackEl = TextHandler._createPageElement(0, 'echo hi\\n');
        ApiService.getPreviewText = prevGetText;

        // 2.3 Gallery stops Space/Escape propagation from reaching AudioPlayerHandler
        if (!document.getElementById('alert-modal')?.classList.contains('hidden')) {
            document.getElementById('alert-ok-btn')?.click();
        }
        if (!document.getElementById('confirm-modal')?.classList.contains('hidden')) {
            document.getElementById('confirm-cancel-btn')?.click();
        }
        GalleryHandler.init();
        let spaceLeakedToWindow = false;
        let audioToggleCalled = false;
        const origMode = AudioPlayerHandler._mode;
        const origTrack = AudioPlayerHandler._currentTrack;
        const origToggle = AudioPlayerHandler.togglePlay;
        AudioPlayerHandler._mode = 'bar';
        AudioPlayerHandler._currentTrack = { id: 1, name: 'song.mp3' };
        AudioPlayerHandler.togglePlay = () => { audioToggleCalled = true; };
        const spaceWatcher = (e) => { if (e.code === 'Space') spaceLeakedToWindow = true; };
        window.addEventListener('keydown', spaceWatcher);
        GalleryHandler.modal.classList.remove('hidden');
        document.dispatchEvent(new KeyboardEvent('keydown', { key: ' ', code: 'Space', bubbles: true, cancelable: true }));
        document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', code: 'Escape', bubbles: true, cancelable: true }));
        window.removeEventListener('keydown', spaceWatcher);
        AudioPlayerHandler._mode = origMode;
        AudioPlayerHandler._currentTrack = origTrack;
        AudioPlayerHandler.togglePlay = origToggle;
        const galleryClosedOnEsc = GalleryHandler.modal.classList.contains('hidden');

        // 2.5 SystemManager._handleInstallUpdate checks TransferModel.uploads/downloads Maps
        let confirmMsgCalled = false;
        const origConfirm = UIModals.showConfirm;
        const origInstallUpdate = ApiService.installUpdate;
        SystemManager._latestUpdateInfo = { downloaded_installer_path: 'C:\\\\updates\\\\TDrive-Setup-2.2.2.exe' };
        TransferModel.uploads.set('u1', { status: 'transferring' });
        UIModals.showConfirm = async () => { confirmMsgCalled = true; return false; };
        ApiService.installUpdate = async () => ({ success: true });
        await SystemManager._handleInstallUpdate();
        TransferModel.uploads.delete('u1');
        UIModals.showConfirm = origConfirm;
        ApiService.installUpdate = origInstallUpdate;

        // 2.7 switchPage clears AppState.selectedItems and floating toolbar
        AppState.selectedItems = [{ id: 1, type: 'file' }];
        document.getElementById('file-floating-toolbar')?.classList.add('visible');
        window.switchPage('transfer');
        const clearedCount = AppState.selectedItems.length;
        const toolbarHidden = !document.getElementById('file-floating-toolbar')?.classList.contains('visible');
        window.switchPage('files');

        return {
            tokenPositive: tokenFirst > 0,
            stayedClosed,
            fallbackText: fallbackEl.textContent.trim(),
            spaceLeakedToDoc: spaceLeakedToWindow || audioToggleCalled,
            galleryClosedOnEsc,
            confirmMsgCalled,
            clearedCount,
            toolbarHidden,
        };
    })()
    """)
    assert res["tokenPositive"] is True
    assert res["stayedClosed"] is True
    assert res["fallbackText"] == "echo hi"
    assert res["spaceLeakedToDoc"] is False
    assert res["galleryClosedOnEsc"] is True
    assert res["confirmMsgCalled"] is True
    assert res["clearedCount"] == 0
    assert res["toolbarHidden"] is True


def test_p2_auth_settings_transfer_and_filesystem_fixes(js_env):
    """P2 3.2 & 3.3: 2FA password whitespace, post-init client reset, restore defaults i18n, transfer state reset/sig, search move, download dedup."""
    js_login = js_env["login"]
    login_res = js_login.eval("""
    return (async function() {
        const origSubmitPw = window.tdrive_bridge.submit_password_async;
        const origReset = window.tdrive_bridge.reset_client_for_new_login_method_async;
        const origPostInit = window.tdrive_bridge.perform_post_login_initialization_async;
        const origAlert = window.alert;
        let capturedPw = null;
        let resetCalled = 0;

        window.alert = () => {};
        window.tdrive_bridge.submit_password_async = (pw, reqId) => {
            capturedPw = pw;
            onQueryResultReady({ request_id: reqId, data: { success: false, error_code: 'INVALID_PASSWORD' } });
        };
        document.getElementById('password').value = '  secret pw  ';
        submitPassword();
        await new Promise(r => setTimeout(r, 30));

        window.tdrive_bridge.reset_client_for_new_login_method_async = (reqId) => {
            resetCalled += 1;
            onQueryResultReady({ request_id: reqId, data: { success: true } });
        };
        window.tdrive_bridge.perform_post_login_initialization_async = (reqId) => {
            onQueryResultReady({ request_id: reqId, data: { success: false, error_code: 'INITIALIZATION_FAILED' } });
        };
        loginSuccess();
        await new Promise(r => setTimeout(r, 600));

        window.tdrive_bridge.submit_password_async = origSubmitPw;
        window.tdrive_bridge.reset_client_for_new_login_method_async = origReset;
        window.tdrive_bridge.perform_post_login_initialization_async = origPostInit;
        window.alert = origAlert;
        showScreen('apiScreen');
        return { capturedPw, resetCalled };
    })()
    """)
    assert login_res["capturedPw"] == "  secret pw  "
    assert login_res["resetCalled"] >= 1

    js_main = js_env["main"]
    main_res = js_main.eval("""
    return (async function() {
        // 3.2 Restore defaults awaits i18n changeLanguage before toast
        const origRestore = window.tdrive_bridge.restore_default_settings;
        const origGetSettings = window.tdrive_bridge.get_settings;
        const origLoadApply = SettingsHandler.loadAndApply;
        const origChangeLang = window.i18n.changeLanguage;
        const origToastInfo = ToastManager.info;
        const eventsOrder = [];

        window.i18n.locale = 'en-US';
        window.tdrive_bridge.restore_default_settings = () => { eventsOrder.push('restore'); };
        window.tdrive_bridge.get_settings = (cb) => cb(JSON.stringify({ language: 'zh-TW', theme: 'light' }));
        window.i18n.changeLanguage = async (lang) => { eventsOrder.push('lang:' + lang); window.i18n.locale = lang; };
        SettingsHandler.loadAndApply = async () => { eventsOrder.push('loadAndApply'); };
        ToastManager.info = () => { eventsOrder.push('toast:' + window.i18n.locale); return true; };
        document.getElementById('restore-settings-btn').click();
        await new Promise(r => setTimeout(r, 40));

        window.tdrive_bridge.restore_default_settings = origRestore;
        window.tdrive_bridge.get_settings = origGetSettings;
        SettingsHandler.loadAndApply = origLoadApply;
        window.i18n.changeLanguage = origChangeLang;
        ToastManager.info = origToastInfo;

        // 3.3 TransferModel folder name fallback, failed message, and resumeTask flag reset
        TransferModel.downloads.clear();
        TransferModel.uploads.clear();
        TransferModel.restoreTasks({
            dl_dir_1: {
                is_folder: true,
                status: 'failed',
                error_code: 'TASK_FAILED',
                save_path: 'C:\\\\Downloads\\\\SharedAlbum',
                total_size: 100,
                created_at: 1700000000,
            }
        }, 'download');
        const restoredFolderTask = TransferModel.downloads.get('dl_dir_1');
        restoredFolderTask.alertShown = true;
        restoredFolderTask.feedbackShown = true;
        const origResume = TransferManager.ApiService.resumeTransfer;
        TransferManager.ApiService.resumeTransfer = async () => ({ success: true });
        TransferManager.resumeTask('dl_dir_1');
        const afterResumeFlags = {
            alertShown: restoredFolderTask.alertShown,
            feedbackShown: restoredFolderTask.feedbackShown,
            msg: restoredFolderTask.message,
        };
        TransferManager.ApiService.resumeTransfer = origResume;

        // 3.3 Search-mode move allows currentFolderId & download dedup checks isFolder
        const origSearching = AppState.isSearching;
        const origFolderId = AppState.currentFolderId;
        const origSelected = AppState.selectedItems;
        const origMoveApi = ActionController._apiService.moveItems;
        const origNotify = ActionController._notify;
        const origGetSettingsApi = ActionController._apiService.getSettings;
        const origDownloadApi = ActionController._apiService.downloadItems;
        let moveCalls = 0;
        let downloadBatch = [];

        AppState.isSearching = true;
        AppState.currentFolderId = 5;
        ActionController._notify = () => true;
        ActionController._apiService.moveItems = async () => { moveCalls += 1; return { success: true }; };
        await ActionController.executeMove([{ id: 77, type: 'file' }], 5);

        TransferModel.downloads.clear();
        TransferModel.downloads.set('dl_folder_9', { db_id: 9, isFolder: true, status: 'transferring', localPath: 'C:\\\\dl' });
        AppState.selectedItems = [{ id: 9, type: 'file', name: 'same_id_file.txt', raw_size: 10 }];
        ActionController._apiService.getSettings = async () => ({ useDefaultDownloadPath: true, defaultDownloadPath: 'C:\\\\dl' });
        ActionController._apiService.downloadItems = (items) => { downloadBatch = items; };
        await ActionController.handleDownload();

        AppState.isSearching = origSearching;
        AppState.currentFolderId = origFolderId;
        AppState.selectedItems = origSelected;
        ActionController._apiService.moveItems = origMoveApi;
        ActionController._notify = origNotify;
        ActionController._apiService.getSettings = origGetSettingsApi;
        ActionController._apiService.downloadItems = origDownloadApi;
        TransferModel.downloads.clear();

        return {
            eventsOrder,
            restoredName: restoredFolderTask.name,
            restoredIsFolder: restoredFolderTask.isFolder,
            afterResumeFlags,
            moveCalls,
            downloadedCount: downloadBatch.length,
        };
    })()
    """)
    assert main_res["eventsOrder"] == ["restore", "lang:zh-TW", "loadAndApply", "toast:zh-TW"]
    assert main_res["restoredName"] == "SharedAlbum"
    assert main_res["restoredIsFolder"] is True
    assert main_res["afterResumeFlags"] == {"alertShown": False, "feedbackShown": False, "msg": ""}
    assert main_res["moveCalls"] == 1
    assert main_res["downloadedCount"] == 1
