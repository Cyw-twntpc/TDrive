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

    let _pageSwitchSeq = 0;
    let _pendingNativeReadyPromise = null;
    let _pendingNativeRevealSeq = 0;
    let _browserUtilityOverlayActive = false;
    let _browserOverlayObserver = null;
    let _browserOverlayCloseTimer = null;
    let _browserOverlayBaselineModals = new Set();
    const PAGE_LOAD_BUDGET_MS = 140;

    function _afterDoubleRaf(cb) {
        if (typeof requestAnimationFrame !== 'function' || document.hidden) {
            setTimeout(cb, 32);
            return;
        }
        let called = false;
        const done = () => {
            if (called) return;
            called = true;
            clearTimeout(guard);
            cb();
        };
        const guard = setTimeout(done, 64);
        requestAnimationFrame(() => requestAnimationFrame(done));
    }

    function updateNavState(fromPageSwitch = false) {
        const contextSidebar = document.getElementById('context-sidebar');
        const isFilesPage = AppState.currentPage === 'files';
        if (navRail) {
            navRail.classList.toggle('expanded', !isFilesPage);
        }
        if (contextSidebar) {
            const willHide = !isFilesPage;
            const changed = contextSidebar.classList.contains('hidden') !== willHide;
            if (fromPageSwitch && changed) {
                contextSidebar.classList.add('no-transition');
                contextSidebar.classList.toggle('hidden', willHide);
                void contextSidebar.offsetWidth;
                contextSidebar.classList.remove('no-transition');
            } else {
                contextSidebar.classList.toggle('hidden', willHide);
            }
        }
        if (typeof requestAnimationFrame === 'function') {
            requestAnimationFrame(syncMainContentMetrics);
        } else {
            syncMainContentMetrics();
        }
    }

    function syncNavRailState() {
        if (typeof ApiService === 'undefined' || typeof ApiService.syncNavRailState !== 'function') return;
        const badgeEl = document.getElementById('rail-transfer-badge');
        const badgeCount = badgeEl && !badgeEl.classList.contains('hidden') ? (parseInt(badgeEl.textContent, 10) || 0) : 0;
        const updateDot = document.getElementById('settings-update-badge');
        const hasUpdateDot = Boolean(updateDot && !updateDot.classList.contains('hidden'));
        const theme = document.documentElement.getAttribute('data-theme') === 'dark' ? 'dark' : 'light';
        const rawAvatar = typeof AppState !== 'undefined' && AppState.userAvatar
            ? String(AppState.userAvatar).trim()
            : '';
        const avatarDataUrl = rawAvatar
            ? (rawAvatar.startsWith('data:image/') ? rawAvatar : `data:image/jpeg;base64,${rawAvatar}`)
            : '';
        ApiService.syncNavRailState({
            activePage: typeof AppState !== 'undefined' ? AppState.currentPage : 'files',
            transferBadgeCount: badgeCount,
            hasUpdateDot,
            theme,
            avatarDataUrl,
        });
    }
    window.syncNavRailState = syncNavRailState;

    function _closeAllPopovers() {
        document.querySelectorAll('.popover').forEach((p) => p.classList.add('hidden'));
    }

    function _disconnectBrowserOverlayObserver() {
        if (_browserOverlayCloseTimer) {
            clearTimeout(_browserOverlayCloseTimer);
            _browserOverlayCloseTimer = null;
        }
        if (_browserOverlayObserver) {
            _browserOverlayObserver.disconnect();
            _browserOverlayObserver = null;
        }
    }

    window.applyThemeFromNative = function (theme) {
        const normalized = theme === 'dark' ? 'dark' : 'light';
        if (typeof SettingsHandler !== 'undefined' && typeof SettingsHandler.applyTheme === 'function') {
            SettingsHandler.applyTheme(normalized);
        }
        const themeSelect = document.getElementById('theme-select');
        if (themeSelect) {
            themeSelect.value = normalized;
            if (typeof SettingsHandler !== 'undefined' && typeof SettingsHandler._syncSelectVisuals === 'function') {
                SettingsHandler._syncSelectVisuals();
            }
        }
    };

    window.updateBrowserOverlaySnapshot = function (snapshotDataUrl) {
        if (!_browserUtilityOverlayActive && !document.body?.classList.contains('native-browser-overlay')) {
            return;
        }
        const snapWrap = document.getElementById('browser-overlay-snapshot');
        const snapImg = document.getElementById('browser-overlay-snapshot-img');
        const cleanUrl = typeof snapshotDataUrl === 'string' ? snapshotDataUrl.trim() : '';
        if (snapWrap) snapWrap.classList.remove('hidden');
        if (snapImg) {
            if (cleanUrl.startsWith('data:image/')) {
                snapImg.src = cleanUrl;
                snapImg.classList.remove('hidden');
            } else {
                snapImg.removeAttribute('src');
                snapImg.classList.add('hidden');
            }
        }
    };

    window.cleanupBrowserUtilityOverlay = function () {
        _browserUtilityOverlayActive = false;
        _browserOverlayBaselineModals.clear();
        _disconnectBrowserOverlayObserver();

        document.body?.classList.remove('native-browser-overlay');
        const snapWrap = document.getElementById('browser-overlay-snapshot');
        const snapImg = document.getElementById('browser-overlay-snapshot-img');
        if (snapWrap) snapWrap.classList.add('hidden');
        if (snapImg) {
            snapImg.removeAttribute('src');
            snapImg.classList.add('hidden');
        }

        const restorePage = typeof AppState !== 'undefined' && AppState.currentPage ? AppState.currentPage : 'files';
        document.querySelectorAll('#nav-rail .nav-item').forEach((item) => {
            item.classList.toggle('active', item.dataset.page === restorePage);
        });
    };

    function exitBrowserUtilityOverlay(options = {}) {
        if (!_browserUtilityOverlayActive) return;
        if (options && options.returnToBrowser) {
            // Keep snapshot backdrop visible over web_view until MainWindow switches back to WebBrowserWorkspace
            _browserUtilityOverlayActive = false;
            _browserOverlayBaselineModals.clear();
            _disconnectBrowserOverlayObserver();
            _closeAllPopovers();
            syncNavRailState();
            if (typeof ApiService?.openWebBrowserWorkspace === 'function') {
                ApiService.openWebBrowserWorkspace('');
            }
            return;
        }
        window.cleanupBrowserUtilityOverlay();
    }
    window.exitBrowserUtilityOverlay = exitBrowserUtilityOverlay;

    function _scheduleBrowserOverlayCloseCheck() {
        if (!_browserUtilityOverlayActive) return;
        if (_browserOverlayCloseTimer) clearTimeout(_browserOverlayCloseTimer);
        _browserOverlayCloseTimer = setTimeout(() => {
            _browserOverlayCloseTimer = null;
            if (!_browserUtilityOverlayActive) return;

            const onboardingEl = document.getElementById('onboarding-overlay');
            if (onboardingEl && !onboardingEl.classList.contains('hidden') && !_browserOverlayBaselineModals.has(onboardingEl)) {
                exitBrowserUtilityOverlay({ returnToBrowser: false });
                if (typeof AppState !== 'undefined' && AppState.currentPage !== 'files') {
                    switchPage('files', { skipCssFade: true });
                } else {
                    document.querySelectorAll('#nav-rail .nav-item').forEach((item) => {
                        item.classList.toggle('active', item.dataset.page === 'files');
                    });
                    updateNavState();
                }
                return;
            }

            const hasOpenPopover = Boolean(
                document.querySelector('#help-popover:not(.hidden), #settings-popover:not(.hidden), #user-popover:not(.hidden)')
            );
            const hasNewModal = Array.from(document.querySelectorAll('.modal-overlay:not(.hidden)')).some(
                (el) => !_browserOverlayBaselineModals.has(el)
            );
            if (!hasOpenPopover && !hasNewModal) {
                exitBrowserUtilityOverlay({ returnToBrowser: true });
            }
        }, 0);
    }

    function switchPage(pageId, options = {}) {
        if (pageId === 'browser') {
            if (_browserUtilityOverlayActive) {
                _closeAllPopovers();
                exitBrowserUtilityOverlay({ returnToBrowser: true });
                return;
            }
            syncNavRailState();
            if (typeof ApiService?.openWebBrowserWorkspace === 'function') {
                ApiService.openWebBrowserWorkspace('');
            }
            return;
        }
        const fromNative = Boolean(options && options.fromNative);
        const skipCssFade = Boolean(options && options.skipCssFade);
        const holdReveal = Boolean(options && options.holdReveal);
        const wasBrowserOverlay = _browserUtilityOverlayActive;
        if (wasBrowserOverlay) {
            _closeAllPopovers();
            exitBrowserUtilityOverlay({ returnToBrowser: false });
        }
        if (AppState.currentPage === pageId && !fromNative && !wasBrowserOverlay) return;
        const switchSeq = ++_pageSwitchSeq;
        const prevPage = AppState.currentPage;
        AppState.currentPage = pageId;

        if (prevPage === 'trash' && pageId !== 'trash' && typeof TrashView !== 'undefined' && TrashView._thumbnails instanceof Map) {
            TrashView._thumbnails.clear();
        }

        // Reset active selection and floating toolbars across page switches so stale items cannot leak into other views
        AppState.selectedItems = [];
        AppState.lastSelectedAnchorKey = null;
        document.querySelectorAll('.selected').forEach((el) => el.classList.remove('selected'));
        document.getElementById('file-floating-toolbar')?.classList.remove('visible');
        document.getElementById('trash-floating-toolbar')?.classList.remove('visible');

        const contextSidebar = document.getElementById('context-sidebar');
        document.querySelectorAll('.page-view').forEach((el) => {
            el.classList.remove('is-entering');
            el.classList.add('hidden');
        });
        contextSidebar?.classList.remove('is-entering');

        const targetPage = document.getElementById(`page-${pageId}`);
        if (targetPage) {
            targetPage.classList.remove('hidden');
            if (!skipCssFade) {
                targetPage.classList.add('is-entering');
            }
        }

        document.querySelectorAll('.nav-item').forEach(item => {
            item.classList.toggle('active', item.dataset.page === pageId);
        });

        updateNavState(true);

        if (
            !skipCssFade
            && pageId === 'files'
            && contextSidebar
            && !contextSidebar.classList.contains('hidden')
            && !contextSidebar.classList.contains('collapsed')
        ) {
            contextSidebar.classList.add('is-entering');
        }

        let loadPromise = Promise.resolve();
        if (pageId === 'transfer') {
            TransferView.updateAllUI();
        } else if (pageId === 'trash') {
            loadPromise = Promise.resolve(TrashHandler.loadTrashItems());
        } else if (pageId === 'shared') {
            if (typeof ShareController !== 'undefined') {
                loadPromise = Promise.resolve(ShareController.loadShares());
            }
        } else if (pageId === 'telegram') {
            if (typeof TelegramBrowser !== 'undefined') {
                loadPromise = Promise.resolve(TelegramBrowser.onActivate());
            }
        }
        if (typeof AudioPlayerHandler !== 'undefined' && typeof AudioPlayerHandler.updateVisibilityForPage === 'function') {
            AudioPlayerHandler.updateVisibilityForPage(pageId);
        }
        syncNavRailState();

        const readyPromise = Promise.race([
            Promise.resolve(loadPromise).catch(() => {}),
            new Promise((resolve) => setTimeout(resolve, PAGE_LOAD_BUDGET_MS)),
        ]);

        if (holdReveal) {
            if (!skipCssFade && targetPage) {
                void targetPage.offsetWidth;
            }
            _pendingNativeReadyPromise = readyPromise;
            _pendingNativeRevealSeq = switchSeq;
            return;
        }

        if (!skipCssFade && targetPage) {
            // Force style resolution of `.is-entering` before settling so rapid clicks coalesce smoothly
            void targetPage.offsetWidth;
            readyPromise.then(() => {
                if (switchSeq !== _pageSwitchSeq) return;
                _afterDoubleRaf(() => {
                    if (switchSeq !== _pageSwitchSeq) return;
                    targetPage.classList.remove('is-entering');
                    contextSidebar?.classList.remove('is-entering');
                });
            });
        }
    }
    window.switchPage = switchPage;

    const _UTIL_BTN_MAP = {
        help: 'help-btn',
        settings: 'settings-btn',
        user: 'user-btn',
        theme: 'theme-quick-toggle-btn',
    };

    window.openBrowserUtilityOverlay = function (action, snapshotDataUrl = '', _token = 0) {
        _closeAllPopovers();
        _disconnectBrowserOverlayObserver();

        _browserUtilityOverlayActive = true;
        _browserOverlayBaselineModals = new Set(
            Array.from(document.querySelectorAll('.modal-overlay:not(.hidden), #onboarding-overlay:not(.hidden)'))
        );
        document.body?.classList.add('native-browser-overlay');

        const snapWrap = document.getElementById('browser-overlay-snapshot');
        const snapImg = document.getElementById('browser-overlay-snapshot-img');
        let imgDecodePromise = Promise.resolve();
        if (snapWrap) snapWrap.classList.remove('hidden');
        if (snapImg) {
            const cleanUrl = typeof snapshotDataUrl === 'string' ? snapshotDataUrl.trim() : '';
            if (cleanUrl.startsWith('data:image/')) {
                snapImg.src = cleanUrl;
                snapImg.classList.remove('hidden');
                if (typeof snapImg.decode === 'function') {
                    imgDecodePromise = snapImg.decode().catch(() => {});
                }
            } else {
                snapImg.removeAttribute('src');
                snapImg.classList.add('hidden');
            }
        }

        document.querySelectorAll('#nav-rail .nav-item').forEach((item) => {
            item.classList.toggle('active', item.dataset.page === 'browser');
        });

        const btnId = _UTIL_BTN_MAP[action];
        if (btnId) document.getElementById(btnId)?.click();

        if (typeof MutationObserver === 'function') {
            _browserOverlayObserver = new MutationObserver(() => {
                _scheduleBrowserOverlayCloseCheck();
            });
            const watchedNodes = [
                document.getElementById('help-popover'),
                document.getElementById('settings-popover'),
                document.getElementById('user-popover'),
                document.getElementById('onboarding-overlay'),
                ...Array.from(document.querySelectorAll('.modal-overlay')),
            ];
            watchedNodes.forEach((node) => {
                if (node) {
                    _browserOverlayObserver.observe(node, { attributes: true, attributeFilter: ['class'] });
                }
            });
        }

        if (document.body) {
            void document.body.offsetHeight;
        }
        _pendingNativeRevealSeq = 0;
        _pendingNativeReadyPromise = Promise.race([
            imgDecodePromise,
            new Promise((resolve) => setTimeout(resolve, 200)),
        ]);
        return true;
    };

    window.prepareNativePageReturn = function (action, _token) {
        if (_browserUtilityOverlayActive) {
            _closeAllPopovers();
            exitBrowserUtilityOverlay({ returnToBrowser: false });
        }
        if (['files', 'transfer', 'shared', 'trash', 'telegram'].includes(action)) {
            switchPage(action, { fromNative: true, skipCssFade: false, holdReveal: true });
            return true;
        }
        const btnId = _UTIL_BTN_MAP[action];
        if (btnId) document.getElementById(btnId)?.click();
        _pendingNativeRevealSeq = 0;
        _pendingNativeReadyPromise = Promise.resolve();
        return true;
    };

    window.commitNativePageReturn = function (token) {
        const ready = _pendingNativeReadyPromise || Promise.resolve();
        const revealSeq = _pendingNativeRevealSeq;
        _pendingNativeReadyPromise = null;
        _pendingNativeRevealSeq = 0;
        ready.then(() => {
            _afterDoubleRaf(() => {
                if (typeof ApiService !== 'undefined' && typeof ApiService.notifyPageTransitionReady === 'function') {
                    ApiService.notifyPageTransitionReady(token);
                }
                if (revealSeq && revealSeq === _pageSwitchSeq) {
                    const revealPage = () => {
                        if (revealSeq !== _pageSwitchSeq) return;
                        document.querySelectorAll('.page-view.is-entering').forEach((el) => el.classList.remove('is-entering'));
                        document.getElementById('context-sidebar')?.classList.remove('is-entering');
                    };
                    if (typeof requestAnimationFrame === 'function' && !document.hidden) {
                        requestAnimationFrame(revealPage);
                    } else {
                        revealPage();
                    }
                }
            });
        });
    };

    window.openNavActionFromNative = function (action) {
        if (['files', 'transfer', 'shared', 'trash', 'telegram'].includes(action)) {
            switchPage(action, { fromNative: true, skipCssFade: true });
            return;
        }
        const btnId = _UTIL_BTN_MAP[action];
        if (btnId) document.getElementById(btnId)?.click();
    };

    function updateHistoryButtons() {
        const backBtn = document.getElementById('nav-back-btn');
        const forwardBtn = document.getElementById('nav-forward-btn');
        const history = Array.isArray(AppState.navHistory) ? AppState.navHistory : [];
        const idx = typeof AppState.navHistoryIndex === 'number' ? AppState.navHistoryIndex : -1;
        if (backBtn) backBtn.disabled = idx <= 0;
        if (forwardBtn) forwardBtn.disabled = idx < 0 || idx >= history.length - 1;
    }

    function pushNavHistory(folderId) {
        if (!Array.isArray(AppState.navHistory)) AppState.navHistory = [];
        const current = AppState.navHistory[AppState.navHistoryIndex];
        if (current === folderId) {
            updateHistoryButtons();
            return;
        }
        AppState.navHistory = AppState.navHistory.slice(0, AppState.navHistoryIndex + 1);
        AppState.navHistory.push(folderId);
        if (AppState.navHistory.length > 50) {
            AppState.navHistory.shift();
        }
        AppState.navHistoryIndex = AppState.navHistory.length - 1;
        updateHistoryButtons();
    }

    function goBack() {
        if (AppState.currentPage !== 'files') return;
        if (!Array.isArray(AppState.navHistory) || AppState.navHistoryIndex <= 0) return;
        AppState.navHistoryIndex -= 1;
        updateHistoryButtons();
        navigateTo(AppState.navHistory[AppState.navHistoryIndex], { fromHistory: true });
    }

    function goForward() {
        if (AppState.currentPage !== 'files') return;
        if (!Array.isArray(AppState.navHistory) || AppState.navHistoryIndex >= AppState.navHistory.length - 1) return;
        AppState.navHistoryIndex += 1;
        updateHistoryButtons();
        navigateTo(AppState.navHistory[AppState.navHistoryIndex], { fromHistory: true });
    }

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
            pushNavHistory(folderId);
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
                FileListView.renderLoadingSkeleton(AppState.viewMode === 'grid');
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
    window.goBackFolder = goBack;
    window.goForwardFolder = goForward;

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
        syncNavRailState();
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
            SettingsHandler?.savePreference?.('viewMode', AppState.viewMode);
            SettingsHandler?._syncWorkspaceSelects?.();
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

        setupKeyboardShortcuts();
    }

    function _hasOpenModal() {
        return Boolean(
            document.querySelector('.modal-overlay:not(.hidden), .gallery-overlay:not(.hidden), #help-popover:not(.hidden), #settings-popover:not(.hidden)')
            || document.getElementById('audio-studio')?.dataset.mode === 'window'
        );
    }

    function setupKeyboardShortcuts() {
        document.addEventListener('keydown', (e) => {
            const activeTag = document.activeElement?.tagName;
            const isTyping = activeTag === 'INPUT' || activeTag === 'TEXTAREA' || document.activeElement?.isContentEditable;

            if (e.key === 'F1') {
                e.preventDefault();
                if (typeof HelpCenter !== 'undefined') HelpCenter.toggle();
                return;
            }

            if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'f') {
                if (AppState.currentPage === 'files' && !_hasOpenModal()) {
                    e.preventDefault();
                    searchInput?.focus();
                    searchInput?.select();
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
                if (_hasOpenModal()) return;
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

            if (!isTyping && e.key === '?' && !_hasOpenModal()) {
                e.preventDefault();
                if (typeof HelpCenter !== 'undefined') HelpCenter.toggle();
                return;
            }

            if (isTyping || _hasOpenModal() || AppState.currentPage !== 'files') return;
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
            if (e.key === 'F2' && AppState.selectedItems.length === 1) {
                e.preventDefault();
                ActionController.handleRename(AppState.selectedItems[0]);
                return;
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
        if (window.tdrive_bridge.telegram_jump_requested && typeof window.tdrive_bridge.telegram_jump_requested.connect === 'function') {
            window.tdrive_bridge.telegram_jump_requested.connect((payloadJson) => {
                try {
                    const p = typeof payloadJson === 'string' ? JSON.parse(payloadJson) : payloadJson;
                    if (p && (p.chat_id !== undefined || p.link)) {
                        switchPage('telegram');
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
                    switchPage('transfer');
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
        // Removed folderContentsReady and searchResultsReady listeners
        if (window.tdrive_bridge.folder_content_refresh_required) {
            let pendingChangedFolders = new Set();
            let refreshBurstTimer = null;
            const flushFolderRefresh = () => {
                refreshBurstTimer = null;
                const changedIds = Array.from(pendingChangedFolders);
                pendingChangedFolders.clear();
                if (changedIds.length === 0) return;

                // 1. Refresh Tree if -1 is present (Structural change)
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

                // 2. Refresh File List if current folder is affected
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
        
        setupEventListeners();
        syncMainContentMetrics();
        
        setupGlobalDragAndDrop();
        if (typeof OnboardingTour !== 'undefined') {
            OnboardingTour.maybeAutoStart({ hasPendingShareLink: consumedShareLink });
        }
    }

    initialize();
});

let _lastExternalDropOverlayKey = null;
function updateExternalDropOverlay(active) {
    const overlay = document.getElementById('external-drop-overlay');
    if (!overlay) return;
    const isBlockedByInternalDrag = !active || (typeof AppState !== 'undefined' && AppState.isDragging);
    if (isBlockedByInternalDrag) {
        if (_lastExternalDropOverlayKey === 'hidden') return;
        _lastExternalDropOverlayKey = 'hidden';
        overlay.classList.add('hidden');
        overlay.classList.remove('is-blocked');
        return;
    }

    const inSharedZone = typeof AppState !== 'undefined'
        && UIManager.isInsideSharedZone(AppState.currentFolderId, AppState.folderMap);
    const currFolderId = typeof AppState !== 'undefined' ? AppState.currentFolderId : null;
    const stateKey = `visible:${Boolean(inSharedZone)}:${currFolderId}`;
    if (_lastExternalDropOverlayKey === stateKey) return;
    _lastExternalDropOverlayKey = stateKey;

    const titleEl = document.getElementById('external-drop-title');
    const subEl = document.getElementById('external-drop-sub');
    const iconEl = document.getElementById('external-drop-icon-i');

    overlay.classList.toggle('is-blocked', Boolean(inSharedZone));
    if (inSharedZone) {
        if (iconEl) iconEl.className = 'fas fa-ban';
        if (titleEl) titleEl.textContent = window.t('ux.drop_blocked_title');
        if (subEl) subEl.textContent = window.t('ux.drop_blocked_sub');
    } else {
        const currFolder = typeof AppState !== 'undefined' ? AppState.folderMap.get(AppState.currentFolderId) : null;
        const folderName = currFolder ? UIManager.getFolderDisplayName(currFolder) : 'TDrive';
        if (iconEl) iconEl.className = 'fas fa-cloud-upload-alt';
        if (titleEl) titleEl.textContent = window.t('ux.drop_upload_title').replace('{folder}', folderName);
        if (subEl) subEl.textContent = window.t('ux.drop_upload_sub');
    }
    overlay.classList.remove('hidden');
}
window.updateExternalDropOverlay = updateExternalDropOverlay;

function setupGlobalDragAndDrop() {
    const dropZone = document.body;
    let domDragDepth = 0;

    const hasExternalFiles = (e) => {
        if (typeof AppState !== 'undefined' && AppState.isDragging) return false;
        const types = e?.dataTransfer?.types;
        return Boolean(types && Array.from(types).includes('Files'));
    };

    dropZone.addEventListener('dragenter', (e) => {
        if (!hasExternalFiles(e)) return;
        e.preventDefault();
        domDragDepth += 1;
        updateExternalDropOverlay(true);
    });

    dropZone.addEventListener('dragover', (e) => {
        if (hasExternalFiles(e)) {
            updateExternalDropOverlay(true);
        }
        e.preventDefault();
        e.stopPropagation();
    });

    dropZone.addEventListener('dragleave', (e) => {
        if (hasExternalFiles(e)) {
            domDragDepth = Math.max(0, domDragDepth - 1);
            if (domDragDepth === 0) updateExternalDropOverlay(false);
        }
        e.preventDefault();
        e.stopPropagation();
    });

    dropZone.addEventListener('drop', (e) => {
        domDragDepth = 0;
        updateExternalDropOverlay(false);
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
                domDragDepth = 0;
                updateExternalDropOverlay(false);
                try {
                    const parsed = typeof pathsJson === 'string' ? JSON.parse(pathsJson) : pathsJson;
                    ActionController.handleExternalPathsDrop(parsed);
                } catch (err) {
                    console.error('Failed to handle external dropped paths:', err);
                }
            });
            if (bridge.external_drag_state_changed && typeof bridge.external_drag_state_changed.connect === 'function') {
                bridge.external_drag_state_changed.connect((active) => {
                    updateExternalDropOverlay(Boolean(active));
                });
            }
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
        if (typeof SystemManager !== 'undefined' && typeof SystemManager.refreshOnLanguageChange === 'function') {
            SystemManager.refreshOnLanguageChange();
        }
    }
});
