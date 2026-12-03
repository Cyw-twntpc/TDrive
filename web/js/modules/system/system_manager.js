/**
 * @fileoverview Manages runtime vendor component downloads (VLC, LibreOffice) with
 * resumable SHA-256 verification and user-controlled application version updates.
 */
const SystemManager = {
    _initialized: false,
    _appVersion: '',
    _components: {},
    _activeComponentModal: null,
    _activeComponentRetryFn: null,
    _componentBusy: false,
    _latestUpdateInfo: null,
    _updateDownloading: false,
    _settingsRefreshPromise: null,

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
        setTimeout(() => {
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
        const existing = SystemManager._components[name] || { id: name };
        SystemManager._components[name] = {
            ...existing,
            status: payload.status || existing.status,
            progress: Number(payload.progress ?? existing.progress ?? 0),
            downloaded_bytes: Number(payload.downloaded_bytes ?? existing.downloaded_bytes ?? 0),
            total_bytes: Number(payload.total_bytes ?? existing.total_bytes ?? 0),
            speed_bps: Number(payload.speed_bps ?? 0),
            resumable: Boolean(payload.resumable),
            installed: payload.status === 'installed' ? true : Boolean(existing.installed),
            error_code: payload.error_code || '',
        };
        SystemManager.renderSettingsComponents();

        if (SystemManager._activeComponentModal === name) {
            SystemManager._renderComponentModalProgress(payload);
        }
    },

    renderSettingsComponents() {
        const container = document.getElementById('settings-components-list');
        if (!container) return;

        const order = ['vlc', 'LibreOffice'];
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
                        <div class="settings-component-sub">${SystemManager._esc(meta.desc)} ${sizeHint ? `(${SystemManager._esc(sizeHint)})` : ''}</div>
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
        // Never discard partial progress on retry; always resume if possible
        SystemManager._startComponentDownload(SystemManager._activeComponentModal, false);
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

    _formatInlineMarkdown(escapedText) {
        const stashed = [];
        const stashToken = (html) => {
            const token = `\x00MD${stashed.length}\x00`;
            stashed.push(html);
            return token;
        };

        // 1. Stash inline code spans first so inner symbols/URLs are preserved verbatim
        let text = escapedText.replace(/`([^`\n]+)`/g, (_m, code) =>
            stashToken(`<code class="update-md-code">${code}</code>`)
        );

        // 2. Stash explicit Markdown links [label](https?://...)
        text = text.replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g, (_m, label, url) =>
            stashToken(`<a class="update-md-link" href="${url}" data-external-url="${url}">${label}</a>`)
        );

        // 3. Stash remaining bare https?:// URLs, trimming trailing punctuation
        text = text.replace(/(https?:\/\/[^\s<]+)/g, (match) => {
            let url = match;
            let suffix = '';
            while (/[.,;:!?)\]]$/.test(url)) {
                suffix = url.slice(-1) + suffix;
                url = url.slice(0, -1);
            }
            if (!url) return match;
            return `${stashToken(`<a class="update-md-link" href="${url}" data-external-url="${url}">${url}</a>`)}${suffix}`;
        });

        // 4. Inline emphasis & strikethrough (protect snake_case identifiers from _..._)
        text = text
            .replace(/\*\*\*([^*]+)\*\*\*/g, '<strong><em>$1</em></strong>')
            .replace(/\*\*([^*\n]+)\*\*/g, '<strong>$1</strong>')
            .replace(/__([^_\n]+)__/g, '<strong>$1</strong>')
            .replace(/~~([^~\n]+)~~/g, '<del>$1</del>')
            .replace(/(^|[^\*])\*([^*\n]+)\*(?!\*)/g, '$1<em>$2</em>')
            .replace(/(^|[^a-zA-Z0-9_])_([^_\n]+)_(?=[^a-zA-Z0-9_]|$)/g, '$1<em>$2</em>');

        // 5. Restore stashed inline code & link HTML
        return text.replace(/\x00MD(\d+)\x00/g, (_m, idx) => stashed[Number(idx)] ?? '');
    },

    _formatReleaseNotesHtml(rawNotes) {
        const escaped = SystemManager._esc(rawNotes || SystemManager._t('update.no_release_notes', 'Bug fixes and improvements.'));
        const lines = escaped.split(/\r?\n/);
        const htmlParts = [];
        let listTag = '';
        let inCodeBlock = false;
        let codeLines = [];

        const closeList = () => {
            if (listTag) {
                htmlParts.push(`</${listTag}>`);
                listTag = '';
            }
        };

        for (const rawLine of lines) {
            const trimmed = rawLine.trim();

            if (trimmed.startsWith('```')) {
                closeList();
                if (!inCodeBlock) {
                    inCodeBlock = true;
                    codeLines = [];
                } else {
                    htmlParts.push(`<pre class="update-md-pre"><code>${codeLines.join('\n')}</code></pre>`);
                    inCodeBlock = false;
                    codeLines = [];
                }
                continue;
            }

            if (inCodeBlock) {
                codeLines.push(rawLine);
                continue;
            }

            if (!trimmed) {
                closeList();
                continue;
            }

            if (/^(?:---+|\*\*\*+|___+)$/.test(trimmed)) {
                closeList();
                htmlParts.push('<hr class="update-md-hr">');
                continue;
            }

            const headingMatch = trimmed.match(/^(#{1,6})\s+(.+)$/);
            if (headingMatch) {
                closeList();
                const level = headingMatch[1].length <= 2 ? 'h3' : 'h4';
                const cls = level === 'h3' ? 'update-md-h2' : 'update-md-h3';
                htmlParts.push(`<${level} class="${cls}">${SystemManager._formatInlineMarkdown(headingMatch[2])}</${level}>`);
                continue;
            }

            if (trimmed.startsWith('&gt;')) {
                closeList();
                const quoteBody = trimmed.replace(/^&gt;\s?/, '');
                htmlParts.push(`<blockquote class="update-md-quote">${SystemManager._formatInlineMarkdown(quoteBody)}</blockquote>`);
                continue;
            }

            if (/^[-*+]\s+/.test(trimmed)) {
                if (listTag && listTag !== 'ul') closeList();
                if (!listTag) {
                    htmlParts.push('<ul>');
                    listTag = 'ul';
                }
                htmlParts.push(`<li>${SystemManager._formatInlineMarkdown(trimmed.replace(/^[-*+]\s+/, ''))}</li>`);
                continue;
            }

            if (/^\d+\.\s+/.test(trimmed)) {
                if (listTag && listTag !== 'ol') closeList();
                if (!listTag) {
                    htmlParts.push('<ol>');
                    listTag = 'ol';
                }
                htmlParts.push(`<li>${SystemManager._formatInlineMarkdown(trimmed.replace(/^\d+\.\s+/, ''))}</li>`);
                continue;
            }

            closeList();
            htmlParts.push(`<p>${SystemManager._formatInlineMarkdown(trimmed)}</p>`);
        }

        if (inCodeBlock && codeLines.length) {
            htmlParts.push(`<pre class="update-md-pre"><code>${codeLines.join('\n')}</code></pre>`);
        }
        closeList();
        return htmlParts.join('');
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
        const activeCount = (typeof TransferModel !== 'undefined' && Array.isArray(TransferModel.activeTasks))
            ? TransferModel.activeTasks.length
            : 0;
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
