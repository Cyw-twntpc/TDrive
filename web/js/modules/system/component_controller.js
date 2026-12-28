/**
 * @fileoverview Runtime vendor component & ingest engine status/download controller.
 * Exposed as a method bag merged onto SystemManager via Object.assign.
 */
const SystemComponentController = {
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
        document.getElementById('comp-dl-footer')?.classList.add('hidden');

        modal.classList.remove('hidden');
        return await SystemManager._startComponentDownload(componentName, Boolean(options?.reinstall));
    },

    async _startComponentDownload(componentName, reinstall = false) {
        if (SystemManager._componentBusy) return;
        SystemManager._componentBusy = true;

        SystemManager._activeComponentReinstall = Boolean(reinstall);
        const retryBtn = document.getElementById('comp-dl-retry-btn');
        const cancelBtn = document.getElementById('comp-dl-cancel-btn');
        const footerEl = document.getElementById('comp-dl-footer');
        const errorEl = document.getElementById('comp-dl-error');
        retryBtn?.classList.add('hidden');
        footerEl?.classList.add('hidden');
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
                footerEl?.classList.remove('hidden');
            }
            return res;
        } catch (err) {
            if (errorEl) {
                errorEl.textContent = err?.message || 'Download failed.';
                errorEl.classList.remove('hidden');
            }
            retryBtn?.classList.remove('hidden');
            footerEl?.classList.remove('hidden');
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
};
