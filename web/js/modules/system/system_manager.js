/**
 * @fileoverview Core SystemManager orchestrating runtime vendor components, release notes,
 * and application updates by composing focused controller method bags.
 */
const SystemManager = {
    _initialized: false,
    _appVersion: '',
    _components: {},
    _ingestTools: { ytdlp: {}, deno: {} },
    _activeComponentModal: null,
    _activeComponentRetryFn: null,
    _componentBusy: false,
    _latestUpdateInfo: null,
    _lastNotifiedUpdateVersion: null,
    _updateCheckInFlight: false,
    _updateDownloading: false,
    _settingsRefreshPromise: null,
    _startupUpdateTimer: null,
    _periodicUpdateTimer: null,
    UPDATE_CHECK_INTERVAL_MS: 60 * 60 * 1000,

    _t(key, fallback = '') {
        if (typeof window.t === 'function') {
            const val = window.t(key);
            if (val && val !== key) return val;
        }
        return fallback;
    },

    _esc(val) {
        if (typeof UIManager !== 'undefined' && typeof UIManager.escapeHtml === 'function') {
            return UIManager.escapeHtml(String(val ?? ''));
        }
        return String(val ?? '')
            .replace(/&/g, '&amp;')
            .replace(/</g, '&lt;')
            .replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;')
            .replace(/'/g, '&#39;');
    },

    _fmtBytes(bytes) {
        if (typeof UIManager !== 'undefined' && typeof UIManager.formatBytes === 'function') {
            return UIManager.formatBytes(Number(bytes || 0));
        }
        const num = Number(bytes || 0);
        if (num >= 1024 * 1024 * 1024) return `${(num / (1024 * 1024 * 1024)).toFixed(2)} GB`;
        if (num >= 1024 * 1024) return `${(num / (1024 * 1024)).toFixed(1)} MB`;
        if (num >= 1024) return `${(num / 1024).toFixed(1)} KB`;
        return `${num} B`;
    },

    init() {
        if (SystemManager._initialized) return;
        SystemManager._initialized = true;

        SystemManager._bindDomEvents();
        SystemManager._bindBridgeSignals();
        SystemManager.refreshSettingsComponents();

        // Background version check ONLY (never auto-downloads); informs user when a newer release exists.
        SystemManager._startupUpdateTimer = setTimeout(() => {
            SystemManager._startupUpdateTimer = null;
            SystemManager._runStartupUpdateCheck();
        }, 2000);
        if (SystemManager._periodicUpdateTimer) {
            clearInterval(SystemManager._periodicUpdateTimer);
        }
        SystemManager._periodicUpdateTimer = setInterval(() => {
            SystemManager._runStartupUpdateCheck();
        }, SystemManager.UPDATE_CHECK_INTERVAL_MS);
    },

    _bindBridgeSignals() {
        const bridge = window.tdrive_bridge;
        if (!bridge || SystemManager._signalsBound) return;
        SystemManager._signalsBound = true;

        if (bridge.component_progress_updated && typeof bridge.component_progress_updated.connect === 'function') {
            bridge.component_progress_updated.connect((payload) => {
                if (!payload || !payload.component) return;
                SystemManager._applyLiveComponentProgress(payload);
            });
        }
    },

    _bindDomEvents() {
        document.getElementById('comp-dl-close-btn')?.addEventListener('click', () => SystemManager._handleComponentModalClose());
        document.getElementById('comp-dl-cancel-btn')?.addEventListener('click', () => SystemManager._handleComponentModalCancel());
        document.getElementById('comp-dl-retry-btn')?.addEventListener('click', () => SystemManager._retryComponentModal());
        const compDlModal = document.getElementById('component-download-modal');
        if (compDlModal && typeof UIManager !== 'undefined' && typeof UIManager.bindBackdropClose === 'function') {
            UIManager.bindBackdropClose(compDlModal, () => SystemManager._handleComponentModalClose(), { stopPropagation: true });
        }

        document.getElementById('check-updates-btn')?.addEventListener('click', () => SystemManager.checkForUpdates(true));
        document.getElementById('settings-open-update-btn')?.addEventListener('click', () => {
            if (SystemManager._latestUpdateInfo) {
                document.getElementById('settings-popover')?.classList.add('hidden');
                SystemManager.openUpdateModal(SystemManager._latestUpdateInfo);
            }
        });

        document.getElementById('update-modal-close-btn')?.addEventListener('click', () => SystemManager.closeUpdateModal());
        document.getElementById('update-later-btn')?.addEventListener('click', () => SystemManager.closeUpdateModal());
        const updateModal = document.getElementById('app-update-modal');
        if (updateModal && typeof UIManager !== 'undefined' && typeof UIManager.bindBackdropClose === 'function') {
            UIManager.bindBackdropClose(updateModal, () => SystemManager.closeUpdateModal(), { stopPropagation: true });
        }
        document.getElementById('update-skip-btn')?.addEventListener('click', () => SystemManager._handleSkipVersion());
        document.getElementById('update-download-btn')?.addEventListener('click', () => SystemManager._handleStartUpdateDownload());
        document.getElementById('update-cancel-dl-btn')?.addEventListener('click', () => SystemManager._handleCancelUpdateDownload());
        document.getElementById('update-install-btn')?.addEventListener('click', () => SystemManager._handleInstallUpdate());
        document.getElementById('update-open-release-btn')?.addEventListener('click', () => {
            const url = SystemManager._latestUpdateInfo?.release_url;
            if (url && typeof ApiService.openExternalUrl === 'function') {
                ApiService.openExternalUrl(url);
            }
        });
        document.getElementById('update-release-notes')?.addEventListener('click', (e) => {
            const link = e.target?.closest?.('a[data-external-url]');
            if (!link) return;
            e.preventDefault();
            const url = link.getAttribute('data-external-url');
            if (url && typeof ApiService?.openExternalUrl === 'function') {
                ApiService.openExternalUrl(url);
            }
        });
    },

    refreshOnLanguageChange() {
        SystemManager.renderSettingsComponents();
        if (typeof SystemManager._renderIngestTools === 'function') {
            SystemManager._renderIngestTools(SystemManager._ingestTools);
        }
        if (SystemManager._latestUpdateInfo) {
            SystemManager._updateSettingsUpdateUI(SystemManager._latestUpdateInfo);
        }
    },
};

if (typeof SystemReleaseNotesRenderer !== 'undefined') {
    Object.assign(SystemManager, SystemReleaseNotesRenderer);
}
if (typeof SystemComponentController !== 'undefined') {
    Object.assign(SystemManager, SystemComponentController);
}
if (typeof SystemUpdateController !== 'undefined') {
    Object.assign(SystemManager, SystemUpdateController);
}
