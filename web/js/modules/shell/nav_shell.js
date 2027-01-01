/**
 * @fileoverview Shell navigation, browser utility overlay coordination, and folder history helpers.
 */
window.NavShell = {
    create(deps = {}) {
        const getNavigateTo = () => (typeof deps.navigateTo === 'function' ? deps.navigateTo : window.navigateTo);
        const navRail = document.getElementById('nav-rail');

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
                rootStyle.setProperty('--main-left', `${Math.round(rect.left)}px`);
                rootStyle.setProperty('--main-right', `${Math.max(0, Math.round(window.innerWidth - rect.right))}px`);
                rootStyle.setProperty('--main-center-x', `${Math.round(rect.left + rect.width / 2)}px`);
                rootStyle.setProperty('--main-avail-width', `${Math.round(rect.width)}px`);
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
            document.querySelectorAll('.selected').forEach((el) => {
                if (!el.closest || !el.closest('#page-telegram')) {
                    el.classList.remove('selected');
                }
            });
            document.getElementById('file-floating-toolbar')?.classList.remove('visible');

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
            const isOffline = Boolean(typeof UIManager !== 'undefined' && UIManager._isOffline);
            if (typeof UIManager !== 'undefined' && typeof UIManager.syncConnectionOverlayForPage === 'function') {
                UIManager.syncConnectionOverlayForPage(pageId);
            }
            if (pageId === 'transfer') {
                TransferView.updateAllUI();
            } else if (pageId === 'trash' && !isOffline) {
                loadPromise = Promise.resolve(TrashHandler.loadTrashItems());
            } else if (pageId === 'shared' && !isOffline) {
                if (typeof ShareController !== 'undefined') {
                    loadPromise = Promise.resolve(ShareController.loadShares());
                }
            } else if (pageId === 'telegram' && !isOffline) {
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
            const nav = getNavigateTo();
            if (nav) nav(AppState.navHistory[AppState.navHistoryIndex], { fromHistory: true });
        }

        function goForward() {
            if (AppState.currentPage !== 'files') return;
            if (!Array.isArray(AppState.navHistory) || AppState.navHistoryIndex >= AppState.navHistory.length - 1) return;
            AppState.navHistoryIndex += 1;
            updateHistoryButtons();
            const nav = getNavigateTo();
            if (nav) nav(AppState.navHistory[AppState.navHistoryIndex], { fromHistory: true });
        }

        window.goBackFolder = goBack;
        window.goForwardFolder = goForward;

        return {
            syncMainContentMetrics,
            updateNavState,
            syncNavRailState,
            switchPage,
            updateHistoryButtons,
            pushNavHistory,
            goBack,
            goForward,
        };
    },
};
