/**
 * @fileoverview Application version checking, update modal, and installer launch controller.
 * Exposed as a method bag merged onto SystemManager via Object.assign.
 */
const SystemUpdateController = {
    async _runStartupUpdateCheck() {
        if (SystemManager._updateCheckInFlight) return;
        SystemManager._updateCheckInFlight = true;
        try {
            if (typeof ApiService?.getSettings !== 'function') return;
            const settings = await ApiService.getSettings();
            const enabled = settings.autoCheckUpdates !== false;
            if (!enabled) return;
            await SystemManager.checkForUpdates(false);
        } catch (err) {
            console.debug('Startup update check skipped:', err);
        } finally {
            SystemManager._updateCheckInFlight = false;
        }
    },

    renderSettingsVersion() {
        const verEl = document.getElementById('settings-app-version');
        if (verEl && SystemManager._appVersion) {
            verEl.textContent = `v${SystemManager._appVersion}`;
        }
    },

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
                } else if (!res.is_skipped && SystemManager._lastNotifiedUpdateVersion !== res.latest_version) {
                    SystemManager._lastNotifiedUpdateVersion = res.latest_version;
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
                SystemManager._lastNotifiedUpdateVersion = null;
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
                    const baseLabel = SystemManager._t('update.btn_download', 'Download Update');
                    const deltaSuffix = info.update_package_type === 'delta'
                        ? ` · ${SystemManager._t('update.badge_delta', 'Incremental Update')}`
                        : '';
                    dlBtn.textContent = `${baseLabel}${deltaSuffix}${sizeSuffix}`;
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
};
