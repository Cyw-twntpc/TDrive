"""Frontend regression tests for #page-telegram folder args, dialog/topic keys, and public t.me jumps (Findings #10, #11, #12)."""

import asyncio
import gc
import json
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from PySide6.QtCore import QCoreApplication, QEventLoop, QTimer, QUrl
from PySide6.QtWebChannel import QWebChannel
from PySide6.QtWebEngineCore import QWebEnginePage
from PySide6.QtWidgets import QApplication

from core_app.application.ingest.telegram_browser_service import TelegramBrowserService
from core_app.core.errors import ErrorCode
from core_app.presentation.native_ui.windows.main_window import MainWindow
from core_app.presentation.web_bridge.api_bridge import Bridge
from core_app.presentation.web_bridge.app_service import TDriveService


class _Eval:
    def __init__(self, page: QWebEnginePage):
        self.page = page

    def eval(self, script: str, timeout_ms: int = 5000):
        out = {"val": None}
        ev = QEventLoop()

        def _cb(res):
            out["val"] = res
            ev.quit()

        self.page.runJavaScript(script, _cb)
        timer = QTimer()
        timer.setSingleShot(True)
        timer.timeout.connect(ev.quit)
        timer.start(timeout_ms)
        ev.exec()
        return out["val"]

    def eval_json(self, expr: str, timeout_ms: int = 5000):
        raw = self.eval(f"JSON.stringify({expr})", timeout_ms=timeout_ms)
        if not raw:
            raise AssertionError(f"Empty JS result for: {expr!r}")
        return json.loads(raw)


@pytest.fixture(scope="module")
def tg_ui_env():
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

    env = _Eval(page)
    for _ in range(40):
        QCoreApplication.processEvents()
        if env.eval("Boolean(window.tdrive_bridge && window.TelegramBrowser && window.ApiService)"):
            break

    yield env, bridge, service, loop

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


def test_tg_browser_create_inline_folder_argument_order(tg_ui_env):
    env, _bridge, _service, _loop = tg_ui_env
    res = env.eval_json(
        """(() => {
            const calls = [];
            const origCreate = ApiService.createFolder;
            const origPrompt = UIModals.showPrompt;
            const origRefresh = TelegramBrowser._refreshFolderOptions;
            const sel = document.getElementById('tg-target-folder-select');
            if (sel) {
                sel.innerHTML = '<option value="42">Parent42</option>';
                sel.value = '42';
            }
            ApiService.createFolder = async (a, b) => {
                calls.push([a, b]);
                return { success: true, folder: { id: 99, name: b } };
            };
            UIModals.showPrompt = async () => 'AnimeArchive';
            TelegramBrowser._refreshFolderOptions = async () => {};
            window.__reproCreateCalls = calls;
            TelegramBrowser._createInlineFolder().then(() => {
                ApiService.createFolder = origCreate;
                UIModals.showPrompt = origPrompt;
                TelegramBrowser._refreshFolderOptions = origRefresh;
                window.__reproCreateDone = true;
            });
            return { started: true };
        })()"""
    )
    assert res["started"] is True
    for _ in range(30):
        QCoreApplication.processEvents()
        if env.eval("window.__reproCreateDone === true"):
            break
    calls = env.eval_json("window.__reproCreateCalls")
    assert calls == [[42, "AnimeArchive"]]


def test_tg_browser_renders_dialog_type_badge_and_topic_id(tg_ui_env):
    env, _bridge, _service, _loop = tg_ui_env
    out = env.eval_json(
        """(() => {
            const calls = [];
            const origLoad = TelegramBrowser.loadMessages;
            TelegramBrowser.loadMessages = async (chatId, topicId) => {
                calls.push({ chatId, topicId: topicId === undefined ? 'UNDEFINED' : topicId });
            };
            TelegramBrowser._dialogs = [{
                id: -100999,
                title: 'Linux ISO Forum',
                type: 'supergroup',
                is_forum: true,
                _topics: [{ id: 77, title: 'Releases', icon_color: 0, closed: false }],
            }];
            TelegramBrowser._activeChatId = -100999;
            TelegramBrowser._activeTopicId = 77;
            TelegramBrowser._renderDialogs();
            const badgeText = document.querySelector('.tg-dialog-type-badge')?.textContent || '';
            const topicEl = document.querySelector('.tg-topic-item');
            const topicActive = Boolean(topicEl && topicEl.classList.contains('active'));
            topicEl?.click();
            TelegramBrowser.loadMessages = origLoad;
            return { badgeText, topicActive, calls };
        })()"""
    )
    assert out["badgeText"] == "supergroup"
    assert out["topicActive"] is True
    assert out["calls"] == [{"chatId": -100999, "topicId": 77}]


def test_public_tme_link_resolution_and_invalid_chat_id_guard(tg_ui_env):
    env, bridge, service, loop = tg_ui_env

    # 1. Backend resolve_tg_target resolves username via get_peer_id or get_entity fallback.
    client_peer = SimpleNamespace(get_peer_id=AsyncMock(return_value=-100555666))
    tgs = TelegramBrowserService(MagicMock())
    resolved = asyncio.run_coroutine_threadsafe(
        tgs.resolve_tg_target(client_peer, "https://t.me/some_public_channel/456"), loop
    ).result(timeout=5)
    assert resolved == {
        "chat_id": -100555666,
        "username": "some_public_channel",
        "topic_id": None,
        "msg_id": 456,
    }

    # 2. IngestBridgeMixin.list_tg_messages_async rejects non-numeric chat_id structurally.
    emitted = []
    conn = bridge.queryResultReady.connect(lambda payload: emitted.append(payload))
    try:
        bridge.list_tg_messages_async("some_public_channel", "{}", "req_bad_cid")
        for _ in range(40):
            QCoreApplication.processEvents()
            if emitted:
                break
            threading.Event().wait(0.02)
        assert emitted
        event = emitted[-1]
        assert event["request_id"] == "req_bad_cid"
        assert event["data"]["success"] is False
        assert event["data"]["error_code"] == ErrorCode.INVALID_OPERATION
    finally:
        bridge.queryResultReady.disconnect(conn)

    # 3. MainWindow._on_workspace_telegram_link emits request_telegram_link_jump for public username URLs.
    fake_win = MagicMock()
    fake_win._browser_utility_overlay_active = True
    fake_win._next_transition_token.return_value = 1
    fake_win.tdrive_service.resolve_tg_link.return_value = {
        "chat_id": None,
        "username": "some_public_channel",
        "topic_id": None,
        "msg_id": 456,
    }
    fake_win._transition_veil = None
    fake_win.browser_workspace = None
    fake_win._grab_browser_canvas_pixmap.return_value = None
    fake_win.web_view = MagicMock()
    fake_win.web_view.page.return_value = None
    MainWindow._on_workspace_telegram_link(fake_win, "https://t.me/some_public_channel/456")
    fake_win.bridge.request_telegram_link_jump.assert_called_once_with("https://t.me/some_public_channel/456")

    # 4. TelegramBrowser.jumpFromLink calls jumpToMessage with resolved numeric chat_id.
    env.eval(
        """(() => {
            window.__jumpCalls = [];
            window.__jumpDone = false;
            const origResolve = ApiService.resolveTgLink;
            const origJump = TelegramBrowser.jumpToMessage;
            ApiService.resolveTgLink = async () => ({
                success: true,
                target: { chat_id: -100555666, username: 'some_public_channel', msg_id: 456, topic_id: null },
            });
            TelegramBrowser.jumpToMessage = async (cid, mid, tid) => {
                window.__jumpCalls.push({ cid, mid, tid });
            };
            TelegramBrowser.jumpFromLink('https://t.me/some_public_channel/456').then(() => {
                ApiService.resolveTgLink = origResolve;
                TelegramBrowser.jumpToMessage = origJump;
                window.__jumpDone = true;
            });
        })()"""
    )
    for _ in range(30):
        QCoreApplication.processEvents()
        if env.eval("window.__jumpDone === true"):
            break
    jump_calls = env.eval_json("window.__jumpCalls")
    assert jump_calls == [{"cid": -100555666, "mid": 456, "tid": None}]


def test_tg_browser_pagination_single_chat_selection_and_local_mode(tg_ui_env):
    env, _bridge, _service, _loop = tg_ui_env
    res = env.eval_json(
        """(() => {
            const origList = ApiService.listTgMessages;
            const origEnqueue = ApiService.enqueueTelegramIngest;
            const listCalls = [];
            const enqueueCalls = [];
            ApiService.listTgMessages = async (chatId, opts) => {
                listCalls.push({ chatId, opts });
                if (opts.offset_id === 0) {
                    return {
                        success: true,
                        messages: [{ msg_id: 20, chat_id: Number(chatId), media_type: 'video', file_name: 'a.mp4', file_size: 100 }],
                        next_offset_id: 20,
                        has_more: true,
                    };
                }
                return {
                    success: true,
                    messages: [{ msg_id: 10, chat_id: Number(chatId), media_type: 'video', file_name: 'b.mp4', file_size: 100 }],
                    next_offset_id: 10,
                    has_more: false,
                };
            };
            ApiService.enqueueTelegramIngest = async (payload) => {
                enqueueCalls.push(payload);
                return { success: true };
            };
            window.__tgAuditDone = false;
            window.__tgAuditOut = null;
            (async () => {
                await TelegramBrowser.loadMessages(-1001, null);
                const loadMoreVisible1 = !document.getElementById('tg-load-more-wrap').classList.contains('hidden');
                await TelegramBrowser.loadMoreMessages();
                const msgIdsAfterAppend = TelegramBrowser._messages.map(m => m.msg_id);
                const loadMoreVisible2 = !document.getElementById('tg-load-more-wrap').classList.contains('hidden');

                // Selecting a message and switching chats must clear _selectedMap.
                TelegramBrowser._selectedMap.set('-1001:20', TelegramBrowser._messages[0]);
                await TelegramBrowser.loadMessages(-1002, null);
                const selAfterSwitch = TelegramBrowser._selectedMap.size;

                // Local download mode toggles fields and sends mode='local' + local_dir.
                TelegramBrowser._selectedMap.set('-1002:20', { chat_id: -1002, msg_id: 20, file_name: 'a.mp4', file_size: 100 });
                const localRadio = document.querySelector('input[name="tg-ingest-mode"][value="local"]');
                localRadio.checked = true;
                TelegramBrowser.openDrawer();
                document.getElementById('tg-local-dir-input').value = 'D:/TGDownloads';
                const cloudHidden = document.getElementById('tg-cloud-folder-field').classList.contains('hidden');
                const localVisible = !document.getElementById('tg-local-dir-field').classList.contains('hidden');
                await TelegramBrowser.confirmIngest();

                // Check TransferView._getIngestMeta for mse_capture and tg_local.
                const metaLocal = TransferView._getIngestMeta({ ingestStrategy: 'tg_local', saveMode: 'local', type: 'download', stage: 'fetching' });
                const metaMseLocal = TransferView._getIngestMeta({ ingestStrategy: 'mse_capture', saveMode: 'local', type: 'download', stage: 'muxing' });
                const metaMseCloud = TransferView._getIngestMeta({ ingestStrategy: 'mse_capture', saveMode: 'cloud', type: 'upload', stage: 'muxing' });

                ApiService.listTgMessages = origList;
                ApiService.enqueueTelegramIngest = origEnqueue;
                window.__tgAuditOut = {
                    loadMoreVisible1,
                    msgIdsAfterAppend,
                    loadMoreVisible2,
                    selAfterSwitch,
                    cloudHidden,
                    localVisible,
                    enqueueCalls,
                    metaLocalStages: metaLocal.stages,
                    metaMseLocalStages: metaMseLocal.stages,
                    metaMseCloudStages: metaMseCloud.stages,
                };
                window.__tgAuditDone = true;
            })();
            return { started: true };
        })()"""
    )
    assert res["started"] is True
    for _ in range(50):
        QCoreApplication.processEvents()
        if env.eval("window.__tgAuditDone === true"):
            break
    out = env.eval_json("window.__tgAuditOut")
    assert out["loadMoreVisible1"] is True
    assert out["msgIdsAfterAppend"] == [20, 10]
    assert out["loadMoreVisible2"] is False
    assert out["selAfterSwitch"] == 0
    assert out["cloudHidden"] is True
    assert out["localVisible"] is True
    assert out["enqueueCalls"][0]["mode"] == "local"
    assert out["enqueueCalls"][0]["local_dir"] == "D:/TGDownloads"
    assert out["enqueueCalls"][0]["target_folder_id"] is None
    assert out["metaLocalStages"] == ["fetching"]
    assert out["metaMseLocalStages"] == ["muxing"]
    assert out["metaMseCloudStages"] == ["muxing", "uploading"]
