/**
 * @fileoverview Sidebar dialog list, SWR pagination, filtering, preview formatting,
 * chat header rendering, and forum topic switching helper for TelegramBrowser.
 */
const TelegramDialogList = {
    /** Show or clear loading skeletons for dialogs (initial) or a compact footer (append). */
    setDialogLoading(browser, text, isInitial = false) {
        const listEl = document.getElementById('tg-dialog-list');
        if (!listEl) return;
        listEl.querySelectorAll('.tg-dialog-skeleton, .tg-dialog-loading').forEach((el) => el.remove());
        if (!text) return;
        if (!isInitial) {
            listEl.appendChild(browser._el('div', 'tg-dialog-loading', text));
            return;
        }
        for (let i = 0; i < 6; i += 1) {
            const row = browser._el('div', 'tg-dialog-skeleton');
            row.appendChild(browser._el('div', 'tg-dialog-skeleton-avatar'));
            const lines = browser._el('div', 'tg-dialog-skeleton-lines');
            lines.appendChild(browser._el('div', 'tg-dialog-skeleton-line'));
            lines.appendChild(browser._el('div', 'tg-dialog-skeleton-line is-short'));
            row.appendChild(lines);
            listEl.appendChild(row);
        }
    },

    async loadDialogs(browser, searchQuery = '', options = {}) {
        const opts = options || {};
        const append = Boolean(opts.append);
        const forceRefresh = Boolean(opts.forceRefresh);
        const query = String(searchQuery || '');
        const hasPagedApi = typeof ApiService?.listTgDialogsPage === 'function';
        if (!hasPagedApi && typeof ApiService?.listTgDialogs !== 'function') return;
        const reqSeq = append ? browser._dialogSeq : ++browser._dialogSeq;
        const dialogSwrKey = `dialogs|${query.trim().toLowerCase()}|25|0`;
        if (append) {
            if (browser._isLoadingMoreDialogs || !browser._dialogsHasMore) return;
            browser._isLoadingMoreDialogs = true;
        } else {
            browser._dialogSearchQuery = query;
            browser._dialogsHasMore = false;
            browser._dialogsNextOffsetDate = 0;
            if (forceRefresh) {
                browser._swrRefreshedKeys.delete(dialogSwrKey);
            }
        }
        const loadingText = append
            ? browser._t('telegram.loading_more_dialogs', 'Loading more chats...')
            : browser._t('telegram.loading_dialogs', 'Loading chats...');
        if (append || browser._dialogs.length === 0) {
            browser._setDialogLoading(loadingText, !append && browser._dialogs.length === 0);
        }
        let res = null;
        try {
            if (hasPagedApi) {
                res = await ApiService.listTgDialogsPage({
                    search_query: query,
                    limit: 25,
                    offset_date: append ? Number(browser._dialogsNextOffsetDate || 0) : 0,
                    force_refresh: forceRefresh,
                });
            } else {
                res = await ApiService.listTgDialogs(query);
            }
        } finally {
            browser._isLoadingMoreDialogs = false;
            browser._setDialogLoading(null);
        }
        if (!append && reqSeq !== browser._dialogSeq) return;
        if (!res || !res.success) return;
        const incoming = Array.isArray(res.dialogs) ? res.dialogs : [];
        const listEl = document.getElementById('tg-dialog-list');
        const prevScrollTop = listEl ? listEl.scrollTop : 0;
        if (append) {
            const seen = new Set(browser._dialogs.map((dlg) => String(dlg && dlg.id)));
            for (const dlg of incoming) {
                const id = String(dlg && dlg.id);
                if (!seen.has(id)) {
                    browser._dialogs.push(dlg);
                    seen.add(id);
                }
            }
        } else {
            browser._dialogs = incoming.slice();
        }
        browser._dialogsNextOffsetDate = Number(res.next_offset_date || 0) || 0;
        browser._dialogsHasMore = Boolean(res.has_more && browser._dialogsNextOffsetDate > 0);
        browser._renderDialogs();
        if (append && listEl) listEl.scrollTop = prevScrollTop;

        if (!append && hasPagedApi) {
            if (forceRefresh || !res.from_cache) {
                browser._swrRefreshedKeys.add(dialogSwrKey);
            } else if (res.cache_stale || !browser._swrRefreshedKeys.has(dialogSwrKey)) {
                Promise.resolve(ApiService.listTgDialogsPage({
                    search_query: query,
                    limit: 25,
                    offset_date: 0,
                    force_refresh: true,
                })).then((bgRes) => {
                    if (reqSeq !== browser._dialogSeq || !bgRes || !bgRes.success) return;
                    browser._swrRefreshedKeys.add(dialogSwrKey);
                    const freshDialogs = Array.isArray(bgRes.dialogs) ? bgRes.dialogs : [];
                    browser._dialogs = freshDialogs.slice();
                    browser._dialogsNextOffsetDate = Number(bgRes.next_offset_date || 0) || 0;
                    browser._dialogsHasMore = Boolean(bgRes.has_more && browser._dialogsNextOffsetDate > 0);
                    browser._renderDialogs();
                }).catch(() => {
                    // Keep cached dialogs visible on silent background refresh failure.
                });
            }
        }
    },

    async loadMoreDialogs(browser) {
        if (browser._isLoadingMoreDialogs || !browser._dialogsHasMore) return;
        if (typeof ApiService?.listTgDialogsPage !== 'function') return;
        await browser.loadDialogs(browser._dialogSearchQuery, { append: true });
    },

    dialogMatchesFilter(browser, dialog) {
        const filter = String(browser._dialogFilter || 'all').toLowerCase();
        if (filter === 'all') return true;
        const type = String(dialog?.type || '').toLowerCase();
        if (filter === 'group') return type === 'group' || type === 'supergroup';
        if (filter === 'private') return type === 'private' || type === 'user' || type === 'bot';
        return type === filter;
    },

    dialogMediaLabel(browser, subtype) {
        const map = {
            photo: ['telegram.media_photo', 'Photo'],
            video: ['telegram.media_video', 'Video'],
            gif: ['telegram.media_gif', 'GIF'],
            voice: ['telegram.media_voice', 'Voice message'],
            audio: ['telegram.media_audio', 'Audio'],
            sticker: ['telegram.media_sticker', 'Sticker'],
            document: ['telegram.media_document', 'File'],
            poll: ['telegram.media_poll', 'Poll'],
        };
        const entry = map[String(subtype || '').toLowerCase()];
        if (!entry) return '';
        return browser._t(entry[0], entry[1]);
    },

    buildDialogPreview(browser, dlg) {
        const previewEl = browser._el('span', 'tg-dialog-preview');
        const subtype = String(dlg.last_message_media_type || '').toLowerCase();
        const sender = dlg.last_message_sender
            || (dlg.last_message_out ? browser._t('telegram.you_prefix', 'You') : '');
        if (sender) {
            previewEl.appendChild(browser._el('span', 'tg-dialog-preview-prefix', `${sender}: `));
        }
        if (subtype) {
            const label = browser._dialogMediaLabel(subtype) || subtype;
            previewEl.appendChild(document.createTextNode(`[${label}] `));
        }
        const text = String(dlg.last_message_text || '');
        if (text) previewEl.appendChild(document.createTextNode(text));
        return previewEl;
    },

    renderDialogs(browser) {
        const listEl = document.getElementById('tg-dialog-list');
        if (!listEl) return;
        listEl.replaceChildren();
        const tFn = (key, fallback) => browser._t(key, fallback);
        const dialogs = browser._dialogs.filter((dlg) => dlg && browser._dialogMatchesFilter(dlg));

        for (const dlg of dialogs) {
            const item = browser._el('div', 'tg-dialog-item');
            if (String(browser._activeChatId) === String(dlg.id) && browser._activeTopicId === null) {
                item.classList.add('active');
            }
            item.dataset.chatId = String(dlg.id);
            item.appendChild(TelegramMediaViewer.createAvatarElement(
                dlg.avatar_url, dlg.title, dlg.id, 'tg-avatar-md'
            ));

            const body = browser._el('div', 'tg-dialog-body');
            const titleRow = browser._el('div', 'tg-dialog-title-row');
            titleRow.appendChild(browser._el('span', 'tg-dialog-title', dlg.title || ''));
            const timeText = TelegramMessageRenderer.formatDialogTime(dlg.last_message_date, tFn);
            if (timeText) titleRow.appendChild(browser._el('span', 'tg-dialog-time', timeText));
            body.appendChild(titleRow);

            const previewRow = browser._el('div', 'tg-dialog-preview-row');
            previewRow.appendChild(browser._buildDialogPreview(dlg));
            previewRow.appendChild(browser._el('span', 'tg-dialog-type-badge', dlg.type || ''));
            if (dlg.pinned) {
                const pin = browser._el('span', 'tg-dialog-pin-icon');
                pin.appendChild(browser._el('i', 'fas fa-thumbtack'));
                previewRow.appendChild(pin);
            }
            const unread = Number(dlg.unread_count) || 0;
            if (unread > 0) {
                const badge = browser._el(
                    'span',
                    'tg-dialog-unread-badge tg-unread-badge',
                    unread > 99 ? '99+' : String(unread)
                );
                previewRow.appendChild(badge);
            }
            body.appendChild(previewRow);
            item.appendChild(body);
            item.addEventListener('click', () => browser.selectDialog(dlg));
            listEl.appendChild(item);

            if (dlg.is_forum && String(browser._activeChatId) === String(dlg.id) && Array.isArray(dlg._topics)) {
                const branch = browser._el('div', 'tg-topics-branch');
                for (const topic of dlg._topics) {
                    const tEl = browser._el('div', 'tg-topic-item', `# ${topic.title}`);
                    if (browser._activeTopicId === topic.id) tEl.classList.add('active');
                    tEl.addEventListener('click', (e) => {
                        e.stopPropagation();
                        const hasUnreadTopic = Number(topic.unread_count) > 0
                            && Number(topic.read_inbox_max_id) > 0
                            && browser._mediaFilter === 'all'
                            && !browser._searchQuery;
                        if (hasUnreadTopic) {
                            browser.loadMessages(dlg.id, topic.id, {
                                unreadAfterMsgId: Number(topic.read_inbox_max_id),
                            });
                        } else {
                            browser.loadMessages(dlg.id, topic.id);
                        }
                    });
                    branch.appendChild(tEl);
                }
                listEl.appendChild(branch);
            }
        }

        if (dialogs.length === 0) {
            listEl.appendChild(browser._el(
                'div', 'tg-dialog-empty', browser._t('telegram.dialog_empty', 'No matching chats found')
            ));
        }
    },

    renderChatHeader(browser) {
        const meta = browser._activeDialogMeta;
        const titleEl = document.getElementById('tg-chat-header-title');
        const subtitleEl = document.getElementById('tg-chat-header-subtitle');
        const avatarHolder = document.getElementById('tg-chat-header-avatar');
        const fallbackTitle = browser._t('telegram.page_title', 'Telegram');

        let title = meta?.title || (browser._activeChatId !== null
            ? `#${browser._activeChatId}` : fallbackTitle);
        if (meta && browser._activeTopicId !== null && Array.isArray(meta._topics)) {
            const topic = meta._topics.find((t) => String(t.id) === String(browser._activeTopicId));
            if (topic) title = `${meta.title} / #${topic.title || topic.id}`;
        }
        if (titleEl) titleEl.textContent = String(title);

        const parts = [];
        if (meta) {
            const type = String(meta.type || '').toLowerCase();
            const count = Number(meta.participants_count);
            const hasCount = Number.isFinite(count) && count > 0;
            if (type === 'channel') {
                const tpl = browser._t('telegram.subtitle_subscribers', '{count} subscribers');
                parts.push(hasCount
                    ? tpl.replace('{count}', String(count))
                    : browser._t('telegram.subtitle_channel', 'Channel'));
            } else if (type === 'group' || type === 'supergroup') {
                const tpl = browser._t('telegram.subtitle_members', '{count} members');
                parts.push(hasCount
                    ? tpl.replace('{count}', String(count))
                    : browser._t('telegram.subtitle_group', 'Group'));
            } else if (type === 'saved') {
                parts.push(browser._t('telegram.subtitle_saved', 'Saved Messages'));
            } else {
                parts.push(browser._t('telegram.subtitle_private', 'Private Chat'));
            }
            if (meta.username) parts.push(`@${meta.username}`);
            if (meta.noforwards) parts.push(browser._t('telegram.subtitle_noforwards', 'Restricted forwarding'));
        }
        if (subtitleEl) subtitleEl.textContent = parts.join(' · ');

        if (avatarHolder) {
            const avatar = TelegramMediaViewer.createAvatarElement(
                meta?.avatar_url || '', meta?.title || '', meta?.id ?? 0, 'tg-avatar-header'
            );
            avatar.id = 'tg-chat-header-avatar';
            avatarHolder.replaceWith(avatar);
        }
    },

    syncDialogMetaForChat(browser, chatId) {
        const current = browser._activeDialogMeta;
        if (current && String(current.id) === String(chatId)) return;
        const match = browser._dialogs.find((d) => d && String(d.id) === String(chatId));
        browser._activeDialogMeta = match || null;
    },

    async selectDialog(browser, dialog) {
        const changed = String(browser._activeChatId) !== String(dialog.id)
            || browser._activeTopicId !== null;
        if (changed) {
            TelegramMediaViewer?.stopAudio?.();
            TelegramMediaViewer?.closeLightbox?.();
            browser.closeFileActionModal();
            browser.clearSelection();
            if (typeof ContextMenuManager !== 'undefined') ContextMenuManager?.hide?.();
        }
        browser._activeChatId = dialog.id;
        browser._activeTopicId = null;
        browser._activeDialogMeta = dialog;
        browser._highlightMsgId = null;
        if (dialog.is_forum && !Array.isArray(dialog._topics) && typeof ApiService?.listTgForumTopics === 'function') {
            const topicSwrKey = `topics|${dialog.id}`;
            const topRes = await ApiService.listTgForumTopics(String(dialog.id));
            if (topRes && topRes.success) {
                dialog._topics = topRes.topics || [];
                if (!topRes.from_cache) {
                    browser._swrRefreshedKeys.add(topicSwrKey);
                } else if (
                    (topRes.cache_stale || !browser._swrRefreshedKeys.has(topicSwrKey))
                    && !browser._topicSwrInFlight.has(topicSwrKey)
                ) {
                    browser._topicSwrInFlight.add(topicSwrKey);
                    Promise.resolve(ApiService.listTgForumTopics(String(dialog.id), { force_refresh: true }))
                        .then((bgTopRes) => {
                            if (!bgTopRes || !bgTopRes.success) return;
                            browser._swrRefreshedKeys.add(topicSwrKey);
                            dialog._topics = bgTopRes.topics || [];
                            if (String(browser._activeChatId) === String(dialog.id)) {
                                browser._renderDialogs();
                                browser._renderChatHeader();
                            }
                        })
                        .catch(() => {
                            // Keep cached topics visible on silent refresh failure.
                        })
                        .finally(() => {
                            browser._topicSwrInFlight.delete(topicSwrKey);
                        });
                }
            }
        }
        browser._renderDialogs();
        browser._renderChatHeader();
        const shouldOpenUnread = Number(dialog.unread_count) > 0
            && Number(dialog.read_inbox_max_id) > 0
            && browser._mediaFilter === 'all'
            && !browser._searchQuery;
        if (shouldOpenUnread) {
            await browser.loadMessages(dialog.id, null, {
                unreadAfterMsgId: Number(dialog.read_inbox_max_id),
            });
        } else {
            await browser.loadMessages(dialog.id, null);
        }
    },
};

window.TelegramDialogList = TelegramDialogList;
