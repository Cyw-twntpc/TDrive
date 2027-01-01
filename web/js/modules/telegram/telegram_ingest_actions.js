/**
 * @fileoverview Multi-select dock, album selection, file action modal,
 * ingest confirmation drawer, and inline folder creation helper for TelegramBrowser.
 */
const TelegramIngestActions = {
    syncFileModalSelectBtn(browser, msg) {
        const selectBtn = document.getElementById('tg-file-modal-select-btn');
        if (!selectBtn || !msg) return;
        const selected = browser._selectedMap.has(`${msg.chat_id}:${msg.msg_id}`);
        const span = selectBtn.querySelector('span');
        const label = selected
            ? browser._t('telegram.file_btn_deselect', 'Deselect File')
            : browser._t('telegram.file_btn_select', 'Select File');
        if (span) span.textContent = label;
        else selectBtn.textContent = label;
    },

    /** Open the File Info & Quick Action modal for a pure document card. */
    openFileActionModal(browser, msg) {
        if (!msg) return;
        const modal = document.getElementById('tg-file-action-modal');
        if (!modal) return;
        window.getSelection?.()?.removeAllRanges?.();
        browser._activeFileModalMsg = msg;
        const fileName = String(msg.file_name || `${msg.media_subtype || msg.media_type || 'file'}_${msg.msg_id || ''}`);
        const iconHost = document.getElementById('tg-file-modal-icon');
        if (iconHost) {
            iconHost.replaceChildren();
            if (typeof TelegramMediaViewer !== 'undefined' && typeof TelegramMediaViewer.createFileIconElement === 'function') {
                iconHost.appendChild(TelegramMediaViewer.createFileIconElement(msg));
            }
        }
        const nameEl = document.getElementById('tg-file-modal-name');
        if (nameEl) nameEl.textContent = fileName;
        const sizeEl = document.getElementById('tg-file-modal-size');
        if (sizeEl) {
            sizeEl.textContent = typeof TelegramMessageRenderer !== 'undefined'
                ? (TelegramMessageRenderer._formatBytes(msg.file_size) || '-')
                : String(msg.file_size || '-');
        }
        const typeEl = document.getElementById('tg-file-modal-type');
        if (typeEl) {
            const ext = typeof TelegramMessageRenderer !== 'undefined'
                ? TelegramMessageRenderer._extractExtTag(fileName, msg.mime_type)
                : '';
            typeEl.textContent = msg.mime_type || ext || '-';
        }
        const senderEl = document.getElementById('tg-file-modal-sender');
        if (senderEl) senderEl.textContent = msg.sender_name || '-';
        const dateEl = document.getElementById('tg-file-modal-date');
        if (dateEl) {
            if (msg.date) {
                const d = new Date(Number(msg.date) * 1000);
                dateEl.textContent = Number.isNaN(d.getTime()) ? '-' : d.toLocaleString();
            } else {
                dateEl.textContent = '-';
            }
        }
        const captionEl = document.getElementById('tg-file-modal-caption');
        if (captionEl) {
            const text = String(msg.text || '').trim();
            captionEl.textContent = text;
            captionEl.classList.toggle('hidden', !text);
        }
        const restricted = Boolean(browser._activeDialogMeta?.noforwards) || Boolean(msg.noforwards);
        const forwardBtn = document.getElementById('tg-file-modal-forward-btn');
        if (forwardBtn) forwardBtn.disabled = restricted;
        document.getElementById('tg-file-modal-noforwards-notice')?.classList.toggle('hidden', !restricted);
        browser._syncFileModalSelectBtn(msg);
        modal.classList.remove('hidden');
    },

    closeFileActionModal(browser) {
        browser._activeFileModalMsg = null;
        document.getElementById('tg-file-action-modal')?.classList.add('hidden');
    },

    syncDrawerModeFields(browser) {
        const checkedMode = document.querySelector('input[name="tg-ingest-mode"]:checked')?.value || 'forward';
        const isLocal = checkedMode === 'local';
        document.getElementById('tg-cloud-folder-field')?.classList.toggle('hidden', isLocal);
        document.getElementById('tg-local-dir-field')?.classList.toggle('hidden', !isLocal);
        const confirmBtn = document.getElementById('tg-confirm-ingest-btn');
        if (confirmBtn) {
            confirmBtn.textContent = isLocal
                ? browser._t('telegram.btn_confirm_local_download', 'Download to Disk')
                : browser._t('telegram.btn_confirm_ingest', 'Start Ingest');
        }
    },

    async initLocalDirIfEmpty(browser) {
        const input = document.getElementById('tg-local-dir-input');
        if (!input || input.value.trim()) return;
        if (browser._localDir) {
            input.value = browser._localDir;
            return;
        }
        try {
            if (typeof ApiService?.getSettings === 'function') {
                const raw = await ApiService.getSettings();
                const settings = typeof raw === 'string' ? JSON.parse(raw) : (raw || {});
                const saved = String(settings.lastLocalIngestPath || settings.defaultDownloadPath || '').trim();
                if (saved) {
                    browser._localDir = saved;
                    input.value = saved;
                }
            }
        } catch (_err) {}
    },

    async browseLocalDir(browser) {
        if (typeof ApiService?.selectDirectory !== 'function') return;
        const chosen = await ApiService.selectDirectory(
            browser._t('telegram.dialog_select_local_dir', 'Select Download Folder')
        );
        if (!chosen) return;
        browser._localDir = String(chosen).trim();
        const input = document.getElementById('tg-local-dir-input');
        if (input) input.value = browser._localDir;
        if (typeof ApiService?.saveSetting === 'function') {
            ApiService.saveSetting('lastLocalIngestPath', browser._localDir);
        }
    },

    openDrawer(browser, preferredMode = null) {
        if (browser._selectedMap.size === 0) return;
        const drawer = document.getElementById('tg-ingest-drawer');
        if (drawer) drawer.classList.remove('collapsed');

        const selected = Array.from(browser._selectedMap.values());
        const hasRestricted = Boolean(browser._activeDialogMeta?.noforwards)
            || selected.some((item) => Boolean(item.noforwards));
        const forwardRadio = document.querySelector('input[name="tg-ingest-mode"][value="forward"]');
        const encRadio = document.querySelector('input[name="tg-ingest-mode"][value="encrypted"]');
        const localRadio = document.querySelector('input[name="tg-ingest-mode"][value="local"]');
        const notice = document.getElementById('tg-noforwards-notice');

        if (preferredMode === 'forward' && forwardRadio) forwardRadio.checked = true;
        else if (preferredMode === 'encrypted' && encRadio) encRadio.checked = true;
        else if (preferredMode === 'local' && localRadio) localRadio.checked = true;

        if (forwardRadio) forwardRadio.disabled = hasRestricted;
        if (hasRestricted && encRadio && !localRadio?.checked) encRadio.checked = true;
        if (notice) notice.classList.toggle('hidden', !hasRestricted);

        browser._syncDrawerModeFields();
        browser._initLocalDirIfEmpty();
        browser._refreshFolderOptions();
    },

    closeDrawer() {
        document.getElementById('tg-ingest-drawer')?.classList.add('collapsed');
    },

    clearSelection(browser) {
        browser._selectedMap.clear();
        browser._lastSelectedKey = null;
        const listEl = document.getElementById('tg-message-list');
        if (listEl) listEl.classList.remove('is-selecting');
        document.querySelectorAll('#tg-message-list .tg-msg-card.selected').forEach((el) => {
            el.classList.remove('selected');
        });
        document.querySelectorAll('#tg-message-list .tg-msg-row.selected, #tg-message-list .tg-album-tile.selected').forEach((el) => {
            el.classList.remove('selected');
        });
        document.querySelectorAll('#tg-message-list .tg-msg-check').forEach((chk) => {
            chk.checked = false;
        });
        browser._updateSelectionDock();
        browser._updateSelectAllButton();
        browser._syncAlbumButtons();
        browser.closeDrawer();
    },

    updateSelectionDock(browser) {
        const dock = document.getElementById('tg-selection-dock');
        const label = document.getElementById('tg-selected-count');
        const idleHint = document.getElementById('tg-dock-idle-hint');
        const clearBtn = document.getElementById('tg-dock-clear-btn');
        const forwardBtn = document.getElementById('tg-dock-forward-btn');
        const count = browser._selectedMap.size;
        const hasSelection = count > 0;
        const selected = hasSelection ? Array.from(browser._selectedMap.values()) : [];
        const hasRestricted = hasSelection && (
            Boolean(browser._activeDialogMeta?.noforwards)
            || selected.some((item) => Boolean(item.noforwards))
        );
        if (dock) {
            dock.classList.remove('hidden');
            dock.classList.toggle('has-selection', hasSelection);
        }
        if (label) {
            label.classList.toggle('hidden', !hasSelection);
            label.textContent = browser._t('telegram.selected_count', '{count} selected').replace(
                '{count}',
                String(count)
            );
        }
        if (idleHint) idleHint.classList.toggle('hidden', hasSelection);
        if (clearBtn) clearBtn.disabled = !hasSelection;
        document.querySelectorAll('#tg-selection-dock [data-tg-dock-mode]').forEach((btn) => {
            btn.disabled = !hasSelection;
        });
        if (forwardBtn) {
            forwardBtn.disabled = !hasSelection || hasRestricted;
            if (hasRestricted) {
                forwardBtn.setAttribute(
                    'data-tooltip',
                    browser._t('telegram.noforwards_locked', 'Forwarding is restricted in this chat.')
                );
            } else {
                forwardBtn.removeAttribute('data-tooltip');
            }
        }
    },

    updateSelectAllButton(browser) {
        const btn = document.getElementById('tg-select-all-btn');
        if (!btn) return;
        const order = Array.isArray(browser._selectableOrder) ? browser._selectableOrder : [];
        const mediaEntries = order.filter((entry) => entry && entry.msg && entry.msg.media_type);
        const allSelected = mediaEntries.length > 0
            && mediaEntries.every((entry) => browser._selectedMap.has(entry.key));
        btn.classList.toggle('active', allSelected);
        const tip = allSelected
            ? browser._t('telegram.btn_deselect_all_media', 'Deselect All')
            : browser._t('telegram.btn_select_all_media', 'Select Loaded Media');
        btn.setAttribute('data-tooltip', tip);
        btn.removeAttribute('title');
        window.TooltipManager?.refresh?.(btn);
    },

    syncSelectionDom(browser) {
        const listEl = document.getElementById('tg-message-list');
        if (listEl) {
            listEl.querySelectorAll('.tg-msg-card[data-chat-id][data-msg-id]').forEach((card) => {
                const key = `${card.dataset.chatId}:${card.dataset.msgId}`;
                const selected = browser._selectedMap.has(key);
                card.classList.toggle('selected', selected);
                const row = card.closest('.tg-msg-row');
                if (row && !card.classList.contains('tg-album-tile')) {
                    row.classList.toggle('selected', selected);
                }
                if (selected) {
                    card.classList.remove('just-deselected');
                    if (row && !card.classList.contains('tg-album-tile')) row.classList.remove('just-deselected');
                }
                const chk = card.querySelector('.tg-msg-check');
                if (chk) chk.checked = selected;
            });
            listEl.classList.toggle('is-selecting', browser._selectedMap.size > 0);
        }
        browser._updateSelectionDock();
        browser._updateSelectAllButton();
        browser._syncAlbumButtons();
    },

    /** Synchronize every album select-all button with the current selection state. */
    syncAlbumButtons(browser) {
        const listEl = document.getElementById('tg-message-list');
        if (!listEl) return;
        listEl.querySelectorAll('.tg-album-select-all-btn').forEach((btn) => {
            const bubble = btn.closest ? btn.closest('.tg-bubble') : null;
            const tiles = bubble
                ? Array.from(bubble.querySelectorAll('.tg-album-tile[data-chat-id][data-msg-id]'))
                : [];
            const total = tiles.length;
            let selectedCount = 0;
            for (const tile of tiles) {
                const key = `${tile.dataset.chatId}:${tile.dataset.msgId}`;
                if (browser._selectedMap.has(key)) selectedCount += 1;
            }
            const allSelected = total > 0 && selectedCount === total;
            btn.classList.toggle('is-active', allSelected);
            let labelKey = 'telegram.album_select_all';
            let fallback = 'Select album ({count})';
            if (allSelected) {
                labelKey = 'telegram.album_deselect_all';
                fallback = 'Deselect album ({count})';
            } else if (selectedCount > 0) {
                labelKey = 'telegram.album_selected_partial';
                fallback = '{selected}/{total} selected';
            }
            const text = browser._t(labelKey, fallback)
                .split('{count}').join(String(total))
                .split('{selected}').join(String(selectedCount))
                .replace('{total}', String(total));
            const label = btn.querySelector('.tg-album-select-label');
            if (label) label.textContent = text;
            else btn.textContent = text;
        });
    },

    /** Select or deselect every media item that belongs to one album. */
    toggleSelectAlbum(browser, items, shouldSelect) {
        window.getSelection?.()?.removeAllRanges?.();
        const list = Array.isArray(items) ? items : [];
        let lastKey = null;
        for (const item of list) {
            if (!item || !item.media_type) continue;
            const key = `${item.chat_id}:${item.msg_id}`;
            if (shouldSelect) browser._selectedMap.set(key, item);
            else browser._selectedMap.delete(key);
            lastKey = key;
        }
        if (lastKey) browser._lastSelectedKey = lastKey;
        browser._syncSelectionDom();
    },

    toggleSelectMessage(browser, msg, explicitChecked = null) {
        if (!msg || !msg.media_type) return;
        window.getSelection?.()?.removeAllRanges?.();
        const key = `${msg.chat_id}:${msg.msg_id}`;
        const checked = explicitChecked === null || explicitChecked === undefined
            ? !browser._selectedMap.has(key)
            : Boolean(explicitChecked);
        if (checked) {
            browser._selectedMap.set(key, msg);
        } else {
            browser._selectedMap.delete(key);
        }
        browser._lastSelectedKey = key;
        browser._syncSelectionDom();
    },

    selectRangeTo(browser, msg) {
        if (!msg || !msg.media_type) return;
        window.getSelection?.()?.removeAllRanges?.();
        const targetKey = `${msg.chat_id}:${msg.msg_id}`;
        const order = Array.isArray(browser._selectableOrder) ? browser._selectableOrder : [];
        const keys = order.map((entry) => entry && entry.key);
        const targetIdx = keys.indexOf(targetKey);
        const anchorIdx = browser._lastSelectedKey ? keys.indexOf(browser._lastSelectedKey) : -1;
        if (targetIdx < 0 || anchorIdx < 0) {
            browser.toggleSelectMessage(msg, true);
            return;
        }
        const lo = Math.min(anchorIdx, targetIdx);
        const hi = Math.max(anchorIdx, targetIdx);
        for (let i = lo; i <= hi; i += 1) {
            const entry = order[i];
            if (entry && entry.msg && entry.msg.media_type) {
                browser._selectedMap.set(entry.key, entry.msg);
            }
        }
        browser._lastSelectedKey = targetKey;
        browser._syncSelectionDom();
    },

    toggleSelectAllMedia(browser) {
        window.getSelection?.()?.removeAllRanges?.();
        const order = Array.isArray(browser._selectableOrder) ? browser._selectableOrder : [];
        const mediaEntries = order.filter((entry) => entry && entry.msg && entry.msg.media_type);
        if (mediaEntries.length === 0) return;
        const allSelected = mediaEntries.every((entry) => browser._selectedMap.has(entry.key));
        if (allSelected) {
            browser.clearSelection();
            return;
        }
        for (const entry of mediaEntries) {
            browser._selectedMap.set(entry.key, entry.msg);
        }
        browser._lastSelectedKey = mediaEntries[mediaEntries.length - 1].key;
        browser._syncSelectionDom();
    },

    async refreshFolderOptions(forceRefresh = false) {
        const selectEl = document.getElementById('tg-target-folder-select');
        if (!selectEl) return;
        let folders = typeof AppState !== 'undefined' && Array.isArray(AppState.folderTreeData) ? AppState.folderTreeData : [];
        if ((forceRefresh || folders.length === 0) && typeof ApiService?.getFolderTreeData === 'function') {
            const loaded = await ApiService.getFolderTreeData();
            if (Array.isArray(loaded)) {
                folders = loaded;
                if (typeof AppState !== 'undefined') AppState.folderTreeData = loaded;
            }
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

    async createInlineFolder(browser) {
        const selectEl = document.getElementById('tg-target-folder-select');
        const parentId = Number(selectEl?.value) || AppState?.currentFolderId;
        if (!parentId || typeof ApiService?.createFolder !== 'function') return;
        const folderName = await UIModals?.showPrompt?.(
            browser._t('main.new_create_folder', 'Create Folder'),
            browser._t('dialog.prompt_msg', 'Enter folder name:')
        );
        if (!folderName) return;
        const res = await ApiService.createFolder(parentId, folderName);
        if (res && res.success) {
            await browser._refreshFolderOptions(true);
            if (selectEl && res.folder?.id) selectEl.value = String(res.folder.id);
        }
    },

    async confirmIngest(browser) {
        const items = Array.from(browser._selectedMap.values());
        if (items.length === 0 || typeof ApiService?.enqueueTelegramIngest !== 'function') return;
        const checkedMode = document.querySelector('input[name="tg-ingest-mode"]:checked')?.value || 'forward';
        const isLocal = checkedMode === 'local';
        const folderId = isLocal ? null : (Number(document.getElementById('tg-target-folder-select')?.value) || null);
        const localDir = isLocal ? (document.getElementById('tg-local-dir-input')?.value?.trim() || browser._localDir || null) : null;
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
                    browser._t('telegram.msg_local_download_started', 'Download queued. Track live progress in Transfers -> Downloads.')
                );
            } else {
                ToastManager?.success?.(browser._t('telegram.msg_ingest_started', 'Ingest queued.'));
            }
            browser.clearSelection();
        } else {
            UIManager?.handleBackendError?.(res);
        }
    },
};

window.TelegramIngestActions = TelegramIngestActions;
