/**
 * @fileoverview Manages runtime vendor component downloads (VLC, LibreOffice) with
 * resumable SHA-256 verification and user-controlled application version updates.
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
    _updateDownloading: false,
    _settingsRefreshPromise: null,
    _startupUpdateTimer: null,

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

    _componentMeta(name) {
        if (name === 'vlc') {
            return {
                title: SystemManager._t('components.vlc_name', 'VLC Media Engine'),
                desc: SystemManager._t('components.vlc_desc', 'Required for video and audio streaming playback.'),
                icon: 'fas fa-play-circle',
            };
        }
        if (name === 'ffmpeg') {
            return {
                title: SystemManager._t('components.ffmpeg_name', 'FFmpeg Muxing Engine'),
                desc: SystemManager._t('components.ffmpeg_desc', 'Required for lossless audio/video container packaging (LGPL).'),
                icon: 'fas fa-film',
            };
        }
        return {
            title: SystemManager._t('components.libreoffice_name', 'LibreOffice Document Engine'),
            desc: SystemManager._t('components.libreoffice_desc', 'Required for converting Word, Excel, and PowerPoint previews.'),
            icon: 'fas fa-file-word',
        };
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
        // Component download modal buttons
        document.getElementById('comp-dl-close-btn')?.addEventListener('click', () => SystemManager._handleComponentModalClose());
        document.getElementById('comp-dl-cancel-btn')?.addEventListener('click', () => SystemManager._handleComponentModalCancel());
        document.getElementById('comp-dl-retry-btn')?.addEventListener('click', () => SystemManager._retryComponentModal());

        // Settings update check button
        document.getElementById('check-updates-btn')?.addEventListener('click', () => SystemManager.checkForUpdates(true));
        document.getElementById('settings-open-update-btn')?.addEventListener('click', () => {
            if (SystemManager._latestUpdateInfo) {
                document.getElementById('settings-popover')?.classList.add('hidden');
                SystemManager.openUpdateModal(SystemManager._latestUpdateInfo);
            }
        });

        // App update modal buttons
        document.getElementById('update-modal-close-btn')?.addEventListener('click', () => SystemManager.closeUpdateModal());
        document.getElementById('update-later-btn')?.addEventListener('click', () => SystemManager.closeUpdateModal());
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

    async _runStartupUpdateCheck() {
        try {
            if (typeof ApiService?.getSettings !== 'function') return;
            const settings = await ApiService.getSettings();
            const enabled = settings.autoCheckUpdates !== false && settings.autoCheckUpdates !== 'false';
            if (!enabled) return;
            await SystemManager.checkForUpdates(false);
        } catch (err) {
            console.debug('Startup update check skipped:', err);
        }
    },

    async refreshSettingsComponents() {
        if (SystemManager._settingsRefreshPromise) {
            return SystemManager._settingsRefreshPromise;
        }
        SystemManager._settingsRefreshPromise = (async () => {
            try {
                if (typeof ApiService?.getComponentsStatus !== 'function') return;
                const res = await ApiService.getComponentsStatus();
                if (res && res.success) {
                    SystemManager._appVersion = res.app_version || SystemManager._appVersion;
                    SystemManager._components = res.components || {};
                    SystemManager.renderSettingsVersion();
                    SystemManager.renderSettingsComponents();
                }
                if (typeof ApiService?.getIngestToolsStatus === 'function') {
                    const toolsRes = await ApiService.getIngestToolsStatus();
                    if (toolsRes && toolsRes.success) {
                        SystemManager._ingestTools = {
                            ...toolsRes,
                            ytdlp: { ...(toolsRes.ytdlp || {}) },
                            deno: { ...(toolsRes.deno || {}) },
                        };
                        SystemManager._renderIngestTools(SystemManager._ingestTools);
                    }
                }
            } catch (err) {
                console.error('Failed to query runtime components status:', err);
            } finally {
                SystemManager._settingsRefreshPromise = null;
            }
        })();
        return SystemManager._settingsRefreshPromise;
    },

    renderSettingsVersion() {
        const verEl = document.getElementById('settings-app-version');
        if (verEl && SystemManager._appVersion) {
            verEl.textContent = `v${SystemManager._appVersion}`;
        }
    },

    _applyLiveComponentProgress(payload) {
        const name = payload.component;
        if (name === 'yt-dlp' || name === 'deno') {
            const key = name === 'yt-dlp' ? 'ytdlp' : 'deno';
            const existing = (SystemManager._ingestTools && SystemManager._ingestTools[key]) || {};
            const nextStatus = payload.status || existing.status || 'downloading';
            SystemManager._ingestTools = {
                ...(SystemManager._ingestTools || {}),
                [key]: {
                    ...existing,
                    status: nextStatus,
                    progress: Number(payload.progress ?? existing.progress ?? 0),
                    downloaded_bytes: Number(payload.downloaded_bytes ?? existing.downloaded_bytes ?? 0),
                    total_bytes: Number(payload.total_bytes ?? existing.total_bytes ?? 0),
                    speed_bps: Number(payload.speed_bps ?? 0),
                    installed: nextStatus === 'installed' ? true : Boolean(existing.installed),
                    version: payload.version || existing.version || '',
                    error_code: payload.error_code || '',
                },
            };
            SystemManager._renderIngestTools(SystemManager._ingestTools);
            if ((nextStatus === 'installed' || nextStatus === 'error') && typeof ApiService?.getIngestToolsStatus === 'function') {
                ApiService.getIngestToolsStatus().then((refreshed) => {
                    if (refreshed && refreshed.success) {
                        SystemManager._ingestTools = {
                            ...refreshed,
                            ytdlp: { ...(refreshed.ytdlp || {}) },
                            deno: { ...(refreshed.deno || {}) },
                        };
                        SystemManager._renderIngestTools(SystemManager._ingestTools);
                    }
                }).catch(() => {});
            }
        } else {
            const existing = SystemManager._components[name] || { id: name };
            const nextStatus = payload.status || existing.status;
            SystemManager._components[name] = {
                ...existing,
                status: nextStatus,
                progress: Number(payload.progress ?? existing.progress ?? 0),
                downloaded_bytes: Number(payload.downloaded_bytes ?? existing.downloaded_bytes ?? 0),
                total_bytes: Number(payload.total_bytes ?? existing.total_bytes ?? 0),
                speed_bps: Number(payload.speed_bps ?? 0),
                resumable: Boolean(payload.resumable),
                installed: nextStatus === 'installed' ? true : Boolean(existing.installed),
                error_code: payload.error_code || '',
            };
            SystemManager.renderSettingsComponents();

            if (SystemManager._activeComponentModal === name) {
                SystemManager._renderComponentModalProgress(payload);
            }
        }

        if (typeof HelpCenter !== 'undefined' && typeof HelpCenter.applyLiveComponentProgress === 'function') {
            HelpCenter.applyLiveComponentProgress(payload);
        }
    },

    _formatLiveTransferHint(info, status) {
        if (status !== 'downloading') return '';
        const dlBytes = Number(info?.downloaded_bytes || 0);
        const totBytes = Number(info?.total_bytes || 0);
        const speedBps = Number(info?.speed_bps || 0);
        if (dlBytes <= 0 && totBytes <= 0) return '';
        const parts = [`${SystemManager._fmtBytes(dlBytes)}${totBytes > 0 ? ` / ${SystemManager._fmtBytes(totBytes)}` : ''}`];
        if (speedBps > 0) parts.push(`${SystemManager._fmtBytes(speedBps)}/s`);
        return parts.join(' · ');
    },

    renderSettingsComponents() {
        const container = document.getElementById('settings-components-list');
        if (!container) return;

        const order = ['vlc', 'LibreOffice', 'ffmpeg'];
        const html = order.map((name) => {
            const meta = SystemManager._componentMeta(name);
            const info = SystemManager._components[name] || { id: name, installed: false, status: 'missing', approx_size_bytes: 0 };
            const status = info.status || (info.installed ? 'installed' : 'missing');
            const isBusy = ['downloading', 'verifying', 'extracting'].includes(status);
            const pct = Math.max(0, Math.min(100, Math.round(Number(info.progress || 0))));

            let pillClass = 'is-warn';
            let pillText = SystemManager._t('components.status_missing', 'Not Installed');
            if (info.installed && !isBusy) {
                pillClass = 'is-ok';
                pillText = SystemManager._t('components.status_installed', 'Installed');
            } else if (status === 'downloading') {
                pillClass = 'is-info';
                pillText = `${SystemManager._t('components.status_downloading', 'Downloading')} ${pct}%`;
            } else if (status === 'verifying') {
                pillClass = 'is-info';
                pillText = SystemManager._t('components.status_verifying', 'Verifying SHA-256...');
            } else if (status === 'extracting') {
                pillClass = 'is-info';
                pillText = SystemManager._t('components.status_extracting', 'Extracting...');
            } else if (info.resumable) {
                pillClass = 'is-warn';
                pillText = `${SystemManager._t('components.status_paused', 'Paused')} ${pct}%`;
            }

            const sizeHint = info.approx_size_bytes ? `~${SystemManager._fmtBytes(info.approx_size_bytes)}` : '';
            const liveHint = isBusy ? SystemManager._formatLiveTransferHint(info, status) : '';
            const actionBtn = isBusy
                ? `<button type="button" class="btn btn-secondary settings-comp-btn" data-comp-cancel="${SystemManager._esc(name)}">${SystemManager._esc(SystemManager._t('dialog.btn_cancel', 'Cancel'))}</button>`
                : (info.installed
                    ? `<button type="button" class="btn btn-secondary settings-comp-btn" data-comp-reinstall="${SystemManager._esc(name)}">${SystemManager._esc(SystemManager._t('components.btn_reinstall', 'Reinstall'))}</button>`
                    : `<button type="button" class="btn settings-comp-btn" data-comp-download="${SystemManager._esc(name)}">${SystemManager._esc(info.resumable ? SystemManager._t('components.btn_resume', 'Resume') : SystemManager._t('components.btn_download', 'Download'))}</button>`);

            return `
                <div class="settings-component-row">
                    <div class="settings-component-info">
                        <div class="settings-component-title">
                            <i class="${meta.icon}"></i>
                            <span>${SystemManager._esc(meta.title)}</span>
                            <span class="component-status-pill ${pillClass}">${SystemManager._esc(pillText)}</span>
                        </div>
                        <div class="settings-component-sub">${SystemManager._esc(meta.desc)} ${sizeHint ? `(${SystemManager._esc(sizeHint)})` : ''}${liveHint ? ` · <span class="tabular">${SystemManager._esc(liveHint)}</span>` : ''}</div>
                        ${(isBusy || info.resumable) ? `
                            <div class="system-progress-track compact">
                                <div class="system-progress-fill" style="width:${pct}%"></div>
                            </div>
                        ` : ''}
                    </div>
                    <div class="settings-component-actions">${actionBtn}</div>
                </div>
            `;
        }).join('');

        container.innerHTML = html;

        container.querySelectorAll('[data-comp-download]').forEach((btn) => {
            btn.addEventListener('click', () => {
                const name = btn.dataset.compDownload;
                document.getElementById('settings-popover')?.classList.add('hidden');
                SystemManager.ensureComponentAndRetry(name, null, { reinstall: false });
            });
        });
        container.querySelectorAll('[data-comp-reinstall]').forEach((btn) => {
            btn.addEventListener('click', () => {
                const name = btn.dataset.compReinstall;
                document.getElementById('settings-popover')?.classList.add('hidden');
                SystemManager.ensureComponentAndRetry(name, null, { reinstall: true });
            });
        });
        container.querySelectorAll('[data-comp-cancel]').forEach((btn) => {
            btn.addEventListener('click', () => {
                ApiService.cancelComponentDownload(btn.dataset.compCancel);
            });
        });
    },

    _renderIngestTools(toolsRes) {
        const container = document.getElementById('settings-ingest-tools-list');
        if (!container) return;
        const ytdlp = toolsRes?.ytdlp || {};
        const deno = toolsRes?.deno || {};
        const installed = Boolean(ytdlp.installed);
        const denoInstalled = Boolean(deno.installed);
        const ytStatus = ytdlp.status || (installed ? 'installed' : 'missing');
        const denoStatus = deno.status || (denoInstalled ? 'installed' : 'missing');
        const ytBusy = ['downloading', 'verifying', 'extracting'].includes(ytStatus);
        const denoBusy = ['downloading', 'verifying', 'extracting'].includes(denoStatus);
        const anyBusy = ytBusy || denoBusy;

        const ytPct = Math.max(0, Math.min(100, Math.round(Number(ytdlp.progress || 0))));
        const denoPct = Math.max(0, Math.min(100, Math.round(Number(deno.progress || 0))));
        const verText = ytdlp.version ? `v${ytdlp.version}` : '';

        let pillClass = installed ? 'is-ok' : 'is-warn';
        let pillText = installed
            ? `${SystemManager._t('components.status_installed', 'Installed')} ${verText}`.trim()
            : SystemManager._t('components.status_missing', 'Not Installed');
        if (ytStatus === 'downloading') {
            pillClass = 'is-info';
            pillText = `${SystemManager._t('components.status_downloading', 'Downloading')} ${ytPct}%`;
        } else if (ytStatus === 'verifying') {
            pillClass = 'is-info';
            pillText = SystemManager._t('components.status_verifying', 'Verifying SHA-256...');
        } else if (ytStatus === 'extracting') {
            pillClass = 'is-info';
            pillText = SystemManager._t('components.status_extracting', 'Extracting...');
        }

        let denoClass = denoInstalled ? 'is-ok' : 'is-warn';
        let denoText = denoInstalled
            ? SystemManager._t('components.deno_ready', 'Deno Ready')
            : SystemManager._t('components.deno_missing', 'Deno Missing');
        if (denoStatus === 'downloading') {
            denoClass = 'is-info';
            denoText = `Deno ${SystemManager._t('components.status_downloading', 'Downloading')} ${denoPct}%`;
        } else if (denoStatus === 'verifying') {
            denoClass = 'is-info';
            denoText = `Deno · ${SystemManager._t('components.status_verifying', 'Verifying SHA-256...')}`;
        } else if (denoStatus === 'extracting') {
            denoClass = 'is-info';
            denoText = `Deno · ${SystemManager._t('components.status_extracting', 'Extracting...')}`;
        }

        const activeInfo = ytBusy ? ytdlp : (denoBusy ? deno : null);
        const activePct = ytBusy ? ytPct : denoPct;
        const liveHint = activeInfo ? SystemManager._formatLiveTransferHint(activeInfo, activeInfo.status) : '';

        const btnText = installed
            ? SystemManager._t('components.btn_update_ytdlp', 'Check / Update')
            : SystemManager._t('components.btn_download', 'Download');
        container.innerHTML = `
            <div class="settings-component-row">
                <div class="settings-component-info">
                    <div class="settings-component-title">
                        <i class="fas fa-cloud-download-alt"></i>
                        <span>${SystemManager._esc(SystemManager._t('components.ytdlp_name', 'yt-dlp Extraction Engine'))}</span>
                        <span class="component-status-pill ${pillClass}">${SystemManager._esc(pillText)}</span>
                        <span class="component-status-pill ${denoClass}">${SystemManager._esc(denoText)}</span>
                    </div>
                    <div class="settings-component-sub">${SystemManager._esc(SystemManager._t('components.ytdlp_desc', 'Web media parser paired with Deno runtime.'))}${liveHint ? ` · <span class="tabular">${SystemManager._esc(liveHint)}</span>` : ''}</div>
                    ${anyBusy ? `
                        <div class="system-progress-track compact">
                            <div class="system-progress-fill" style="width:${activePct}%"></div>
                        </div>
                    ` : ''}
                </div>
                <div class="settings-component-actions">
                    <button type="button" id="settings-update-ytdlp-btn" class="btn ${installed ? 'btn-secondary' : ''} settings-comp-btn" ${anyBusy ? 'disabled' : ''}>${SystemManager._esc(btnText)}</button>
                </div>
            </div>
        `;
        document.getElementById('settings-update-ytdlp-btn')?.addEventListener('click', async (e) => {
            const btn = e.currentTarget;
            btn.disabled = true;
            try {
                const upd = await ApiService.updateYtDlp(true);
                if (upd && upd.success) {
                    const refreshed = await ApiService.getIngestToolsStatus();
                    if (refreshed && refreshed.success) {
                        SystemManager._ingestTools = {
                            ...refreshed,
                            ytdlp: { ...(refreshed.ytdlp || {}) },
                            deno: { ...(refreshed.deno || {}) },
                        };
                        SystemManager._renderIngestTools(SystemManager._ingestTools);
                    }
                } else {
                    UIManager?.handleBackendError?.(upd);
                }
            } finally {
                const curBtn = document.getElementById('settings-update-ytdlp-btn');
                if (curBtn) curBtn.disabled = false;
            }
        });
    },

    /**
     * Open the component download dialog, stream resumable SHA-256 download + extraction,
     * and invoke retryFn upon completion.
     */
    async ensureComponentAndRetry(componentName, retryFn = null, options = {}) {
        const modal = document.getElementById('component-download-modal');
        if (!modal) return { success: false };

        SystemManager._activeComponentModal = componentName;
        SystemManager._activeComponentRetryFn = typeof retryFn === 'function' ? retryFn : null;
        SystemManager._activeComponentReinstall = Boolean(options?.reinstall);

        const meta = SystemManager._componentMeta(componentName);
        document.getElementById('comp-dl-title').textContent = meta.title;
        document.getElementById('comp-dl-desc').textContent = options?.reinstall
            ? SystemManager._t('components.reinstall_prompt', 'Re-downloading and verifying component package...')
            : `${meta.desc} ${SystemManager._t('components.auto_download_note', 'Downloading and verifying integrity automatically.')}`;
        document.getElementById('comp-dl-error')?.classList.add('hidden');
        document.getElementById('comp-dl-retry-btn')?.classList.add('hidden');
        document.getElementById('comp-dl-cancel-btn')?.classList.remove('hidden');

        modal.classList.remove('hidden');
        return await SystemManager._startComponentDownload(componentName, Boolean(options?.reinstall));
    },

    async _startComponentDownload(componentName, reinstall = false) {
        if (SystemManager._componentBusy) return;
        SystemManager._componentBusy = true;

        SystemManager._activeComponentReinstall = Boolean(reinstall);
        const retryBtn = document.getElementById('comp-dl-retry-btn');
        const cancelBtn = document.getElementById('comp-dl-cancel-btn');
        const errorEl = document.getElementById('comp-dl-error');
        retryBtn?.classList.add('hidden');
        errorEl?.classList.add('hidden');
        if (cancelBtn) cancelBtn.disabled = false;

        SystemManager._renderComponentModalProgress({
            component: componentName,
            status: 'downloading',
            progress: 0,
            downloaded_bytes: SystemManager._components[componentName]?.partial_bytes || 0,
            total_bytes: SystemManager._components[componentName]?.approx_size_bytes || 0,
            speed_bps: 0,
        });

        try {
            const res = await ApiService.downloadComponent(componentName, {
                reinstall,
                onProgress: (prog) => {
                    if (SystemManager._activeComponentModal === componentName) {
                        SystemManager._renderComponentModalProgress(prog);
                    }
                },
            });

            await SystemManager.refreshSettingsComponents();
            if (typeof HelpCenter !== 'undefined' && HelpCenter.isOpen() && HelpCenter._activeTab === 'diagnostics') {
                HelpCenter.refreshDiagnostics();
            }

            if (res && res.success) {
                SystemManager._renderComponentModalProgress({
                    component: componentName,
                    status: 'installed',
                    progress: 100,
                    downloaded_bytes: SystemManager._components[componentName]?.total_bytes || 0,
                    total_bytes: SystemManager._components[componentName]?.total_bytes || 0,
                    speed_bps: 0,
                });
                const retryFn = SystemManager._activeComponentRetryFn;
                setTimeout(() => {
                    if (SystemManager._activeComponentModal !== componentName) return;
                    SystemManager._closeComponentModalOnly();
                    ToastManager?.success?.(
                        SystemManager._t('components.toast_installed', '{name} is ready')
                            .replace('{name}', SystemManager._componentMeta(componentName).title)
                    );
                    if (typeof retryFn === 'function') {
                        retryFn();
                    }
                }, 350);
                return res;
            }

            if (SystemManager._activeComponentModal !== componentName) {
                return res;
            }

            const errCode = res?.error_code || 'COMPONENT_DOWNLOAD_FAILED';
            let errMsg = SystemManager._t(`errors.${errCode}`, res?.error_message || 'Download failed.');
            if (res?.resumable && errCode !== 'COMPONENT_VERIFY_FAILED') {
                errMsg += ` (${SystemManager._t('components.resume_hint', 'Partial progress preserved; click Retry to resume.')})`;
            }
            if (errorEl) {
                errorEl.textContent = errMsg;
                errorEl.classList.remove('hidden');
            }
            if (retryBtn) {
                retryBtn.textContent = res?.resumable
                    ? SystemManager._t('components.btn_resume', 'Resume Download')
                    : SystemManager._t('preview.btn_retry', 'Retry');
                retryBtn.classList.remove('hidden');
            }
            return res;
        } catch (err) {
            if (errorEl) {
                errorEl.textContent = err?.message || 'Download failed.';
                errorEl.classList.remove('hidden');
            }
            retryBtn?.classList.remove('hidden');
            return { success: false };
        } finally {
            SystemManager._componentBusy = false;
        }
    },

    _renderComponentModalProgress(prog) {
        const fillEl = document.getElementById('comp-dl-progress-fill');
        const pctEl = document.getElementById('comp-dl-percent');
        const statusEl = document.getElementById('comp-dl-stage-text');
        const metricsEl = document.getElementById('comp-dl-metrics');

        const status = prog.status || 'downloading';
        const pct = Math.max(0, Math.min(100, Number(prog.progress || 0)));
        if (fillEl) fillEl.style.width = `${pct.toFixed(1)}%`;
        if (pctEl) pctEl.textContent = `${Math.round(pct)}%`;

        let stageLabel = SystemManager._t('components.status_downloading', 'Downloading...');
        if (prog.resumed && status === 'downloading') {
            stageLabel = SystemManager._t('components.status_resuming', 'Resuming download...');
        } else if (status === 'verifying') {
            stageLabel = SystemManager._t('components.status_verifying', 'Verifying SHA-256 checksum...');
        } else if (status === 'extracting') {
            stageLabel = SystemManager._t('components.status_extracting', 'Extracting files...');
        } else if (status === 'installed') {
            stageLabel = SystemManager._t('components.status_installed', 'Installed');
        } else if (status === 'cancelled') {
            stageLabel = SystemManager._t('components.status_paused', 'Paused (progress saved)');
        }
        if (statusEl) statusEl.textContent = stageLabel;

        const dlBytes = Number(prog.downloaded_bytes || 0);
        const totBytes = Number(prog.total_bytes || 0);
        const speed = Number(prog.speed_bps || 0);
        if (metricsEl) {
            const sizePart = totBytes > 0
                ? `${SystemManager._fmtBytes(dlBytes)} / ${SystemManager._fmtBytes(totBytes)}`
                : SystemManager._fmtBytes(dlBytes);
            const speedPart = speed > 0 ? ` · ${SystemManager._fmtBytes(speed)}/s` : '';
            metricsEl.textContent = `${sizePart}${speedPart}`;
        }
    },

    _retryComponentModal() {
        if (!SystemManager._activeComponentModal) return;
        SystemManager._startComponentDownload(
            SystemManager._activeComponentModal,
            Boolean(SystemManager._activeComponentReinstall),
        );
    },

    _handleComponentModalCancel() {
        const comp = SystemManager._activeComponentModal;
        if (comp && SystemManager._componentBusy) {
            ApiService.cancelComponentDownload(comp);
        } else {
            SystemManager._closeComponentModalOnly();
        }
    },

    _handleComponentModalClose() {
        if (SystemManager._componentBusy && SystemManager._activeComponentModal) {
            ApiService.cancelComponentDownload(SystemManager._activeComponentModal);
        }
        SystemManager._closeComponentModalOnly();
    },

    _closeComponentModalOnly() {
        document.getElementById('component-download-modal')?.classList.add('hidden');
        SystemManager._activeComponentModal = null;
        SystemManager._activeComponentRetryFn = null;
        SystemManager._activeComponentReinstall = false;
    },

    // --- Version Check & User-Controlled Auto-Update ---
    async checkForUpdates(manual = false) {
        const btn = document.getElementById('check-updates-btn');
        const statusEl = document.getElementById('settings-update-status');
        if (btn) btn.disabled = true;
        if (manual && statusEl) {
            statusEl.textContent = SystemManager._t('update.checking', 'Checking for updates...');
        }

        try {
            const res = await ApiService.checkForUpdates(manual);
            if (!res || !res.success) {
                if (manual) {
                    const errMsg = SystemManager._t(`errors.${res?.error_code || 'UPDATE_CHECK_FAILED'}`, 'Failed to check for updates.');
                    if (statusEl) statusEl.textContent = errMsg;
                    ToastManager?.warning?.(errMsg);
                }
                return res;
            }

            SystemManager._appVersion = res.current_version || SystemManager._appVersion;
            SystemManager._latestUpdateInfo = res;
            SystemManager.renderSettingsVersion();
            SystemManager._updateSettingsUpdateUI(res);

            if (res.update_available) {
                const badge = document.getElementById('settings-update-badge');
                const tabDot = document.getElementById('settings-tab-update-dot');
                const hideDot = Boolean(res.is_skipped && !manual);
                if (badge) badge.classList.toggle('hidden', hideDot);
                if (tabDot) tabDot.classList.toggle('hidden', hideDot);

                if (manual) {
                    document.getElementById('settings-popover')?.classList.add('hidden');
                    SystemManager.openUpdateModal(res);
                } else if (!res.is_skipped) {
                    ToastManager?.info?.(
                        SystemManager._t('update.toast_available', 'New version v{ver} is available')
                            .replace('{ver}', res.latest_version),
                        {
                            duration: 8000,
                            actionLabel: SystemManager._t('update.btn_view', 'View Update'),
                            onAction: () => SystemManager.openUpdateModal(res),
                        }
                    );
                }
            } else {
                document.getElementById('settings-update-badge')?.classList.add('hidden');
                document.getElementById('settings-tab-update-dot')?.classList.add('hidden');
                if (manual) {
                    const upToDateMsg = SystemManager._t('update.up_to_date', 'You are on the latest version (v{ver})')
                        .replace('{ver}', res.current_version);
                    if (statusEl) statusEl.textContent = upToDateMsg;
                    ToastManager?.success?.(upToDateMsg);
                }
            }
            return res;
        } catch (err) {
            console.error('Update check failed:', err);
            if (manual) {
                ToastManager?.warning?.(SystemManager._t('errors.UPDATE_CHECK_FAILED', 'Failed to check for updates.'));
            }
            return { success: false };
        } finally {
            if (btn) btn.disabled = false;
        }
    },

    _updateSettingsUpdateUI(res) {
        const statusEl = document.getElementById('settings-update-status');
        const openBtn = document.getElementById('settings-open-update-btn');
        if (!statusEl || !res) return;

        if (res.update_available) {
            statusEl.textContent = SystemManager._t('update.available_short', 'New version available: v{ver}')
                .replace('{ver}', res.latest_version);
            openBtn?.classList.remove('hidden');
        } else {
            statusEl.textContent = SystemManager._t('update.up_to_date', 'You are on the latest version (v{ver})')
                .replace('{ver}', res.current_version);
            openBtn?.classList.add('hidden');
        }
    },

    /** Strip HTML comments outside code fences and extract reference link definitions. */
    _extractReferenceLinks(rawText) {
        const refLinks = new Map();
        const keptLines = [];
        const lines = String(rawText || '').split(/\r?\n/);
        let fenceChar = '';
        let inHtmlComment = false;

        for (const line of lines) {
            const fenceMatch = line.match(/^\s*(`{3,}|~{3,})/);
            if (fenceMatch) {
                const ch = fenceMatch[1][0];
                if (!fenceChar) fenceChar = ch;
                else if (fenceChar === ch && line.trim().startsWith(ch.repeat(3))) fenceChar = '';
                keptLines.push(line);
                continue;
            }
            if (fenceChar) {
                keptLines.push(line);
                continue;
            }

            let working = line;
            if (inHtmlComment) {
                const endIdx = working.indexOf('-->');
                if (endIdx === -1) continue;
                working = working.slice(endIdx + 3);
                inHtmlComment = false;
            }
            working = working.replace(/<!--[\s\S]*?-->/g, '');
            const openIdx = working.indexOf('<!--');
            if (openIdx !== -1) {
                working = working.slice(0, openIdx);
                inHtmlComment = true;
                if (!working.trim()) continue;
            }

            const refMatch = working.match(/^\s{0,3}\[([^\]]+)\]:\s*<?([^\s>]+)>?(?:\s+(?:"[^"]*"|'[^']*'|\([^)]*\)))?\s*$/);
            if (refMatch) {
                const key = refMatch[1].trim().toLowerCase();
                const url = refMatch[2].trim();
                if (/^https?:\/\//i.test(url)) {
                    refLinks.set(key, SystemManager._esc(url));
                    continue;
                }
            }
            keptLines.push(working);
        }

        return { cleanedText: keptLines.join('\n'), refLinks };
    },

    /** Format inline bold, italic, and strikethrough while protecting snake_case identifiers. */
    _formatInlineEmphasis(text) {
        return String(text || '')
            .replace(/\*\*\*([^\n*]+?)\*\*\*/g, '<strong><em>$1</em></strong>')
            .replace(/(^|[^a-zA-Z0-9_])___([^\n_]+?)___(?![a-zA-Z0-9_])/g, '$1<strong><em>$2</em></strong>')
            .replace(/\*\*((?:(?!\*\*).)+?)\*\*/g, '<strong>$1</strong>')
            .replace(/(^|[^a-zA-Z0-9_])__((?:(?!__).)+?)__(?![a-zA-Z0-9_])/g, '$1<strong>$2</strong>')
            .replace(/~~([^\n]+?)~~/g, '<del>$1</del>')
            .replace(/(^|[^*])\*([^\n*]+?)\*(?!\*)/g, '$1<em>$2</em>')
            .replace(/(^|[^a-zA-Z0-9_])_([^\n_]+?)_(?![a-zA-Z0-9_])/g, '$1<em>$2</em>');
    },

    /** Render inline Markdown (code, escapes, links, images, autolinks, emphasis) safely on escaped text. */
    _formatInlineMarkdown(escapedText, refLinks = null) {
        const stashed = [];
        const stashToken = (html) => {
            const token = `\uE000MD${stashed.length}\uE001`;
            stashed.push(html);
            return token;
        };

        // 1. Stash inline code spans (supports single and multi-backtick fences) first
        let text = String(escapedText || '').replace(/(`+)([^\n]*?)\1/g, (_m, _ticks, rawCode) => {
            const normalized = (rawCode.length >= 2 && rawCode.startsWith(' ') && rawCode.endsWith(' ') && rawCode.trim())
                ? rawCode.slice(1, -1)
                : rawCode;
            return stashToken(`<code class="update-md-code">${normalized}</code>`);
        });

        // 2. Stash backslash-escaped Markdown punctuation so it stays literal
        text = text.replace(/\\(&lt;|&gt;|&quot;|&#39;|[\\`*_{}[\]()#+\-.!~|])/g, (_m, ch) => stashToken(ch));

        // 3. Stash safe inline <br> and <kbd> tags from escaped HTML
        text = text
            .replace(/&lt;br\s*\/?&gt;/gi, () => stashToken('<br>'))
            .replace(/&lt;kbd&gt;((?:(?!&lt;\/kbd&gt;)[^\n])+)&lt;\/kbd&gt;/gi, (_m, body) =>
                stashToken(`<kbd class="update-md-kbd">${body}</kbd>`)
            );

        const buildLinkHtml = (labelHtml, url) =>
            `<a class="update-md-link" href="${url}" data-external-url="${url}">${labelHtml}</a>`;
        const urlPattern = 'https?:\\/\\/[^\\s()]+(?:\\([^\\s()]*\\)[^\\s()]*)*';
        const titleOpt = '(?:\\s+(?:&quot;(?:(?!&quot;).)*?&quot;|&#39;(?:(?!&#39;).)*?&#39;))?';

        // 4. Stash Markdown images ![alt](url) as clickable links (external <img> is blocked by WebEngine policy)
        text = text.replace(new RegExp(`!\\[([^\\]]*)\\]\\((${urlPattern})${titleOpt}\\)`, 'g'), (_m, alt, url) =>
            stashToken(buildLinkHtml(alt ? SystemManager._formatInlineEmphasis(alt) : url, url))
        );

        // 5. Stash explicit Markdown links [label](https?://...)
        text = text.replace(new RegExp(`\\[([^\\]]+)\\]\\((${urlPattern})${titleOpt}\\)`, 'g'), (_m, label, url) =>
            stashToken(buildLinkHtml(SystemManager._formatInlineEmphasis(label), url))
        );

        // 6. Stash reference-style links [label][ref] and [label][]
        if (refLinks && refLinks.size > 0) {
            text = text.replace(/\[([^\]]+)\]\[([^\]]*)\]/g, (full, label, refId) => {
                const lookupKey = (refId || label).trim().toLowerCase();
                const resolvedUrl = refLinks.get(lookupKey);
                if (!resolvedUrl) return full;
                return stashToken(buildLinkHtml(SystemManager._formatInlineEmphasis(label), resolvedUrl));
            });
        }

        // 7. Stash angle-bracket autolinks <https://...> without leaking &lt;/&gt;
        text = text.replace(/&lt;(https?:\/\/(?:(?!&gt;)[^\s])+)&gt;/g, (_m, url) =>
            stashToken(buildLinkHtml(url, url))
        );

        // 8. Stash remaining bare https?:// URLs, trimming unbalanced trailing punctuation/entities
        text = text.replace(/(https?:\/\/[^\s<\uE000]+)/g, (match) => {
            let url = match;
            let suffix = '';
            while (true) {
                const entityMatch = url.match(/(&gt;|&lt;|&quot;|&#39;)$/);
                if (entityMatch) {
                    suffix = entityMatch[1] + suffix;
                    url = url.slice(0, -entityMatch[1].length);
                    continue;
                }
                if (/[.,;:!?]$/.test(url)) {
                    suffix = url.slice(-1) + suffix;
                    url = url.slice(0, -1);
                    continue;
                }
                if (url.endsWith(')')) {
                    const opens = (url.match(/\(/g) || []).length;
                    const closes = (url.match(/\)/g) || []).length;
                    if (closes > opens) {
                        suffix = ')' + suffix;
                        url = url.slice(0, -1);
                        continue;
                    }
                }
                if (url.endsWith(']')) {
                    const opens = (url.match(/\[/g) || []).length;
                    const closes = (url.match(/\]/g) || []).length;
                    if (closes > opens) {
                        suffix = ']' + suffix;
                        url = url.slice(0, -1);
                        continue;
                    }
                }
                break;
            }
            if (!url) return match;
            return `${stashToken(buildLinkHtml(url, url))}${suffix}`;
        });

        // 9. Apply inline emphasis outside stashed tokens
        text = SystemManager._formatInlineEmphasis(text);

        // 10. Restore stashed tokens (bounded passes handle inline code inside link labels)
        for (let pass = 0; pass < 3 && text.includes('\uE000MD'); pass += 1) {
            text = text.replace(/\uE000MD(\d+)\uE001/g, (_m, idx) => stashed[Number(idx)] ?? '');
        }
        return text;
    },

    _parseTableCells(line) {
        let trimmed = String(line || '').trim();
        if (trimmed.startsWith('|')) trimmed = trimmed.slice(1);
        if (trimmed.endsWith('|')) trimmed = trimmed.slice(0, -1);
        return trimmed.split('|').map((cell) => cell.trim());
    },

    _isTableDelimiterRow(line) {
        const trimmed = String(line || '').trim();
        if (!trimmed.includes('-')) return false;
        const cells = SystemManager._parseTableCells(trimmed);
        return cells.length > 0 && cells.every((c) => /^:?-{3,}:?$/.test(c));
    },

    _renderTableBlock(headerLine, alignLine, bodyLines, refLinks) {
        const headers = SystemManager._parseTableCells(headerLine);
        const alignments = SystemManager._parseTableCells(alignLine).map((cell) => {
            if (cell.startsWith(':') && cell.endsWith(':')) return 'center';
            if (cell.endsWith(':')) return 'right';
            return 'left';
        });

        const thHtml = headers
            .map((h, i) => `<th style="text-align:${alignments[i] || 'left'}">${SystemManager._formatInlineMarkdown(h, refLinks)}</th>`)
            .join('');
        const rowsHtml = bodyLines
            .map((rowLine) => {
                const cells = SystemManager._parseTableCells(rowLine);
                const tds = headers
                    .map((_h, i) => `<td style="text-align:${alignments[i] || 'left'}">${SystemManager._formatInlineMarkdown(cells[i] || '', refLinks)}</td>`)
                    .join('');
                return `<tr>${tds}</tr>`;
            })
            .join('');

        return `<div class="update-md-table-wrap"><table class="update-md-table"><thead><tr>${thHtml}</tr></thead><tbody>${rowsHtml}</tbody></table></div>`;
    },

    _renderBlockquote(quoteLines, refLinks) {
        const innerLines = quoteLines.map((l) => l.trim().replace(/^&gt;\s?/, ''));
        let alertClass = '';
        let alertHeaderHtml = '';

        if (innerLines.length > 0) {
            const alertMatch = innerLines[0].trim().match(/^\[!(NOTE|TIP|IMPORTANT|WARNING|CAUTION)\](?:\s+(.*))?$/i);
            if (alertMatch) {
                const kind = alertMatch[1].toUpperCase();
                alertClass = ` is-alert update-md-alert-${kind.toLowerCase()}`;
                alertHeaderHtml = `<div class="update-md-alert-title">${SystemManager._esc(kind)}</div>`;
                const restInline = (alertMatch[2] || '').trim();
                innerLines.splice(0, 1, ...(restInline ? [restInline] : []));
            }
        }

        const innerHtml = SystemManager._renderMarkdownBlocks(innerLines, refLinks);
        return `<blockquote class="update-md-quote${alertClass}">${alertHeaderHtml}${innerHtml}</blockquote>`;
    },

    _isBlockBoundary(lines, idx) {
        const raw = lines[idx];
        const trimmed = raw.trim();
        if (!trimmed) return true;
        if (/^(`{3,}|~{3,})/.test(trimmed)) return true;
        if (/^(?:(?:-\s*){3,}|(?:\*\s*){3,}|(?:_\s*){3,})$/.test(trimmed)) return true;
        if (/^(#{1,6})\s+/.test(trimmed)) return true;
        if (trimmed.startsWith('&gt;')) return true;
        if (/^(\s*)([-*+]|\d+[.)])\s+/.test(raw)) return true;
        if (/^&lt;details(?:\s+open)?&gt;$/i.test(trimmed)) return true;
        if (idx + 1 < lines.length && trimmed.includes('|') && SystemManager._isTableDelimiterRow(lines[idx + 1])) return true;
        return false;
    },

    _renderMarkdownBlocks(lines, refLinks = null) {
        const htmlParts = [];
        const listStack = [];

        const closeListsToIndent = (targetIndent = -1, requiredTag = null) => {
            while (listStack.length > 0) {
                const top = listStack[listStack.length - 1];
                if (targetIndent >= 0 && top.indent < targetIndent) break;
                if (targetIndent >= 0 && top.indent === targetIndent && (!requiredTag || top.tag === requiredTag)) break;
                if (top.liOpen) {
                    htmlParts.push('</li>');
                    top.liOpen = false;
                }
                htmlParts.push(`</${top.tag}>`);
                listStack.pop();
            }
        };

        for (let i = 0; i < lines.length; i += 1) {
            const rawLine = lines[i];
            const trimmed = rawLine.trim();

            // 1. Fenced code block (``` or ~~~, with common leading indent stripped)
            const fenceOpen = rawLine.match(/^(\s*)(`{3,}|~{3,})(.*)$/);
            if (fenceOpen) {
                closeListsToIndent();
                const indentLen = fenceOpen[1].length;
                const fenceChar = fenceOpen[2][0];
                const fenceMinLen = fenceOpen[2].length;
                const codeLines = [];
                i += 1;
                while (i < lines.length) {
                    const candTrimmed = lines[i].trim();
                    if (candTrimmed.startsWith(fenceChar.repeat(fenceMinLen)) && /^[`~]+\s*$/.test(candTrimmed)) {
                        break;
                    }
                    const lineContent = indentLen > 0 && lines[i].slice(0, indentLen).trim() === ''
                        ? lines[i].slice(indentLen)
                        : lines[i];
                    codeLines.push(lineContent);
                    i += 1;
                }
                htmlParts.push(`<pre class="update-md-pre"><code>${codeLines.join('\n')}</code></pre>`);
                continue;
            }

            if (!trimmed) {
                closeListsToIndent();
                continue;
            }

            // 2. Collapsible <details><summary>...</summary>...</details> block
            if (/^&lt;details(?:\s+open)?&gt;$/i.test(trimmed)) {
                closeListsToIndent();
                const startOpen = /open&gt;$/i.test(trimmed) ? ' open' : '';
                let summaryHtml = 'Details';
                const innerLines = [];
                let j = i + 1;
                let foundClose = false;
                while (j < lines.length) {
                    const innerTrim = lines[j].trim();
                    if (/^&lt;\/details&gt;$/i.test(innerTrim)) {
                        foundClose = true;
                        break;
                    }
                    const sumMatch = innerTrim.match(/^&lt;summary&gt;(.*?)&lt;\/summary&gt;$/i);
                    if (sumMatch && innerLines.length === 0) {
                        summaryHtml = SystemManager._formatInlineMarkdown(sumMatch[1], refLinks);
                    } else {
                        innerLines.push(lines[j]);
                    }
                    j += 1;
                }
                if (foundClose) {
                    const bodyHtml = SystemManager._renderMarkdownBlocks(innerLines, refLinks);
                    htmlParts.push(`<details class="update-md-details"${startOpen}><summary>${summaryHtml}</summary>${bodyHtml}</details>`);
                    i = j;
                    continue;
                }
            }

            // 3. Horizontal rules (---, ***, ___, - - -, * * *)
            if (/^(?:(?:-\s*){3,}|(?:\*\s*){3,}|(?:_\s*){3,})$/.test(trimmed)) {
                closeListsToIndent();
                htmlParts.push('<hr class="update-md-hr">');
                continue;
            }

            // 4. ATX headings (# .. ###### with optional trailing #)
            const headingMatch = trimmed.match(/^(#{1,6})\s+(.+)$/);
            if (headingMatch) {
                closeListsToIndent();
                const level = headingMatch[1].length <= 2 ? 'h3' : 'h4';
                const cls = level === 'h3' ? 'update-md-h2' : 'update-md-h3';
                const headingText = headingMatch[2].replace(/\s+#+\s*$/, '');
                htmlParts.push(`<${level} class="${cls}">${SystemManager._formatInlineMarkdown(headingText, refLinks)}</${level}>`);
                continue;
            }

            // 5. GFM tables (header line + delimiter row + 0..N body rows)
            if (i + 1 < lines.length && trimmed.includes('|') && SystemManager._isTableDelimiterRow(lines[i + 1])) {
                closeListsToIndent();
                const headerLine = rawLine;
                const alignLine = lines[i + 1];
                const bodyLines = [];
                i += 2;
                while (i < lines.length && lines[i].trim() && lines[i].includes('|') && !lines[i].trim().startsWith('&gt;')) {
                    bodyLines.push(lines[i]);
                    i += 1;
                }
                i -= 1;
                htmlParts.push(SystemManager._renderTableBlock(headerLine, alignLine, bodyLines, refLinks));
                continue;
            }

            // 6. Blockquotes (group contiguous > lines so inner lists/paragraphs render recursively)
            if (trimmed.startsWith('&gt;')) {
                closeListsToIndent();
                const quoteLines = [];
                while (i < lines.length && lines[i].trim().startsWith('&gt;')) {
                    quoteLines.push(lines[i]);
                    i += 1;
                }
                i -= 1;
                htmlParts.push(SystemManager._renderBlockquote(quoteLines, refLinks));
                continue;
            }

            // 7. Nested & task lists (-, *, +, 1., 1))
            const ulMatch = rawLine.match(/^(\s*)[-*+]\s+(.*)$/);
            const olMatch = !ulMatch ? rawLine.match(/^(\s*)\d+[.)]\s+(.*)$/) : null;
            if (ulMatch || olMatch) {
                const indent = (ulMatch || olMatch)[1].replace(/\t/g, '  ').length;
                const itemBody = (ulMatch || olMatch)[2].trim();
                const tag = ulMatch ? 'ul' : 'ol';

                closeListsToIndent(indent, tag);
                const top = listStack[listStack.length - 1];
                if (!top || indent > top.indent) {
                    htmlParts.push(`<${tag}>`);
                    listStack.push({ tag, indent, liOpen: false });
                }

                const activeList = listStack[listStack.length - 1];
                if (activeList.liOpen) {
                    htmlParts.push('</li>');
                }

                const taskMatch = itemBody.match(/^\[([ xX])\]\s+(.*)$/);
                if (taskMatch) {
                    const checked = taskMatch[1].toLowerCase() === 'x';
                    const markHtml = `<span class="update-md-checkbox${checked ? ' is-checked' : ''}" aria-hidden="true">${checked ? '&#10003;' : ''}</span>`;
                    htmlParts.push(`<li class="update-md-task-item">${markHtml}<span>${SystemManager._formatInlineMarkdown(taskMatch[2], refLinks)}</span>`);
                } else {
                    htmlParts.push(`<li>${SystemManager._formatInlineMarkdown(itemBody, refLinks)}`);
                }
                activeList.liOpen = true;
                continue;
            }

            // 8. Setext headings (Heading\n=== or Heading\n---)
            if (i + 1 < lines.length && /^(?:=+|-+)\s*$/.test(lines[i + 1].trim())) {
                closeListsToIndent();
                const isH2 = lines[i + 1].trim().startsWith('=');
                const level = isH2 ? 'h3' : 'h4';
                const cls = isH2 ? 'update-md-h2' : 'update-md-h3';
                htmlParts.push(`<${level} class="${cls}">${SystemManager._formatInlineMarkdown(trimmed, refLinks)}</${level}>`);
                i += 1;
                continue;
            }

            // 9. Multi-line paragraphs (preserve explicit Markdown line breaks `  ` or trailing `\`)
            closeListsToIndent();
            const paraSegments = [];
            while (true) {
                const curRaw = lines[i];
                const hasHardBreak = / {2,}$/.test(curRaw) || /\\$/.test(curRaw.trimEnd());
                const cleanSegment = curRaw.trim().replace(/\\$/, '').trim();
                paraSegments.push({ html: SystemManager._formatInlineMarkdown(cleanSegment, refLinks), hasHardBreak });
                if (i + 1 >= lines.length || SystemManager._isBlockBoundary(lines, i + 1)) {
                    break;
                }
                i += 1;
            }
            const joinedPara = paraSegments
                .map((seg, idx) => (idx < paraSegments.length - 1 ? `${seg.html}${seg.hasHardBreak ? '<br>' : ' '}` : seg.html))
                .join('');
            htmlParts.push(`<p>${joinedPara}</p>`);
        }

        closeListsToIndent();
        return htmlParts.join('');
    },

    /** Render sanitized HTML from GitHub-Flavored Markdown release notes. */
    _formatReleaseNotesHtml(rawNotes) {
        const fallback = SystemManager._t('update.no_release_notes', 'Bug fixes and improvements.');
        const { cleanedText, refLinks } = SystemManager._extractReferenceLinks(rawNotes || fallback);
        const escaped = SystemManager._esc(cleanedText || fallback);
        const lines = escaped.split(/\r?\n/);
        return SystemManager._renderMarkdownBlocks(lines, refLinks);
    },

    openUpdateModal(info) {
        const modal = document.getElementById('app-update-modal');
        if (!modal || !info) return;
        SystemManager._latestUpdateInfo = info;

        document.getElementById('update-current-ver').textContent = `v${info.current_version}`;
        document.getElementById('update-latest-ver').textContent = `v${info.latest_version}`;
        const dateText = info.published_at ? String(info.published_at).slice(0, 10) : '';
        document.getElementById('update-published-date').textContent = dateText
            ? `${SystemManager._t('update.published_on', 'Released')}: ${dateText}`
            : '';

        const notesEl = document.getElementById('update-release-notes');
        if (notesEl) {
            notesEl.innerHTML = SystemManager._formatReleaseNotesHtml(info.release_notes);
        }

        const canInAppInstall = Boolean(info.is_frozen && info.download_url);
        const alreadyDownloaded = Boolean(info.downloaded_installer_path);

        document.getElementById('update-progress-wrap')?.classList.add('hidden');
        document.getElementById('update-error-msg')?.classList.add('hidden');
        document.getElementById('update-cancel-dl-btn')?.classList.add('hidden');
        document.getElementById('update-skip-btn')?.classList.remove('hidden');
        document.getElementById('update-later-btn')?.classList.remove('hidden');

        const dlBtn = document.getElementById('update-download-btn');
        const installBtn = document.getElementById('update-install-btn');
        const releaseLinkBtn = document.getElementById('update-open-release-btn');

        if (canInAppInstall) {
            releaseLinkBtn?.classList.add('hidden');
            if (alreadyDownloaded) {
                dlBtn?.classList.add('hidden');
                installBtn?.classList.remove('hidden');
            } else {
                if (dlBtn) {
                    const sizeSuffix = info.asset_size ? ` (${SystemManager._fmtBytes(info.asset_size)})` : '';
                    dlBtn.textContent = `${SystemManager._t('update.btn_download', 'Download Update')}${sizeSuffix}`;
                    dlBtn.classList.remove('hidden');
                    dlBtn.disabled = false;
                }
                installBtn?.classList.add('hidden');
            }
        } else {
            dlBtn?.classList.add('hidden');
            installBtn?.classList.add('hidden');
            releaseLinkBtn?.classList.remove('hidden');
        }

        modal.classList.remove('hidden');
    },

    closeUpdateModal() {
        if (SystemManager._updateDownloading) {
            ApiService.cancelUpdateDownload();
            SystemManager._updateDownloading = false;
        }
        document.getElementById('app-update-modal')?.classList.add('hidden');
    },

    async _handleSkipVersion() {
        const ver = SystemManager._latestUpdateInfo?.latest_version;
        if (ver && typeof ApiService.skipUpdateVersion === 'function') {
            await ApiService.skipUpdateVersion(ver);
        }
        document.getElementById('settings-update-badge')?.classList.add('hidden');
        document.getElementById('settings-tab-update-dot')?.classList.add('hidden');
        SystemManager.closeUpdateModal();
        ToastManager?.info?.(SystemManager._t('update.toast_skipped', 'Skipped version v{ver}').replace('{ver}', ver || ''));
    },

    async _handleStartUpdateDownload() {
        if (SystemManager._updateDownloading) return;
        SystemManager._updateDownloading = true;

        const dlBtn = document.getElementById('update-download-btn');
        const skipBtn = document.getElementById('update-skip-btn');
        const cancelBtn = document.getElementById('update-cancel-dl-btn');
        const installBtn = document.getElementById('update-install-btn');
        const progressWrap = document.getElementById('update-progress-wrap');
        const errorEl = document.getElementById('update-error-msg');

        dlBtn?.classList.add('hidden');
        skipBtn?.classList.add('hidden');
        errorEl?.classList.add('hidden');
        cancelBtn?.classList.remove('hidden');
        progressWrap?.classList.remove('hidden');

        const renderProgress = (prog) => {
            const pct = Math.max(0, Math.min(100, Number(prog.progress || 0)));
            const fill = document.getElementById('update-progress-fill');
            const pctEl = document.getElementById('update-progress-pct');
            const stageEl = document.getElementById('update-progress-stage');
            if (fill) fill.style.width = `${pct.toFixed(1)}%`;
            if (pctEl) pctEl.textContent = `${Math.round(pct)}%`;
            if (stageEl) {
                if (prog.status === 'verifying') {
                    stageEl.textContent = SystemManager._t('components.status_verifying', 'Verifying SHA-256 checksum...');
                } else if (prog.status === 'ready') {
                    stageEl.textContent = SystemManager._t('update.ready_to_install', 'Installer verified and ready.');
                } else {
                    const dl = SystemManager._fmtBytes(prog.downloaded_bytes || 0);
                    const tot = prog.total_bytes ? SystemManager._fmtBytes(prog.total_bytes) : '';
                    const spd = prog.speed_bps ? ` · ${SystemManager._fmtBytes(prog.speed_bps)}/s` : '';
                    stageEl.textContent = `${tot ? `${dl} / ${tot}` : dl}${spd}`;
                }
            }
        };

        renderProgress({ status: 'downloading', progress: 0, downloaded_bytes: 0, total_bytes: SystemManager._latestUpdateInfo?.asset_size || 0 });

        try {
            const res = await ApiService.downloadUpdate({ onProgress: renderProgress });
            SystemManager._updateDownloading = false;
            cancelBtn?.classList.add('hidden');

            if (res && res.success) {
                if (SystemManager._latestUpdateInfo) {
                    SystemManager._latestUpdateInfo.downloaded_installer_path = res.installer_path;
                }
                renderProgress({ status: 'ready', progress: 100 });
                installBtn?.classList.remove('hidden');
                return;
            }

            if (errorEl) {
                const errCode = res?.error_code || 'UPDATE_DOWNLOAD_FAILED';
                errorEl.textContent = SystemManager._t(`errors.${errCode}`, res?.error_message || 'Update download failed.');
                errorEl.classList.remove('hidden');
            }
            dlBtn?.classList.remove('hidden');
            skipBtn?.classList.remove('hidden');
        } catch (err) {
            SystemManager._updateDownloading = false;
            cancelBtn?.classList.add('hidden');
            dlBtn?.classList.remove('hidden');
            skipBtn?.classList.remove('hidden');
            if (errorEl) {
                errorEl.textContent = err?.message || 'Update download failed.';
                errorEl.classList.remove('hidden');
            }
        }
    },

    _handleCancelUpdateDownload() {
        ApiService.cancelUpdateDownload();
    },

    async _handleInstallUpdate() {
        const installerPath = SystemManager._latestUpdateInfo?.downloaded_installer_path || '';
        let activeCount = 0;
        if (typeof TransferModel !== 'undefined') {
            for (const mapRef of [TransferModel.uploads, TransferModel.downloads]) {
                if (mapRef instanceof Map) {
                    for (const t of mapRef.values()) {
                        if (t && (t.status === 'transferring' || t.status === 'queued')) {
                            activeCount += 1;
                        }
                    }
                }
            }
        }
        if (activeCount > 0 && typeof UIModals !== 'undefined' && typeof UIModals.showConfirm === 'function') {
            const confirmed = await UIModals.showConfirm(
                SystemManager._t('update.confirm_install_title', 'Install Update & Restart'),
                SystemManager._t('update.confirm_install_active_transfers', 'Active transfers are in progress. Installing the update will close TDrive and restart after completion. Continue?')
            );
            if (!confirmed) return;
        }

        const installBtn = document.getElementById('update-install-btn');
        if (installBtn) installBtn.disabled = true;

        try {
            const res = await ApiService.installUpdate(installerPath);
            if (!res || !res.success) {
                if (installBtn) installBtn.disabled = false;
                const msg = res?.cancelled_by_user
                    ? SystemManager._t('update.uac_cancelled', 'Administrator authorization was cancelled. You can retry installation anytime.')
                    : SystemManager._t(`errors.${res?.error_code || 'UPDATE_LAUNCH_FAILED'}`, 'Failed to launch installer.');
                ToastManager?.warning?.(msg);
            }
        } catch (err) {
            if (installBtn) installBtn.disabled = false;
            ToastManager?.warning?.(err?.message || 'Failed to launch installer.');
        }
    },

    refreshOnLanguageChange() {
        SystemManager.renderSettingsComponents();
        if (SystemManager._latestUpdateInfo) {
            SystemManager._updateSettingsUpdateUI(SystemManager._latestUpdateInfo);
        }
    },
};
