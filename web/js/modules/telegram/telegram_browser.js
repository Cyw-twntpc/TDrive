/**
 * @fileoverview Controls the Telegram Resource Browser (#page-telegram),
 * supporting dialog/forum browsing, Chat Timeline (default) <-> Pure Media Grid
 * switching, /tg_thumb/ & /tg_preview/ playback, Smart Multi-Select, the
 * in-page photo lightbox, and the collapsed-by-default right confirmation drawer.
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
    _firstUnreadMsgId: null,
    _hasMoreNewer: false,
    _newerOffsetId: 0,
    _isLoadingNewer: false,
    _loadingNewerSeq: null,
    _activeFileModalMsg: null,
    _dialogsNextOffsetDate: 0,
    _dialogsHasMore: false,
    _isLoadingMoreDialogs: false,
    _dialogSearchQuery: '',
    _chatCache: new Map(),
    _CHAT_CACHE_MAX: 20,
    _CHAT_CACHE_STALE_MS: 30000,
    _localDir: '',
    _dialogFilter: 'all',
    _selectableOrder: [],
    _photoItems: [],
    _lastSelectedKey: null,
    _dialogSearchTimer: null,
    _loadSeq: 0,
    _dialogSeq: 0,
    _swrRefreshedKeys: new Set(),
    _topicSwrInFlight: new Set(),
    _loadingMoreSeq: null,
    _replyHighlightTimer: null,
    _pageObserver: null,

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

    _el(tag, className, text) {
        const el = document.createElement(tag);
        if (className) el.className = className;
        if (text !== undefined && text !== null) el.textContent = String(text);
        return el;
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
        TelegramBrowser._bindDialogEvents();
        TelegramBrowser._bindMessageEvents();
        TelegramBrowser._bindDrawerEvents();
        TelegramBrowser._bindFileModalEvents();
        TelegramBrowser._bindScrollEvents();
        TelegramBrowser._bindSelectionDismissHandler();
        TelegramBrowser._bindPageVisibilityObserver();
        TelegramBrowser._updateSelectionDock();
        TelegramBrowser._syncFilterToggleIndicator();
    },

    /** Pause inline audio and close overlays whenever #page-telegram is hidden. */
    _bindPageVisibilityObserver() {
        const pageEl = document.getElementById('page-telegram');
        if (!pageEl || typeof MutationObserver === 'undefined' || TelegramBrowser._pageObserver) return;
        TelegramBrowser._pageObserver = new MutationObserver(() => {
            if (pageEl.classList.contains('hidden')) {
                TelegramMediaViewer?.stopAudio?.();
                TelegramMediaViewer?.closeLightbox?.();
                TelegramBrowser.closeFileActionModal();
                if (typeof ContextMenuManager !== 'undefined') ContextMenuManager?.hide?.();
            }
        });
        TelegramBrowser._pageObserver.observe(pageEl, { attributes: true, attributeFilter: ['class'] });
    },

    /** Clear stuck text selections on left-click outside selectable message text or inputs. */
    _bindSelectionDismissHandler() {
        const pageEl = document.getElementById('page-telegram');
        if (!pageEl) return;
        pageEl.addEventListener('mousedown', (e) => {
            if (e.button !== 0) return;
            const target = e.target;
            if (target && target.closest && target.closest(
                'input, textarea, [contenteditable="true"], .tg-bubble-text, .tg-file-modal-selectable, #tdrive-context-menu'
            )) {
                return;
            }
            const sel = typeof window !== 'undefined' && typeof window.getSelection === 'function'
                ? window.getSelection()
                : null;
            if (sel && !sel.isCollapsed) {
                sel.removeAllRanges();
            }
        });
    },

    /** Toggle or force the collapsible message search & media-filter strip. */
    toggleFilterBar(forceOpen = null) {
        const bar = document.getElementById('tg-filter-bar');
        const btn = document.getElementById('tg-search-filter-toggle-btn');
        if (!bar) return;
        const willOpen = forceOpen === null ? bar.classList.contains('hidden') : Boolean(forceOpen);
        bar.classList.toggle('hidden', !willOpen);
        if (btn) btn.classList.toggle('active', willOpen);
    },

    /** Show an accent dot on the header filter toggle when a filter or search is active. */
    _syncFilterToggleIndicator() {
        const dot = document.querySelector('#tg-search-filter-toggle-btn .tg-filter-active-dot');
        if (!dot) return;
        const filtered = (TelegramBrowser._mediaFilter && TelegramBrowser._mediaFilter !== 'all')
            || Boolean(String(TelegramBrowser._searchQuery || '').trim());
        dot.classList.toggle('hidden', !filtered);
    },

    _bindDialogEvents() {
        const search = document.getElementById('tg-dialog-search');
        search?.addEventListener('input', (e) => {
            const val = e.target.value || '';
            if (TelegramBrowser._dialogSearchTimer) clearTimeout(TelegramBrowser._dialogSearchTimer);
            TelegramBrowser._dialogSearchTimer = setTimeout(() => {
                TelegramBrowser._dialogSearchTimer = null;
                TelegramBrowser.loadDialogs(val);
            }, 250);
        });

        const jumpToggle = document.getElementById('tg-jump-toggle-btn');
        const jumpBar = document.getElementById('tg-jump-bar');
        jumpToggle?.addEventListener('click', () => {
            if (!jumpBar) return;
            const nowHidden = jumpBar.classList.toggle('hidden');
            if (!nowHidden) document.getElementById('tg-jump-input')?.focus();
        });

        document.querySelectorAll('#page-telegram [data-tg-dialog-filter]').forEach((btn) => {
            btn.addEventListener('click', () => {
                TelegramBrowser._dialogFilter = btn.dataset.tgDialogFilter || 'all';
                document.querySelectorAll('#page-telegram [data-tg-dialog-filter]').forEach((el) => {
                    el.classList.toggle('active', el === btn);
                });
                TelegramBrowser._renderDialogs();
            });
        });

        document.getElementById('tg-jump-btn')?.addEventListener('click', () => TelegramBrowser.handleQuickJump());
        document.getElementById('tg-jump-input')?.addEventListener('keydown', (e) => {
            if (e.key === 'Enter') TelegramBrowser.handleQuickJump();
        });
    },

    _bindMessageEvents() {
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
                TelegramBrowser._syncFilterToggleIndicator();
                if (TelegramBrowser._activeChatId !== null) {
                    TelegramBrowser.loadMessages(TelegramBrowser._activeChatId, TelegramBrowser._activeTopicId);
                }
            });
        });

        document.getElementById('tg-search-filter-toggle-btn')?.addEventListener('click', () => {
            TelegramBrowser.toggleFilterBar();
            const bar = document.getElementById('tg-filter-bar');
            if (bar && !bar.classList.contains('hidden')) {
                document.getElementById('tg-msg-search')?.focus();
            }
        });

        const msgSearch = document.getElementById('tg-msg-search');
        const msgClear = document.getElementById('tg-msg-search-clear');
        const syncClear = () => {
            if (msgSearch && msgClear) msgClear.classList.toggle('hidden', !msgSearch.value.trim());
        };
        msgSearch?.addEventListener('input', syncClear);
        msgSearch?.addEventListener('keydown', (e) => {
            if (e.key === 'Enter' && TelegramBrowser._activeChatId !== null) {
                TelegramBrowser._searchQuery = e.target.value || '';
                TelegramBrowser._syncFilterToggleIndicator();
                TelegramBrowser.loadMessages(TelegramBrowser._activeChatId, TelegramBrowser._activeTopicId);
            } else if (e.key === 'Escape') {
                e.stopPropagation();
                if (msgSearch.value.trim() || TelegramBrowser._searchQuery) {
                    msgSearch.value = '';
                    syncClear();
                    TelegramBrowser._searchQuery = '';
                    TelegramBrowser._syncFilterToggleIndicator();
                    if (TelegramBrowser._activeChatId !== null) {
                        TelegramBrowser.loadMessages(TelegramBrowser._activeChatId, TelegramBrowser._activeTopicId);
                    }
                } else {
                    TelegramBrowser.toggleFilterBar(false);
                }
            }
        });
        msgClear?.addEventListener('click', () => {
            if (msgSearch) msgSearch.value = '';
            syncClear();
            TelegramBrowser._searchQuery = '';
            TelegramBrowser._syncFilterToggleIndicator();
            if (TelegramBrowser._activeChatId !== null) {
                TelegramBrowser.loadMessages(TelegramBrowser._activeChatId, TelegramBrowser._activeTopicId);
            }
        });

        document.getElementById('tg-select-all-btn')?.addEventListener('click', () => {
            TelegramBrowser.toggleSelectAllMedia();
        });
        document.getElementById('tg-refresh-chat-btn')?.addEventListener('click', () => {
            if (TelegramBrowser._activeChatId !== null) {
                TelegramBrowser.loadMessages(TelegramBrowser._activeChatId, TelegramBrowser._activeTopicId, { forceRefresh: true });
            }
        });
        document.getElementById('tg-scroll-bottom-btn')?.addEventListener('click', () => {
            if (TelegramBrowser._hasMoreNewer && TelegramBrowser._activeChatId !== null) {
                TelegramBrowser._firstUnreadMsgId = null;
                TelegramBrowser.loadMessages(TelegramBrowser._activeChatId, TelegramBrowser._activeTopicId, { forceRefresh: true });
                return;
            }
            const container = document.getElementById('tg-message-container');
            if (!container) return;
            if (typeof container.scrollTo === 'function') {
                container.scrollTo({ top: container.scrollHeight, behavior: 'smooth' });
            } else {
                container.scrollTop = container.scrollHeight;
            }
        });
        document.getElementById('tg-load-more-btn')?.addEventListener('click', () => TelegramBrowser.loadMoreMessages());
    },

    _bindDrawerEvents() {
        document.querySelectorAll('#tg-selection-dock [data-tg-dock-mode]').forEach((btn) => {
            btn.addEventListener('click', () => {
                if (btn.disabled) return;
                TelegramBrowser.openDrawer(btn.dataset.tgDockMode || null);
            });
        });
        document.getElementById('tg-dock-clear-btn')?.addEventListener('click', () => TelegramBrowser.clearSelection());
        document.getElementById('tg-drawer-close-btn')?.addEventListener('click', () => TelegramBrowser.closeDrawer());
        document.getElementById('tg-confirm-ingest-btn')?.addEventListener('click', () => TelegramBrowser.confirmIngest());
        document.getElementById('tg-new-folder-btn')?.addEventListener('click', () => TelegramBrowser._createInlineFolder());
        document.getElementById('tg-browse-local-btn')?.addEventListener('click', () => TelegramBrowser._browseLocalDir());

        document.querySelectorAll('input[name="tg-ingest-mode"]').forEach((radio) => {
            radio.addEventListener('change', () => TelegramBrowser._syncDrawerModeFields());
        });
    },

    /** Wire controls inside the File Info & Quick Action modal. */
    _bindFileModalEvents() {
        document.getElementById('tg-file-modal-backdrop')?.addEventListener('click', () => TelegramBrowser.closeFileActionModal());
        document.getElementById('tg-file-modal-close-btn')?.addEventListener('click', () => TelegramBrowser.closeFileActionModal());
        document.getElementById('tg-file-modal-copy-btn')?.addEventListener('click', () => {
            const msg = TelegramBrowser._activeFileModalMsg;
            if (!msg) return;
            const fileName = String(msg.file_name || `${msg.media_subtype || msg.media_type || 'file'}_${msg.msg_id || ''}`);
            TelegramBrowser._copyText(fileName);
        });
        document.getElementById('tg-file-modal-select-btn')?.addEventListener('click', () => {
            const msg = TelegramBrowser._activeFileModalMsg;
            if (!msg) return;
            TelegramBrowser.toggleSelectMessage(msg, null);
            TelegramBrowser._syncFileModalSelectBtn(msg);
        });
        document.querySelectorAll('#tg-file-action-modal [data-tg-file-mode]').forEach((btn) => {
            btn.addEventListener('click', () => {
                if (btn.disabled) return;
                const msg = TelegramBrowser._activeFileModalMsg;
                const mode = btn.dataset.tgFileMode || 'forward';
                if (!msg) return;
                const key = `${msg.chat_id}:${msg.msg_id}`;
                if (!TelegramBrowser._selectedMap.has(key)) {
                    TelegramBrowser.toggleSelectMessage(msg, true);
                }
                TelegramBrowser.closeFileActionModal();
                TelegramBrowser.openDrawer(mode);
            });
        });
    },

    _syncFileModalSelectBtn(msg) {
        return TelegramIngestActions.syncFileModalSelectBtn(TelegramBrowser, msg);
    },

    openFileActionModal(msg) {
        return TelegramIngestActions.openFileActionModal(TelegramBrowser, msg);
    },

    closeFileActionModal() {
        return TelegramIngestActions.closeFileActionModal(TelegramBrowser);
    },

    _bindScrollEvents() {
        const msgContainer = document.getElementById('tg-message-container');
        if (msgContainer) {
            msgContainer.addEventListener('scroll', () => {
                if (typeof ContextMenuManager !== 'undefined') ContextMenuManager?.hide?.();
                TelegramBrowser._syncScrollBottomButton();
                if (TelegramBrowser._activeChatId === null) return;
                const remaining = msgContainer.scrollHeight - msgContainer.scrollTop - msgContainer.clientHeight;
                if (TelegramBrowser._viewMode === 'timeline') {
                    if (TelegramBrowser._hasMore && !TelegramBrowser._isLoadingMore && msgContainer.scrollTop < 160) {
                        TelegramBrowser.loadMoreMessages();
                    } else if (TelegramBrowser._hasMoreNewer && !TelegramBrowser._isLoadingNewer && remaining < 160) {
                        TelegramBrowser.loadNewerMessages();
                    }
                } else if (TelegramBrowser._hasMore && !TelegramBrowser._isLoadingMore && remaining < 160) {
                    TelegramBrowser.loadMoreMessages();
                }
            });
        }
        const dialogList = document.getElementById('tg-dialog-list');
        if (dialogList) {
            dialogList.addEventListener('scroll', () => {
                const remaining = dialogList.scrollHeight - dialogList.scrollTop - dialogList.clientHeight;
                if (remaining < 120) TelegramBrowser.loadMoreDialogs();
            });
        }
    },

    _syncScrollBottomButton() {
        const btn = document.getElementById('tg-scroll-bottom-btn');
        const container = document.getElementById('tg-message-container');
        if (!btn || !container) return;
        if (TelegramBrowser._viewMode !== 'timeline') {
            btn.classList.add('hidden');
            return;
        }
        const remaining = container.scrollHeight - container.scrollTop - container.clientHeight;
        btn.classList.toggle('hidden', remaining <= 240 && !TelegramBrowser._hasMoreNewer);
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
        const loadMoreBtn = document.getElementById('tg-load-more-btn');
        if (loadMoreBtn) {
            loadMoreBtn.textContent = nextMode === 'grid'
                ? TelegramBrowser._t('telegram.btn_load_more', 'Load More Messages')
                : TelegramBrowser._t('telegram.btn_load_older', 'Load Older Messages');
        }
        TelegramBrowser._renderMessages({ scrollToBottom: nextMode === 'timeline', animateEnter: true });
        TelegramBrowser._syncScrollBottomButton();
    },

    _syncDrawerModeFields() {
        return TelegramIngestActions.syncDrawerModeFields(TelegramBrowser);
    },

    async _initLocalDirIfEmpty() {
        return TelegramIngestActions.initLocalDirIfEmpty(TelegramBrowser);
    },

    async _browseLocalDir() {
        return TelegramIngestActions.browseLocalDir(TelegramBrowser);
    },

    openDrawer(preferredMode = null) {
        return TelegramIngestActions.openDrawer(TelegramBrowser, preferredMode);
    },

    closeDrawer() {
        return TelegramIngestActions.closeDrawer();
    },

    clearSelection() {
        return TelegramIngestActions.clearSelection(TelegramBrowser);
    },

    _updateSelectionDock() {
        return TelegramIngestActions.updateSelectionDock(TelegramBrowser);
    },

    _updateSelectAllButton() {
        return TelegramIngestActions.updateSelectAllButton(TelegramBrowser);
    },

    _syncSelectionDom() {
        return TelegramIngestActions.syncSelectionDom(TelegramBrowser);
    },

    _syncAlbumButtons() {
        return TelegramIngestActions.syncAlbumButtons(TelegramBrowser);
    },

    toggleSelectAlbum(items, shouldSelect) {
        return TelegramIngestActions.toggleSelectAlbum(TelegramBrowser, items, shouldSelect);
    },

    toggleSelectMessage(msg, explicitChecked = null) {
        return TelegramIngestActions.toggleSelectMessage(TelegramBrowser, msg, explicitChecked);
    },

    selectRangeTo(msg) {
        return TelegramIngestActions.selectRangeTo(TelegramBrowser, msg);
    },

    toggleSelectAllMedia() {
        return TelegramIngestActions.toggleSelectAllMedia(TelegramBrowser);
    },

    jumpToReply(replyMsgId) {
        if (replyMsgId === undefined || replyMsgId === null) return;
        const listEl = document.getElementById('tg-message-list');
        const idStr = String(replyMsgId);
        const target = listEl
            ? Array.from(listEl.querySelectorAll('.tg-msg-card[data-msg-id]'))
                .find((el) => String(el.dataset.msgId) === idStr)
            : null;
        if (target) {
            target.scrollIntoView?.({ block: 'center', behavior: 'smooth' });
            listEl.querySelectorAll('.tg-msg-card.is-highlighted').forEach((el) => {
                el.classList.remove('is-highlighted');
            });
            target.classList.add('is-highlighted');
            if (TelegramBrowser._replyHighlightTimer) clearTimeout(TelegramBrowser._replyHighlightTimer);
            TelegramBrowser._replyHighlightTimer = setTimeout(() => {
                target.classList.remove('is-highlighted');
                TelegramBrowser._replyHighlightTimer = null;
            }, 2400);
            return;
        }
        if (TelegramBrowser._activeChatId !== null) {
            TelegramBrowser.jumpToMessage(TelegramBrowser._activeChatId, Number(replyMsgId), TelegramBrowser._activeTopicId);
        }
    },

    _setDialogLoading(text, isInitial = false) {
        return TelegramDialogList.setDialogLoading(TelegramBrowser, text, isInitial);
    },

    _messagesFingerprint(list) {
        const arr = Array.isArray(list) ? list : [];
        return arr.map((m) => `${m?.msg_id ?? ''}:${m?.text ?? ''}:${m?.file_name ?? ''}:${m?.file_size ?? 0}`).join('|');
    },

    async loadDialogs(searchQuery = '', options = {}) {
        return TelegramDialogList.loadDialogs(TelegramBrowser, searchQuery, options);
    },

    async loadMoreDialogs() {
        return TelegramDialogList.loadMoreDialogs(TelegramBrowser);
    },

    _dialogMatchesFilter(dialog) {
        return TelegramDialogList.dialogMatchesFilter(TelegramBrowser, dialog);
    },

    _dialogMediaLabel(subtype) {
        return TelegramDialogList.dialogMediaLabel(TelegramBrowser, subtype);
    },

    _buildDialogPreview(dlg) {
        return TelegramDialogList.buildDialogPreview(TelegramBrowser, dlg);
    },

    _renderDialogs() {
        return TelegramDialogList.renderDialogs(TelegramBrowser);
    },

    _renderChatHeader() {
        return TelegramDialogList.renderChatHeader(TelegramBrowser);
    },

    _syncDialogMetaForChat(chatId) {
        return TelegramDialogList.syncDialogMetaForChat(TelegramBrowser, chatId);
    },

    async selectDialog(dialog) {
        return TelegramDialogList.selectDialog(TelegramBrowser, dialog);
    },

    /** Show or clear shimmer skeleton rows inside the message list. */
    _setMessageLoading(show, text) {
        const listEl = document.getElementById('tg-message-list');
        if (!listEl) return;
        listEl.querySelectorAll('.tg-msg-skeleton-row, .tg-msg-loading').forEach((el) => el.remove());
        if (!show) {
            listEl.removeAttribute('aria-busy');
            listEl.removeAttribute('aria-label');
            if (TelegramBrowser._messages.length === 0) {
                TelegramBrowser._renderEmptyState();
            }
            return;
        }
        const emptyEl = document.getElementById('tg-empty-prompt');
        if (emptyEl) emptyEl.classList.add('hidden');
        listEl.setAttribute('aria-busy', 'true');
        listEl.setAttribute(
            'aria-label',
            text || TelegramBrowser._t('telegram.loading_messages', 'Loading messages...')
        );
        for (let i = 0; i < 5; i += 1) {
            const row = TelegramBrowser._el(
                'div',
                `tg-msg-skeleton-row ${i % 2 === 0 ? 'is-incoming' : 'is-outgoing'}`
            );
            row.appendChild(TelegramBrowser._el('div', 'tg-msg-skeleton-bubble'));
            listEl.appendChild(row);
        }
    },

    /** Build the cache key for a chat/topic/filter/search combination. */
    _chatCacheKey(chatId, topicId, mediaFilter, searchQuery) {
        const topicPart = topicId === null || topicId === undefined ? '' : String(topicId);
        return `${String(chatId)}|${topicPart}|${String(mediaFilter || 'all')}|${String(searchQuery || '')}`;
    },

    /** Store a chat cache entry and evict the least-recently-used entry past the limit. */
    _chatCacheSet(key, entry) {
        const cache = TelegramBrowser._chatCache;
        if (cache.has(key)) cache.delete(key);
        cache.set(key, entry);
        while (cache.size > TelegramBrowser._CHAT_CACHE_MAX) {
            const oldestKey = cache.keys().next().value;
            cache.delete(oldestKey);
        }
    },

    _updateLoadMoreUI() {
        const wrap = document.getElementById('tg-load-more-wrap');
        const btn = document.getElementById('tg-load-more-btn');
        if (wrap) wrap.classList.toggle('hidden', !TelegramBrowser._hasMore);
        if (btn) btn.disabled = Boolean(TelegramBrowser._isLoadingMore);
    },

    /** Capture the first visible message anchor inside the scroll container. */
    _captureScrollAnchor(container) {
        if (!container) return null;
        const containerRect = container.getBoundingClientRect ? container.getBoundingClientRect() : null;
        const topEdge = containerRect ? containerRect.top + 1 : 1;
        const nodes = container.querySelectorAll ? container.querySelectorAll('[data-msg-id]') : [];
        let anchorMsgId = null;
        let anchorOffsetTop = 0;
        for (const node of nodes) {
            if (!node.getBoundingClientRect) continue;
            const rect = node.getBoundingClientRect();
            if (rect.bottom > topEdge) {
                anchorMsgId = node.dataset ? node.dataset.msgId : null;
                anchorOffsetTop = rect.top - (containerRect ? containerRect.top : 0);
                break;
            }
        }
        return {
            msgId: anchorMsgId,
            offsetTop: anchorOffsetTop,
            scrollTop: Number(container.scrollTop) || 0,
            scrollHeight: Number(container.scrollHeight) || 0,
        };
    },

    /** Restore scroll position relative to a previously captured message anchor. */
    _restoreScrollAnchor(container, anchor) {
        if (!container || !anchor) return;
        if (anchor.msgId && container.querySelector && container.getBoundingClientRect) {
            const el = container.querySelector(`[data-msg-id="${anchor.msgId}"]`);
            if (el && el.getBoundingClientRect) {
                const containerTop = container.getBoundingClientRect().top;
                const newOffsetTop = el.getBoundingClientRect().top - containerTop;
                container.scrollTop += (newOffsetTop - anchor.offsetTop);
                return;
            }
        }
        const prevHeight = Number(anchor.scrollHeight) || 0;
        const prevTop = Number(anchor.scrollTop) || 0;
        container.scrollTop = prevTop + (container.scrollHeight - prevHeight);
    },

    /** Compensate scrollTop when an element above the viewport changes height (e.g. thumb fallback). */
    _adjustScrollForElementAboveViewport(el, prevHeight) {
        const container = document.getElementById('tg-message-container');
        if (!container || !el || !container.contains(el)) return;
        if (!container.getBoundingClientRect || !el.getBoundingClientRect) return;
        const cRect = container.getBoundingClientRect();
        const eRect = el.getBoundingClientRect();
        if (eRect.bottom <= cRect.top + 1) {
            const delta = eRect.height - (Number(prevHeight) || 0);
            if (Math.abs(delta) > 0.5) container.scrollTop += delta;
        }
    },

    /** Merge incoming message arrays by msg_id (fresh metadata wins) sorted descending. */
    _mergeMessages(existing, incoming) {
        const map = new Map();
        for (const msg of Array.isArray(existing) ? existing : []) {
            if (msg && msg.msg_id !== undefined && msg.msg_id !== null) {
                map.set(Number(msg.msg_id), msg);
            }
        }
        for (const msg of Array.isArray(incoming) ? incoming : []) {
            if (msg && msg.msg_id !== undefined && msg.msg_id !== null) {
                map.set(Number(msg.msg_id), msg);
            }
        }
        return Array.from(map.values()).sort((a, b) => Number(b.msg_id) - Number(a.msg_id));
    },

    async loadMoreMessages() {
        if (!TelegramBrowser._hasMore || TelegramBrowser._isLoadingMore || TelegramBrowser._activeChatId === null) {
            return;
        }
        await TelegramBrowser.loadMessages(
            TelegramBrowser._activeChatId,
            TelegramBrowser._activeTopicId,
            { append: true }
        );
    },

    async loadNewerMessages() {
        if (
            !TelegramBrowser._hasMoreNewer
            || TelegramBrowser._isLoadingNewer
            || TelegramBrowser._activeChatId === null
            || !(TelegramBrowser._newerOffsetId > 0)
        ) {
            return;
        }
        await TelegramBrowser.loadMessages(
            TelegramBrowser._activeChatId,
            TelegramBrowser._activeTopicId,
            { appendNewer: true }
        );
    },

    async loadMessages(chatId, topicId = null, options = {}) {
        if (typeof ApiService?.listTgMessages !== 'function') return;
        const opts = options || {};
        const append = Boolean(opts.append);
        const appendNewer = Boolean(opts.appendNewer);
        const isIncremental = append || appendNewer;
        const aroundMsgId = opts.aroundMsgId ? Number(opts.aroundMsgId) : null;
        const unreadAfterMsgId = opts.unreadAfterMsgId ? Number(opts.unreadAfterMsgId) : null;
        const forceRefresh = Boolean(opts.forceRefresh);
        const normTopicId = topicId === undefined ? null : topicId;
        const contextChanged = String(TelegramBrowser._activeChatId) !== String(chatId)
            || TelegramBrowser._activeTopicId !== normTopicId;
        if (!isIncremental && contextChanged) {
            TelegramMediaViewer?.stopAudio?.();
            TelegramMediaViewer?.closeLightbox?.();
            TelegramBrowser.closeFileActionModal();
            TelegramBrowser.clearSelection();
            if (typeof ContextMenuManager !== 'undefined') ContextMenuManager?.hide?.();
        }
        if (append && TelegramBrowser._isLoadingMore) return;
        if (appendNewer && TelegramBrowser._isLoadingNewer) return;

        const seq = ++TelegramBrowser._loadSeq;
        const cacheKey = TelegramBrowser._chatCacheKey(
            chatId, normTopicId, TelegramBrowser._mediaFilter, TelegramBrowser._searchQuery
        );
        const msgSwrKey = `msgs|${cacheKey}`;
        if (forceRefresh) {
            TelegramBrowser._swrRefreshedKeys.delete(msgSwrKey);
        }
        TelegramBrowser._activeChatId = chatId;
        TelegramBrowser._activeTopicId = normTopicId;
        if (!isIncremental) TelegramBrowser._syncDialogMetaForChat(chatId);

        let silent = false;
        if (!isIncremental && !aroundMsgId && !unreadAfterMsgId && !forceRefresh) {
            const cached = TelegramBrowser._chatCache.get(cacheKey);
            if (cached) {
                TelegramBrowser._chatCache.delete(cacheKey);
                TelegramBrowser._chatCache.set(cacheKey, cached);
                TelegramBrowser._messages = Array.isArray(cached.messages) ? cached.messages.slice() : [];
                TelegramBrowser._nextOffsetId = Number(cached.nextOffsetId || 0);
                TelegramBrowser._hasMore = Boolean(cached.hasMore);
                TelegramBrowser._hasMoreNewer = false;
                TelegramBrowser._newerOffsetId = 0;
                TelegramBrowser._firstUnreadMsgId = null;
                TelegramBrowser._isLoadingMore = false;
                TelegramBrowser._loadingMoreSeq = null;
                TelegramBrowser._isLoadingNewer = false;
                TelegramBrowser._loadingNewerSeq = null;
                TelegramBrowser._renderMessages({
                    scrollToBottom: TelegramBrowser._viewMode === 'timeline' && !TelegramBrowser._highlightMsgId,
                    animateEnter: true,
                });
                TelegramBrowser._renderChatHeader();
                TelegramBrowser._updateLoadMoreUI();
                const age = Date.now() - Number(cached.cachedAt || 0);
                if (age <= TelegramBrowser._CHAT_CACHE_STALE_MS) return;
                silent = true;
            }
        }

        if (!isIncremental && !silent) {
            TelegramBrowser._hasMore = false;
            TelegramBrowser._hasMoreNewer = false;
            TelegramBrowser._newerOffsetId = 0;
            TelegramBrowser._firstUnreadMsgId = null;
            TelegramBrowser._isLoadingMore = false;
            TelegramBrowser._isLoadingNewer = false;
            TelegramBrowser._updateLoadMoreUI();
            TelegramBrowser._setMessageLoading(true);
        } else if (append) {
            TelegramBrowser._isLoadingMore = true;
            TelegramBrowser._loadingMoreSeq = seq;
            TelegramBrowser._updateLoadMoreUI();
        } else if (appendNewer) {
            TelegramBrowser._isLoadingNewer = true;
            TelegramBrowser._loadingNewerSeq = seq;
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
            } else if (unreadAfterMsgId && unreadAfterMsgId > 0) {
                queryOpts.unread_after_msg_id = unreadAfterMsgId;
            } else if (appendNewer) {
                queryOpts.min_id = Number(TelegramBrowser._newerOffsetId || 0);
            }
            if (silent || forceRefresh) {
                queryOpts.force_refresh = true;
            }
            const res = await ApiService.listTgMessages(String(chatId), queryOpts);
            if (seq !== TelegramBrowser._loadSeq) return;
            if (!res || !res.success) return;
            const incoming = Array.isArray(res.messages) ? res.messages : [];
            const container = document.getElementById('tg-message-container');
            const anchor = (isIncremental || silent) && TelegramBrowser._viewMode === 'timeline'
                ? TelegramBrowser._captureScrollAnchor(container)
                : null;
            const prevScrollHeight = container ? container.scrollHeight : 0;
            const prevScrollTop = container ? container.scrollTop : 0;

            if (append) {
                TelegramBrowser._messages = TelegramBrowser._mergeMessages(TelegramBrowser._messages, incoming);
                TelegramBrowser._nextOffsetId = Number(res.next_offset_id || 0);
                TelegramBrowser._hasMore = Boolean(res.has_more && TelegramBrowser._nextOffsetId > 0);
            } else if (appendNewer) {
                TelegramBrowser._messages = TelegramBrowser._mergeMessages(TelegramBrowser._messages, incoming);
                const nextNewer = Number(res.newer_offset_id || 0);
                if (nextNewer > TelegramBrowser._newerOffsetId) TelegramBrowser._newerOffsetId = nextNewer;
                TelegramBrowser._hasMoreNewer = Boolean(res.has_more_newer && TelegramBrowser._newerOffsetId > 0);
            } else if (silent) {
                TelegramBrowser._messages = TelegramBrowser._mergeMessages(TelegramBrowser._messages, incoming);
                if (!TelegramBrowser._nextOffsetId) {
                    TelegramBrowser._nextOffsetId = Number(res.next_offset_id || 0);
                    TelegramBrowser._hasMore = Boolean(res.has_more && TelegramBrowser._nextOffsetId > 0);
                }
            } else {
                TelegramBrowser._messages = incoming;
                TelegramBrowser._nextOffsetId = Number(res.next_offset_id || 0);
                TelegramBrowser._hasMore = Boolean(res.has_more && TelegramBrowser._nextOffsetId > 0);
                TelegramBrowser._newerOffsetId = Number(res.newer_offset_id || 0);
                TelegramBrowser._hasMoreNewer = Boolean(res.has_more_newer && TelegramBrowser._newerOffsetId > 0);
                const unreadId = Number(res.first_unread_msg_id || 0);
                TelegramBrowser._firstUnreadMsgId = unreadId > 0 ? unreadId : null;
            }

            if (!unreadAfterMsgId && !appendNewer && !aroundMsgId) {
                TelegramBrowser._chatCacheSet(cacheKey, {
                    messages: TelegramBrowser._messages.slice(),
                    nextOffsetId: TelegramBrowser._nextOffsetId,
                    hasMore: TelegramBrowser._hasMore,
                    cachedAt: Date.now(),
                });
            }

            const shouldScrollToUnread = Boolean(unreadAfterMsgId && TelegramBrowser._firstUnreadMsgId);
            TelegramBrowser._renderMessages({
                preserveScroll: (isIncremental || silent) && TelegramBrowser._viewMode === 'timeline',
                anchor,
                prevScrollHeight,
                prevScrollTop,
                scrollToUnread: shouldScrollToUnread && TelegramBrowser._viewMode === 'timeline',
                scrollToBottom: !isIncremental && !silent && !shouldScrollToUnread
                    && TelegramBrowser._viewMode === 'timeline' && !TelegramBrowser._highlightMsgId,
                animateEnter: !isIncremental && !silent,
            });
            TelegramBrowser._renderChatHeader();

            if (!isIncremental && !aroundMsgId && !unreadAfterMsgId) {
                if (forceRefresh || !res.from_cache) {
                    TelegramBrowser._swrRefreshedKeys.add(msgSwrKey);
                } else if (
                    !silent
                    && (res.cache_stale || !TelegramBrowser._swrRefreshedKeys.has(msgSwrKey))
                ) {
                    const bgOpts = {
                        topic_id: normTopicId,
                        limit: 40,
                        offset_id: 0,
                        media_filter: TelegramBrowser._mediaFilter,
                        search_query: TelegramBrowser._searchQuery,
                        force_refresh: true,
                    };
                    Promise.resolve(ApiService.listTgMessages(String(chatId), bgOpts))
                        .then((bgRes) => {
                            if (seq !== TelegramBrowser._loadSeq || String(TelegramBrowser._activeChatId) !== String(chatId)) {
                                return;
                            }
                            if (!bgRes || !bgRes.success) return;
                            TelegramBrowser._swrRefreshedKeys.add(msgSwrKey);
                            const freshMsgs = Array.isArray(bgRes.messages) ? bgRes.messages : [];
                            const mergedMsgs = TelegramBrowser._mergeMessages(TelegramBrowser._messages, freshMsgs);
                            const changed = TelegramBrowser._messagesFingerprint(mergedMsgs)
                                !== TelegramBrowser._messagesFingerprint(TelegramBrowser._messages);
                            if (!TelegramBrowser._nextOffsetId) {
                                TelegramBrowser._nextOffsetId = Number(bgRes.next_offset_id || 0);
                                TelegramBrowser._hasMore = Boolean(bgRes.has_more && TelegramBrowser._nextOffsetId > 0);
                            }
                            TelegramBrowser._chatCacheSet(cacheKey, {
                                messages: mergedMsgs.slice(),
                                nextOffsetId: TelegramBrowser._nextOffsetId,
                                hasMore: TelegramBrowser._hasMore,
                                cachedAt: Date.now(),
                            });
                            if (!changed) {
                                TelegramBrowser._updateLoadMoreUI();
                                return;
                            }
                            const scrollEl = document.getElementById('tg-message-container');
                            const curAnchor = TelegramBrowser._viewMode === 'timeline'
                                ? TelegramBrowser._captureScrollAnchor(scrollEl)
                                : null;
                            const curScrollHeight = scrollEl ? scrollEl.scrollHeight : 0;
                            const curScrollTop = scrollEl ? scrollEl.scrollTop : 0;
                            TelegramBrowser._messages = mergedMsgs;
                            TelegramBrowser._renderMessages({
                                preserveScroll: true,
                                anchor: curAnchor,
                                prevScrollHeight: curScrollHeight,
                                prevScrollTop: curScrollTop,
                                animateEnter: false,
                            });
                            TelegramBrowser._renderChatHeader();
                        })
                        .catch(() => {
                            // Keep valid cached history visible when offline or disconnected.
                        });
                }
            }
        } finally {
            if (append && TelegramBrowser._loadingMoreSeq === seq) {
                TelegramBrowser._isLoadingMore = false;
                TelegramBrowser._loadingMoreSeq = null;
            }
            if (appendNewer && TelegramBrowser._loadingNewerSeq === seq) {
                TelegramBrowser._isLoadingNewer = false;
                TelegramBrowser._loadingNewerSeq = null;
            }
            if (seq === TelegramBrowser._loadSeq || isIncremental) {
                TelegramBrowser._setMessageLoading(false);
                TelegramBrowser._updateLoadMoreUI();
            }
        }
    },

    /** Build the localized Telegram welcome card for the initial no-chat state. */
    _buildWelcomeCard() {
        const card = TelegramBrowser._el('div', 'tg-welcome-card');
        const icon = TelegramBrowser._el('div', 'tg-welcome-icon');
        icon.appendChild(TelegramBrowser._el('i', 'fab fa-telegram-plane'));
        card.appendChild(icon);
        const title = TelegramBrowser._el('h3', 'tg-welcome-title');
        title.setAttribute('data-i18n', 'telegram.welcome_title');
        title.textContent = TelegramBrowser._t('telegram.welcome_title', 'Telegram Resource Browser');
        card.appendChild(title);
        const subtitle = TelegramBrowser._el('p', 'tg-welcome-subtitle');
        subtitle.setAttribute('data-i18n', 'telegram.welcome_subtitle');
        subtitle.textContent = TelegramBrowser._t(
            'telegram.welcome_subtitle',
            'Choose a chat on the left or paste a t.me/ link to browse, preview, and ingest media.'
        );
        card.appendChild(subtitle);
        const tips = TelegramBrowser._el('div', 'tg-welcome-tips');
        const tipDefs = [
            ['fas fa-check-circle', 'telegram.welcome_tip_select',
                'Hover gutter, long-press, or Ctrl/Shift+click to multi-select'],
            ['fas fa-mouse-pointer', 'telegram.welcome_tip_context',
                'Right-click any message for copy, preview, and ingest actions'],
            ['fas fa-shield-alt', 'telegram.welcome_tip_readonly',
                'Read-only browsing — never sends or modifies chat messages'],
        ];
        for (const [iconClass, key, fallback] of tipDefs) {
            const tip = TelegramBrowser._el('div', 'tg-welcome-tip');
            tip.appendChild(TelegramBrowser._el('i', iconClass));
            const span = TelegramBrowser._el('span');
            span.setAttribute('data-i18n', key);
            span.textContent = TelegramBrowser._t(key, fallback);
            tip.appendChild(span);
            tips.appendChild(tip);
        }
        card.appendChild(tips);
        return card;
    },

    /** Render either the welcome card or compact empty-chat state into #tg-empty-prompt. */
    _renderEmptyState(mode) {
        const emptyEl = document.getElementById('tg-empty-prompt');
        if (!emptyEl) return;
        const isWelcome = mode === 'welcome'
            || (mode !== 'empty' && TelegramBrowser._activeChatId === null);
        emptyEl.replaceChildren();
        emptyEl.classList.toggle('tg-empty-welcome', isWelcome);
        if (isWelcome) {
            emptyEl.appendChild(TelegramBrowser._buildWelcomeCard());
        } else {
            const state = TelegramBrowser._el('div', 'tg-empty-chat-state');
            state.appendChild(TelegramBrowser._el('i', 'fas fa-inbox'));
            const message = TelegramBrowser._el('span');
            message.setAttribute('data-i18n', 'telegram.empty_messages');
            message.textContent = TelegramBrowser._t(
                'telegram.empty_messages', 'No matching messages or media found in this chat.'
            );
            state.appendChild(message);
            emptyEl.appendChild(state);
        }
        emptyEl.classList.remove('hidden');
    },

    _renderMessages(renderOpts = {}) {
        const listEl = document.getElementById('tg-message-list');
        const emptyEl = document.getElementById('tg-empty-prompt');
        const container = document.getElementById('tg-message-container');
        if (!listEl) return;

        if (TelegramBrowser._messages.length === 0) {
            listEl.replaceChildren();
            TelegramBrowser._selectableOrder = [];
            TelegramBrowser._photoItems = [];
            TelegramBrowser._renderEmptyState();
            listEl.classList.remove('is-selecting');
            TelegramBrowser._updateLoadMoreUI();
            TelegramBrowser._updateSelectAllButton();
            TelegramBrowser._syncScrollBottomButton();
            return;
        }
        if (emptyEl) emptyEl.classList.add('hidden');
        if (typeof TelegramMessageRenderer === 'undefined') return;

        const ctx = {
            dialogMeta: TelegramBrowser._activeDialogMeta,
            selectedMap: TelegramBrowser._selectedMap,
            highlightMsgId: TelegramBrowser._highlightMsgId,
            firstUnreadMsgId: TelegramBrowser._firstUnreadMsgId,
            mediaFilter: TelegramBrowser._mediaFilter,
            t: (key, fallback) => TelegramBrowser._t(key, fallback),
            esc: (val) => TelegramBrowser._esc(val),
            onToggleSelect: (msg, explicitChecked) => TelegramBrowser.toggleSelectMessage(msg, explicitChecked),
            onRangeSelect: (msg) => TelegramBrowser.selectRangeTo(msg),
            onPlayVideo: (msg) => TelegramBrowser._playVideoPreview(msg),
            onOpenPhoto: (msg) => TelegramBrowser._openPhotoLightbox(msg),
            onOpenFile: (msg) => TelegramBrowser.openFileActionModal(msg),
            onMediaHeightChanged: (el, prevH) => TelegramBrowser._adjustScrollForElementAboveViewport(el, prevH),
            onJumpReply: (replyId) => TelegramBrowser.jumpToReply(replyId),
            isSelecting: () => TelegramBrowser._selectedMap.size > 0,
            onOpenLink: (url) => TelegramBrowser._openExternalOrTgLink(url),
            onContextMenu: (e, msg) => TelegramBrowser._showMessageContextMenu(e, msg),
            onCopyText: (text) => TelegramBrowser._copyText(text),
            onQuickIngest: (msg) => {
                if (!msg || !msg.media_type) return;
                const key = `${msg.chat_id}:${msg.msg_id}`;
                if (!TelegramBrowser._selectedMap.has(key)) TelegramBrowser.toggleSelectMessage(msg, true);
                TelegramBrowser.openDrawer();
            },
            onToggleAlbumSelect: (items, shouldSelect) => TelegramBrowser.toggleSelectAlbum(items, shouldSelect),
            selectableOrder: TelegramBrowser._selectableOrder,
            photoItems: TelegramBrowser._photoItems,
            animateEnter: Boolean(renderOpts && renderOpts.animateEnter),
        };
        if (TelegramBrowser._viewMode === 'grid') {
            TelegramMessageRenderer.renderGrid(listEl, TelegramBrowser._messages, ctx);
        } else {
            TelegramMessageRenderer.renderTimeline(listEl, TelegramBrowser._messages, ctx);
        }
        TelegramBrowser._selectableOrder = ctx.selectableOrder;
        TelegramBrowser._photoItems = ctx.photoItems;
        listEl.classList.toggle('is-selecting', TelegramBrowser._selectedMap.size > 0);
        TelegramBrowser._updateLoadMoreUI();
        TelegramBrowser._updateSelectAllButton();

        if (container) {
            const opts = renderOpts || {};
            if (opts.preserveScroll && opts.anchor) {
                TelegramBrowser._restoreScrollAnchor(container, opts.anchor);
            } else if (opts.preserveScroll) {
                const prevHeight = Number(opts.prevScrollHeight) || 0;
                const prevTop = Number(opts.prevScrollTop) || 0;
                container.scrollTop = prevTop + (container.scrollHeight - prevHeight);
            } else if (opts.scrollToUnread && TelegramBrowser._firstUnreadMsgId) {
                const target = document.getElementById('tg-unread-divider')
                    || listEl.querySelector(`[data-msg-id="${TelegramBrowser._firstUnreadMsgId}"]`);
                if (target && container.getBoundingClientRect && target.getBoundingClientRect) {
                    const elTopInContainer = target.getBoundingClientRect().top
                        - container.getBoundingClientRect().top
                        + container.scrollTop;
                    container.scrollTop = Math.max(0, elTopInContainer - 48);
                } else if (target) {
                    container.scrollTop = Math.max(0, (Number(target.offsetTop) || 0) - 48);
                }
            } else if (TelegramBrowser._highlightMsgId) {
                const target = listEl.querySelector(`[data-msg-id="${TelegramBrowser._highlightMsgId}"]`);
                target?.scrollIntoView?.({ block: 'center', behavior: 'smooth' });
            } else if (opts.scrollToBottom) {
                container.scrollTop = container.scrollHeight;
            }
        }
        TelegramBrowser._syncScrollBottomButton();
    },

    /** Route Telegram links in-page and http(s) links to the built-in browser workspace. */
    _openExternalOrTgLink(url) {
        const raw = String(url || '').trim();
        if (!raw) return;
        if (/^(?:https?:\/\/)?(?:www\.)?(?:t\.me|telegram\.me)\//i.test(raw) || /^tg:\/\//i.test(raw)) {
            TelegramBrowser.jumpFromLink(raw);
            return;
        }
        if (/^https?:\/\//i.test(raw) && typeof ApiService?.openWebBrowserWorkspace === 'function') {
            ApiService.openWebBrowserWorkspace(raw);
        }
    },

    /** Copy text via the async clipboard API with a legacy textarea fallback. */
    _copyText(text) {
        const value = String(text || '');
        if (!value) return;
        const notify = () => {
            if (typeof ToastManager !== 'undefined' && ToastManager && typeof ToastManager.success === 'function') {
                ToastManager.success(TelegramBrowser._t('telegram.msg_copied', 'Copied to clipboard'));
            }
        };
        const fallbackCopy = () => {
            try {
                const ta = document.createElement('textarea');
                ta.value = value;
                ta.setAttribute('readonly', '');
                ta.style.position = 'fixed';
                ta.style.left = '-9999px';
                ta.style.top = '0';
                document.body.appendChild(ta);
                ta.select();
                const ok = typeof document.execCommand === 'function' && document.execCommand('copy');
                ta.remove();
                if (ok) notify();
            } catch (_err) {
                // Clipboard writes can be blocked by the embedded browser context.
            }
        };
        try {
            if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
                navigator.clipboard.writeText(value).then(notify).catch(fallbackCopy);
                return;
            }
        } catch (_err) {
            // Fall through to the legacy copy path below.
        }
        fallbackCopy();
    },

    /** Find the rendered card element for a message by chat and message id. */
    _findMessageCardElement(msg) {
        if (!msg) return null;
        const listEl = document.getElementById('tg-message-list');
        if (!listEl) return null;
        const cards = listEl.querySelectorAll('.tg-msg-card[data-chat-id][data-msg-id]');
        for (const card of cards) {
            if (String(card.dataset.chatId) === String(msg.chat_id)
                && String(card.dataset.msgId) === String(msg.msg_id)) {
                return card;
            }
        }
        return null;
    },

    /** Resolve a media preview callback for the context menu, excluding webpages/documents. */
    _buildContextPreviewAction(msg) {
        if (!msg) return null;
        const subtype = String(msg.media_subtype || '').toLowerCase();
        const mediaType = String(msg.media_type || '').toLowerCase();
        if (msg.webpage || subtype === 'webpage' || mediaType === 'webpage') return null;
        if (subtype === 'photo' || mediaType === 'photo') {
            if (!(msg.full_image_url || msg.thumb_url)) return null;
            return () => TelegramBrowser._openPhotoLightbox(msg);
        }
        if (subtype === 'video' || subtype === 'gif' || mediaType === 'video') {
            return () => TelegramBrowser._playVideoPreview(msg);
        }
        if (subtype === 'audio' || subtype === 'voice' || mediaType === 'audio') {
            return () => {
                const card = TelegramBrowser._findMessageCardElement(msg);
                const audioCard = card && card.querySelector ? (card.querySelector('.tg-audio-card') || card) : card;
                TelegramMediaViewer.toggleAudio(audioCard, msg);
            };
        }
        return null;
    },

    /** Build the ordered context menu items for a message (copy, links, preview, selection). */
    _buildMessageContextMenuItems(event, msg) {
        const items = [];
        const targetAnchor = event && event.target && event.target.closest
            ? event.target.closest('a.tg-msg-link') : null;
        const linkUrl = targetAnchor
            ? String(targetAnchor.dataset.href || targetAnchor.textContent || '').trim()
            : String(msg.webpage && msg.webpage.url ? msg.webpage.url : '').trim();
        const selectedText = (typeof window !== 'undefined' && window.getSelection)
            ? String(window.getSelection().toString() || '').trim() : '';
        if (selectedText) {
            items.push({
                id: 'ctx-copy-selected',
                icon: 'fas fa-copy',
                label: TelegramBrowser._t('telegram.ctx_copy_selected', 'Copy Selected Text'),
                onClick: () => TelegramBrowser._copyText(selectedText),
            });
        }
        if (msg.text) {
            items.push({
                id: 'ctx-copy-text',
                icon: 'fas fa-copy',
                label: TelegramBrowser._t('telegram.ctx_copy_text', 'Copy Message Text'),
                onClick: () => TelegramBrowser._copyText(msg.text),
            });
        }
        if (linkUrl) {
            items.push({
                id: 'ctx-open-link',
                icon: 'fas fa-external-link-alt',
                label: TelegramBrowser._t('telegram.ctx_open_link', 'Open Link in Browser'),
                onClick: () => TelegramBrowser._openExternalOrTgLink(linkUrl),
            });
            items.push({
                id: 'ctx-copy-link',
                icon: 'fas fa-link',
                label: TelegramBrowser._t('telegram.ctx_copy_link', 'Copy Link'),
                onClick: () => TelegramBrowser._copyText(linkUrl),
            });
        }
        items.push({ type: 'divider' });
        const previewAction = TelegramBrowser._buildContextPreviewAction(msg);
        if (previewAction) {
            items.push({
                id: 'ctx-preview',
                icon: 'fas fa-eye',
                label: TelegramBrowser._t('telegram.ctx_preview', 'Preview Media'),
                onClick: previewAction,
            });
        }
        const subtype = String(msg.media_subtype || '').toLowerCase();
        const isWebpage = subtype === 'webpage' || Boolean(msg.webpage);
        if (msg.media_type && !isWebpage) {
            const key = `${msg.chat_id}:${msg.msg_id}`;
            const selected = TelegramBrowser._selectedMap.has(key);
            items.push({
                id: 'ctx-select',
                icon: selected ? 'fas fa-check-circle' : 'fas fa-circle-notch',
                label: selected
                    ? TelegramBrowser._t('telegram.ctx_deselect', 'Deselect Item')
                    : TelegramBrowser._t('telegram.ctx_select', 'Select Item'),
                onClick: () => TelegramBrowser.toggleSelectMessage(msg, !selected),
            });
            items.push({
                id: 'ctx-send-to-drive',
                icon: 'fas fa-cloud-arrow-up',
                label: TelegramBrowser._t('telegram.ctx_send_to_drive', 'Send to Drive / Download...'),
                onClick: () => {
                    if (!TelegramBrowser._selectedMap.has(key)) {
                        TelegramBrowser.toggleSelectMessage(msg, true);
                    }
                    TelegramBrowser.openDrawer();
                },
            });
        }
        if (msg.reply_to_msg_id !== undefined && msg.reply_to_msg_id !== null) {
            items.push({
                id: 'ctx-jump-reply',
                icon: 'fas fa-reply',
                label: TelegramBrowser._t('telegram.ctx_jump_reply', 'Jump to Replied Message'),
                onClick: () => TelegramBrowser.jumpToReply(msg.reply_to_msg_id),
            });
        }
        if (TelegramBrowser._selectedMap.size > 0) {
            items.push({ type: 'divider' });
            items.push({
                id: 'ctx-clear-selection',
                icon: 'fas fa-times',
                label: TelegramBrowser._t('telegram.ctx_clear_selection', 'Clear Selection'),
                onClick: () => TelegramBrowser.clearSelection(),
            });
        }
        return items;
    },

    /** Open the custom context menu anchored at the pointer event coordinates. */
    _showMessageContextMenu(event, msg) {
        if (!msg || typeof ContextMenuManager === 'undefined' || !ContextMenuManager) return;
        if (event && typeof event.preventDefault === 'function') event.preventDefault();
        const clientX = event ? Number(event.clientX) || 0 : 0;
        const clientY = event ? Number(event.clientY) || 0 : 0;
        const items = TelegramBrowser._buildMessageContextMenuItems(event, msg);
        ContextMenuManager.show(clientX, clientY, items);
    },

    _playVideoPreview(msg) {
        if (!msg) return;
        const title = msg.file_name || msg.audio_title || msg.text || String(msg.media_subtype || msg.media_type || '');
        ApiService?.playTgPreviewVideo?.(String(msg.chat_id), msg.msg_id, title);
    },

    _openPhotoLightbox(msg) {
        if (!msg) return;
        const items = Array.isArray(TelegramBrowser._photoItems) ? TelegramBrowser._photoItems : [];
        let list = items;
        let idx = items.findIndex((item) => item
            && String(item.chat_id) === String(msg.chat_id)
            && String(item.msg_id) === String(msg.msg_id));
        if (idx < 0) {
            list = [msg];
            idx = 0;
        }
        TelegramMediaViewer?.openLightbox?.(list, idx);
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

    async _refreshFolderOptions(forceRefresh = false) {
        return TelegramIngestActions.refreshFolderOptions(forceRefresh);
    },

    async _createInlineFolder() {
        return TelegramIngestActions.createInlineFolder(TelegramBrowser);
    },

    async confirmIngest() {
        return TelegramIngestActions.confirmIngest(TelegramBrowser);
    },
};
window.TelegramBrowser = TelegramBrowser;
