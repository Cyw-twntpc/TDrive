/**
 * @fileoverview Manages the application's tabbed settings modal, handling loading,
 * saving, storage maintenance, and application of user preferences to the bridge.
 */
const SettingsHandler = {
    _autosaveToastTimer: null,
    _activeTab: 'general',
    _lastDiagnostics: null,
    _switchVisualListenerBound: false,
    _selectMenuEl: null,
    _openSelectEl: null,
    _openTriggerEl: null,
    _selectGlobalListenersBound: false,
    _lastGraphicsRuntimeInfo: null,
    _graphicsHighlightTimer: null,

    savePreference(key, value) {
        if (window.tdrive_bridge && typeof window.tdrive_bridge.save_setting === 'function') {
            window.tdrive_bridge.save_setting(key, JSON.stringify(value));
        }
    },

    _notifyAutosaved() {
        if (typeof ToastManager === 'undefined' || typeof ToastManager.success !== 'function') return;
        clearTimeout(SettingsHandler._autosaveToastTimer);
        SettingsHandler._autosaveToastTimer = setTimeout(() => {
            ToastManager.success(window.t('ux.toast_settings_autosaved'), { duration: 1500 });
        }, 250);
    },

    _t(key, fallback = '') {
        if (typeof window.t === 'function') {
            try {
                const val = window.t(key);
                if (val && val !== key) return val;
            } catch (_err) {
                return fallback;
            }
        }
        return fallback;
    },

    _boolVal(raw, fallback = false) {
        if (raw === undefined || raw === null) return fallback;
        return raw === true || raw === 'true';
    },

    _parseSpeedMbps(raw) {
        const parsed = parseFloat(raw);
        if (!Number.isFinite(parsed) || parsed <= 0) return 0;
        return Math.round(Math.min(1024, parsed) * 100) / 100;
    },

    _parseRealtimeMbps(raw) {
        const parsed = parseFloat(raw);
        if (!Number.isFinite(parsed) || parsed <= 0) return 1.0;
        return Math.round(Math.max(0.1, Math.min(1024, parsed)) * 100) / 100;
    },

    _parseIdleSeconds(raw) {
        const parsed = parseFloat(raw);
        if (!Number.isFinite(parsed) || parsed <= 0) return 3.0;
        return Math.round(Math.max(0.5, Math.min(30, parsed)) * 10) / 10;
    },

    switchTab(tabId) {
        SettingsHandler._closeSelectMenu();
        const validTabs = ['general', 'system', 'transfers', 'components', 'about'];
        const target = validTabs.includes(tabId) ? tabId : 'general';
        SettingsHandler._activeTab = target;

        document.querySelectorAll('#settings-tabs [data-settings-tab]').forEach((btn) => {
            btn.classList.toggle('active', btn.dataset.settingsTab === target);
        });
        document.querySelectorAll('#settings-popover [data-settings-panel]').forEach((panel) => {
            panel.classList.toggle('hidden', panel.dataset.settingsPanel !== target);
        });

        if (target === 'transfers') {
            SettingsHandler.refreshCacheStats();
        } else if (target === 'components' && typeof SystemManager !== 'undefined' && typeof SystemManager.refreshSettingsComponents === 'function') {
            SystemManager.refreshSettingsComponents();
        } else if (target === 'about' && typeof SystemManager !== 'undefined') {
            if (SystemManager._appVersion && typeof SystemManager.renderSettingsVersion === 'function') {
                SystemManager.renderSettingsVersion();
            } else if (typeof SystemManager.refreshSettingsComponents === 'function') {
                SystemManager.refreshSettingsComponents();
            }
        }
    },

    _updateGraphicsRuntimeBadge(runtimeInfo = SettingsHandler._lastGraphicsRuntimeInfo, resolvedProfile = null) {
        const badgeEl = document.getElementById('graphics-runtime-badge');
        if (!badgeEl) return;
        const info = runtimeInfo || null;
        if (info) {
            SettingsHandler._lastGraphicsRuntimeInfo = info;
        }
        const backend = info?.active_backend
            || (resolvedProfile === 'igpu' ? 'igpu' : 'dgpu');
        badgeEl.classList.remove('hidden', 'badge-gpu', 'badge-igpu', 'badge-cpu');
        if (backend === 'cpu') {
            badgeEl.classList.add('badge-cpu');
            badgeEl.textContent = SettingsHandler._t('dialog.graphics_mode_cpu', '目前：CPU 渲染模式');
        } else if (backend === 'igpu' || resolvedProfile === 'igpu') {
            badgeEl.classList.add('badge-igpu');
            badgeEl.textContent = SettingsHandler._t('dialog.graphics_mode_igpu', '目前：內顯模式');
        } else {
            badgeEl.classList.add('badge-gpu');
            badgeEl.textContent = SettingsHandler._t('dialog.graphics_mode_gpu', '目前：GPU 模式');
        }
    },

    openToGraphicsSetting() {
        const popover = document.getElementById('settings-popover');
        if (popover && popover.classList) {
            popover.classList.remove('hidden');
        }
        SettingsHandler.switchTab('system');
        const row = document.getElementById('gpu-rendering-setting-row');
        if (row) {
            if (typeof row.scrollIntoView === 'function') {
                row.scrollIntoView({ behavior: 'smooth', block: 'center' });
            }
            if (row.classList) {
                row.classList.remove('setting-highlight-pulse');
                void row.offsetHeight;
                row.classList.add('setting-highlight-pulse');
                clearTimeout(SettingsHandler._graphicsHighlightTimer);
                SettingsHandler._graphicsHighlightTimer = setTimeout(() => {
                    row.classList.remove('setting-highlight-pulse');
                }, 2300);
            }
        }
    },

    _syncSwitchVisuals(root = document) {
        if (!root || typeof root.querySelectorAll !== 'function') return;
        root.querySelectorAll('.switch input[type="checkbox"]').forEach((input) => {
            const label = typeof input.closest === 'function' ? input.closest('.switch') : null;
            if (label && label.classList) {
                label.classList.toggle('is-checked', Boolean(input.checked));
            }
        });
    },

    _syncWorkspaceSelects() {
        const themeSelect = document.getElementById('theme-select');
        const activeTheme = document.documentElement.getAttribute('data-theme') === 'dark' ? 'dark' : 'light';
        if (themeSelect) {
            themeSelect.value = activeTheme;
        }
        if (typeof AppState === 'undefined') return;
        const viewScopeSelect = document.getElementById('view-mode-scope-select');
        if (viewScopeSelect) {
            viewScopeSelect.value = AppState.viewModeScope === 'global' ? 'global' : 'per_path';
        }
        const defaultSortKeySelect = document.getElementById('default-sort-key-select');
        const defaultSortOrderSelect = document.getElementById('default-sort-order-select');
        if (AppState.currentSort) {
            const validKeys = ['name', 'date', 'type', 'size'];
            if (defaultSortKeySelect && validKeys.includes(AppState.currentSort.key)) {
                defaultSortKeySelect.value = AppState.currentSort.key;
            }
            if (defaultSortOrderSelect) {
                defaultSortOrderSelect.value = AppState.currentSort.order === 'desc' ? 'desc' : 'asc';
            }
        }
        SettingsHandler._syncSelectVisuals();
    },

    _getSelectedOptionText(selectEl) {
        if (!selectEl || !selectEl.options || selectEl.options.length === 0) return '';
        const idx = typeof selectEl.selectedIndex === 'number' && selectEl.selectedIndex >= 0
            ? selectEl.selectedIndex
            : 0;
        const opt = selectEl.options[idx] || selectEl.options[0];
        return (opt && opt.textContent ? opt.textContent : '').trim();
    },

    _syncSelectVisuals(root = document.getElementById('settings-popover')) {
        if (!root || typeof root.querySelectorAll !== 'function') return;
        root.querySelectorAll('.tdrive-select').forEach((wrapper) => {
            const selectEl = wrapper.querySelector('select');
            const labelEl = wrapper.querySelector('.tdrive-select-label');
            if (selectEl && labelEl) {
                labelEl.textContent = SettingsHandler._getSelectedOptionText(selectEl);
            }
        });
    },

    _ensureSelectMenu() {
        if (SettingsHandler._selectMenuEl && SettingsHandler._selectMenuEl.isConnected) {
            return SettingsHandler._selectMenuEl;
        }
        const host = document.getElementById('settings-popover') || document.body;
        if (!host || typeof document.createElement !== 'function') return null;
        let menu = document.getElementById('tdrive-select-menu');
        if (!menu) {
            menu = document.createElement('div');
            menu.id = 'tdrive-select-menu';
            menu.className = 'tdrive-select-menu hidden';
            menu.setAttribute('role', 'listbox');
            host.appendChild(menu);
        }
        SettingsHandler._selectMenuEl = menu;
        return menu;
    },

    _closeSelectMenu({ restoreFocus = false } = {}) {
        const menu = SettingsHandler._selectMenuEl;
        const prevTrigger = SettingsHandler._openTriggerEl;
        if (menu && menu.classList) {
            menu.classList.add('hidden');
            menu.innerHTML = '';
        }
        if (prevTrigger && typeof prevTrigger.closest === 'function') {
            prevTrigger.setAttribute('aria-expanded', 'false');
            prevTrigger.closest('.tdrive-select')?.classList.remove('is-open');
        }
        SettingsHandler._openSelectEl = null;
        SettingsHandler._openTriggerEl = null;
        if (restoreFocus && prevTrigger && typeof prevTrigger.focus === 'function') {
            prevTrigger.focus();
        }
    },

    _selectOptionValue(selectEl, value) {
        if (!selectEl) return;
        const nextValue = String(value);
        const changed = String(selectEl.value) !== nextValue;
        selectEl.value = nextValue;
        SettingsHandler._syncSelectVisuals();
        SettingsHandler._closeSelectMenu({ restoreFocus: true });
        if (changed && typeof selectEl.dispatchEvent === 'function') {
            selectEl.dispatchEvent(new Event('change', { bubbles: true }));
        }
    },

    _openSelectMenu(selectEl, triggerEl) {
        if (!selectEl || !triggerEl) return;
        const menu = SettingsHandler._ensureSelectMenu();
        if (!menu) return;
        if (SettingsHandler._openSelectEl === selectEl && !menu.classList.contains('hidden')) {
            SettingsHandler._closeSelectMenu({ restoreFocus: true });
            return;
        }
        SettingsHandler._closeSelectMenu();

        SettingsHandler._openSelectEl = selectEl;
        SettingsHandler._openTriggerEl = triggerEl;
        triggerEl.setAttribute('aria-expanded', 'true');
        triggerEl.closest('.tdrive-select')?.classList.add('is-open');

        menu.innerHTML = '';
        const options = Array.from(selectEl.options || []);
        options.forEach((opt) => {
            const btn = document.createElement('button');
            btn.type = 'button';
            btn.className = 'tdrive-select-option';
            const isSelected = String(opt.value) === String(selectEl.value);
            if (isSelected) {
                btn.classList.add('is-selected', 'is-active');
            }
            btn.setAttribute('role', 'option');
            btn.setAttribute('aria-selected', isSelected ? 'true' : 'false');
            btn.dataset.value = opt.value;

            const txt = document.createElement('span');
            txt.textContent = (opt.textContent || '').trim();
            const icon = document.createElement('i');
            icon.className = 'fas fa-check tdrive-select-check';
            btn.appendChild(txt);
            btn.appendChild(icon);

            btn.addEventListener('click', (e) => {
                e.stopPropagation();
                SettingsHandler._selectOptionValue(selectEl, opt.value);
            });
            menu.appendChild(btn);
        });

        // Position menu at rounded viewport coords, flipping upward if clipped below
        const rect = triggerEl.getBoundingClientRect();
        const width = Math.max(172, Math.round(rect.width));
        const vw = window.innerWidth || 1200;
        const vh = window.innerHeight || 800;
        menu.style.visibility = 'hidden';
        menu.classList.remove('hidden');
        menu.style.width = `${width}px`;
        menu.style.left = `${Math.max(8, Math.min(vw - width - 8, Math.round(rect.left)))}px`;

        const menuHeight = Math.min(240, menu.scrollHeight || 160);
        const spaceBelow = vh - rect.bottom - 12;
        const openAbove = spaceBelow < menuHeight && rect.top - 12 > spaceBelow;
        const top = openAbove
            ? Math.max(8, Math.round(rect.top - menuHeight - 6))
            : Math.min(vh - menuHeight - 8, Math.round(rect.bottom + 6));
        menu.style.top = `${top}px`;
        menu.style.visibility = '';

        const selectedOpt = menu.querySelector('.tdrive-select-option.is-selected');
        if (selectedOpt && typeof selectedOpt.scrollIntoView === 'function') {
            selectedOpt.scrollIntoView({ block: 'nearest' });
        }
    },

    _moveActiveSelectOption(step) {
        const menu = SettingsHandler._selectMenuEl;
        if (!menu || menu.classList.contains('hidden')) return;
        const items = Array.from(menu.querySelectorAll('.tdrive-select-option'));
        if (items.length === 0) return;
        let idx = items.findIndex((el) => el.classList.contains('is-active'));
        if (idx < 0) idx = items.findIndex((el) => el.classList.contains('is-selected'));
        const nextIdx = (idx < 0)
            ? (step > 0 ? 0 : items.length - 1)
            : Math.max(0, Math.min(items.length - 1, idx + step));
        items.forEach((el, i) => el.classList.toggle('is-active', i === nextIdx));
        items[nextIdx]?.scrollIntoView?.({ block: 'nearest' });
    },

    _enhanceSelects(root = document.getElementById('settings-popover')) {
        if (!root || typeof root.querySelectorAll !== 'function' || typeof document.createElement !== 'function') return;
        root.querySelectorAll('select').forEach((selectEl) => {
            if (!selectEl.parentNode || selectEl.parentNode.classList?.contains('tdrive-select')) return;

            const wrapper = document.createElement('div');
            wrapper.className = 'tdrive-select';
            selectEl.parentNode.insertBefore(wrapper, selectEl);
            wrapper.appendChild(selectEl);
            selectEl.classList.add('tdrive-select-native');
            selectEl.tabIndex = -1;
            selectEl.setAttribute('aria-hidden', 'true');

            const trigger = document.createElement('button');
            trigger.type = 'button';
            trigger.className = 'tdrive-select-trigger';
            trigger.setAttribute('aria-haspopup', 'listbox');
            trigger.setAttribute('aria-expanded', 'false');

            const labelSpan = document.createElement('span');
            labelSpan.className = 'tdrive-select-label';
            labelSpan.textContent = SettingsHandler._getSelectedOptionText(selectEl);

            const caret = document.createElement('i');
            caret.className = 'fas fa-chevron-down tdrive-select-caret';
            trigger.appendChild(labelSpan);
            trigger.appendChild(caret);
            wrapper.appendChild(trigger);

            selectEl.addEventListener('focus', () => trigger.focus());
            trigger.addEventListener('click', (e) => {
                e.stopPropagation();
                SettingsHandler._openSelectMenu(selectEl, trigger);
            });
            trigger.addEventListener('keydown', (e) => {
                const isOpen = SettingsHandler._openSelectEl === selectEl;
                if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
                    e.preventDefault();
                    if (!isOpen) {
                        SettingsHandler._openSelectMenu(selectEl, trigger);
                    } else {
                        SettingsHandler._moveActiveSelectOption(e.key === 'ArrowDown' ? 1 : -1);
                    }
                } else if (e.key === 'Enter' || e.key === ' ') {
                    e.preventDefault();
                    if (!isOpen) {
                        SettingsHandler._openSelectMenu(selectEl, trigger);
                    } else {
                        const activeOpt = SettingsHandler._selectMenuEl?.querySelector('.tdrive-select-option.is-active');
                        if (activeOpt) {
                            SettingsHandler._selectOptionValue(selectEl, activeOpt.dataset.value);
                        } else {
                            SettingsHandler._closeSelectMenu({ restoreFocus: true });
                        }
                    }
                }
            });
        });
    },

    _syncDependentToggleStates() {
        const trayToggle = document.getElementById('minimize-to-tray-toggle');
        const trayNotifyToggle = document.getElementById('tray-notify-toggle');
        if (trayNotifyToggle) {
            const trayEnabled = trayToggle ? Boolean(trayToggle.checked) : true;
            trayNotifyToggle.disabled = !trayEnabled;
            trayNotifyToggle.closest('.setting-item')?.classList.toggle('is-disabled', !trayEnabled);
        }

        const autoStartToggle = document.getElementById('auto-start-on-boot-toggle');
        const startMinToggle = document.getElementById('start-minimized-boot-toggle');
        if (startMinToggle) {
            const autoStartEnabled = autoStartToggle ? Boolean(autoStartToggle.checked) : true;
            startMinToggle.disabled = !autoStartEnabled;
            startMinToggle.closest('.setting-item')?.classList.toggle('is-disabled', !autoStartEnabled);
        }

        const speedToggle = document.getElementById('speed-limit-enabled-toggle');
        const speedEnabled = speedToggle ? Boolean(speedToggle.checked) : false;
        ['upload-speed-limit-input', 'download-speed-limit-input'].forEach((inputId) => {
            const inputEl = document.getElementById(inputId);
            if (inputEl) {
                inputEl.disabled = !speedEnabled;
                inputEl.closest('.setting-item')?.classList.toggle('is-disabled', !speedEnabled);
            }
        });

        const realtimeToggle = document.getElementById('realtime-throttle-enabled-toggle');
        const realtimeEnabled = realtimeToggle ? Boolean(realtimeToggle.checked) : true;
        ['realtime-throttle-mbps-input', 'realtime-throttle-idle-input'].forEach((inputId) => {
            const inputEl = document.getElementById(inputId);
            if (inputEl) {
                inputEl.disabled = !realtimeEnabled;
                inputEl.closest('.setting-item')?.classList.toggle('is-disabled', !realtimeEnabled);
            }
        });
    },

    async refreshCacheStats() {
        const valEl = document.getElementById('settings-cache-size-value');
        if (!valEl || typeof ApiService === 'undefined' || typeof ApiService.getSystemDiagnostics !== 'function') return;
        try {
            const res = await ApiService.getSystemDiagnostics();
            if (res && res.success) {
                SettingsHandler._lastDiagnostics = res;
                const fmt = (n) => (typeof UIManager !== 'undefined' && typeof UIManager.formatBytes === 'function')
                    ? UIManager.formatBytes(Number(n || 0))
                    : `${Number(n || 0)} B`;
                const tpl = SettingsHandler._t('help.diag_cache_sub', 'Previews {preview} · Thumbs {thumb}');
                valEl.textContent = tpl
                    .replace('{preview}', fmt(res.preview_cache_bytes))
                    .replace('{thumb}', fmt(res.thumb_cache_bytes));
            }
        } catch (err) {
            console.debug('Failed refreshing cache stats:', err);
        }
    },

    _normalizeViewModeScope(value) {
        return value === 'global' ? 'global' : 'per_path';
    },

    _normalizeFolderViewModes(raw) {
        if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return {};
        const clean = {};
        for (const [accountKey, folderMap] of Object.entries(raw)) {
            if (!accountKey || !folderMap || typeof folderMap !== 'object' || Array.isArray(folderMap)) continue;
            const inner = {};
            for (const [folderId, mode] of Object.entries(folderMap)) {
                if (mode === 'grid' || mode === 'list') {
                    inner[String(folderId)] = mode;
                }
            }
            if (Object.keys(inner).length > 0) {
                clean[String(accountKey)] = inner;
            }
        }
        return clean;
    },

    isMediaOnlyFolderContents(contents) {
        const files = contents && Array.isArray(contents.files) ? contents.files : [];
        if (files.length === 0) return false;
        const flv = typeof FileListView !== 'undefined' ? FileListView : null;
        if (!flv || typeof flv.isVideoFile !== 'function') return false;
        const isImg = typeof flv.isImageFile === 'function'
            ? (name) => flv.isImageFile(name)
            : (name) => {
                if (!name || !name.includes('.')) return false;
                const ext = name.split('.').pop().toLowerCase();
                return Array.isArray(flv.PREVIEW_EXTENSIONS?.image) && flv.PREVIEW_EXTENSIONS.image.includes(ext);
            };
        return files.every((f) => f && typeof f.name === 'string' && (isImg(f.name) || flv.isVideoFile(f.name)));
    },

    resolveViewModeForFolder(folderId, contents, appState = (typeof AppState !== 'undefined' ? AppState : null)) {
        if (!appState) return 'list';
        if (appState.viewModeScope === 'global') {
            return appState.globalViewMode === 'grid' ? 'grid' : 'list';
        }
        const scope = appState.accountScope || 'default';
        if (folderId !== null && folderId !== undefined) {
            const remembered = appState.folderViewModes?.[scope]?.[String(folderId)];
            if (remembered === 'grid' || remembered === 'list') {
                return remembered;
            }
        }
        if (SettingsHandler.isMediaOnlyFolderContents(contents)) {
            return 'grid';
        }
        return 'list';
    },

    pruneFolderViewModes(validFolderMap, appState = (typeof AppState !== 'undefined' ? AppState : null)) {
        if (!appState || !(validFolderMap instanceof Map) || validFolderMap.size === 0) return;
        const scope = appState.accountScope || 'default';
        const scoped = appState.folderViewModes?.[scope];
        if (!scoped || typeof scoped !== 'object') return;
        let removed = false;
        for (const key of Object.keys(scoped)) {
            const numericKey = Number(key);
            const exists = validFolderMap.has(key) || (Number.isFinite(numericKey) && validFolderMap.has(numericKey));
            if (!exists) {
                delete scoped[key];
                removed = true;
            }
        }
        if (removed) {
            SettingsHandler.savePreference('folderViewModes', appState.folderViewModes);
        }
    },

    toggleActiveViewMode(appState = (typeof AppState !== 'undefined' ? AppState : null)) {
        if (!appState) return;
        const nextMode = appState.viewMode === 'grid' ? 'list' : 'grid';
        appState.viewMode = nextMode;
        SettingsHandler._applyViewToggleButton(nextMode);
        if (appState.viewModeScope === 'global') {
            appState.globalViewMode = nextMode;
            SettingsHandler.savePreference('viewMode', nextMode);
        } else if (!appState.isSearching && appState.currentFolderId !== null && appState.currentFolderId !== undefined) {
            const scope = appState.accountScope || 'default';
            if (!appState.folderViewModes || typeof appState.folderViewModes !== 'object') {
                appState.folderViewModes = {};
            }
            if (!appState.folderViewModes[scope] || typeof appState.folderViewModes[scope] !== 'object') {
                appState.folderViewModes[scope] = {};
            }
            appState.folderViewModes[scope][String(appState.currentFolderId)] = nextMode;
            SettingsHandler.savePreference('folderViewModes', appState.folderViewModes);
        }
        if (typeof FileListHandler !== 'undefined' && typeof FileListHandler.sortAndRender === 'function') {
            FileListHandler.sortAndRender(appState);
        } else {
            SettingsHandler._rerenderActiveFileList();
        }
    },

    _applyViewToggleButton(viewMode) {
        const viewToggleBtn = document.getElementById('view-toggle-btn');
        const viewIcon = viewToggleBtn?.querySelector('i');
        if (!viewToggleBtn || !viewIcon) return;
        if (viewMode === 'grid') {
            viewIcon.className = 'fas fa-list';
            viewToggleBtn.setAttribute('data-i18n-tooltip', 'main.view_list');
            viewToggleBtn.setAttribute('data-tooltip', window.t('main.view_list'));
        } else {
            viewIcon.className = 'fas fa-th-large';
            viewToggleBtn.setAttribute('data-i18n-tooltip', 'main.view_grid');
            viewToggleBtn.setAttribute('data-tooltip', window.t('main.view_grid'));
        }
        viewToggleBtn.removeAttribute('title');
    },

    _rerenderActiveFileList() {
        if (typeof AppState === 'undefined') return;
        const fileListBodyEl = document.getElementById('file-list-body');
        if (fileListBodyEl && fileListBodyEl.classList) {
            fileListBodyEl.classList.toggle('grid-view', AppState.viewMode === 'grid');
        }
        if (AppState.currentSort && typeof document.querySelectorAll === 'function') {
            const { key, order } = AppState.currentSort;
            document.querySelectorAll('.file-list-header .sortable').forEach((th) => {
                th.classList.remove('asc', 'desc');
                if (th.dataset && th.dataset.sort === key) {
                    th.classList.add(order === 'desc' ? 'desc' : 'asc');
                }
            });
        }
        const hasContents = Boolean(
            AppState.currentFolderContents &&
            ((AppState.currentFolderContents.folders?.length || 0) > 0 || (AppState.currentFolderContents.files?.length || 0) > 0)
        );
        if (hasContents && typeof FileListHandler !== 'undefined' && typeof FileListHandler.sortAndRender === 'function') {
            FileListHandler.sortAndRender(AppState);
        }
    },

    /**
     * Applies the selected visual theme to the document root.
     */
    applyTheme(theme) {
        const normalizedTheme = theme === 'dark' ? 'dark' : 'light';
        const root = document.documentElement;
        // Suppress per-component CSS transitions so all elements switch theme in the exact same frame
        root.classList.add('theme-switching');
        root.setAttribute('data-theme', normalizedTheme);
        if (document.body) {
            document.body.dataset.theme = normalizedTheme;
        }
        const logoSrc = normalizedTheme === 'dark' ? 'title_dark.png' : 'title.png';
        const logoImg = document.querySelector('.logo img');
        if (logoImg) {
            logoImg.setAttribute('src', logoSrc);
        }
        const aboutLogo = document.getElementById('settings-about-logo');
        if (aboutLogo) {
            aboutLogo.setAttribute('src', logoSrc);
        }
        const quickThemeIcon = document.querySelector('#theme-quick-toggle-btn i');
        if (quickThemeIcon) {
            quickThemeIcon.className = normalizedTheme === 'dark' ? 'fas fa-sun' : 'fas fa-moon';
        }
        // Force synchronous style/layout flush before re-enabling hover/motion transitions
        void root.offsetHeight;
        if (typeof requestAnimationFrame === 'function') {
            requestAnimationFrame(() => {
                requestAnimationFrame(() => {
                    root.classList.remove('theme-switching');
                });
            });
        } else {
            root.classList.remove('theme-switching');
        }
        window.syncNavRailState?.();
    },

    /**
     * Loads settings from bridge and applies them to the UI and relevant services.
     */
    async loadAndApply() {
        if (!window.tdrive_bridge) {
            console.error('Bridge not ready for SettingsHandler');
            return;
        }

        try {
            const settingsStr = await new Promise(resolve => window.tdrive_bridge.get_settings(resolve));
            const settings = JSON.parse(settingsStr);
            const accountScope = (typeof ApiService !== 'undefined' && typeof ApiService.getAccountScope === 'function')
                ? await ApiService.getAccountScope()
                : (typeof window.tdrive_bridge.get_account_scope === 'function'
                    ? String((await new Promise(resolve => window.tdrive_bridge.get_account_scope(resolve))) || 'default')
                    : 'default');

            SettingsHandler.applyTheme(settings.theme || 'light');

            const pathDisplay = document.getElementById('default-download-path-display');
            const setPathBtn = document.getElementById('set-default-download-path-btn');
            const useDefaultToggle = document.getElementById('use-default-download-path-toggle');
            const langSelect = document.getElementById('language-select');
            const themeSelect = document.getElementById('theme-select');
            const viewScopeSelect = document.getElementById('view-mode-scope-select');
            const defaultSortKeySelect = document.getElementById('default-sort-key-select');
            const defaultSortOrderSelect = document.getElementById('default-sort-order-select');
            const concurrencySelect = document.getElementById('concurrency-select');
            const cacheLimitSelect = document.getElementById('preview-cache-limit-select');
            const clipboardShareToggle = document.getElementById('auto-detect-clipboard-share-toggle');
            const autoUpdateToggle = document.getElementById('auto-check-updates-toggle');
            const minimizeToTrayToggle = document.getElementById('minimize-to-tray-toggle');
            const trayNotifyToggle = document.getElementById('tray-notify-toggle');
            const confirmExitToggle = document.getElementById('confirm-exit-active-toggle');
            const autoPauseVideoToggle = document.getElementById('auto-pause-video-toggle');
            const autoPauseAudioToggle = document.getElementById('auto-pause-audio-toggle');
            const autoStartToggle = document.getElementById('auto-start-on-boot-toggle');
            const startMinBootToggle = document.getElementById('start-minimized-boot-toggle');
            const gpuRenderingToggle = document.getElementById('gpu-rendering-enabled-toggle');
            const preventSleepToggle = document.getElementById('prevent-sleep-transfer-toggle');
            const autoFaststartToggle = document.getElementById('auto-faststart-upload-toggle');
            const speedLimitEnabledToggle = document.getElementById('speed-limit-enabled-toggle');
            const uploadSpeedInput = document.getElementById('upload-speed-limit-input');
            const downloadSpeedInput = document.getElementById('download-speed-limit-input');
            const realtimeThrottleToggle = document.getElementById('realtime-throttle-enabled-toggle');
            const realtimeThrottleMbpsInput = document.getElementById('realtime-throttle-mbps-input');
            const realtimeThrottleIdleInput = document.getElementById('realtime-throttle-idle-input');

            if (langSelect && window.i18n) {
                langSelect.value = settings.language || 'en-US';
            }
            if (themeSelect) {
                themeSelect.value = settings.theme === 'dark' ? 'dark' : 'light';
            }

            const viewMode = settings.viewMode === 'grid' ? 'grid' : 'list';
            const viewModeScope = SettingsHandler._normalizeViewModeScope(settings.viewModeScope);
            const folderViewModes = SettingsHandler._normalizeFolderViewModes(settings.folderViewModes);
            const validSortKeys = ['name', 'date', 'type', 'size'];
            const sortKey = validSortKeys.includes(settings.sortKey) ? settings.sortKey : 'name';
            const sortOrder = settings.sortOrder === 'desc' ? 'desc' : 'asc';

            if (viewScopeSelect) viewScopeSelect.value = viewModeScope;
            if (defaultSortKeySelect) defaultSortKeySelect.value = sortKey;
            if (defaultSortOrderSelect) defaultSortOrderSelect.value = sortOrder;

            if (concurrencySelect) {
                const limit = Math.max(1, Math.min(10, parseInt(settings.maxConcurrentTransfers, 10) || 3));
                concurrencySelect.value = String(limit);
            }
            if (cacheLimitSelect) {
                const cacheGb = [1, 2, 3, 5, 10].includes(Number(settings.previewCacheLimitGb))
                    ? Number(settings.previewCacheLimitGb)
                    : 3;
                cacheLimitSelect.value = String(cacheGb);
            }

            if (clipboardShareToggle) {
                clipboardShareToggle.checked = SettingsHandler._boolVal(settings.autoDetectClipboardShare, true);
            }
            if (autoUpdateToggle) {
                autoUpdateToggle.checked = SettingsHandler._boolVal(settings.autoCheckUpdates, true);
            }
            if (minimizeToTrayToggle) {
                minimizeToTrayToggle.checked = SettingsHandler._boolVal(settings.minimizeToTrayOnClose, true);
            }
            if (trayNotifyToggle) {
                trayNotifyToggle.checked = SettingsHandler._boolVal(settings.showTrayMinimizeNotification, true);
            }
            if (confirmExitToggle) {
                confirmExitToggle.checked = SettingsHandler._boolVal(settings.confirmExitOnActiveTransfer, true);
            }
            if (autoPauseVideoToggle) {
                autoPauseVideoToggle.checked = SettingsHandler._boolVal(settings.autoPauseVideoInBackground, true);
            }
            if (autoPauseAudioToggle) {
                autoPauseAudioToggle.checked = SettingsHandler._boolVal(settings.autoPauseAudioInBackground, false);
            }
            if (autoStartToggle) {
                autoStartToggle.checked = SettingsHandler._boolVal(settings.autoStartOnBoot, true);
            }
            if (startMinBootToggle) {
                startMinBootToggle.checked = SettingsHandler._boolVal(settings.startMinimizedOnBoot, true);
            }
            const gpuRenderingEnabled = SettingsHandler._boolVal(settings.gpuRenderingEnabled, true);
            if (gpuRenderingToggle) {
                gpuRenderingToggle.checked = gpuRenderingEnabled;
            }
            let runtimeInfo = {
                gpu_rendering_enabled: gpuRenderingEnabled,
                active_backend: gpuRenderingEnabled ? 'dgpu' : 'igpu',
                effects_profile: gpuRenderingEnabled ? 'gpu' : 'igpu',
            };
            if (window.tdrive_bridge && typeof window.tdrive_bridge.get_graphics_runtime_info === 'function') {
                try {
                    const infoStr = await new Promise((resolve) => window.tdrive_bridge.get_graphics_runtime_info(resolve));
                    const parsed = typeof infoStr === 'string' ? JSON.parse(infoStr) : infoStr;
                    if (parsed && typeof parsed === 'object') {
                        runtimeInfo = parsed;
                    }
                } catch (err) {
                    console.warn('Failed to query graphics runtime info:', err);
                }
            }
            let resolvedProfile = runtimeInfo.effects_profile === 'igpu' ? 'igpu' : 'gpu';
            if (typeof FrameDropMonitor !== 'undefined' && typeof FrameDropMonitor.applyRuntimeInfo === 'function') {
                const applied = FrameDropMonitor.applyRuntimeInfo(runtimeInfo);
                if (applied && applied.profile) {
                    resolvedProfile = applied.profile;
                }
            } else if (typeof document !== 'undefined' && document.documentElement && typeof document.documentElement.setAttribute === 'function') {
                document.documentElement.setAttribute('data-effects-profile', resolvedProfile);
            }
            SettingsHandler._updateGraphicsRuntimeBadge(runtimeInfo, resolvedProfile);
            if (preventSleepToggle) {
                preventSleepToggle.checked = SettingsHandler._boolVal(settings.preventSleepDuringTransfer, true);
            }
            if (autoFaststartToggle) {
                autoFaststartToggle.checked = SettingsHandler._boolVal(settings.autoFaststartOnUpload, true);
            }
            if (speedLimitEnabledToggle) {
                speedLimitEnabledToggle.checked = SettingsHandler._boolVal(settings.transferSpeedLimitEnabled, false);
            }
            if (uploadSpeedInput) {
                uploadSpeedInput.value = String(SettingsHandler._parseSpeedMbps(settings.uploadSpeedLimitMbps));
            }
            if (downloadSpeedInput) {
                downloadSpeedInput.value = String(SettingsHandler._parseSpeedMbps(settings.downloadSpeedLimitMbps));
            }
            if (realtimeThrottleToggle) {
                realtimeThrottleToggle.checked = SettingsHandler._boolVal(settings.realtimeDemandThrottleEnabled, true);
            }
            if (realtimeThrottleMbpsInput) {
                realtimeThrottleMbpsInput.value = String(SettingsHandler._parseRealtimeMbps(settings.realtimeDemandThrottleMbps));
            }
            if (realtimeThrottleIdleInput) {
                realtimeThrottleIdleInput.value = String(SettingsHandler._parseIdleSeconds(settings.realtimeDemandIdleSeconds));
            }
            const ingestTempInput = document.getElementById('ingest-temp-dir-input');
            const ingestProxyInput = document.getElementById('ingest-proxy-input');
            const clipboardMediaToggle = document.getElementById('clipboard-watch-media-toggle');
            const ytdlpAutoToggle = document.getElementById('ytdlp-autoupdate-toggle');
            const subtitleModeSelect = document.getElementById('ingest-subtitle-mode-select');
            if (ingestTempInput) ingestTempInput.value = String(settings.ingestTempDir || '');
            if (ingestProxyInput) ingestProxyInput.value = String(settings.ingestProxy || '');
            if (clipboardMediaToggle) {
                clipboardMediaToggle.checked = SettingsHandler._boolVal(settings.clipboardWatchMediaUrls, false);
            }
            if (ytdlpAutoToggle) {
                ytdlpAutoToggle.checked = SettingsHandler._boolVal(settings.ytdlpAutoUpdate, true);
            }
            if (subtitleModeSelect) {
                subtitleModeSelect.value = ['none', 'embed', 'external_srt'].includes(settings.defaultIngestSubtitleMode)
                    ? settings.defaultIngestSubtitleMode
                    : 'none';
            }
            const ingestSwitchMap = [
                ['ingest-include-autosubs-toggle', settings.ingestIncludeAutoSubs, true],
                ['ingest-embed-metadata-toggle', settings.ingestEmbedMetadata, true],
                ['ingest-embed-chapters-toggle', settings.ingestEmbedChapters, true],
                ['ingest-embed-thumbnail-toggle', settings.ingestEmbedThumbnail, true],
                ['ingest-crop-audio-thumb-toggle', settings.ingestCropAudioThumbnail, true],
                ['ingest-remove-source-data-toggle', settings.ingestRemoveSourceData, false],
                ['ingest-sponsorblock-toggle', settings.ingestSponsorBlock, false],
            ];
            for (const [elId, val, defVal] of ingestSwitchMap) {
                const el = document.getElementById(elId);
                if (el) el.checked = SettingsHandler._boolVal(val, defVal);
            }
            const ingestSpeedInput = document.getElementById('ingest-speed-limit-input');
            if (ingestSpeedInput) {
                const kbps = Number.parseInt(settings.ingestSpeedLimitKbps, 10);
                ingestSpeedInput.value = String(Number.isFinite(kbps) && kbps > 0 ? kbps : 0);
            }
            SettingsHandler._syncDependentToggleStates();

            const useDefault = SettingsHandler._boolVal(settings.useDefaultDownloadPath, false);
            if (useDefaultToggle) useDefaultToggle.checked = useDefault;
            SettingsHandler._syncSwitchVisuals();
            SettingsHandler._syncSelectVisuals();

            const savedPath = settings.defaultDownloadPath;
            if (pathDisplay) {
                if (savedPath) {
                    pathDisplay.textContent = savedPath;
                    pathDisplay.setAttribute('data-tooltip', savedPath);
                    pathDisplay.setAttribute('data-tooltip-truncated', 'true');
                } else {
                    pathDisplay.textContent = window.t('dialog.path_not_set_val');
                    pathDisplay.removeAttribute('data-tooltip');
                    pathDisplay.removeAttribute('data-tooltip-truncated');
                }
                pathDisplay.removeAttribute('title');
                pathDisplay.style.opacity = useDefault ? '1' : '0.5';
            }
            if (setPathBtn) setPathBtn.disabled = !useDefault;

            if (typeof AppState !== 'undefined') {
                const sidebarCollapsed = SettingsHandler._boolVal(settings.sidebarCollapsed, false);
                AppState.onboardingCompleted = SettingsHandler._boolVal(settings.onboardingCompleted, false);
                AppState.accountScope = accountScope || 'default';
                AppState.viewModeScope = viewModeScope;
                AppState.globalViewMode = viewMode;
                AppState.folderViewModes = folderViewModes;
                const resolvedViewMode = AppState.currentFolderId !== null && AppState.currentFolderId !== undefined
                    ? SettingsHandler.resolveViewModeForFolder(AppState.currentFolderId, AppState.currentFolderContents, AppState)
                    : (viewModeScope === 'global' ? viewMode : 'list');
                AppState.viewMode = resolvedViewMode;
                AppState.currentSort = { key: sortKey, order: sortOrder };
                AppState.sidebarCollapsed = sidebarCollapsed;

                SettingsHandler._applyViewToggleButton(resolvedViewMode);

                const contextSidebar = document.getElementById('context-sidebar');
                const sidebarExpandBtn = document.getElementById('sidebar-expand-btn');
                if (contextSidebar) {
                    contextSidebar.classList.toggle('collapsed', sidebarCollapsed);
                    sidebarExpandBtn?.classList.toggle('hidden', !sidebarCollapsed);
                }

                SettingsHandler._rerenderActiveFileList();
            }
        } catch (e) {
            console.error('Failed to load settings', e);
        }
    },

    /**
     * Saves the current settings from the UI to the backend bridge.
     */
    save() {
        const useDefaultToggle = document.getElementById('use-default-download-path-toggle');
        const themeSelect = document.getElementById('theme-select');
        const viewScopeSelect = document.getElementById('view-mode-scope-select');
        const defaultSortKeySelect = document.getElementById('default-sort-key-select');
        const defaultSortOrderSelect = document.getElementById('default-sort-order-select');
        const concurrencySelect = document.getElementById('concurrency-select');
        const cacheLimitSelect = document.getElementById('preview-cache-limit-select');
        const clipboardShareToggle = document.getElementById('auto-detect-clipboard-share-toggle');
        const autoUpdateToggle = document.getElementById('auto-check-updates-toggle');
        const minimizeToTrayToggle = document.getElementById('minimize-to-tray-toggle');
        const trayNotifyToggle = document.getElementById('tray-notify-toggle');
        const confirmExitToggle = document.getElementById('confirm-exit-active-toggle');
        const autoPauseVideoToggle = document.getElementById('auto-pause-video-toggle');
        const autoPauseAudioToggle = document.getElementById('auto-pause-audio-toggle');
        const autoStartToggle = document.getElementById('auto-start-on-boot-toggle');
        const startMinBootToggle = document.getElementById('start-minimized-boot-toggle');
        const preventSleepToggle = document.getElementById('prevent-sleep-transfer-toggle');
        const autoFaststartToggle = document.getElementById('auto-faststart-upload-toggle');
        const speedLimitEnabledToggle = document.getElementById('speed-limit-enabled-toggle');
        const uploadSpeedInput = document.getElementById('upload-speed-limit-input');
        const downloadSpeedInput = document.getElementById('download-speed-limit-input');
        const realtimeThrottleToggle = document.getElementById('realtime-throttle-enabled-toggle');
        const realtimeThrottleMbpsInput = document.getElementById('realtime-throttle-mbps-input');
        const realtimeThrottleIdleInput = document.getElementById('realtime-throttle-idle-input');

        const selectedTheme = themeSelect && themeSelect.value === 'dark' ? 'dark' : 'light';
        const concurrencyLimit = concurrencySelect
            ? Math.max(1, Math.min(10, parseInt(concurrencySelect.value, 10) || 3))
            : 3;

        if (window.tdrive_bridge) {
            if (useDefaultToggle) {
                SettingsHandler.savePreference('useDefaultDownloadPath', Boolean(useDefaultToggle.checked));
            }
            if (themeSelect) {
                window.tdrive_bridge.save_setting('theme', JSON.stringify(selectedTheme));
            }
            if (viewScopeSelect) {
                window.tdrive_bridge.save_setting('viewModeScope', JSON.stringify(SettingsHandler._normalizeViewModeScope(viewScopeSelect.value)));
            }
            if (defaultSortKeySelect) {
                window.tdrive_bridge.save_setting('sortKey', JSON.stringify(defaultSortKeySelect.value));
            }
            if (defaultSortOrderSelect) {
                window.tdrive_bridge.save_setting('sortOrder', JSON.stringify(defaultSortOrderSelect.value === 'desc' ? 'desc' : 'asc'));
            }
            if (concurrencySelect) {
                window.tdrive_bridge.save_setting('maxConcurrentTransfers', JSON.stringify(concurrencyLimit));
            }
            if (cacheLimitSelect) {
                const cacheGb = Math.max(1, Math.min(10, parseInt(cacheLimitSelect.value, 10) || 3));
                window.tdrive_bridge.save_setting('previewCacheLimitGb', JSON.stringify(cacheGb));
            }
            if (clipboardShareToggle) {
                window.tdrive_bridge.save_setting('autoDetectClipboardShare', JSON.stringify(Boolean(clipboardShareToggle.checked)));
            }
            if (autoUpdateToggle) {
                window.tdrive_bridge.save_setting('autoCheckUpdates', JSON.stringify(Boolean(autoUpdateToggle.checked)));
            }
            if (minimizeToTrayToggle) {
                window.tdrive_bridge.save_setting('minimizeToTrayOnClose', JSON.stringify(Boolean(minimizeToTrayToggle.checked)));
            }
            if (trayNotifyToggle) {
                window.tdrive_bridge.save_setting('showTrayMinimizeNotification', JSON.stringify(Boolean(trayNotifyToggle.checked)));
            }
            if (confirmExitToggle) {
                window.tdrive_bridge.save_setting('confirmExitOnActiveTransfer', JSON.stringify(Boolean(confirmExitToggle.checked)));
            }
            if (autoPauseVideoToggle) {
                window.tdrive_bridge.save_setting('autoPauseVideoInBackground', JSON.stringify(Boolean(autoPauseVideoToggle.checked)));
            }
            if (autoPauseAudioToggle) {
                window.tdrive_bridge.save_setting('autoPauseAudioInBackground', JSON.stringify(Boolean(autoPauseAudioToggle.checked)));
            }
            if (autoStartToggle) {
                window.tdrive_bridge.save_setting('autoStartOnBoot', JSON.stringify(Boolean(autoStartToggle.checked)));
            }
            if (startMinBootToggle) {
                window.tdrive_bridge.save_setting('startMinimizedOnBoot', JSON.stringify(Boolean(startMinBootToggle.checked)));
            }
            if (preventSleepToggle) {
                window.tdrive_bridge.save_setting('preventSleepDuringTransfer', JSON.stringify(Boolean(preventSleepToggle.checked)));
            }
            if (autoFaststartToggle) {
                window.tdrive_bridge.save_setting('autoFaststartOnUpload', JSON.stringify(Boolean(autoFaststartToggle.checked)));
            }
            if (speedLimitEnabledToggle) {
                window.tdrive_bridge.save_setting('transferSpeedLimitEnabled', JSON.stringify(Boolean(speedLimitEnabledToggle.checked)));
            }
            if (uploadSpeedInput) {
                const val = SettingsHandler._parseSpeedMbps(uploadSpeedInput.value);
                uploadSpeedInput.value = String(val);
                window.tdrive_bridge.save_setting('uploadSpeedLimitMbps', JSON.stringify(val));
            }
            if (downloadSpeedInput) {
                const val = SettingsHandler._parseSpeedMbps(downloadSpeedInput.value);
                downloadSpeedInput.value = String(val);
                window.tdrive_bridge.save_setting('downloadSpeedLimitMbps', JSON.stringify(val));
            }
            if (realtimeThrottleToggle) {
                window.tdrive_bridge.save_setting('realtimeDemandThrottleEnabled', JSON.stringify(Boolean(realtimeThrottleToggle.checked)));
            }
            if (realtimeThrottleMbpsInput) {
                const val = SettingsHandler._parseRealtimeMbps(realtimeThrottleMbpsInput.value);
                realtimeThrottleMbpsInput.value = String(val);
                window.tdrive_bridge.save_setting('realtimeDemandThrottleMbps', JSON.stringify(val));
            }
            if (realtimeThrottleIdleInput) {
                const val = SettingsHandler._parseIdleSeconds(realtimeThrottleIdleInput.value);
                realtimeThrottleIdleInput.value = String(val);
                window.tdrive_bridge.save_setting('realtimeDemandIdleSeconds', JSON.stringify(val));
            }
        }

        SettingsHandler.applyTheme(selectedTheme);
        if (typeof ToastManager !== 'undefined' && typeof ToastManager.success === 'function') {
            ToastManager.success(window.t('ux.toast_settings_autosaved'), { duration: 1500 });
        } else {
            UIModals.showAlert(window.t('dialog.settings_saved'), window.t('dialog.settings_saved_msg'), 'btn-primary');
        }
        SettingsHandler._closeSelectMenu();
        document.getElementById('settings-popover')?.classList.add('hidden');
    },

    _bindSwitchSetting(elementId, settingKey, onAfterChange = null) {
        const el = document.getElementById(elementId);
        if (!el) return;
        el.addEventListener('change', (e) => {
            if (window.tdrive_bridge) {
                window.tdrive_bridge.save_setting(settingKey, JSON.stringify(Boolean(e.target.checked)));
            }
            if (typeof onAfterChange === 'function') {
                onAfterChange(Boolean(e.target.checked));
            }
            SettingsHandler._notifyAutosaved();
        });
    },

    _bindSpeedLimitInput(elementId, settingKey) {
        const el = document.getElementById(elementId);
        if (!el) return;
        el.addEventListener('change', (e) => {
            const val = SettingsHandler._parseSpeedMbps(e.target.value);
            e.target.value = String(val);
            SettingsHandler.savePreference(settingKey, val);
            SettingsHandler._notifyAutosaved();
        });
    },

    /**
     * Sets up event listeners for all interactive elements within the settings popover.
     */
    setupEventListeners(options = {}) {
        document.getElementById('save-settings-btn')?.addEventListener('click', () => this.save());

        document.getElementById('settings-tabs')?.addEventListener('click', (e) => {
            const btn = e.target.closest('[data-settings-tab]');
            if (!btn) return;
            SettingsHandler.switchTab(btn.dataset.settingsTab);
        });

        document.getElementById('settings-popover')?.addEventListener('click', (e) => {
            const linkBtn = e.target.closest('[data-external-url]');
            if (!linkBtn) return;
            const url = linkBtn.dataset.externalUrl;
            if (url && typeof ApiService !== 'undefined' && typeof ApiService.openExternalUrl === 'function') {
                ApiService.openExternalUrl(url);
            }
        });

        document.getElementById('set-default-download-path-btn')?.addEventListener('click', async () => {
            UIManager.toggleModal('blocking-overlay', true);
            try {
                const path = await ApiService.selectDirectory(window.t('dialog.select_default_dl'));
                if (path && window.tdrive_bridge) {
                    window.tdrive_bridge.save_setting('defaultDownloadPath', JSON.stringify(path));
                    await this.loadAndApply();
                    SettingsHandler._notifyAutosaved();
                }
            } finally {
                UIManager.toggleModal('blocking-overlay', false);
            }
        });

        document.getElementById('use-default-download-path-toggle')?.addEventListener('change', (e) => {
            const isUsingDefault = e.target.checked;
            const pathBtn = document.getElementById('set-default-download-path-btn');
            const pathDisp = document.getElementById('default-download-path-display');
            if (pathBtn) pathBtn.disabled = !isUsingDefault;
            if (pathDisp) pathDisp.style.opacity = isUsingDefault ? '1' : '0.5';
            if (window.tdrive_bridge) {
                SettingsHandler.savePreference('useDefaultDownloadPath', Boolean(isUsingDefault));
            }
            SettingsHandler._notifyAutosaved();
        });

        document.getElementById('language-select')?.addEventListener('change', async (e) => {
            if (window.i18n) {
                await window.i18n.changeLanguage(e.target.value);
                SettingsHandler.refreshCacheStats();
                SettingsHandler._notifyAutosaved();
            }
        });

        document.addEventListener('i18nChanged', () => {
            const langSelect = document.getElementById('language-select');
            if (langSelect && window.i18n && window.i18n.locale) {
                langSelect.value = window.i18n.locale;
                SettingsHandler._syncSelectVisuals();
            }
            if (SettingsHandler._lastGraphicsRuntimeInfo) {
                const resolved = document.documentElement?.getAttribute?.('data-effects-profile') || null;
                SettingsHandler._updateGraphicsRuntimeBadge(SettingsHandler._lastGraphicsRuntimeInfo, resolved);
            }
        });

        const themeSelect = document.getElementById('theme-select');
        if (themeSelect) {
            themeSelect.addEventListener('change', (e) => {
                const selectedTheme = e.target.value === 'dark' ? 'dark' : 'light';
                if (window.tdrive_bridge) {
                    window.tdrive_bridge.save_setting('theme', JSON.stringify(selectedTheme));
                }
                SettingsHandler.applyTheme(selectedTheme);
                SettingsHandler._notifyAutosaved();
            });
        }

        document.getElementById('theme-quick-toggle-btn')?.addEventListener('click', () => {
            const currentTheme = document.documentElement.getAttribute('data-theme') === 'dark' ? 'dark' : 'light';
            const nextTheme = currentTheme === 'dark' ? 'light' : 'dark';
            if (window.tdrive_bridge) {
                window.tdrive_bridge.save_setting('theme', JSON.stringify(nextTheme));
            }
            SettingsHandler.applyTheme(nextTheme);
            if (themeSelect) themeSelect.value = nextTheme;
            SettingsHandler._syncSelectVisuals();
        });

        document.getElementById('view-mode-scope-select')?.addEventListener('change', (e) => {
            const scopeMode = SettingsHandler._normalizeViewModeScope(e.target.value);
            if (window.tdrive_bridge) {
                window.tdrive_bridge.save_setting('viewModeScope', JSON.stringify(scopeMode));
            }
            if (typeof AppState !== 'undefined') {
                AppState.viewModeScope = scopeMode;
                const resolvedMode = SettingsHandler.resolveViewModeForFolder(
                    AppState.currentFolderId,
                    AppState.currentFolderContents,
                    AppState
                );
                AppState.viewMode = resolvedMode;
                SettingsHandler._applyViewToggleButton(resolvedMode);
            }
            SettingsHandler._rerenderActiveFileList();
            SettingsHandler._notifyAutosaved();
        });

        document.getElementById('default-sort-key-select')?.addEventListener('change', (e) => {
            const validKeys = ['name', 'date', 'type', 'size'];
            const key = validKeys.includes(e.target.value) ? e.target.value : 'name';
            if (window.tdrive_bridge) {
                window.tdrive_bridge.save_setting('sortKey', JSON.stringify(key));
            }
            if (typeof AppState !== 'undefined') {
                AppState.currentSort = { ...(AppState.currentSort || { order: 'asc' }), key };
            }
            SettingsHandler._rerenderActiveFileList();
            SettingsHandler._notifyAutosaved();
        });

        document.getElementById('default-sort-order-select')?.addEventListener('change', (e) => {
            const order = e.target.value === 'desc' ? 'desc' : 'asc';
            if (window.tdrive_bridge) {
                window.tdrive_bridge.save_setting('sortOrder', JSON.stringify(order));
            }
            if (typeof AppState !== 'undefined') {
                AppState.currentSort = { ...(AppState.currentSort || { key: 'name' }), order };
            }
            SettingsHandler._rerenderActiveFileList();
            SettingsHandler._notifyAutosaved();
        });

        document.getElementById('concurrency-select')?.addEventListener('change', (e) => {
            const limit = Math.max(1, Math.min(10, parseInt(e.target.value, 10) || 3));
            e.target.value = String(limit);
            if (window.tdrive_bridge) {
                window.tdrive_bridge.save_setting('maxConcurrentTransfers', JSON.stringify(limit));
            }
            SettingsHandler._notifyAutosaved();
        });

        document.getElementById('preview-cache-limit-select')?.addEventListener('change', (e) => {
            const limitGb = Math.max(1, Math.min(10, parseInt(e.target.value, 10) || 3));
            e.target.value = String(limitGb);
            if (window.tdrive_bridge) {
                window.tdrive_bridge.save_setting('previewCacheLimitGb', JSON.stringify(limitGb));
            }
            SettingsHandler._notifyAutosaved();
            setTimeout(() => SettingsHandler.refreshCacheStats(), 150);
        });

        SettingsHandler._bindSwitchSetting('auto-detect-clipboard-share-toggle', 'autoDetectClipboardShare');
        SettingsHandler._bindSwitchSetting('auto-check-updates-toggle', 'autoCheckUpdates');
        SettingsHandler._bindSwitchSetting('minimize-to-tray-toggle', 'minimizeToTrayOnClose', () => {
            SettingsHandler._syncDependentToggleStates();
        });
        SettingsHandler._bindSwitchSetting('tray-notify-toggle', 'showTrayMinimizeNotification');
        SettingsHandler._bindSwitchSetting('confirm-exit-active-toggle', 'confirmExitOnActiveTransfer');
        SettingsHandler._bindSwitchSetting('auto-pause-video-toggle', 'autoPauseVideoInBackground');
        SettingsHandler._bindSwitchSetting('auto-pause-audio-toggle', 'autoPauseAudioInBackground');
        SettingsHandler._bindSwitchSetting('auto-start-on-boot-toggle', 'autoStartOnBoot', () => {
            SettingsHandler._syncDependentToggleStates();
        });
        SettingsHandler._bindSwitchSetting('start-minimized-boot-toggle', 'startMinimizedOnBoot');
        document.getElementById('gpu-rendering-enabled-toggle')?.addEventListener('change', async (e) => {
            const toggleEl = e.target;
            const nextEnabled = Boolean(toggleEl.checked);
            const prevEnabled = !nextEnabled;
            const title = SettingsHandler._t('dialog.gpu_restart_confirm_title', '重新啟動以套用渲染模式');
            const message = nextEnabled
                ? SettingsHandler._t(
                    'dialog.gpu_restart_confirm_to_gpu',
                    '開啟獨立顯卡硬體渲染後，TDrive 將立即重新啟動並恢復標準 GPU 渲染模式（進行中的傳輸與播放將會中斷）。確定要立即重新啟動嗎？',
                )
                : SettingsHandler._t(
                    'dialog.gpu_restart_confirm_to_igpu',
                    '關閉獨立顯卡硬體渲染後，TDrive 將立即重新啟動並切換至內顯／省電渲染模式（進行中的傳輸與播放將會中斷）。確定要立即重新啟動嗎？',
                );
            let confirmed = true;
            if (typeof UIModals !== 'undefined' && typeof UIModals.showConfirm === 'function') {
                confirmed = await UIModals.showConfirm(title, message, 'btn-primary');
            }
            if (!confirmed) {
                toggleEl.checked = prevEnabled;
                SettingsHandler._syncSwitchVisuals();
                return;
            }
            if (window.tdrive_bridge && typeof window.tdrive_bridge.set_gpu_rendering_and_restart === 'function') {
                window.tdrive_bridge.set_gpu_rendering_and_restart(nextEnabled);
            } else if (window.tdrive_bridge && typeof window.tdrive_bridge.save_setting === 'function') {
                SettingsHandler.savePreference('gpuRenderingEnabled', nextEnabled);
                SettingsHandler._notifyAutosaved();
            }
        });
        SettingsHandler._bindSwitchSetting('prevent-sleep-transfer-toggle', 'preventSleepDuringTransfer');
        SettingsHandler._bindSwitchSetting('auto-faststart-upload-toggle', 'autoFaststartOnUpload');
        SettingsHandler._bindSwitchSetting('speed-limit-enabled-toggle', 'transferSpeedLimitEnabled', () => {
            SettingsHandler._syncDependentToggleStates();
        });
        SettingsHandler._bindSpeedLimitInput('upload-speed-limit-input', 'uploadSpeedLimitMbps');
        SettingsHandler._bindSpeedLimitInput('download-speed-limit-input', 'downloadSpeedLimitMbps');
        SettingsHandler._bindSwitchSetting('realtime-throttle-enabled-toggle', 'realtimeDemandThrottleEnabled', () => {
            SettingsHandler._syncDependentToggleStates();
        });
        document.getElementById('realtime-throttle-mbps-input')?.addEventListener('change', (e) => {
            const val = SettingsHandler._parseRealtimeMbps(e.target.value);
            e.target.value = String(val);
            SettingsHandler.savePreference('realtimeDemandThrottleMbps', val);
            SettingsHandler._notifyAutosaved();
        });
        document.getElementById('realtime-throttle-idle-input')?.addEventListener('change', (e) => {
            const val = SettingsHandler._parseIdleSeconds(e.target.value);
            e.target.value = String(val);
            SettingsHandler.savePreference('realtimeDemandIdleSeconds', val);
            SettingsHandler._notifyAutosaved();
        });
        SettingsHandler._bindSwitchSetting('clipboard-watch-media-toggle', 'clipboardWatchMediaUrls');
        SettingsHandler._bindSwitchSetting('ytdlp-autoupdate-toggle', 'ytdlpAutoUpdate');
        document.getElementById('ingest-temp-dir-input')?.addEventListener('change', (e) => {
            SettingsHandler.savePreference('ingestTempDir', String(e.target.value || '').trim());
            SettingsHandler._notifyAutosaved();
        });
        document.getElementById('ingest-proxy-input')?.addEventListener('change', (e) => {
            SettingsHandler.savePreference('ingestProxy', String(e.target.value || '').trim());
            SettingsHandler._notifyAutosaved();
        });
        document.getElementById('ingest-subtitle-mode-select')?.addEventListener('change', (e) => {
            const val = ['none', 'embed', 'external_srt'].includes(e.target.value) ? e.target.value : 'none';
            SettingsHandler.savePreference('defaultIngestSubtitleMode', val);
            SettingsHandler._notifyAutosaved();
        });
        SettingsHandler._bindSwitchSetting('ingest-include-autosubs-toggle', 'ingestIncludeAutoSubs');
        SettingsHandler._bindSwitchSetting('ingest-embed-metadata-toggle', 'ingestEmbedMetadata');
        SettingsHandler._bindSwitchSetting('ingest-embed-chapters-toggle', 'ingestEmbedChapters');
        SettingsHandler._bindSwitchSetting('ingest-embed-thumbnail-toggle', 'ingestEmbedThumbnail');
        SettingsHandler._bindSwitchSetting('ingest-crop-audio-thumb-toggle', 'ingestCropAudioThumbnail');
        SettingsHandler._bindSwitchSetting('ingest-remove-source-data-toggle', 'ingestRemoveSourceData');
        SettingsHandler._bindSwitchSetting('ingest-sponsorblock-toggle', 'ingestSponsorBlock');
        document.getElementById('ingest-speed-limit-input')?.addEventListener('change', (e) => {
            const parsed = Number.parseInt(e.target.value, 10);
            const clean = Number.isFinite(parsed) && parsed > 0 ? parsed : 0;
            e.target.value = String(clean);
            SettingsHandler.savePreference('ingestSpeedLimitKbps', clean);
            SettingsHandler._notifyAutosaved();
        });

        document.getElementById('settings-clear-cache-btn')?.addEventListener('click', async () => {
            if (typeof ApiService === 'undefined' || typeof ApiService.clearPreviewCache !== 'function') return;
            const btn = document.getElementById('settings-clear-cache-btn');
            if (btn) btn.disabled = true;
            try {
                const res = await ApiService.clearPreviewCache();
                if (res && res.success) {
                    const fmt = (n) => (typeof UIManager !== 'undefined' && typeof UIManager.formatBytes === 'function')
                        ? UIManager.formatBytes(Number(n || 0))
                        : `${Number(n || 0)} B`;
                    const msg = SettingsHandler._t('help.diag_cache_cleared_toast', 'Cleared {count} cached entries ({size})')
                        .replace('{count}', String(res.cleared_entries || 0))
                        .replace('{size}', fmt(res.freed_bytes || 0));
                    ToastManager?.success?.(msg);
                    await SettingsHandler.refreshCacheStats();
                } else {
                    UIManager?.handleBackendError?.(res);
                }
            } finally {
                if (btn) btn.disabled = false;
            }
        });

        document.getElementById('settings-force-sync-btn')?.addEventListener('click', async () => {
            if (typeof ApiService === 'undefined' || typeof ApiService.forceCloudSync !== 'function') return;
            const btn = document.getElementById('settings-force-sync-btn');
            if (btn) btn.disabled = true;
            try {
                const res = await ApiService.forceCloudSync();
                if (res && res.success) {
                    ToastManager?.success?.(SettingsHandler._t('help.diag_sync_ok_toast', 'Cloud database synced'));
                } else {
                    UIManager?.handleBackendError?.(res);
                }
            } finally {
                if (btn) btn.disabled = false;
            }
        });

        document.getElementById('settings-open-logs-btn')?.addEventListener('click', () => {
            if (typeof ApiService !== 'undefined' && typeof ApiService.openLogsFolder === 'function') {
                ApiService.openLogsFolder();
            }
        });

        if (!SettingsHandler._switchVisualListenerBound && typeof document !== 'undefined' && typeof document.addEventListener === 'function') {
            SettingsHandler._switchVisualListenerBound = true;
            // Sync .is-checked class on every checkbox change to work around Blink :checked sibling invalidation bug
            document.addEventListener('change', (e) => {
                const input = e && e.target;
                if (input && typeof input.matches === 'function' && input.matches('.switch input[type="checkbox"]')) {
                    const label = typeof input.closest === 'function' ? input.closest('.switch') : null;
                    if (label && label.classList) {
                        label.classList.toggle('is-checked', Boolean(input.checked));
                    }
                }
            });
        }
        SettingsHandler._syncSwitchVisuals();
        SettingsHandler._enhanceSelects();
        SettingsHandler._syncSelectVisuals();

        if (!SettingsHandler._selectGlobalListenersBound && typeof document !== 'undefined' && typeof document.addEventListener === 'function') {
            SettingsHandler._selectGlobalListenersBound = true;
            document.addEventListener('click', (e) => {
                if (!SettingsHandler._openSelectEl) return;
                const target = e && e.target;
                if (target && typeof target.closest === 'function') {
                    if (target.closest('.tdrive-select') || target.closest('#tdrive-select-menu')) return;
                }
                SettingsHandler._closeSelectMenu();
            });
            document.addEventListener('keydown', (e) => {
                if (e.key === 'Escape' && SettingsHandler._openSelectEl) {
                    e.preventDefault();
                    e.stopPropagation();
                    SettingsHandler._closeSelectMenu({ restoreFocus: true });
                }
            }, true);
            document.addEventListener('change', (e) => {
                const el = e && e.target;
                if (el && typeof el.matches === 'function' && el.matches('select.tdrive-select-native')) {
                    SettingsHandler._syncSelectVisuals();
                }
            });
            document.addEventListener('i18nChanged', () => SettingsHandler._syncSelectVisuals());
            document.querySelector('#settings-popover .settings-panels')?.addEventListener('scroll', () => {
                if (SettingsHandler._openSelectEl) SettingsHandler._closeSelectMenu();
            }, { passive: true });
            if (typeof window !== 'undefined' && typeof window.addEventListener === 'function') {
                window.addEventListener('resize', () => {
                    if (SettingsHandler._openSelectEl) SettingsHandler._closeSelectMenu();
                });
            }
        }

        document.getElementById('settings-btn')?.addEventListener('click', () => {
            SettingsHandler._closeSelectMenu();
            SettingsHandler._enhanceSelects();
            SettingsHandler._syncWorkspaceSelects();
            SettingsHandler._syncSwitchVisuals();
            SettingsHandler._syncSelectVisuals();
            if (typeof SystemManager !== 'undefined' && typeof SystemManager.refreshSettingsComponents === 'function') {
                SystemManager.refreshSettingsComponents();
            }
            SettingsHandler.refreshCacheStats();
        });

        document.getElementById('settings-close-btn')?.addEventListener('click', () => {
            SettingsHandler._closeSelectMenu();
        });

        document.getElementById('restore-settings-btn')?.addEventListener('click', async () => {
            SettingsHandler._closeSelectMenu();
            if (!window.tdrive_bridge) return;
            window.tdrive_bridge.restore_default_settings();
            SettingsHandler.applyTheme('light');

            let defaultLang = 'en-US';
            if (typeof window.tdrive_bridge.get_settings === 'function') {
                try {
                    const settingsStr = await new Promise(resolve => window.tdrive_bridge.get_settings(resolve));
                    const parsed = JSON.parse(settingsStr);
                    if (parsed && parsed.language) defaultLang = parsed.language;
                } catch (err) {
                    console.warn('Failed to parse default settings after restore:', err);
                }
            }

            if (window.i18n) {
                if (typeof window.i18n.changeLanguage === 'function' && window.i18n.locale !== defaultLang) {
                    await window.i18n.changeLanguage(defaultLang);
                } else {
                    if (typeof window.i18n.loadTranslations === 'function') {
                        await window.i18n.loadTranslations(defaultLang);
                    }
                    if (typeof window.i18n.translateDOM === 'function') {
                        window.i18n.translateDOM();
                    }
                }
                const langSelect = document.getElementById('language-select');
                if (langSelect) langSelect.value = window.i18n.locale || defaultLang;
            }

            await this.loadAndApply();
            SettingsHandler._syncSelectVisuals();

            if (typeof ToastManager !== 'undefined' && typeof ToastManager.info === 'function') {
                ToastManager.info(window.t('dialog.settings_restored_msg'));
            } else {
                UIModals.showAlert(window.t('dialog.settings_restored'), window.t('dialog.settings_restored_msg'), 'btn-primary');
            }
            document.getElementById('settings-popover')?.classList.add('hidden');
        });

        // Load initially if bridge is already ready unless caller handles initial load explicitly
        if (!options || !options.skipInitialLoad) {
            if (window.tdrive_bridge) {
                this.loadAndApply();
            } else {
                document.addEventListener('TDriveBridgeReady', () => {
                    this.loadAndApply();
                });
            }
        }
    }
};

window.SettingsHandler = SettingsHandler;
