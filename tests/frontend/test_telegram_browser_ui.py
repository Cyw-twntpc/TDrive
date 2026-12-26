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
    assert out["afterClear"] == {"size": 0, "isSelecting": False, "selectedCards": 0, "checked": 0}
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
                    media_subtype: 'photo', file_name: 'p2.jpg',
                    thumb_url: 'data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=',
                    full_image_url: '',
                },
                {
                    msg_id: 501, chat_id: -1004, date: 1700000100, media_type: 'photo',
                    media_subtype: 'photo', file_name: 'p1.jpg',
                    thumb_url: 'data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=',
                    full_image_url: '',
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
                    media_subtype: 'photo', file_name: 'p.jpg',
                    thumb_url: 'data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=',
                    full_image_url: '',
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


def test_tg_browser_text_selection_css_modes(tg_ui_env):
    env, _bridge, _service, _loop = tg_ui_env
    out = env.eval_json(
        """(() => {
            TelegramBrowser.init();
            TelegramBrowser.clearSelection();
            TelegramBrowser._activeChatId = -3011;
            TelegramBrowser._activeDialogMeta = { id: -3011, title: 'Text Chat', type: 'channel' };
            TelegramBrowser._mediaFilter = 'all';
            TelegramBrowser._searchQuery = '';
            TelegramBrowser._highlightMsgId = null;
            TelegramBrowser._messages = [
                { msg_id: 801, chat_id: -3011, date: 1700000100, text: 'selectable text' },
                { msg_id: 802, chat_id: -3011, date: 1700000200, media_type: 'photo', media_subtype: 'photo', file_name: 'p.jpg', thumb_url: '' },
            ];
            TelegramBrowser._viewMode = 'timeline';
            const container = document.getElementById('tg-message-container');
            container.classList.remove('view-grid');
            container.classList.add('view-timeline');
            TelegramBrowser._renderMessages();
            const textEl = document.querySelector('#tg-message-list [data-msg-id="801"] .tg-bubble-text');
            const listEl = document.getElementById('tg-message-list');
            const readUserSelect = () => {
                const cs = getComputedStyle(textEl);
                return cs.userSelect || cs.webkitUserSelect || '';
            };
            const normal = readUserSelect();
            listEl.classList.add('is-selecting');
            const selecting = readUserSelect();
            listEl.classList.remove('is-selecting');
            return { normal, selecting };
        })()"""
    )
    assert out["normal"] == "text"
    assert out["selecting"] == "none"


def test_tg_browser_linkify_and_webpage_order_non_expandable(tg_ui_env):
    env, _bridge, _service, _loop = tg_ui_env
    out = env.eval_json(
        """(() => {
            TelegramBrowser.init();
            TelegramBrowser.clearSelection();
            TelegramMediaViewer.closeLightbox();
            const webCalls = [];
            const jumpCalls = [];
            const origOpen = ApiService.openWebBrowserWorkspace;
            const origJump = TelegramBrowser.jumpFromLink;
            try {
                ApiService.openWebBrowserWorkspace = (url) => { webCalls.push(url); };
                TelegramBrowser.jumpFromLink = async (url) => { jumpCalls.push(url); };
                TelegramBrowser._activeChatId = -3012;
                TelegramBrowser._activeDialogMeta = { id: -3012, title: 'Links', type: 'channel' };
                TelegramBrowser._mediaFilter = 'all';
                TelegramBrowser._searchQuery = '';
                TelegramBrowser._highlightMsgId = null;
                TelegramBrowser._messages = [{
                    msg_id: 810, chat_id: -3012, date: 1700000100,
                    text: 'Visit https://example.com/a and https://t.me/chan/1 now',
                    media_subtype: 'webpage',
                    webpage: {
                        url: 'https://example.com/a',
                        site_name: 'Example Site',
                        title: 'Example Title',
                        description: 'Example description',
                    },
                }];
                TelegramBrowser._viewMode = 'timeline';
                const container = document.getElementById('tg-message-container');
                container.classList.remove('view-grid');
                container.classList.add('view-timeline');
                TelegramBrowser._renderMessages();

                const bubble = document.querySelector('#tg-message-list .tg-bubble[data-msg-id="810"]');
                const links = Array.from(bubble.querySelectorAll('a.tg-msg-link'));
                const linkHrefs = links.map((a) => a.dataset.href);
                links[0].click();
                links[1].click();
                const linkCount = links.length;

                const textEl = bubble.querySelector('.tg-bubble-text');
                const webpageEl = bubble.querySelector('.tg-webpage-card');
                const children = Array.from(bubble.children);
                const textIdx = children.indexOf(textEl);
                const webpageIdx = children.indexOf(webpageEl);
                const lightbox = document.getElementById('tg-photo-lightbox');
                const hiddenBefore = lightbox.classList.contains('hidden');
                webpageEl.click();
                const hiddenAfter = lightbox.classList.contains('hidden');
                return {
                    linkCount,
                    linkHrefs,
                    webCalls,
                    jumpCalls,
                    textIdx,
                    webpageIdx,
                    webpageBelowText: webpageIdx > textIdx && textIdx >= 0,
                    hiddenBefore,
                    hiddenAfter,
                };
            } finally {
                ApiService.openWebBrowserWorkspace = origOpen;
                TelegramBrowser.jumpFromLink = origJump;
            }
        })()"""
    )
    assert out["linkCount"] == 2
    assert out["linkHrefs"] == ["https://example.com/a", "https://t.me/chan/1"]
    assert out["webCalls"] == ["https://example.com/a"]
    assert out["jumpCalls"] == ["https://t.me/chan/1"]
    assert out["webpageBelowText"] is True
    assert out["hiddenBefore"] is True
    assert out["hiddenAfter"] is True


def test_tg_browser_missing_and_broken_thumb_fallback_cards(tg_ui_env):
    env, _bridge, _service, _loop = tg_ui_env
    out = env.eval_json(
        """(() => {
            TelegramBrowser.init();
            TelegramBrowser.clearSelection();
            TelegramMediaViewer.closeLightbox();
            TelegramBrowser._activeChatId = -3013;
            TelegramBrowser._activeDialogMeta = { id: -3013, title: 'Fallbacks', type: 'channel' };
            TelegramBrowser._mediaFilter = 'all';
            TelegramBrowser._searchQuery = '';
            TelegramBrowser._highlightMsgId = null;
            TelegramBrowser._messages = [
                { msg_id: 814, chat_id: -3013, date: 1700000400, media_type: 'photo', media_subtype: 'photo', grouped_id: 'g1', file_name: 'album-b.jpg', thumb_url: '', full_image_url: '' },
                { msg_id: 813, chat_id: -3013, date: 1700000300, media_type: 'photo', media_subtype: 'photo', grouped_id: 'g1', file_name: 'album-a.jpg', thumb_url: '', full_image_url: '' },
                { msg_id: 812, chat_id: -3013, date: 1700000200, media_type: 'video', media_subtype: 'video', file_name: 'broken-video.mp4', mime_type: 'video/mp4', thumb_url: 'http://127.0.0.1:1/broken-video-thumb.jpg', full_image_url: '' },
                { msg_id: 811, chat_id: -3013, date: 1700000100, media_type: 'photo', media_subtype: 'photo', file_name: 'missing-photo.jpg', thumb_url: '', full_image_url: '' },
            ];
            TelegramBrowser._viewMode = 'timeline';
            const container = document.getElementById('tg-message-container');
            container.classList.remove('view-grid');
            container.classList.add('view-timeline');
            TelegramBrowser._renderMessages();

            const photoCard = document.querySelector('#tg-message-list [data-msg-id="811"]');
            const missingFallbackName = photoCard.querySelector('.tg-file-fallback-card .tg-file-fallback-name')?.textContent || '';
            const missingFallbackIcons = photoCard.querySelectorAll('.tg-file-icon-tile').length;

            const videoCard = document.querySelector('#tg-message-list [data-msg-id="812"]');
            const videoImg = videoCard.querySelector('.tg-media-video img');
            const videoImgBefore = Boolean(videoImg);
            if (videoImg) videoImg.dispatchEvent(new Event('error'));
            const videoImgAfter = Boolean(videoCard.querySelector('.tg-media-video img'));
            const brokenFallbackName = videoCard.querySelector('.tg-file-fallback-card .tg-file-fallback-name')?.textContent || '';

            const albumTile = document.querySelector('#tg-message-list .tg-album-tile[data-msg-id="813"]');
            const albumFallbackName = albumTile?.querySelector('.tg-file-fallback-card .tg-file-fallback-name')?.textContent || '';
            const albumFallbacks = document.querySelectorAll('#tg-message-list .tg-album-tile .tg-file-fallback-card').length;

            const lightbox = document.getElementById('tg-photo-lightbox');
            photoCard.querySelector('.tg-media-photo').click();
            const hiddenAfterPhotoClick = lightbox.classList.contains('hidden');
            albumTile.click();
            const hiddenAfterAlbumClick = lightbox.classList.contains('hidden');
            return {
                missingFallbackName,
                missingFallbackIcons,
                videoImgBefore,
                videoImgAfter,
                brokenFallbackName,
                albumFallbackName,
                albumFallbacks,
                hiddenAfterPhotoClick,
                hiddenAfterAlbumClick,
            };
        })()"""
    )
    assert out["missingFallbackName"] == "missing-photo.jpg"
    assert out["missingFallbackIcons"] >= 1
    assert out["videoImgBefore"] is True
    assert out["videoImgAfter"] is False
    assert out["brokenFallbackName"] == "broken-video.mp4"
    assert out["albumFallbackName"] == "album-a.jpg"
    assert out["albumFallbacks"] == 2
    assert out["hiddenAfterPhotoClick"] is True
    assert out["hiddenAfterAlbumClick"] is True


def test_tg_browser_unified_selection_toggle_and_long_press(tg_ui_env):
    env, _bridge, _service, _loop = tg_ui_env
    data_uri = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
    res = env.eval_json(
        f"""(() => {{
            TelegramBrowser.init();
            TelegramBrowser.clearSelection();
            TelegramMediaViewer.closeLightbox();
            TelegramBrowser._chatCache.clear();
            const playCalls = [];
            const origPlay = ApiService.playTgPreviewVideo;
            ApiService.playTgPreviewVideo = (...args) => {{ playCalls.push(args); }};
            window.__tgPlayOrig = origPlay;
            window.__tgSelectedPlayCalls = playCalls;
            TelegramBrowser._activeChatId = -3020;
            TelegramBrowser._activeDialogMeta = {{ id: -3020, title: 'Selection', type: 'channel' }};
            TelegramBrowser._mediaFilter = 'all';
            TelegramBrowser._searchQuery = '';
            TelegramBrowser._highlightMsgId = null;
            TelegramBrowser._messages = [
                {{ msg_id: 822, chat_id: -3020, date: 1700000200, media_type: 'video', media_subtype: 'video', file_name: 'v.mp4', mime_type: 'video/mp4', thumb_url: {json.dumps(data_uri)}, preview_url: 'http://127.0.0.1:1/v.mp4' }},
                {{ msg_id: 821, chat_id: -3020, date: 1700000100, media_type: 'photo', media_subtype: 'photo', file_name: 'p.jpg', thumb_url: {json.dumps(data_uri)}, full_image_url: '' }},
            ];
            TelegramBrowser._viewMode = 'timeline';
            const container = document.getElementById('tg-message-container');
            container.classList.remove('view-grid');
            container.classList.add('view-timeline');
            TelegramBrowser._renderMessages();
            window.__tgSelOut = null;
            window.__tgLpDone = false;
            (async () => {{
                try {{
                    const card = (id) => document.querySelector(`#tg-message-list .tg-msg-card[data-msg-id="${{id}}"]`);
                    const click = (node, opts = {{}}) => node.dispatchEvent(new MouseEvent(
                        'click', Object.assign({{ bubbles: true, cancelable: true }}, opts)
                    ));
                    const ctrlClick = (node) => click(node, {{ ctrlKey: true }});
                    const lightbox = () => document.getElementById('tg-photo-lightbox');
                    const photoCard = card(821);
                    const photoBox = photoCard.querySelector('.tg-media-photo');
                    const photoRow = photoCard.closest('.tg-msg-row');

                    ctrlClick(photoCard);
                    const afterCtrl = TelegramBrowser._selectedMap.size;

                    click(photoBox);
                    const afterPhotoToggle = {{
                        size: TelegramBrowser._selectedMap.size,
                        cardSelected: photoCard.classList.contains('selected'),
                        rowSelected: photoRow.classList.contains('selected'),
                        checkChecked: photoCard.querySelector('.tg-msg-check').checked,
                        rowJustDeselected: photoRow.classList.contains('just-deselected'),
                        lightboxHidden: lightbox().classList.contains('hidden'),
                        playCalls: playCalls.length,
                    }};

                    ctrlClick(photoCard);
                    const afterReselect = TelegramBrowser._selectedMap.size;

                    const videoCard = card(822);
                    const videoBox = videoCard.querySelector('.tg-media-video');
                    const videoRow = videoCard.closest('.tg-msg-row');
                    click(videoBox);
                    const afterVideoSelect = {{
                        size: TelegramBrowser._selectedMap.size,
                        playCalls: playCalls.length,
                    }};

                    click(videoBox);
                    const afterVideoDeselect = {{
                        size: TelegramBrowser._selectedMap.size,
                        cardSelected: videoCard.classList.contains('selected'),
                        rowSelected: videoRow.classList.contains('selected'),
                        checkChecked: videoCard.querySelector('.tg-msg-check').checked,
                        rowJustDeselected: videoRow.classList.contains('just-deselected'),
                        playCalls: playCalls.length,
                    }};

                    TelegramBrowser.clearSelection();
                    photoCard.dispatchEvent(new MouseEvent('pointerdown', {{
                        bubbles: true, cancelable: true, button: 0, clientX: 60, clientY: 60,
                    }}));
                    await new Promise((resolve) => setTimeout(resolve, 540));
                    const selectedSize = TelegramBrowser._selectedMap.size;
                    const hasKey = TelegramBrowser._selectedMap.has('-3020:821');
                    const datasetBeforeClick = photoCard.dataset.tgLongPressed || null;
                    click(photoCard);
                    const longPress = {{
                        selectedSize,
                        hasKey,
                        datasetBeforeClick,
                        afterClickSize: TelegramBrowser._selectedMap.size,
                        afterClickKey: TelegramBrowser._selectedMap.has('-3020:821'),
                        datasetAfterClick: photoCard.dataset.tgLongPressed || null,
                        playCalls: playCalls.length,
                    }};

                    window.__tgSelOut = {{
                        afterCtrl,
                        afterPhotoToggle,
                        afterReselect,
                        afterVideoSelect,
                        afterVideoDeselect,
                        longPress,
                    }};
                }} finally {{
                    window.__tgLpDone = true;
                }}
            }})();
            return {{ started: true }};
        }})()"""
    )
    assert res["started"] is True
    try:
        for _ in range(80):
            QCoreApplication.processEvents()
            if env.eval("window.__tgLpDone === true"):
                break
            threading.Event().wait(0.02)
        out = env.eval_json("window.__tgSelOut")
    finally:
        env.eval(
            """(() => {
                TelegramBrowser.clearSelection();
                TelegramMediaViewer.closeLightbox();
                TelegramMediaViewer.stopAudio();
                if (window.__tgPlayOrig) {
                    ApiService.playTgPreviewVideo = window.__tgPlayOrig;
                    delete window.__tgPlayOrig;
                }
                delete window.__tgSelectedPlayCalls;
                return true;
            })()"""
        )
    assert out["afterCtrl"] == 1
    assert out["afterPhotoToggle"] == {
        "size": 0,
        "cardSelected": False,
        "rowSelected": False,
        "checkChecked": False,
        "rowJustDeselected": True,
        "lightboxHidden": True,
        "playCalls": 0,
    }
    assert out["afterReselect"] == 1
    assert out["afterVideoSelect"] == {"size": 2, "playCalls": 0}
    assert out["afterVideoDeselect"] == {
        "size": 1,
        "cardSelected": False,
        "rowSelected": False,
        "checkChecked": False,
        "rowJustDeselected": True,
        "playCalls": 0,
    }
    assert out["longPress"]["selectedSize"] == 1
    assert out["longPress"]["hasKey"] is True
    assert out["longPress"]["datasetBeforeClick"] == "1"
    assert out["longPress"]["afterClickSize"] == 1
    assert out["longPress"]["afterClickKey"] is True
    assert out["longPress"]["datasetAfterClick"] in (None, "")
    assert out["longPress"]["playCalls"] == 0


def test_tg_browser_context_menu_actions_and_webpage_no_preview(tg_ui_env):
    env, _bridge, _service, _loop = tg_ui_env
    data_uri = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
    out = env.eval_json(
        f"""(() => {{
            TelegramBrowser.init();
            TelegramBrowser.clearSelection();
            ContextMenuManager.hide();
            const webCalls = [];
            const origOpen = ApiService.openWebBrowserWorkspace;
            try {{
                ApiService.openWebBrowserWorkspace = (url) => {{ webCalls.push(url); }};
                TelegramBrowser._activeChatId = -3030;
                TelegramBrowser._activeDialogMeta = {{ id: -3030, title: 'Menu', type: 'channel' }};
                TelegramBrowser._mediaFilter = 'all';
                TelegramBrowser._searchQuery = '';
                TelegramBrowser._highlightMsgId = null;
                TelegramBrowser._messages = [
                    {{
                        msg_id: 832, chat_id: -3030, date: 1700000200, text: 'Link text',
                        media_subtype: 'webpage',
                        webpage: {{ url: 'https://example.com/x', site_name: 'Example', title: 'Example Link', description: 'Desc' }},
                    }},
                    {{
                        msg_id: 831, chat_id: -3030, date: 1700000100, text: 'Hello world',
                        media_type: 'photo', media_subtype: 'photo', file_name: 'p.jpg',
                        thumb_url: {json.dumps(data_uri)}, full_image_url: '',
                    }},
                ];
                TelegramBrowser._viewMode = 'timeline';
                const container = document.getElementById('tg-message-container');
                container.classList.remove('view-grid');
                container.classList.add('view-timeline');
                TelegramBrowser._renderMessages();

                const menu = () => document.getElementById('tdrive-context-menu');
                const photoBubble = document.querySelector('#tg-message-list .tg-bubble[data-msg-id="831"]');
                const photoEv = new MouseEvent('contextmenu', {{ bubbles: true, cancelable: true, clientX: 120, clientY: 120 }});
                const photoNotCanceled = photoBubble.dispatchEvent(photoEv);
                const photoOpen = Boolean(menu() && !menu().classList.contains('hidden'));
                const photoIds = menu() ? Array.from(menu().querySelectorAll('.context-menu-item')).map((b) => b.dataset.menuId) : [];
                menu()?.querySelector('[data-menu-id="ctx-select"]')?.click();
                const selectedAfterMenu = Array.from(TelegramBrowser._selectedMap.keys());
                const hiddenAfterAction = menu().classList.contains('hidden');
                TelegramBrowser.clearSelection();

                const webpageBubble = document.querySelector('#tg-message-list .tg-bubble[data-msg-id="832"]');
                const webEv = new MouseEvent('contextmenu', {{ bubbles: true, cancelable: true, clientX: 140, clientY: 140 }});
                const webNotCanceled = webpageBubble.dispatchEvent(webEv);
                const webIds = menu() ? Array.from(menu().querySelectorAll('.context-menu-item')).map((b) => b.dataset.menuId) : [];
                menu()?.querySelector('[data-menu-id="ctx-open-link"]')?.click();
                const callsAfterOpenLink = webCalls.slice();
                ContextMenuManager.hide();
                return {{
                    photoNotCanceled,
                    photoOpen,
                    photoIds,
                    selectedAfterMenu,
                    hiddenAfterAction,
                    webNotCanceled,
                    webIds,
                    callsAfterOpenLink,
                }};
            }} finally {{
                ContextMenuManager.hide();
                TelegramBrowser.clearSelection();
                ApiService.openWebBrowserWorkspace = origOpen;
            }}
        }})()"""
    )
    assert out["photoNotCanceled"] is False
    assert out["photoOpen"] is True
    assert "ctx-copy-text" in out["photoIds"]
    assert "ctx-preview" in out["photoIds"]
    assert "ctx-select" in out["photoIds"]
    assert "ctx-send-to-drive" in out["photoIds"]
    assert "ctx-clear-selection" not in out["photoIds"]
    assert out["selectedAfterMenu"] == ["-3030:831"]
    assert out["hiddenAfterAction"] is True
    assert out["webNotCanceled"] is False
    assert "ctx-copy-text" in out["webIds"]
    assert "ctx-open-link" in out["webIds"]
    assert "ctx-copy-link" in out["webIds"]
    assert "ctx-preview" not in out["webIds"]
    assert "ctx-select" not in out["webIds"]
    assert "ctx-send-to-drive" not in out["webIds"]
    assert out["callsAfterOpenLink"] == ["https://example.com/x"]


def test_tg_browser_dialog_pagination_and_chat_cache(tg_ui_env):
    env, _bridge, _service, _loop = tg_ui_env
    res = env.eval_json(
        """(() => {
            TelegramBrowser.init();
            TelegramBrowser.clearSelection();
            TelegramBrowser._chatCache.clear();
            TelegramBrowser._dialogs = [];
            TelegramBrowser._dialogFilter = 'all';
            TelegramBrowser._dialogSearchQuery = '';
            TelegramBrowser._dialogsHasMore = false;
            TelegramBrowser._dialogsNextOffsetDate = 0;
            TelegramBrowser._isLoadingMoreDialogs = false;
            const dialogCalls = [];
            const msgCalls = [];
            const origPage = ApiService.listTgDialogsPage;
            const origMsgs = ApiService.listTgMessages;
            window.__tgPageOut = null;
            window.__tgPageDone = false;
            (async () => {
                try {
                    ApiService.listTgDialogsPage = async (opts) => {
                        dialogCalls.push(JSON.parse(JSON.stringify(opts || {})));
                        if ((opts || {}).offset_date) {
                            return {
                                success: true,
                                dialogs: [
                                    { id: 2, title: 'Two', type: 'channel' },
                                    { id: 3, title: 'Three', type: 'channel' },
                                ],
                                next_offset_date: 0,
                                has_more: false,
                            };
                        }
                        return {
                            success: true,
                            dialogs: [
                                { id: 1, title: 'One', type: 'channel' },
                                { id: 2, title: 'Two', type: 'channel' },
                            ],
                            next_offset_date: 1700000000,
                            has_more: true,
                        };
                    };
                    ApiService.listTgMessages = async (chatId, opts) => {
                        msgCalls.push({ chatId: String(chatId), opts: JSON.parse(JSON.stringify(opts || {})) });
                        const seq = msgCalls.length;
                        return {
                            success: true,
                            messages: [{
                                msg_id: 900 + seq,
                                chat_id: Number(chatId),
                                date: 1700000000,
                                media_type: 'photo',
                                media_subtype: 'photo',
                                file_name: `c${seq}.jpg`,
                                thumb_url: '',
                            }],
                            next_offset_id: 900,
                            has_more: false,
                        };
                    };
                    await TelegramBrowser.loadDialogs();
                    const firstOptions = dialogCalls[0];
                    const firstCount = document.querySelectorAll('#tg-dialog-list .tg-dialog-item').length;
                    await TelegramBrowser.loadMoreDialogs();
                    const secondOptions = dialogCalls[1];
                    const thirdCount = document.querySelectorAll('#tg-dialog-list .tg-dialog-item').length;
                    const idsAfterAppend = TelegramBrowser._dialogs.map((d) => d.id);
                    await TelegramBrowser.loadMoreDialogs();
                    const callsAfterExtraMore = dialogCalls.length;

                    TelegramBrowser._activeChatId = null;
                    TelegramBrowser._activeTopicId = null;
                    TelegramBrowser._mediaFilter = 'all';
                    TelegramBrowser._searchQuery = '';
                    await TelegramBrowser.loadMessages(-3101, null);
                    await TelegramBrowser.loadMessages(-3102, null);
                    const callsBeforeCacheHit = msgCalls.length;
                    await TelegramBrowser.loadMessages(-3101, null);
                    const callsAfterCacheHit = msgCalls.length;
                    const cachedMsgId = TelegramBrowser._messages[0]?.msg_id;
                    const cachedCardCount = document.querySelectorAll('#tg-message-list .tg-msg-card[data-chat-id="-3101"]').length;
                    await TelegramBrowser.loadMessages(-3101, null, { forceRefresh: true });
                    const callsAfterForce = msgCalls.length;
                    const forceOpt = msgCalls[msgCalls.length - 1].opts.force_refresh === true;
                    const forcedMsgId = TelegramBrowser._messages[0]?.msg_id;

                    const cacheKey = TelegramBrowser._chatCacheKey(-3101, null, 'all', '');
                    const cachedEntry = TelegramBrowser._chatCache.get(cacheKey);
                    if (cachedEntry) cachedEntry.cachedAt = Date.now() - 31000;
                    await TelegramBrowser.loadMessages(-3101, null);
                    const callsAfterStale = msgCalls.length;
                    const staleOpt = msgCalls[msgCalls.length - 1].opts.force_refresh === true;

                    for (let i = 0; i < 21; i += 1) {
                        TelegramBrowser._chatCacheSet(`lru_${i}`, {
                            messages: [], nextOffsetId: 0, hasMore: false, cachedAt: Date.now(),
                        });
                    }
                    const lruSize = TelegramBrowser._chatCache.size;
                    const hasOldest = TelegramBrowser._chatCache.has('lru_0');
                    const hasNewest = TelegramBrowser._chatCache.has('lru_20');

                    window.__tgPageOut = {
                        firstOptions,
                        firstCount,
                        secondOptions,
                        thirdCount,
                        idsAfterAppend,
                        callsAfterExtraMore,
                        callsBeforeCacheHit,
                        callsAfterCacheHit,
                        cachedMsgId,
                        cachedCardCount,
                        callsAfterForce,
                        forceOpt,
                        forcedMsgId,
                        callsAfterStale,
                        staleOpt,
                        lruSize,
                        hasOldest,
                        hasNewest,
                    };
                } finally {
                    ApiService.listTgDialogsPage = origPage;
                    ApiService.listTgMessages = origMsgs;
                    TelegramBrowser._chatCache.clear();
                    TelegramBrowser._dialogs = [];
                    TelegramBrowser._dialogsHasMore = false;
                    TelegramBrowser._dialogsNextOffsetDate = 0;
                    TelegramBrowser._dialogSearchQuery = '';
                    TelegramBrowser._messages = [];
                    TelegramBrowser._selectedMap.clear();
                    TelegramBrowser._activeChatId = null;
                    TelegramBrowser._activeTopicId = null;
                    TelegramBrowser._viewMode = 'timeline';
                    TelegramBrowser._hasMore = false;
                    TelegramBrowser._nextOffsetId = 0;
                    TelegramBrowser._renderMessages();
                    TelegramBrowser._renderDialogs();
                    window.__tgPageDone = true;
                }
            })();
            return { started: true };
        })()"""
    )
    assert res["started"] is True
    for _ in range(100):
        QCoreApplication.processEvents()
        if env.eval("window.__tgPageDone === true"):
            break
        threading.Event().wait(0.02)
    out = env.eval_json("window.__tgPageOut")
    assert out["firstOptions"] == {"search_query": "", "limit": 25, "offset_date": 0, "force_refresh": False}
    assert out["firstCount"] == 2
    assert out["secondOptions"]["offset_date"] == 1700000000
    assert out["secondOptions"]["limit"] == 25
    assert out["thirdCount"] == 3
    assert out["idsAfterAppend"] == [1, 2, 3]
    assert out["callsAfterExtraMore"] == 2
    assert out["callsBeforeCacheHit"] == 2
    assert out["callsAfterCacheHit"] == 2
    assert out["cachedMsgId"] == 901
    assert out["cachedCardCount"] >= 1
    assert out["callsAfterForce"] == 3
    assert out["forceOpt"] is True
    assert out["forcedMsgId"] == 903
    assert out["callsAfterStale"] == 4
    assert out["staleOpt"] is True
    assert out["lruSize"] == 20
    assert out["hasOldest"] is False
    assert out["hasNewest"] is True


def test_tg_browser_skeletons_and_welcome_empty_states(tg_ui_env):
    env, _bridge, _service, _loop = tg_ui_env
    out = env.eval_json(
        """(() => {
            TelegramBrowser.init();
            TelegramBrowser.clearSelection();
            TelegramBrowser._activeChatId = null;
            TelegramBrowser._activeDialogMeta = null;
            TelegramBrowser._messages = [];
            TelegramBrowser._mediaFilter = 'all';
            TelegramBrowser._searchQuery = '';
            TelegramBrowser._highlightMsgId = null;
            TelegramBrowser._viewMode = 'timeline';
            const container = document.getElementById('tg-message-container');
            container.classList.remove('view-grid');
            container.classList.add('view-timeline');
            TelegramBrowser._renderMessages();

            const emptyEl = document.getElementById('tg-empty-prompt');
            const welcomeCard = emptyEl.querySelector('.tg-welcome-card');
            const welcomeState = {
                visible: !emptyEl.classList.contains('hidden'),
                hasWelcomeCard: Boolean(welcomeCard),
                hasWelcomeClass: emptyEl.classList.contains('tg-empty-welcome'),
                titleText: welcomeCard?.querySelector('.tg-welcome-title')?.textContent || '',
            };

            TelegramBrowser._setDialogLoading('Loading chats...', true);
            const dialogSkeletonCount = document.querySelectorAll('#tg-dialog-list .tg-dialog-skeleton').length;
            TelegramBrowser._setDialogLoading(null);
            const dialogSkeletonAfterClear = document.querySelectorAll(
                '#tg-dialog-list .tg-dialog-skeleton, #tg-dialog-list .tg-dialog-loading'
            ).length;

            TelegramBrowser._setMessageLoading(true);
            const messageSkeletonCount = document.querySelectorAll('#tg-message-list .tg-msg-skeleton-row').length;
            const emptyHiddenWhileLoading = emptyEl.classList.contains('hidden');
            TelegramBrowser._setMessageLoading(false);
            const messageSkeletonAfterClear = document.querySelectorAll(
                '#tg-message-list .tg-msg-skeleton-row, #tg-message-list .tg-msg-loading'
            ).length;
            const emptyRestoredAfterLoading = !emptyEl.classList.contains('hidden');

            TelegramBrowser._activeChatId = -4050;
            TelegramBrowser._messages = [];
            TelegramBrowser._renderMessages();
            const emptyState = {
                visible: !emptyEl.classList.contains('hidden'),
                hasEmptyChatState: Boolean(emptyEl.querySelector('.tg-empty-chat-state')),
                hasWelcomeCard: Boolean(emptyEl.querySelector('.tg-welcome-card')),
                hasWelcomeClass: emptyEl.classList.contains('tg-empty-welcome'),
                messageText: emptyEl.querySelector('.tg-empty-chat-state span')?.textContent || '',
            };

            TelegramBrowser._activeChatId = null;
            TelegramBrowser._messages = [];
            TelegramBrowser._renderMessages();
            return {
                welcomeState,
                dialogSkeletonCount,
                dialogSkeletonAfterClear,
                messageSkeletonCount,
                emptyHiddenWhileLoading,
                messageSkeletonAfterClear,
                emptyRestoredAfterLoading,
                emptyState,
            };
        })()"""
    )
    assert out["welcomeState"]["visible"] is True
    assert out["welcomeState"]["hasWelcomeCard"] is True
    assert out["welcomeState"]["hasWelcomeClass"] is True
    assert out["welcomeState"]["titleText"] != ""
    assert out["dialogSkeletonCount"] == 6
    assert out["dialogSkeletonAfterClear"] == 0
    assert out["messageSkeletonCount"] == 5
    assert out["emptyHiddenWhileLoading"] is True
    assert out["messageSkeletonAfterClear"] == 0
    assert out["emptyRestoredAfterLoading"] is True
    assert out["emptyState"]["visible"] is True
    assert out["emptyState"]["hasEmptyChatState"] is True
    assert out["emptyState"]["hasWelcomeCard"] is False
    assert out["emptyState"]["hasWelcomeClass"] is False
    assert out["emptyState"]["messageText"] != ""


def test_tg_browser_hover_quick_actions_and_album_select_all(tg_ui_env):
    env, _bridge, _service, _loop = tg_ui_env
    out = env.eval_json(
        """(() => {
            TelegramBrowser.init();
            TelegramBrowser.clearSelection();
            TelegramBrowser._activeChatId = -4060;
            TelegramBrowser._activeDialogMeta = { id: -4060, title: 'Quick Chat', type: 'channel' };
            TelegramBrowser._mediaFilter = 'all';
            TelegramBrowser._searchQuery = '';
            TelegramBrowser._highlightMsgId = null;
            TelegramBrowser._viewMode = 'timeline';
            const container = document.getElementById('tg-message-container');
            container.classList.remove('view-grid');
            container.classList.add('view-timeline');
            const pixel = 'data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///ywAAAAAAQABAAACAUwAOw==';
            TelegramBrowser._messages = [
                {
                    msg_id: 903, chat_id: -4060, date: 1700000300,
                    media_type: 'video', media_subtype: 'video',
                    file_name: 'demo.mp4', mime_type: 'video/mp4',
                    width: 1920, height: 1080, thumb_url: pixel,
                    duration_sec: 12, file_size: 2048,
                },
                {
                    msg_id: 902, chat_id: -4060, date: 1700000200,
                    text: 'Check this link', media_type: 'webpage', media_subtype: 'webpage',
                    webpage: { url: 'https://example.com', title: 'Example', description: 'Preview text' },
                },
                {
                    msg_id: 901, chat_id: -4060, date: 1700000100,
                    text: 'Photo caption', media_type: 'photo', media_subtype: 'photo',
                    file_name: 'pic.jpg', width: 1280, height: 720,
                    full_image_url: 'http://127.0.0.1:1/full.jpg', thumb_url: pixel,
                },
                {
                    msg_id: 882, chat_id: -4060, date: 1700000060,
                    media_type: 'photo', media_subtype: 'photo',
                    grouped_id: 'album-460', file_name: 'b.jpg', thumb_url: '',
                },
                {
                    msg_id: 881, chat_id: -4060, date: 1700000050,
                    media_type: 'photo', media_subtype: 'photo',
                    grouped_id: 'album-460', file_name: 'a.jpg', thumb_url: '',
                },
            ];
            TelegramBrowser._renderMessages();

            const quickActions = (msgId) => Array.from(
                document.querySelectorAll(
                    `#tg-message-list [data-msg-id="${msgId}"] .tg-bubble-quick-actions .tg-quick-action-btn`
                )
            );
            const photoBtns = quickActions(901);
            const photoActions = photoBtns.map((b) => b.dataset.quickAction);
            const sendBtn = photoBtns.find((b) => b.dataset.quickAction === 'send');
            if (sendBtn) sendBtn.click();
            const selectedAfterSend = Array.from(TelegramBrowser._selectedMap.keys());
            const drawerOpen = !document.getElementById('tg-ingest-drawer').classList.contains('collapsed');

            const webpageActions = quickActions(902).map((b) => b.dataset.quickAction);
            const photoBadge = document.querySelector('#tg-message-list [data-msg-id="901"] .tg-media-info-badge');
            const photoBadgeText = photoBadge ? photoBadge.textContent : '';
            const videoBadge = document.querySelector('#tg-message-list [data-msg-id="903"] .tg-media-info-badge');
            const videoBadgeText = videoBadge ? videoBadge.textContent : '';

            TelegramBrowser.clearSelection();
            const albumBtn = document.querySelector('#tg-message-list .tg-album-select-all-btn');
            const albumInitialActive = albumBtn ? albumBtn.classList.contains('is-active') : null;
            if (albumBtn) albumBtn.click();
            const afterAlbumSelect = {
                count: TelegramBrowser._selectedMap.size,
                active: albumBtn ? albumBtn.classList.contains('is-active') : false,
                selectedTiles: document.querySelectorAll('#tg-message-list .tg-album-tile.selected').length,
            };
            const firstAlbumMsg = TelegramBrowser._messages.find((m) => m.msg_id === 881);
            if (firstAlbumMsg) TelegramBrowser.toggleSelectMessage(firstAlbumMsg, false);
            const afterAlbumPartial = {
                count: TelegramBrowser._selectedMap.size,
                active: albumBtn ? albumBtn.classList.contains('is-active') : false,
                selectedTiles: document.querySelectorAll('#tg-message-list .tg-album-tile.selected').length,
                label: albumBtn ? albumBtn.textContent : '',
            };
            if (albumBtn) albumBtn.click();
            const afterAlbumReselect = {
                count: TelegramBrowser._selectedMap.size,
                active: albumBtn ? albumBtn.classList.contains('is-active') : false,
                selectedTiles: document.querySelectorAll('#tg-message-list .tg-album-tile.selected').length,
            };
            if (albumBtn) albumBtn.click();
            const afterAlbumDeselect = {
                count: TelegramBrowser._selectedMap.size,
                active: albumBtn ? albumBtn.classList.contains('is-active') : false,
                selectedTiles: document.querySelectorAll('#tg-message-list .tg-album-tile.selected').length,
            };

            const result = {
                photoActions,
                selectedAfterSend,
                drawerOpen,
                webpageActions,
                photoBadgeText,
                videoBadgeText,
                albumExists: Boolean(albumBtn),
                albumInitialActive,
                afterAlbumSelect,
                afterAlbumPartial,
                afterAlbumReselect,
                afterAlbumDeselect,
            };
            TelegramBrowser.clearSelection();
            TelegramBrowser._activeChatId = null;
            TelegramBrowser._activeDialogMeta = null;
            TelegramBrowser._messages = [];
            TelegramBrowser._renderMessages();
            return result;
        })()"""
    )
    assert sorted(out["photoActions"]) == ["copy", "preview", "send"]
    assert out["selectedAfterSend"] == ["-4060:901"]
    assert out["drawerOpen"] is True
    assert out["webpageActions"] == ["copy"]
    assert "JPG" in out["photoBadgeText"]
    assert "720p" in out["photoBadgeText"]
    assert "1080p" in out["videoBadgeText"]
    assert "MP4" in out["videoBadgeText"]
    assert out["albumExists"] is True
    assert out["albumInitialActive"] is False
    assert out["afterAlbumSelect"] == {"count": 2, "active": True, "selectedTiles": 2}
    assert out["afterAlbumPartial"]["count"] == 1
    assert out["afterAlbumPartial"]["active"] is False
    assert out["afterAlbumPartial"]["selectedTiles"] == 1
    assert "1/2" in out["afterAlbumPartial"]["label"]
    assert out["afterAlbumReselect"] == {"count": 2, "active": True, "selectedTiles": 2}
    assert out["afterAlbumDeselect"] == {"count": 0, "active": False, "selectedTiles": 0}


def test_tg_browser_image_vs_unified_file_distinction_and_enter_anim(tg_ui_env):
    env, _bridge, _service, _loop = tg_ui_env
    data_uri = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
    out = env.eval_json(
        f"""(() => {{
            TelegramBrowser.init();
            TelegramBrowser.clearSelection();
            TelegramBrowser._activeChatId = -5010;
            TelegramBrowser._activeDialogMeta = {{ id: -5010, title: 'Kinds', type: 'channel' }};
            TelegramBrowser._mediaFilter = 'all';
            TelegramBrowser._searchQuery = '';
            TelegramBrowser._highlightMsgId = null;
            TelegramBrowser._messages = [
                {{ msg_id: 951, chat_id: -5010, date: 1700000100, media_type: 'photo', media_subtype: 'photo', file_name: 'inline.jpg', mime_type: 'image/jpeg', thumb_url: {json.dumps(data_uri)}, full_image_url: {json.dumps(data_uri)} }},
                {{ msg_id: 952, chat_id: -5010, date: 1700000200, media_type: 'document', media_subtype: 'document', file_name: 'raw.png', mime_type: 'image/png', thumb_url: '', full_image_url: '' }},
                {{ msg_id: 953, chat_id: -5010, date: 1700000300, media_type: 'document', media_subtype: 'document', file_name: 'report.pdf', mime_type: 'application/pdf', thumb_url: '', full_image_url: '' }},
                {{ msg_id: 954, chat_id: -5010, date: 1700000400, media_type: 'document', media_subtype: 'document', file_name: 'archive.zip', mime_type: 'application/zip', thumb_url: '', full_image_url: '' }},
                {{ msg_id: 955, chat_id: -5010, date: 1700000500, media_type: 'document', media_subtype: 'document', file_name: 'notes.docx', mime_type: 'application/vnd.openxmlformats-officedocument.wordprocessingml.document', thumb_url: '', full_image_url: '' }},
            ];
            TelegramBrowser._viewMode = 'timeline';
            TelegramBrowser._renderMessages({{ animateEnter: true }});
            const listEl = document.getElementById('tg-message-list');
            const timelineHasEnter = listEl.classList.contains('tg-animate-enter');
            const firstRow = listEl.querySelector('.tg-msg-row');
            const firstIdx = firstRow ? firstRow.style.getPropertyValue('--tg-enter-idx') : '';

            const photoBubble = listEl.querySelector('.tg-bubble[data-msg-id="951"]');
            const imgFileBubble = listEl.querySelector('.tg-bubble[data-msg-id="952"]');
            const pdfBubble = listEl.querySelector('.tg-bubble[data-msg-id="953"]');
            const zipBubble = listEl.querySelector('.tg-bubble[data-msg-id="954"]');
            const docxBubble = listEl.querySelector('.tg-bubble[data-msg-id="955"]');

            const imgFileHasInlineImg = Boolean(imgFileBubble && imgFileBubble.querySelector('.tg-doc-card img'));
            const imgFileHasPill = Boolean(imgFileBubble && imgFileBubble.querySelector('.tg-pill-image-file'));
            const imgFilePreviewAction = TelegramBrowser._buildContextPreviewAction(TelegramBrowser._messages[1]);

            // Silent refresh / append render omits tg-animate-enter.
            TelegramBrowser._renderMessages({{ animateEnter: false }});
            const afterSilentHasEnter = listEl.classList.contains('tg-animate-enter');

            // Grid view renders image-file as non-previewable fallback with pill and applies tg-animate-enter on view switch.
            TelegramBrowser.setViewMode('grid');
            const gridHasEnter = listEl.classList.contains('tg-animate-enter');
            const gridImgFileCard = listEl.querySelector('.tg-grid-card[data-msg-id="952"]');
            const gridImgFileThumb = gridImgFileCard ? gridImgFileCard.querySelector('.tg-msg-thumb.tg-kind-image-file') : null;
            const gridImgFileHasImg = Boolean(gridImgFileCard && gridImgFileCard.querySelector('.tg-msg-thumb img'));
            const gridImgFileHasPill = Boolean(gridImgFileThumb && gridImgFileThumb.querySelector('.tg-pill-image-file'));
            const gridPdfCard = listEl.querySelector('.tg-grid-card[data-msg-id="953"]');

            return {{
                timelineHasEnter,
                firstIdx,
                afterSilentHasEnter,
                gridHasEnter,
                gridImgFileKind: Boolean(gridImgFileCard && gridImgFileCard.classList.contains('tg-kind-image-file')),
                gridImgFileThumbKind: Boolean(gridImgFileThumb),
                gridImgFileHasImg,
                gridImgFileHasPill,
                gridPdfUnified: Boolean(gridPdfCard && gridPdfCard.classList.contains('tg-kind-file')),
                photoKind: photoBubble?.classList.contains('tg-kind-photo'),
                imgFileKind: imgFileBubble?.classList.contains('tg-kind-image-file'),
                imgFileHasInlineImg,
                imgFileHasPill,
                imgFilePreviewActionIsNull: imgFilePreviewAction === null,
                pdfUnified: pdfBubble?.classList.contains('tg-kind-file'),
                zipUnified: zipBubble?.classList.contains('tg-kind-file'),
                docxUnified: docxBubble?.classList.contains('tg-kind-file'),
            }};
        }})()"""
    )
    assert out["timelineHasEnter"] is True
    assert out["firstIdx"] == "0"
    assert out["afterSilentHasEnter"] is False
    assert out["gridHasEnter"] is True
    assert out["gridImgFileKind"] is True
    assert out["gridImgFileThumbKind"] is True
    assert out["gridImgFileHasImg"] is False
    assert out["gridImgFileHasPill"] is True
    assert out["gridPdfUnified"] is True
    assert out["photoKind"] is True
    assert out["imgFileKind"] is True
    assert out["imgFileHasInlineImg"] is False
    assert out["imgFileHasPill"] is True
    assert out["imgFilePreviewActionIsNull"] is True
    assert out["pdfUnified"] is True
    assert out["zipUnified"] is True
    assert out["docxUnified"] is True


def test_tg_browser_swr_cached_render_and_silent_refresh(tg_ui_env):
    env, _bridge, _service, _loop = tg_ui_env
    res = env.eval_json(
        """(() => {
            window.__tgSwrDone = false;
            window.__tgSwrOut = null;
            const origList = ApiService.listTgMessages;
            let calls = 0;
            (async () => {
                try {
                    TelegramBrowser.init();
                    TelegramBrowser._chatCache.clear();
                    TelegramBrowser._swrRefreshedKeys.clear();
                    TelegramBrowser._activeChatId = -5020;
                    TelegramBrowser._activeTopicId = null;
                    TelegramBrowser._mediaFilter = 'all';
                    TelegramBrowser._searchQuery = '';
                    TelegramBrowser._highlightMsgId = null;
                    TelegramBrowser._viewMode = 'timeline';
                    ApiService.listTgMessages = async (_cid, opts) => {
                        calls += 1;
                        if (!(opts && opts.force_refresh)) {
                            return {
                                success: true,
                                from_cache: true,
                                cache_stale: true,
                                next_offset_id: 0,
                                has_more: false,
                                messages: [{ msg_id: 1, chat_id: -5020, date: 1700000001, text: 'cached msg' }],
                            };
                        }
                        await new Promise((r) => setTimeout(r, 20));
                        return {
                            success: true,
                            from_cache: false,
                            cache_stale: false,
                            next_offset_id: 0,
                            has_more: false,
                            messages: [
                                { msg_id: 2, chat_id: -5020, date: 1700000002, text: 'fresh msg' },
                                { msg_id: 1, chat_id: -5020, date: 1700000001, text: 'cached msg' },
                            ],
                        };
                    };
                    await TelegramBrowser.loadMessages(-5020, null);
                    const countInitial = TelegramBrowser._messages.length;
                    await new Promise((r) => setTimeout(r, 60));
                    const countAfterSwr = TelegramBrowser._messages.length;
                    const listEl = document.getElementById('tg-message-list');
                    window.__tgSwrOut = {
                        calls,
                        countInitial,
                        countAfterSwr,
                        hasEnterAfterSwr: listEl.classList.contains('tg-animate-enter'),
                    };
                } finally {
                    ApiService.listTgMessages = origList;
                    window.__tgSwrDone = true;
                }
            })();
            return true;
        })()"""
    )
    assert res is True
    for _ in range(40):
        if env.eval_json("window.__tgSwrDone"):
            break
        QApplication.processEvents()
        ev = QEventLoop()
        QTimer.singleShot(25, ev.quit)
        ev.exec()
    out = env.eval_json("window.__tgSwrOut")
    assert out["calls"] == 2
    assert out["countInitial"] == 1
    assert out["countAfterSwr"] == 2
    assert out["hasEnterAfterSwr"] is False


def test_tg_browser_permanent_dock_and_noforwards_disables_only_forward(tg_ui_env):
    env, _bridge, _service, _loop = tg_ui_env
    out = env.eval_json(
        """(() => {
            TelegramBrowser.init();
            try {
                TelegramBrowser.clearSelection();
                TelegramBrowser._activeDialogMeta = { id: -6101, title: 'Dock', type: 'channel', noforwards: false };
                const dock = document.getElementById('tg-selection-dock');
                const fwdBtn = document.getElementById('tg-dock-forward-btn');
                const encBtn = document.getElementById('tg-dock-encrypted-btn');
                const locBtn = document.getElementById('tg-dock-local-btn');
                const idleHidden = dock.classList.contains('hidden');
                const idlePos = getComputedStyle(dock).position;
                const idleDisabled = [fwdBtn.disabled, encBtn.disabled, locBtn.disabled];

                const item = { chat_id: -6101, msg_id: 1, media_type: 'photo', media_subtype: 'photo', file_name: 'a.jpg' };
                TelegramBrowser.toggleSelectMessage(item, true);
                const selectedDisabled = [fwdBtn.disabled, encBtn.disabled, locBtn.disabled];

                encBtn.click();
                const drawerEncChecked = document.querySelector('input[name="tg-ingest-mode"][value="encrypted"]').checked;
                TelegramBrowser.closeDrawer();

                locBtn.click();
                const drawerLocChecked = document.querySelector('input[name="tg-ingest-mode"][value="local"]').checked;
                TelegramBrowser.closeDrawer();

                TelegramBrowser._activeDialogMeta.noforwards = true;
                TelegramBrowser._updateSelectionDock();
                const restrictedDisabled = [fwdBtn.disabled, encBtn.disabled, locBtn.disabled];

                return {
                    idleHidden,
                    idlePos,
                    idleDisabled,
                    selectedDisabled,
                    drawerEncChecked,
                    drawerLocChecked,
                    restrictedDisabled,
                };
            } finally {
                TelegramBrowser.clearSelection();
                TelegramBrowser.closeDrawer();
            }
        })()"""
    )
    assert out["idleHidden"] is False
    assert out["idlePos"] != "absolute"
    assert out["idleDisabled"] == [True, True, True]
    assert out["selectedDisabled"] == [False, False, False]
    assert out["drawerEncChecked"] is True
    assert out["drawerLocChecked"] is True
    assert out["restrictedDisabled"] == [True, False, False]


def test_tg_browser_avatar_gutter_frameless_emoji_sticker_and_inline_footer(tg_ui_env):
    env, _bridge, _service, _loop = tg_ui_env
    out = env.eval_json(
        """(() => {
            TelegramBrowser.init();
            try {
                TelegramBrowser.clearSelection();
                TelegramBrowser._activeChatId = -6102;
                TelegramBrowser._activeDialogMeta = { id: -6102, title: 'Group', type: 'group' };
                TelegramBrowser._viewMode = 'timeline';
                TelegramBrowser._firstUnreadMsgId = null;
                TelegramBrowser._messages = [
                    { msg_id: 4, chat_id: -6102, date: 1700000004, is_outgoing: false, sender_id: 1, sender_name: 'Alice', media_subtype: 'sticker', sticker_alt: '🔥', thumb_url: '' },
                    { msg_id: 3, chat_id: -6102, date: 1700000003, is_outgoing: false, sender_id: 2, sender_name: 'Bob', text: '😀' },
                    { msg_id: 2, chat_id: -6102, date: 1700000002, is_outgoing: false, sender_id: 1, sender_name: 'Alice', text: 'Second' },
                    { msg_id: 1, chat_id: -6102, date: 1700000001, is_outgoing: false, sender_id: 1, sender_name: 'Alice', text: 'First' },
                ];
                TelegramBrowser._renderMessages();

                const row1 = document.querySelector('#tg-message-list .tg-msg-card[data-msg-id="1"]').closest('.tg-msg-row');
                const row2 = document.querySelector('#tg-message-list .tg-msg-card[data-msg-id="2"]').closest('.tg-msg-row');
                const slot1 = row1.querySelector('.tg-msg-avatar-slot');
                const slot2 = row2.querySelector('.tg-msg-avatar-slot');
                const emojiBubble = document.querySelector('#tg-message-list .tg-bubble[data-msg-id="3"]');
                const stickerBubble = document.querySelector('#tg-message-list .tg-bubble[data-msg-id="4"]');
                const textBubble = document.querySelector('#tg-message-list .tg-bubble[data-msg-id="1"]');
                const tailOnRunLast = Boolean(row2.querySelector('.tg-bubble-tail'));
                const tailOnRunFirst = Boolean(row1.querySelector('.tg-bubble-tail'));
                return {
                    slot1IsSpacer: Boolean(slot1 && slot1.classList.contains('is-spacer')),
                    slot2IsSpacer: Boolean(slot2 && slot2.classList.contains('is-spacer')),
                    slotWidthsEqual: Math.round(slot1.getBoundingClientRect().width) === Math.round(slot2.getBoundingClientRect().width),
                    emojiClass: emojiBubble.classList.contains('tg-bubble-emoji-only'),
                    emojiBg: getComputedStyle(emojiBubble).backgroundColor,
                    stickerBg: getComputedStyle(stickerBubble).backgroundColor,
                    stickerShadow: getComputedStyle(stickerBubble).boxShadow,
                    hasInlineFooter: Boolean(textBubble.querySelector('.tg-bubble-text-wrap .tg-bubble-footer.is-inline')),
                    tailOnRunLast,
                    tailOnRunFirst,
                };
            } finally {
                TelegramBrowser.clearSelection();
            }
        })()"""
    )
    assert out["slot1IsSpacer"] is True
    assert out["slot2IsSpacer"] is False
    assert out["slotWidthsEqual"] is True
    assert out["emojiClass"] is True
    assert out["emojiBg"] in ("rgba(0, 0, 0, 0)", "transparent")
    assert out["stickerBg"] in ("rgba(0, 0, 0, 0)", "transparent")
    assert out["stickerShadow"] == "none"
    assert out["hasInlineFooter"] is True
    assert out["tailOnRunLast"] is True
    assert out["tailOnRunFirst"] is False


def test_tg_browser_media_placeholder_loader_and_anchor_lock(tg_ui_env):
    env, _bridge, _service, _loop = tg_ui_env
    data_uri = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
    res = env.eval_json(
        f"""(() => {{
            TelegramBrowser.init();
            try {{
                TelegramBrowser._activeChatId = -6103;
                TelegramBrowser._activeDialogMeta = {{ id: -6103, title: 'Scroll', type: 'channel' }};
                TelegramBrowser._viewMode = 'timeline';
                TelegramBrowser._firstUnreadMsgId = null;
                TelegramBrowser._messages = Array.from({{ length: 12 }}, (_, i) => ({{
                    msg_id: 20 - i,
                    chat_id: -6103,
                    date: 1700000000 + (20 - i),
                    text: 'Line ' + (20 - i) + '\\nExtra line for height',
                    media_type: i === 0 ? 'photo' : null,
                    media_subtype: i === 0 ? 'photo' : null,
                    width: i === 0 ? 1200 : 0,
                    height: i === 0 ? 600 : 0,
                    thumb_url: i === 0 ? {json.dumps(data_uri)} : '',
                }}));
                TelegramBrowser._renderMessages({{ scrollToBottom: true }});
                const photoBox = document.querySelector('#tg-message-list .tg-msg-card[data-msg-id="20"] .tg-media-photo');
                const hasPreallocSize = Boolean(photoBox && parseInt(photoBox.style.width, 10) > 0 && parseInt(photoBox.style.height, 10) > 0);
                const img = photoBox?.querySelector('img.tg-media-img');
                const initiallyLoading = photoBox?.classList.contains('is-loading') || photoBox?.classList.contains('is-loaded');
                if (img) img.dispatchEvent(new Event('load'));
                const loadedAfterEvent = photoBox?.classList.contains('is-loaded');

                const container = document.getElementById('tg-message-container');
                container.scrollTop = Math.max(0, Math.floor(container.scrollHeight / 2));
                const anchor = TelegramBrowser._captureScrollAnchor(container);
                const beforeAnchorTop = anchor.msgId
                    ? document.querySelector(`[data-msg-id="${{anchor.msgId}}"]`).getBoundingClientRect().top - container.getBoundingClientRect().top
                    : 0;

                // Prepend older messages above viewport
                const older = Array.from({{ length: 8 }}, (_, i) => ({{
                    msg_id: 8 - i,
                    chat_id: -6103,
                    date: 1700000000 + (8 - i),
                    text: 'Older ' + (8 - i) + '\\nHeight line',
                }}));
                TelegramBrowser._messages = TelegramBrowser._mergeMessages(TelegramBrowser._messages, older);
                TelegramBrowser._renderMessages({{ preserveScroll: true, anchor }});
                const afterPrependTop = anchor.msgId
                    ? document.querySelector(`[data-msg-id="${{anchor.msgId}}"]`).getBoundingClientRect().top - container.getBoundingClientRect().top
                    : 0;

                // Append newer messages below viewport
                const newer = [
                    {{ msg_id: 21, chat_id: -6103, date: 1700000021, text: 'Newer 21' }},
                    {{ msg_id: 22, chat_id: -6103, date: 1700000022, text: 'Newer 22' }},
                ];
                TelegramBrowser._messages = TelegramBrowser._mergeMessages(TelegramBrowser._messages, newer);
                TelegramBrowser._renderMessages({{ preserveScroll: true, anchor }});
                const afterAppendTop = anchor.msgId
                    ? document.querySelector(`[data-msg-id="${{anchor.msgId}}"]`).getBoundingClientRect().top - container.getBoundingClientRect().top
                    : 0;

                return {{
                    hasPreallocSize,
                    initiallyLoading,
                    loadedAfterEvent,
                    prependDrift: Math.abs(afterPrependTop - beforeAnchorTop),
                    appendDrift: Math.abs(afterAppendTop - beforeAnchorTop),
                }};
            }} finally {{
                TelegramBrowser.clearSelection();
            }}
        }})()"""
    )
    assert res["hasPreallocSize"] is True
    assert res["initiallyLoading"] is True
    assert res["loadedAfterEvent"] is True
    assert res["prependDrift"] <= 2
    assert res["appendDrift"] <= 2


def test_tg_browser_bottom_right_badge_no_row_shift_and_user_select_policy(tg_ui_env):
    env, _bridge, _service, _loop = tg_ui_env
    out = env.eval_json(
        """(() => {
            TelegramBrowser.init();
            try {
                TelegramBrowser.clearSelection();
                TelegramBrowser._activeChatId = -6104;
                TelegramBrowser._activeDialogMeta = { id: -6104, title: 'Policy', type: 'group' };
                TelegramBrowser._viewMode = 'timeline';
                TelegramBrowser._messages = [
                    { msg_id: 102, chat_id: -6104, date: 1700000002, text: 'Selectable text', media_type: 'document', media_subtype: 'document', file_name: 'report.pdf', file_size: 1024 },
                    { msg_id: 101, chat_id: -6104, date: 1700000001, text: 'Poll msg', media_subtype: 'poll', poll: { question: 'Q?', closed: false, quiz: false, total_voters: 1, options: [{ text: 'OptA', voters: 1, percent: 100 }] } },
                ];
                TelegramBrowser._renderMessages();

                const listEl = document.getElementById('tg-message-list');
                const docRow = document.querySelector('#tg-message-list .tg-msg-card[data-msg-id="102"]').closest('.tg-msg-row');
                const padBefore = getComputedStyle(docRow).paddingLeft;
                const badge = docRow.querySelector('.tg-bubble > .tg-select-badge');
                const badgeRight = getComputedStyle(badge).right;
                const badgeBottom = getComputedStyle(badge).bottom;

                TelegramBrowser.toggleSelectMessage(TelegramBrowser._messages[0], true);
                const padAfter = getComputedStyle(docRow).paddingLeft;

                const docNameSel = getComputedStyle(docRow.querySelector('.tg-doc-name')).userSelect;
                const pollOptSel = getComputedStyle(document.querySelector('.tg-poll-option-text')).userSelect;
                const textEl = docRow.querySelector('.tg-bubble-text');
                listEl.classList.remove('is-selecting');
                const bubbleTextSel = getComputedStyle(textEl).userSelect;

                // Simulate active text selection
                const range = document.createRange();
                range.selectNodeContents(textEl.firstChild);
                const sel = window.getSelection();
                sel.removeAllRanges();
                sel.addRange(range);
                const hadSelection = !sel.isCollapsed;

                // Right-click preserves selection
                document.getElementById('tg-chat-header').dispatchEvent(new MouseEvent('mousedown', { bubbles: true, button: 2 }));
                const preservedOnRightClick = !window.getSelection().isCollapsed;

                // Left-click outside clears selection
                document.getElementById('tg-chat-header').dispatchEvent(new MouseEvent('mousedown', { bubbles: true, button: 0 }));
                const clearedOnLeftClick = window.getSelection().isCollapsed;

                return {
                    padUnchanged: padBefore === padAfter,
                    badgeRight,
                    badgeBottom,
                    docNameSel,
                    pollOptSel,
                    bubbleTextSel,
                    hadSelection,
                    preservedOnRightClick,
                    clearedOnLeftClick,
                };
            } finally {
                window.getSelection()?.removeAllRanges?.();
                TelegramBrowser.clearSelection();
            }
        })()"""
    )
    assert out["padUnchanged"] is True
    assert out["badgeRight"] == "-11px"
    assert out["badgeBottom"] == "-7px"
    assert out["docNameSel"] == "none"
    assert out["pollOptSel"] == "none"
    assert out["bubbleTextSel"] == "text"
    assert out["hadSelection"] is True
    assert out["preservedOnRightClick"] is True
    assert out["clearedOnLeftClick"] is True


def test_tg_browser_file_action_modal_timeline_grid_and_selecting_bypass(tg_ui_env):
    env, _bridge, _service, _loop = tg_ui_env
    out = env.eval_json(
        """(() => {
            TelegramBrowser.init();
            try {
                TelegramBrowser.clearSelection();
                TelegramBrowser.closeFileActionModal();
                TelegramBrowser._activeChatId = -6105;
                TelegramBrowser._activeDialogMeta = { id: -6105, title: 'Files', type: 'channel', noforwards: false };
                TelegramBrowser._messages = [
                    { msg_id: 201, chat_id: -6105, date: 1700000100, media_type: 'document', media_subtype: 'document', file_name: 'archive.7z', file_size: 2048, mime_type: 'application/x-7z-compressed', sender_name: 'Uploader' },
                ];
                TelegramBrowser._viewMode = 'timeline';
                TelegramBrowser._renderMessages();

                const modal = document.getElementById('tg-file-action-modal');
                document.querySelector('#tg-message-list .tg-doc-card').click();
                const openedFromTimeline = !modal.classList.contains('hidden');
                const shownName = document.getElementById('tg-file-modal-name').textContent;
                TelegramBrowser.closeFileActionModal();

                // While selecting, clicking doc card toggles selection instead of opening modal
                TelegramBrowser.toggleSelectMessage(TelegramBrowser._messages[0], true);
                document.querySelector('#tg-message-list .tg-doc-card').click();
                const hiddenWhenSelecting = modal.classList.contains('hidden');
                const deselectedByClick = TelegramBrowser._selectedMap.size === 0;

                // Grid view click opens modal too
                TelegramBrowser._viewMode = 'grid';
                TelegramBrowser._renderMessages();
                document.querySelector('#tg-message-list .tg-grid-card[data-msg-id="201"]').click();
                const openedFromGrid = !modal.classList.contains('hidden');

                // Clicking local mode button in modal selects msg, closes modal, opens drawer with local radio
                document.getElementById('tg-file-modal-local-btn').click();
                const modalClosedAfterAction = modal.classList.contains('hidden');
                const drawerLocalChecked = document.querySelector('input[name="tg-ingest-mode"][value="local"]').checked;

                return {
                    openedFromTimeline,
                    shownName,
                    hiddenWhenSelecting,
                    deselectedByClick,
                    openedFromGrid,
                    modalClosedAfterAction,
                    drawerLocalChecked,
                };
            } finally {
                TelegramBrowser.closeFileActionModal();
                TelegramBrowser.closeDrawer();
                TelegramBrowser.clearSelection();
                TelegramBrowser._viewMode = 'timeline';
            }
        })()"""
    )
    assert out["openedFromTimeline"] is True
    assert out["shownName"] == "archive.7z"
    assert out["hiddenWhenSelecting"] is True
    assert out["deselectedByClick"] is True
    assert out["openedFromGrid"] is True
    assert out["modalClosedAfterAction"] is True
    assert out["drawerLocalChecked"] is True


def test_tg_browser_unread_jump_divider_and_collapsible_header_filter(tg_ui_env):
    env, _bridge, _service, _loop = tg_ui_env
    res = env.eval_json(
        """(() => {
            window.__tgUnreadDone = false;
            window.__tgUnreadOut = null;
            const origList = ApiService.listTgMessages;
            const calls = [];
            (async () => {
                try {
                    TelegramBrowser.init();
                    TelegramBrowser.clearSelection();
                    TelegramBrowser._chatCache.clear();
                    TelegramBrowser._mediaFilter = 'all';
                    TelegramBrowser._searchQuery = '';
                    TelegramBrowser._viewMode = 'timeline';
                    const filterBar = document.getElementById('tg-filter-bar');
                    filterBar.classList.add('hidden');

                    const filterDefaultHidden = filterBar.classList.contains('hidden');
                    document.getElementById('tg-search-filter-toggle-btn').click();
                    const filterOpenedByBtn = !filterBar.classList.contains('hidden');
                    TelegramBrowser.toggleFilterBar(false);

                    // Simulate Ctrl+F while on telegram page
                    const origPage = AppState.currentPage;
                    AppState.currentPage = 'telegram';
                    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'f', ctrlKey: true, bubbles: true, cancelable: true }));
                    const filterOpenedByCtrlF = !filterBar.classList.contains('hidden');
                    AppState.currentPage = origPage;

                    TelegramBrowser._mediaFilter = 'video';
                    TelegramBrowser._syncFilterToggleIndicator();
                    const dotVisible = !document.querySelector('#tg-search-filter-toggle-btn .tg-filter-active-dot').classList.contains('hidden');
                    TelegramBrowser._mediaFilter = 'all';
                    TelegramBrowser._syncFilterToggleIndicator();

                    ApiService.listTgMessages = async (_cid, opts) => {
                        calls.push(JSON.parse(JSON.stringify(opts || {})));
                        if (opts && opts.unread_after_msg_id) {
                            return {
                                success: true,
                                from_cache: false,
                                messages: [
                                    { msg_id: 12, chat_id: -6106, date: 1700000012, text: 'unread 12' },
                                    { msg_id: 11, chat_id: -6106, date: 1700000011, text: 'unread 11' },
                                    { msg_id: 10, chat_id: -6106, date: 1700000010, text: 'read 10' },
                                ],
                                first_unread_msg_id: 11,
                                has_more: false,
                                has_more_newer: true,
                                newer_offset_id: 12,
                                next_offset_id: 10,
                            };
                        }
                        if (opts && opts.min_id) {
                            return {
                                success: true,
                                from_cache: false,
                                messages: [
                                    { msg_id: 13, chat_id: -6106, date: 1700000013, text: 'newer 13' },
                                ],
                                first_unread_msg_id: 0,
                                has_more: false,
                                has_more_newer: false,
                                newer_offset_id: 13,
                                next_offset_id: 13,
                            };
                        }
                        return { success: true, messages: [], has_more: false, has_more_newer: false };
                    };

                    await TelegramBrowser.selectDialog({
                        id: -6106,
                        title: 'UnreadChat',
                        type: 'group',
                        unread_count: 3,
                        read_inbox_max_id: 10,
                    });
                    const divider = document.getElementById('tg-unread-divider');
                    const dividerMsgId = divider ? divider.dataset.unreadMsgId : null;
                    await TelegramBrowser.loadNewerMessages();
                    const hasMsg13 = Boolean(document.querySelector('#tg-message-list [data-msg-id="13"]'));
                    const headerHeight = document.getElementById('tg-chat-header').offsetHeight;

                    window.__tgUnreadOut = {
                        filterDefaultHidden,
                        filterOpenedByBtn,
                        filterOpenedByCtrlF,
                        dotVisible,
                        unreadArg: calls[0]?.unread_after_msg_id,
                        dividerMsgId,
                        minIdArg: calls[1]?.min_id,
                        hasMsg13,
                        headerHeight,
                    };
                } finally {
                    ApiService.listTgMessages = origList;
                    TelegramBrowser._firstUnreadMsgId = null;
                    TelegramBrowser._hasMoreNewer = false;
                    TelegramBrowser._newerOffsetId = 0;
                    TelegramBrowser.toggleFilterBar(false);
                    window.__tgUnreadDone = true;
                }
            })();
            return true;
        })()"""
    )
    assert res is True
    for _ in range(40):
        if env.eval_json("window.__tgUnreadDone"):
            break
        QApplication.processEvents()
        ev = QEventLoop()
        QTimer.singleShot(25, ev.quit)
        ev.exec()
    out = env.eval_json("window.__tgUnreadOut")
    assert out["filterDefaultHidden"] is True
    assert out["filterOpenedByBtn"] is True
    assert out["filterOpenedByCtrlF"] is True
    assert out["dotVisible"] is True
    assert out["unreadArg"] == 10
    assert out["dividerMsgId"] == "11"
    assert out["minIdArg"] == 12
    assert out["hasMsg13"] is True
    assert out["headerHeight"] <= 52
