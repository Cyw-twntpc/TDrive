const TransferManager = {
    updateInterval: null,
    AppState: null,
    ApiService: null,
    UIManager: null,
    refreshCallback: null,
    _isRefreshing: false,
    _pendingRefresh: false,
    _initialized: false,

    initialize(AppState, ApiService, UIManager, refreshCallback) {
        TransferManager.AppState = AppState;
        TransferManager.ApiService = ApiService;
        TransferManager.UIManager = UIManager;
        TransferManager.refreshCallback = refreshCallback;

        if (!TransferManager._initialized) {
            TransferManager.setupEventListeners();
            if (window.tdrive_bridge && window.tdrive_bridge.transfer_progress_updated) {
                window.tdrive_bridge.transfer_progress_updated.connect(TransferModel.updateTask.bind(TransferModel));
            }
            if (window.tdrive_bridge && window.tdrive_bridge.file_status_changed) {
                window.tdrive_bridge.file_status_changed.connect(TransferModel.updateFileExistence.bind(TransferModel));
            }
            TransferManager._initialized = true;
        }

        if (TransferManager.ApiService.getInitialStats) {
            TransferManager.ApiService.getInitialStats().then(data => {
                if (data) {
                    if (data.todayTraffic !== undefined) {
                        const trafficEl = document.getElementById('hero-daily-traffic');
                        if (trafficEl) trafficEl.textContent = TransferManager.UIManager.formatBytes(data.todayTraffic);
                    }
                    if (data.chunkSize) {
                        TransferModel.chunkSize = data.chunkSize;
                    }
                }
                
                TransferManager.ApiService.getIncompleteTransfers().then(stateData => {
                    if (stateData) {
                        TransferModel.restoreTasks(stateData.uploads, 'upload');
                        TransferModel.restoreTasks(stateData.downloads, 'download');
                        TransferView.updateAllUI();

                        TransferManager.ApiService.getAllFileStatuses().then(statuses => {
                            if (statuses) {
                                const changes = Object.entries(statuses).map(([id, exists]) => ({ id, exists }));
                                TransferModel.updateFileExistence(changes);
                            }
                        });
                    }
                });
            });
        } else {
            TransferManager.ApiService.getIncompleteTransfers().then(stateData => {
                if (stateData) {
                    TransferModel.restoreTasks(stateData.uploads, 'upload');
                    TransferModel.restoreTasks(stateData.downloads, 'download');
                    TransferView.updateAllUI();
                }
            });
        }
    },

    startUpdater() {
        if (!TransferManager.updateInterval) {
            TransferManager.updateInterval = setInterval(() => TransferManager.tick(), 200);
        }
    },

    reset() {
        if (TransferManager.updateInterval) {
            clearInterval(TransferManager.updateInterval);
            TransferManager.updateInterval = null;
        }
        TransferManager._isRefreshing = false;
        TransferManager._pendingRefresh = false;
        if (typeof TransferModel !== 'undefined' && typeof TransferModel.reset === 'function') {
            TransferModel.reset();
        }
        if (typeof TransferView !== 'undefined') {
            TransferView._showCompletedState = false;
            TransferView._completedListDirty = true;
            TransferView._lastSectionSigs = {};
            if (typeof TransferView.setPanelToReadyState === 'function') {
                TransferView.setPanelToReadyState();
            }
        }
    },

    _scheduleRefresh(feedbackTasks) {
        if (!TransferManager.refreshCallback) return;
        if (TransferManager._isRefreshing) {
            TransferManager._pendingRefresh = true;
            feedbackTasks.forEach(task => TransferView.showFileFeedback(task.name, task.status));
            return;
        }
        TransferManager._isRefreshing = true;
        TransferManager.refreshCallback().finally(() => {
            TransferManager._isRefreshing = false;
            feedbackTasks.forEach(task => TransferView.showFileFeedback(task.name, task.status));
            if (TransferManager._pendingRefresh) {
                TransferManager._pendingRefresh = false;
                TransferManager._scheduleRefresh([]);
            }
        });
    },

    tick() {
        TransferView.updateAllUI();
        TransferModel.checkAndArchive();

        const allTransfers = [...TransferModel.uploads.values(), ...TransferModel.downloads.values()];
        const completedOrFailedTasks = allTransfers.filter(
            t => (t.status === 'completed' || t.status === 'failed') && !t.feedbackShown
        );

        if (completedOrFailedTasks.length > 0) {
            // Mark feedbackShown synchronously before async refresh to avoid overlapping IPC storms
            completedOrFailedTasks.forEach(task => {
                task.feedbackShown = true;
            });
            TransferManager._scheduleRefresh(completedOrFailedTasks);
        }

        const hasLiveTransfer = allTransfers.some(
            t => t.status === 'transferring' || t.status === 'initializing'
        );
        if (allTransfers.length === 0) {
            clearInterval(TransferManager.updateInterval);
            TransferManager.updateInterval = null;
            TransferView.setPanelToReadyState();
        } else if (!hasLiveTransfer && completedOrFailedTasks.length === 0) {
            clearInterval(TransferManager.updateInterval);
            TransferManager.updateInterval = null;
        }
    },

    pauseTask(id) {
        const result = TransferModel.findTask(id);
        if (!result) return;
        TransferManager.ApiService.pauseTransfer(id);
    },

    resumeTask(id) {
        const result = TransferModel.findTask(id);
        if (!result) return;
        result.task.alertShown = false;
        result.task.feedbackShown = false;
        result.task.message = '';
        TransferManager.ApiService.resumeTransfer(id);
    },

    async cancelItem(id) {
        const result = TransferModel.findTask(id);
        if (!result) return;

        const map = result.map;
        const taskData = { ...result.task };
        map.delete(id);

        if (TransferManager.AppState && TransferManager.AppState.currentFolderContents) {
            let removed = false;
            const fileIndex = TransferManager.AppState.currentFolderContents.files.findIndex(f => f.id === id);
            if (fileIndex > -1) {
                TransferManager.AppState.currentFolderContents.files.splice(fileIndex, 1);
                removed = true;
            }
            const folderIndex = TransferManager.AppState.currentFolderContents.folders.findIndex(f => f.id === id);
            if (folderIndex > -1) {
                TransferManager.AppState.currentFolderContents.folders.splice(folderIndex, 1);
                removed = true;
            }

            if (removed && typeof FileListHandler !== 'undefined') {
                FileListHandler.sortAndRender(TransferManager.AppState);
            }
        }

        TransferManager.tick();

        try {
            await TransferManager.ApiService.cancelTransfer(id);
        } catch (e) {
            map.set(id, taskData);
            TransferManager.tick();
        }
    },

    resumeAll() {
        const resumable = [];
        let idx = 0;
        [TransferModel.uploads, TransferModel.downloads].forEach(map => {
            map.forEach(t => {
                if (['paused', 'failed'].includes(t.status)) {
                    const size = Number(t.size);
                    const progress = Number(t.progress);
                    const ratio = (Number.isFinite(size) && size > 0 && Number.isFinite(progress) && progress > 0)
                        ? Math.min(1, progress / size)
                        : 0;
                    resumable.push({ task: t, ratio, idx: idx++ });
                }
            });
        });
        resumable.sort((a, b) => (b.ratio - a.ratio) || (a.idx - b.idx));
        resumable.forEach(entry => TransferManager.resumeTask(entry.task.id));
    },

    pauseAll() {
        [TransferModel.uploads, TransferModel.downloads].forEach(map => map.forEach(t => { if(['transferring', 'queued'].includes(t.status)) TransferManager.pauseTask(t.id); }));
    },

    cancelAll() {
        const tasks = [];
        [TransferModel.uploads, TransferModel.downloads].forEach(map => map.forEach(t => {
            if (['transferring', 'queued', 'paused', 'failed'].includes(t.status)) {
                tasks.push(TransferManager.cancelItem(t.id));
            }
        }));
        Promise.allSettled(tasks);
    },

    async reorderQueuedTasks(type, orderedIds) {
        if (!Array.isArray(orderedIds) || orderedIds.length === 0) {
            return { success: false };
        }
        TransferModel.reorderQueue(type, orderedIds);
        TransferView.renderDashboard();
        if (TransferManager.ApiService && typeof TransferManager.ApiService.reorderTransfers === 'function') {
            return await TransferManager.ApiService.reorderTransfers(JSON.stringify(orderedIds));
        }
        return { success: true };
    },

    setupEventListeners() {
        const globalResumeBtn = document.getElementById('global-resume-btn');
        if (globalResumeBtn) {
            globalResumeBtn.addEventListener('click', () => TransferManager.resumeAll());
        }
        const sidebarStatus = document.getElementById('sidebar-transfer-status');
        if (sidebarStatus) sidebarStatus.addEventListener('click', () => { if(window.switchPage) window.switchPage('transfer'); });
        document.querySelectorAll('.tabs-container .tab-item').forEach(btn => btn.addEventListener('click', () => {
            document.querySelector('.tabs-container .tab-item.active').classList.remove('active');
            btn.classList.add('active');
            TransferView.currentTab = btn.dataset.tab;
            if (TransferView.currentTab === 'completed') TransferView._completedListDirty = true;
            TransferView.renderDashboard();
        }));
        document.querySelectorAll('.filter-segment').forEach(btn => btn.addEventListener('click', () => {
            document.querySelectorAll('.filter-segment').forEach(b => b.classList.remove('active'));
            btn.classList.add('active');
            TransferView.completedFilter = btn.dataset.filter;
            TransferView._completedListDirty = true;
            TransferView._renderCompletedList();
        }));
        document.querySelectorAll('.sort-item').forEach(btn => btn.addEventListener('click', () => TransferView.sortCompleted(btn.dataset.sort)));
        
        document.getElementById('btn-clear-completed')?.addEventListener('click', () => TransferModel.clearCompleted());

        document.getElementById('global-cancel-btn')?.addEventListener('click', () => TransferManager.cancelAll());
        document.getElementById('global-pause-btn')?.addEventListener('click', () => TransferManager.pauseAll());
        document.getElementById('retry-all-btn')?.addEventListener('click', () => TransferManager.resumeAll());
    },

};
