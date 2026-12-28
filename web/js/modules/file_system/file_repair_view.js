/**
 * @fileoverview Manual file health inspection and repair modal controller.
 * Closing the modal (X, backdrop click, or Escape) hides the UI while repair continues in background.
 * Only clicking the explicit Abort button cancels the running backend repair task.
 */
const FileRepairView = {
    _bound: false,
    _running: false,
    _aborting: false,
    _activeRequestId: null,
    _lastItems: [],
    _lastReport: null,
    _onItemUpdated: null,
    _apiService: null,

    _t(key, fallback = '') {
        if (typeof window.t === 'function') {
            const val = window.t(key);
            if (val && val !== key) return val;
        }
        return fallback;
    },

    _esc(text) {
        if (typeof UIManager !== 'undefined' && typeof UIManager.escapeHtml === 'function') {
            return UIManager.escapeHtml(text);
        }
        return String(text ?? '')
            .replace(/&/g, '&amp;')
            .replace(/</g, '&lt;')
            .replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;')
            .replace(/'/g, '&#39;');
    },

    _ensureBound() {
        if (FileRepairView._bound) return;
        const modal = document.getElementById('file-repair-modal');
        if (!modal) return;
        FileRepairView._bound = true;

        const hideModal = () => FileRepairView.hideModal();
        document.getElementById('file-repair-close-btn')?.addEventListener('click', hideModal);
        document.getElementById('file-repair-done-btn')?.addEventListener('click', hideModal);
        document.getElementById('file-repair-abort-btn')?.addEventListener('click', () => {
            FileRepairView.abortCurrentRun();
        });
        document.getElementById('file-repair-retry-btn')?.addEventListener('click', () => {
            const failedItems = (FileRepairView._lastReport?.items || [])
                .filter(it => it && it.status === 'failed')
                .map(it => ({ id: it.map_id, type: 'file', name: it.name }));
            if (failedItems.length > 0) {
                FileRepairView.openAndRun(failedItems, {
                    apiService: FileRepairView._apiService,
                    onItemUpdated: FileRepairView._onItemUpdated,
                });
            }
        });

        if (typeof UIManager !== 'undefined' && typeof UIManager.bindBackdropClose === 'function') {
            UIManager.bindBackdropClose(modal, hideModal, { stopPropagation: true });
        }

        document.addEventListener('keydown', (e) => {
            if (e.key !== 'Escape') return;
            const currentModal = document.getElementById('file-repair-modal');
            if (!currentModal || currentModal.classList.contains('hidden')) return;
            e.preventDefault();
            e.stopPropagation();
            hideModal();
        }, true);
    },

    showModal() {
        FileRepairView._ensureBound();
        if (typeof UIManager !== 'undefined' && typeof UIManager.toggleModal === 'function') {
            UIManager.toggleModal('file-repair-modal', true);
        } else {
            document.getElementById('file-repair-modal')?.classList.remove('hidden');
        }
    },

    /** Hide modal without cancelling the active background repair job. */
    hideModal() {
        if (typeof UIManager !== 'undefined' && typeof UIManager.toggleModal === 'function') {
            UIManager.toggleModal('file-repair-modal', false);
        } else {
            document.getElementById('file-repair-modal')?.classList.add('hidden');
        }
    },

    /** Explicitly cancel the active backend repair request. */
    async abortCurrentRun() {
        if (!FileRepairView._running || !FileRepairView._activeRequestId || FileRepairView._aborting) {
            return false;
        }
        FileRepairView._aborting = true;
        const abortBtn = document.getElementById('file-repair-abort-btn');
        if (abortBtn) {
            abortBtn.disabled = true;
            abortBtn.textContent = FileRepairView._t('repair.btn_aborting', 'Aborting...');
        }
        const api = FileRepairView._apiService || (typeof ApiService !== 'undefined' ? ApiService : null);
        if (api && typeof api.cancelRequest === 'function') {
            try {
                await api.cancelRequest(FileRepairView._activeRequestId);
                return true;
            } catch (err) {
                console.error('Failed to abort file repair:', err);
            }
        }
        return false;
    },

    _statusMeta(status) {
        const map = {
            pending: { cls: 'is-muted', label: FileRepairView._t('repair.status_pending', 'Pending') },
            checking: { cls: 'is-info', label: FileRepairView._t('repair.status_checking', 'Checking') },
            repairing: { cls: 'is-info', label: FileRepairView._t('repair.status_repairing', 'Repairing') },
            healthy: { cls: 'is-ok', label: FileRepairView._t('repair.status_healthy', 'Healthy') },
            repaired: { cls: 'is-ok', label: FileRepairView._t('repair.status_repaired', 'Repaired') },
            non_media: { cls: 'is-warn', label: FileRepairView._t('repair.status_non_media', 'Skipped') },
            skipped: { cls: 'is-muted', label: FileRepairView._t('repair.status_skipped', 'Skipped') },
            failed: { cls: 'is-danger', label: FileRepairView._t('repair.status_failed', 'Failed') },
            cancelled: { cls: 'is-warn', label: FileRepairView._t('repair.status_cancelled', 'Aborted') },
        };
        return map[status] || map.pending;
    },

    _formatIssue(code) {
        const translated = FileRepairView._t(`repair.issue_${code}`, '');
        return translated || code;
    },

    _updateFooterButtons({ running, failedCount = 0 }) {
        const abortBtn = document.getElementById('file-repair-abort-btn');
        const retryBtn = document.getElementById('file-repair-retry-btn');
        const doneBtn = document.getElementById('file-repair-done-btn');
        if (abortBtn) {
            abortBtn.classList.toggle('hidden', !running);
            abortBtn.disabled = FileRepairView._aborting;
            if (!FileRepairView._aborting) {
                abortBtn.textContent = FileRepairView._t('repair.btn_abort', 'Abort Repair');
            }
        }
        if (retryBtn) {
            retryBtn.classList.toggle('hidden', running || failedCount <= 0);
        }
        if (doneBtn) {
            doneBtn.classList.toggle('hidden', running);
        }
    },

    _renderSummary({ stage = 'scanning', total = 0, checked = 0, healthy = 0, repaired = 0, failed = 0, cancelled = false }) {
        const pct = total > 0 ? Math.min(100, Math.round((checked / total) * 100)) : (stage === 'done' ? 100 : 0);
        const fillEl = document.getElementById('file-repair-progress-fill');
        const pctEl = document.getElementById('file-repair-percent');
        const stageEl = document.getElementById('file-repair-stage-text');

        if (fillEl) fillEl.style.width = `${pct}%`;
        if (pctEl) pctEl.textContent = `${pct}%`;
        if (stageEl) {
            if (cancelled || stage === 'cancelled') {
                stageEl.textContent = FileRepairView._t('repair.stage_cancelled', 'Repair aborted');
            } else if (stage === 'done') {
                stageEl.textContent = FileRepairView._t('repair.stage_done', 'Check and repair complete');
            } else if (stage === 'repairing') {
                stageEl.textContent = FileRepairView._t('repair.stage_repairing', 'Repairing files...');
            } else if (stage === 'checking') {
                stageEl.textContent = FileRepairView._t('repair.stage_checking', 'Checking files...');
            } else {
                stageEl.textContent = FileRepairView._t('repair.stage_scanning', 'Scanning selected files...');
            }
        }

        const setText = (id, val) => {
            const el = document.getElementById(id);
            if (el) el.textContent = String(val);
        };
        setText('file-repair-stat-total', total);
        setText('file-repair-stat-healthy', healthy);
        setText('file-repair-stat-repaired', repaired);
        setText('file-repair-stat-failed', failed);
    },

    _renderItemList(items) {
        const listEl = document.getElementById('file-repair-list');
        if (!listEl) return;
        listEl.innerHTML = '';
        if (!Array.isArray(items) || items.length === 0) {
            const empty = document.createElement('div');
            empty.className = 'file-repair-empty';
            empty.textContent = FileRepairView._t('repair.empty_targets', 'No eligible files to inspect.');
            listEl.appendChild(empty);
            return;
        }
        items.forEach((it) => {
            const row = document.createElement('div');
            row.className = 'file-repair-row';
            row.dataset.mapId = String(it.map_id);
            const meta = FileRepairView._statusMeta(it.status);
            const issuesText = Array.isArray(it.issues) && it.issues.length > 0
                ? it.issues.map(c => FileRepairView._formatIssue(c)).join(' · ')
                : FileRepairView._t('repair.no_issues', 'No issues detected');
            row.innerHTML = `
                <div class="file-repair-row-main">
                    <div class="file-repair-row-name">${FileRepairView._esc(it.name || '')}</div>
                    <div class="file-repair-row-detail">${FileRepairView._esc(it.status === 'pending' ? '' : issuesText)}</div>
                </div>
                <span class="component-status-pill ${meta.cls}">${FileRepairView._esc(meta.label)}</span>
            `;
            listEl.appendChild(row);
        });
    },

    _applyProgress(payload) {
        if (!payload || typeof payload !== 'object') return;
        if (!FileRepairView._lastReport) {
            FileRepairView._lastReport = { items: [] };
        }
        if (Array.isArray(payload.items)) {
            FileRepairView._lastReport.items = payload.items.map(it => ({ ...it }));
        } else if (payload.item && payload.item.map_id !== undefined) {
            const idx = FileRepairView._lastReport.items.findIndex(
                it => Number(it.map_id) === Number(payload.item.map_id)
            );
            if (idx >= 0) {
                FileRepairView._lastReport.items[idx] = { ...FileRepairView._lastReport.items[idx], ...payload.item };
            } else {
                FileRepairView._lastReport.items.push({ ...payload.item });
            }
            if (payload.stage === 'item_done' && typeof FileRepairView._onItemUpdated === 'function') {
                FileRepairView._onItemUpdated(payload.item);
            }
        }
        FileRepairView._renderSummary(payload);
        FileRepairView._renderItemList(FileRepairView._lastReport.items);
    },

    async openAndRun(items, options = {}) {
        FileRepairView._ensureBound();
        if (FileRepairView._running) {
            FileRepairView.showModal();
            if (typeof ToastManager !== 'undefined' && typeof ToastManager.info === 'function') {
                ToastManager.info(FileRepairView._t('repair.toast_already_running', 'A repair task is already running in the background.'));
            }
            return FileRepairView._lastReport;
        }

        const cleanItems = (items || []).filter(i => i && i.type === 'file');
        if (cleanItems.length === 0) return null;

        FileRepairView._apiService = options.apiService || (typeof ApiService !== 'undefined' ? ApiService : null);
        FileRepairView._onItemUpdated = typeof options.onItemUpdated === 'function' ? options.onItemUpdated : null;
        FileRepairView._running = true;
        FileRepairView._aborting = false;
        FileRepairView._activeRequestId = null;
        FileRepairView._lastItems = cleanItems;
        FileRepairView._lastReport = {
            total: cleanItems.length,
            checked: 0,
            healthy: 0,
            repaired: 0,
            failed: 0,
            items: cleanItems.map(i => ({
                map_id: i.id,
                name: i.name || '',
                status: 'pending',
                issues: [],
            })),
        };

        FileRepairView._renderSummary({
            stage: 'scanning',
            total: cleanItems.length,
            checked: 0,
            healthy: 0,
            repaired: 0,
            failed: 0,
        });
        FileRepairView._renderItemList(FileRepairView._lastReport.items);
        FileRepairView._updateFooterButtons({ running: true });
        FileRepairView.showModal();

        let result = null;
        try {
            const api = FileRepairView._apiService;
            if (!api || typeof api.repairFiles !== 'function') {
                throw new Error('repairFiles API unavailable');
            }
            result = await api.repairFiles(
                cleanItems.map(i => ({ id: i.id, type: 'file' })),
                {
                    onRequestId: (rid) => {
                        FileRepairView._activeRequestId = rid;
                    },
                    onProgress: (prog) => FileRepairView._applyProgress(prog),
                }
            );
            if (result && Array.isArray(result.items)) {
                FileRepairView._lastReport = result;
                if (typeof FileRepairView._onItemUpdated === 'function') {
                    result.items.forEach(it => {
                        if (it.thumb_url || it.preview_msg_id) FileRepairView._onItemUpdated(it);
                    });
                }
                FileRepairView._renderSummary({
                    stage: result.cancelled ? 'cancelled' : 'done',
                    total: result.total ?? result.items.length,
                    checked: result.checked ?? result.items.length,
                    healthy: result.healthy ?? 0,
                    repaired: result.repaired ?? 0,
                    failed: result.failed ?? 0,
                    cancelled: Boolean(result.cancelled),
                });
                FileRepairView._renderItemList(result.items);
            } else if (result && result.error_code === 'CANCELLED') {
                FileRepairView._renderSummary({
                    ...(FileRepairView._lastReport || {}),
                    stage: 'cancelled',
                    cancelled: true,
                });
            }
        } catch (err) {
            console.error('File repair failed:', err);
            result = { success: false, error_code: 'TASK_FAILED' };
        } finally {
            FileRepairView._running = false;
            FileRepairView._aborting = false;
            FileRepairView._activeRequestId = null;
            const failedCount = Number(result?.failed ?? FileRepairView._lastReport?.failed ?? 0);
            FileRepairView._updateFooterButtons({ running: false, failedCount });
        }

        const modalEl = document.getElementById('file-repair-modal');
        const isHidden = !modalEl || modalEl.classList.contains('hidden');
        if (isHidden && typeof ToastManager !== 'undefined' && typeof ToastManager.show === 'function') {
            const isCancelled = Boolean(result?.cancelled || result?.error_code === 'CANCELLED');
            const msg = isCancelled
                ? FileRepairView._t('repair.toast_aborted', 'File repair was aborted.')
                : FileRepairView._t('repair.toast_complete', 'Repair complete: {repaired} repaired, {healthy} healthy, {failed} failed.')
                    .replace('{repaired}', String(result?.repaired ?? 0))
                    .replace('{healthy}', String(result?.healthy ?? 0))
                    .replace('{failed}', String(result?.failed ?? 0));
            ToastManager.show(msg, {
                type: isCancelled ? 'warning' : ((result?.failed || 0) > 0 ? 'warning' : 'success'),
                duration: 6000,
                actionLabel: FileRepairView._t('repair.btn_view_report', 'View Report'),
                onAction: () => FileRepairView.showModal(),
            });
        }
        return result;
    },
};

if (typeof window !== 'undefined') {
    window.FileRepairView = FileRepairView;
}
