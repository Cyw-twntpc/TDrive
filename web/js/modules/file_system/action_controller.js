const ActionController = {
    _appState: null,
    _apiService: null,
    _uiModals: null,
    _refreshAllCallback: null,
    _navigateToCallback: null,
    _uiManager: null,
    _isLoggingOut: false,
    _isOpeningVideo: false,
    _refreshingThumbIds: new Set(),

    init(dependencies) {
        ActionController._appState = dependencies.appState;
        ActionController._apiService = dependencies.apiService;
        ActionController._uiModals = dependencies.uiModals;
        ActionController._refreshAllCallback = dependencies.refreshAllCallback;
        ActionController._navigateToCallback = dependencies.navigateToCallback;
        ActionController._uiManager = dependencies.uiManager;
    },

    _notify(type, message, options = {}) {
        if (typeof ToastManager !== 'undefined' && typeof ToastManager.show === 'function') {
            return ToastManager.show(message, { ...options, type });
        }
        return null;
    },

    async handleMove() {
        if (ActionController._appState.selectedItems.length === 0) {
            return await ActionController._uiModals.showAlert(window.t('dialog.alert_title'), window.t('dialog.select_move_item'), 'btn-primary');
        }
        if (ActionController._appState.selectedItems.some(item => item.type === 'folder' && UIManager.isSharedRoot(item))) {
            return await ActionController._uiModals.showAlert(window.t('dialog.err_invalid_op'), window.t('share.special_folder_locked'), 'btn-primary');
        }

        return ActionView.showMoveModal(
            ActionController._appState,
            ActionController._uiManager,
            ActionController._uiModals,
            async (selectedTargetId) => {
                const itemsToMove = ActionController._appState.selectedItems.map(item => ({ id: item.id, type: item.type, folder_type: item.folder_type }));
                await ActionController.executeMove(itemsToMove, selectedTargetId);
            }
        );
    },

    isValidMove(items, targetFolderId) {
        if (!items || items.length === 0) return false;

        const targetId = Number(targetFolderId);
        // Block moving the special root folder itself, and block moving ANY item into the special folder or its sub-paths.
        if (items.some(item => item.type === 'folder' && UIManager.isSharedRoot(item))) return false;
        if (UIManager.isInsideSharedZone(targetId, ActionController._appState?.folderMap)) return false;

        const isSelf = items.some(item => item.type === 'folder' && item.id === targetId);
        if (isSelf) return false;

        const isCircular = items.some(item => {
            if (item.type !== 'folder') return false;
            let current = targetId;

            let depth = 0;
            while (current && depth < 100) {
                if (current === item.id) return true;
                const folder = ActionController._appState.folderMap.get(current);
                current = folder ? folder.parent_id : null;
                depth++;
            }
            return false;
        });
        if (isCircular) return false;
        return true;
    },

    async executeMove(items, targetFolderId) {
        if (!items || items.length === 0) return;
        if (!ActionController._appState.isSearching && targetFolderId === ActionController._appState.currentFolderId) return;

        if (UIManager.isInsideSharedZone(targetFolderId, ActionController._appState?.folderMap) ||
            items.some(item => item.type === 'folder' && UIManager.isSharedRoot(item))) {
            ActionController._uiModals.showAlert(window.t('dialog.err_invalid_op'), window.t('share.move_into_blocked'), 'btn-danger');
            return;
        }

        const isCircular = items.some(item => {
            if (item.type !== 'folder') return false;
            let current = targetFolderId;
            while (current) {
                if (current === item.id) return true;
                const folder = ActionController._appState.folderMap.get(current);
                current = folder ? folder.parent_id : null;
            }
            return false;
        });

        if (isCircular) {
            ActionController._uiModals.showAlert(window.t('dialog.invalid_move'), window.t('dialog.invalid_move_sub'), 'btn-danger');
            return;
        }
        ActionController._uiManager.startProgress();
        ActionController._uiManager.setInteractionLock(true);

        try {
            const result = await ActionController._apiService.moveItems(items, targetFolderId);
            if (result.success) {
                await ActionController._refreshAllCallback();
                ActionController._notify('success', window.t('ux.toast_moved').replace('{count}', String(items.length)));
            } else {
                ActionController._uiManager.handleBackendError(result);
            }
        } catch (error) {
            console.error("Move operation failed:", error);
            ActionController._uiManager.handleBackendError({ message: window.t('dialog.err_backend') });
        } finally {
            ActionController._uiManager.stopProgress();
            ActionController._uiManager.setInteractionLock(false);
        }
    },

    async handleDetails() {
        ActionView.showDetailsModal(ActionController._appState, ActionController._uiModals);
    },

    async handleRename(item) {
        const { id, name, type } = item;
        const parentId = item.parent_id ?? ActionController._appState.currentFolderId;
        if ((type === 'folder' && UIManager.isSharedRoot(item)) ||
            UIManager.isInsideSharedZone(parentId, ActionController._appState.folderMap)) {
            return await ActionController._uiModals.showAlert(window.t('dialog.err_invalid_op'), window.t('share.rename_blocked_in_shared'), 'btn-primary');
        }

        await ActionController._uiModals.showPrompt(
            window.t('menu.rename'),
            window.t('dialog.rename_prompt').replace('{name}', name),
            name,
            async (newName) => {
                if (newName === name) return { success: true };

                try {
                    const result = await ActionController._apiService.renameItem(id, newName, type);
                    if (result.success) {
                        await ActionController._refreshAllCallback();
                        ActionController._notify('success', window.t('ux.toast_renamed'));
                        return { success: true };
                    } else {
                        return { success: false, error_code: result.error_code };
                    }
                } catch (error) {
                    console.error("Rename operation failed:", error);
                    return { success: false, message: window.t('dialog.err_backend') };
                }
            },
            'filename'
        );
    },

    async handleDelete() {
        if (ActionController._appState.selectedItems.length === 0) {
            return await ActionController._uiModals.showAlert(window.t('dialog.alert_title'), window.t('dialog.select_del_item'), 'btn-primary');
        }
        if (ActionController._appState.selectedItems.some(item => item.type === 'folder' && UIManager.isSharedRoot(item))) {
            return await ActionController._uiModals.showAlert(window.t('dialog.err_invalid_op'), window.t('share.special_folder_locked'), 'btn-primary');
        }
        
        ActionController._uiManager.startProgress();
        ActionController._uiManager.setInteractionLock(true);
        try {
            const itemsToDelete = ActionController._appState.selectedItems.map(item => ({ id: item.id, type: item.type }));
            const result = await ActionController._apiService.deleteItems(itemsToDelete);
            if (result.success) {
                await ActionController._refreshAllCallback();
                const undoItems = itemsToDelete.map(entry => ({ ...entry }));
                ActionController._notify(
                    'success',
                    window.t('ux.toast_moved_to_trash').replace('{count}', String(undoItems.length)),
                    {
                        duration: 5500,
                        actionLabel: window.t('ux.btn_undo'),
                        onAction: async () => {
                            try {
                                const restoreRes = await ActionController._apiService.restoreItems(undoItems);
                                if (restoreRes && restoreRes.success) {
                                    await ActionController._refreshAllCallback();
                                    ActionController._notify('info', window.t('ux.toast_restored'));
                                } else {
                                    ActionController._uiManager.handleBackendError(restoreRes);
                                }
                            } catch (err) {
                                console.error('Undo delete failed:', err);
                                ActionController._uiManager.handleBackendError({ message: window.t('dialog.restore_failed') });
                            }
                        },
                    }
                );
            } else {
                ActionController._uiManager.handleBackendError(result);
            }
        } catch (error) {
            console.error("Delete operation failed:", error);
            ActionController._uiManager.handleBackendError({ message: window.t('dialog.err_backend') });
        } finally {
            ActionController._uiManager.stopProgress();
            ActionController._uiManager.setInteractionLock(false);
        }
    },

    async handleNewFolder() {
        if (UIManager.isInsideSharedZone(ActionController._appState.currentFolderId, ActionController._appState.folderMap)) {
            return await ActionController._uiModals.showAlert(window.t('dialog.err_invalid_op'), window.t('share.write_blocked_in_shared'), 'btn-primary');
        }
        await ActionController._uiModals.showPrompt(
            window.t('dialog.new_folder'),
            window.t('dialog.new_folder_prompt'),
            window.t('dialog.unnamed_folder'),
            async (newFolderName) => {
                try {
                    const result = await ActionController._apiService.createFolder(ActionController._appState.currentFolderId, newFolderName);
                    if (result.success) {
                        await ActionController._refreshAllCallback();
                        ActionController._notify('success', window.t('ux.toast_folder_created').replace('{name}', newFolderName));
                        return { success: true };
                    } else {
                        return { success: false, error_code: result.error_code };
                    }
                } catch (error) {
                    console.error("Create folder operation failed:", error);
                    return { success: false, message: window.t('dialog.err_backend') };
                }
            }
        );
    },

    async handleDownload() {
        if (ActionController._appState.selectedItems.length === 0) {
            return await ActionController._uiModals.showAlert(window.t('dialog.alert_title'), window.t('dialog.select_dl_item'), 'btn-primary');
        }

        let destinationDir = null;
        const settings = await ActionController._apiService.getSettings();
        const useDefault = settings.useDefaultDownloadPath === true || settings.useDefaultDownloadPath === 'true';

        if (useDefault) {
            destinationDir = settings.defaultDownloadPath;
            if (!destinationDir) {
                await ActionController._uiModals.showAlert(window.t('dialog.err_title'), window.t('dialog.dl_path_not_set'), 'btn-primary');
                return;
            }
        } else {
            UIManager.toggleModal('blocking-overlay', true);
            try {
                destinationDir = await ActionController._apiService.selectDirectory(window.t('dialog.select_dl_folder'));
            } finally {
                UIManager.toggleModal('blocking-overlay', false);
            }
            if (!destinationDir) return; 
        }

        TransferModel.currentDownloadDestination = destinationDir;

        const itemsToDownload = [];
        let duplicateCount = 0;

        const normalizedDestDir = TransferModel._normalizeDirPath(destinationDir);

        for (const item of ActionController._appState.selectedItems) {
            let isDuplicate = false;
            for (const task of TransferModel.downloads.values()) {
                const taskDest = task.destinationDir || TransferModel._parentDirOf(task.localPath) || task.localPath;
                if (['queued', 'transferring', 'paused'].includes(task.status) &&
                    task.db_id === item.id &&
                    Boolean(task.isFolder) === (item.type === 'folder') &&
                    TransferModel._normalizeDirPath(taskDest) === normalizedDestDir) {

                    isDuplicate = true;
                    break;
                }
            }

            if (isDuplicate) {
                duplicateCount++;
                continue;
            }

            itemsToDownload.push({
                db_id: item.id,
                task_id: crypto.randomUUID(),
                type: item.type,
                name: item.name,
                size: item.raw_size,
                destinationDir: destinationDir
            });
        }

        if (duplicateCount > 0) {
            const dupMsg = window.t('dialog.dl_duplicate_skip').replace('{count}', duplicateCount);
            if (!ActionController._notify('warning', dupMsg, { duration: 2400 })) {
                ActionController._uiModals.showAlert(window.t('dialog.alert_title'), dupMsg, 'btn-secondary');
            }
        }

        if (itemsToDownload.length > 0) {
            itemsToDownload.forEach(item => TransferModel.addDownload(item));
            ActionController._apiService.downloadItems(itemsToDownload, destinationDir);
            ActionController._notify('info', window.t('ux.toast_download_queued').replace('{count}', String(itemsToDownload.length)));
        }
    },

    async handleExternalPathsDrop(rawPaths) {
        if (!Array.isArray(rawPaths) || rawPaths.length === 0) return;
        if (UIManager.isInsideSharedZone(ActionController._appState.currentFolderId, ActionController._appState.folderMap)) {
            await ActionController._uiModals.showAlert(window.t('dialog.err_invalid_op'), window.t('share.write_blocked_in_shared'), 'btn-primary');
            return;
        }
        const paths = rawPaths.filter(p => typeof p === 'string' && p.length > 0);
        if (paths.length === 0) return;

        let targetFolderId = Number(ActionController._appState.currentFolderId);
        if (!Number.isFinite(targetFolderId) || targetFolderId <= 0) {
            const folderMap = ActionController._appState.folderMap;
            if (folderMap && typeof folderMap.values === 'function') {
                for (const f of folderMap.values()) {
                    if (f && (f.parent_id === null || f.parent_id === undefined) && f.name === 'TDrive') {
                        targetFolderId = Number(f.id);
                        break;
                    }
                }
            }
        }
        if (!Number.isFinite(targetFolderId) || targetFolderId <= 0) return;

        const classified = await ActionController._apiService.classifyLocalPaths(paths);
        const files = Array.isArray(classified?.files) ? classified.files : [];
        const folders = Array.isArray(classified?.folders) ? classified.folders : [];

        if (files.length > 0) {
            await ActionController.handleFileUpload(files);
        }

        const currentContents = ActionController._appState.currentFolderContents || { files: [], folders: [] };
        let queuedFolders = 0;
        for (const folderPath of folders) {
            const folderName = folderPath.split(/[\\/]/).filter(Boolean).pop() || folderPath;
            const isDuplicate = (currentContents.files || []).some(f => f.name === folderName)
                || (currentContents.folders || []).some(f => f.name === folderName);
            if (isDuplicate) {
                const dupMsg = window.t('dialog.file_exists').replace('{name}', folderName);
                if (!ActionController._notify('warning', dupMsg)) {
                    ActionController._uiModals.showAlert(
                        window.t('dialog.ul_failed'),
                        dupMsg
                    );
                }
                continue;
            }

            const taskId = (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function')
                ? crypto.randomUUID()
                : ('ul_dir_' + Date.now() + '_' + Math.floor(Math.random() * 10000));
            TransferModel.addUpload({
                task_id: taskId,
                name: folderName,
                localPath: folderPath,
                parentFolderId: targetFolderId,
                isFolder: true,
                size: 0
            });
            if (typeof TransferView !== 'undefined' && typeof TransferView.updateAllUI === 'function') {
                TransferView.updateAllUI();
            }
            queuedFolders += 1;
            const res = await ActionController._apiService.uploadFolder(targetFolderId, folderPath, taskId);
            if (res && res.success === false) {
                TransferModel.updateTask({
                    id: taskId,
                    status: 'failed',
                    error_code: res.error_code || 'TASK_FAILED'
                });
                if (typeof TransferView !== 'undefined' && typeof TransferView.updateAllUI === 'function') {
                    TransferView.updateAllUI();
                }
            }
        }
        if (queuedFolders > 0) {
            ActionController._notify('info', window.t('ux.toast_upload_queued').replace('{count}', String(queuedFolders)));
        }
    },

    async handleFileUpload(preselectedPaths = null) {
        if (UIManager.isInsideSharedZone(ActionController._appState.currentFolderId, ActionController._appState.folderMap)) {
            return await ActionController._uiModals.showAlert(window.t('dialog.err_invalid_op'), window.t('share.write_blocked_in_shared'), 'btn-primary');
        }
        const hasPathArray = Array.isArray(preselectedPaths) && preselectedPaths.length > 0
            && preselectedPaths.every(p => typeof p === 'string');
        if (!hasPathArray) {
            UIManager.toggleModal('blocking-overlay', true);
        }
        try {
            const localPaths = hasPathArray
                ? preselectedPaths
                : await ActionController._apiService.selectFiles(true, window.t('dialog.select_ul_file'));
            if (!localPaths || localPaths.length === 0) return;

            const parentId = ActionController._appState.currentFolderId;
            const filesToUpload = [];
            const duplicateNames = [];

            localPaths.forEach(path => {
                const fileName = String(path || '').replace(/[\\/]+$/, '').split(/[\\/]/).pop();
                if (!fileName) return;
                const isDuplicate = ActionController._appState.currentFolderContents.files.some(f => f.name === fileName) ||
                    ActionController._appState.currentFolderContents.folders.some(f => f.name === fileName);

                if (isDuplicate) {
                    duplicateNames.push(fileName);
                    return;
                }

                const fileToUploadData = {
                    localPath: path,
                    name: fileName,
                    task_id: crypto.randomUUID(),
                    parentFolderId: parentId,
                    isFolder: false 
                };
                TransferModel.addUpload(fileToUploadData);
                filesToUpload.push(fileToUploadData);
            });

            if (duplicateNames.length > 0) {
                const previewNames = duplicateNames.slice(0, 3).join(', ');
                const suffix = duplicateNames.length > 3 ? ` (+${duplicateNames.length - 3})` : '';
                const dupToastMsg = window.t('ux.toast_upload_duplicates_skipped')
                    .replace('{count}', String(duplicateNames.length))
                    .replace('{names}', `${previewNames}${suffix}`);
                if (!ActionController._notify('warning', dupToastMsg, { duration: 2400 })) {
                    ActionController._uiModals.showAlert(
                        window.t('dialog.ul_failed'),
                        window.t('dialog.file_exists').replace('{name}', duplicateNames[0])
                    );
                }
            }

            if (filesToUpload.length > 0) {
                ActionController._apiService.uploadFiles(parentId, filesToUpload.map(f => ({ local_path: f.localPath, task_id: f.task_id })));
                ActionController._notify('info', window.t('ux.toast_upload_queued').replace('{count}', String(filesToUpload.length)));
            }
        } finally {
            UIManager.toggleModal('blocking-overlay', false);
        }
    },

    async handleFolderUpload() {
        if (UIManager.isInsideSharedZone(ActionController._appState.currentFolderId, ActionController._appState.folderMap)) {
            return await ActionController._uiModals.showAlert(window.t('dialog.err_invalid_op'), window.t('share.write_blocked_in_shared'), 'btn-primary');
        }
        UIManager.toggleModal('blocking-overlay', true);
        try {
            const folderPath = await ActionController._apiService.selectDirectory(window.t('dialog.select_ul_folder'));
            if (!folderPath) return;

            const parentId = ActionController._appState.currentFolderId;
            const folderName = String(folderPath || '').replace(/[\\/]+$/, '').split(/[\\/]/).pop();
            if (!folderName) return;

            const isDuplicate = ActionController._appState.currentFolderContents.files.some(f => f.name === folderName) ||
                ActionController._appState.currentFolderContents.folders.some(f => f.name === folderName);

            if (isDuplicate) {
                const dupMsg = window.t('dialog.file_exists').replace('{name}', folderName);
                if (!ActionController._notify('warning', dupMsg)) {
                    ActionController._uiModals.showAlert(window.t('dialog.ul_failed'), dupMsg);
                }
                return;
            }

            const taskId = crypto.randomUUID();

            TransferModel.addUpload({
                task_id: taskId,
                name: folderName,
                localPath: folderPath,
                parentFolderId: parentId,
                isFolder: true,
                size: 0
            });

            ActionController._apiService.uploadFolder(parentId, folderPath, taskId);
            ActionController._notify('info', window.t('ux.toast_upload_queued').replace('{count}', '1'));

        } finally {
            UIManager.toggleModal('blocking-overlay', false);
        }
    },

    handleSearch(term) {
        document.getElementById('search-clear-btn')?.classList.toggle('hidden', !term || term.trim() === '');
        if (!term || term.trim() === '') {
            ActionController.exitSearchMode();
            ActionController._navigateToCallback(ActionController._appState.currentFolderId);
            return;
        }

        const requestId = Date.now().toString();
        ActionController._appState.currentViewRequestId = requestId;
        ActionController._appState.isSearching = true;
        ActionController._appState.searchTerm = term.trim();

        ActionController._uiManager.startProgress();
        ActionController._appState.currentFolderContents = { folders: [], files: [] }; 
        FileListHandler.sortAndRender(ActionController._appState); 
        FileListView.updateBreadcrumb(ActionController._appState, ActionController._navigateToCallback);

        const rootFolder = ActionController._appState.folderTreeData.find(f => f.parent_id === null && f.name === 'TDrive')
            || ActionController._appState.folderTreeData.find(f => f.parent_id === null && f.name !== 'Recycle Bin')
            || ActionController._appState.folderTreeData.find(f => f.parent_id === null);
        const baseFolderId = (ActionController._appState.searchScope === 'all' && rootFolder) ? rootFolder.id : ActionController._appState.currentFolderId;

        let renderTimer = null;
        let hasPendingBatch = false;
        const flushSearchRender = () => {
            if (renderTimer) {
                clearTimeout(renderTimer);
                renderTimer = null;
            }
            if (!hasPendingBatch) return;
            hasPendingBatch = false;
            if (ActionController._appState.currentViewRequestId === requestId) {
                FileListHandler.sortAndRender(ActionController._appState);
            }
        };

        const onBatch = (data) => {
            if (ActionController._appState.currentViewRequestId !== requestId) return;
            if (data.folders) ActionController._appState.currentFolderContents.folders.push(...data.folders);
            if (data.files) ActionController._appState.currentFolderContents.files.push(...data.files);
            hasPendingBatch = true;
            if (!renderTimer) {
                renderTimer = setTimeout(flushSearchRender, 80);
            }
        };

        ActionController._apiService.searchDbItems(baseFolderId, ActionController._appState.searchTerm, onBatch).then(response => {
            if (ActionController._appState.currentViewRequestId !== requestId) {
                if (renderTimer) clearTimeout(renderTimer);
                return;
            }
            flushSearchRender();
            ActionController._uiManager.stopProgress();
            if (!response.success) {
                ActionController._uiManager.handleBackendError({ error_code: response.error_code || 'SEARCH_FAILED' });
            }
        }).catch(err => {
            if (renderTimer) clearTimeout(renderTimer);
            if (ActionController._appState.currentViewRequestId === requestId) {
                ActionController._uiManager.stopProgress();
                console.error('Search failed:', err);
                ActionController._uiManager.handleBackendError({ error_code: 'SEARCH_FAILED' });
            }
        });
    },

    exitSearchMode() {
        ActionController._appState.isSearching = false;
        ActionController._appState.searchTerm = '';
        const input = document.querySelector('.search-bar input');
        if (input) input.value = '';
        document.getElementById('search-clear-btn')?.classList.add('hidden');
    },

    _hasActiveTasksForLogout() {
        if (typeof TransferModel !== 'undefined') {
            const hasRunning = (taskMap) => {
                if (!taskMap || typeof taskMap.values !== 'function') return false;
                for (const task of taskMap.values()) {
                    if (task && (task.status === 'transferring' || task.status === 'queued')) {
                        return true;
                    }
                }
                return false;
            };
            if (hasRunning(TransferModel.uploads) || hasRunning(TransferModel.downloads)) {
                return true;
            }
        }
        return typeof ShareController !== 'undefined' && Boolean(ShareController._isOperating);
    },

    async handleLogout() {
        if (ActionController._isLoggingOut) return;
        const msgKey = ActionController._hasActiveTasksForLogout()
            ? 'dialog.confirm_logout_active_msg'
            : 'dialog.confirm_logout_msg';
        const confirmed = await ActionController._uiModals.showConfirm(window.t('dialog.confirm_logout'), window.t(msgKey));
        if (confirmed) {
            ActionController._isLoggingOut = true;
            ActionController._uiManager.startProgress();
            ActionController._uiManager.setInteractionLock(true);
            try {
                const result = await ActionController._apiService.logout();
                if (result && result.success === false) {
                    ActionController._isLoggingOut = false;
                    ActionController._uiManager.handleBackendError(result);
                    ActionController._uiManager.stopProgress();
                    ActionController._uiManager.setInteractionLock(false);
                    return;
                }
                if (window.tdrive_bridge && typeof window.tdrive_bridge.notify_logout_complete === 'function') {
                    window.tdrive_bridge.notify_logout_complete();
                } else {
                    window.location.href = 'login.html';
                }
            } catch (error) {
                ActionController._isLoggingOut = false;
                console.error("Logout operation failed:", error);
                ActionController._uiManager.handleBackendError({ message: window.t('dialog.logout_err') });
                ActionController._uiManager.stopProgress();
                ActionController._uiManager.setInteractionLock(false);
            }
        }
    },

    async handlePlayVideo(fileId) {
        if (ActionController._isOpeningVideo) return;
        ActionController._isOpeningVideo = true;
        ActionController._uiManager.startProgress();
        try {
            const result = await ActionController._apiService.playVideo(fileId);
            if (!result.success) {
                if (result.error_code === 'COMPONENT_MISSING' && typeof SystemManager !== 'undefined') {
                    SystemManager.ensureComponentAndRetry(
                        result.missing_component || 'vlc',
                        () => ActionController.handlePlayVideo(fileId)
                    );
                    return;
                }
                ActionController._uiManager.handleBackendError(result);
            }
        } catch (error) {
            console.error("Play video failed:", error);
            ActionController._uiManager.handleBackendError({ message: window.t('dialog.play_err') });
        } finally {
            ActionController._isOpeningVideo = false;
            ActionController._uiManager.stopProgress();
        }
    },

    /** Refresh a video's static cover thumbnail from the context menu or details modal. */
    async handleRefreshVideoThumbnail(item, options = {}) {
        if (!item || item.id === undefined || item.id === null) return null;
        const itemId = item.id;
        if (ActionController._refreshingThumbIds.has(itemId)) return null;
        ActionController._refreshingThumbIds.add(itemId);
        const onStart = options && typeof options.onStart === 'function' ? options.onStart : null;
        const onDone = options && typeof options.onDone === 'function' ? options.onDone : null;
        try {
            if (onStart) onStart();
            ActionController._notify('info', window.t('files.refreshing_video_thumb'));
            const res = await ActionController._apiService.refreshVideoThumbnail(itemId);
            if (res && res.success && res.thumb_url) {
                if (typeof FileListHandler !== 'undefined' && typeof FileListHandler.updateItemThumbnail === 'function') {
                    FileListHandler.updateItemThumbnail(itemId, res.thumb_url);
                }
                const heroVisual = document.getElementById('details-hero-visual');
                const heroImg = document.getElementById('details-hero-thumb-img');
                const heroMatches = heroVisual
                    ? String(heroVisual.dataset?.mapId ?? '') === String(itemId)
                    : false;
                if (heroMatches) {
                    if (heroImg) {
                        heroImg.src = res.thumb_url;
                        heroImg.classList.remove('hidden');
                    } else if (typeof UIManager !== 'undefined' && typeof UIManager.escapeHtml === 'function') {
                        heroVisual.innerHTML = `<img id="details-hero-thumb-img" src="${UIManager.escapeHtml(res.thumb_url)}" class="details-hero-thumb">`;
                    }
                }
                ActionController._notify('success', window.t('files.refresh_video_thumb_success'));
                return res;
            }
            if (ActionController._uiManager && typeof ActionController._uiManager.handleBackendError === 'function') {
                ActionController._uiManager.handleBackendError(res || { error_code: 'TASK_FAILED' });
            }
            return res || null;
        } catch (error) {
            console.error("Refresh video thumbnail failed:", error);
            if (ActionController._uiManager && typeof ActionController._uiManager.handleBackendError === 'function') {
                ActionController._uiManager.handleBackendError({ message: window.t('dialog.err_backend') });
            }
            return null;
        } finally {
            ActionController._refreshingThumbIds.delete(itemId);
            if (onDone) onDone();
        }
    },
};
