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


def test_tg_browser_timeline_chronological_order_and_grid_newest_first(tg_ui_env):
    env, _bridge, _service, _loop = tg_ui_env
    out = env.eval_json(
        """(() => {
            TelegramBrowser.init();
            TelegramBrowser.clearSelection();
            TelegramBrowser._activeChatId = -1001;
            TelegramBrowser._activeTopicId = null;
            TelegramBrowser._activeDialogMeta = { id: -1001, title: 'Order Chat', type: 'channel' };
            TelegramBrowser._mediaFilter = 'all';
            TelegramBrowser._searchQuery = '';
            TelegramBrowser._highlightMsgId = null;
            TelegramBrowser._messages = [
                { msg_id: 30, chat_id: -1001, date: 1700000300, text: 'm30' },
                { msg_id: 20, chat_id: -1001, date: 1700000200, text: 'm20' },
                { msg_id: 10, chat_id: -1001, date: 1700000100, text: 'm10' },
            ];
            TelegramBrowser._viewMode = 'timeline';
            const container = document.getElementById('tg-message-container');
            container.classList.remove('view-grid');
            container.classList.add('view-timeline');
            TelegramBrowser._renderMessages();
            const readOrder = () => Array.from(
                document.querySelectorAll('#tg-message-list [data-msg-id]')
            ).map((el) => Number(el.dataset.msgId));
            const timelineOrder = readOrder();
            TelegramBrowser.setViewMode('grid');
            const gridOrder = readOrder();
            TelegramBrowser.setViewMode('timeline');
            return { timelineOrder, gridOrder };
        })()"""
    )
    assert out["timelineOrder"] == [10, 20, 30]
    assert out["gridOrder"] == [30, 20, 10]


def test_tg_browser_missing_and_broken_thumb_renders_file_icon_fallback(tg_ui_env):
    env, _bridge, _service, _loop = tg_ui_env
    out = env.eval_json(
        """(() => {
            TelegramBrowser.init();
            TelegramBrowser.clearSelection();
            TelegramBrowser._activeChatId = -1002;
            TelegramBrowser._activeDialogMeta = { id: -1002, title: 'Docs', type: 'channel' };
            TelegramBrowser._mediaFilter = 'all';
            TelegramBrowser._highlightMsgId = null;
            TelegramBrowser._messages = [
                {
                    msg_id: 102,
                    chat_id: -1002,
                    date: 1700000100,
                    media_type: 'photo',
                    media_subtype: 'photo',
                    file_name: 'broken.jpg',
                    mime_type: 'image/jpeg',
                    thumb_url: 'http://127.0.0.1:1/nonexistent-thumb.jpg',
                    full_image_url: '',
                },
                {
                    msg_id: 101,
                    chat_id: -1002,
                    date: 1700000000,
                    media_type: 'document',
                    media_subtype: 'document',
                    file_name: 'report.pdf',
                    mime_type: 'application/pdf',
                    file_size: 1234,
                    thumb_url: '',
                    full_image_url: '',
                },
            ];
            TelegramBrowser._viewMode = 'timeline';
            const container = document.getElementById('tg-message-container');
            container.classList.remove('view-grid');
            container.classList.add('view-timeline');
            TelegramBrowser._renderMessages();

            const docCard = document.querySelector('#tg-message-list [data-msg-id="101"]');
            const docIcons = docCard.querySelectorAll('.tg-file-icon-tile').length;
            const docImgs = docCard.querySelectorAll('img').length;

            const photoCard = document.querySelector('#tg-message-list [data-msg-id="102"]');
            const img = photoCard.querySelector('img');
            const photoImgBefore = Boolean(img);
            if (img) img.dispatchEvent(new Event('error'));
            const photoImgAfter = Boolean(photoCard.querySelector('img'));
            const photoFallbackIcons = photoCard.querySelectorAll('.tg-file-icon-tile').length;
            return { docIcons, docImgs, photoImgBefore, photoImgAfter, photoFallbackIcons };
        })()"""
    )
    assert out["docIcons"] >= 1
    assert out["docImgs"] == 0
    assert out["photoImgBefore"] is True
    assert out["photoImgAfter"] is False
    assert out["photoFallbackIcons"] >= 1


def test_tg_browser_avatar_fallback_dialog_tabs_and_rich_bubbles(tg_ui_env):
    env, _bridge, _service, _loop = tg_ui_env
    out = env.eval_json(
        """(() => {
            TelegramBrowser.init();
            TelegramBrowser.clearSelection();
            window.__tgXss = 0;
            TelegramBrowser._dialogs = [
                { id: -1001, title: 'News', type: 'channel', unread_count: 2, pinned: true },
                { id: -1002, title: 'Devs', type: 'supergroup', unread_count: 0 },
                {
                    id: -1003,
                    title: 'Alice Smith',
                    type: 'private',
                    avatar_url: 'http://127.0.0.1:1/missing-avatar.jpg',
                },
            ];
            const tabAll = document.querySelector('#page-telegram [data-tg-dialog-filter="all"]');
            tabAll.click();
            const allCount = document.querySelectorAll('#tg-dialog-list .tg-dialog-item').length;

            const aliceItem = document.querySelector('#tg-dialog-list .tg-dialog-item[data-chat-id="-1003"]');
            const avatarImg = aliceItem ? aliceItem.querySelector('img') : null;
            const avatarImgBefore = Boolean(avatarImg);
            if (avatarImg) avatarImg.dispatchEvent(new Event('error'));
            const avatarInitials = aliceItem?.querySelector('.tg-avatar-initials')?.textContent || '';

            document.querySelector('#page-telegram [data-tg-dialog-filter="group"]').click();
            const groupTitles = Array.from(document.querySelectorAll('#tg-dialog-list .tg-dialog-title'))
                .map((el) => el.textContent);
            document.querySelector('#page-telegram [data-tg-dialog-filter="channel"]').click();
            const channelTitles = Array.from(document.querySelectorAll('#tg-dialog-list .tg-dialog-title'))
                .map((el) => el.textContent);
            document.querySelector('#page-telegram [data-tg-dialog-filter="private"]').click();
            const privateTitles = Array.from(document.querySelectorAll('#tg-dialog-list .tg-dialog-title'))
                .map((el) => el.textContent);
            tabAll.click();

            TelegramBrowser._activeChatId = -1001;
            TelegramBrowser._activeDialogMeta = TelegramBrowser._dialogs[0];
            TelegramBrowser._mediaFilter = 'all';
            TelegramBrowser._highlightMsgId = null;
            const rawHtmlText = '<b>bold</b><img src=x onerror="window.__tgXss=1">';
            TelegramBrowser._messages = [
                {
                    msg_id: 211,
                    chat_id: -1001,
                    date: 1700000100,
                    media_type: 'photo',
                    media_subtype: 'photo',
                    grouped_id: '9001',
                    file_name: 'b.jpg',
                    thumb_url: '',
                },
                {
                    msg_id: 210,
                    chat_id: -1001,
                    date: 1700000100,
                    media_type: 'photo',
                    media_subtype: 'photo',
                    grouped_id: '9001',
                    file_name: 'a.jpg',
                    thumb_url: '',
                },
                {
                    msg_id: 206,
                    chat_id: -1001,
                    date: 1700000050,
                    media_subtype: 'webpage',
                    webpage: {
                        url: 'https://example.com',
                        site_name: 'Example',
                        title: 'Example Link',
                        description: 'Desc',
                    },
                },
                {
                    msg_id: 205,
                    chat_id: -1001,
                    date: 1700000040,
                    media_subtype: 'poll',
                    poll: {
                        question: 'Best?',
                        closed: false,
                        quiz: false,
                        total_voters: 4,
                        options: [
                            { text: 'A', voters: 3, percent: 75 },
                            { text: 'B', voters: 1, percent: 25 },
                        ],
                    },
                },
                {
                    msg_id: 204,
                    chat_id: -1001,
                    date: 1700000030,
                    text: 'Reply',
                    reply_to_msg_id: 203,
                    reply_preview: { msg_id: 203, sender_name: 'Bob', text: 'Original' },
                },
                {
                    msg_id: 203,
                    chat_id: -1001,
                    date: 1700000020,
                    text: rawHtmlText,
                },
            ];
            TelegramBrowser._viewMode = 'timeline';
            const container = document.getElementById('tg-message-container');
            container.classList.remove('view-grid');
            container.classList.add('view-timeline');
            TelegramBrowser._renderMessages();

            const albumGrid = document.querySelector('#tg-message-list .tg-album-grid');
            const albumCountAttr = albumGrid?.dataset.count || '';
            const albumTiles = document.querySelectorAll('#tg-message-list .tg-album-tile').length;
            const replyQuote = document.querySelector('#tg-message-list [data-msg-id="204"] .tg-reply-quote');
            const replyName = replyQuote?.querySelector('.tg-reply-quote-name')?.textContent || '';
            const replyText = replyQuote?.querySelector('.tg-reply-quote-text')?.textContent || '';
            const pollCard = document.querySelector('#tg-message-list [data-msg-id="205"] .tg-poll-card');
            const pollQuestion = pollCard?.querySelector('.tg-poll-question')?.textContent || '';
            const pollOptions = pollCard ? pollCard.querySelectorAll('.tg-poll-option').length : 0;
            const pollFillWidth = pollCard?.querySelector('.tg-poll-bar-fill')?.style.width || '';
            const pollTotal = pollCard?.querySelector('.tg-poll-total')?.textContent || '';
            const webpageCard = document.querySelector('#tg-message-list [data-msg-id="206"] .tg-webpage-card');
            const webpageTitle = webpageCard?.querySelector('.tg-webpage-title')?.textContent || '';
            const bubbleText = document.querySelector('#tg-message-list [data-msg-id="203"] .tg-bubble-text');
            return {
                allCount,
                avatarImgBefore,
                avatarInitials,
                groupTitles,
                channelTitles,
                privateTitles,
                albumCountAttr,
                albumTiles,
                replyName,
                replyText,
                pollQuestion,
                pollOptions,
                pollFillWidth,
                pollTotal,
                webpageTitle,
                rawTextMatched: bubbleText?.textContent === rawHtmlText,
                injectedChildCount: bubbleText ? bubbleText.querySelectorAll('b,img').length : -1,
                xssValue: window.__tgXss,
            };
        })()"""
    )
    assert out["allCount"] == 3
    assert out["avatarImgBefore"] is True
    assert out["avatarInitials"] == "AS"
    assert out["groupTitles"] == ["Devs"]
    assert out["channelTitles"] == ["News"]
    assert out["privateTitles"] == ["Alice Smith"]
    assert out["albumCountAttr"] == "2"
    assert out["albumTiles"] == 2
    assert out["replyName"] == "Bob"
    assert out["replyText"] == "Original"
    assert out["pollQuestion"] == "Best?"
    assert out["pollOptions"] == 2
    assert out["pollFillWidth"] == "75%"
    assert "4" in out["pollTotal"]
    assert out["webpageTitle"] == "Example Link"
    assert out["rawTextMatched"] is True
    assert out["injectedChildCount"] == 0
    assert out["xssValue"] == 0


def test_tg_browser_smart_multiselect_ctrl_and_shift_range(tg_ui_env):
    env, _bridge, _service, _loop = tg_ui_env
    out = env.eval_json(
        """(() => {
            TelegramBrowser.init();
            TelegramBrowser.clearSelection();
            TelegramBrowser._activeChatId = -1003;
            TelegramBrowser._activeDialogMeta = { id: -1003, title: 'Media Chat', type: 'channel' };
            TelegramBrowser._mediaFilter = 'all';
            TelegramBrowser._highlightMsgId = null;
            TelegramBrowser._messages = [
                { msg_id: 404, chat_id: -1003, date: 1700000400, media_type: 'photo', media_subtype: 'photo', file_name: 'd.jpg', thumb_url: '' },
                { msg_id: 403, chat_id: -1003, date: 1700000300, media_type: 'photo', media_subtype: 'photo', grouped_id: '777', file_name: 'c.jpg', thumb_url: '' },
                { msg_id: 402, chat_id: -1003, date: 1700000200, media_type: 'photo', media_subtype: 'photo', grouped_id: '777', file_name: 'b.jpg', thumb_url: '' },
                { msg_id: 401, chat_id: -1003, date: 1700000100, media_type: 'photo', media_subtype: 'photo', file_name: 'a.jpg', thumb_url: '' },
                { msg_id: 400, chat_id: -1003, date: 1700000000, text: 'plain text' },
            ];
            TelegramBrowser._viewMode = 'timeline';
            const container = document.getElementById('tg-message-container');
            container.classList.remove('view-grid');
            container.classList.add('view-timeline');
            TelegramBrowser._renderMessages();

            const card = (id) => document.querySelector(
                `#tg-message-list .tg-msg-card[data-msg-id="${id}"]`
            );
            const ctrlClick = (node) => node.dispatchEvent(new MouseEvent(
                'click', { bubbles: true, cancelable: true, ctrlKey: true }
            ));
            const shiftClick = (node) => node.dispatchEvent(new MouseEvent(
                'click', { bubbles: true, cancelable: true, shiftKey: true }
            ));
            const selectedKeys = () => Array.from(TelegramBrowser._selectedMap.keys()).sort();
            const listEl = document.getElementById('tg-message-list');
            const label = document.getElementById('tg-selected-count');

            const orderKeys = TelegramBrowser._selectableOrder.map((e) => e.key);

            ctrlClick(card(401));
            const afterCtrl = {
                keys: selectedKeys(),
                selectedClass: card(401).classList.contains('selected'),
                isSelecting: listEl.classList.contains('is-selecting'),
                countText: label.textContent,
            };

            shiftClick(card(404));
            const afterShift = {
                keys: selectedKeys(),
                selectedCards: listEl.querySelectorAll('.tg-msg-card.selected').length,
                allChecked: Array.from(listEl.querySelectorAll('.tg-msg-check')).every((c) => c.checked),
                isSelecting: listEl.classList.contains('is-selecting'),
                countText: label.textContent,
            };

            ctrlClick(card(402));
            const afterAlbumToggle = {
                keys: selectedKeys(),
                selected402: card(402).classList.contains('selected'),
                checked402: card(402).querySelector('.tg-msg-check').checked,
                isSelecting: listEl.classList.contains('is-selecting'),
                countText: label.textContent,
            };

            ctrlClick(card(400));
            const keysAfterTextCtrl = selectedKeys();

            document.getElementById('tg-dock-clear-btn').click();
            const afterClear = {
                size: TelegramBrowser._selectedMap.size,
                isSelecting: listEl.classList.contains('is-selecting'),
                selectedCards: listEl.querySelectorAll('.tg-msg-card.selected').length,
                checked: listEl.querySelectorAll('.tg-msg-check:checked').length,
            };

            document.getElementById('tg-select-all-btn').click();
            const afterSelectAll = {
                keys: selectedKeys(),
                isSelecting: listEl.classList.contains('is-selecting'),
                countText: label.textContent,
            };
            document.getElementById('tg-select-all-btn').click();
            const afterDeselectAll = {
                size: TelegramBrowser._selectedMap.size,
                isSelecting: listEl.classList.contains('is-selecting'),
            };

            return {
                orderKeys,
                afterCtrl,
                afterShift,
                afterAlbumToggle,
                keysAfterTextCtrl,
                afterClear,
                afterSelectAll,
                afterDeselectAll,
            };
        })()"""
    )
    assert out["orderKeys"] == ["-1003:401", "-1003:402", "-1003:403", "-1003:404"]
    assert out["afterCtrl"]["keys"] == ["-1003:401"]
    assert out["afterCtrl"]["selectedClass"] is True
    assert out["afterCtrl"]["isSelecting"] is True
    assert "1" in out["afterCtrl"]["countText"]
    assert out["afterShift"]["keys"] == ["-1003:401", "-1003:402", "-1003:403", "-1003:404"]
    assert out["afterShift"]["selectedCards"] == 4
    assert out["afterShift"]["allChecked"] is True
    assert out["afterShift"]["isSelecting"] is True
    assert "4" in out["afterShift"]["countText"]
    assert out["afterAlbumToggle"]["keys"] == ["-1003:401", "-1003:403", "-1003:404"]
    assert out["afterAlbumToggle"]["selected402"] is False
    assert out["afterAlbumToggle"]["checked402"] is False
    assert out["afterAlbumToggle"]["isSelecting"] is True
    assert "3" in out["afterAlbumToggle"]["countText"]
    assert out["keysAfterTextCtrl"] == ["-1003:401", "-1003:403", "-1003:404"]
    assert out["afterClear"] == {
        "size": 0, "isSelecting": False, "selectedCards": 0, "checked": 0
    }
    assert out["afterSelectAll"]["keys"] == ["-1003:401", "-1003:402", "-1003:403", "-1003:404"]
    assert out["afterSelectAll"]["isSelecting"] is True
    assert "4" in out["afterSelectAll"]["countText"]
    assert out["afterDeselectAll"] == {"size": 0, "isSelecting": False}


def test_tg_browser_photo_lightbox_and_inline_audio_state(tg_ui_env):
    env, _bridge, _service, _loop = tg_ui_env
    out = env.eval_json(
        """(() => {
            TelegramBrowser.init();
            TelegramBrowser.clearSelection();
            TelegramMediaViewer.stopAudio();
            TelegramBrowser._activeChatId = -1004;
            TelegramBrowser._activeDialogMeta = { id: -1004, title: 'Media', type: 'channel' };
            TelegramBrowser._mediaFilter = 'all';
            TelegramBrowser._highlightMsgId = null;
            TelegramBrowser._messages = [
                {
                    msg_id: 504, chat_id: -1004, date: 1700000400, media_type: 'audio',
                    media_subtype: 'voice', file_name: 'voice.ogg', mime_type: 'audio/ogg',
                    duration_sec: 30, file_size: 111, preview_url: 'http://127.0.0.1:1/voice.ogg',
                },
                {
                    msg_id: 503, chat_id: -1004, date: 1700000300, media_type: 'audio',
                    media_subtype: 'audio', file_name: 'song.mp3', mime_type: 'audio/mpeg',
                    duration_sec: 120, file_size: 2048, preview_url: 'http://127.0.0.1:1/song.mp3',
                    audio_title: 'My Song', audio_performer: 'Artist',
                },
                {
                    msg_id: 502, chat_id: -1004, date: 1700000200, media_type: 'photo',
                    media_subtype: 'photo', file_name: 'p2.jpg', thumb_url: '', full_image_url: '',
                },
                {
                    msg_id: 501, chat_id: -1004, date: 1700000100, media_type: 'photo',
                    media_subtype: 'photo', file_name: 'p1.jpg', thumb_url: '', full_image_url: '',
                },
            ];
            TelegramBrowser._viewMode = 'timeline';
            const container = document.getElementById('tg-message-container');
            container.classList.remove('view-grid');
            container.classList.add('view-timeline');
            TelegramBrowser._renderMessages();

            const lightbox = document.getElementById('tg-photo-lightbox');
            const photo = document.querySelector('#tg-message-list [data-msg-id="501"] .tg-media-photo');
            photo.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true }));
            const opened = !lightbox.classList.contains('hidden');
            const caption1 = document.getElementById('tg-lightbox-caption').textContent;
            const prevDisabled1 = document.getElementById('tg-lightbox-prev-btn').disabled;
            const nextDisabled1 = document.getElementById('tg-lightbox-next-btn').disabled;
            const photoOrder = TelegramBrowser._photoItems.map((p) => p.msg_id);

            document.getElementById('tg-lightbox-next-btn').click();
            const caption2 = document.getElementById('tg-lightbox-caption').textContent;
            const prevDisabled2 = document.getElementById('tg-lightbox-prev-btn').disabled;
            const nextDisabled2 = document.getElementById('tg-lightbox-next-btn').disabled;
            document.getElementById('tg-lightbox-zoom-btn').click();
            const zoomed = document.getElementById('tg-lightbox-img').classList.contains('is-zoomed');
            document.getElementById('tg-lightbox-close-btn').click();
            const closed = lightbox.classList.contains('hidden');

            const audioCard = document.querySelector('#tg-message-list [data-msg-id="503"] .tg-audio-card');
            const audioTitle = audioCard?.querySelector('.tg-audio-title')?.textContent || '';
            const audioSubtitle = audioCard?.querySelector('.tg-audio-subtitle')?.textContent || '';
            const audioTimeInitial = audioCard?.querySelector('.tg-audio-time')?.textContent || '';
            const voiceCard = document.querySelector('#tg-message-list [data-msg-id="504"] .tg-audio-card');
            const voiceBars = voiceCard ? voiceCard.querySelectorAll('.tg-voice-wave-bar').length : 0;
            const hasTracks = Boolean(audioCard?.querySelector('.tg-audio-track'))
                && Boolean(voiceCard?.querySelector('.tg-audio-track'));

            const origAudio = window.Audio;
            let outAudio = {};
            window.__tgAudioPlays = 0;
            window.__tgAudioPauses = 0;
            let lastStub = null;
            try {
                window.Audio = function(url) {
                    const listeners = {};
                    const stub = {
                        src: url || '',
                        paused: true,
                        currentTime: 0,
                        duration: 120,
                        addEventListener(ev, fn) {
                            (listeners[ev] = listeners[ev] || []).push(fn);
                        },
                        emit(ev) {
                            (listeners[ev] || []).forEach((fn) => fn());
                        },
                        play() {
                            stub.paused = false;
                            window.__tgAudioPlays += 1;
                            return Promise.resolve();
                        },
                        pause() {
                            stub.paused = true;
                            window.__tgAudioPauses += 1;
                        },
                    };
                    lastStub = stub;
                    return stub;
                };
                const playBtn = audioCard.querySelector('.tg-audio-play-btn');
                playBtn.click();
                const iconAfterPlay = playBtn.querySelector('i').className;
                const activeKey = TelegramMediaViewer._activeKey;
                if (lastStub) {
                    lastStub.currentTime = 60;
                    lastStub.emit('timeupdate');
                }
                const fillWidth = audioCard.querySelector('.tg-audio-fill').style.width;
                const timeAfterTick = audioCard.querySelector('.tg-audio-time').textContent;
                playBtn.click();
                const iconAfterPause = playBtn.querySelector('i').className;
                outAudio = {
                    iconAfterPlay,
                    activeKey,
                    fillWidth,
                    timeAfterTick,
                    iconAfterPause,
                    plays: window.__tgAudioPlays,
                    pauses: window.__tgAudioPauses,
                };
            } finally {
                TelegramMediaViewer.stopAudio();
                window.Audio = origAudio;
            }

            return {
                opened,
                caption1,
                prevDisabled1,
                nextDisabled1,
                photoOrder,
                caption2,
                prevDisabled2,
                nextDisabled2,
                zoomed,
                closed,
                audioTitle,
                audioSubtitle,
                audioTimeInitial,
                voiceBars,
                hasTracks,
                outAudio,
            };
        })()"""
    )
    assert out["opened"] is True
    assert out["caption1"] == "p1.jpg · 1 / 2"
    assert out["prevDisabled1"] is True
    assert out["nextDisabled1"] is False
    assert out["photoOrder"] == [501, 502]
    assert out["caption2"] == "p2.jpg · 2 / 2"
    assert out["prevDisabled2"] is False
    assert out["nextDisabled2"] is True
    assert out["zoomed"] is True
    assert out["closed"] is True
    assert out["audioTitle"] == "My Song"
    assert out["audioSubtitle"] == "Artist"
    assert out["audioTimeInitial"] == "0:00 / 2:00"
    assert out["voiceBars"] > 0
    assert out["hasTracks"] is True
    assert out["outAudio"]["iconAfterPlay"] == "fas fa-pause"
    assert out["outAudio"]["activeKey"] == "-1004:503"
    assert out["outAudio"]["fillWidth"] == "50%"
    assert out["outAudio"]["timeAfterTick"] == "1:00 / 2:00"
    assert out["outAudio"]["iconAfterPause"] == "fas fa-play"
    assert out["outAudio"]["plays"] == 1
    assert out["outAudio"]["pauses"] >= 1


def test_tg_browser_audit_fixes_tooltips_voice_track_and_grid_clicks(tg_ui_env):
    env, _bridge, _service, _loop = tg_ui_env
    out = env.eval_json(
        """(() => {
            TelegramBrowser.init();
            TelegramBrowser.clearSelection();
            const i18nTitleCount = document.querySelectorAll('#page-telegram [data-i18n-title]').length;
            const i18nTooltipCount = document.querySelectorAll('#page-telegram [data-i18n-tooltip]').length;

            TelegramBrowser._activeChatId = -1005;
            TelegramBrowser._activeTopicId = null;
            TelegramBrowser._activeDialogMeta = { id: -1005, title: 'Audit Chat', type: 'channel' };
            TelegramBrowser._mediaFilter = 'all';
            TelegramBrowser._searchQuery = '';
            TelegramBrowser._highlightMsgId = null;
            TelegramBrowser._messages = [
                {
                    msg_id: 603, chat_id: -1005, date: 1700000300, media_type: 'audio',
                    media_subtype: 'voice', file_name: 'voice.ogg', mime_type: 'audio/ogg',
                    duration_sec: 30, file_size: 111, preview_url: 'http://127.0.0.1:1/voice.ogg',
                },
                {
                    msg_id: 602, chat_id: -1005, date: 1700000200, media_type: 'audio',
                    media_subtype: 'audio', file_name: 'song.mp3', mime_type: 'audio/mpeg',
                    duration_sec: 120, file_size: 2048, preview_url: 'http://127.0.0.1:1/song.mp3',
                    audio_title: 'My Song', audio_performer: 'Artist',
                },
            ];
            TelegramBrowser._viewMode = 'timeline';
            const container = document.getElementById('tg-message-container');
            container.classList.remove('view-grid');
            container.classList.add('view-timeline');
            TelegramBrowser._renderMessages();

            const voiceTrack = document.querySelector(
                '#tg-message-list [data-msg-id="603"] .tg-audio-track'
            );
            const audioTrack = document.querySelector(
                '#tg-message-list [data-msg-id="602"] .tg-audio-track'
            );
            const voiceState = {
                isVoiceClass: Boolean(voiceTrack && voiceTrack.classList.contains('is-voice')),
                fillCount: voiceTrack ? voiceTrack.querySelectorAll('.tg-audio-fill').length : -1,
            };
            const audioState = {
                isVoiceClass: Boolean(audioTrack && audioTrack.classList.contains('is-voice')),
                fillCount: audioTrack ? audioTrack.querySelectorAll('.tg-audio-fill').length : -1,
            };

            // Grid click audit: a non-image document must not trigger video playback.
            TelegramBrowser._activeChatId = -1006;
            TelegramBrowser._activeDialogMeta = { id: -1006, title: 'Grid Chat', type: 'channel' };
            TelegramBrowser._messages = [
                {
                    msg_id: 612, chat_id: -1006, date: 1700000200, media_type: 'video',
                    media_subtype: 'video', file_name: 'clip.mp4', mime_type: 'video/mp4',
                    file_size: 4096, preview_url: 'http://127.0.0.1:1/clip.mp4',
                },
                {
                    msg_id: 611, chat_id: -1006, date: 1700000100, media_type: 'document',
                    media_subtype: 'document', file_name: 'report.pdf',
                    mime_type: 'application/pdf', file_size: 2048, thumb_url: '',
                },
            ];
            const playCalls = [];
            const origPlayTgPreviewVideo = ApiService.playTgPreviewVideo;
            ApiService.playTgPreviewVideo = (...args) => { playCalls.push(args); };
            TelegramBrowser.setViewMode('grid');
            const docCard = document.querySelector('#tg-message-list .tg-grid-card[data-msg-id="611"]');
            docCard.click();
            const callsAfterDoc = playCalls.length;
            const videoCard = document.querySelector('#tg-message-list .tg-grid-card[data-msg-id="612"]');
            videoCard.click();
            const videoCalls = playCalls.slice();
            ApiService.playTgPreviewVideo = origPlayTgPreviewVideo;

            return {
                i18nTitleCount,
                i18nTooltipCount,
                voiceState,
                audioState,
                callsAfterDoc,
                videoCalls,
                selectedSizeAfterDocClick: TelegramBrowser._selectedMap.size,
            };
        })()"""
    )
    assert out["i18nTitleCount"] == 0
    assert out["i18nTooltipCount"] >= 8
    assert out["voiceState"] == {"isVoiceClass": True, "fillCount": 0}
    assert out["audioState"] == {"isVoiceClass": False, "fillCount": 1}
    assert out["callsAfterDoc"] == 0
    assert out["videoCalls"] == [["-1006", 612, "clip.mp4"]]


def test_tg_browser_page_visibility_stops_audio_and_closes_lightbox(tg_ui_env):
    env, _bridge, _service, _loop = tg_ui_env
    pre = env.eval_json(
        """(() => {
            TelegramBrowser.init();
            TelegramBrowser.clearSelection();
            TelegramMediaViewer.stopAudio();
            const pageEl = document.getElementById('page-telegram');
            pageEl.classList.remove('hidden');
            TelegramBrowser._activeChatId = -1007;
            TelegramBrowser._activeTopicId = null;
            TelegramBrowser._activeDialogMeta = { id: -1007, title: 'Visibility Chat', type: 'channel' };
            TelegramBrowser._mediaFilter = 'all';
            TelegramBrowser._searchQuery = '';
            TelegramBrowser._highlightMsgId = null;
            TelegramBrowser._messages = [
                {
                    msg_id: 702, chat_id: -1007, date: 1700000100, media_type: 'photo',
                    media_subtype: 'photo', file_name: 'p.jpg', thumb_url: '', full_image_url: '',
                },
                {
                    msg_id: 701, chat_id: -1007, date: 1700000200, media_type: 'audio',
                    media_subtype: 'audio', file_name: 'song.mp3', mime_type: 'audio/mpeg',
                    duration_sec: 120, file_size: 2048, preview_url: 'http://127.0.0.1:1/song.mp3',
                    audio_title: 'Song',
                },
            ];
            TelegramBrowser._viewMode = 'timeline';
            const container = document.getElementById('tg-message-container');
            container.classList.remove('view-grid');
            container.classList.add('view-timeline');
            TelegramBrowser._renderMessages();

            window.__tgOrigAudio = window.Audio;
            window.Audio = function(url) {
                return {
                    src: url || '',
                    paused: true,
                    currentTime: 0,
                    duration: 120,
                    addEventListener() {},
                    play() { this.paused = false; return Promise.resolve(); },
                    pause() { this.paused = true; },
                };
            };
            document.querySelector('#tg-message-list [data-msg-id="701"] .tg-audio-play-btn').click();
            document.querySelector('#tg-message-list [data-msg-id="702"] .tg-media-photo').click();
            const lightbox = document.getElementById('tg-photo-lightbox');
            const before = {
                activeKey: TelegramMediaViewer._activeKey,
                hasAudioEl: Boolean(TelegramMediaViewer._audioEl),
                lightboxOpen: !lightbox.classList.contains('hidden'),
            };
            pageEl.classList.add('hidden');
            return before;
        })()"""
    )
    try:
        assert pre["activeKey"] == "-1007:701"
        assert pre["hasAudioEl"] is True
        assert pre["lightboxOpen"] is True

        post = {}
        for _ in range(30):
            QCoreApplication.processEvents()
            post = env.eval_json(
                """(() => {
                    const lightbox = document.getElementById('tg-photo-lightbox');
                    return {
                        activeKey: TelegramMediaViewer._activeKey,
                        audioElNull: TelegramMediaViewer._audioEl === null,
                        lightboxHidden: lightbox.classList.contains('hidden'),
                    };
                })()"""
            )
            if post["activeKey"] is None and post["lightboxHidden"]:
                break
        assert post["activeKey"] is None
        assert post["audioElNull"] is True
        assert post["lightboxHidden"] is True
    finally:
        env.eval(
            """(() => {
                TelegramMediaViewer.stopAudio();
                TelegramMediaViewer.closeLightbox();
                if (window.__tgOrigAudio) {
                    window.Audio = window.__tgOrigAudio;
                    delete window.__tgOrigAudio;
                }
                document.getElementById('page-telegram').classList.add('hidden');
                return true;
            })()"""
        )
