const ShareController = {
    _appState: null,
    _apiService: null,
    _uiModals: null,
    _uiManager: null,
    _refreshAllCallback: null,
    _navigateToCallback: null,
    _shares: [],
    _lastImportedFolderId: null,
    _previewedLink: null,
    _previewData: null,
    _activeRequestId: null,
    _isOperating: false,
    _cancelling: false,
    _loadSharesSeq: 0,
    _deleteRenderTimer: null,
    _queuedIncomingLink: null,

    _extractShareLink(rawText) {
        if (typeof rawText !== 'string' || !rawText) return '';
        const match = rawText.match(/tdrive:\/\/s\/([A-Za-z0-9_-]{8,256})/i);
        return match ? `tdrive://s/${match[1]}` : '';
    },

    _setCancelButtonsDisabled(disabled) {
        const createCancel = document.getElementById('share-create-cancel-btn');
        const importCancel = document.getElementById('share-import-cancel-btn');
        if (createCancel) createCancel.disabled = Boolean(disabled);
        if (importCancel) importCancel.disabled = Boolean(disabled);
    },

    _drainQueuedIncomingLink() {
        const queued = ShareController._queuedIncomingLink;
        if (!queued || ShareController._isOperating) return;
        ShareController._queuedIncomingLink = null;
        setTimeout(() => {
            ShareController.handleIncomingShareLink(queued);
        }, 0);
    },

    init(dependencies) {
        ShareController._appState = dependencies.appState;
        ShareController._apiService = dependencies.apiService;
        ShareController._uiModals = dependencies.uiModals;
        ShareController._uiManager = dependencies.uiManager;
        ShareController._refreshAllCallback = dependencies.refreshAllCallback;
        ShareController._navigateToCallback = dependencies.navigateToCallback;

        document.getElementById('new-import-share-btn')?.addEventListener('click', (e) => {
            e.stopPropagation();
            document.querySelectorAll('.popover').forEach(p => p.classList.add('hidden'));
            ShareController.openImportModal();
        });

        document.getElementById('share-page-import-btn')?.addEventListener('click', () => {
            ShareController.openImportModal();
        });

        let shareSearchTimer = null;
        document.getElementById('share-search-input')?.addEventListener('input', (e) => {
            const val = e.target.value;
            if (shareSearchTimer) clearTimeout(shareSearchTimer);
            shareSearchTimer = setTimeout(() => {
                ShareView.renderShareList(ShareController._shares, val);
            }, 150);
        });

        document.getElementById('share-create-close-btn')?.addEventListener('click', () => ShareController._closeCreateModal());
        document.getElementById('share-create-done-btn')?.addEventListener('click', () => ShareController._closeCreateModal());
        document.getElementById('share-create-cancel-btn')?.addEventListener('click', () => ShareController.cancelCurrentOperation());
        const createModalEl = document.getElementById('share-create-modal');
        if (createModalEl && typeof UIManager !== 'undefined' && typeof UIManager.bindBackdropClose === 'function') {
            UIManager.bindBackdropClose(createModalEl, () => ShareController._closeCreateModal(), { stopPropagation: true });
        }
        document.getElementById('share-goto-manage-btn')?.addEventListener('click', () => {
            ShareController._closeCreateModal();
            if (typeof window.switchPage === 'function') window.switchPage('shared');
        });
        document.getElementById('share-copy-link-btn')?.addEventListener('click', (e) => {
            const linkVal = document.getElementById('share-created-link-input')?.value || '';
            ShareController.copyShareLink(linkVal, e.currentTarget);
        });

        document.getElementById('share-import-close-btn')?.addEventListener('click', () => ShareController._closeImportModal());
        document.getElementById('share-import-cancel-btn')?.addEventListener('click', () => ShareController._closeImportModal());
        const importModalEl = document.getElementById('share-import-modal');
        if (importModalEl && typeof UIManager !== 'undefined' && typeof UIManager.bindBackdropClose === 'function') {
            UIManager.bindBackdropClose(importModalEl, () => ShareController._closeImportModal(), { stopPropagation: true });
        }
        document.getElementById('share-import-back-btn')?.addEventListener('click', () => {
            ShareView.setImportModalStage('input');
            const input = document.getElementById('share-import-input');
            input?.focus();
            input?.select();
        });
        document.getElementById('share-import-retry-btn')?.addEventListener('click', () => {
            ShareView.setImportModalStage('input');
            document.getElementById('share-import-input')?.focus();
        });
        document.getElementById('share-import-preview-btn')?.addEventListener('click', () => ShareController.previewImport());
        document.getElementById('share-import-submit-btn')?.addEventListener('click', () => ShareController.submitImport());
        document.getElementById('share-import-input')?.addEventListener('keydown', (e) => {
            if (e.key === 'Enter') ShareController.previewImport();
        });
        let shareTreeFilterTimer = null;
        document.getElementById('share-import-tree-filter')?.addEventListener('input', (e) => {
            const val = e.target.value;
            if (shareTreeFilterTimer) clearTimeout(shareTreeFilterTimer);
            shareTreeFilterTimer = setTimeout(() => {
                ShareView.renderImportPreviewTree(val);
            }, 150);
        });
        document.getElementById('share-import-tree-toggle-btn')?.addEventListener('click', () => {
            ShareView.toggleAllPreviewFolders();
        });
        document.getElementById('share-import-preview-tree')?.addEventListener('click', (e) => {
            const folderRow = e.target.closest('.share-preview-node-row.is-folder');
            if (folderRow) {
                folderRow.closest('.share-preview-folder')?.classList.toggle('is-collapsed');
            }
        });
        document.getElementById('share-import-paste-btn')?.addEventListener('click', async () => {
            const input = document.getElementById('share-import-input');
            if (!input) return;
            try {
                const txt = await ShareController._apiService.readFromClipboard();
                if (typeof txt === 'string' && txt.trim()) {
                    const extracted = ShareController._extractShareLink(txt);
                    const trimmed = extracted || txt.trim();
                    input.value = trimmed;
                    const errEl = document.getElementById('share-import-validation-err');
                    errEl?.classList.add('hidden');
                    input.classList.remove('input-error', 'shake');
                    if (extracted) {
                        ShareController.previewImport(extracted);
                        return;
                    }
                }
            } catch (err) {
                console.error('Failed to read clipboard:', err);
            } finally {
                input.focus();
            }
        });
        document.getElementById('share-import-goto-btn')?.addEventListener('click', () => {
            const targetId = ShareController._lastImportedFolderId;
            ShareController._closeImportModal();
            if (typeof window.switchPage === 'function') window.switchPage('files');
            if (targetId && typeof ShareController._navigateToCallback === 'function') {
                ShareController._navigateToCallback(targetId);
            }
        });

        window.tdrive_bridge?.share_link_received?.connect((link) => {
            ShareController.handleIncomingShareLink(link);
            if (typeof ShareController._apiService?.consumePendingShareLink === 'function') {
                ShareController._apiService.consumePendingShareLink();
            }
        });

        document.addEventListener('keydown', (e) => {
            if (e.key !== 'Escape' || ShareController._isOperating) return;
            const createModal = document.getElementById('share-create-modal');
            const importModal = document.getElementById('share-import-modal');
            if (importModal && !importModal.classList.contains('hidden')) {
                ShareController._closeImportModal();
            } else if (createModal && !createModal.classList.contains('hidden')) {
                ShareController._closeCreateModal();
            }
        });
    },

    reset() {
        ShareController._loadSharesSeq += 1;
        if (ShareController._deleteRenderTimer) {
            clearTimeout(ShareController._deleteRenderTimer);
            ShareController._deleteRenderTimer = null;
        }
        ShareController._shares = [];
        ShareController._lastImportedFolderId = null;
        ShareController._previewedLink = null;
        ShareController._previewData = null;
        ShareController._activeRequestId = null;
        ShareController._isOperating = false;
        ShareController._cancelling = false;
        ShareController._queuedIncomingLink = null;
        ShareController._setCancelButtonsDisabled(false);
        ShareView._expandedShares.clear();
        ShareView._previewTreeNodes = [];
        if (ShareView._renderState.observer) {
            ShareView._renderState.observer.disconnect();
            ShareView._renderState.observer = null;
        }
        UIManager.toggleModal('share-create-modal', false);
        UIManager.toggleModal('share-import-modal', false);
        const searchInput = document.getElementById('share-search-input');
        if (searchInput) searchInput.value = '';
        ShareView.renderShareList([], '');
    },

    refreshOnLanguageChange() {
        if (ShareController._appState?.currentPage === 'shared') {
            const searchQuery = document.getElementById('share-search-input')?.value || '';
            ShareView.renderShareList(ShareController._shares, searchQuery);
        }
    },

    async loadShares() {
        const reqSeq = ++ShareController._loadSharesSeq;
        if (ShareController._deleteRenderTimer) {
            clearTimeout(ShareController._deleteRenderTimer);
            ShareController._deleteRenderTimer = null;
        }
        ShareController._uiManager?.startProgress();
        try {
            const res = await ShareController._apiService.getShares();
            if (reqSeq !== ShareController._loadSharesSeq) return;
            if (res && res.success) {
                ShareController._shares = res.shares || [];
                const query = document.getElementById('share-search-input')?.value || '';
                ShareView.renderShareList(ShareController._shares, query);
            } else if (res) {
                ShareController._uiManager?.handleBackendError(res);
            }
        } catch (err) {
            if (reqSeq === ShareController._loadSharesSeq) {
                console.error('Failed to load shares:', err);
            }
        } finally {
            ShareController._uiManager?.stopProgress();
        }
    },

    async handleCreateShare() {
        if (ShareController._isOperating) return;
        const selected = ShareController._appState?.selectedItems || [];
        if (selected.length === 0) {
            return ShareController._uiModals.showAlert(window.t('dialog.alert_title'), window.t('share.select_items_first'), 'btn-primary');
        }

        const hasSharedZone = selected.some(item => {
            if (item.type === 'folder' && UIManager.isSharedRoot(item)) return true;
            const parentId = item.parent_id ?? ShareController._appState.currentFolderId;
            return UIManager.isInsideSharedZone(parentId, ShareController._appState.folderMap);
        });
        if (hasSharedZone) {
            return ShareController._uiModals.showAlert(window.t('dialog.err_invalid_op'), window.t('share.reshare_blocked'), 'btn-primary');
        }

        ShareController._isOperating = true;
        ShareController._cancelling = false;
        ShareController._setCancelButtonsDisabled(false);
        ShareController._activeRequestId = null;
        ShareView.setCreateModalStage('loading', { stage: 'scanning' });
        UIManager.toggleModal('share-create-modal', true);

        try {
            const itemsPayload = selected.map(i => ({ id: i.id, type: i.type }));
            const res = await ShareController._apiService.createShare(itemsPayload, {
                onProgress: (prog) => ShareView.updateCreateProgress(prog),
                onRequestId: (rid) => { ShareController._activeRequestId = rid; },
            });
            if (res && res.success) {
                ShareView.setCreateModalStage('success', res);
                if (ShareController._appState?.currentPage === 'shared') {
                    await ShareController.loadShares();
                }
            } else if (res?.error_code === 'CANCELLED') {
                UIManager.toggleModal('share-create-modal', false);
            } else {
                const errCode = res?.error_code;
                const msg = errCode ? window.t(`errors.${errCode}`) : window.t('dialog.err_internal');
                ShareView.setCreateModalStage('error', { message: msg });
            }
        } catch (err) {
            console.error('Create share failed:', err);
            ShareView.setCreateModalStage('error', { message: window.t('dialog.err_backend') });
        } finally {
            ShareController._activeRequestId = null;
            ShareController._isOperating = false;
            ShareController._cancelling = false;
            ShareController._setCancelButtonsDisabled(false);
            ShareController._drainQueuedIncomingLink();
        }
    },

    async cancelCurrentOperation() {
        if (!ShareController._isOperating || !ShareController._activeRequestId || ShareController._cancelling) return;
        const reqId = ShareController._activeRequestId;
        ShareController._cancelling = true;
        ShareController._setCancelButtonsDisabled(true);
        if (typeof ShareController._apiService?.cancelShareOperation === 'function') {
            try {
                await ShareController._apiService.cancelShareOperation(reqId);
            } catch (err) {
                console.error('Failed to cancel share operation:', err);
            }
        }
    },

    openImportModal(prefillLink = '') {
        if (ShareController._isOperating) return;
        const cleanPrefill = ShareController._extractShareLink(prefillLink) || (typeof prefillLink === 'string' ? prefillLink.trim() : '');
        document.querySelectorAll('.popover').forEach(p => p.classList.add('hidden'));
        const input = document.getElementById('share-import-input');
        const errEl = document.getElementById('share-import-validation-err');
        if (input) {
            input.value = cleanPrefill;
            input.classList.remove('input-error', 'shake');
        }
        if (errEl) errEl.classList.add('hidden');
        ShareController._lastImportedFolderId = null;
        ShareController._previewedLink = null;
        ShareController._previewData = null;
        ShareView.setImportModalStage('input');
        UIManager.toggleModal('share-import-modal', true);
        setTimeout(() => {
            if (cleanPrefill && ShareController._extractShareLink(cleanPrefill)) {
                ShareController.previewImport(cleanPrefill);
            } else {
                input?.focus();
            }
        }, 60);
    },

    handleIncomingShareLink(rawLink) {
        const link = ShareController._extractShareLink(rawLink);
        if (!link) return;
        if (ShareController._isOperating) {
            ShareController._queuedIncomingLink = link;
            return;
        }

        const modal = document.getElementById('share-import-modal');
        const input = document.getElementById('share-import-input');
        if (
            modal && !modal.classList.contains('hidden')
            && ((input && ShareController._extractShareLink(input.value) === link) || ShareController._previewedLink === link)
        ) {
            return;
        }
        ShareController.openImportModal(link);
    },

    async previewImport(explicitLink = null) {
        if (ShareController._isOperating) return;
        const input = document.getElementById('share-import-input');
        const errEl = document.getElementById('share-import-validation-err');
        const rawInput = typeof explicitLink === 'string' ? explicitLink : (input?.value || '');
        const link = ShareController._extractShareLink(rawInput);

        if (!link) {
            if (errEl) {
                errEl.textContent = window.t('errors.SHARE_LINK_INVALID');
                errEl.classList.remove('hidden');
            }
            if (input) {
                input.classList.add('input-error', 'shake');
                setTimeout(() => input.classList.remove('shake'), 350);
                input.focus();
            }
            return;
        }

        if (input) input.value = link;
        ShareController._isOperating = true;
        ShareController._cancelling = false;
        ShareController._setCancelButtonsDisabled(false);
        ShareController._activeRequestId = null;
        ShareController._previewedLink = null;
        ShareController._previewData = null;
        ShareView.setImportModalStage('loading', { mode: 'preview', stage: 'parsing' });

        try {
            const res = await ShareController._apiService.previewShare(link, {
                onProgress: (prog) => ShareView.updateImportProgress({ mode: 'preview', ...(prog || {}) }),
                onRequestId: (rid) => { ShareController._activeRequestId = rid; },
            });
            if (res && res.success) {
                ShareController._previewedLink = link;
                ShareController._previewData = res;
                ShareView.setImportModalStage('preview', res);
            } else if (res?.error_code === 'CANCELLED') {
                ShareView.setImportModalStage('input');
            } else {
                const errCode = res?.error_code;
                const msg = errCode ? window.t(`errors.${errCode}`) : window.t('dialog.err_internal');
                ShareView.setImportModalStage('error', { message: msg });
            }
        } catch (err) {
            console.error('Preview share failed:', err);
            ShareView.setImportModalStage('error', { message: window.t('dialog.err_backend') });
        } finally {
            ShareController._activeRequestId = null;
            ShareController._isOperating = false;
            ShareController._cancelling = false;
            ShareController._setCancelButtonsDisabled(false);
            ShareController._drainQueuedIncomingLink();
        }
    },

    async submitImport() {
        if (ShareController._isOperating) return;
        const input = document.getElementById('share-import-input');
        const errEl = document.getElementById('share-import-validation-err');
        const link = ShareController._extractShareLink(ShareController._previewedLink || input?.value || '');

        if (!link) {
            if (errEl) {
                errEl.textContent = window.t('errors.SHARE_LINK_INVALID');
                errEl.classList.remove('hidden');
            }
            if (input) {
                input.classList.add('input-error', 'shake');
                setTimeout(() => input.classList.remove('shake'), 350);
                input.focus();
            }
            return;
        }

        ShareController._isOperating = true;
        ShareController._cancelling = false;
        ShareController._setCancelButtonsDisabled(false);
        ShareController._activeRequestId = null;
        ShareView.setImportModalStage('loading', { mode: 'import', stage: 'parsing' });

        try {
            const res = await ShareController._apiService.importShare(link, {
                onProgress: (prog) => ShareView.updateImportProgress({ mode: 'import', ...(prog || {}) }),
                onRequestId: (rid) => { ShareController._activeRequestId = rid; },
            });
            if (res && res.success) {
                ShareController._lastImportedFolderId = res.import_folder_id;
                if (typeof ShareController._refreshAllCallback === 'function') {
                    await ShareController._refreshAllCallback();
                }
                ShareView.setImportModalStage('success', res);
            } else if (res?.error_code === 'CANCELLED') {
                if (ShareController._previewData) {
                    ShareController._previewedLink = link;
                    ShareView.setImportModalStage('preview', ShareController._previewData);
                } else {
                    ShareView.setImportModalStage('input');
                }
            } else {
                const errCode = res?.error_code;
                const msg = errCode ? window.t(`errors.${errCode}`) : window.t('dialog.err_internal');
                ShareView.setImportModalStage('error', { message: msg });
            }
        } catch (err) {
            console.error('Import share failed:', err);
            ShareView.setImportModalStage('error', { message: window.t('dialog.err_backend') });
        } finally {
            ShareController._isOperating = false;
            ShareController._cancelling = false;
            ShareController._setCancelButtonsDisabled(false);
            ShareController._activeRequestId = null;
            ShareController._drainQueuedIncomingLink();
        }
    },

    async handleDeleteShare(share, cardEl) {
        if (ShareController._isOperating) return;
        const msg = window.t('share.confirm_delete_msg').replace('{title}', UIManager.escapeHtml(share.title || ''));
        const confirmed = await ShareController._uiModals.showConfirm(window.t('share.confirm_delete_title'), msg, 'btn-danger');
        if (!confirmed || ShareController._isOperating) return;

        ShareController._isOperating = true;
        const seqAtDelete = ShareController._loadSharesSeq;
        cardEl?.classList.add('is-removing');
        try {
            const res = await ShareController._apiService.deleteShare(share.id);
            if (res && res.success) {
                ShareController._shares = ShareController._shares.filter(s => s.id !== share.id);
                ShareView._expandedShares.delete(share.id);
                if (ShareController._deleteRenderTimer) {
                    clearTimeout(ShareController._deleteRenderTimer);
                }
                ShareController._deleteRenderTimer = setTimeout(() => {
                    ShareController._deleteRenderTimer = null;
                    if (seqAtDelete !== ShareController._loadSharesSeq) return;
                    const liveQuery = document.getElementById('share-search-input')?.value || '';
                    ShareView.renderShareList(ShareController._shares, liveQuery);
                }, 180);
            } else {
                cardEl?.classList.remove('is-removing');
                ShareController._uiManager?.handleBackendError(res);
            }
        } catch (err) {
            cardEl?.classList.remove('is-removing');
            console.error('Delete share failed:', err);
            ShareController._uiManager?.handleBackendError({ message: window.t('dialog.err_backend') });
        } finally {
            ShareController._isOperating = false;
            ShareController._drainQueuedIncomingLink();
        }
    },

    async copyShareLink(link, btnEl) {
        const ok = await ShareController._apiService.copyToClipboard(link);
        if (!ok || !btnEl) return;
        if (!btnEl.dataset.originalHtml) {
            btnEl.dataset.originalHtml = btnEl.innerHTML;
        }
        if (btnEl._copyResetTimer) {
            clearTimeout(btnEl._copyResetTimer);
        }
        btnEl.classList.add('copied');
        btnEl.innerHTML = `<i class="fas fa-check"></i> <span>${window.t('share.copied')}</span>`;
        btnEl._copyResetTimer = setTimeout(() => {
            btnEl._copyResetTimer = null;
            btnEl.classList.remove('copied');
            if (btnEl.dataset.originalHtml) {
                btnEl.innerHTML = btnEl.dataset.originalHtml;
                delete btnEl.dataset.originalHtml;
            }
        }, 1800);
    },

    _closeCreateModal() {
        if (ShareController._isOperating) {
            ShareController.cancelCurrentOperation();
            return;
        }
        UIManager.toggleModal('share-create-modal', false);
    },

    _closeImportModal() {
        if (ShareController._isOperating) {
            ShareController.cancelCurrentOperation();
            return;
        }
        UIManager.toggleModal('share-import-modal', false);
    },
};
