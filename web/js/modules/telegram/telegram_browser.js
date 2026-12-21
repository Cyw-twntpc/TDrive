/**
 * @fileoverview Controls the Telegram Resource Browser (#page-telegram),
 * supporting dialog/forum browsing, Chat Timeline (default) <-> Pure Media Grid
 * switching, /tg_thumb/ & /tg_preview/ playback, multi-select dock, and the
 * collapsed-by-default right confirmation drawer.
 */
const TelegramBrowser = {
    _initialized: false,
    _dialogs: [],
    _activeChatId: null,
    _activeTopicId: null,
    _activeDialogMeta: null,
    _messages: [],
    _selectedMap: new Map(),
    _viewMode: 'timeline',
    _mediaFilter: 'all',
    _searchQuery: '',
    _highlightMsgId: null,
    _mediaToken: '',
    _nextOffsetId: 0,
    _hasMore: false,
    _isLoadingMore: false,
    _localDir: '',

    _t(key, fallback = '') {
        if (typeof window.t === 'function') {
            const val = window.t(key);
            if (val && val !== key) return val;
        }
        return fallback;
    },

    _esc(val) {
        if (typeof UIManager !== 'undefined' && typeof UIManager.escapeHtml === 'function') {
            return UIManager.escapeHtml(String(val ?? ''));
        }
        return String(val ?? '')
            .replace(/&/g, '&amp;')
            .replace(/</g, '&lt;')
            .replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;');
    },

    init() {
        if (TelegramBrowser._initialized) return;
        TelegramBrowser._initialized = true;
        TelegramBrowser._bindDomEvents();
    },

    async onActivate() {
        TelegramBrowser.init();
        if (TelegramBrowser._dialogs.length === 0) {
            await TelegramBrowser.loadDialogs();
        }
        await TelegramBrowser._refreshFolderOptions();
    },

    _bindDomEvents() {
        document.getElementById('tg-dialog-search')?.addEventListener('input', (e) => {
            TelegramBrowser.loadDialogs(e.target.value || '');
        });

        document.querySelectorAll('#page-telegram [data-tg-view]').forEach((btn) => {
            btn.addEventListener('click', () => {
                TelegramBrowser.setViewMode(btn.dataset.tgView);
            });
        });

        document.querySelectorAll('#page-telegram [data-tg-filter]').forEach((btn) => {
            btn.addEventListener('click', () => {
                TelegramBrowser._mediaFilter = btn.dataset.tgFilter || 'all';
                document.querySelectorAll('#page-telegram [data-tg-filter]').forEach((el) => {
                    el.classList.toggle('active', el === btn);
                });
                if (TelegramBrowser._activeChatId !== null) {
                    TelegramBrowser.loadMessages(TelegramBrowser._activeChatId, TelegramBrowser._activeTopicId);
                }
            });
        });

        document.getElementById('tg-msg-search')?.addEventListener('keydown', (e) => {
            if (e.key === 'Enter' && TelegramBrowser._activeChatId !== null) {
                TelegramBrowser._searchQuery = e.target.value || '';
                TelegramBrowser.loadMessages(TelegramBrowser._activeChatId, TelegramBrowser._activeTopicId);
            }
        });

        document.getElementById('tg-jump-btn')?.addEventListener('click', () => TelegramBrowser.handleQuickJump());
        document.getElementById('tg-jump-input')?.addEventListener('keydown', (e) => {
            if (e.key === 'Enter') TelegramBrowser.handleQuickJump();
        });

        document.getElementById('tg-dock-send-btn')?.addEventListener('click', () => TelegramBrowser.openDrawer());
        document.getElementById('tg-dock-clear-btn')?.addEventListener('click', () => TelegramBrowser.clearSelection());
        document.getElementById('tg-drawer-close-btn')?.addEventListener('click', () => TelegramBrowser.closeDrawer());
        document.getElementById('tg-confirm-ingest-btn')?.addEventListener('click', () => TelegramBrowser.confirmIngest());
        document.getElementById('tg-new-folder-btn')?.addEventListener('click', () => TelegramBrowser._createInlineFolder());
        document.getElementById('tg-browse-local-btn')?.addEventListener('click', () => TelegramBrowser._browseLocalDir());
        document.getElementById('tg-load-more-btn')?.addEventListener('click', () => TelegramBrowser.loadMoreMessages());

        document.querySelectorAll('input[name="tg-ingest-mode"]').forEach((radio) => {
            radio.addEventListener('change', () => TelegramBrowser._syncDrawerModeFields());
        });

        const msgContainer = document.getElementById('tg-message-container');
        if (msgContainer) {
            msgContainer.addEventListener('scroll', () => {
                if (!TelegramBrowser._hasMore || TelegramBrowser._isLoadingMore || TelegramBrowser._activeChatId === null) {
                    return;
                }
                const remaining = msgContainer.scrollHeight - msgContainer.scrollTop - msgContainer.clientHeight;
                if (remaining < 160) {
                    TelegramBrowser.loadMoreMessages();
                }
            });
        }
    },

    setViewMode(mode) {
        const nextMode = mode === 'grid' ? 'grid' : 'timeline';
        TelegramBrowser._viewMode = nextMode;
        const container = document.getElementById('tg-message-container');
        if (container) {
            container.classList.toggle('view-grid', nextMode === 'grid');
            container.classList.toggle('view-timeline', nextMode !== 'grid');
        }
        document.querySelectorAll('#page-telegram [data-tg-view]').forEach((btn) => {
            btn.classList.toggle('active', btn.dataset.tgView === nextMode);
        });
    },

    _syncDrawerModeFields() {
        const checkedMode = document.querySelector('input[name="tg-ingest-mode"]:checked')?.value || 'forward';
        const isLocal = checkedMode === 'local';
        document.getElementById('tg-cloud-folder-field')?.classList.toggle('hidden', isLocal);
        document.getElementById('tg-local-dir-field')?.classList.toggle('hidden', !isLocal);
        const confirmBtn = document.getElementById('tg-confirm-ingest-btn');
        if (confirmBtn) {
            confirmBtn.textContent = isLocal
                ? TelegramBrowser._t('telegram.btn_confirm_local_download', 'Download to Disk')
                : TelegramBrowser._t('telegram.btn_confirm_ingest', 'Start Ingest');
        }
    },

    async _initLocalDirIfEmpty() {
        const input = document.getElementById('tg-local-dir-input');
        if (!input || input.value.trim()) return;
        if (TelegramBrowser._localDir) {
            input.value = TelegramBrowser._localDir;
            return;
        }
        try {
            if (typeof ApiService?.getSettings === 'function') {
                const raw = await ApiService.getSettings();
                const settings = typeof raw === 'string' ? JSON.parse(raw) : (raw || {});
                const saved = String(settings.lastLocalIngestPath || settings.defaultDownloadPath || '').trim();
                if (saved) {
                    TelegramBrowser._localDir = saved;
                    input.value = saved;
                }
            }
        } catch (_err) {}
    },

    async _browseLocalDir() {
        if (typeof ApiService?.selectDirectory !== 'function') return;
        const chosen = await ApiService.selectDirectory(
            TelegramBrowser._t('telegram.dialog_select_local_dir', 'Select Download Folder')
        );
        if (!chosen) return;
        TelegramBrowser._localDir = String(chosen).trim();
        const input = document.getElementById('tg-local-dir-input');
        if (input) input.value = TelegramBrowser._localDir;
        if (typeof ApiService?.saveSetting === 'function') {
            ApiService.saveSetting('lastLocalIngestPath', TelegramBrowser._localDir);
        }
    },

    openDrawer() {
        if (TelegramBrowser._selectedMap.size === 0) return;
        const drawer = document.getElementById('tg-ingest-drawer');
        if (drawer) drawer.classList.remove('collapsed');

        const selected = Array.from(TelegramBrowser._selectedMap.values());
        const hasRestricted = Boolean(TelegramBrowser._activeDialogMeta?.noforwards)
            || selected.some((item) => Boolean(item.noforwards));
        const forwardRadio = document.querySelector('input[name="tg-ingest-mode"][value="forward"]');
        const encRadio = document.querySelector('input[name="tg-ingest-mode"][value="encrypted"]');
        const localRadio = document.querySelector('input[name="tg-ingest-mode"][value="local"]');
        const notice = document.getElementById('tg-noforwards-notice');
        if (forwardRadio) forwardRadio.disabled = hasRestricted;
        if (hasRestricted && encRadio && !localRadio?.checked) encRadio.checked = true;
        if (notice) notice.classList.toggle('hidden', !hasRestricted);

        TelegramBrowser._syncDrawerModeFields();
        TelegramBrowser._initLocalDirIfEmpty();
        TelegramBrowser._refreshFolderOptions();
    },

    closeDrawer() {
        document.getElementById('tg-ingest-drawer')?.classList.add('collapsed');
    },

    clearSelection() {
        TelegramBrowser._selectedMap.clear();
        document.querySelectorAll('#tg-message-list .tg-msg-card.selected').forEach((el) => {
            el.classList.remove('selected');
            const chk = el.querySelector('input[type="checkbox"]');
            if (chk) chk.checked = false;
        });
        TelegramBrowser._updateSelectionDock();
        TelegramBrowser.closeDrawer();
    },

    _updateSelectionDock() {
        const dock = document.getElementById('tg-selection-dock');
        const label = document.getElementById('tg-selected-count');
        const count = TelegramBrowser._selectedMap.size;
        if (dock) dock.classList.toggle('hidden', count === 0);
        if (label) {
            label.textContent = TelegramBrowser._t('telegram.selected_count', '{count} selected').replace(
                '{count}',
                String(count)
            );
        }
    },

    async loadDialogs(searchQuery = '') {
        if (typeof ApiService?.listTgDialogs !== 'function') return;
        const res = await ApiService.listTgDialogs(searchQuery);
        if (!res || !res.success) return;
        TelegramBrowser._dialogs = Array.isArray(res.dialogs) ? res.dialogs : [];
        TelegramBrowser._renderDialogs();
    },

    _renderDialogs() {
        const listEl = document.getElementById('tg-dialog-list');
        if (!listEl) return;
        listEl.innerHTML = '';
        for (const dlg of TelegramBrowser._dialogs) {
            const item = document.createElement('div');
            item.className = 'tg-dialog-item';
            if (String(TelegramBrowser._activeChatId) === String(dlg.id) && TelegramBrowser._activeTopicId === null) {
                item.classList.add('active');
            }
            item.dataset.chatId = String(dlg.id);
            item.innerHTML = `
                <div class="tg-dialog-title-row">
                    <span class="tg-dialog-title">${TelegramBrowser._esc(dlg.title)}</span>
                    <span class="tg-dialog-type-badge">${TelegramBrowser._esc(dlg.type || '')}</span>
                </div>
            `;
            item.addEventListener('click', () => TelegramBrowser.selectDialog(dlg));
            listEl.appendChild(item);

            if (dlg.is_forum && String(TelegramBrowser._activeChatId) === String(dlg.id) && Array.isArray(dlg._topics)) {
                const branch = document.createElement('div');
                branch.className = 'tg-topics-branch';
                for (const topic of dlg._topics) {
                    const tEl = document.createElement('div');
                    tEl.className = 'tg-topic-item';
                    if (TelegramBrowser._activeTopicId === topic.id) tEl.classList.add('active');
                    tEl.textContent = `# ${topic.title}`;
                    tEl.addEventListener('click', (e) => {
                        e.stopPropagation();
                        TelegramBrowser.loadMessages(dlg.id, topic.id);
                    });
                    branch.appendChild(tEl);
                }
                listEl.appendChild(branch);
            }
        }
    },

    async selectDialog(dialog) {
        if (String(TelegramBrowser._activeChatId) !== String(dialog.id) || TelegramBrowser._activeTopicId !== null) {
            TelegramBrowser.clearSelection();
        }
        TelegramBrowser._activeChatId = dialog.id;
        TelegramBrowser._activeTopicId = null;
        TelegramBrowser._activeDialogMeta = dialog;
        TelegramBrowser._highlightMsgId = null;
        if (dialog.is_forum && !Array.isArray(dialog._topics) && typeof ApiService?.listTgForumTopics === 'function') {
            const topRes = await ApiService.listTgForumTopics(String(dialog.id));
            if (topRes && topRes.success) {
                dialog._topics = topRes.topics || [];
            }
        }
        TelegramBrowser._renderDialogs();
        await TelegramBrowser.loadMessages(dialog.id, null);
    },

    _updateLoadMoreUI() {
        const wrap = document.getElementById('tg-load-more-wrap');
        const btn = document.getElementById('tg-load-more-btn');
        if (wrap) wrap.classList.toggle('hidden', !TelegramBrowser._hasMore);
        if (btn) btn.disabled = Boolean(TelegramBrowser._isLoadingMore);
    },

    async loadMoreMessages() {
        if (!TelegramBrowser._hasMore || TelegramBrowser._isLoadingMore || TelegramBrowser._activeChatId === null) {
            return;
        }
        await TelegramBrowser.loadMessages(TelegramBrowser._activeChatId, TelegramBrowser._activeTopicId, { append: true });
    },

    async loadMessages(chatId, topicId = null, options = {}) {
        if (typeof ApiService?.listTgMessages !== 'function') return;
        const append = Boolean(options && options.append);
        const aroundMsgId = options && options.aroundMsgId ? Number(options.aroundMsgId) : null;
        const normTopicId = topicId === undefined ? null : topicId;
        const contextChanged = String(TelegramBrowser._activeChatId) !== String(chatId)
            || TelegramBrowser._activeTopicId !== normTopicId;
        if (!append && contextChanged) {
            TelegramBrowser.clearSelection();
        }
        if (append && TelegramBrowser._isLoadingMore) return;

        TelegramBrowser._activeChatId = chatId;
        TelegramBrowser._activeTopicId = normTopicId;
        if (append) {
            TelegramBrowser._isLoadingMore = true;
            TelegramBrowser._updateLoadMoreUI();
        }
        try {
            const queryOpts = {
                topic_id: normTopicId,
                limit: 40,
                offset_id: append ? Number(TelegramBrowser._nextOffsetId || 0) : 0,
                media_filter: TelegramBrowser._mediaFilter,
                search_query: TelegramBrowser._searchQuery,
            };
            if (aroundMsgId && aroundMsgId > 0) {
                queryOpts.around_msg_id = aroundMsgId;
            }
            const res = await ApiService.listTgMessages(String(chatId), queryOpts);
            if (!res || !res.success) return;
            const incoming = Array.isArray(res.messages) ? res.messages : [];
            if (append) {
                const seen = new Set(TelegramBrowser._messages.map((m) => Number(m.msg_id)));
                for (const msg of incoming) {
                    if (!seen.has(Number(msg.msg_id))) {
                        TelegramBrowser._messages.push(msg);
                        seen.add(Number(msg.msg_id));
                    }
                }
            } else {
                TelegramBrowser._messages = incoming;
            }
            TelegramBrowser._nextOffsetId = Number(res.next_offset_id || 0);
            TelegramBrowser._hasMore = Boolean(res.has_more && TelegramBrowser._nextOffsetId > 0);
            TelegramBrowser._renderMessages();
        } finally {
            TelegramBrowser._isLoadingMore = false;
            TelegramBrowser._updateLoadMoreUI();
        }
    },

    _renderMessages() {
        const listEl = document.getElementById('tg-message-list');
        const emptyEl = document.getElementById('tg-empty-prompt');
        if (!listEl) return;
        listEl.innerHTML = '';

        if (TelegramBrowser._messages.length === 0) {
            if (emptyEl) {
                emptyEl.textContent = TelegramBrowser._t('telegram.empty_messages', 'No matching messages or media found.');
                emptyEl.classList.remove('hidden');
            }
            return;
        }
        if (emptyEl) emptyEl.classList.add('hidden');

        for (const msg of TelegramBrowser._messages) {
            const card = document.createElement('div');
            card.className = 'tg-msg-card';
            const selKey = `${msg.chat_id}:${msg.msg_id}`;
            if (TelegramBrowser._selectedMap.has(selKey)) card.classList.add('selected');
            if (TelegramBrowser._highlightMsgId && Number(TelegramBrowser._highlightMsgId) === Number(msg.msg_id)) {
                card.classList.add('is-highlighted');
            }
            card.dataset.chatId = String(msg.chat_id);
            card.dataset.msgId = String(msg.msg_id);

            const hasMedia = Boolean(msg.media_type);
            const titleText = msg.file_name || msg.media_type || `#${msg.msg_id}`;
            const thumbHtml = msg.thumb_url
                ? `<img src="${TelegramBrowser._esc(msg.thumb_url)}" alt="">`
                : `<i class="fas ${msg.media_type === 'video' ? 'fa-play-circle' : 'fa-file-alt'}"></i>`;

            card.innerHTML = `
                ${hasMedia ? `<input type="checkbox" class="tg-msg-check" ${TelegramBrowser._selectedMap.has(selKey) ? 'checked' : ''}>` : ''}
                ${hasMedia ? `<div class="tg-msg-thumb">${thumbHtml}</div>` : ''}
                <div class="tg-msg-body">
                    <div class="tg-msg-title">${TelegramBrowser._esc(titleText)}</div>
                    ${msg.text ? `<div class="tg-msg-text">${TelegramBrowser._esc(msg.text)}</div>` : ''}
                    <div class="tg-msg-meta">
                        <span>${TelegramBrowser._esc(msg.media_type || 'text')}</span>
                        ${msg.file_size ? `<span>${TelegramBrowser._esc(UIManager?.formatBytes?.(msg.file_size) || msg.file_size)}</span>` : ''}
                    </div>
                </div>
            `;

            const chk = card.querySelector('.tg-msg-check');
            if (chk) {
                chk.addEventListener('change', () => {
                    if (chk.checked) {
                        TelegramBrowser._selectedMap.set(selKey, msg);
                        card.classList.add('selected');
                    } else {
                        TelegramBrowser._selectedMap.delete(selKey);
                        card.classList.remove('selected');
                    }
                    TelegramBrowser._updateSelectionDock();
                });
            }

            const thumbEl = card.querySelector('.tg-msg-thumb');
            if (thumbEl && msg.media_type === 'video') {
                thumbEl.addEventListener('click', () => {
                    ApiService?.playTgPreviewVideo?.(String(msg.chat_id), msg.msg_id, titleText);
                });
            }
            listEl.appendChild(card);
        }

        if (TelegramBrowser._highlightMsgId) {
            const target = listEl.querySelector(`[data-msg-id="${TelegramBrowser._highlightMsgId}"]`);
            target?.scrollIntoView?.({ block: 'center', behavior: 'smooth' });
        }
    },

    async handleQuickJump() {
        const raw = document.getElementById('tg-jump-input')?.value?.trim() || '';
        await TelegramBrowser.jumpFromLink(raw);
    },

    async jumpFromLink(link) {
        const raw = String(link || '').trim();
        if (!raw || typeof ApiService?.resolveTgLink !== 'function') return;
        const res = await ApiService.resolveTgLink(raw);
        if (!res || !res.success || !res.target) {
            ToastManager?.error?.(TelegramBrowser._t('telegram.msg_invalid_link', 'Could not resolve Telegram link.'));
            return;
        }
        const target = res.target;
        const chatId = target.chat_id;
        if (chatId !== undefined && chatId !== null) {
            await TelegramBrowser.jumpToMessage(chatId, target.msg_id || 0, target.topic_id || null);
        } else {
            ToastManager?.error?.(TelegramBrowser._t('telegram.msg_invalid_link', 'Could not resolve Telegram link.'));
        }
    },

    async jumpToMessage(chatId, msgId = 0, topicId = null) {
        TelegramBrowser.init();
        const matchDlg = TelegramBrowser._dialogs.find((d) => String(d.id) === String(chatId));
        if (matchDlg) {
            TelegramBrowser._activeDialogMeta = matchDlg;
        } else if (String(TelegramBrowser._activeChatId) !== String(chatId)) {
            TelegramBrowser._activeDialogMeta = null;
        }
        TelegramBrowser._highlightMsgId = msgId || null;
        await TelegramBrowser.loadMessages(chatId, topicId, {
            append: false,
            aroundMsgId: msgId || null,
        });
    },

    async _refreshFolderOptions() {
        const selectEl = document.getElementById('tg-target-folder-select');
        if (!selectEl) return;
        let folders = typeof AppState !== 'undefined' && Array.isArray(AppState.folderTreeData) ? AppState.folderTreeData : [];
        if (folders.length === 0 && typeof ApiService?.getFolderTreeData === 'function') {
            const loaded = await ApiService.getFolderTreeData();
            if (Array.isArray(loaded)) folders = loaded;
        }
        selectEl.innerHTML = '';
        for (const folder of folders) {
            if (typeof UIManager !== 'undefined' && UIManager.isInsideSharedZone?.(folder.id, AppState?.folderMap)) {
                continue;
            }
            const opt = document.createElement('option');
            opt.value = String(folder.id);
            opt.textContent = UIManager?.getFolderDisplayName?.(folder) || folder.name || String(folder.id);
            selectEl.appendChild(opt);
        }
    },

    async _createInlineFolder() {
        const selectEl = document.getElementById('tg-target-folder-select');
        const parentId = Number(selectEl?.value) || AppState?.currentFolderId;
        if (!parentId || typeof ApiService?.createFolder !== 'function') return;
        const folderName = await UIModals?.showPrompt?.(
            TelegramBrowser._t('main.new_create_folder', 'Create Folder'),
            TelegramBrowser._t('dialog.prompt_msg', 'Enter folder name:')
        );
        if (!folderName) return;
        const res = await ApiService.createFolder(parentId, folderName);
        if (res && res.success) {
            await TelegramBrowser._refreshFolderOptions();
            if (selectEl && res.folder?.id) selectEl.value = String(res.folder.id);
        }
    },

    async confirmIngest() {
        const items = Array.from(TelegramBrowser._selectedMap.values());
        if (items.length === 0 || typeof ApiService?.enqueueTelegramIngest !== 'function') return;
        const checkedMode = document.querySelector('input[name="tg-ingest-mode"]:checked')?.value || 'forward';
        const isLocal = checkedMode === 'local';
        const folderId = isLocal ? null : (Number(document.getElementById('tg-target-folder-select')?.value) || null);
        const localDir = isLocal ? (document.getElementById('tg-local-dir-input')?.value?.trim() || TelegramBrowser._localDir || null) : null;
        const res = await ApiService.enqueueTelegramIngest({
            items: items.map((m) => ({
                chat_id: m.chat_id,
                msg_id: m.msg_id,
                file_name: m.file_name,
                file_size: m.file_size || 0,
            })),
            target_folder_id: folderId,
            mode: checkedMode,
            local_dir: localDir,
        });
        if (res && res.success) {
            if (isLocal) {
                ToastManager?.success?.(
                    TelegramBrowser._t('telegram.msg_local_download_started', 'Download queued. Track live progress in Transfers -> Downloads.')
                );
            } else {
                ToastManager?.success?.(TelegramBrowser._t('telegram.msg_ingest_started', 'Ingest queued.'));
            }
            TelegramBrowser.clearSelection();
        } else {
            UIManager?.handleBackendError?.(res);
        }
    },
};
window.TelegramBrowser = TelegramBrowser;
