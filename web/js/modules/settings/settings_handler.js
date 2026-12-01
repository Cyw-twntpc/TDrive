/**
 * @fileoverview Manages the application's settings panel, handling the loading,
 * saving, and application of user preferences to and from the backend bridge.
 */
const SettingsHandler = {
    _autosaveToastTimer: null,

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
        const logoImg = document.querySelector('.logo img');
        if (logoImg) {
            logoImg.setAttribute('src', normalizedTheme === 'dark' ? 'title_dark.png' : 'title.png');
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

            SettingsHandler.applyTheme(settings.theme || 'light');
            
            const pathDisplay = document.getElementById('default-download-path-display');
            const setPathBtn = document.getElementById('set-default-download-path-btn');
            const useDefaultToggle = document.getElementById('use-default-download-path-toggle');
            const langSelect = document.getElementById('language-select');
            const themeSelect = document.getElementById('theme-select');
            const concurrencySelect = document.getElementById('concurrency-select');
            const clipboardShareToggle = document.getElementById('auto-detect-clipboard-share-toggle');
            const autoUpdateToggle = document.getElementById('auto-check-updates-toggle');

            // Apply language state
            if (langSelect && window.i18n) {
                langSelect.value = settings.language || 'zh-TW';
            }

            if (themeSelect) {
                themeSelect.value = settings.theme === 'dark' ? 'dark' : 'light';
            }

            if (concurrencySelect) {
                const limit = Math.max(1, Math.min(10, parseInt(settings.maxConcurrentTransfers, 10) || 3));
                concurrencySelect.value = String(limit);
            }

            if (clipboardShareToggle) {
                const autoDetect = settings.autoDetectClipboardShare !== false && settings.autoDetectClipboardShare !== 'false';
                clipboardShareToggle.checked = autoDetect;
            }

            if (autoUpdateToggle) {
                const autoCheck = settings.autoCheckUpdates !== false && settings.autoCheckUpdates !== 'false';
                autoUpdateToggle.checked = autoCheck;
            }

            // Apply default download path state
            const useDefault = settings.useDefaultDownloadPath === true || settings.useDefaultDownloadPath === 'true';
            useDefaultToggle.checked = useDefault;
            
            const savedPath = settings.defaultDownloadPath;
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
            
            // Enable or disable the "Set Path" button based on the toggle.
            setPathBtn.disabled = !useDefault;
            pathDisplay.style.opacity = useDefault ? '1' : '0.5';

            // Apply persisted workspace preferences (viewMode, sorting, sidebar state)
            if (typeof AppState !== 'undefined') {
                const viewMode = settings.viewMode === 'grid' ? 'grid' : 'list';
                const validSortKeys = ['name', 'date', 'type', 'size'];
                const sortKey = validSortKeys.includes(settings.sortKey) ? settings.sortKey : 'name';
                const sortOrder = settings.sortOrder === 'desc' ? 'desc' : 'asc';
                const sidebarCollapsed = settings.sidebarCollapsed === true || settings.sidebarCollapsed === 'true';

                AppState.viewMode = viewMode;
                AppState.currentSort = { key: sortKey, order: sortOrder };
                AppState.sidebarCollapsed = sidebarCollapsed;

                const viewToggleBtn = document.getElementById('view-toggle-btn');
                const viewIcon = viewToggleBtn?.querySelector('i');
                if (viewToggleBtn && viewIcon) {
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
                }

                const contextSidebar = document.getElementById('context-sidebar');
                const sidebarExpandBtn = document.getElementById('sidebar-expand-btn');
                if (contextSidebar) {
                    contextSidebar.classList.toggle('collapsed', sidebarCollapsed);
                    sidebarExpandBtn?.classList.toggle('hidden', !sidebarCollapsed);
                }

                const hasContents = Boolean(
                    AppState.currentFolderContents &&
                    ((AppState.currentFolderContents.folders?.length || 0) > 0 || (AppState.currentFolderContents.files?.length || 0) > 0)
                );
                if (hasContents && typeof FileListHandler !== 'undefined' && typeof FileListHandler.sortAndRender === 'function') {
                    FileListHandler.sortAndRender(AppState);
                }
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
        const concurrencySelect = document.getElementById('concurrency-select');
        const clipboardShareToggle = document.getElementById('auto-detect-clipboard-share-toggle');
        const autoUpdateToggle = document.getElementById('auto-check-updates-toggle');
        const selectedTheme = themeSelect && themeSelect.value === 'dark' ? 'dark' : 'light';
        const concurrencyLimit = concurrencySelect
            ? Math.max(1, Math.min(10, parseInt(concurrencySelect.value, 10) || 3))
            : 3;

        // Save user settings to the backend bridge
        if (window.tdrive_bridge) {
            window.tdrive_bridge.save_setting('useDefaultDownloadPath', useDefaultToggle.checked.toString());
            if (themeSelect) {
                window.tdrive_bridge.save_setting('theme', JSON.stringify(selectedTheme));
            }
            if (concurrencySelect) {
                window.tdrive_bridge.save_setting('maxConcurrentTransfers', JSON.stringify(concurrencyLimit));
            }
            if (clipboardShareToggle) {
                window.tdrive_bridge.save_setting('autoDetectClipboardShare', JSON.stringify(Boolean(clipboardShareToggle.checked)));
            }
            if (autoUpdateToggle) {
                window.tdrive_bridge.save_setting('autoCheckUpdates', JSON.stringify(Boolean(autoUpdateToggle.checked)));
            }
        }

        SettingsHandler.applyTheme(selectedTheme);
        if (typeof ToastManager !== 'undefined' && typeof ToastManager.success === 'function') {
            ToastManager.success(window.t('ux.toast_settings_autosaved'), { duration: 1500 });
        } else {
            UIModals.showAlert(window.t('dialog.settings_saved'), window.t('dialog.settings_saved_msg'), 'btn-primary');
        }
        document.getElementById('settings-popover')?.classList.add('hidden');
    },

    /**
     * Sets up event listeners for all interactive elements within the settings popover.
     */
    setupEventListeners(options = {}) {
        document.getElementById('save-settings-btn')?.addEventListener('click', () => this.save());

        document.getElementById('set-default-download-path-btn').addEventListener('click', async () => {
            UIManager.toggleModal('blocking-overlay', true);
            try {
                const path = await ApiService.selectDirectory(window.t('dialog.select_default_dl'));
                if (path && window.tdrive_bridge) {
                    window.tdrive_bridge.save_setting('defaultDownloadPath', JSON.stringify(path));
                    await this.loadAndApply(); // Reload and display the new path
                    SettingsHandler._notifyAutosaved();
                }
            } finally {
                UIManager.toggleModal('blocking-overlay', false);
            }
        });
        
        document.getElementById('use-default-download-path-toggle').addEventListener('change', (e) => {
            const isUsingDefault = e.target.checked;
            document.getElementById('set-default-download-path-btn').disabled = !isUsingDefault;
            document.getElementById('default-download-path-display').style.opacity = isUsingDefault ? '1' : '0.5';
            if (window.tdrive_bridge) {
                window.tdrive_bridge.save_setting('useDefaultDownloadPath', isUsingDefault.toString());
            }
            SettingsHandler._notifyAutosaved();
        });

        const langSelect = document.getElementById('language-select');
        if (langSelect) {
            langSelect.addEventListener('change', async (e) => {
                if (window.i18n) {
                    await window.i18n.changeLanguage(e.target.value);
                    SettingsHandler._notifyAutosaved();
                }
            });
        }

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

        const quickThemeBtn = document.getElementById('theme-quick-toggle-btn');
        if (quickThemeBtn) {
            quickThemeBtn.addEventListener('click', () => {
                const currentTheme = document.documentElement.getAttribute('data-theme') === 'dark' ? 'dark' : 'light';
                const nextTheme = currentTheme === 'dark' ? 'light' : 'dark';
                if (window.tdrive_bridge) {
                    window.tdrive_bridge.save_setting('theme', JSON.stringify(nextTheme));
                }
                SettingsHandler.applyTheme(nextTheme);
                if (themeSelect) themeSelect.value = nextTheme;
            });
        }

        const concurrencySelect = document.getElementById('concurrency-select');
        if (concurrencySelect) {
            concurrencySelect.addEventListener('change', (e) => {
                const limit = Math.max(1, Math.min(10, parseInt(e.target.value, 10) || 3));
                e.target.value = String(limit);
                if (window.tdrive_bridge) {
                    window.tdrive_bridge.save_setting('maxConcurrentTransfers', JSON.stringify(limit));
                }
                SettingsHandler._notifyAutosaved();
            });
        }

        const clipboardShareToggle = document.getElementById('auto-detect-clipboard-share-toggle');
        if (clipboardShareToggle) {
            clipboardShareToggle.addEventListener('change', (e) => {
                if (window.tdrive_bridge) {
                    window.tdrive_bridge.save_setting('autoDetectClipboardShare', JSON.stringify(Boolean(e.target.checked)));
                }
                SettingsHandler._notifyAutosaved();
            });
        }

        const autoUpdateToggle = document.getElementById('auto-check-updates-toggle');
        if (autoUpdateToggle) {
            autoUpdateToggle.addEventListener('change', (e) => {
                if (window.tdrive_bridge) {
                    window.tdrive_bridge.save_setting('autoCheckUpdates', JSON.stringify(Boolean(e.target.checked)));
                }
                SettingsHandler._notifyAutosaved();
            });
        }

        document.getElementById('settings-btn')?.addEventListener('click', () => {
            if (typeof SystemManager !== 'undefined' && typeof SystemManager.refreshSettingsComponents === 'function') {
                SystemManager.refreshSettingsComponents();
            }
        });
        
        const restoreBtn = document.getElementById('restore-settings-btn');
        if (restoreBtn) {
            restoreBtn.addEventListener('click', () => {
                if (window.tdrive_bridge) {
                    window.tdrive_bridge.restore_default_settings();
                    SettingsHandler.applyTheme('light');
                    this.loadAndApply();
                    if (window.i18n) {
                        window.i18n.init().then(() => {
                            const langSelect = document.getElementById('language-select');
                            if (langSelect) langSelect.value = window.i18n.locale;
                        });
                    }
                    if (typeof ToastManager !== 'undefined' && typeof ToastManager.info === 'function') {
                        ToastManager.info(window.t('dialog.settings_restored_msg'));
                    } else {
                        UIModals.showAlert(window.t('dialog.settings_restored'), window.t('dialog.settings_restored_msg'), 'btn-primary');
                    }
                    document.getElementById('settings-popover')?.classList.add('hidden');
                }
            });
        }
        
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
