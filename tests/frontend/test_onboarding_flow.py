"""Frontend and settings tests for the Two-Stage Beginner Onboarding Flow."""

import asyncio
import gc
import json
import os
from pathlib import Path
import threading

import pytest
from PySide6.QtCore import QCoreApplication, QEventLoop, QTimer, QUrl
from PySide6.QtWebChannel import QWebChannel
from PySide6.QtWebEngineCore import QWebEnginePage

from core_app.core.settings_manager import SettingsManager
from core_app.presentation.web_bridge.api_bridge import Bridge
from core_app.presentation.web_bridge.app_service import TDriveService


class JSEnv:
    """Minimal helper for executing synchronous and asynchronous JS against QWebEnginePage."""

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
        return json.loads(raw_res)


@pytest.fixture(scope="module")
def js_env(qapp):
    """Module-scoped fixture providing QWebEnginePage instances for index.html and login.html."""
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

    yield {"main": env_main, "login": env_login, "bridge": bridge}

    try:
        bridge.detach()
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
    del env_main, env_login, page_main, page_login, channel_main, channel_login, bridge
    QCoreApplication.processEvents()
    gc.collect()


def test_onboarding_locale_parity_and_faq_accuracy():
    zh_path = Path(__file__).resolve().parents[2] / "web" / "locales" / "zh-TW.json"
    en_path = Path(__file__).resolve().parents[2] / "web" / "locales" / "en-US.json"
    zh = json.loads(zh_path.read_text(encoding="utf-8"))
    en = json.loads(en_path.read_text(encoding="utf-8"))

    # Login API guide keys
    zh_api_keys = {k for k in zh["login"] if k.startswith("api_guide_")}
    en_api_keys = {k for k in en["login"] if k.startswith("api_guide_")}
    assert len(zh_api_keys) >= 20
    assert zh_api_keys == en_api_keys

    # Help Center onboarding card keys & accurate FAQ #4
    for key in ("guide_onboarding_title", "guide_onboarding_desc", "guide_onboarding_cta"):
        assert zh["help"].get(key)
        assert en["help"].get(key)

    assert "Worker Bot" not in zh["help"]["faq_4_a"]
    assert "Worker Bot" not in en["help"]["faq_4_a"]

    # Stage 2 onboarding section parity
    assert set(zh["onboarding"].keys()) == set(en["onboarding"].keys())
    assert zh["onboarding"]["lang_label"] and en["onboarding"]["lang_label"]
    for step_num in range(1, 7):
        assert zh["onboarding"][f"step_{step_num}_title"]
        assert en["onboarding"][f"step_{step_num}_title"]
        assert zh["onboarding"][f"step_{step_num}_desc"]
        assert en["onboarding"][f"step_{step_num}_desc"]


def test_settings_onboarding_default_and_persistence(js_env):
    sm = SettingsManager()
    sm.restore_defaults()
    assert sm.get("onboardingCompleted") is False

    bridge = js_env["bridge"]
    bridge.save_setting("onboardingCompleted", "true")
    assert SettingsManager().get("onboardingCompleted") is True
    bridge.restore_default_settings()
    assert SettingsManager().get("onboardingCompleted") is False


def test_stage1_login_api_guide_wizard(js_env):
    login = js_env["login"]
    res = login.eval_promise(
        """
        document.getElementById('apiGuideNewBadge').classList.remove('hidden');
        document.getElementById('openApiGuideBtn').click();
        const openedActive = document.getElementById('apiGuideScreen').classList.contains('active');
        const step0Counter = document.getElementById('apiGuideStepCounter').textContent;
        const step0PrevHidden = document.getElementById('apiGuidePrevBtn').classList.contains('hidden');

        // Keyboard ArrowRight advances to step 1, ArrowLeft returns to step 0
        document.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true }));
        const step1Index = window.ApiGuide.currentStep;
        document.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowLeft', bubbles: true }));
        const backTo0Index = window.ApiGuide.currentStep;

        // Dot navigation to final step 3
        document.querySelector('.api-guide-dot[data-guide-step="3"]').click();
        const step3Index = window.ApiGuide.currentStep;
        const nextHiddenOnLast = document.getElementById('apiGuideNextBtn').classList.contains('hidden');
        const doneVisibleOnLast = !document.getElementById('apiGuideDoneBtn').classList.contains('hidden');

        // Done returns to #apiScreen and focuses #apiId
        document.getElementById('apiGuideDoneBtn').click();
        const returnedToApi = document.getElementById('apiScreen').classList.contains('active');
        const guideClosed = !document.getElementById('apiGuideScreen').classList.contains('active');
        const focusedId = document.activeElement ? document.activeElement.id : '';

        // Escape closes guide when open
        document.getElementById('openApiGuideBtn').click();
        document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
        const closedByEsc = document.getElementById('apiScreen').classList.contains('active');

        // Blur trims whitespace on apiId / apiHash
        const apiIdEl = document.getElementById('apiId');
        const apiHashEl = document.getElementById('apiHash');
        apiIdEl.value = '  12345678  ';
        apiIdEl.dispatchEvent(new Event('blur'));
        apiHashEl.value = '  abcdef123456  ';
        apiHashEl.dispatchEvent(new Event('blur'));
        const trimmedId = apiIdEl.value;
        const trimmedHash = apiHashEl.value;

        // Switch language to zh-TW and back to en-US on Stage 1 login & guide
        const enBtn = document.querySelector('#loginLangSwitcher [data-login-lang="en-US"]');
        const zhBtn = document.querySelector('#loginLangSwitcher [data-login-lang="zh-TW"]');
        const waitZh = new Promise(r => document.addEventListener('i18nChanged', r, { once: true }));
        zhBtn.click();
        await waitZh;
        const zhLocaleRestored = window.i18n.locale;
        const zhBtnActive = zhBtn.classList.contains('active');

        const waitEn = new Promise(r => document.addEventListener('i18nChanged', r, { once: true }));
        enBtn.click();
        await waitEn;
        const enLocaleAfterSwitch = window.i18n.locale;
        const enBtnActive = enBtn.classList.contains('active');
        const enStep1Title = document.querySelector('#apiGuideScreen .api-guide-step[data-step="0"] .api-guide-step-title').textContent;
        const enCounter = document.getElementById('apiGuideStepCounter').textContent;

        // Prefill hides "New" badge
        window.prefill_api_credentials('98765', 'hash98765');
        const badgeHiddenAfterPrefill = document.getElementById('apiGuideNewBadge').classList.contains('hidden');

        return {
            openedActive,
            step0Counter,
            step0PrevHidden,
            step1Index,
            backTo0Index,
            step3Index,
            nextHiddenOnLast,
            doneVisibleOnLast,
            returnedToApi,
            guideClosed,
            focusedId,
            closedByEsc,
            trimmedId,
            trimmedHash,
            enLocaleAfterSwitch,
            enBtnActive,
            enStep1Title,
            enCounter,
            zhLocaleRestored,
            zhBtnActive,
            badgeHiddenAfterPrefill,
        };
        """
    )
    assert res["success"], res.get("error")
    val = res["value"]
    assert val["openedActive"] is True
    assert "1" in val["step0Counter"] and "4" in val["step0Counter"]
    assert val["step0PrevHidden"] is True
    assert val["step1Index"] == 1
    assert val["backTo0Index"] == 0
    assert val["step3Index"] == 3
    assert val["nextHiddenOnLast"] is True
    assert val["doneVisibleOnLast"] is True
    assert val["returnedToApi"] is True
    assert val["guideClosed"] is True
    assert val["focusedId"] == "apiId"
    assert val["closedByEsc"] is True
    assert val["trimmedId"] == "12345678"
    assert val["trimmedHash"] == "abcdef123456"
    assert val["enLocaleAfterSwitch"] == "en-US"
    assert val["enBtnActive"] is True
    assert "API keys" in val["enStep1Title"]
    assert "Step" in val["enCounter"]
    assert val["zhLocaleRestored"] == "zh-TW"
    assert val["zhBtnActive"] is True
    assert val["badgeHiddenAfterPrefill"] is True
    js_env["bridge"].restore_default_settings()


def test_stage2_onboarding_spotlight_tour_and_help_replay(js_env):
    main = js_env["main"]
    bridge = js_env["bridge"]
    bridge.restore_default_settings()

    res = main.eval_promise(
        """
        const savedKeys = [];
        const origSavePref = SettingsHandler.savePreference;
        SettingsHandler.savePreference = (k, v) => {
            savedKeys.push([k, v]);
            return origSavePref(k, v);
        };

        try {
            // Ensure any initial auto-started tour from page load is reset cleanly before assertions
            const autoStartedOnFreshLoad = OnboardingTour.isActive();
            OnboardingTour.reset();
            AppState.onboardingCompleted = false;
            const sidebar = document.getElementById('context-sidebar');
            sidebar.classList.add('collapsed');
            document.getElementById('sidebar-expand-btn').classList.remove('hidden');

            // maybeAutoStart suppresses when a share link was consumed
            OnboardingTour.maybeAutoStart({ hasPendingShareLink: true, delayMs: 20 });
            await new Promise(r => setTimeout(r, 45));
            const suppressedByShare = !OnboardingTour.isActive();

            // Start tour at Welcome Step 0 -> language switcher visible and working
            OnboardingTour.start({ skipWelcome: false });
            const welcomeActive = OnboardingTour.isActive()
                && !document.getElementById('onboarding-overlay').classList.contains('hidden')
                && document.getElementById('onboarding-card').classList.contains('is-welcome');
            const langRowVisibleOnWelcome = !document.getElementById('onboarding-lang-row').classList.contains('hidden');

            const onbEnBtn = document.querySelector('#onboarding-lang-switcher [data-onboarding-lang="en-US"]');
            const onbZhBtn = document.querySelector('#onboarding-lang-switcher [data-onboarding-lang="zh-TW"]');
            const waitOnbZh = new Promise(r => document.addEventListener('i18nChanged', r, { once: true }));
            onbZhBtn.click();
            await waitOnbZh;
            const welcomeTitleZh = document.getElementById('onboarding-title').textContent;

            const waitOnbEn = new Promise(r => document.addEventListener('i18nChanged', r, { once: true }));
            onbEnBtn.click();
            await waitOnbEn;
            const welcomeTitleEn = document.getElementById('onboarding-title').textContent;
            const settingsLangSyncedEn = document.getElementById('language-select')?.value;

            // Advance to Step 1 (#sidebar-new-btn) -> language row hidden, sidebar temporarily expands & SVG cutout > 0
            OnboardingTour.next();
            const step1Idx = OnboardingTour._currentStep;
            const langRowHiddenOnStep1 = document.getElementById('onboarding-lang-row').classList.contains('hidden');
            const sidebarExpandedOnStep1 = !sidebar.classList.contains('collapsed');
            const cutoutW1 = Number(document.getElementById('onboarding-cutout').getAttribute('width') || 0);
            const cutoutH1 = Number(document.getElementById('onboarding-cutout').getAttribute('height') || 0);

            const totalSteps = OnboardingTour.STEPS.length;

            // Advance through Steps 2..6 -> Step 6 is the dedicated security_encryption step
            for (let i = 0; i < 5; i += 1) OnboardingTour.next();
            const stepSecurityIdx = OnboardingTour._currentStep;
            const stepSecurityId = OnboardingTour.STEPS[stepSecurityIdx]?.id;
            const securityTitle = document.getElementById('onboarding-title').textContent;
            const securityDesc = document.getElementById('onboarding-desc').textContent;
            const securityTip = document.getElementById('onboarding-tip-text').textContent;
            const securityFinishHidden = document.getElementById('onboarding-finish-btn').classList.contains('hidden');
            const securitySkipVisible = !document.getElementById('onboarding-skip-btn').classList.contains('hidden');
            const securityOpenSettingsVisible = !document.getElementById('onboarding-open-settings-btn').classList.contains('hidden');

            // Click Open Settings CTA on security step -> closes tour and jumps to Settings -> System encryption card
            document.getElementById('onboarding-open-settings-btn').click();
            const closedAfterSecurityCta = !OnboardingTour.isActive();
            const sidebarRestoredAfterSecurityCta = sidebar.classList.contains('collapsed');
            const securitySettingsOpened = !document.getElementById('settings-popover').classList.contains('hidden');
            const securityActiveTab = SettingsHandler._activeTab;
            const securityRowHighlighted = document.getElementById('db-encryption-setting-row')
                .classList.contains('setting-highlight-pulse');
            const persistedAfterSecurityCta = AppState.onboardingCompleted === true;
            document.getElementById('settings-popover').classList.add('hidden');

            // Re-open the tour at the last step (settings_help) and verify the classic Settings CTA
            OnboardingTour.start({ skipWelcome: true });
            OnboardingTour.goToStep(7);
            const stepLastIdx = OnboardingTour._currentStep;
            const stepLastId = OnboardingTour.STEPS[stepLastIdx]?.id;
            const finishVisible = !document.getElementById('onboarding-finish-btn').classList.contains('hidden');
            const openSettingsVisible = !document.getElementById('onboarding-open-settings-btn').classList.contains('hidden');
            const skipHiddenOnLast = document.getElementById('onboarding-skip-btn').classList.contains('hidden');

            // Click Open Settings CTA on last step -> closes tour, restores collapsed sidebar, opens #settings-popover
            document.getElementById('onboarding-open-settings-btn').click();
            const closedAfterSettingsCta = !OnboardingTour.isActive();
            const sidebarRestoredCollapsed = sidebar.classList.contains('collapsed');
            const settingsOpened = !document.getElementById('settings-popover').classList.contains('hidden');
            const generalTabAfterLastCta = SettingsHandler._activeTab;
            const persistedAfterCta = AppState.onboardingCompleted === true;
            document.getElementById('settings-popover').classList.add('hidden');

            // maybeAutoStart suppresses when onboardingCompleted === true
            OnboardingTour.maybeAutoStart({ hasPendingShareLink: false, delayMs: 20 });
            await new Promise(r => setTimeout(r, 45));
            const suppressedWhenCompleted = !OnboardingTour.isActive();

            // Help Center replay starts directly at Step 1 (skipWelcome: true)
            HelpCenter.open('guides');
            const replayBtn = document.querySelector('[data-help-action="start-onboarding"]');
            replayBtn.click();
            const replayHelpClosed = document.getElementById('help-popover').classList.contains('hidden');
            const replayStartsAtStep1 = OnboardingTour.isActive() && OnboardingTour._currentStep === 1;

            // Escape skips tour cleanly
            document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
            const closedByEsc = !OnboardingTour.isActive();

            return {
                suppressedByShare,
                welcomeActive,
                langRowVisibleOnWelcome,
                welcomeTitleEn,
                settingsLangSyncedEn,
                welcomeTitleZh,
                step1Idx,
                langRowHiddenOnStep1,
                sidebarExpandedOnStep1,
                cutoutW1,
                cutoutH1,
                totalSteps,
                stepSecurityIdx,
                stepSecurityId,
                securityTitle,
                securityDesc,
                securityTip,
                securityFinishHidden,
                securitySkipVisible,
                securityOpenSettingsVisible,
                closedAfterSecurityCta,
                sidebarRestoredAfterSecurityCta,
                securitySettingsOpened,
                securityActiveTab,
                securityRowHighlighted,
                persistedAfterSecurityCta,
                stepLastIdx,
                stepLastId,
                finishVisible,
                openSettingsVisible,
                skipHiddenOnLast,
                closedAfterSettingsCta,
                sidebarRestoredCollapsed,
                settingsOpened,
                generalTabAfterLastCta,
                persistedAfterCta,
                suppressedWhenCompleted,
                replayHelpClosed,
                replayStartsAtStep1,
                closedByEsc,
                savedKeys,
            };
        } finally {
            SettingsHandler.savePreference = origSavePref;
        }
        """
    )
    assert res["success"], res.get("error")
    val = res["value"]
    assert val["suppressedByShare"] is True
    assert val["welcomeActive"] is True
    assert val["langRowVisibleOnWelcome"] is True
    assert val["welcomeTitleEn"] == "Welcome to TDrive"
    assert val["settingsLangSyncedEn"] == "en-US"
    assert "歡迎" in val["welcomeTitleZh"]
    assert val["step1Idx"] == 1
    assert val["langRowHiddenOnStep1"] is True
    assert val["sidebarExpandedOnStep1"] is True
    assert val["cutoutW1"] > 0 and val["cutoutH1"] > 0
    assert val["totalSteps"] == 8
    assert val["stepSecurityIdx"] == 6
    assert val["stepSecurityId"] == "security_encryption"
    assert "api_id" in val["securityDesc"]
    assert "Telegram" in val["securityDesc"]
    assert "Settings -> System" in val["securityDesc"]
    assert "Settings -> System" in val["securityTip"]
    assert val["securityFinishHidden"] is True
    assert val["securitySkipVisible"] is True
    assert val["securityOpenSettingsVisible"] is True
    assert val["closedAfterSecurityCta"] is True
    assert val["sidebarRestoredAfterSecurityCta"] is True
    assert val["securitySettingsOpened"] is True
    assert val["securityActiveTab"] == "system"
    assert val["securityRowHighlighted"] is True
    assert val["persistedAfterSecurityCta"] is True
    assert val["stepLastIdx"] == 7
    assert val["stepLastId"] == "settings_help"
    assert val["finishVisible"] is True
    assert val["openSettingsVisible"] is True
    assert val["skipHiddenOnLast"] is True
    assert val["closedAfterSettingsCta"] is True
    assert val["sidebarRestoredCollapsed"] is True
    assert val["settingsOpened"] is True
    assert val["generalTabAfterLastCta"] == "general"
    assert val["persistedAfterCta"] is True
    assert val["suppressedWhenCompleted"] is True
    assert val["replayHelpClosed"] is True
    assert val["replayStartsAtStep1"] is True
    assert val["closedByEsc"] is True
    assert ["onboardingCompleted", True] in val["savedKeys"]
    assert SettingsManager().get("onboardingCompleted") is True
    bridge.restore_default_settings()
