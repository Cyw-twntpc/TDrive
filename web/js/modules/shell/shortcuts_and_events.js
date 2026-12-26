/**
 * @fileoverview Shell DOM event listener wiring and global keyboard shortcuts.
 */
window.ShellEvents = {
    _hasOpenModal() {
        return Boolean(
            document.querySelector('.modal-overlay:not(.hidden), .gallery-overlay:not(.hidden), #help-popover:not(.hidden), #settings-popover:not(.hidden)')
            || document.getElementById('audio-studio')?.dataset.mode === 'window'
        );
    },

    setupEventListeners(deps = {}) {
        const { navigateTo, switchPage, goBack, goForward, syncMainContentMetrics } = deps;
        const fileListBodyEl = document.getElementById('file-list-body');
        const searchInput = document.querySelector('.search-bar input');
        const searchScopeToggle = document.getElementById('search-scope-toggle');
        const closeTransferPageBtn = document.getElementById('close-transfer-page-btn');

        document.getElementById('logout-btn').addEventListener('click', () => ActionController.handleLogout());

        document.getElementById('new-upload-file-btn')?.addEventListener('click', (e) => {
            e.stopPropagation();
            document.querySelectorAll('.popover').forEach(p => p.classList.add('hidden'));
            ActionController.handleFileUpload();
        });
        document.getElementById('new-upload-folder-btn')?.addEventListener('click', (e) => {
            e.stopPropagation();
            document.querySelectorAll('.popover').forEach(p => p.classList.add('hidden'));
            ActionController.handleFolderUpload();
        });
        document.getElementById('new-create-folder-btn')?.addEventListener('click', (e) => {
            e.stopPropagation();
            document.querySelectorAll('.popover').forEach(p => p.classList.add('hidden'));
            ActionController.handleNewFolder();
        });

        document.querySelectorAll('.nav-item').forEach(item => {
            item.addEventListener('click', () => {
                if (item.classList.contains('disabled')) return;
                switchPage(item.dataset.page);
            });
        });

        const sidebarCollapseBtn = document.getElementById('sidebar-collapse-btn');
        const sidebarExpandBtn = document.getElementById('sidebar-expand-btn');
        const contextSidebar = document.getElementById('context-sidebar');
        if (sidebarCollapseBtn && contextSidebar) {
            sidebarCollapseBtn.addEventListener('click', () => {
                contextSidebar.classList.add('collapsed');
                sidebarExpandBtn?.classList.remove('hidden');
                AppState.sidebarCollapsed = true;
                SettingsHandler?.savePreference?.('sidebarCollapsed', true);
                AudioPlayerHandler?.updateVisibilityForPage?.();
                if (typeof requestAnimationFrame === 'function') {
                    requestAnimationFrame(syncMainContentMetrics);
                } else {
                    syncMainContentMetrics();
                }
            });
        }
        if (sidebarExpandBtn && contextSidebar) {
            sidebarExpandBtn.addEventListener('click', () => {
                contextSidebar.classList.remove('collapsed');
                sidebarExpandBtn.classList.add('hidden');
                AppState.sidebarCollapsed = false;
                SettingsHandler?.savePreference?.('sidebarCollapsed', false);
                AudioPlayerHandler?.updateVisibilityForPage?.();
                if (typeof requestAnimationFrame === 'function') {
                    requestAnimationFrame(syncMainContentMetrics);
                } else {
                    syncMainContentMetrics();
                }
            });
        }
        document.getElementById('nav-back-btn')?.addEventListener('click', () => goBack());
        document.getElementById('nav-forward-btn')?.addEventListener('click', () => goForward());
        window.addEventListener('mouseup', (e) => {
            if (e.button === 3) {
                e.preventDefault();
                goBack();
            } else if (e.button === 4) {
                e.preventDefault();
                goForward();
            }
        });
        if (contextSidebar) {
            contextSidebar.addEventListener('transitionend', () => syncMainContentMetrics());
        }
        const mainContent = document.querySelector('.main-content');
        if (mainContent && typeof ResizeObserver === 'function') {
            const mainObserver = new ResizeObserver(() => syncMainContentMetrics());
            mainObserver.observe(mainContent);
        }
        window.addEventListener('resize', syncMainContentMetrics);

        if (closeTransferPageBtn) {
            closeTransferPageBtn.addEventListener('click', () => switchPage('files'));
        }

        searchScopeToggle.addEventListener('click', () => {
            AppState.searchScope = (AppState.searchScope === 'all') ? 'current' : 'all';
            searchScopeToggle.textContent = (AppState.searchScope === 'all') ? window.t('main.search_scope_all') : window.t('main.search_scope_current');
            if (AppState.isSearching) ActionController.handleSearch(AppState.searchTerm);
        });

        document.getElementById('view-toggle-btn')?.addEventListener('click', () => {
            if (typeof SettingsHandler !== 'undefined' && typeof SettingsHandler.toggleActiveViewMode === 'function') {
                SettingsHandler.toggleActiveViewMode(AppState);
                return;
            }
            AppState.viewMode = AppState.viewMode === 'list' ? 'grid' : 'list';
            FileListHandler.sortAndRender(AppState);
        });

        let searchTimeout;
        const searchClearBtn = document.getElementById('search-clear-btn');
        searchInput.addEventListener('input', (e) => {
            searchClearBtn?.classList.toggle('hidden', !e.target.value.trim());
            clearTimeout(searchTimeout);
            searchTimeout = setTimeout(() => ActionController.handleSearch(e.target.value), 300);
        });
        searchClearBtn?.addEventListener('click', () => {
            clearTimeout(searchTimeout);
            ActionController.exitSearchMode();
            navigateTo(AppState.currentFolderId);
        });

        fileListBodyEl.addEventListener('item-rename', e => ActionController.handleRename(e.detail));
        fileListBodyEl.addEventListener('item-move', e => {
            document.querySelectorAll('.file-item.selected').forEach(el => el.classList.remove('selected'));
            e.target.closest('.file-item')?.classList.add('selected');
            AppState.selectedItems = [e.detail];
            ActionController.handleMove();
        });
        fileListBodyEl.addEventListener('item-download', e => {
            document.querySelectorAll('.file-item.selected').forEach(el => el.classList.remove('selected'));
            e.target.closest('.file-item')?.classList.add('selected');
            AppState.selectedItems = [e.detail];
            ActionController.handleDownload();
        });
        fileListBodyEl.addEventListener('item-delete', e => {
            AppState.selectedItems = [e.detail];
            ActionController.handleDelete();
        });
        fileListBodyEl.addEventListener('folder-dblclick', e => navigateTo(e.detail.id));

        document.addEventListener('open-gallery', (e) => {
            if (GalleryHandler) GalleryHandler.openGallery(e.detail.id);
        });
        document.addEventListener('play-video', (e) => {
            ActionController.handlePlayVideo(e.detail.id);
        });
        document.addEventListener('play-audio', (e) => {
            if (typeof AudioPlayerHandler !== 'undefined' && e.detail) {
                AudioPlayerHandler.playFromFileList(e.detail.id, e.detail.name);
            }
        });
        document.addEventListener('item-add-playlist', (e) => {
            if (typeof AudioPlayerHandler !== 'undefined' && e.detail) {
                AudioPlayerHandler.openPlaylistPicker(e.detail.ids || [], e.detail.names || []);
            }
        });
        document.getElementById('ft-add-playlist-btn')?.addEventListener('click', () => {
            if (typeof AudioPlayerHandler === 'undefined' || typeof FileListView === 'undefined') return;
            const audioItems = AppState.selectedItems.filter(
                item => item.type === 'file' && FileListView.isAudioFile(item.name)
            );
            if (audioItems.length > 0) {
                AudioPlayerHandler.openPlaylistPicker(
                    audioItems.map(i => i.id),
                    audioItems.map(i => i.name)
                );
            }
        });
        document.addEventListener('preview-text', (e) => {
            if (TextHandler) TextHandler.openPreview(e.detail.id, e.detail.name);
        });
        document.addEventListener('preview-document', (e) => {
            if (DocumentHandler) DocumentHandler.openDocument(e.detail.id);
        });
        document.addEventListener('open-item-details', (e) => {
            if (!e.detail) return;
            AppState.selectedItems.length = 0;
            AppState.selectedItems.push(e.detail);
            AppState.lastSelectedAnchorKey = `${e.detail.type}:${e.detail.id}`;
            FileListHandler._syncSelectionDom(AppState);
            ActionController.handleDetails();
        });

        window.ShellEvents.setupKeyboardShortcuts({ navigateTo, goBack, goForward, searchInput });
    },

    setupKeyboardShortcuts(deps = {}) {
        const { navigateTo, goBack, goForward, searchInput } = deps;
        const hasOpenModal = () => window.ShellEvents._hasOpenModal();

        document.addEventListener('keydown', (e) => {
            const activeTag = document.activeElement?.tagName;
            const isTyping = activeTag === 'INPUT' || activeTag === 'TEXTAREA' || document.activeElement?.isContentEditable;

            if (e.key === 'F1') {
                e.preventDefault();
                if (typeof HelpCenter !== 'undefined') HelpCenter.toggle();
                return;
            }

            if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'f') {
                if (AppState.currentPage === 'files' && !hasOpenModal()) {
                    e.preventDefault();
                    searchInput?.focus();
                    searchInput?.select();
                } else if (AppState.currentPage === 'telegram' && !hasOpenModal()) {
                    e.preventDefault();
                    if (typeof TelegramBrowser !== 'undefined') TelegramBrowser.toggleFilterBar?.(true);
                    const tgSearch = document.getElementById('tg-msg-search');
                    tgSearch?.focus();
                    tgSearch?.select?.();
                }
                return;
            }

            if (e.key === 'Escape') {
                if (typeof ContextMenuManager !== 'undefined' && ContextMenuManager.isOpen()) {
                    ContextMenuManager.hide();
                    return;
                }
                const openPopovers = document.querySelectorAll('.popover:not(.hidden)');
                if (openPopovers.length > 0) {
                    openPopovers.forEach(p => p.classList.add('hidden'));
                    return;
                }
                const docModal = document.getElementById('document-modal');
                if (docModal && !docModal.classList.contains('hidden') && typeof DocumentHandler !== 'undefined') {
                    DocumentHandler.closeDocument();
                    return;
                }
                const textModal = document.getElementById('text-modal');
                if (textModal && !textModal.classList.contains('hidden') && typeof TextHandler !== 'undefined') {
                    TextHandler.closePreview();
                    return;
                }
                if (hasOpenModal()) return;
                if (AppState.currentPage === 'telegram') {
                    const lightbox = document.getElementById('tg-photo-lightbox');
                    if (lightbox && !lightbox.classList.contains('hidden')) return;
                    const fileModal = document.getElementById('tg-file-action-modal');
                    if (fileModal && !fileModal.classList.contains('hidden') && typeof TelegramBrowser !== 'undefined') {
                        TelegramBrowser.closeFileActionModal();
                        return;
                    }
                    const sel = typeof window !== 'undefined' && typeof window.getSelection === 'function'
                        ? window.getSelection()
                        : null;
                    if (sel && !sel.isCollapsed) {
                        sel.removeAllRanges();
                        return;
                    }
                    if (typeof TelegramBrowser !== 'undefined' && TelegramBrowser._selectedMap?.size > 0) {
                        TelegramBrowser.clearSelection();
                        return;
                    }
                    const filterBar = document.getElementById('tg-filter-bar');
                    if (!isTyping && filterBar && !filterBar.classList.contains('hidden') && typeof TelegramBrowser !== 'undefined') {
                        TelegramBrowser.toggleFilterBar(false);
                        return;
                    }
                }
                if (isTyping && document.activeElement === searchInput && AppState.isSearching) {
                    ActionController.exitSearchMode();
                    navigateTo(AppState.currentFolderId);
                    searchInput.blur();
                    return;
                }
                if (!isTyping && AppState.currentPage === 'files') {
                    if (AppState.selectedItems.length > 0) {
                        FileListHandler.clearSelection(AppState);
                    } else if (AppState.isSearching) {
                        ActionController.exitSearchMode();
                        navigateTo(AppState.currentFolderId);
                    }
                }
                return;
            }

            if (!isTyping && e.key === '?' && !hasOpenModal()) {
                e.preventDefault();
                if (typeof HelpCenter !== 'undefined') HelpCenter.toggle();
                return;
            }

            if (isTyping || hasOpenModal() || AppState.currentPage !== 'files') return;
            if (typeof ContextMenuManager !== 'undefined' && ContextMenuManager.isOpen()) return;

            if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'a') {
                e.preventDefault();
                FileListHandler.selectAll(AppState);
                return;
            }
            if (e.altKey && e.key === 'ArrowLeft') {
                e.preventDefault();
                goBack();
                return;
            }
            if (e.altKey && e.key === 'ArrowRight') {
                e.preventDefault();
                goForward();
                return;
            }
            if (e.key === 'Backspace') {
                const currFolder = AppState.folderMap.get(AppState.currentFolderId);
                if (currFolder && currFolder.parent_id !== null) {
                    e.preventDefault();
                    navigateTo(currFolder.parent_id);
                }
                return;
            }
            if (e.key === 'F2') {
                if (AppState.selectedItems.length === 1) {
                    e.preventDefault();
                    ActionController.handleRename(AppState.selectedItems[0]);
                    return;
                }
                if (typeof ActionController !== 'undefined' && typeof ActionController.canBatchRename === 'function' && ActionController.canBatchRename(AppState.selectedItems, AppState)) {
                    e.preventDefault();
                    ActionController.handleBatchRename();
                    return;
                }
            }
            if (e.key === 'Delete' && AppState.selectedItems.length > 0) {
                e.preventDefault();
                ActionController.handleDelete();
                return;
            }
            if (e.key === 'Enter' && AppState.selectedItems.length === 1) {
                const sel = AppState.selectedItems[0];
                e.preventDefault();
                if (sel.type === 'folder') {
                    navigateTo(sel.id);
                } else {
                    const el = document.querySelector(`.file-item[data-id="${sel.id}"][data-type="file"]`);
                    el?.dispatchEvent(new MouseEvent('dblclick', { bubbles: true }));
                }
            }
        });
    },
};
