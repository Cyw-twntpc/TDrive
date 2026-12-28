const ApiService = {
    _callBridge(functionName, ...args) {
        const invokeOnce = () => new Promise((resolve, reject) => {
            if (window.tdrive_bridge && typeof window.tdrive_bridge[functionName] === 'function') {
                window.tdrive_bridge[functionName](...args, function(result) {
                    if (result && result.success === false) {
                        console.warn(`Bridge call '${functionName}' reported a failure:`, result.error_code);
                    }
                    resolve(result);
                });
            } else {
                console.error(`Bridge function '${functionName}' is not available.`);
                reject(new Error("Bridge is not available or function does not exist."));
            }
        });

        const MAX_BUSY_RETRIES = 2;
        const attempt = async (retryCount) => {
            const result = await invokeOnce();
            if (result && result.success === false && result.error_code === 'BUSY' && retryCount < MAX_BUSY_RETRIES) {
                await new Promise(resolve => setTimeout(resolve, 80));
                return attempt(retryCount + 1);
            }
            return result;
        };
        return attempt(0);
    },

    _fireAndForget(functionName, ...args) {
        if (window.tdrive_bridge && typeof window.tdrive_bridge[functionName] === 'function') {
            window.tdrive_bridge[functionName](...args);
        } else {
            console.error(`Bridge function '${functionName}' is not available for a fire-and-forget call.`);
        }
    },

    _pendingOperationCleanups: new Set(),

    resetPendingOperations() {
        const cleanups = Array.from(ApiService._pendingOperationCleanups);
        ApiService._pendingOperationCleanups.clear();
        for (const abortFn of cleanups) {
            try { abortFn(); } catch (e) { /* ignore */ }
        }
        ApiService._mediaServerInfo = null;
    },

    _callBridgeSignal(functionName, signalName, ...args) {
        return ApiService._callBridgeSignalWithTimeout(functionName, signalName, 30000, ...args);
    },

    /** Call a background signal-based bridge slot with an explicit JS-side timeout in milliseconds. */
    _callBridgeSignalWithTimeout(functionName, signalName, timeoutMs, ...args) {
        return ApiService._callBridgeSignalWithOptions(functionName, signalName, { timeoutMs }, ...args);
    },

    /** Call a background signal-based bridge slot with configurable timeout and cancellation policy. */
    _callBridgeSignalWithOptions(functionName, signalName, options = {}, ...args) {
        return new Promise((resolve, reject) => {
            if (window.tdrive_bridge && window.tdrive_bridge[functionName] && window.tdrive_bridge[signalName]) {
                const requestId = Date.now().toString(36) + Math.random().toString(36).substr(2);
                const timeoutMs = options?.timeoutMs;
                const effectiveTimeout = Number(timeoutMs) > 0 ? Number(timeoutMs) : 30000;
                const cancelOnTimeout = options?.cancelOnTimeout !== false;
                let settled = false;
                const cleanup = () => {
                    clearTimeout(timeout);
                    ApiService._pendingOperationCleanups.delete(abortPending);
                    try { window.tdrive_bridge[signalName].disconnect(handler); } catch (e) { /* ignore */ }
                };
                const abortPending = () => {
                    if (settled) return;
                    settled = true;
                    cleanup();
                    resolve({ success: false, error_code: 'CANCELLED' });
                };
                const timeout = setTimeout(() => {
                    if (settled) return;
                    settled = true;
                    cleanup();
                    if (cancelOnTimeout && typeof window.tdrive_bridge.cancel_request === 'function') {
                        try { window.tdrive_bridge.cancel_request(requestId); } catch (e) { /* ignore */ }
                    }
                    console.warn(`Bridge call '${functionName}' timed out after ${effectiveTimeout}ms`);
                    resolve({ success: false, error_code: 'TIMEOUT' });
                }, effectiveTimeout);
                const handler = (result) => {
                    if (result && result.request_id === requestId) {
                        if (settled) return;
                        settled = true;
                        cleanup();
                        if (result.data && result.data.success === false) {
                            console.warn(`Bridge call '${functionName}' reported a failure:`, result.data.error_code);
                        }
                        resolve(result.data);
                    }
                };
                ApiService._pendingOperationCleanups.add(abortPending);
                window.tdrive_bridge[signalName].connect(handler);
                try {
                    window.tdrive_bridge[functionName](...args, requestId);
                } catch (err) {
                    if (!settled) {
                        settled = true;
                        cleanup();
                        reject(err);
                    }
                }
            } else {
                console.error(`Bridge function '${functionName}' or signal '${signalName}' is not available.`);
                reject(new Error("Bridge or Signal is not available."));
            }
        });
    },

    getUserInfo: () => ApiService._callBridgeSignal('get_user_info_async', 'queryResultReady'),
    getUserAvatar: () => ApiService._callBridgeSignal('get_user_avatar_async', 'queryResultReady'),
    // Logout drains background tasks and syncs both DBs (up to ~35s), so use a 60s timeout.
    logout: () => ApiService._callBridgeSignalWithTimeout('logout_async', 'queryResultReady', 60000),
    getSettings: async () => {
        const raw = await ApiService._callBridgeSignal('get_settings_async', 'queryResultReady');
        if (typeof raw === 'string') {
            try { return JSON.parse(raw); } catch (e) { return {}; }
        }
        return raw || {};
    },
    getAccountScope: async () => {
        if (window.tdrive_bridge && typeof window.tdrive_bridge.get_account_scope === 'function') {
            try {
                const scope = await ApiService._callBridge('get_account_scope');
                return scope ? String(scope) : 'default';
            } catch (e) {
                return 'default';
            }
        }
        return 'default';
    },

    getFolderTreeData: () => ApiService._callBridgeSignal('get_folder_tree_data_async', 'queryResultReady'),
    getFolderContents: (folderId) => ApiService._callBridgeSignal('get_folder_contents', 'queryResultReady', folderId),
    searchDbItems: (baseFolderId, term, onBatch, timeoutMs = 30000) => {
        return new Promise((resolve, reject) => {
            if (window.tdrive_bridge && window.tdrive_bridge.search_db_items && window.tdrive_bridge.queryResultReady) {
                const requestId = Date.now().toString(36) + Math.random().toString(36).substr(2);
                let settled = false;
                let timeoutTimer = null;

                const cleanup = () => {
                    if (timeoutTimer) {
                        clearTimeout(timeoutTimer);
                        timeoutTimer = null;
                    }
                    ApiService._pendingOperationCleanups.delete(abortPending);
                    try { window.tdrive_bridge.queryResultReady.disconnect(handler); } catch (e) { /* ignore */ }
                };

                const abortPending = () => {
                    if (settled) return;
                    settled = true;
                    cleanup();
                    resolve({ success: false, error_code: 'CANCELLED' });
                };

                const resetTimeout = () => {
                    if (timeoutTimer) clearTimeout(timeoutTimer);
                    timeoutTimer = setTimeout(() => {
                        if (settled) return;
                        settled = true;
                        cleanup();
                        if (typeof window.tdrive_bridge.cancel_request === 'function') {
                            try { window.tdrive_bridge.cancel_request(requestId); } catch (e) { /* ignore */ }
                        }
                        console.warn(`Bridge search_db_items timed out after ${timeoutMs}ms`);
                        resolve({ success: false, error_code: 'TIMEOUT' });
                    }, timeoutMs);
                };

                const handler = (result) => {
                    if (result && result.request_id === requestId && !settled) {
                        if (result.type === 'batch') {
                            resetTimeout();
                            if (onBatch) onBatch(result.data);
                        } else if (result.type === 'done') {
                            settled = true;
                            cleanup();
                            resolve({ success: true, request_id: requestId });
                        } else if (result.type === 'error') {
                            settled = true;
                            cleanup();
                            resolve({ success: false, error_code: result.data?.error_code || 'SEARCH_FAILED' });
                        }
                    }
                };

                resetTimeout();
                ApiService._pendingOperationCleanups.add(abortPending);
                window.tdrive_bridge.queryResultReady.connect(handler);
                try {
                    window.tdrive_bridge.search_db_items(baseFolderId, term, requestId);
                } catch (err) {
                    if (!settled) {
                        settled = true;
                        cleanup();
                        reject(err);
                    }
                }
            } else {
                reject(new Error("Bridge or Signal is not available."));
            }
        });
    },

    renameItem: (id, newName, type) =>
        ApiService._callBridgeSignalWithOptions(
            'rename_item_async', 'queryResultReady', { timeoutMs: 120000, cancelOnTimeout: false }, id, newName, type
        ),
    batchRenameFiles: (items) =>
        ApiService._callBridgeSignalWithOptions(
            'batch_rename_files_async',
            'queryResultReady',
            { timeoutMs: 120000, cancelOnTimeout: false },
            JSON.stringify(items || [])
        ),
    deleteItems: (items) =>
        ApiService._callBridgeSignalWithOptions(
            'delete_items_async', 'queryResultReady', { timeoutMs: 120000, cancelOnTimeout: false }, items
        ),
    restoreItems: (items) =>
        ApiService._callBridgeSignalWithOptions(
            'restore_items_async', 'queryResultReady', { timeoutMs: 120000, cancelOnTimeout: false }, items
        ),
    deleteItemsPermanently: (items) =>
        ApiService._callBridgeSignalWithOptions(
            'delete_items_permanently_async', 'queryResultReady', { timeoutMs: 120000, cancelOnTimeout: false }, items
        ),
    emptyTrash: () =>
        ApiService._callBridgeSignalWithOptions(
            'empty_trash_async', 'queryResultReady', { timeoutMs: 120000, cancelOnTimeout: false }
        ),
    getTrashItems: () =>
        ApiService._callBridgeSignal('get_trash_items_async', 'queryResultReady'),
    checkNameConflicts: (targetFolderId, candidates) => {
        if (window.tdrive_bridge && typeof window.tdrive_bridge.check_name_conflicts_async === 'function' && window.tdrive_bridge.queryResultReady) {
            return ApiService._callBridgeSignal(
                'check_name_conflicts_async',
                'queryResultReady',
                Number(targetFolderId),
                JSON.stringify(candidates || [])
            );
        }
        return Promise.resolve({ success: true, conflicts: [] });
    },
    checkUploadConflicts: (parentId, localPaths) => {
        if (window.tdrive_bridge && typeof window.tdrive_bridge.check_upload_conflicts_async === 'function' && window.tdrive_bridge.queryResultReady) {
            return ApiService._callBridgeSignalWithOptions(
                'check_upload_conflicts_async',
                'queryResultReady',
                { timeoutMs: 120000, cancelOnTimeout: false },
                Number(parentId),
                JSON.stringify(localPaths || [])
            );
        }
        return Promise.resolve({ success: true, conflicts: [], skipped_same_hash: [] });
    },
    checkLocalDownloadConflicts: (items, destinationDir) => {
        if (window.tdrive_bridge && typeof window.tdrive_bridge.check_local_download_conflicts_async === 'function' && window.tdrive_bridge.queryResultReady) {
            return ApiService._callBridgeSignalWithOptions(
                'check_local_download_conflicts_async',
                'queryResultReady',
                { timeoutMs: 120000, cancelOnTimeout: false },
                JSON.stringify(items || []),
                String(destinationDir || '')
            );
        }
        return Promise.resolve({ success: true, conflicts: [], skipped_same_hash: [] });
    },
    moveItems: (items, targetFolderId, conflictPolicy = null) => {
        if (conflictPolicy && window.tdrive_bridge && typeof window.tdrive_bridge.move_items_with_policy_async === 'function' && window.tdrive_bridge.queryResultReady) {
            return ApiService._callBridgeSignalWithOptions(
                'move_items_with_policy_async',
                'queryResultReady',
                { timeoutMs: 120000, cancelOnTimeout: false },
                items,
                targetFolderId,
                String(conflictPolicy)
            );
        }
        return ApiService._callBridgeSignalWithOptions(
            'move_items_async', 'queryResultReady', { timeoutMs: 120000, cancelOnTimeout: false }, items, targetFolderId
        );
    },
    createFolder: (parentId, folderName) =>
        ApiService._callBridgeSignalWithOptions(
            'create_folder_async', 'queryResultReady', { timeoutMs: 120000, cancelOnTimeout: false }, parentId, folderName
        ),
    getFileExtendedDetails: (mapId) =>
        ApiService._callBridgeSignal('get_file_extended_details_async', 'queryResultReady', mapId),

    selectDirectory: (title) => ApiService._callBridge('select_directory', title),
    selectFiles: (allowMultiple, title) => ApiService._callBridge('select_files', allowMultiple, title),
    showItemInFolder: (path) => ApiService._callBridge('show_item_in_folder', path),
    checkLocalExists: (path) => ApiService._callBridge('check_local_exists', path),
    classifyLocalPaths: async (paths) => {
        const res = await ApiService._callBridge('classify_local_paths', JSON.stringify(paths || []));
        if (typeof res === 'string') {
            try { return JSON.parse(res); } catch { return { files: [], folders: [] }; }
        }
        return res || { files: [], folders: [] };
    },

    uploadFiles: (parentId, files) =>
        ApiService._callBridgeSignal('upload_files_async', 'queryResultReady', parentId, files),
    uploadFolder: (parentId, folderPath, taskId, conflictPolicy = null, filePolicies = null) => {
        const hasFilePolicies = filePolicies && typeof filePolicies === 'object' && Object.keys(filePolicies).length > 0;
        if (
            hasFilePolicies &&
            window.tdrive_bridge &&
            typeof window.tdrive_bridge.upload_folder_with_policies_async === 'function' &&
            window.tdrive_bridge.queryResultReady
        ) {
            return ApiService._callBridgeSignalWithOptions(
                'upload_folder_with_policies_async',
                'queryResultReady',
                { timeoutMs: 120000, cancelOnTimeout: false },
                parentId,
                folderPath,
                taskId,
                String(conflictPolicy || 'fail'),
                JSON.stringify(filePolicies)
            );
        }
        if (conflictPolicy && window.tdrive_bridge && typeof window.tdrive_bridge.upload_folder_with_policy_async === 'function' && window.tdrive_bridge.queryResultReady) {
            return ApiService._callBridgeSignalWithOptions(
                'upload_folder_with_policy_async',
                'queryResultReady',
                { timeoutMs: 120000, cancelOnTimeout: false },
                parentId,
                folderPath,
                taskId,
                String(conflictPolicy)
            );
        }
        return ApiService._callBridgeSignal('upload_folder_async', 'queryResultReady', parentId, folderPath, taskId);
    },
    downloadItems: (items, destination) =>
        ApiService._callBridgeSignal('download_items_async', 'queryResultReady', items, destination),
    
    cancelTransfer: (taskId) =>
        ApiService._callBridgeSignal('cancel_transfer_async', 'queryResultReady', taskId),
    reorderTransfers: (orderedTaskIdsJson) =>
        ApiService._callBridgeSignal('reorder_transfers_async', 'queryResultReady', orderedTaskIdsJson),
    pauseTransfer: (taskId) =>
        ApiService._callBridgeSignal('pause_transfer_async', 'queryResultReady', taskId),
    resumeTransfer: (taskId) =>
        ApiService._callBridgeSignal('resume_transfer_async', 'queryResultReady', taskId),
    removeTransferHistory: (taskId) =>
        ApiService._callBridgeSignal('remove_transfer_history_async', 'queryResultReady', taskId),
    
    getIncompleteTransfers: () =>
        ApiService._callBridgeSignal('get_incomplete_transfers_async', 'queryResultReady'),
    getAllFileStatuses: () =>
        ApiService._callBridgeSignal('get_all_file_statuses_async', 'queryResultReady'),
    getInitialStats: () =>
        ApiService._callBridgeSignal('get_initial_stats_async', 'queryResultReady'),

    // --- Gallery & HTTP Media Server API ---
    _mediaServerInfo: null,

    async getMediaServerInfo() {
        if (ApiService._mediaServerInfo && ApiService._mediaServerInfo.port) {
            return ApiService._mediaServerInfo;
        }
        if (window.tdrive_bridge && typeof window.tdrive_bridge.get_media_server_info === 'function') {
            try {
                const info = await ApiService._callBridge('get_media_server_info');
                if (info && info.port && info.token) {
                    ApiService._mediaServerInfo = info;
                    return info;
                }
            } catch (e) {
                console.debug("Media server info unavailable, using QWebChannel fallback:", e);
            }
        }
        return null;
    },

    getThumbUrl(mapId) {
        const info = ApiService._mediaServerInfo;
        if (!info || !info.port || !info.token) return null;
        return `http://127.0.0.1:${info.port}/thumb/${mapId}?token=${encodeURIComponent(info.token)}`;
    },

    getImagePreviewUrl(mapId) {
        const info = ApiService._mediaServerInfo;
        if (!info || !info.port || !info.token) return null;
        return `http://127.0.0.1:${info.port}/preview/img/${mapId}?token=${encodeURIComponent(info.token)}`;
    },

    getVideoPreviewUrl(mapId, version = null) {
        const info = ApiService._mediaServerInfo;
        if (!info || !info.port || !info.token) return null;
        const base = `http://127.0.0.1:${info.port}/preview/video/${mapId}?token=${encodeURIComponent(info.token)}`;
        if (version !== null && version !== undefined && version !== '') {
            return `${base}&v=${encodeURIComponent(String(version))}`;
        }
        return base;
    },

    getThumbnailUrls: (folderId) => ApiService._callBridgeSignal('get_thumbnail_urls', 'queryResultReady', folderId),
    refreshVideoThumbnail: (mapId) =>
        ApiService._callBridgeSignalWithTimeout('refresh_video_thumbnail', 'queryResultReady', 60000, Number(mapId)),
    cancelRequest: (requestId) => {
        if (!requestId || !window.tdrive_bridge || typeof window.tdrive_bridge.cancel_request !== 'function') {
            return Promise.resolve(false);
        }
        return ApiService._callBridge('cancel_request', String(requestId));
    },
    repairFiles: (items, callbacksOrProgress = null) => {
        return new Promise((resolve, reject) => {
            const bridge = window.tdrive_bridge;
            if (!bridge || typeof bridge.repair_files_async !== 'function' || !bridge.queryResultReady) {
                reject(new Error("Bridge method 'repair_files_async' or signal 'queryResultReady' is not available."));
                return;
            }
            const onProgress = typeof callbacksOrProgress === 'function'
                ? callbacksOrProgress
                : (callbacksOrProgress && typeof callbacksOrProgress.onProgress === 'function' ? callbacksOrProgress.onProgress : null);
            const onRequestId = callbacksOrProgress && typeof callbacksOrProgress.onRequestId === 'function'
                ? callbacksOrProgress.onRequestId
                : null;
            const requestId = Date.now().toString(36) + Math.random().toString(36).slice(2);
            if (onRequestId) onRequestId(requestId);

            const idleTimeoutMs = Number(ApiService._longOpTimeoutMs) > 0 ? Number(ApiService._longOpTimeoutMs) : 120000;
            let settled = false;
            let watchdogTimer = null;

            const resetWatchdog = () => {
                if (watchdogTimer) clearTimeout(watchdogTimer);
                watchdogTimer = setTimeout(() => {
                    if (settled) return;
                    settled = true;
                    cleanup();
                    if (typeof bridge.cancel_request === 'function') {
                        try { bridge.cancel_request(requestId); } catch (_) { /* ignore */ }
                    }
                    resolve({ success: false, error_code: 'TIMEOUT' });
                }, idleTimeoutMs);
            };

            const cleanup = () => {
                if (watchdogTimer) {
                    clearTimeout(watchdogTimer);
                    watchdogTimer = null;
                }
                if (bridge.file_repair_progress_updated && typeof bridge.file_repair_progress_updated.disconnect === 'function') {
                    try { bridge.file_repair_progress_updated.disconnect(onProgressHandler); } catch (_) { /* ignore */ }
                }
                try { bridge.queryResultReady.disconnect(onFinished); } catch (_) { /* ignore */ }
            };

            const onProgressHandler = (payload) => {
                if (settled || !payload || payload.request_id !== requestId) return;
                resetWatchdog();
                if (onProgress) onProgress(payload);
            };

            const onFinished = (payload) => {
                if (settled || !payload || payload.request_id !== requestId) return;
                settled = true;
                cleanup();
                resolve(payload.data || { success: false, error_code: 'INTERNAL_ERROR' });
            };

            resetWatchdog();
            if (bridge.file_repair_progress_updated && typeof bridge.file_repair_progress_updated.connect === 'function') {
                bridge.file_repair_progress_updated.connect(onProgressHandler);
            }
            bridge.queryResultReady.connect(onFinished);
            try {
                bridge.repair_files_async(JSON.stringify(items || []), requestId);
            } catch (err) {
                if (!settled) {
                    settled = true;
                    cleanup();
                    reject(err);
                }
            }
        });
    },
    preloadImage: (mapId) => ApiService._fireAndForget('preload_image', Number(mapId)),
    getThumbnails: (folderId) => ApiService._callBridgeSignal('get_thumbnails', 'queryResultReady', folderId),
    getPreview: (fileId) => ApiService._callBridgeSignal('get_preview', 'queryResultReady', fileId),
    playVideo: (fileId) => ApiService._callBridgeSignal('play_video', 'queryResultReady', fileId),
    prewarmVideo: (fileId) => ApiService._fireAndForget('prewarm_video', Number(fileId)),

    // --- Preview API ---
    getPreviewFile: (fileId) =>
        ApiService._callBridgeSignalWithTimeout('get_preview_file', 'queryResultReady', 120000, fileId),
    loadFullDocument: (fileId) =>
        ApiService._callBridgeSignalWithTimeout('load_full_document', 'queryResultReady', 120000, fileId),
    getPreviewText: (fileId) =>
        ApiService._callBridgeSignal('get_preview_text', 'queryResultReady', fileId),
    getTextPage: (fileId, pageIndex) =>
        ApiService._callBridgeSignal('get_text_page', 'queryResultReady', fileId, pageIndex),

    // --- Audio Player & Local Playlist API ---
    playAudio: (fileId) => ApiService._callBridgeSignal('play_audio', 'queryResultReady', fileId),
    preloadAudio: (fileId) => ApiService._fireAndForget('preload_audio', Number(fileId)),
    controlAudio: (action, value = 0) =>
        ApiService._callBridgeSignal('control_audio_async', 'queryResultReady', action, Math.round(Number(value) || 0)),
    getAllAudioFiles: () => ApiService._callBridgeSignal('get_all_audio_files_async', 'queryResultReady'),
    getPlaylists: () => ApiService._callBridgeSignal('get_playlists_async', 'queryResultReady'),
    getPlaylistItems: (playlistId) =>
        ApiService._callBridgeSignal('get_playlist_items_async', 'queryResultReady', playlistId),
    createPlaylist: (name) =>
        ApiService._callBridgeSignal('create_playlist_async', 'queryResultReady', name),
    renamePlaylist: (playlistId, newName) =>
        ApiService._callBridgeSignal('rename_playlist_async', 'queryResultReady', playlistId, newName),
    deletePlaylist: (playlistId) =>
        ApiService._callBridgeSignal('delete_playlist_async', 'queryResultReady', playlistId),
    addToPlaylist: (playlistId, mapIds) =>
        ApiService._callBridgeSignal('add_to_playlist_async', 'queryResultReady', playlistId, JSON.stringify(mapIds || [])),
    removeFromPlaylist: (playlistId, mapId) =>
        ApiService._callBridgeSignal('remove_from_playlist_async', 'queryResultReady', playlistId, Number(mapId)),
    reorderPlaylistItems: (playlistId, orderedMapIds) =>
        ApiService._callBridgeSignal('reorder_playlist_items_async', 'queryResultReady', playlistId, JSON.stringify(orderedMapIds || [])),

    // --- Share Feature API ---
    _callShareOperation(functionName, callbacksOrProgress, ...args) {
        return new Promise((resolve, reject) => {
            const bridge = window.tdrive_bridge;
            if (!bridge || typeof bridge[functionName] !== 'function' || !bridge.share_operation_finished) {
                reject(new Error(`Share bridge method '${functionName}' is not available.`));
                return;
            }
            const onProgress = typeof callbacksOrProgress === 'function'
                ? callbacksOrProgress
                : callbacksOrProgress?.onProgress;
            const onRequestId = typeof callbacksOrProgress === 'object' && callbacksOrProgress
                ? callbacksOrProgress.onRequestId
                : null;
            const requestId = Date.now().toString(36) + Math.random().toString(36).slice(2);
            if (typeof onRequestId === 'function') {
                onRequestId(requestId);
            }
            let settled = false;

            const cleanup = () => {
                ApiService._pendingOperationCleanups.delete(abortPending);
                try { bridge.share_operation_finished.disconnect(onFinished); } catch (e) { /* ignore */ }
                if (bridge.share_progress_updated && onProgressHandler) {
                    try { bridge.share_progress_updated.disconnect(onProgressHandler); } catch (e) { /* ignore */ }
                }
            };

            const abortPending = () => {
                if (settled) return;
                settled = true;
                cleanup();
                resolve({ success: false, error_code: 'CANCELLED' });
            };

            const onProgressHandler = (payload) => {
                if (!settled && payload && payload.request_id === requestId && typeof onProgress === 'function') {
                    onProgress(payload);
                }
            };

            const onFinished = (payload) => {
                if (settled || !payload || payload.request_id !== requestId) return;
                settled = true;
                cleanup();
                resolve(payload.data || { success: false, error_code: 'INTERNAL_ERROR' });
            };

            ApiService._pendingOperationCleanups.add(abortPending);
            if (bridge.share_progress_updated) {
                bridge.share_progress_updated.connect(onProgressHandler);
            }
            bridge.share_operation_finished.connect(onFinished);
            try {
                bridge[functionName](...args, requestId);
            } catch (err) {
                if (!settled) {
                    settled = true;
                    cleanup();
                    reject(err);
                }
            }
        });
    },
    createShare: (items, callbacksOrProgress) =>
        ApiService._callShareOperation('create_share_async', callbacksOrProgress, JSON.stringify(items || [])),
    previewShare: (shareLink, callbacksOrProgress) =>
        ApiService._callShareOperation('preview_share_async', callbacksOrProgress, String(shareLink || '')),
    importShare: (shareLink, callbacksOrProgress) =>
        ApiService._callShareOperation('import_share_async', callbacksOrProgress, String(shareLink || '')),
    cancelShareOperation: (requestId) =>
        ApiService._callBridge('cancel_share_operation', String(requestId || '')),
    getShares: () => ApiService._callBridgeSignal('get_shares_async', 'queryResultReady'),
    deleteShare: (shareId) =>
        ApiService._callShareOperation('delete_share_async', null, Number(shareId)),
    copyToClipboard: async (text) => {
        if (window.tdrive_bridge && typeof window.tdrive_bridge.copy_to_clipboard === 'function') {
            try {
                const ok = await ApiService._callBridge('copy_to_clipboard', String(text || ''));
                if (ok) return true;
            } catch (e) { /* fallback below */ }
        }
        if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
            try {
                await navigator.clipboard.writeText(String(text || ''));
                return true;
            } catch (e) { /* fallback below */ }
        }
        const ta = document.createElement('textarea');
        ta.value = String(text || '');
        ta.style.position = 'fixed';
        ta.style.opacity = '0';
        document.body.appendChild(ta);
        ta.select();
        let copied = false;
        try { copied = document.execCommand('copy'); } catch (e) { copied = false; }
        document.body.removeChild(ta);
        return copied;
    },
    readFromClipboard: async () => {
        if (window.tdrive_bridge && typeof window.tdrive_bridge.read_from_clipboard === 'function') {
            try {
                const txt = await ApiService._callBridge('read_from_clipboard');
                if (typeof txt === 'string') return txt;
            } catch (e) { /* fallback below */ }
        }
        if (navigator.clipboard && typeof navigator.clipboard.readText === 'function') {
            try {
                return await navigator.clipboard.readText();
            } catch (e) { /* ignore */ }
        }
        return '';
    },
    consumePendingShareLink: async () => {
        if (window.tdrive_bridge && typeof window.tdrive_bridge.consume_pending_share_link === 'function') {
            try {
                const link = await ApiService._callBridge('consume_pending_share_link');
                return typeof link === 'string' ? link.trim() : '';
            } catch (e) { /* ignore */ }
        }
        return '';
    },
    getSystemDiagnostics: () => ApiService._callBridgeSignal('get_system_diagnostics_async', 'queryResultReady'),
    getSessionLogs: (level = 'ALL', limit = 500) =>
        ApiService._callBridgeSignal(
            'get_session_logs_async',
            'queryResultReady',
            String(level || 'ALL'),
            Number(limit || 500)
        ),
    forceCloudSync: () => ApiService._callBridgeSignal('force_cloud_sync_async', 'queryResultReady'),
    getDbEncryptionStatus: () =>
        ApiService._callBridgeSignal('get_db_encryption_status_async', 'queryResultReady'),
    unlockDbEncryption: (password) =>
        ApiService._callBridgeSignalWithTimeout(
            'unlock_db_encryption_async',
            'queryResultReady',
            60000,
            String(password || '')
        ),
    updateDbEncryptionPassword: (enabled, newPassword = '', currentPassword = '') =>
        ApiService._callBridgeSignalWithTimeout(
            'update_db_encryption_password_async',
            'queryResultReady',
            120000,
            Boolean(enabled),
            String(newPassword || ''),
            String(currentPassword || '')
        ),
    clearPreviewCache: () => ApiService._callBridgeSignal('clear_preview_cache_async', 'queryResultReady'),
    openLogsFolder: () => ApiService._callBridge('open_logs_folder'),

    _longOpTimeoutMs: 120000,

    // --- Runtime Components & Auto-Update API ---
    _callLongOperation(functionName, progressSignalName, finishedSignalName, onProgress, ...args) {
        return new Promise((resolve, reject) => {
            const bridge = window.tdrive_bridge;
            if (!bridge || typeof bridge[functionName] !== 'function' || !bridge[finishedSignalName]) {
                reject(new Error(`Bridge method '${functionName}' or signal '${finishedSignalName}' is not available.`));
                return;
            }
            const requestId = Date.now().toString(36) + Math.random().toString(36).slice(2);
            const timeoutMs = Number(ApiService._longOpTimeoutMs) > 0 ? Number(ApiService._longOpTimeoutMs) : 120000;
            let settled = false;
            let timeoutTimer = null;

            const cleanup = () => {
                if (timeoutTimer) {
                    clearTimeout(timeoutTimer);
                    timeoutTimer = null;
                }
                ApiService._pendingOperationCleanups.delete(abortPending);
                try { bridge[finishedSignalName].disconnect(onFinished); } catch (e) { /* ignore */ }
                if (progressSignalName && bridge[progressSignalName] && onProgressHandler) {
                    try { bridge[progressSignalName].disconnect(onProgressHandler); } catch (e) { /* ignore */ }
                }
            };

            const abortPending = () => {
                if (settled) return;
                settled = true;
                cleanup();
                resolve({ success: false, error_code: 'CANCELLED' });
            };

            const resetTimeout = () => {
                if (timeoutTimer) clearTimeout(timeoutTimer);
                timeoutTimer = setTimeout(() => {
                    if (settled) return;
                    settled = true;
                    cleanup();
                    if (typeof bridge.cancel_request === 'function') {
                        try { bridge.cancel_request(requestId); } catch (e) { /* ignore */ }
                    }
                    console.warn(`Bridge long operation '${functionName}' timed out after ${timeoutMs}ms`);
                    resolve({ success: false, error_code: 'TIMEOUT' });
                }, timeoutMs);
            };

            const onProgressHandler = (payload) => {
                if (!settled && payload && payload.request_id === requestId) {
                    resetTimeout();
                    if (typeof onProgress === 'function') {
                        onProgress(payload);
                    }
                }
            };

            const onFinished = (payload) => {
                if (settled || !payload || payload.request_id !== requestId) return;
                settled = true;
                cleanup();
                resolve(payload.data || { success: false, error_code: 'INTERNAL_ERROR' });
            };

            resetTimeout();
            ApiService._pendingOperationCleanups.add(abortPending);
            if (progressSignalName && bridge[progressSignalName]) {
                bridge[progressSignalName].connect(onProgressHandler);
            }
            bridge[finishedSignalName].connect(onFinished);
            try {
                bridge[functionName](...args, requestId);
            } catch (err) {
                if (!settled) {
                    settled = true;
                    cleanup();
                    reject(err);
                }
            }
        });
    },

    getComponentsStatus: () => ApiService._callBridgeSignal('get_components_status_async', 'queryResultReady'),
    downloadComponent: (componentName, options = {}) =>
        ApiService._callLongOperation(
            'download_component_async',
            'component_progress_updated',
            'component_operation_finished',
            options?.onProgress,
            String(componentName || ''),
            Boolean(options?.reinstall)
        ),
    cancelComponentDownload: (componentName) =>
        ApiService._callBridge('cancel_component_download', String(componentName || '')),
    checkForUpdates: (force = false) =>
        ApiService._callBridgeSignal('check_for_updates_async', 'queryResultReady', Boolean(force)),
    downloadUpdate: (options = {}) =>
        ApiService._callLongOperation(
            'download_update_async',
            'update_progress_updated',
            'update_operation_finished',
            options?.onProgress
        ),
    cancelUpdateDownload: () => ApiService._callBridge('cancel_update_download'),
    skipUpdateVersion: (version) => ApiService._callBridge('skip_update_version', String(version || '')),
    installUpdate: (installerPath = '') =>
        ApiService._callBridgeSignal('install_update_async', 'queryResultReady', String(installerPath || '')),
    openExternalUrl: (url) => ApiService._callBridge('open_external_url', String(url || '')),

    // --- Native Workspace, Telegram Browser & Media Ingest ---
    syncNavRailState: (stateObj) => ApiService._fireAndForget('sync_nav_rail_state', JSON.stringify(stateObj || {})),
    openWebBrowserWorkspace: (url = '') => ApiService._fireAndForget('open_web_browser_workspace', String(url || '')),
    notifyPageTransitionReady: (token) =>
        ApiService._fireAndForget('notify_page_transition_ready', Number(token || 0)),
    requestTelegramJump: (chatId, msgId) =>
        ApiService._fireAndForget('request_telegram_jump', String(chatId || ''), Number(msgId || 0)),
    listTgDialogs: (searchQuery = '') =>
        ApiService._callBridgeSignal('list_tg_dialogs_async', 'queryResultReady', String(searchQuery || '')),
    listTgDialogsPage: (options = {}) =>
        ApiService._callBridgeSignal('list_tg_dialogs_page_async', 'queryResultReady', JSON.stringify(options || {})),
    listTgForumTopics: (chatId, options = {}) => {
        if (
            options &&
            options.force_refresh &&
            window.tdrive_bridge &&
            typeof window.tdrive_bridge.list_tg_forum_topics_with_options_async === 'function'
        ) {
            return ApiService._callBridgeSignal(
                'list_tg_forum_topics_with_options_async',
                'queryResultReady',
                String(chatId || ''),
                JSON.stringify({ force_refresh: true })
            );
        }
        return ApiService._callBridgeSignal('list_tg_forum_topics_async', 'queryResultReady', String(chatId || ''));
    },
    listTgMessages: (chatId, options = {}) =>
        ApiService._callBridgeSignal(
            'list_tg_messages_async',
            'queryResultReady',
            String(chatId || ''),
            JSON.stringify(options || {})
        ),
    resolveTgLink: (link) =>
        ApiService._callBridgeSignal('resolve_tg_link_async', 'queryResultReady', String(link || '')),
    getOriginalTgSource: (mapId) =>
        ApiService._callBridgeSignal('get_original_tg_source_async', 'queryResultReady', Number(mapId)),
    playTgPreviewVideo: (chatId, msgId, title = '') =>
        ApiService._callBridgeSignal(
            'play_tg_preview_video_async',
            'queryResultReady',
            String(chatId || ''),
            Number(msgId || 0),
            String(title || '')
        ),
    enqueueTelegramIngest: (payload) =>
        ApiService._callBridgeSignal('enqueue_telegram_ingest_async', 'queryResultReady', JSON.stringify(payload || {})),
    parseIngestUrl: (payload) =>
        ApiService._callBridgeSignal('parse_ingest_url_async', 'queryResultReady', JSON.stringify(payload || {})),
    enqueueWebIngest: (payload) =>
        ApiService._callBridgeSignal('enqueue_web_ingest_async', 'queryResultReady', JSON.stringify(payload || {})),
    cancelIngestTask: (taskId) =>
        ApiService._callBridgeSignal('cancel_ingest_task_async', 'queryResultReady', String(taskId || '')),
    getIngestToolsStatus: () => ApiService._callBridgeSignal('get_ingest_tools_status_async', 'queryResultReady'),
    updateYtDlp: (force = true) =>
        ApiService._callBridgeSignal('update_ytdlp_async', 'queryResultReady', Boolean(force)),
    getIngestTaskLog: (taskId) =>
        ApiService._callBridgeSignal('get_ingest_task_log_async', 'queryResultReady', String(taskId || '')),
    recoverUnfinishedIngests: () =>
        ApiService._callBridgeSignal('recover_unfinished_ingests_async', 'queryResultReady'),
    reportNetworkStatus: (isOnline) =>
        ApiService._fireAndForget('report_network_status', Boolean(isOnline)),
};