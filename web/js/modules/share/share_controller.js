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
                    const trimmed = txt.trim();
                    input.value = trimmed;
                    const errEl = document.getElementById('share-import-validation-err');
                    errEl?.classList.add('hidden');
                    input.classList.remove('input-error', 'shake');
                    if (trimmed.startsWith('tdrive://s/')) {
                        ShareController.previewImport(trimmed);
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
        ShareController._shares = [];
        ShareController._lastImportedFolderId = null;
        ShareController._previewedLink = null;
        ShareController._previewData = null;
        ShareController._isOperating = false;
        ShareView._expandedShares.clear();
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
        ShareController._uiManager?.startProgress();
        try {
            const res = await ShareController._apiService.getShares();
            if (res && res.success) {
                ShareController._shares = res.shares || [];
                const query = document.getElementById('share-search-input')?.value || '';
                ShareView.renderShareList(ShareController._shares, query);
            } else if (res) {
                ShareController._uiManager?.handleBackendError(res);
            }
        } catch (err) {
            console.error('Failed to load shares:', err);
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
        }
    },

    async cancelCurrentOperation() {
        if (!ShareController._isOperating || !ShareController._activeRequestId) return;
        const reqId = ShareController._activeRequestId;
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
        const cleanPrefill = typeof prefillLink === 'string' ? prefillLink.trim() : '';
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
            if (cleanPrefill && cleanPrefill.startsWith('tdrive://s/')) {
                ShareController.previewImport(cleanPrefill);
            } else {
                input?.focus();
            }
        }, 60);
    },

    handleIncomingShareLink(rawLink) {
        const link = typeof rawLink === 'string' ? rawLink.trim() : '';
        if (!link || !link.startsWith('tdrive://s/')) return;
        if (ShareController._isOperating) return;

        const modal = document.getElementById('share-import-modal');
        const input = document.getElementById('share-import-input');
        if (
            modal && !modal.classList.contains('hidden')
            && ((input && input.value.trim() === link) || ShareController._previewedLink === link)
        ) {
            return;
        }
        ShareController.openImportModal(link);
    },

    async previewImport(explicitLink = null) {
        if (ShareController._isOperating) return;
        const input = document.getElementById('share-import-input');
        const errEl = document.getElementById('share-import-validation-err');
        const link = (typeof explicitLink === 'string' ? explicitLink : (input?.value || '')).trim();

        if (!link || !link.startsWith('tdrive://s/')) {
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
        }
    },

    async submitImport() {
        if (ShareController._isOperating) return;
        const input = document.getElementById('share-import-input');
        const errEl = document.getElementById('share-import-validation-err');
        const link = (ShareController._previewedLink || input?.value || '').trim();

        if (!link || !link.startsWith('tdrive://s/')) {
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
            ShareController._activeRequestId = null;
        }
    },

    async handleDeleteShare(share, cardEl) {
        if (ShareController._isOperating) return;
        const msg = window.t('share.confirm_delete_msg').replace('{title}', UIManager.escapeHtml(share.title || ''));
        const confirmed = await ShareController._uiModals.showConfirm(window.t('share.confirm_delete_title'), msg, 'btn-danger');
        if (!confirmed || ShareController._isOperating) return;

        ShareController._isOperating = true;
        cardEl?.classList.add('is-removing');
        try {
            const res = await ShareController._apiService.deleteShare(share.id);
            if (res && res.success) {
                ShareController._shares = ShareController._shares.filter(s => s.id !== share.id);
                ShareView._expandedShares.delete(share.id);
                const query = document.getElementById('share-search-input')?.value || '';
                setTimeout(() => ShareView.renderShareList(ShareController._shares, query), 180);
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
        }
    },

    async copyShareLink(link, btnEl) {
        const ok = await ShareController._apiService.copyToClipboard(link);
        if (!ok || !btnEl) return;
        btnEl.classList.add('copied');
        const originalHtml = btnEl.innerHTML;
        btnEl.innerHTML = `<i class="fas fa-check"></i> <span>${window.t('share.copied')}</span>`;
        setTimeout(() => {
            btnEl.classList.remove('copied');
            btnEl.innerHTML = originalHtml;
        }, 1800);
    },

    _closeCreateModal() {
        if (ShareController._isOperating) return;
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
