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
    _dbEncryptionHighlightTimer: null,
    _dbEncryptionState: {
        enabled: false,
        locked: false,
        modalMode: 'enable',
        submitting: false,
    },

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
        return SettingsTransferTab.parseSpeedMbps(raw);
    },

    _parseRealtimeMbps(raw) {
        return SettingsTransferTab.parseRealtimeMbps(raw);
    },

    _parseIdleSeconds(raw) {
        return SettingsTransferTab.parseIdleSeconds(raw);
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

        if (target === 'system') {
            SettingsHandler.refreshDbEncryptionStatus();
        } else if (target === 'transfers') {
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

    async refreshDbEncryptionStatus() {
        if (typeof ApiService === 'undefined' || typeof ApiService.getDbEncryptionStatus !== 'function') return;
        try {
            const status = await ApiService.getDbEncryptionStatus();
            if (!status || status.success === false) return;
            SettingsHandler._dbEncryptionState.enabled = Boolean(status.enabled);
            SettingsHandler._dbEncryptionState.locked = Boolean(status.locked);
            SettingsHandler._renderDbEncryptionStatus();
        } catch (err) {
            console.warn('Failed to load DB encryption status:', err);
        }
    },

    _renderDbEncryptionStatus() {
        const { enabled, locked } = SettingsHandler._dbEncryptionState;
        const badge = document.getElementById('db-encryption-status-badge');
        if (badge) {
            badge.classList.toggle('badge-gpu', enabled);
            badge.textContent = enabled
                ? SettingsHandler._t('dialog.settings_db_encryption_status_enabled', 'Enabled')
                : SettingsHandler._t('dialog.settings_db_encryption_status_disabled', 'Disabled');
        }
        const toggle = document.getElementById('db-encryption-toggle');
        if (toggle) {
            toggle.checked = enabled;
            toggle.disabled = locked;
        }
        const changeBtn = document.getElementById('db-encryption-change-btn');
        if (changeBtn) {
            changeBtn.textContent = enabled
                ? SettingsHandler._t('dialog.db_encryption_change_btn', 'Change Password')
                : SettingsHandler._t('dialog.db_encryption_set_btn', 'Set Password');
            changeBtn.disabled = locked;
        }
        SettingsHandler._syncSwitchVisuals();
    },

    _applyDbEncryptionModalCopy(mode) {
        const titleEl = document.getElementById('db-encryption-modal-title');
        const submitBtn = document.getElementById('db-encryption-modal-submit-btn');
        const warningEl = document.getElementById('db-encryption-warning-text');
        if (mode === 'disable') {
            if (titleEl) titleEl.textContent = SettingsHandler._t('dialog.db_encryption_modal_title_disable', 'Disable Database Encryption');
            if (submitBtn) submitBtn.textContent = SettingsHandler._t('dialog.db_encryption_btn_disable', 'Disable Encryption');
            if (warningEl) warningEl.textContent = SettingsHandler._t('dialog.db_encryption_disable_warning', '');
        } else if (mode === 'change') {
            if (titleEl) titleEl.textContent = SettingsHandler._t('dialog.db_encryption_modal_title_change', 'Change Database Password');
            if (submitBtn) submitBtn.textContent = SettingsHandler._t('dialog.db_encryption_btn_change', 'Change Password');
            if (warningEl) warningEl.textContent = SettingsHandler._t('dialog.db_encryption_warning', '');
        } else {
            if (titleEl) titleEl.textContent = SettingsHandler._t('dialog.db_encryption_modal_title_set', 'Enable Database Encryption');
            if (submitBtn) submitBtn.textContent = SettingsHandler._t('dialog.db_encryption_btn_enable', 'Enable Encryption');
            if (warningEl) warningEl.textContent = SettingsHandler._t('dialog.db_encryption_warning', '');
        }
    },

    _clearDbEncryptionInputs() {
        ['db-encryption-current-password', 'db-encryption-new-password', 'db-encryption-confirm-password'].forEach((id) => {
            const el = document.getElementById(id);
            if (el) {
                el.value = '';
                el.classList.remove('input-error');
            }
        });
    },

    _setDbEncryptionModalError(errorCode) {
        const errEl = document.getElementById('db-encryption-modal-error');
        if (!errEl) return;
        if (!errorCode) {
            errEl.textContent = '';
            errEl.classList.add('hidden');
            return;
        }
        const key = `errors.${errorCode}`;
        const translated = typeof window.t === 'function' ? window.t(key) : '';
        errEl.textContent = translated && translated !== key
            ? translated
            : SettingsHandler._t('errors.UNKNOWN', 'An unknown error occurred.');
        errEl.classList.remove('hidden');
    },

    openDbEncryptionModal(mode) {
        const enabled = SettingsHandler._dbEncryptionState.enabled;
        let resolvedMode = mode;
        if (!['enable', 'change', 'disable'].includes(resolvedMode)) {
            resolvedMode = enabled ? 'change' : 'enable';
        }
        if (resolvedMode === 'enable' && enabled) resolvedMode = 'change';
        if (resolvedMode !== 'enable' && !enabled) resolvedMode = 'enable';

        const modal = document.getElementById('db-encryption-config-modal');
        if (!modal) return;
        SettingsHandler._dbEncryptionState.modalMode = resolvedMode;
        SettingsHandler._applyDbEncryptionModalCopy(resolvedMode);

        const showCurrent = resolvedMode === 'change' || resolvedMode === 'disable';
        const showNew = resolvedMode === 'enable' || resolvedMode === 'change';
        document.getElementById('db-encryption-current-password-group')?.classList.toggle('hidden', !showCurrent);
        document.getElementById('db-encryption-new-password-group')?.classList.toggle('hidden', !showNew);
        document.getElementById('db-encryption-confirm-password-group')?.classList.toggle('hidden', !showNew);
        SettingsHandler._clearDbEncryptionInputs();
        SettingsHandler._setDbEncryptionModalError(null);
        modal.classList.remove('hidden');
        const focusEl = document.getElementById(showCurrent ? 'db-encryption-current-password' : 'db-encryption-new-password');
        focusEl?.focus();
    },

    _closeDbEncryptionModal() {
        const modal = document.getElementById('db-encryption-config-modal');
        modal?.classList.add('hidden');
        SettingsHandler._clearDbEncryptionInputs();
        SettingsHandler._setDbEncryptionModalError(null);
        SettingsHandler._dbEncryptionState.submitting = false;
        SettingsHandler._renderDbEncryptionStatus();
    },

    async _submitDbEncryptionModal() {
        if (SettingsHandler._dbEncryptionState.submitting) return;
        const mode = SettingsHandler._dbEncryptionState.modalMode || 'enable';
        const enabled = mode !== 'disable';
        const currentPassword = document.getElementById('db-encryption-current-password')?.value || '';
        const newPassword = document.getElementById('db-encryption-new-password')?.value || '';
        const confirmPassword = document.getElementById('db-encryption-confirm-password')?.value || '';

        SettingsHandler._setDbEncryptionModalError(null);
        if (mode !== 'enable' && !currentPassword) {
            SettingsHandler._setDbEncryptionModalError('DB_PASSWORD_INVALID');
            return;
        }
        if (enabled) {
            if (newPassword.length < 6 || newPassword.trim() === '') {
                SettingsHandler._setDbEncryptionModalError('DB_PASSWORD_TOO_SHORT');
                return;
            }
            if (newPassword !== confirmPassword) {
                SettingsHandler._setDbEncryptionModalError('DB_PASSWORD_MISMATCH');
                return;
            }
        }
        if (typeof ApiService === 'undefined' || typeof ApiService.updateDbEncryptionPassword !== 'function') return;

        SettingsHandler._dbEncryptionState.submitting = true;
        const submitBtn = document.getElementById('db-encryption-modal-submit-btn');
        if (submitBtn) submitBtn.disabled = true;
        try {
            const res = await ApiService.updateDbEncryptionPassword(
                enabled,
                enabled ? newPassword : '',
                currentPassword
            );
            if (res && res.success) {
                SettingsHandler._dbEncryptionState.enabled = Boolean(res.enabled);
                SettingsHandler._closeDbEncryptionModal();
                SettingsHandler._renderDbEncryptionStatus();
                if (typeof ToastManager !== 'undefined' && typeof ToastManager.success === 'function') {
                    ToastManager.success(
                        SettingsHandler._t('dialog.db_encryption_success', 'Database encryption settings updated.'),
                        { duration: 2000 }
                    );
                }
                return;
            }
            SettingsHandler._setDbEncryptionModalError((res && res.error_code) || 'INTERNAL_ERROR');
        } catch (err) {
            console.error('Failed updating DB encryption password:', err);
            SettingsHandler._setDbEncryptionModalError('INTERNAL_ERROR');
        } finally {
            SettingsHandler._dbEncryptionState.submitting = false;
            if (submitBtn) submitBtn.disabled = false;
            SettingsHandler._clearDbEncryptionInputs();
        }
    },

    openToSecuritySetting() {
        const popover = document.getElementById('settings-popover');
        if (popover && popover.classList) {
            popover.classList.remove('hidden');
        }
        SettingsHandler.switchTab('system');
        SettingsHandler.refreshDbEncryptionStatus();
        const row = document.getElementById('db-encryption-setting-row');
        if (row) {
            if (typeof row.scrollIntoView === 'function') {
                row.scrollIntoView({ behavior: 'smooth', block: 'center' });
            }
            if (row.classList) {
                row.classList.remove('setting-highlight-pulse');
                void row.offsetHeight;
                row.classList.add('setting-highlight-pulse');
                clearTimeout(SettingsHandler._dbEncryptionHighlightTimer);
                SettingsHandler._dbEncryptionHighlightTimer = setTimeout(() => {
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
        return SettingsTransferTab.refreshCacheStats(SettingsHandler);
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
            const settings = await ApiService.getSettings();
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
            SettingsTransferTab.applySettings(settings, SettingsHandler);
            SettingsIngestTab.applySettings(settings, SettingsHandler);
            SettingsHandler._syncDependentToggleStates();

            const useDefault = SettingsHandler._boolVal(settings.useDefaultDownloadPath, false);
            if (useDefaultToggle) useDefaultToggle.checked = useDefault;
            SettingsHandler._syncSwitchVisuals();
            SettingsHandler._syncSelectVisuals();
            await SettingsHandler.refreshDbEncryptionStatus();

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
        const clipboardShareToggle = document.getElementById('auto-detect-clipboard-share-toggle');
        const autoUpdateToggle = document.getElementById('auto-check-updates-toggle');
        const minimizeToTrayToggle = document.getElementById('minimize-to-tray-toggle');
        const trayNotifyToggle = document.getElementById('tray-notify-toggle');
        const confirmExitToggle = document.getElementById('confirm-exit-active-toggle');
        const autoPauseVideoToggle = document.getElementById('auto-pause-video-toggle');
        const autoPauseAudioToggle = document.getElementById('auto-pause-audio-toggle');
        const autoStartToggle = document.getElementById('auto-start-on-boot-toggle');
        const startMinBootToggle = document.getElementById('start-minimized-boot-toggle');

        const selectedTheme = themeSelect && themeSelect.value === 'dark' ? 'dark' : 'light';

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
            SettingsTransferTab.saveSettings(SettingsHandler);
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
            SettingsHandler.refreshDbEncryptionStatus();
            const encModal = document.getElementById('db-encryption-config-modal');
            if (encModal && !encModal.classList.contains('hidden')) {
                SettingsHandler._applyDbEncryptionModalCopy(SettingsHandler._dbEncryptionState.modalMode || 'enable');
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

        SettingsTransferTab.setupEventListeners(SettingsHandler);
        SettingsIngestTab.setupEventListeners(SettingsHandler);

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
        document.getElementById('db-encryption-toggle')?.addEventListener('change', (e) => {
            const toggleEl = e.target;
            const nextEnabled = Boolean(toggleEl.checked);
            // Keep visual state synced to backend until the user confirms in the modal.
            toggleEl.checked = SettingsHandler._dbEncryptionState.enabled;
            SettingsHandler._syncSwitchVisuals();
            SettingsHandler.openDbEncryptionModal(nextEnabled ? 'enable' : 'disable');
        });
        document.getElementById('db-encryption-change-btn')?.addEventListener('click', () => {
            SettingsHandler.openDbEncryptionModal(SettingsHandler._dbEncryptionState.enabled ? 'change' : 'enable');
        });
        document.getElementById('db-encryption-modal-close-btn')?.addEventListener('click', (e) => {
            if (e && typeof e.stopPropagation === 'function') e.stopPropagation();
            SettingsHandler._closeDbEncryptionModal();
        });
        document.getElementById('db-encryption-modal-cancel-btn')?.addEventListener('click', (e) => {
            if (e && typeof e.stopPropagation === 'function') e.stopPropagation();
            SettingsHandler._closeDbEncryptionModal();
        });
        document.getElementById('db-encryption-modal-submit-btn')?.addEventListener('click', () => {
            SettingsHandler._submitDbEncryptionModal();
        });
        const encConfigModal = document.getElementById('db-encryption-config-modal');
        if (encConfigModal && typeof UIManager !== 'undefined' && typeof UIManager.bindBackdropClose === 'function') {
            UIManager.bindBackdropClose(encConfigModal, () => {
                SettingsHandler._closeDbEncryptionModal();
            }, { stopPropagation: true });
        } else {
            encConfigModal?.addEventListener('click', (e) => {
                if (e.target && e.target.id === 'db-encryption-config-modal') {
                    if (typeof e.stopPropagation === 'function') e.stopPropagation();
                    SettingsHandler._closeDbEncryptionModal();
                }
            });
        }
        ['db-encryption-current-password', 'db-encryption-new-password', 'db-encryption-confirm-password'].forEach((id) => {
            document.getElementById(id)?.addEventListener('keydown', (e) => {
                if (e.key === 'Enter') {
                    e.preventDefault();
                    SettingsHandler._submitDbEncryptionModal();
                }
            });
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
                if (e.key !== 'Escape') return;
                const encModal = document.getElementById('db-encryption-config-modal');
                if (encModal && !encModal.classList.contains('hidden')) {
                    e.preventDefault();
                    e.stopPropagation();
                    SettingsHandler._closeDbEncryptionModal();
                    return;
                }
                if (SettingsHandler._openSelectEl) {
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
            if (typeof ApiService !== 'undefined' && typeof ApiService.getSettings === 'function') {
                try {
                    const parsed = await ApiService.getSettings();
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
