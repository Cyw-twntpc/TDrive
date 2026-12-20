/**
 * @fileoverview Interactive Help & System Diagnostics Center controller.
 */
const HelpCenter = {
    _initialized: false,
    _activeTab: 'guides',
    _lastDiagnostics: null,

    _t(key, fallback = '') {
        if (typeof window.t === 'function') {
            const val = window.t(key);
            if (val && val !== key) return val;
        }
        return fallback;
    },

    init() {
        if (HelpCenter._initialized) return;
        HelpCenter._initialized = true;

        const popover = document.getElementById('help-popover');
        if (!popover) return;

        document.getElementById('help-close-btn')?.addEventListener('click', () => HelpCenter.close());

        document.getElementById('help-tabs')?.addEventListener('click', (e) => {
            const btn = e.target.closest('[data-help-tab]');
            if (!btn) return;
            HelpCenter.switchTab(btn.dataset.helpTab);
        });

        const searchInput = document.getElementById('help-search-input');
        const clearBtn = document.getElementById('help-search-clear-btn');
        if (searchInput) {
            searchInput.addEventListener('input', (e) => {
                HelpCenter.filterContent(e.target.value);
            });
        }
        if (clearBtn && searchInput) {
            clearBtn.addEventListener('click', () => {
                searchInput.value = '';
                HelpCenter.filterContent('');
                searchInput.focus();
            });
        }

        popover.addEventListener('click', (e) => {
            const actionEl = e.target.closest('[data-help-action]');
            if (actionEl) {
                e.stopPropagation();
                HelpCenter.runQuickAction(actionEl.dataset.helpAction);
            }
        });

        document.getElementById('help-diag-refresh-btn')?.addEventListener('click', () => HelpCenter.refreshDiagnostics());
        document.getElementById('help-sync-now-btn')?.addEventListener('click', () => HelpCenter.handleForceSync());
        document.getElementById('help-clear-cache-btn')?.addEventListener('click', () => HelpCenter.handleClearCache());
        document.getElementById('help-open-logs-btn')?.addEventListener('click', () => HelpCenter.handleOpenLogs());
        document.getElementById('help-copy-diag-btn')?.addEventListener('click', () => HelpCenter.handleCopyDiagnostics());

        // Refresh diagnostics cleanly whenever Help Center is opened via #help-btn
        document.getElementById('help-btn')?.addEventListener('click', () => {
            setTimeout(() => {
                if (HelpCenter.isOpen()) {
                    HelpCenter.onOpened();
                }
            }, 0);
        });

        document.addEventListener('i18nChanged', () => {
            if (HelpCenter._lastDiagnostics) {
                HelpCenter.renderDiagnostics(HelpCenter._lastDiagnostics);
            }
        });
    },

    isOpen() {
        const popover = document.getElementById('help-popover');
        return Boolean(popover && !popover.classList.contains('hidden'));
    },

    onOpened() {
        const searchInput = document.getElementById('help-search-input');
        if (searchInput) searchInput.value = '';
        HelpCenter.filterContent('');
        if (HelpCenter._activeTab === 'diagnostics') {
            HelpCenter.refreshDiagnostics();
        }
    },

    open(tabId = null) {
        const popover = document.getElementById('help-popover');
        if (!popover) return;
        document.querySelectorAll('.popover').forEach(p => {
            if (p !== popover) p.classList.add('hidden');
        });
        popover.classList.remove('hidden');
        if (tabId) {
            HelpCenter.switchTab(tabId);
        }
        HelpCenter.onOpened();
    },

    close() {
        document.getElementById('help-popover')?.classList.add('hidden');
    },

    toggle() {
        if (HelpCenter.isOpen()) HelpCenter.close();
        else HelpCenter.open();
    },

    switchTab(tabId) {
        const valid = ['guides', 'shortcuts', 'faq', 'diagnostics'].includes(tabId) ? tabId : 'guides';
        HelpCenter._activeTab = valid;

        const searchInput = document.getElementById('help-search-input');
        if (searchInput && searchInput.value.trim()) {
            searchInput.value = '';
            document.getElementById('help-search-clear-btn')?.classList.add('hidden');
        }
        document.getElementById('help-search-empty')?.classList.add('hidden');
        document.querySelectorAll('#help-popover [data-help-searchable], #help-popover .help-shortcut-group').forEach(el => {
            el.classList.remove('hidden');
        });

        document.querySelectorAll('#help-tabs [data-help-tab]').forEach(btn => {
            btn.classList.toggle('active', btn.dataset.helpTab === valid);
        });
        document.querySelectorAll('#help-modal-body [data-help-panel]').forEach(panel => {
            panel.classList.toggle('hidden', panel.dataset.helpPanel !== valid);
        });

        if (valid === 'diagnostics') {
            HelpCenter.refreshDiagnostics();
        }
    },

    filterContent(rawQuery) {
        const query = String(rawQuery || '').trim().toLowerCase();
        document.getElementById('help-search-clear-btn')?.classList.toggle('hidden', !query);
        const emptyEl = document.getElementById('help-search-empty');

        if (!query) {
            emptyEl?.classList.add('hidden');
            document.querySelectorAll('#help-popover [data-help-searchable], #help-popover .help-shortcut-group').forEach(el => {
                el.classList.remove('hidden');
            });
            document.querySelectorAll('#help-modal-body [data-help-panel]').forEach(panel => {
                panel.classList.toggle('hidden', panel.dataset.helpPanel !== HelpCenter._activeTab);
            });
            return;
        }

        // Cross-panel search across guides, shortcuts, and FAQ
        const searchablePanels = ['guides', 'shortcuts', 'faq'];
        let totalMatches = 0;

        searchablePanels.forEach(panelName => {
            const panel = document.querySelector(`#help-modal-body [data-help-panel="${panelName}"]`);
            if (!panel) return;
            let panelMatches = 0;
            panel.querySelectorAll('[data-help-searchable]').forEach(item => {
                const match = (item.textContent || '').toLowerCase().includes(query);
                item.classList.toggle('hidden', !match);
                if (match) panelMatches += 1;
            });

            if (panelName === 'shortcuts') {
                panel.querySelectorAll('.help-shortcut-group').forEach(group => {
                    const hasVisibleRow = group.querySelectorAll('.help-shortcut-row:not(.hidden)').length > 0;
                    group.classList.toggle('hidden', !hasVisibleRow);
                });
            }

            panel.classList.toggle('hidden', panelMatches === 0);
            totalMatches += panelMatches;
        });

        document.querySelector('#help-modal-body [data-help-panel="diagnostics"]')?.classList.add('hidden');
        emptyEl?.classList.toggle('hidden', totalMatches > 0);
    },

    runQuickAction(action) {
        switch (action) {
            case 'import-share':
                HelpCenter.close();
                if (typeof ShareController !== 'undefined' && typeof ShareController.openImportModal === 'function') {
                    ShareController.openImportModal();
                }
                break;
            case 'open-music':
                HelpCenter.close();
                if (typeof AudioPlayerHandler !== 'undefined' && typeof AudioPlayerHandler.setMode === 'function') {
                    AudioPlayerHandler.setMode('window');
                }
                break;
            case 'goto-transfer':
                HelpCenter.close();
                if (typeof window.switchPage === 'function') window.switchPage('transfer');
                break;
            case 'goto-trash':
                HelpCenter.close();
                if (typeof window.switchPage === 'function') window.switchPage('trash');
                break;
            case 'open-settings':
                HelpCenter.close();
                document.getElementById('settings-popover')?.classList.remove('hidden');
                break;
            case 'switch-diagnostics':
                HelpCenter.switchTab('diagnostics');
                break;
            case 'start-onboarding':
                HelpCenter.close();
                if (typeof OnboardingTour !== 'undefined' && typeof OnboardingTour.start === 'function') {
                    OnboardingTour.start({ skipWelcome: true });
                }
                break;
            default:
                break;
        }
    },

    async refreshDiagnostics() {
        const refreshBtn = document.getElementById('help-diag-refresh-btn');
        if (refreshBtn) refreshBtn.disabled = true;
        try {
            if (typeof ApiService === 'undefined' || typeof ApiService.getSystemDiagnostics !== 'function') return;
            const data = await ApiService.getSystemDiagnostics();
            if (data && data.success) {
                HelpCenter._lastDiagnostics = data;
                HelpCenter.renderDiagnostics(data);
            }
        } catch (err) {
            console.error('Failed to fetch system diagnostics:', err);
        } finally {
            if (refreshBtn) refreshBtn.disabled = false;
        }
    },

    renderDiagnostics(data) {
        const grid = document.getElementById('help-diag-grid');
        if (!grid || !data) return;

        const fmtBytes = (n) => (typeof UIManager !== 'undefined' && UIManager.formatBytes)
            ? UIManager.formatBytes(Number(n || 0))
            : `${Number(n || 0)} B`;
        const esc = (s) => (typeof UIManager !== 'undefined' && UIManager.escapeHtml) ? UIManager.escapeHtml(s) : String(s || '');

        const connOk = Boolean(data.connected);
        const relayReady = Boolean(data.relay_ready);
        const pendingSync = Boolean(data.has_pending_db_sync);
        const botTotal = Number(data.worker_bots_total || 0);
        const botConn = Number(data.worker_bots_connected || 0);

        const storageVal = HelpCenter._t('help.diag_storage_val', 'Group #{idx} ({count} total)')
            .replace('{idx}', String(data.active_group_index || 1))
            .replace('{count}', String(data.storage_groups_count || 0));
        const storageSub = HelpCenter._t('help.diag_storage_sub', 'Messages: {msg} / {max}')
            .replace('{msg}', String(data.group_msg_count || 0))
            .replace('{max}', String(data.max_group_messages || 995000));
        const botsVal = HelpCenter._t('help.diag_bots_val', '{conn} / {total} connected')
            .replace('{conn}', String(botConn))
            .replace('{total}', String(botTotal));
        const totalCache = Number(data.preview_cache_bytes || 0) + Number(data.thumb_cache_bytes || 0);
        const cacheSub = HelpCenter._t('help.diag_cache_sub', 'Previews {preview} · Thumbs {thumb}')
            .replace('{preview}', fmtBytes(data.preview_cache_bytes))
            .replace('{thumb}', fmtBytes(data.thumb_cache_bytes));

        const comps = data.components || {};
        const renderCompLine = (compId, label) => {
            const info = comps[compId] || {};
            const ok = Boolean(info.installed);
            const status = info.status || (ok ? 'installed' : 'missing');
            const isBusy = ['downloading', 'verifying', 'extracting'].includes(status);
            const pct = Math.max(0, Math.min(100, Math.round(Number(info.progress || 0))));
            let pillClass = ok ? 'is-ok' : 'is-warn';
            let statusText = ok
                ? HelpCenter._t('components.status_installed', 'Installed')
                : (info.resumable ? `${HelpCenter._t('components.status_paused', 'Paused')} ${pct}%` : HelpCenter._t('components.status_missing', 'Not Installed'));
            if (status === 'downloading') {
                pillClass = 'is-info';
                statusText = `${HelpCenter._t('components.status_downloading', 'Downloading')} ${pct}%`;
            } else if (status === 'verifying') {
                pillClass = 'is-info';
                statusText = HelpCenter._t('components.status_verifying', 'Verifying SHA-256...');
            } else if (status === 'extracting') {
                pillClass = 'is-info';
                statusText = HelpCenter._t('components.status_extracting', 'Extracting...');
            }
            const dlAction = (ok || isBusy)
                ? ''
                : `<button type="button" class="btn btn-secondary settings-comp-btn" data-diag-comp="${esc(compId)}">${esc(info.resumable ? HelpCenter._t('components.btn_resume', 'Resume') : HelpCenter._t('components.btn_download', 'Download'))}</button>`;
            return `
                <div class="diag-comp-item">
                    <span>${esc(label)}</span>
                    <div style="display:flex;align-items:center;gap:6px;">
                        <span class="help-status-pill ${pillClass}">${esc(statusText)}</span>
                        ${dlAction}
                    </div>
                </div>
            `;
        };
        const renderYtDlpLine = (tools) => {
            const yt = tools?.ytdlp || {};
            const deno = tools?.deno || {};
            const ytOk = Boolean(yt.installed);
            const denoOk = Boolean(deno.installed);
            const ytStatus = yt.status || (ytOk ? 'installed' : 'missing');
            const denoStatus = deno.status || (denoOk ? 'installed' : 'missing');
            const ytBusy = ['downloading', 'verifying', 'extracting'].includes(ytStatus);
            const denoBusy = ['downloading', 'verifying', 'extracting'].includes(denoStatus);
            const anyBusy = ytBusy || denoBusy;
            const ytPct = Math.max(0, Math.min(100, Math.round(Number(yt.progress || 0))));
            const denoPct = Math.max(0, Math.min(100, Math.round(Number(deno.progress || 0))));
            const verSuffix = yt.version ? ` v${yt.version}` : '';

            let ytClass = ytOk ? 'is-ok' : 'is-warn';
            let ytText = ytOk
                ? `${HelpCenter._t('components.status_installed', 'Installed')}${verSuffix}`
                : HelpCenter._t('components.status_missing', 'Not Installed');
            if (ytStatus === 'downloading') {
                ytClass = 'is-info';
                ytText = `${HelpCenter._t('components.status_downloading', 'Downloading')} ${ytPct}%`;
            } else if (ytStatus === 'verifying') {
                ytClass = 'is-info';
                ytText = HelpCenter._t('components.status_verifying', 'Verifying SHA-256...');
            } else if (ytStatus === 'extracting') {
                ytClass = 'is-info';
                ytText = HelpCenter._t('components.status_extracting', 'Extracting...');
            }

            let denoClass = denoOk ? 'is-ok' : 'is-warn';
            let denoText = denoOk
                ? HelpCenter._t('components.deno_ready', 'Deno Ready')
                : HelpCenter._t('components.deno_missing', 'Deno Missing');
            if (denoStatus === 'downloading') {
                denoClass = 'is-info';
                denoText = `Deno ${HelpCenter._t('components.status_downloading', 'Downloading')} ${denoPct}%`;
            } else if (denoStatus === 'verifying') {
                denoClass = 'is-info';
                denoText = `Deno · ${HelpCenter._t('components.status_verifying', 'Verifying SHA-256...')}`;
            } else if (denoStatus === 'extracting') {
                denoClass = 'is-info';
                denoText = `Deno · ${HelpCenter._t('components.status_extracting', 'Extracting...')}`;
            }

            const btnText = ytOk
                ? HelpCenter._t('components.btn_update_ytdlp', 'Check / Update')
                : HelpCenter._t('components.btn_download', 'Download');
            const actionBtn = (!ytOk || !denoOk) && !anyBusy
                ? `<button type="button" class="btn btn-secondary settings-comp-btn" data-diag-ytdlp="1">${esc(btnText)}</button>`
                : '';

            return `
                <div class="diag-comp-item">
                    <span>${esc(HelpCenter._t('components.ytdlp_name', 'yt-dlp Extraction Engine'))}</span>
                    <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;justify-content:flex-end;">
                        <span class="help-status-pill ${ytClass}">${esc(ytText)}</span>
                        <span class="help-status-pill ${denoClass}">${esc(denoText)}</span>
                        ${actionBtn}
                    </div>
                </div>
            `;
        };
        const appVerText = data.app_version ? `v${data.app_version}` : '';

        grid.innerHTML = `
            <div class="help-diag-card">
                <div class="help-diag-label">
                    <span>${esc(HelpCenter._t('help.diag_conn_label', 'Telegram Connection'))}</span>
                    <span class="help-status-pill ${connOk ? 'is-ok' : 'is-bad'}">${esc(connOk ? HelpCenter._t('help.diag_conn_ok', 'Connected') : HelpCenter._t('help.diag_conn_bad', 'Disconnected'))}</span>
                </div>
                <div class="help-diag-sub">${esc(HelpCenter._t('help.diag_relay_label', 'Share Relay'))}: ${esc(relayReady ? HelpCenter._t('help.diag_relay_ready', 'Ready') : HelpCenter._t('help.diag_relay_not_ready', 'Not Ready'))}</div>
            </div>
            <div class="help-diag-card">
                <div class="help-diag-label">
                    <span>${esc(HelpCenter._t('help.diag_sync_label', 'Cloud Metadata Sync'))}</span>
                    <span class="help-status-pill ${pendingSync ? 'is-warn' : 'is-ok'}">${esc(pendingSync ? HelpCenter._t('help.diag_sync_pending', 'Pending') : HelpCenter._t('help.diag_sync_clean', 'Synced'))}</span>
                </div>
                <div class="help-diag-sub">${appVerText ? `TDrive ${esc(appVerText)} · ` : ''}${esc(data.platform || '')} · Python ${esc(data.python_version || '')}</div>
            </div>
            <div class="help-diag-card">
                <div class="help-diag-label"><span>${esc(HelpCenter._t('help.diag_storage_label', 'Storage Groups'))}</span></div>
                <div class="help-diag-value">${esc(storageVal)}</div>
                <div class="help-diag-sub tabular">${esc(storageSub)}</div>
            </div>
            <div class="help-diag-card">
                <div class="help-diag-label"><span>${esc(HelpCenter._t('help.diag_bots_label', 'Worker Bot Pool'))}</span></div>
                <div class="help-diag-value">${esc(botsVal)}</div>
                <div class="help-diag-sub tabular">${esc(HelpCenter._t('help.diag_cache_label', 'Local Cache'))}: ${esc(fmtBytes(totalCache))} (${esc(cacheSub)})</div>
            </div>
            <div class="help-diag-card" style="grid-column: 1 / -1;">
                <div class="help-diag-label"><span>${esc(HelpCenter._t('help.diag_components_label', 'Runtime Components'))}</span></div>
                <div class="diag-comp-list">
                    ${renderCompLine('vlc', HelpCenter._t('components.vlc_name', 'VLC Media Engine'))}
                    ${renderCompLine('LibreOffice', HelpCenter._t('components.libreoffice_name', 'LibreOffice Document Engine'))}
                    ${renderCompLine('ffmpeg', HelpCenter._t('components.ffmpeg_name', 'FFmpeg Muxing Engine'))}
                    ${renderYtDlpLine(data.ingest_tools || {})}
                </div>
            </div>
        `;

        grid.querySelectorAll('[data-diag-comp]').forEach((btn) => {
            btn.addEventListener('click', () => {
                const compId = btn.dataset.diagComp;
                if (typeof SystemManager !== 'undefined') {
                    SystemManager.ensureComponentAndRetry(compId, () => HelpCenter.refreshDiagnostics());
                }
            });
        });
        grid.querySelectorAll('[data-diag-ytdlp]').forEach((btn) => {
            btn.addEventListener('click', async () => {
                btn.disabled = true;
                try {
                    if (typeof ApiService?.updateYtDlp === 'function') {
                        const upd = await ApiService.updateYtDlp(true);
                        if (upd && !upd.success && typeof UIManager !== 'undefined') {
                            UIManager.handleBackendError(upd);
                        }
                    }
                    await HelpCenter.refreshDiagnostics();
                    if (typeof SystemManager?.refreshSettingsComponents === 'function') {
                        SystemManager.refreshSettingsComponents();
                    }
                } finally {
                    btn.disabled = false;
                }
            });
        });
    },

    applyLiveComponentProgress(payload) {
        if (!payload || !payload.component || !HelpCenter._lastDiagnostics) return;
        const name = payload.component;
        const nextStatus = payload.status || 'downloading';
        if (name === 'yt-dlp' || name === 'deno') {
            const tools = HelpCenter._lastDiagnostics.ingest_tools || {};
            const key = name === 'yt-dlp' ? 'ytdlp' : 'deno';
            const prev = tools[key] || {};
            HelpCenter._lastDiagnostics.ingest_tools = {
                ...tools,
                [key]: {
                    ...prev,
                    status: nextStatus,
                    progress: Number(payload.progress ?? prev.progress ?? 0),
                    downloaded_bytes: Number(payload.downloaded_bytes ?? prev.downloaded_bytes ?? 0),
                    total_bytes: Number(payload.total_bytes ?? prev.total_bytes ?? 0),
                    speed_bps: Number(payload.speed_bps ?? 0),
                    installed: nextStatus === 'installed' ? true : Boolean(prev.installed),
                    version: payload.version || prev.version || '',
                    error_code: payload.error_code || '',
                },
            };
        } else {
            const comps = HelpCenter._lastDiagnostics.components || {};
            const prev = comps[name] || { id: name };
            HelpCenter._lastDiagnostics.components = {
                ...comps,
                [name]: {
                    ...prev,
                    status: nextStatus,
                    progress: Number(payload.progress ?? prev.progress ?? 0),
                    downloaded_bytes: Number(payload.downloaded_bytes ?? prev.downloaded_bytes ?? 0),
                    total_bytes: Number(payload.total_bytes ?? prev.total_bytes ?? 0),
                    speed_bps: Number(payload.speed_bps ?? 0),
                    resumable: Boolean(payload.resumable),
                    installed: nextStatus === 'installed' ? true : Boolean(prev.installed),
                    error_code: payload.error_code || '',
                },
            };
        }
        if (HelpCenter.isOpen() && HelpCenter._activeTab === 'diagnostics') {
            HelpCenter.renderDiagnostics(HelpCenter._lastDiagnostics);
        }
    },

    async handleForceSync() {
        const btn = document.getElementById('help-sync-now-btn');
        if (btn) btn.disabled = true;
        try {
            const res = await ApiService.forceCloudSync();
            if (res && res.success) {
                ToastManager?.success?.(HelpCenter._t('help.diag_sync_ok_toast', 'Cloud sync completed'));
                await HelpCenter.refreshDiagnostics();
            } else if (typeof UIManager !== 'undefined') {
                UIManager.handleBackendError(res);
            }
        } catch (err) {
            console.error('Manual cloud sync failed:', err);
        } finally {
            if (btn) btn.disabled = false;
        }
    },

    async handleClearCache() {
        const btn = document.getElementById('help-clear-cache-btn');
        if (btn) btn.disabled = true;
        try {
            const res = await ApiService.clearPreviewCache();
            if (res && res.success) {
                const sizeText = (typeof UIManager !== 'undefined' && UIManager.formatBytes)
                    ? UIManager.formatBytes(Number(res.freed_bytes || 0))
                    : `${Number(res.freed_bytes || 0)} B`;
                const msg = HelpCenter._t('help.diag_cache_cleared_toast', 'Cleared {count} cached entries ({size} freed)')
                    .replace('{count}', String(res.cleared_entries || 0))
                    .replace('{size}', sizeText);
                ToastManager?.info?.(msg);
                await HelpCenter.refreshDiagnostics();
            } else if (typeof UIManager !== 'undefined') {
                UIManager.handleBackendError(res);
            }
        } catch (err) {
            console.error('Clear preview cache failed:', err);
        } finally {
            if (btn) btn.disabled = false;
        }
    },

    async handleOpenLogs() {
        try {
            const ok = await ApiService.openLogsFolder();
            if (!ok) {
                ToastManager?.warning?.(HelpCenter._t('help.diag_logs_failed', 'Failed to open logs folder'));
            }
        } catch (err) {
            console.error('Open logs folder failed:', err);
        }
    },

    async handleCopyDiagnostics() {
        const data = HelpCenter._lastDiagnostics || await (async () => {
            await HelpCenter.refreshDiagnostics();
            return HelpCenter._lastDiagnostics;
        })();
        if (!data) return;

        const comps = data.components || {};
        const tools = data.ingest_tools || {};
        const yt = tools.ytdlp || {};
        const deno = tools.deno || {};
        const ytLabel = yt.installed
            ? `${Boolean(yt.installed)}${yt.version ? ` (v${yt.version})` : ''}`
            : 'false';
        const reportLines = [
            '=== TDrive Diagnostics Report ===',
            `App Version: v${data.app_version || 'unknown'}`,
            `Platform: ${data.platform} (Python ${data.python_version})`,
            `Telegram Connected: ${Boolean(data.connected)}`,
            `Share Relay Ready: ${Boolean(data.relay_ready)}`,
            `Active Storage Group: #${data.active_group_index} / ${data.storage_groups_count} (Msgs: ${data.group_msg_count}/${data.max_group_messages})`,
            `Worker Bots: ${data.worker_bots_connected} / ${data.worker_bots_total}`,
            `Pending DB Sync: ${Boolean(data.has_pending_db_sync)}`,
            `Preview Cache Bytes: ${data.preview_cache_bytes}`,
            `Thumb Cache Bytes: ${data.thumb_cache_bytes}`,
            `VLC Engine Installed: ${Boolean(comps.vlc?.installed)}`,
            `LibreOffice Engine Installed: ${Boolean(comps.LibreOffice?.installed)}`,
            `FFmpeg Engine Installed: ${Boolean(comps.ffmpeg?.installed)}`,
            `yt-dlp Engine Installed: ${ytLabel}`,
            `Deno Runtime Installed: ${Boolean(deno.installed)}`,
        ];
        const ok = await ApiService.copyToClipboard(reportLines.join('\n'));
        if (ok) {
            ToastManager?.success?.(HelpCenter._t('help.diag_copied_toast', 'Diagnostics report copied'));
        }
    },
};
