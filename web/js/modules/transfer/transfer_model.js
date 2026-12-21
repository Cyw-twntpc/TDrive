const TransferModel = {
    uploads: new Map(),
    downloads: new Map(),
    uploadHistory: new Map(),
    downloadHistory: new Map(),
    currentDownloadDestination: '',
    chunkSize: 8388608,

    _normalizeDirPath(path) {
        if (!path) return '';
        return String(path).replace(/\\/g, '/').replace(/\/+$/, '').toLowerCase();
    },

    _parentDirOf(filePath) {
        if (!filePath) return '';
        const normalized = String(filePath).replace(/\\/g, '/').replace(/\/+$/, '');
        const idx = normalized.lastIndexOf('/');
        if (idx === 0) return '/';
        return idx > 0 ? normalized.slice(0, idx) : '';
    },

    reset() {
        TransferModel.uploads.clear();
        TransferModel.downloads.clear();
        TransferModel.uploadHistory.clear();
        TransferModel.downloadHistory.clear();
        TransferModel.currentDownloadDestination = '';
    },

    restoreTasks(taskMap, type) {
        if (!taskMap) return;

        for (const [taskId, info] of Object.entries(taskMap)) {
            const calculateProgress = (taskInfo) => {
                let p = 0;
                if (taskInfo.transferred_parts && Array.isArray(taskInfo.transferred_parts)) {
                    p = taskInfo.transferred_parts.length * TransferModel.chunkSize;
                    if (p > taskInfo.total_size) p = taskInfo.total_size;
                    if (taskInfo.status === 'completed') p = taskInfo.total_size;
                }
                return p;
            };

            const isFolder = info.is_folder || false;
            let estimatedProgress = 0;
            
            if (isFolder && info.child_tasks) {
                for (const childInfo of Object.values(info.child_tasks)) {
                    estimatedProgress += calculateProgress(childInfo);
                }
            } else {
                estimatedProgress = calculateProgress(info);
            }

            const folderFallbackName = (isFolder && info.save_path)
                ? info.save_path.split(/[\\/]/).filter(Boolean).pop()
                : '';
            const uploadName = (info.file_path || '').split(/[\\/]/).filter(Boolean).pop();

            const errCode = info.error_code || info.error_message || '';
            const taskStatus = ['transferring', 'queued', 'pending'].includes(info.status) ? 'paused' : info.status;
            let resolvedMessage = info.message || '';
            if (errCode) {
                if (taskStatus === 'paused' && errCode === 'CONNECTION_FAILED') {
                    resolvedMessage = window.t('transfer.paused_offline');
                } else {
                    const translated = window.t('errors.' + errCode);
                    resolvedMessage = (translated && translated !== 'errors.' + errCode) ? translated : errCode;
                }
            }

            const isWebIngest = info.type === 'web_ingest';
            const saveMode = info.file_details?.save_mode || (type === 'download' ? 'local' : 'cloud');
            const localPathVal = (type === 'upload') ? info.file_path : (info.save_path || info.file_path || '');
            const localBaseName = localPathVal ? String(localPathVal).split(/[\\/]/).filter(Boolean).pop() : '';
            const task = {
                id: taskId,
                name: (type === 'upload')
                    ? (uploadName || window.t('transfer.unknown_name'))
                    : (isWebIngest
                        ? (localBaseName || info.file_details?.title || window.t('transfer.unknown_name'))
                        : (info.file_details?.name || folderFallbackName || window.t('transfer.unknown_name'))),
                size: info.total_size || 0,
                progress: estimatedProgress,
                status: taskStatus,
                parentFolderId: info.parent_id || null,
                localPath: localPathVal,
                destinationDir: (type === 'download' && localPathVal) ? TransferModel._parentDirOf(localPathVal) : '',
                db_id: info.db_id,
                isFolder: Boolean(isFolder),
                message: resolvedMessage,
                feedbackShown: false,
                alertShown: false,
                startTime: info.created_at * 1000 || Date.now(),
                completedAt: (info.status === 'completed' && info.updated_at) ? info.updated_at * 1000 : null,
                type: type,
                isWebIngest: isWebIngest,
                saveMode: saveMode,
                ingestStrategy: info.file_details?.ingest_strategy || '',
                sourceDomain: info.file_details?.source_domain || '',
                stage: info.stage || '',
                stageProgress: info.status === 'completed' ? 100 : 0,
                percentProgress: info.status === 'completed' ? 100 : 0,
                sleepSeconds: 0,
                lastLog: info.file_details?.last_log || '',
                logAvailable: Boolean(info.file_details?.last_log),
                targetExists: true
            };

            if (task.status === 'completed') {
                if (type === 'upload') TransferModel.uploadHistory.set(taskId, task);
                else TransferModel.downloadHistory.set(taskId, task);
            } else {
                if (type === 'upload') TransferModel.uploads.set(taskId, task);
                else TransferModel.downloads.set(taskId, task);
            }
        }
    },

    addDownload(item) {
        TransferView._showCompletedState = false;
        if (TransferModel.downloads.has(item.task_id)) return;
        const task = { 
            id: item.task_id, db_id: item.db_id, name: item.name, size: item.size || 0, 
            isFolder: Boolean(item.type === 'folder' || item.is_folder),
            progress: 0, status: 'queued', localPath: item.save_path || TransferModel.currentDownloadDestination, 
            destinationDir: item.destinationDir || TransferModel.currentDownloadDestination || '',
            parentFolderId: TransferManager.AppState.currentFolderId, feedbackShown: false, 
            alertShown: false, startTime: Date.now(), completedAt: null,
            type: 'download',
            targetExists: true
        };
        TransferModel.downloads.set(item.task_id, task);
        TransferManager.startUpdater();
    },

    addUpload(fileData) {
        TransferView._showCompletedState = false;
        if (TransferModel.uploads.has(fileData.task_id)) return;
        const task = { 
            id: fileData.task_id, name: fileData.name, size: fileData.size || 0, 
            isFolder: Boolean(fileData.isFolder || fileData.is_folder),
            progress: 0, status: 'queued', localPath: fileData.localPath, 
            parentFolderId: fileData.parentFolderId, feedbackShown: false, 
            alertShown: false, startTime: Date.now(), completedAt: null,
            type: 'upload'
        };
        TransferModel.uploads.set(fileData.task_id, task);
        TransferManager.startUpdater();
    },

    updateTask(data) {
        if (data.parent_id) return; 

        let task = TransferModel.downloads.get(data.id) || TransferModel.uploads.get(data.id);
        const isWebIngest = data.task_type === 'web_ingest' || data.type === 'web_ingest';
        const isLocalIngest = isWebIngest && data.save_mode === 'local';

        if (!task && isWebIngest && data.id) {
            const initialPath = data.local_path || data.source_domain || 'Web Ingest';
            task = {
                id: data.id,
                name: data.name || data.file_name || window.t('transfer.unknown_name'),
                size: data.total_bytes || data.total || 0,
                progress: 0,
                status: data.status || 'transferring',
                parentFolderId: isLocalIngest ? null : (data.target_folder_id || null),
                localPath: initialPath,
                destinationDir: (isLocalIngest && data.local_path) ? TransferModel._parentDirOf(data.local_path) : '',
                isFolder: false,
                message: '',
                feedbackShown: false,
                alertShown: false,
                startTime: Date.now(),
                completedAt: null,
                type: isLocalIngest ? 'download' : 'upload',
                isWebIngest: true,
                saveMode: data.save_mode || 'cloud',
                ingestStrategy: data.ingest_strategy || 'ytdlp_mux',
                sourceDomain: data.source_domain || '',
                stage: data.stage || 'resolving',
                stageProgress: Number(data.stage_progress || 0),
                percentProgress: Number(data.progress || 0),
                sleepSeconds: Number(data.sleep_seconds || 0),
                lastLog: data.last_log || '',
                logAvailable: Boolean(data.log_available || data.last_log),
                targetExists: true,
            };
            if (isLocalIngest) {
                TransferModel.downloads.set(data.id, task);
            } else {
                TransferModel.uploads.set(data.id, task);
            }
            if (typeof TransferManager !== 'undefined' && typeof TransferManager.startUpdater === 'function') {
                TransferManager.startUpdater();
            }
        }

        if (!task) return;

        if (isWebIngest) {
            task.isWebIngest = true;
            if (data.save_mode) {
                task.saveMode = data.save_mode;
                if (data.save_mode === 'local' && task.type !== 'download') {
                    task.type = 'download';
                    TransferModel.uploads.delete(task.id);
                    TransferModel.downloads.set(task.id, task);
                }
            }
            if (data.local_path) {
                task.localPath = data.local_path;
                task.destinationDir = TransferModel._parentDirOf(data.local_path);
            }
            if (data.ingest_strategy) task.ingestStrategy = data.ingest_strategy;
            if (data.source_domain) task.sourceDomain = data.source_domain;
            if (data.stage) task.stage = data.stage;
            if (data.stage_progress !== undefined) task.stageProgress = Number(data.stage_progress || 0);
            if (data.progress !== undefined) task.percentProgress = Number(data.progress || 0);
            if (data.name || data.file_name) task.name = data.name || data.file_name;
            if (data.sleep_seconds !== undefined) {
                task.sleepSeconds = Number(data.sleep_seconds || 0);
            } else if (data.stage_progress !== undefined || data.status === 'completed' || data.status === 'failed') {
                task.sleepSeconds = 0;
            }
            if (data.last_log) {
                task.lastLog = data.last_log;
                task.logAvailable = true;
            }
        }

        if (data.status === 'completed' && !task.completedAt) task.completedAt = Date.now();

        if (data.todayTraffic !== undefined) {
            const trafficEl = document.getElementById('hero-daily-traffic');
            if (trafficEl) trafficEl.textContent = TransferManager.UIManager.formatBytes(data.todayTraffic);
        }

        if (data.is_folder !== undefined) task.isFolder = Boolean(data.is_folder);
        if (data.total !== undefined && data.total > 0) task.size = data.total;

        // Fix: Prevent progress reset on pause
        if (data.status !== 'paused') {
            if (data.delta !== undefined && data.delta !== null) {
                task.progress += data.delta;
                if (task.size > 0 && task.progress > task.size) task.progress = task.size;
            } else if (data.transferred !== undefined) {
                if (data.status === 'completed' && data.transferred === 0 && task.size > 0) {
                    task.progress = task.size;
                } else {
                    task.progress = data.transferred;
                }
            } else if (data.status === 'completed' && task.size > 0) {
                task.progress = task.size;
            }
        }

        let statusChanged = false;
        if (data.status) {
            const newStatus = data.status;
            
            if (task.status !== newStatus) {
                const prevStatus = task.status;
                task.status = newStatus;
                statusChanged = true;
                if (['queued', 'transferring'].includes(newStatus) && ['failed', 'paused'].includes(prevStatus)) {
                    task.alertShown = false;
                    task.feedbackShown = false;
                    if (!data.error_code) task.message = '';
                }
                if (['completed', 'failed'].includes(newStatus)) {
                    TransferView._completedListDirty = true;
                }
            }
        } else if (
            ['queued', 'pending'].includes(task.status)
            && ((data.delta !== undefined && data.delta > 0) || (data.speed !== undefined && data.speed > 0))
        ) {
            task.status = 'transferring';
            statusChanged = true;
        }
        
        if (data.speed !== undefined) task.speed = data.speed;
        if (data.error_code) {
            if (task.status === 'paused' && data.error_code === 'CONNECTION_FAILED') {
                task.message = window.t('transfer.paused_offline');
            } else {
                task.message = window.t('errors.' + data.error_code);
            }
        } else if (task.status === 'paused' && data.status === 'paused') {
            task.message = '';
        }

        if (task.status === 'failed' && !task.alertShown) {
            const safeName = UIManager.escapeHtml(task.name || '');
            const safeReason = UIManager.escapeHtml(task.message || window.t('transfer.reason_unknown'));
            TransferManager.UIManager.handleBackendError(
                {
                    error_code: 'TRANSFER_FAILED',
                    message: window.t('transfer.msg_failed').replace('{name}', safeName).replace('{reason}', safeReason)
                },
                { allowHtml: true }
            );
            task.alertShown = true;
        }

        if (statusChanged) {
            if (TransferManager.AppState.currentPage === 'transfer') TransferView.renderDashboard();
        } else {
            TransferView.renderTaskCard(task);
        }
        TransferView.updateSummaryPanel();
        TransferManager.startUpdater();
    },

    checkAndArchive() {
        const activeUploads = [...TransferModel.uploads.values()].filter(t => ['queued', 'transferring', 'paused'].includes(t.status));
        const activeDownloads = [...TransferModel.downloads.values()].filter(t => ['queued', 'transferring', 'paused'].includes(t.status));
        
        if (activeUploads.length === 0 && activeDownloads.length === 0) {
            let moved = false;
            
            for (const [id, task] of TransferModel.uploads.entries()) {
                if (task.status === 'completed' && task.feedbackShown) {
                    TransferModel.uploadHistory.set(id, task);
                    TransferModel.uploads.delete(id);
                    moved = true;
                }
            }
            
            for (const [id, task] of TransferModel.downloads.entries()) {
                if (task.status === 'completed' && task.feedbackShown) {
                    TransferModel.downloadHistory.set(id, task);
                    TransferModel.downloads.delete(id);
                    moved = true;
                }
            }
            
            if (moved) {
                TransferView._showCompletedState = true;
                TransferView._completedListDirty = true;
                if (TransferManager.AppState.currentPage === 'transfer' && TransferView.currentTab === 'completed') {
                    TransferView._renderCompletedList();
                }
            }
        }
    },

    findTask(id) {
        if (TransferModel.uploads.has(id)) return { task: TransferModel.uploads.get(id), map: TransferModel.uploads };
        if (TransferModel.downloads.has(id)) return { task: TransferModel.downloads.get(id), map: TransferModel.downloads };
        return null;
    },

    clearCompleted() {
        const idsToRemove = [];
        
        const cleanMap = (map) => {
            for (let [k, t] of map.entries()) {
                if (t.status === 'completed') {
                    idsToRemove.push(k);
                    map.delete(k);
                }
            }
        };

        cleanMap(TransferModel.uploads);
        cleanMap(TransferModel.downloads);
        cleanMap(TransferModel.uploadHistory);
        cleanMap(TransferModel.downloadHistory);

        idsToRemove.forEach(id => TransferManager.ApiService.removeTransferHistory(id));

        TransferManager.tick();
        if (TransferView.currentTab === 'completed') TransferView._renderCompletedList();
    },

    reorderQueue(type, orderedIds) {
        const targetMap = type === 'uploads' ? TransferModel.uploads : TransferModel.downloads;
        if (!targetMap || !Array.isArray(orderedIds) || orderedIds.length === 0) return false;

        const orderRank = new Map(orderedIds.map((id, idx) => [id, idx]));
        const entries = Array.from(targetMap.entries());
        const queuedEntries = entries.filter(([id]) => orderRank.has(id));
        if (queuedEntries.length === 0) return false;

        queuedEntries.sort((a, b) => orderRank.get(a[0]) - orderRank.get(b[0]));

        let queuedCursor = 0;
        const rebuilt = new Map();
        for (const [id, task] of entries) {
            if (orderRank.has(id)) {
                const [nextId, nextTask] = queuedEntries[queuedCursor++];
                rebuilt.set(nextId, nextTask);
            } else {
                rebuilt.set(id, task);
            }
        }
        if (type === 'uploads') {
            TransferModel.uploads = rebuilt;
        } else {
            TransferModel.downloads = rebuilt;
        }
        return true;
    },

    removeSingleHistoryItem(taskId, type) {
        if (type === 'upload') {
            TransferModel.uploadHistory.delete(taskId);
            TransferModel.uploads.delete(taskId); 
        } else {
            TransferModel.downloadHistory.delete(taskId);
            TransferModel.downloads.delete(taskId);
        }
        
        TransferManager.ApiService.removeTransferHistory(taskId);
        
        if (TransferView.currentTab === 'completed') TransferView._renderCompletedList();
        
        TransferView.updateSummaryPanel();
    },

    updateFileExistence(changes) {
        if (!Array.isArray(changes)) return;
        
        changes.forEach(change => {
            const result = TransferModel.findTask(change.id);
            const task = result ? result.task : (TransferModel.uploadHistory.get(change.id) || TransferModel.downloadHistory.get(change.id));
            
            if (task) {
                if (task.targetExists !== change.exists) {
                    task.targetExists = change.exists;
                    
                    const el = document.querySelector(`.history-item[data-id="${change.id}"]`);
                    if (el) {
                        const isUp = task.type === 'upload';
                        const isValid = change.exists;
                        
                        if (isValid) {
                            el.classList.remove('item-invalid');
                        } else {
                            el.classList.add('item-invalid');
                        }

                        let btnTitle;
                        if (isUp) btnTitle = isValid ? window.t('transfer.go_to_cloud') : window.t('transfer.folder_not_exists');
                        else btnTitle = isValid ? window.t('transfer.show_in_explorer') : window.t('transfer.file_removed');

                        const btn = isUp ? el.querySelector('.btn-go-cloud') : el.querySelector('.btn-reveal-local');
                        if (btn) btn.setAttribute('data-tooltip', btnTitle);

                        if (isUp) {
                            const pathEl = el.querySelector('.sm-name div');
                            if (pathEl) {
                                pathEl.textContent = window.t('transfer.upload_to').replace('{path}', TransferView._getCloudPath(task.parentFolderId));
                            }
                        }
                    }
                }
            }
        });
    },

};
