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

    _callBridgePreferSignal(asyncSlotName, syncSlotName, ...args) {
        if (
            window.tdrive_bridge &&
            typeof window.tdrive_bridge[asyncSlotName] === 'function' &&
            window.tdrive_bridge.queryResultReady
        ) {
            return ApiService._callBridgeSignal(asyncSlotName, 'queryResultReady', ...args);
        }
        return ApiService._callBridge(syncSlotName, ...args);
    },

    _fireAndForget(functionName, ...args) {
        if (window.tdrive_bridge && typeof window.tdrive_bridge[functionName] === 'function') {
            window.tdrive_bridge[functionName](...args);
        } else {
            console.error(`Bridge function '${functionName}' is not available for a fire-and-forget call.`);
        }
    },

    _callBridgeSignal(functionName, signalName, ...args) {
        return new Promise((resolve, reject) => {
            if (window.tdrive_bridge && window.tdrive_bridge[functionName] && window.tdrive_bridge[signalName]) {
                const requestId = Date.now().toString(36) + Math.random().toString(36).substr(2);
                const TIMEOUT_MS = 30000;
                let settled = false;
                const timeout = setTimeout(() => {
                    if (settled) return;
                    settled = true;
                    try { window.tdrive_bridge[signalName].disconnect(handler); } catch (e) { /* ignore */ }
                    console.warn(`Bridge call '${functionName}' timed out after ${TIMEOUT_MS}ms`);
                    resolve({ success: false, error_code: 'TIMEOUT' });
                }, TIMEOUT_MS);
                const handler = (result) => {
                    if (result && result.request_id === requestId) {
                        if (settled) return;
                        settled = true;
                        clearTimeout(timeout);
                        try { window.tdrive_bridge[signalName].disconnect(handler); } catch (e) { /* ignore */ }
                        if (result.data && result.data.success === false) {
                            console.warn(`Bridge call '${functionName}' reported a failure:`, result.data.error_code);
                        }
                        resolve(result.data);
                    }
                };
                window.tdrive_bridge[signalName].connect(handler);
                window.tdrive_bridge[functionName](...args, requestId);
            } else {
                console.error(`Bridge function '${functionName}' or signal '${signalName}' is not available.`);
                reject(new Error("Bridge or Signal is not available."));
            }
        });
    },

    getUserInfo: () => ApiService._callBridgePreferSignal('get_user_info_async', 'get_user_info'),
    getUserAvatar: () => ApiService._callBridgePreferSignal('get_user_avatar_async', 'get_user_avatar'),
    logout: () => ApiService._callBridgePreferSignal('logout_async', 'logout'),
    getSettings: async () => {
        const raw = await ApiService._callBridge('get_settings');
        if (typeof raw === 'string') {
            try { return JSON.parse(raw); } catch (e) { return {}; }
        }
        return raw || {};
    },

    getFolderTreeData: () => ApiService._callBridgePreferSignal('get_folder_tree_data_async', 'get_folder_tree_data'),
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
                    try { window.tdrive_bridge.queryResultReady.disconnect(handler); } catch (e) { /* ignore */ }
                };

                const resetTimeout = () => {
                    if (timeoutTimer) clearTimeout(timeoutTimer);
                    timeoutTimer = setTimeout(() => {
                        if (settled) return;
                        settled = true;
                        cleanup();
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
                window.tdrive_bridge.queryResultReady.connect(handler);
                window.tdrive_bridge.search_db_items(baseFolderId, term, requestId);
            } else {
                reject(new Error("Bridge or Signal is not available."));
            }
        });
    },

    renameItem: (id, newName, type) =>
        ApiService._callBridgePreferSignal('rename_item_async', 'rename_item', id, newName, type),
    deleteItems: (items) =>
        ApiService._callBridgePreferSignal('delete_items_async', 'delete_items', items),
    restoreItems: (items) =>
        ApiService._callBridgePreferSignal('restore_items_async', 'restore_items', items),
    deleteItemsPermanently: (items) =>
        ApiService._callBridgePreferSignal('delete_items_permanently_async', 'delete_items_permanently', items),
    emptyTrash: () =>
        ApiService._callBridgePreferSignal('empty_trash_async', 'empty_trash'),
    getTrashItems: () =>
        ApiService._callBridgePreferSignal('get_trash_items_async', 'get_trash_items'),
    moveItems: (items, targetFolderId) =>
        ApiService._callBridgePreferSignal('move_items_async', 'move_items', items, targetFolderId),
    createFolder: (parentId, folderName) =>
        ApiService._callBridgePreferSignal('create_folder_async', 'create_folder', parentId, folderName),
    getFileExtendedDetails: async (mapId) => {
        if (window.tdrive_bridge && typeof window.tdrive_bridge.get_file_extended_details_async === 'function' && window.tdrive_bridge.queryResultReady) {
            return ApiService._callBridgeSignal('get_file_extended_details_async', 'queryResultReady', mapId);
        }
        const raw = await ApiService._callBridge('get_file_extended_details', mapId);
        if (typeof raw === 'string') {
            try { return JSON.parse(raw); } catch { return { success: false }; }
        }
        return raw || { success: false };
    },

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

    uploadFiles: (parentId, files) => ApiService._callBridge('upload_files', parentId, files),
    uploadFolder: (parentId, folderPath, taskId) => ApiService._callBridge('upload_folder', parentId, folderPath, taskId),
    downloadItems: (items, destination) => ApiService._callBridge('download_items', items, destination),
    
    cancelTransfer: (taskId) => ApiService._callBridge('cancel_transfer', taskId),
    reorderTransfers: (orderedTaskIdsJson) => ApiService._callBridge('reorder_transfers', orderedTaskIdsJson),
    pauseTransfer: (taskId) => ApiService._callBridge('pause_transfer', taskId),
    resumeTransfer: (taskId) => ApiService._callBridge('resume_transfer', taskId),
    removeTransferHistory: (taskId) => ApiService._callBridge('remove_transfer_history', taskId),
    
    getIncompleteTransfers: () => ApiService._callBridge('get_incomplete_transfers'),
    getAllFileStatuses: () => ApiService._callBridge('get_all_file_statuses'),
    getInitialStats: () => ApiService._callBridge('get_initial_stats'),

    // --- Gallery API ---
    getThumbnails: (folderId) => ApiService._callBridgeSignal('get_thumbnails', 'queryResultReady', folderId),
    getPreview: (fileId) => ApiService._callBridgeSignal('get_preview', 'queryResultReady', fileId),
    playVideo: (fileId) => ApiService._callBridgeSignal('play_video', 'queryResultReady', fileId),

    // --- Preview API ---
    getPreviewFile: (fileId) =>
        ApiService._callBridgeSignal('get_preview_file', 'queryResultReady', fileId),
    loadFullDocument: (fileId) =>
        ApiService._callBridgeSignal('load_full_document', 'queryResultReady', fileId),
    getPreviewText: (fileId) =>
        ApiService._callBridgeSignal('get_preview_text', 'queryResultReady', fileId),
    getTextPage: (fileId, pageIndex) =>
        ApiService._callBridgeSignal('get_text_page', 'queryResultReady', fileId, pageIndex),

    // --- Audio Player & Local Playlist API ---
    playAudio: (fileId) => ApiService._callBridgeSignal('play_audio', 'queryResultReady', fileId),
    preloadAudio: (fileId) => ApiService._fireAndForget('preload_audio', Number(fileId)),
    controlAudio: (action, value = 0) => ApiService._callBridge('control_audio', action, Math.round(Number(value) || 0)),
    getAllAudioFiles: () => ApiService._callBridge('get_all_audio_files'),
    getPlaylists: () => ApiService._callBridge('get_playlists'),
    getPlaylistItems: (playlistId) => ApiService._callBridge('get_playlist_items', playlistId),
    createPlaylist: (name) => ApiService._callBridge('create_playlist', name),
    renamePlaylist: (playlistId, newName) => ApiService._callBridge('rename_playlist', playlistId, newName),
    deletePlaylist: (playlistId) => ApiService._callBridge('delete_playlist', playlistId),
    addToPlaylist: (playlistId, mapIds) => ApiService._callBridge('add_to_playlist', playlistId, JSON.stringify(mapIds || [])),
    removeFromPlaylist: (playlistId, mapId) => ApiService._callBridge('remove_from_playlist', playlistId, Number(mapId)),
    reorderPlaylistItems: (playlistId, orderedMapIds) =>
        ApiService._callBridge('reorder_playlist_items', playlistId, JSON.stringify(orderedMapIds || [])),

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
                try { bridge.share_operation_finished.disconnect(onFinished); } catch (e) { /* ignore */ }
                if (bridge.share_progress_updated && onProgressHandler) {
                    try { bridge.share_progress_updated.disconnect(onProgressHandler); } catch (e) { /* ignore */ }
                }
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

            if (bridge.share_progress_updated) {
                bridge.share_progress_updated.connect(onProgressHandler);
            }
            bridge.share_operation_finished.connect(onFinished);
            bridge[functionName](...args, requestId);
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
    forceCloudSync: () => ApiService._callBridgeSignal('force_cloud_sync_async', 'queryResultReady'),
    clearPreviewCache: () => ApiService._callBridgeSignal('clear_preview_cache_async', 'queryResultReady'),
    openLogsFolder: () => ApiService._callBridge('open_logs_folder'),
};