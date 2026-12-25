document.addEventListener('DOMContentLoaded', () => {
    function renderListAndSyncManager() {
        FileListHandler.sortAndRender(AppState);
        TransferView.updateMainFileListUI();
    }

    const shell = NavShell.create({
        navigateTo: (...args) => navigateTo(...args),
    });

    let _navSkeletonTimer = null;

    async function navigateTo(folderId, options = {}) {
        if (AppState.isSearching) ActionController.exitSearchMode();

        if (!AppState.folderMap.has(folderId)) {
            await UIModals.showAlert(window.t('dialog.err_title'), window.t('dialog.target_not_found'), 'btn-primary');
            const rootFolder = AppState.folderTreeData.find(f => f.parent_id === null);
            if (rootFolder) await navigateTo(rootFolder.id, options);
            return;
        }

        if (!options.fromHistory) {
            shell.pushNavHistory(folderId);
        }

        const requestId = Date.now().toString();
        AppState.currentViewRequestId = requestId;
        AppState.currentFolderId = folderId;
        AppState.currentThumbnails = {}; // Clear thumbnail cache
        AppState.currentThumbnailsFolderId = null;
        AppState.selectedItems.length = 0;
        AppState.lastSelectedAnchorKey = null;
        FileListView.updateToolbarState(AppState);

        UIManager.startProgress();
        clearTimeout(_navSkeletonTimer);
        if (FileListView.fileListBodyEl) {
            FileListView.fileListBodyEl.classList.add('is-loading');
        }
        _navSkeletonTimer = setTimeout(() => {
            if (AppState.currentViewRequestId === requestId && FileListView.fileListBodyEl) {
                let skeletonGrid = AppState.viewMode === 'grid';
                if (AppState.viewModeScope !== 'global' && AppState.folderViewModes) {
                    const saved = AppState.folderViewModes?.[AppState.accountScope || 'default']?.[String(folderId)];
                    if (saved === 'grid' || saved === 'list') {
                        skeletonGrid = saved === 'grid';
                    }
                }
                FileListView.renderLoadingSkeleton(skeletonGrid);
            }
        }, 120);

        const targetPathIds = [];
        let tempId = folderId;
        const visited = new Set([folderId]);

        const currentFolder = AppState.folderMap.get(tempId);
        if (currentFolder && currentFolder.parent_id !== null) {
            tempId = currentFolder.parent_id;
            while (tempId && !visited.has(tempId)) {
                visited.add(tempId);
                targetPathIds.unshift(tempId);
                const f = AppState.folderMap.get(tempId);
                tempId = f ? f.parent_id : null;
            }
        }

        const rootFolder = AppState.folderTreeData.find(f => f.parent_id === null && f.name === 'TDrive')
            || AppState.folderTreeData.find(f => f.parent_id === null && f.name !== 'Recycle Bin')
            || AppState.folderTreeData.find(f => f.parent_id === null);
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
            if (AppState.currentViewRequestId === requestId) {
                clearTimeout(_navSkeletonTimer);
                FileListView.fileListBodyEl?.classList.remove('is-loading');
            }
            if (AppState.currentViewRequestId !== requestId) return;
            if (!response || !response.success) {
                UIManager.stopProgress();
                UIModals.showAlert(window.t('dialog.load_failed'), response?.error_code ? window.t('errors.' + response.error_code) : window.t('file_list.empty_text'), 'btn-primary');
                return;
            }

            if (AppState.currentFolderId !== response.current_folder?.id) return;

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
            if (typeof SettingsHandler !== 'undefined' && typeof SettingsHandler.resolveViewModeForFolder === 'function') {
                const resolvedMode = SettingsHandler.resolveViewModeForFolder(folderId, response, AppState);
                AppState.viewMode = resolvedMode;
                SettingsHandler._applyViewToggleButton?.(resolvedMode);
            }
            FileListHandler.sortAndRender(AppState);
            UIManager.stopProgress();
        }).catch(err => {
            if (AppState.currentViewRequestId === requestId) {
                clearTimeout(_navSkeletonTimer);
                FileListView.fileListBodyEl?.classList.remove('is-loading');
                UIManager.stopProgress();
            }
            console.error('Failed to load folder contents:', err);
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
        if (typeof SettingsHandler !== 'undefined' && typeof SettingsHandler.pruneFolderViewModes === 'function') {
            SettingsHandler.pruneFolderViewModes(AppState.folderMap, AppState);
        }

        if (AppState.currentFolderId === null || !AppState.folderMap.has(AppState.currentFolderId)) {
            const rootFolder = AppState.folderTreeData.find(f => f.parent_id === null && f.name === 'TDrive')
                || AppState.folderTreeData.find(f => f.parent_id === null && f.name !== 'Recycle Bin')
                || AppState.folderTreeData.find(f => f.parent_id === null);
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
        shell.syncNavRailState();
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
        if (!window.__tdriveNetworkListenersBound) {
            window.__tdriveNetworkListenersBound = true;
            window.addEventListener('offline', () => {
                UIManager.handleConnectionStatus('lost');
                ApiService.reportNetworkStatus(false);
            });
            window.addEventListener('online', () => {
                // Keep cloud pages shielded until backend confirms Telegram reconnection succeeded.
                ApiService.reportNetworkStatus(true);
            });
            if (typeof navigator !== 'undefined' && navigator.onLine === false) {
                UIManager.handleConnectionStatus('lost');
                ApiService.reportNetworkStatus(false);
            }
        }
        if (window.tdrive_bridge.telegram_jump_requested && typeof window.tdrive_bridge.telegram_jump_requested.connect === 'function') {
            window.tdrive_bridge.telegram_jump_requested.connect((payloadJson) => {
                try {
                    const p = typeof payloadJson === 'string' ? JSON.parse(payloadJson) : payloadJson;
                    if (p && (p.chat_id !== undefined || p.link)) {
                        shell.switchPage('telegram');
                        if (typeof TelegramBrowser !== 'undefined') {
                            p.link ? TelegramBrowser.jumpFromLink(p.link) : TelegramBrowser.jumpToMessage(p.chat_id, p.msg_id || 0);
                        }
                    }
                } catch (err) {
                    console.error('Failed handling telegram_jump_requested:', err);
                }
            });
        }
        if (window.tdrive_bridge.tray_action_requested) {
            window.tdrive_bridge.tray_action_requested.connect((action) => {
                if (action === 'open_transfers') {
                    shell.switchPage('transfer');
                } else if (action === 'pause_all_transfers') {
                    if (typeof TransferManager !== 'undefined' && typeof TransferManager.pauseAll === 'function') {
                        TransferManager.pauseAll();
                    }
                } else if (action === 'resume_all_transfers') {
                    if (typeof TransferManager !== 'undefined' && typeof TransferManager.resumeAll === 'function') {
                        TransferManager.resumeAll();
                    }
                } else if (action === 'audio_toggle') {
                    if (typeof AudioPlayerHandler !== 'undefined') {
                        if (AudioPlayerHandler._currentTrack) {
                            AudioPlayerHandler.togglePlay();
                        } else {
                            AudioPlayerHandler.setMode('window');
                        }
                    }
                } else if (action === 'audio_prev') {
                    if (typeof AudioPlayerHandler !== 'undefined') AudioPlayerHandler.playPrev();
                } else if (action === 'audio_next') {
                    if (typeof AudioPlayerHandler !== 'undefined') AudioPlayerHandler.playNext(false);
                } else if (action === 'audio_open_studio') {
                    if (typeof AudioPlayerHandler !== 'undefined') AudioPlayerHandler.setMode('window');
                }
            });
        }
        if (window.tdrive_bridge.folder_content_refresh_required) {
            let pendingChangedFolders = new Set();
            let refreshBurstTimer = null;
            const flushFolderRefresh = () => {
                refreshBurstTimer = null;
                const changedIds = Array.from(pendingChangedFolders);
                pendingChangedFolders.clear();
                if (changedIds.length === 0) return;

                if (changedIds.includes(-1)) {
                    ApiService.getFolderTreeData().then(rawFolderTree => {
                        if (Array.isArray(rawFolderTree)) {
                            AppState.folderTreeData = rawFolderTree;
                            AppState.folderMap.clear();
                            AppState.folderTreeData.forEach(f => AppState.folderMap.set(f.id, f));
                            FileTreeHandler.render(AppState, navigateTo);
                        }
                    });
                }

                const isCurrentAffected = changedIds.some(fid => fid == AppState.currentFolderId);
                if (isCurrentAffected) {
                    const requestId = Date.now().toString();
                    AppState.currentViewRequestId = requestId;
                    AppState.currentThumbnailsFolderId = null;
                    ApiService.getFolderContents(AppState.currentFolderId).then(response => {
                        if (
                            response && response.success &&
                            AppState.currentViewRequestId === requestId &&
                            AppState.currentFolderId === response.current_folder?.id
                        ) {
                            AppState.currentFolderContents = response;
                            FileListHandler.sortAndRender(AppState);
                        }
                    });
                }

                if (typeof AudioPlayerHandler !== 'undefined' && typeof AudioPlayerHandler.handleCloudFilesChanged === 'function') {
                    AudioPlayerHandler.handleCloudFilesChanged();
                }
            };

            window.tdrive_bridge.folder_content_refresh_required.connect((changedFolderIds) => {
                if (Array.isArray(changedFolderIds)) {
                    changedFolderIds.forEach(fid => pendingChangedFolders.add(fid));
                }
                if (!refreshBurstTimer) {
                    refreshBurstTimer = setTimeout(flushFolderRefresh, 100);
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
                if (typeof OnboardingTour !== 'undefined') OnboardingTour.reset();
                if (typeof TransferManager !== 'undefined' && typeof TransferManager.reset === 'function') {
                    TransferManager.reset();
                }
                if (typeof ApiService !== 'undefined' && typeof ApiService.resetPendingOperations === 'function') {
                    ApiService.resetPendingOperations();
                }
            });
        }
        UIManager.setupPopovers();
        window.__tdrivePopoversReady = true;
        if (typeof HelpCenter !== 'undefined') {
            HelpCenter.init();
        }
        if (typeof OnboardingTour !== 'undefined') {
            OnboardingTour.init();
        }
        SettingsHandler.setupEventListeners({ skipInitialLoad: true });

        TransferManager.initialize(AppState, ApiService, UIManager, async () => {
            await refreshAll();
        });

        await SettingsHandler.loadAndApply();
        if (typeof SystemManager !== 'undefined') {
            SystemManager.init();
        }
        await refreshAll();
        let consumedShareLink = false;
        if (typeof ShareController !== 'undefined' && typeof ApiService.consumePendingShareLink === 'function') {
            const pendingLink = await ApiService.consumePendingShareLink();
            if (pendingLink) {
                consumedShareLink = true;
                ShareController.handleIncomingShareLink(pendingLink);
            }
        }
        loadUserDisplayInfo();

        ShellEvents.setupEventListeners({
            navigateTo,
            switchPage: shell.switchPage,
            goBack: shell.goBack,
            goForward: shell.goForward,
            syncMainContentMetrics: shell.syncMainContentMetrics,
        });
        shell.syncMainContentMetrics();

        setupGlobalDragAndDrop();
        if (typeof OnboardingTour !== 'undefined') {
            OnboardingTour.maybeAutoStart({ hasPendingShareLink: consumedShareLink });
        }
    }

    initialize();
});

// Auto-refresh dynamic views on language change
document.addEventListener('i18nChanged', () => {
    if (typeof ActionController !== 'undefined' && ActionController._appState) {
        if (typeof FileTreeHandler !== 'undefined' && typeof window.navigateTo === 'function') {
            FileTreeHandler.render(ActionController._appState, window.navigateTo);
            FileTreeView.updateSelection(ActionController._appState);
            FileListView.updateBreadcrumb(ActionController._appState, window.navigateTo);
            UIManager.updateSidebarWriteState(ActionController._appState);
        }
        if (typeof FileListHandler !== 'undefined' && ActionController._appState.currentFolderContents) {
            FileListHandler.sortAndRender(ActionController._appState);
        }
        if (typeof TrashHandler !== 'undefined' && typeof TrashView !== 'undefined' && Array.isArray(AppState.trashItems) && AppState.trashItems.length > 0) {
            AppState.trashItems.forEach(item => {
                item.displayPath = TrashView._getOriginalPath(item.original_parent_id);
            });
            TrashHandler.sortAndRender();
        }
        if (typeof ShareController !== 'undefined' && typeof ShareController.refreshOnLanguageChange === 'function') {
            ShareController.refreshOnLanguageChange();
        }
        if (typeof SystemManager !== 'undefined' && typeof SystemManager.refreshOnLanguageChange === 'function') {
            SystemManager.refreshOnLanguageChange();
        }
    }
});
