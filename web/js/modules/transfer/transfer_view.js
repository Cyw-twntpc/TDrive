const TransferView = {
    currentTab: 'uploads',
    completedSort: { key: 'time', order: 'desc' },
    completedFilter: 'all',
    _completedListDirty: true,
    _showCompletedState: false,
    _lastSectionSigs: {},
    _lastSummarySig: null,

    updateAllUI() {
        TransferView.updateSummaryPanel();
        if (TransferManager.AppState?.currentPage === 'transfer') TransferView.renderDashboard();
        TransferView.updateMainFileListUI();
    },

    /** Format sidebar transfer speed so the numeric value is strictly at most 3 digits. */
    _formatSidebarSpeed(bytesPerSec) {
        if (typeof bytesPerSec !== 'number' || !Number.isFinite(bytesPerSec) || bytesPerSec <= 0) {
            return '-- B/s';
        }
        const units = ['B', 'KB', 'MB', 'GB', 'TB'];
        const k = 1024;
        let unitIndex = Math.max(0, Math.min(Math.floor(Math.log(bytesPerSec) / Math.log(k)), units.length - 1));
        let val = bytesPerSec / Math.pow(k, unitIndex);
        if (val >= 999.5 && unitIndex < units.length - 1) {
            unitIndex += 1;
            val = bytesPerSec / Math.pow(k, unitIndex);
        }
        let numStr;
        if (val >= 100) {
            numStr = String(Math.round(val));
        } else {
            numStr = String(parseFloat(val.toFixed(1)));
        }
        return `${numStr} ${units[unitIndex]}/s`;
    },

    updateSummaryPanel() {
        const panel = document.getElementById('sidebar-transfer-status');
        if (!panel) return;
        const titleEl = document.getElementById('sidebar-transfer-title');
        const speedEl = document.getElementById('sidebar-transfer-speed');
        const barEl = document.getElementById('sidebar-transfer-bar');

        let hasAny = false, totalSize = 0, totalProgress = 0, currentSpeed = 0, activeCount = 0;
        let activeUploads = 0, activeDownloads = 0, hasPaused = false, totalRemaining = 0;

        const scanTasks = (taskMap, isUpload) => {
            for (const task of taskMap.values()) {
                hasAny = true;
                if (task.status === 'failed' || task.status === 'cancelled') {
                    continue;
                }
                totalSize += task.size;
                const currentProgress = (task.status === 'completed') ? task.size : task.progress;
                totalProgress += currentProgress;

                if (task.status === 'transferring' || task.status === 'queued') {
                    activeCount++;
                    currentSpeed += (task.speed || 0);
                    totalRemaining += (task.size - task.progress);
                    if (isUpload) activeUploads++;
                    else activeDownloads++;
                } else if (task.status === 'paused') {
                    hasPaused = true;
                }
            }
        };
        scanTasks(TransferModel.uploads, true);
        scanTasks(TransferModel.downloads, false);

        if (!hasAny) {
            TransferView.setPanelToReadyState();
            return;
        }

        let stateMode = 'idle';
        let iconClass = '';
        let titleText = '';
        let speedText = '-- B/s';
        let badgeVisible = false;

        if (activeCount > 0) {
            stateMode = activeUploads > 0 && activeDownloads === 0
                ? 'upload'
                : (activeDownloads > 0 && activeUploads === 0 ? 'download' : 'mixed');
            iconClass = stateMode === 'upload'
                ? 'fas fa-cloud-upload-alt transfer-status-svg-icon'
                : (stateMode === 'download'
                    ? 'fas fa-cloud-download-alt transfer-status-svg-icon'
                    : 'fas fa-sync-alt fa-spin transfer-status-svg-icon');
            badgeVisible = true;
            titleText = window.t('transfer.status_active').replace('{count}', activeCount);
            speedText = TransferView._formatSidebarSpeed(currentSpeed);
        } else if (hasPaused) {
            stateMode = 'paused';
            iconClass = 'fas fa-pause transfer-status-svg-icon';
            titleText = window.t('transfer.status_paused');
        } else if ((totalSize > 0 && totalProgress >= totalSize) || (activeCount === 0 && TransferView._showCompletedState)) {
            stateMode = 'completed';
            iconClass = 'fas fa-check-circle transfer-status-svg-icon';
            titleText = window.t('transfer.status_completed');
        } else {
            TransferView.setPanelToReadyState();
            return;
        }

        const nextSig = `${stateMode}|${activeCount}|${titleText}|${speedText}`;
        if (TransferView._lastSummarySig !== nextSig) {
            TransferView._lastSummarySig = nextSig;
            panel.classList.remove('status-completed', 'transfer-active', 'upload-active', 'download-active', 'mixed-active');
            if (stateMode === 'completed') {
                panel.classList.add('status-completed');
            } else {
                panel.classList.add('transfer-active');
                if (stateMode === 'upload') panel.classList.add('upload-active');
                else if (stateMode === 'download') panel.classList.add('download-active');
                else if (stateMode === 'mixed') panel.classList.add('mixed-active');
            }
            const statusIconEl = panel.querySelector('.transfer-status-svg-icon');
            if (statusIconEl) statusIconEl.className = iconClass;
            const railBadgeEl = document.getElementById('rail-transfer-badge');
            if (railBadgeEl) {
                if (badgeVisible) {
                    railBadgeEl.textContent = String(activeCount);
                    railBadgeEl.classList.remove('hidden');
                } else {
                    railBadgeEl.classList.add('hidden');
                }
                window.syncNavRailState?.();
            }
            titleEl.textContent = titleText;
            speedEl.textContent = speedText;
        }

        let scale = 0;
        if (totalSize > 0) {
            scale = totalProgress / totalSize;
        } else if (activeCount === 0 && TransferView._showCompletedState) {
            scale = 1;
        }
        barEl.style.transform = `scaleX(${scale})`;
        TransferView.updateDashboardHero(currentSpeed, activeCount, totalRemaining);
    },

    setPanelToReadyState() {
        TransferView._lastSummarySig = null;
        const panel = document.getElementById('sidebar-transfer-status');
        if (!panel) return;
        panel.classList.remove('status-completed', 'status-failed', 'transfer-active', 'upload-active', 'download-active', 'mixed-active');
        const statusIconEl = panel.querySelector('.transfer-status-svg-icon');
        if (statusIconEl) statusIconEl.className = 'fas fa-exchange-alt transfer-status-svg-icon';
        const railBadgeEl = document.getElementById('rail-transfer-badge');
        if (railBadgeEl) {
            railBadgeEl.classList.add('hidden');
            window.syncNavRailState?.();
        }
        const titleEl = document.getElementById('sidebar-transfer-title');
        if (titleEl) titleEl.innerHTML = '&nbsp;';
        const speedEl = document.getElementById('sidebar-transfer-speed');
        if (speedEl) speedEl.textContent = '-- B/s';
        const barEl = document.getElementById('sidebar-transfer-bar');
        if (barEl) barEl.style.transform = 'scaleX(0)';
    },

    updateDashboardHero(currentSpeed, activeCount, allTasksOrRemaining) {
        const speedEl = document.getElementById('hero-total-speed');
        if (speedEl) speedEl.textContent = currentSpeed > 0 ? `${TransferManager.UIManager.formatBytes(currentSpeed)}/s` : '-- B/s';
        
        const etaEl = document.getElementById('hero-eta');
        if (etaEl) {
            let totalRemaining = 0;
            if (typeof allTasksOrRemaining === 'number') {
                totalRemaining = allTasksOrRemaining;
            } else if (Array.isArray(allTasksOrRemaining)) {
                allTasksOrRemaining.forEach(t => {
                    if (['transferring', 'queued'].includes(t.status)) {
                        totalRemaining += (t.size - t.progress);
                    }
                });
            }
            if (currentSpeed > 0 && totalRemaining > 0) {
                const seconds = Math.ceil(totalRemaining / currentSpeed);
                etaEl.textContent = seconds > 86400 ? window.t('transfer.eta_days') : new Date(seconds * 1000).toISOString().substr(11, 8);
            } else etaEl.textContent = '--:--:--';
        }
    },

    renderDashboard() {
        const container = document.getElementById('page-transfer');
        if (!container || container.classList.contains('hidden')) {
            return;
        }

        const liveView = document.getElementById('transfer-live-view');
        const completedView = document.getElementById('transfer-completed-view');
        
        if (TransferView.currentTab === 'completed') {
            liveView.classList.add('hidden');
            completedView.classList.remove('hidden');
            
            if (TransferView._completedListDirty) {
                TransferView._renderCompletedList();
            }
            return;
        }

        liveView.classList.remove('hidden');
        completedView.classList.add('hidden');

        const targetMap = (TransferView.currentTab === 'uploads') ? TransferModel.uploads : TransferModel.downloads;
        const activeTasks = [];
        const failedTasks = [];
        const queuedTasks = [];

        for (const task of targetMap.values()) {
            if (task.status === 'completed' || task.status === 'cancelled') continue; 
            
            if (task.status === 'failed') {
                failedTasks.push(task);
            } else if (['transferring', 'paused'].includes(task.status)) {
                activeTasks.push(task);
            } else if (['queued', 'pending'].includes(task.status)) {
                queuedTasks.push(task);
            }
        }

        TransferView._renderSection('active', activeTasks, TransferView._createActiveCard.bind(TransferView));
        TransferView._renderSection('failed', failedTasks, TransferView._createFailedCard.bind(TransferView));
        TransferView._renderSection('queued', queuedTasks, TransferView._createQueuedCard.bind(TransferView));
        
        const activeSection = document.getElementById('section-active');
        const failedSection = document.getElementById('section-failed');
        const queuedSection = document.getElementById('section-queued');

        if (activeSection) activeSection.classList.toggle('hidden', activeTasks.length === 0);
        if (failedSection) failedSection.classList.toggle('hidden', failedTasks.length === 0);
        if (queuedSection) queuedSection.classList.toggle('hidden', queuedTasks.length === 0);

        const countActive = document.getElementById('count-active');
        const countFailed = document.getElementById('count-failed');
        const countQueued = document.getElementById('count-queued');

        if (countActive) countActive.textContent = activeTasks.length;
        if (countFailed) countFailed.textContent = failedTasks.length;
        if (countQueued) countQueued.textContent = queuedTasks.length;

        if (activeTasks.length === 0 && failedTasks.length === 0 && queuedTasks.length === 0) {
            if (activeSection) {
                activeSection.classList.remove('hidden');
                const listActive = document.getElementById('list-active');
                if (listActive) TransferView.renderEmptyState(listActive);
            }
        }
    },

    renderEmptyState(container) {
        container.innerHTML = `
            <div class="empty-state">
                <i class="fas fa-tasks"></i>
                <p>${window.t('transfer.no_transfers')}</p>
            </div>
        `;
    },

    checkEmptyState() {
        const activeCount = [...TransferModel.uploads.values(), ...TransferModel.downloads.values()].filter(t => !['completed', 'cancelled'].includes(t.status)).length;
        if (activeCount === 0) {
             TransferView.renderDashboard();
        }
    },

    _renderSection(type, tasks, createCardFn) {
        const listEl = document.getElementById(`list-${type}`);
        if (!listEl) return;

        if (type !== 'active') {
            const sig = tasks.map(t => `${t.id}:${t.status}:${t.message || ''}:${t.speed || 0}`).join('|');
            if (TransferView._lastSectionSigs[type] === sig && listEl.children.length === tasks.length) {
                return;
            }
            TransferView._lastSectionSigs[type] = sig;
        }

        if (tasks.length > 0) {
            const emptyState = listEl.querySelector('.empty-state');
            if (emptyState) emptyState.remove();
        }

        const existingCards = new Map();
        listEl.querySelectorAll('[data-id]').forEach(el => existingCards.set(el.dataset.id, el));
        const activeIds = new Set(tasks.map(task => task.id));

        for (const [id, el] of existingCards.entries()) {
            if (!activeIds.has(id)) {
                el.remove();
            }
        }

        tasks.forEach((task, idx) => {
            let card = existingCards.get(task.id);
            if (card) {
                TransferView.renderTaskCard(task, card);
            } else {
                card = createCardFn(task);
            }
            const currentAtIndex = listEl.children[idx];
            if (card !== currentAtIndex) {
                listEl.insertBefore(card, currentAtIndex || null);
            }
        });
    },

    _getIngestMeta(task) {
        const strat = task.ingestStrategy || 'ytdlp_mux';
        const isLocal = task.saveMode === 'local' || task.type === 'download';
        const normalizedStage = task.stage === 'encrypting' ? 'uploading' : task.stage;
        const badgeMap = {
            ytdlp_mux: window.t('transfer.badge_ytdlp'),
            memory_stream: window.t('transfer.badge_stream'),
            sniffed_hls: window.t('transfer.badge_sniffed'),
            mse_capture: window.t('transfer.badge_mse_capture'),
            tg_forward: window.t('transfer.badge_tg_forward'),
            tg_encrypted: window.t('transfer.badge_tg_encrypted'),
            tg_local: window.t('transfer.badge_tg_local'),
        };
        const cloudStagesMap = {
            ytdlp_mux: ['resolving', 'fetching', 'muxing', 'uploading'],
            sniffed_hls: ['resolving', 'fetching', 'muxing', 'uploading'],
            memory_stream: ['resolving', 'fetching', 'uploading'],
            mse_capture: ['muxing', 'uploading'],
            tg_forward: ['forwarding'],
            tg_encrypted: ['fetching', 'uploading'],
            tg_local: ['fetching'],
        };
        const localStagesMap = {
            ytdlp_mux: ['resolving', 'fetching', 'muxing'],
            sniffed_hls: ['resolving', 'fetching', 'muxing'],
            memory_stream: ['resolving', 'fetching'],
            mse_capture: ['muxing'],
            tg_local: ['fetching'],
        };
        const stagesMap = isLocal ? localStagesMap : cloudStagesMap;
        const stageTextMap = {
            resolving: window.t('transfer.stage_resolving'),
            fetching: window.t('transfer.stage_fetching'),
            muxing: window.t('transfer.stage_muxing'),
            uploading: window.t('transfer.stage_uploading'),
            forwarding: window.t('transfer.stage_forwarding'),
        };
        return {
            badgeLabel: badgeMap[strat] || strat,
            stages: stagesMap[strat] || (isLocal ? ['resolving', 'fetching'] : ['resolving', 'fetching', 'uploading']),
            normalizedStage: normalizedStage || '',
            stageLabel: stageTextMap[normalizedStage] || normalizedStage || '',
        };
    },

    renderTaskCard(task, targetElement = null) {
        const el = targetElement || document.querySelector(`[data-id="${task.id}"]`);
        if (!el) return;

        const fill = el.querySelector('.progress-fill');
        if (fill) {
            const pct = task.size > 0
                ? (task.progress / task.size * 100)
                : Number(task.percentProgress || 0);
            fill.style.width = `${Math.max(0, Math.min(100, pct))}%`;
        }

        if (task.isWebIngest) {
            const meta = TransferView._getIngestMeta(task);
            const activeStage = meta.normalizedStage || meta.stages[0];
            const activeIdx = Math.max(0, meta.stages.indexOf(activeStage));
            el.querySelectorAll('.ingest-seg').forEach((seg, idx) => {
                const segStage = seg.dataset.stage;
                const isDone = task.status === 'completed' || idx < activeIdx;
                const isActive = task.status !== 'completed' && idx === activeIdx;
                const isIndet = isActive && ['resolving', 'muxing'].includes(segStage);
                seg.classList.toggle('is-done', isDone);
                seg.classList.toggle('is-active', isActive);
                seg.classList.toggle('is-indeterminate', isIndet);
                const segFill = seg.querySelector('.ingest-seg-fill');
                if (segFill) {
                    if (isDone) segFill.style.width = '100%';
                    else if (isIndet) segFill.style.width = '100%';
                    else if (isActive) {
                        const pct = Math.max(0, Math.min(100, Number(task.stageProgress || task.percentProgress || 0)));
                        segFill.style.width = `${pct}%`;
                    } else {
                        segFill.style.width = '0%';
                    }
                }
            });
            const stageEl = el.querySelector('.ingest-stage-label');
            if (stageEl) {
                if (task.status === 'transferring' && Number(task.sleepSeconds || 0) > 0) {
                    const sec = Math.max(1, Math.ceil(Number(task.sleepSeconds)));
                    stageEl.textContent = window.t('transfer.stage_sleeping').replace('{seconds}', String(sec));
                } else {
                    stageEl.textContent = meta.stageLabel;
                }
            }
        }

        const sizeEl = el.querySelector('.meta-size');
        if (sizeEl) sizeEl.textContent = `${TransferManager.UIManager.formatBytes(task.progress)} / ${TransferManager.UIManager.formatBytes(task.size)}`;

        const btn = el.querySelector('.btn-toggle');
        const speedEl = el.querySelector('.meta-speed');
        
        if (speedEl) {
            if (task.status === 'paused') {
                speedEl.textContent = task.message || window.t('transfer.lbl_paused');
                speedEl.style.color = '#f59e0b';
                if (btn && btn.dataset.lastStatus !== 'paused') {
                    btn.innerHTML = '<i class="fas fa-play"></i>';
                    btn.dataset.lastStatus = 'paused';
                }
            } else if (task.status === 'failed') {
                speedEl.textContent = window.t('transfer.lbl_failed');
                speedEl.style.color = 'var(--danger-color)';
                if (btn && btn.dataset.lastStatus !== 'failed') {
                    btn.innerHTML = '<i class="fas fa-redo"></i>';
                    btn.dataset.lastStatus = 'failed';
                }
            } else if (['queued', 'pending'].includes(task.status)) {
                speedEl.textContent = window.t('transfer.lbl_queued');
                speedEl.style.color = '';
                if (btn && btn.dataset.lastStatus !== 'queued') {
                    btn.innerHTML = '<i class="fas fa-pause"></i>'; 
                    btn.dataset.lastStatus = 'queued';
                }
            } else {
                speedEl.style.color = '';
                const speed = TransferManager.UIManager.formatBytes(task.speed || 0);
                let eta = '';
                if (task.speed > 0 && (task.size - task.progress) > 0) {
                    const sec = Math.ceil((task.size - task.progress) / task.speed);
                    eta = (sec > 60 ? window.t('transfer.eta_format_min').replace('{time}', Math.ceil(sec / 60)) : window.t('transfer.eta_format_sec').replace('{time}', sec));
                }
                speedEl.textContent = `${speed}/s${eta}`;
                
                if (btn && btn.dataset.lastStatus !== 'transferring') {
                    btn.innerHTML = '<i class="fas fa-pause"></i>';
                    btn.dataset.lastStatus = 'transferring';
                }
            }
        }
        const failedMsg = el.querySelector('.failed-msg');
        if (failedMsg && task.message) failedMsg.textContent = task.message;
    },

    toggleTaskState(id) {
        const result = TransferModel.findTask(id);
        if (!result) return;
        
        if (['paused', 'failed'].includes(result.task.status)) {
            TransferManager.resumeTask(id);
        } else {
            TransferManager.pauseTask(id);
        }
    },

    _createActiveCard(task) {
        const el = document.createElement('div');
        el.className = 'task-card-lg';
        el.dataset.id = task.id;
        el.dataset.type = task.type;
        const pathInfo = (task.type === 'upload') 
            ? `<i class="fas fa-file-upload"></i> ${TransferManager.UIManager.escapeHtml(task.localPath || window.t('transfer.path_unknown'))}` 
            : `<i class="fas fa-cloud-download-alt"></i> ` + window.t('transfer.download_to').replace('{path}', TransferManager.UIManager.escapeHtml(task.localPath || window.t('transfer.path_default')));
        const isFolder = Boolean(task.isFolder);
        const tileClass = typeof TransferManager.UIManager.getFileTileClass === 'function'
            ? TransferManager.UIManager.getFileTileClass(task.name, isFolder)
            : 'tile-default';
        const iconClass = isFolder
            ? 'fa-solid fa-folder'
            : TransferManager.UIManager.getFileTypeIcon(task.name);

        let badgeHtml = '';
        let progressHtml = '<div class="progress-track"><div class="progress-fill"></div></div>';
        if (task.isWebIngest) {
            const meta = TransferView._getIngestMeta(task);
            const domainHint = task.sourceDomain ? ` · ${TransferManager.UIManager.escapeHtml(task.sourceDomain)}` : '';
            badgeHtml = `<span class="ingest-strategy-badge">${TransferManager.UIManager.escapeHtml(meta.badgeLabel)}${domainHint}</span>`;
            const segsHtml = meta.stages.map((st) => (
                `<div class="ingest-seg" data-stage="${TransferManager.UIManager.escapeHtml(st)}"><div class="ingest-seg-fill"></div></div>`
            )).join('');
            progressHtml = `<div class="ingest-segmented-bar" data-strategy="${TransferManager.UIManager.escapeHtml(task.ingestStrategy || 'ytdlp_mux')}">${segsHtml}</div>`;
        }

        el.innerHTML = `
            <div class="card-row-main">
                <div class="file-icon-lg icon-tile ${tileClass}"><i class="${iconClass}"></i></div>
                <div class="card-content">
                    <div class="file-title-row">
                        <div class="file-title">${TransferManager.UIManager.escapeHtml(task.name)}</div>
                        ${badgeHtml}
                    </div>
                    <div class="file-path">${pathInfo}</div>
                    ${progressHtml}
                    <div class="meta-row">
                        <span class="meta-size"></span>
                        ${task.isWebIngest ? '<span class="ingest-stage-label"></span>' : ''}
                        <span class="meta-speed"></span>
                    </div>
                </div>
                <div class="card-actions">
                    <button class="icon-btn btn-toggle"><i class="fas fa-pause"></i></button>
                    <button class="icon-btn btn-cancel"><i class="fas fa-times"></i></button>
                </div>
            </div>`;
        TransferView._bindCardActions(el, task);
        TransferView.renderTaskCard(task, el);
        return el;
    },

    _createFailedCard(task) {
        const el = document.createElement('div');
        el.className = 'task-card-failed';
        el.dataset.id = task.id;
        el.dataset.type = task.type;
        const canViewLog = Boolean(task.isWebIngest || task.logAvailable || String(task.id || '').startsWith('ingest_'));
        const logBtnHtml = canViewLog
            ? `<button class="icon-btn btn-view-log" data-tooltip="${TransferManager.UIManager.escapeHtml(window.t('transfer.btn_view_log'))}"><i class="fas fa-file-alt"></i></button>`
            : '';
        el.innerHTML = `
            <div class="failed-card-left">
                <div class="icon-tile tile-pdf"><i class="fas fa-exclamation-circle"></i></div>
                <div class="failed-info"><span class="failed-name">${TransferManager.UIManager.escapeHtml(task.name)}</span><span class="failed-msg">${TransferManager.UIManager.escapeHtml(task.message || window.t('transfer.reason_unknown'))}</span></div>
            </div>
            <div class="card-actions">
                ${logBtnHtml}
                <button class="icon-btn btn-retry" style="color:var(--accent);"><i class="fas fa-redo"></i></button>
                <button class="icon-btn btn-cancel"><i class="fas fa-times"></i></button>
            </div>`;
        TransferView._bindCardActions(el, task);
        TransferView.renderTaskCard(task, el);
        return el;
    },

    _computeReorderedIds(existingIds, draggedId, targetId, insertAfter = false) {
        if (!Array.isArray(existingIds) || !draggedId || !targetId || draggedId === targetId) {
            return existingIds || [];
        }
        const filtered = existingIds.filter(id => id !== draggedId);
        const targetIdx = filtered.indexOf(targetId);
        if (targetIdx === -1) return existingIds;
        const insertIdx = insertAfter ? targetIdx + 1 : targetIdx;
        filtered.splice(insertIdx, 0, draggedId);
        return filtered;
    },

    _bindQueuedDragEvents(el) {
        el.addEventListener('dragstart', (e) => {
            TransferView._draggingQueuedId = el.dataset.id;
            el.classList.add('dragging');
            if (e.dataTransfer) {
                e.dataTransfer.effectAllowed = 'move';
                e.dataTransfer.setData('text/plain', el.dataset.id);
            }
        });

        el.addEventListener('dragend', () => {
            TransferView._draggingQueuedId = null;
            el.classList.remove('dragging');
            const listEl = document.getElementById('list-queued');
            if (listEl) {
                listEl.querySelectorAll('.drag-over-before, .drag-over-after').forEach(node => {
                    node.classList.remove('drag-over-before', 'drag-over-after');
                });
            }
        });

        el.addEventListener('dragover', (e) => {
            const draggedId = TransferView._draggingQueuedId;
            if (!draggedId || draggedId === el.dataset.id) return;
            e.preventDefault();
            e.stopPropagation();
            const rect = el.getBoundingClientRect();
            const insertAfter = rect.height > 0 ? (e.clientY - rect.top) > (rect.height / 2) : false;
            el.classList.toggle('drag-over-before', !insertAfter);
            el.classList.toggle('drag-over-after', insertAfter);
        });

        el.addEventListener('dragleave', () => {
            el.classList.remove('drag-over-before', 'drag-over-after');
        });

        el.addEventListener('drop', (e) => {
            const draggedId = TransferView._draggingQueuedId
                || (e.dataTransfer ? e.dataTransfer.getData('text/plain') : null);
            if (!draggedId || draggedId === el.dataset.id) return;
            e.preventDefault();
            e.stopPropagation();
            const insertAfter = el.classList.contains('drag-over-after');
            el.classList.remove('drag-over-before', 'drag-over-after');
            const listEl = document.getElementById('list-queued');
            if (!listEl) return;
            const existingIds = Array.from(listEl.querySelectorAll('[data-id]')).map(node => node.dataset.id);
            const newOrder = TransferView._computeReorderedIds(existingIds, draggedId, el.dataset.id, insertAfter);
            if (newOrder.length > 0 && typeof TransferManager !== 'undefined' && typeof TransferManager.reorderQueuedTasks === 'function') {
                TransferManager.reorderQueuedTasks(TransferView.currentTab, newOrder);
            }
        });
    },

    _createQueuedCard(task) {
        const el = document.createElement('div');
        el.className = 'task-card-queued';
        el.dataset.id = task.id;
        el.dataset.type = task.type;
        el.draggable = true;
        el.innerHTML = `
            <div class="drag-handle"><i class="fas fa-grip-vertical"></i></div>
            <div class="queued-content"><div class="queued-name">${TransferManager.UIManager.escapeHtml(task.name)}</div><div class="queued-size">${TransferManager.UIManager.formatBytes(task.size)}</div></div>
            <button class="icon-btn btn-cancel"><i class="fas fa-times"></i></button>`;
        TransferView._bindCardActions(el, task);
        TransferView._bindQueuedDragEvents(el);
        TransferView.renderTaskCard(task, el);
        return el;
    },

    _bindCardActions(el, task) {
        el.querySelector('.btn-cancel')?.addEventListener('click', () => TransferManager.cancelItem(task.id));
        el.querySelector('.btn-toggle')?.addEventListener('click', () => TransferView.toggleTaskState(task.id));
        el.querySelector('.btn-retry')?.addEventListener('click', () => TransferManager.resumeTask(task.id));
        el.querySelector('.btn-view-log')?.addEventListener('click', () => TransferView._showTaskLogModal(task));
    },

    async _showTaskLogModal(task) {
        let logText = task.lastLog || '';
        if (!logText && TransferManager.ApiService && typeof TransferManager.ApiService.getIngestTaskLog === 'function') {
            try {
                const res = await TransferManager.ApiService.getIngestTaskLog(task.id);
                if (res && res.success) {
                    logText = res.log || res.error_message || '';
                }
            } catch (_e) {}
        }
        const safeTitle = TransferManager.UIManager.escapeHtml(window.t('transfer.log_modal_title').replace('{name}', task.name || task.id));
        const safeBody = TransferManager.UIManager.escapeHtml(logText || window.t('transfer.log_empty'));
        const html = `<pre style="max-height:260px;overflow:auto;text-align:left;white-space:pre-wrap;word-break:break-all;font-size:12px;margin:0;">${safeBody}</pre>`;
        if (typeof UIModals !== 'undefined' && typeof UIModals.showAlert === 'function') {
            UIModals.showAlert(safeTitle, html, 'btn-primary', null, { allowHtml: true });
        }
    },

    _getCloudPath(folderId) {
        if (!TransferManager.AppState || !TransferManager.AppState.folderMap) return window.t('transfer.path_not_exists');
        
        const path = [];
        let current = TransferManager.AppState.folderMap.get(folderId);

        if (!current) return window.t('transfer.path_not_exists');

        while (current) {
            path.unshift(current.name);
            
            if (current.parent_id === null) {
                return path.join(' / ');
            }

            const next = TransferManager.AppState.folderMap.get(current.parent_id);
            
            if (!next) return window.t('transfer.path_not_exists');
            
            current = next;
        }

        return window.t('transfer.path_not_exists');
    },

    _renderCompletedList() {
        const listEl = document.getElementById('list-completed');
        if (!listEl) return; 
        listEl.innerHTML = ''; 

        let sourceTasks = [];
        if (TransferView.completedFilter === 'all') {
            sourceTasks = [
                ...TransferModel.uploadHistory.values(), ...TransferModel.downloadHistory.values(),
                ...[...TransferModel.uploads.values()].filter(t => t.status === 'completed'),
                ...[...TransferModel.downloads.values()].filter(t => t.status === 'completed')
            ];
        } else if (TransferView.completedFilter === 'upload') {
            sourceTasks = [
                ...TransferModel.uploadHistory.values(),
                ...[...TransferModel.uploads.values()].filter(t => t.status === 'completed')
            ];
        } else {
            sourceTasks = [
                ...TransferModel.downloadHistory.values(),
                ...[...TransferModel.downloads.values()].filter(t => t.status === 'completed')
            ];
        }

        const allCompleted = sourceTasks;
        const { key, order } = TransferView.completedSort;
        allCompleted.sort((a, b) => {
            if (key === 'time') {
                const valA = a.completedAt || 0;
                const valB = b.completedAt || 0;
                return order === 'asc' ? valA - valB : valB - valA;
            } else {
                return a.name.localeCompare(b.name, undefined, { numeric: true, sensitivity: 'base' }) * (order === 'asc' ? 1 : -1);
            }
        });
        allCompleted.forEach(task => {
            const row = document.createElement('div');
            row.className = 'history-item';
            row.dataset.id = task.id;
            const isUp = task.type === 'upload';
            row.dataset.type = isUp ? 'upload' : 'download';
            
            const cloudPath = isUp ? TransferView._getCloudPath(task.parentFolderId) : '';
            
            const isValid = task.targetExists !== false;
            const itemClass = isValid ? 'history-item' : 'history-item item-invalid';
            
            let btnTitle;
            if (isUp) btnTitle = isValid ? window.t('transfer.go_to_cloud') : window.t('transfer.folder_not_exists');
            else btnTitle = isValid ? window.t('transfer.show_in_explorer') : window.t('transfer.file_removed');

            const isFolder = Boolean(task.isFolder);
            const tileClass = typeof TransferManager.UIManager.getFileTileClass === 'function'
                ? TransferManager.UIManager.getFileTileClass(task.name, isFolder)
                : 'tile-default';
            const iconClass = isFolder
                ? 'fa-solid fa-folder'
                : TransferManager.UIManager.getFileTypeIcon(task.name);
            row.className = itemClass;
            row.innerHTML = `
                <div class="sm-icon icon-tile ${tileClass}"><i class="${iconClass}"></i></div>
                <div class="sm-name">
                    ${TransferManager.UIManager.escapeHtml(task.name)}
                    <div class="history-path-sub">
                        ${isUp ? window.t('transfer.upload_to').replace('{path}', TransferManager.UIManager.escapeHtml(cloudPath)) : window.t('transfer.download_to').replace('{path}', TransferManager.UIManager.escapeHtml(task.localPath || window.t('transfer.path_default')))}
                    </div>
                </div>
                <div class="sm-badge">${isUp ? window.t('transfer.upload_success') : window.t('transfer.download_success')}</div>
                <div class="history-actions">
                    ${isUp 
                        ? `<button class="icon-btn btn-go-cloud" data-tooltip="${btnTitle}"><i class="fas fa-external-link-alt"></i></button>`
                        : `<button class="icon-btn btn-reveal-local" data-tooltip="${btnTitle}"><i class="fas fa-folder-open"></i></button>`
                    }
                </div>
                <button class="btn-remove-history" data-tooltip="${window.t('transfer.remove_record')}"><i class="fas fa-trash-alt"></i></button>`;
            
            listEl.appendChild(row);

            row.querySelector('.btn-remove-history').onclick = (e) => {
                e.stopPropagation();
                TransferModel.removeSingleHistoryItem(task.id, task.type);
            };

            if (isUp) {
                row.querySelector('.btn-go-cloud').onclick = () => {
                    if (window.switchPage) window.switchPage('files');
                    if (window.navigateTo) window.navigateTo(task.parentFolderId);
                };
            } else {
                const btnReveal = row.querySelector('.btn-reveal-local');
                btnReveal.onclick = () => {
                    TransferManager.ApiService.showItemInFolder(task.localPath);
                };
            }
        });
        TransferView._completedListDirty = false;
    },

    sortCompleted(key) {
        if (!['time', 'name'].includes(key)) return;
        if (TransferView.completedSort.key === key) TransferView.completedSort.order = (TransferView.completedSort.order === 'asc') ? 'desc' : 'asc';
        else { TransferView.completedSort.key = key; TransferView.completedSort.order = 'desc'; }
        
        TransferView._completedListDirty = true;

        document.querySelectorAll('.sort-item').forEach(el => {
            const isActive = el.dataset.sort === key;
            el.classList.toggle('active', isActive);
            const icon = el.querySelector('i');
            if (icon) {
                icon.className = isActive
                    ? (TransferView.completedSort.order === 'asc' ? 'fas fa-sort-up' : 'fas fa-sort-down')
                    : 'fas fa-sort-down hidden';
            }
        });
        TransferView._renderCompletedList();
    },

    updateMainFileListUI() {
        const currentFolderId = TransferManager?.AppState?.currentFolderId;
        const activeNames = new Set();
        const activeStatuses = new Set(['transferring', 'paused', 'queued']);
        for (const t of TransferModel.uploads.values()) {
            if (t.parentFolderId === currentFolderId && activeStatuses.has(t.status)) {
                activeNames.add(t.name);
            }
        }
        for (const t of TransferModel.downloads.values()) {
            if (t.parentFolderId === currentFolderId && activeStatuses.has(t.status)) {
                activeNames.add(t.name);
            }
        }

        document.querySelectorAll('.file-item:not(.is-uploading)').forEach(el => {
            if (el.dataset.type === 'folder') return;
            el.classList.toggle('in-transfer', activeNames.has(el.dataset.name));
        });
    },

    showFileFeedback(name, status) {
        const el = document.querySelector(`.file-item[data-name="${CSS.escape(name)}"]`);
        if (!el) return;
        const flashClass = status === 'completed' ? 'flash-success' : 'flash-fail';
        el.classList.add(flashClass);
        setTimeout(() => el.classList.remove(flashClass), 1000);
    },

    _refreshHistoryPathLabels() {
        const listEl = document.getElementById('list-completed');
        if (!listEl) return;

        const items = listEl.querySelectorAll('.history-item[data-type="upload"]');
        items.forEach(el => {
            const taskId = el.dataset.id;
            const task = TransferModel.uploads.get(taskId) || TransferModel.uploadHistory.get(taskId);
            if (task && task.parentFolderId) {
                const pathEl = el.querySelector('.sm-name div');
                if (pathEl) {
                    pathEl.textContent = window.t('transfer.upload_to').replace('{path}', TransferView._getCloudPath(task.parentFolderId));
                }
            }
        });
    },

};
