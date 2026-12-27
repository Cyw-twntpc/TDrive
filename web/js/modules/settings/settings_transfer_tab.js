/**
 * @fileoverview Transfer tab settings helper for SettingsHandler, encapsulating
 * concurrency, speed-limit, realtime demand-throttling, cache stats, and maintenance actions.
 */
const SettingsTransferTab = {
    parseSpeedMbps(raw) {
        const parsed = parseFloat(raw);
        if (!Number.isFinite(parsed) || parsed <= 0) return 0;
        return Math.round(Math.min(1024, parsed) * 100) / 100;
    },

    parseRealtimeMbps(raw) {
        const parsed = parseFloat(raw);
        if (!Number.isFinite(parsed) || parsed <= 0) return 1.0;
        return Math.round(Math.max(0.1, Math.min(1024, parsed)) * 100) / 100;
    },

    parseIdleSeconds(raw) {
        const parsed = parseFloat(raw);
        if (!Number.isFinite(parsed) || parsed <= 0) return 3.0;
        return Math.round(Math.max(0.5, Math.min(30, parsed)) * 10) / 10;
    },

    /**
     * Queries backend diagnostics and updates the preview/thumbnail cache size label.
     */
    async refreshCacheStats(handler) {
        const valEl = document.getElementById('settings-cache-size-value');
        if (!valEl || typeof ApiService === 'undefined' || typeof ApiService.getSystemDiagnostics !== 'function') return;
        try {
            const res = await ApiService.getSystemDiagnostics();
            if (res && res.success) {
                handler._lastDiagnostics = res;
                const fmt = (n) => (typeof UIManager !== 'undefined' && typeof UIManager.formatBytes === 'function')
                    ? UIManager.formatBytes(Number(n || 0))
                    : `${Number(n || 0)} B`;
                const tpl = handler._t('help.diag_cache_sub', 'Previews {preview} · Thumbs {thumb}');
                valEl.textContent = tpl
                    .replace('{preview}', fmt(res.preview_cache_bytes))
                    .replace('{thumb}', fmt(res.thumb_cache_bytes));
            }
        } catch (err) {
            console.debug('Failed refreshing cache stats:', err);
        }
    },

    /**
     * Hydrates transfer, speed-limit, realtime-throttling, and cache-quota controls from settings.
     */
    applySettings(settings, handler) {
        const concurrencySelect = document.getElementById('concurrency-select');
        const cacheLimitSelect = document.getElementById('preview-cache-limit-select');
        const preventSleepToggle = document.getElementById('prevent-sleep-transfer-toggle');
        const autoFaststartToggle = document.getElementById('auto-faststart-upload-toggle');
        const speedLimitEnabledToggle = document.getElementById('speed-limit-enabled-toggle');
        const uploadSpeedInput = document.getElementById('upload-speed-limit-input');
        const downloadSpeedInput = document.getElementById('download-speed-limit-input');
        const realtimeThrottleToggle = document.getElementById('realtime-throttle-enabled-toggle');
        const realtimeThrottleMbpsInput = document.getElementById('realtime-throttle-mbps-input');
        const realtimeThrottleIdleInput = document.getElementById('realtime-throttle-idle-input');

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
        if (preventSleepToggle) {
            preventSleepToggle.checked = handler._boolVal(settings.preventSleepDuringTransfer, true);
        }
        if (autoFaststartToggle) {
            autoFaststartToggle.checked = handler._boolVal(settings.autoFaststartOnUpload, true);
        }
        if (speedLimitEnabledToggle) {
            speedLimitEnabledToggle.checked = handler._boolVal(settings.transferSpeedLimitEnabled, false);
        }
        if (uploadSpeedInput) {
            uploadSpeedInput.value = String(handler._parseSpeedMbps(settings.uploadSpeedLimitMbps));
        }
        if (downloadSpeedInput) {
            downloadSpeedInput.value = String(handler._parseSpeedMbps(settings.downloadSpeedLimitMbps));
        }
        if (realtimeThrottleToggle) {
            realtimeThrottleToggle.checked = handler._boolVal(settings.realtimeDemandThrottleEnabled, true);
        }
        if (realtimeThrottleMbpsInput) {
            realtimeThrottleMbpsInput.value = String(handler._parseRealtimeMbps(settings.realtimeDemandThrottleMbps));
        }
        if (realtimeThrottleIdleInput) {
            realtimeThrottleIdleInput.value = String(handler._parseIdleSeconds(settings.realtimeDemandIdleSeconds));
        }
    },

    /**
     * Persists transfer, speed-limit, realtime-throttling, and cache-quota values to the bridge.
     */
    saveSettings(handler) {
        if (!window.tdrive_bridge) return;
        const concurrencySelect = document.getElementById('concurrency-select');
        const cacheLimitSelect = document.getElementById('preview-cache-limit-select');
        const preventSleepToggle = document.getElementById('prevent-sleep-transfer-toggle');
        const autoFaststartToggle = document.getElementById('auto-faststart-upload-toggle');
        const speedLimitEnabledToggle = document.getElementById('speed-limit-enabled-toggle');
        const uploadSpeedInput = document.getElementById('upload-speed-limit-input');
        const downloadSpeedInput = document.getElementById('download-speed-limit-input');
        const realtimeThrottleToggle = document.getElementById('realtime-throttle-enabled-toggle');
        const realtimeThrottleMbpsInput = document.getElementById('realtime-throttle-mbps-input');
        const realtimeThrottleIdleInput = document.getElementById('realtime-throttle-idle-input');

        const concurrencyLimit = concurrencySelect
            ? Math.max(1, Math.min(10, parseInt(concurrencySelect.value, 10) || 3))
            : 3;

        if (concurrencySelect) {
            window.tdrive_bridge.save_setting('maxConcurrentTransfers', JSON.stringify(concurrencyLimit));
        }
        if (cacheLimitSelect) {
            const cacheGb = Math.max(1, Math.min(10, parseInt(cacheLimitSelect.value, 10) || 3));
            window.tdrive_bridge.save_setting('previewCacheLimitGb', JSON.stringify(cacheGb));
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
            const val = handler._parseSpeedMbps(uploadSpeedInput.value);
            uploadSpeedInput.value = String(val);
            window.tdrive_bridge.save_setting('uploadSpeedLimitMbps', JSON.stringify(val));
        }
        if (downloadSpeedInput) {
            const val = handler._parseSpeedMbps(downloadSpeedInput.value);
            downloadSpeedInput.value = String(val);
            window.tdrive_bridge.save_setting('downloadSpeedLimitMbps', JSON.stringify(val));
        }
        if (realtimeThrottleToggle) {
            window.tdrive_bridge.save_setting('realtimeDemandThrottleEnabled', JSON.stringify(Boolean(realtimeThrottleToggle.checked)));
        }
        if (realtimeThrottleMbpsInput) {
            const val = handler._parseRealtimeMbps(realtimeThrottleMbpsInput.value);
            realtimeThrottleMbpsInput.value = String(val);
            window.tdrive_bridge.save_setting('realtimeDemandThrottleMbps', JSON.stringify(val));
        }
        if (realtimeThrottleIdleInput) {
            const val = handler._parseIdleSeconds(realtimeThrottleIdleInput.value);
            realtimeThrottleIdleInput.value = String(val);
            window.tdrive_bridge.save_setting('realtimeDemandIdleSeconds', JSON.stringify(val));
        }
    },

    /**
     * Binds transfer tab controls and cache/sync/logs maintenance buttons.
     */
    setupEventListeners(handler) {
        document.getElementById('concurrency-select')?.addEventListener('change', (e) => {
            const limit = Math.max(1, Math.min(10, parseInt(e.target.value, 10) || 3));
            e.target.value = String(limit);
            if (window.tdrive_bridge) {
                window.tdrive_bridge.save_setting('maxConcurrentTransfers', JSON.stringify(limit));
            }
            handler._notifyAutosaved();
        });

        document.getElementById('preview-cache-limit-select')?.addEventListener('change', (e) => {
            const limitGb = Math.max(1, Math.min(10, parseInt(e.target.value, 10) || 3));
            e.target.value = String(limitGb);
            if (window.tdrive_bridge) {
                window.tdrive_bridge.save_setting('previewCacheLimitGb', JSON.stringify(limitGb));
            }
            handler._notifyAutosaved();
            setTimeout(() => handler.refreshCacheStats(), 150);
        });

        handler._bindSwitchSetting('prevent-sleep-transfer-toggle', 'preventSleepDuringTransfer');
        handler._bindSwitchSetting('auto-faststart-upload-toggle', 'autoFaststartOnUpload');
        handler._bindSwitchSetting('speed-limit-enabled-toggle', 'transferSpeedLimitEnabled', () => {
            handler._syncDependentToggleStates();
        });
        handler._bindSpeedLimitInput('upload-speed-limit-input', 'uploadSpeedLimitMbps');
        handler._bindSpeedLimitInput('download-speed-limit-input', 'downloadSpeedLimitMbps');
        handler._bindSwitchSetting('realtime-throttle-enabled-toggle', 'realtimeDemandThrottleEnabled', () => {
            handler._syncDependentToggleStates();
        });
        document.getElementById('realtime-throttle-mbps-input')?.addEventListener('change', (e) => {
            const val = handler._parseRealtimeMbps(e.target.value);
            e.target.value = String(val);
            handler.savePreference('realtimeDemandThrottleMbps', val);
            handler._notifyAutosaved();
        });
        document.getElementById('realtime-throttle-idle-input')?.addEventListener('change', (e) => {
            const val = handler._parseIdleSeconds(e.target.value);
            e.target.value = String(val);
            handler.savePreference('realtimeDemandIdleSeconds', val);
            handler._notifyAutosaved();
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
                    const msg = handler._t('help.diag_cache_cleared_toast', 'Cleared {count} cached entries ({size})')
                        .replace('{count}', String(res.cleared_entries || 0))
                        .replace('{size}', fmt(res.freed_bytes || 0));
                    ToastManager?.success?.(msg);
                    await handler.refreshCacheStats();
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
                    ToastManager?.success?.(handler._t('help.diag_sync_ok_toast', 'Cloud database synced'));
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
    },
};

window.SettingsTransferTab = SettingsTransferTab;
