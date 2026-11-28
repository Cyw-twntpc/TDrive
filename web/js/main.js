document.addEventListener('DOMContentLoaded', () => {
    const fileListBodyEl = document.getElementById('file-list-body');
    const searchInput = document.querySelector('.search-bar input');
    const searchScopeToggle = document.getElementById('search-scope-toggle');
    const navRail = document.getElementById('nav-rail');
    const sidebarNewBtn = document.getElementById('sidebar-new-btn');
    const closeTransferPageBtn = document.getElementById('close-transfer-page-btn');

    function renderListAndSyncManager() {
        FileListHandler.sortAndRender(AppState);
        TransferView.updateMainFileListUI();
    }
    
    /**
     * Synchronize CSS layout variables with the visible main-content pane so fixed docks
     * (Audio Studio bar/window and floating toolbar) stay centered over the active workspace.
     */
    function syncMainContentMetrics() {
        const mainContent = document.querySelector('.main-content');
        if (!mainContent) return;
        const rect = mainContent.getBoundingClientRect();
        if (rect && rect.width > 0) {
            const rootStyle = document.documentElement.style;
            rootStyle.setProperty('--main-center-x', `${(rect.left + rect.width / 2).toFixed(1)}px`);
            rootStyle.setProperty('--main-avail-width', `${rect.width.toFixed(1)}px`);
        }
    }

    function updateNavState() {
        const contextSidebar = document.getElementById('context-sidebar');
        const isFilesPage = AppState.currentPage === 'files';
        if (navRail) {
            navRail.classList.toggle('expanded', !isFilesPage);
        }
        if (contextSidebar) {
            contextSidebar.classList.toggle('hidden', !isFilesPage);
        }
        if (typeof requestAnimationFrame === 'function') {
            requestAnimationFrame(syncMainContentMetrics);
        } else {
            syncMainContentMetrics();
        }
    }

    function switchPage(pageId) {
        if (AppState.currentPage === pageId) return;
        
        AppState.currentPage = pageId;
        
        document.querySelectorAll('.page-view').forEach(el => el.classList.add('hidden'));
        const targetPage = document.getElementById(`page-${pageId}`);
        if (targetPage) targetPage.classList.remove('hidden');

        document.querySelectorAll('.nav-item').forEach(item => {
            item.classList.toggle('active', item.dataset.page === pageId);
        });

        updateNavState();
        
        if (pageId === 'transfer') {
             TransferView.updateAllUI();
        } else if (pageId === 'trash') {
             TrashHandler.loadTrashItems();
        } else if (pageId === 'shared') {
             if (typeof ShareController !== 'undefined') ShareController.loadShares();
        }
        if (typeof AudioPlayerHandler !== 'undefined' && typeof AudioPlayerHandler.updateVisibilityForPage === 'function') {
            AudioPlayerHandler.updateVisibilityForPage(pageId);
        }
    }
    window.switchPage = switchPage;

    async function navigateTo(folderId) {
        if (AppState.isSearching) ActionController.exitSearchMode();

        if (!AppState.folderMap.has(folderId)) {
            await UIModals.showAlert(window.t('dialog.err_title'), window.t('dialog.target_not_found'), 'btn-primary');
            const rootFolder = AppState.folderTreeData.find(f => f.parent_id === null);
            if (rootFolder) await navigateTo(rootFolder.id);
            return;
        }

        const requestId = Date.now().toString();
        AppState.currentViewRequestId = requestId;
        AppState.currentFolderId = folderId;
        AppState.currentThumbnails = {}; // Clear thumbnail cache

        UIManager.startProgress();
        AppState.currentFolderContents = { folders: [], files: [] };
        renderListAndSyncManager(); 
        
        const targetPathIds = [];
        let tempId = folderId;
        
        const currentFolder = AppState.folderMap.get(tempId);
        if (currentFolder && currentFolder.parent_id !== null) {
            tempId = currentFolder.parent_id;
            while(tempId) {
                targetPathIds.unshift(tempId);
                const f = AppState.folderMap.get(tempId);
                tempId = f ? f.parent_id : null;
            }
        }
        
        const rootFolder = AppState.folderTreeData.find(f => f.parent_id === null);
        if (rootFolder) {
            if (targetPathIds.length === 0) {
                targetPathIds.unshift(rootFolder.id);
            } else if (targetPathIds[0] !== rootFolder.id) {
                targetPathIds.unshift(rootFolder.id);
            }
        }

        FileTreeHandler.compareAndSwitch(targetPathIds, AppState);
        FileTreeView.updateSelection(AppState);
        FileListView.updateBreadcrumb(AppState, navigateTo);
        UIManager.updateSidebarWriteState(AppState);

        ApiService.getFolderContents(folderId).then(response => {
            if (!response || !response.success) {
                UIManager.stopProgress();
                UIModals.showAlert(window.t('dialog.load_failed'), response?.error_code ? window.t('errors.' + response.error_code) : window.t('file_list.empty_text'), 'btn-primary');
                return;
            }

            if (AppState.currentFolderId !== response.current_folder.id) return;

            // Reconcile AppState.folderMap and breadcrumb against authoritative backend path if cached tree was stale
            const cf = response.current_folder;
            const pathNodes = Array.isArray(cf.path) ? cf.path : [];
            const cachedCurrent = AppState.folderMap.get(cf.id);
            let treeStale = !cachedCurrent || cachedCurrent.name !== cf.name || cachedCurrent.parent_id !== cf.parent_id;
            if (!treeStale) {
                for (let i = 0; i < pathNodes.length; i++) {
                    const node = pathNodes[i];
                    const expectedParentId = i === 0 ? null : pathNodes[i - 1].id;
                    const cachedNode = AppState.folderMap.get(node.id);
                    if (!cachedNode || cachedNode.name !== node.name || cachedNode.parent_id !== expectedParentId) {
                        treeStale = true;
                        break;
                    }
                }
            }
            if (treeStale && pathNodes.length > 0) {
                for (let i = 0; i < pathNodes.length; i++) {
                    const node = pathNodes[i];
                    const expectedParentId = i === 0 ? null : pathNodes[i - 1].id;
                    const existing = AppState.folderMap.get(node.id) || {};
                    AppState.folderMap.set(node.id, {
                        ...existing,
                        id: node.id,
                        name: node.name,
                        parent_id: expectedParentId,
                        folder_type: node.folder_type ?? existing.folder_type ?? 'normal',
                        icon_data: node.icon_data !== undefined ? node.icon_data : existing.icon_data,
                    });
                }
                FileListView.updateBreadcrumb(AppState, navigateTo);
                UIManager.updateSidebarWriteState(AppState);
            }

            AppState.currentFolderContents = response;
            FileListHandler.sortAndRender(AppState);
            UIManager.stopProgress();
        }).catch(err => {
            console.error('Failed to load folder contents:', err);
            UIManager.stopProgress();
        });
    }
    window.navigateTo = navigateTo;

    async function refreshAll() {
        UIManager.startProgress();
        
        const rawFolderTree = await ApiService.getFolderTreeData();
        
        UIManager.stopProgress(); 

        if (!Array.isArray(rawFolderTree)) {
            console.error("Failed to load folder tree. Backend returned:", rawFolderTree);
            return UIModals.showAlert(window.t('dialog.err_critical'), window.t('dialog.struct_load_failed'), 'btn-danger');
        }

        AppState.folderTreeData = rawFolderTree;
        AppState.folderMap.clear();
        AppState.folderTreeData.forEach(f => AppState.folderMap.set(f.id, f));

        if (AppState.currentFolderId === null || !AppState.folderMap.has(AppState.currentFolderId)) {
            const rootFolder = AppState.folderTreeData.find(f => f.parent_id === null);
            if (rootFolder) {
                AppState.currentFolderId = rootFolder.id;
            } else {
                return UIModals.showAlert(window.t('dialog.err_critical'), window.t('file_list.root_not_found'), 'btn-danger');
            }
        }
        
        FileTreeHandler.render(AppState, navigateTo);
        if (AppState.isSearching) {
            ActionController.handleSearch(AppState.searchTerm);
            return;
        }
        navigateTo(AppState.currentFolderId);
    }
    
    async function loadUserDisplayInfo() {
        UIManager.populateUserInfoPopover(AppState);
        // Serialize QWebChannel _callBridge requests to avoid _is_busy mutex collision
        try {
            const info = await ApiService.getUserInfo();
            if (info && info.success) AppState.userInfo = info;
        } catch (e) {
            console.error('Failed to load user info:', e);
        }
        try {
            const avatar = await ApiService.getUserAvatar();
            if (avatar && avatar.success) AppState.userAvatar = avatar.avatar_base64;
        } catch (e) {
            console.error('Failed to load user avatar:', e);
        }
        UIManager.updateUserAvatar(AppState);
        UIManager.populateUserInfoPopover(AppState);
    }

    function setupEventListeners() {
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
                if (typeof requestAnimationFrame === 'function') {
                    requestAnimationFrame(syncMainContentMetrics);
                } else {
                    syncMainContentMetrics();
                }
            });
        }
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

        const sidebarStatus = document.getElementById('sidebar-transfer-status');
        if (sidebarStatus) {
        }

        searchScopeToggle.addEventListener('click', () => {
            AppState.searchScope = (AppState.searchScope === 'all') ? 'current' : 'all';
            searchScopeToggle.textContent = (AppState.searchScope === 'all') ? window.t('main.search_scope_all') : window.t('main.search_scope_current');
            if (AppState.isSearching) ActionController.handleSearch(AppState.searchTerm);
        });

        document.getElementById('view-toggle-btn')?.addEventListener('click', (e) => {
            const btn = e.currentTarget;
            const icon = btn.querySelector('i');
            
            if (AppState.viewMode === 'list') {
                AppState.viewMode = 'grid';
                icon.className = 'fas fa-list';
                btn.setAttribute('data-i18n-tooltip', 'main.view_list');
                btn.setAttribute('data-tooltip', window.t('main.view_list'));
                btn.removeAttribute('title');
            } else {
                AppState.viewMode = 'list';
                icon.className = 'fas fa-th-large';
                btn.setAttribute('data-i18n-tooltip', 'main.view_grid');
                btn.setAttribute('data-tooltip', window.t('main.view_grid'));
                btn.removeAttribute('title');
            }
            FileListHandler.sortAndRender(AppState);
        });

        let searchTimeout;
        searchInput.addEventListener('input', (e) => {
            clearTimeout(searchTimeout);
            searchTimeout = setTimeout(() => ActionController.handleSearch(e.target.value), 300);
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
    }

    async function initialize() {
        const tooltip = document.createElement('div');
        tooltip.id = 'tree-tooltip';
        tooltip.style.display = 'none';
        document.body.appendChild(tooltip);

        await new Promise(resolve => {
            const interval = setInterval(() => {
                if (window.tdrive_bridge) {
                    clearInterval(interval);
                    resolve();
                }
            }, 50);
        });

        if (window.tdrive_bridge.connection_status_changed) {
            window.tdrive_bridge.connection_status_changed.connect((status) => UIManager.handleConnectionStatus(status));
        }
        // Removed folderContentsReady and searchResultsReady listeners
        if (window.tdrive_bridge.folder_content_refresh_required) {
            window.tdrive_bridge.folder_content_refresh_required.connect((changedFolderIds) => {
                // 1. Refresh Tree if -1 is present (Structural change)
                if (changedFolderIds.includes(-1)) {
                    ApiService.getFolderTreeData().then(rawFolderTree => {
                        if (Array.isArray(rawFolderTree)) {
                            AppState.folderTreeData = rawFolderTree;
                            AppState.folderMap.clear();
                            AppState.folderTreeData.forEach(f => AppState.folderMap.set(f.id, f));
                            FileTreeHandler.render(AppState, navigateTo);
                        }
                    });
                }

                // 2. Refresh File List if current folder is affected
                // Use loose equality to match IDs regardless of being Number or String
                const isCurrentAffected = changedFolderIds.some(fid => fid == AppState.currentFolderId);
                
                if (isCurrentAffected) {
                    const requestId = Date.now().toString();
                    AppState.currentViewRequestId = requestId;
                    ApiService.getFolderContents(AppState.currentFolderId).then(response => {
                        if (response && response.success && AppState.currentFolderId === response.current_folder.id) {
                            AppState.currentFolderContents = response;
                            FileListHandler.sortAndRender(AppState);
                        }
                    });
                }

                if (typeof AudioPlayerHandler !== 'undefined' && typeof AudioPlayerHandler.handleCloudFilesChanged === 'function') {
                    AudioPlayerHandler.handleCloudFilesChanged();
                }
            });
        }
        ActionController.init({
            appState: AppState, apiService: ApiService, uiModals: UIModals,
            transferManager: TransferManager, refreshAllCallback: refreshAll,
            navigateToCallback: navigateTo, uiManager: UIManager
        });
        if (typeof ShareController !== 'undefined') {
            ShareController.init({
                appState: AppState, apiService: ApiService, uiModals: UIModals,
                uiManager: UIManager, refreshAllCallback: refreshAll,
                navigateToCallback: navigateTo
            });
        }
        FileListHandler.init(renderListAndSyncManager, () => {});
        TrashHandler.init({ refreshFilesCallback: refreshAll });
        if (typeof AudioPlayerHandler !== 'undefined') {
            AudioPlayerHandler.init();
        }
        if (window.tdrive_bridge.logout_completed && typeof window.tdrive_bridge.logout_completed.connect === 'function') {
            window.tdrive_bridge.logout_completed.connect(() => {
                if (typeof AudioPlayerHandler !== 'undefined') AudioPlayerHandler.reset();
                if (typeof ShareController !== 'undefined') ShareController.reset();
            });
        }
        UIManager.setupPopovers();
        SettingsHandler.setupEventListeners();
        
        TransferManager.initialize(AppState, ApiService, UIManager, async () => {
             await refreshAll();
        });

        await refreshAll();
        SettingsHandler.loadAndApply();
        if (typeof ShareController !== 'undefined' && typeof ApiService.consumePendingShareLink === 'function') {
            const pendingLink = await ApiService.consumePendingShareLink();
            if (pendingLink) {
                ShareController.handleIncomingShareLink(pendingLink);
            }
        }
        loadUserDisplayInfo();
        
        setupEventListeners();
        syncMainContentMetrics();
        
        setupGlobalDragAndDrop();
    }

    initialize();
});

function setupGlobalDragAndDrop() {
    const dropZone = document.body;

    dropZone.addEventListener('dragover', (e) => {
        e.preventDefault();
        e.stopPropagation();
    });

    dropZone.addEventListener('dragleave', (e) => {
        e.preventDefault();
        e.stopPropagation();
    });

    dropZone.addEventListener('drop', (e) => {
        if (typeof AppState !== 'undefined' && AppState.isDragging) return;
        e.preventDefault();
        e.stopPropagation();

        if (e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files.length > 0) {
            const localPaths = Array.from(e.dataTransfer.files)
                .map(file => file.path)
                .filter(path => typeof path === 'string' && path.length > 0);
            if (localPaths.length > 0) {
                ActionController.handleExternalPathsDrop(localPaths);
            }
        }
    });

    const bindExternalDropSignal = () => {
        if (window._tdriveExternalDropBound) return;
        const bridge = window.tdrive_bridge;
        if (bridge && bridge.external_paths_dropped && typeof bridge.external_paths_dropped.connect === 'function') {
            window._tdriveExternalDropBound = true;
            bridge.external_paths_dropped.connect((pathsJson) => {
                try {
                    const parsed = typeof pathsJson === 'string' ? JSON.parse(pathsJson) : pathsJson;
                    ActionController.handleExternalPathsDrop(parsed);
                } catch (err) {
                    console.error('Failed to handle external dropped paths:', err);
                }
            });
        }
    };
    bindExternalDropSignal();
    document.addEventListener('TDriveBridgeReady', bindExternalDropSignal);
}
// Auto-refresh dynamic views on language change
document.addEventListener('i18nChanged', () => {
    if (typeof ActionController !== 'undefined' && ActionController._appState) {
        if (typeof FileTreeHandler !== 'undefined' && typeof window.navigateTo === 'function') {
            FileTreeHandler.render(ActionController._appState, window.navigateTo);
            FileTreeView.updateSelection(ActionController._appState);
            FileListView.updateBreadcrumb(ActionController._appState, window.navigateTo);
            UIManager.updateSidebarWriteState(ActionController._appState);
        }
        // Re-render file list using cached data
        if (typeof FileListHandler !== 'undefined' && ActionController._appState.currentFolderContents) {
            FileListHandler.sortAndRender(ActionController._appState);
        }
        // Re-render trash list using cached data
        if (typeof TrashHandler !== 'undefined' && typeof TrashView !== 'undefined' && Array.isArray(AppState.trashItems) && AppState.trashItems.length > 0) {
            AppState.trashItems.forEach(item => {
                item.displayPath = TrashView._getOriginalPath(item.original_parent_id);
            });
            TrashHandler.sortAndRender();
        }
        if (typeof ShareController !== 'undefined' && typeof ShareController.refreshOnLanguageChange === 'function') {
            ShareController.refreshOnLanguageChange();
        }
    }
});
