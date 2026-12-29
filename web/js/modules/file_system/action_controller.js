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

    _normalizeLocalPathKey(path) {
        return String(path || '').replace(/^\\\\\?\\/, '').replace(/\\/g, '/').replace(/\/+$/, '').toLowerCase();
    },

    async _resolveConflictPolicies(conflicts, operation) {
        const decisions = new Map();
        if (!Array.isArray(conflicts) || conflicts.length === 0) return decisions;

        const hasDialog = ActionController._uiModals && typeof ActionController._uiModals.showConflictDialog === 'function';
        if (!hasDialog) {
            return null;
        }

        let applyAllAction = null;
        for (let i = 0; i < conflicts.length; i++) {
            const conflict = conflicts[i];
            const key = conflict.key || `${conflict.type || 'file'}:${conflict.name}`;
            const label = conflict.display_name || conflict.name;
            if (applyAllAction) {
                decisions.set(key, applyAllAction);
                continue;
            }
            let messageKey = 'dialog.conflict_msg_upload';
            if (operation === 'move') messageKey = 'dialog.conflict_msg_move';
            else if (operation === 'download') messageKey = 'dialog.conflict_msg_download';
            if (conflict.type === 'folder') {
                messageKey = 'dialog.conflict_msg_folder_merge';
            }
            const res = await ActionController._uiModals.showConflictDialog({
                title: window.t('dialog.conflict_title'),
                message: window.t(messageKey).replace('{name}', label),
                itemName: label,
                itemType: conflict.type || 'file',
                remainingCount: conflicts.length - i,
            });
            if (!res || res.action === 'cancel') {
                return null;
            }
            decisions.set(key, res.action);
            if (res.applyToAll) {
                applyAllAction = res.action;
            }
        }
        return decisions;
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

        let resolvedItems = items;
        let hasPolicy = false;
        if (typeof ActionController._apiService.checkNameConflicts === 'function') {
            let checkRes;
            try {
                checkRes = await ActionController._apiService.checkNameConflicts(
                    targetFolderId,
                    items.map(it => ({ id: it.id, name: it.name, type: it.type }))
                );
            } catch (err) {
                console.error('checkNameConflicts failed:', err);
                ActionController._uiManager.handleBackendError({ message: window.t('dialog.err_backend') });
                return;
            }
            if (!checkRes || checkRes.success === false) {
                ActionController._uiManager.handleBackendError(checkRes || { message: window.t('dialog.err_backend') });
                return;
            }
            const rawConflicts = Array.isArray(checkRes.conflicts) ? checkRes.conflicts : [];
            // Folders always merge seamlessly without prompting; only file conflicts trigger dialogs.
            const fileConflicts = rawConflicts.filter(c => (c.type || 'file') !== 'folder');
            const skippedSameHash = Array.isArray(checkRes.skipped_same_hash) ? checkRes.skipped_same_hash : [];

            let decisions = new Map();
            if (fileConflicts.length > 0) {
                const resolved = await ActionController._resolveConflictPolicies(fileConflicts, 'move');
                if (resolved === null) return;
                decisions = resolved;
            }

            const filePolicyById = {};
            for (const entry of skippedSameHash) {
                if (entry.id !== undefined && entry.id !== null) {
                    filePolicyById[String(entry.id)] = 'skip';
                }
            }
            for (const conflict of fileConflicts) {
                const key = conflict.key || `${conflict.type || 'file'}:${conflict.name}`;
                const action = decisions.get(key);
                if (action && conflict.id !== undefined && conflict.id !== null) {
                    filePolicyById[String(conflict.id)] = action;
                }
            }

            const hasFolderItem = items.some(it => it.type === 'folder');
            if (fileConflicts.length > 0 || skippedSameHash.length > 0 || hasFolderItem) {
                resolvedItems = [];
                for (const item of items) {
                    if (item.type === 'folder') {
                        hasPolicy = true;
                        // Always attach file_conflict_policies (even empty) so backend fails closed
                        // on any unexpected collision that appears after pre-check.
                        const folderEntry = {
                            ...item,
                            conflict_policy: 'overwrite',
                            file_conflict_policies: { ...filePolicyById },
                        };
                        resolvedItems.push(folderEntry);
                        continue;
                    }
                    const action = (item.id !== undefined && item.id !== null && filePolicyById[String(item.id)])
                        || decisions.get(`file:${item.name}`);
                    if (action === 'skip') continue;
                    if (action === 'overwrite' || action === 'rename') {
                        hasPolicy = true;
                        resolvedItems.push({ ...item, conflict_policy: action });
                    } else {
                        resolvedItems.push(item);
                    }
                }
                if (resolvedItems.length === 0) {
                    ActionController._notify('info', window.t('ux.toast_conflict_all_skipped'));
                    return;
                }
            }
        }

        ActionController._uiManager.startProgress();
        ActionController._uiManager.setInteractionLock(true);

        try {
            const result = hasPolicy
                ? await ActionController._apiService.moveItems(resolvedItems, targetFolderId, 'fail')
                : await ActionController._apiService.moveItems(resolvedItems, targetFolderId);
            if (result.success) {
                await ActionController._refreshAllCallback();
                const movedTotal =
                    typeof result.moved === 'number' || typeof result.merged === 'number' || typeof result.overwritten === 'number'
                        ? (Number(result.moved || 0) + Number(result.merged || 0) + Number(result.overwritten || 0))
                        : resolvedItems.length;
                ActionController._notify('success', window.t('ux.toast_moved').replace('{count}', String(movedTotal)));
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

    /** Manually inspect and repair selected active files (files only; folders rejected). */
    async handleRepairFiles(explicitItems = null) {
        const source = Array.isArray(explicitItems) ? explicitItems : (ActionController._appState?.selectedItems || []);
        const allFiles = source.length >= 1 && source.every(i => i && i.type === 'file' && !i.isUploading);
        if (!allFiles) {
            if (ActionController._uiModals && typeof ActionController._uiModals.showAlert === 'function') {
                return await ActionController._uiModals.showAlert(
                    window.t('dialog.err_invalid_op'),
                    window.t('repair.files_only_notice'),
                    'btn-primary'
                );
            }
            return null;
        }
        if (typeof FileRepairView === 'undefined' || typeof FileRepairView.openAndRun !== 'function') {
            return null;
        }
        const payload = source.map(i => ({ id: i.id, type: 'file', name: i.name }));
        return await FileRepairView.openAndRun(payload, {
            apiService: ActionController._apiService,
            onItemUpdated: (itemRep) => {
                if (!itemRep || itemRep.map_id === undefined) return;
                if (itemRep.thumb_url && typeof FileListHandler !== 'undefined' && typeof FileListHandler.updateItemThumbnail === 'function') {
                    FileListHandler.updateItemThumbnail(itemRep.map_id, itemRep.thumb_url);
                }
                if (itemRep.preview_msg_id && Array.isArray(ActionController._appState?.currentFolderContents?.files)) {
                    const match = ActionController._appState.currentFolderContents.files.find(
                        f => Number(f.id) === Number(itemRep.map_id)
                    );
                    if (match) match.preview_msg_id = itemRep.preview_msg_id;
                }
            },
        });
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

    canBatchRename(selectedItems, appState = ActionController._appState) {
        if (!Array.isArray(selectedItems) || selectedItems.length < 2) return false;
        const folderMap = appState && appState.folderMap;
        const fallbackFolderId = appState ? appState.currentFolderId : null;
        return selectedItems.every((item) => {
            if (!item || item.type !== 'file' || item.isUploading) return false;
            const parentId = item.parent_id ?? fallbackFolderId;
            if (typeof UIManager !== 'undefined' && typeof UIManager.isInsideSharedZone === 'function') {
                if (UIManager.isInsideSharedZone(parentId, folderMap)) return false;
            }
            return true;
        });
    },

    async handleBatchRename() {
        const appState = ActionController._appState;
        const selected = Array.isArray(appState?.selectedItems) ? [...appState.selectedItems] : [];
        if (!ActionController.canBatchRename(selected, appState)) {
            return await ActionController._uiModals.showAlert(
                window.t('dialog.err_invalid_op'),
                window.t('batch_rename.files_only_notice'),
                'btn-primary'
            );
        }
        if (typeof BatchRenameView === 'undefined' || typeof BatchRenameView.showBatchRenameModal !== 'function') {
            return;
        }

        const existingSiblingsByFolder = new Map();
        const currentFolderId = Number(appState.currentFolderId || 0);
        const currentFiles = Array.isArray(appState.currentFolderContents?.files)
            ? appState.currentFolderContents.files
            : [];
        if (!appState.isSearching && currentFolderId) {
            existingSiblingsByFolder.set(
                currentFolderId,
                new Set(currentFiles.map((f) => String(f.name || '')).filter(Boolean))
            );
        }

        BatchRenameView.showBatchRenameModal(
            selected,
            existingSiblingsByFolder,
            appState,
            ActionController._uiModals,
            async (changedEntries) => {
                const payload = changedEntries.map((entry) => ({
                    id: entry.id,
                    new_name: entry.new_name,
                    type: 'file',
                }));
                const undoPayload = changedEntries.map((entry) => ({
                    id: entry.id,
                    new_name: entry.old_name,
                    type: 'file',
                }));

                ActionController._uiManager.startProgress();
                ActionController._uiManager.setInteractionLock(true);
                try {
                    const result = await ActionController._apiService.batchRenameFiles(payload);
                    if (result && result.success) {
                        await ActionController._refreshAllCallback();
                        const count = Number(result.count ?? payload.length);
                        const tpl = window.t('ux.toast_batch_renamed');
                        const message = (tpl && tpl !== 'ux.toast_batch_renamed')
                            ? tpl.replace('{count}', String(count))
                            : `Renamed ${count} file(s).`;
                        ActionController._notify('success', message, {
                            duration: 6000,
                            actionLabel: window.t('ux.btn_undo'),
                            onAction: async () => {
                                try {
                                    const undoRes = await ActionController._apiService.batchRenameFiles(undoPayload);
                                    if (undoRes && undoRes.success) {
                                        await ActionController._refreshAllCallback();
                                        const undoneTpl = window.t('ux.toast_batch_rename_undone');
                                        ActionController._notify(
                                            'info',
                                            (undoneTpl && undoneTpl !== 'ux.toast_batch_rename_undone')
                                                ? undoneTpl
                                                : 'Batch rename undone.'
                                        );
                                    } else {
                                        ActionController._uiManager.handleBackendError(undoRes);
                                    }
                                } catch (undoErr) {
                                    console.error('Batch rename undo failed:', undoErr);
                                    ActionController._uiManager.handleBackendError({ message: window.t('dialog.err_backend') });
                                }
                            },
                        });
                        return true;
                    }
                    ActionController._uiManager.handleBackendError(result);
                    return false;
                } catch (error) {
                    console.error('Batch rename operation failed:', error);
                    ActionController._uiManager.handleBackendError({ message: window.t('dialog.err_backend') });
                    return false;
                } finally {
                    ActionController._uiManager.stopProgress();
                    ActionController._uiManager.setInteractionLock(false);
                }
            }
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
        const useDefault = settings.useDefaultDownloadPath === true;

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

        let resolvedDownloads = itemsToDownload;
        if (resolvedDownloads.length > 0 && typeof ActionController._apiService.checkLocalDownloadConflicts === 'function') {
            let checkRes;
            try {
                checkRes = await ActionController._apiService.checkLocalDownloadConflicts(resolvedDownloads, destinationDir);
            } catch (err) {
                console.error('checkLocalDownloadConflicts failed:', err);
                ActionController._uiManager.handleBackendError({ message: window.t('dialog.err_backend') });
                return;
            }
            if (!checkRes || checkRes.success === false) {
                ActionController._uiManager.handleBackendError(checkRes || { message: window.t('dialog.err_backend') });
                return;
            }
            const rawConflicts = Array.isArray(checkRes.conflicts) ? checkRes.conflicts : [];
            const fileConflicts = rawConflicts.filter(c => (c.type || 'file') !== 'folder');
            const skippedSameHash = Array.isArray(checkRes.skipped_same_hash) ? checkRes.skipped_same_hash : [];

            let decisions = new Map();
            if (fileConflicts.length > 0) {
                const resolved = await ActionController._resolveConflictPolicies(fileConflicts, 'download');
                if (resolved === null) return;
                decisions = resolved;
            }

            const topFilePolicyById = {};
            const folderFilePolicies = {};
            const recordPolicy = (entry, action) => {
                if (!action) return;
                if (entry.folder_db_id !== undefined && entry.folder_db_id !== null) {
                    const fid = String(entry.folder_db_id);
                    if (!folderFilePolicies[fid]) folderFilePolicies[fid] = {};
                    if (entry.db_id !== undefined && entry.db_id !== null) {
                        folderFilePolicies[fid][String(entry.db_id)] = action;
                    }
                } else if (entry.db_id !== undefined && entry.db_id !== null) {
                    topFilePolicyById[String(entry.db_id)] = action;
                }
            };
            for (const entry of skippedSameHash) {
                recordPolicy(entry, 'skip');
            }
            for (const conflict of fileConflicts) {
                const key = conflict.key || `${conflict.type || 'file'}:${conflict.name}`;
                recordPolicy(conflict, decisions.get(key));
            }

            resolvedDownloads = [];
            for (const item of itemsToDownload) {
                if (item.type === 'folder') {
                    // Always merge folders seamlessly and pass an explicit policy map (even empty)
                    // so backend avoids silently overwriting unexpected post-check collisions.
                    const folderEntry = {
                        ...item,
                        conflict_policy: 'overwrite',
                        file_conflict_policies: folderFilePolicies[String(item.db_id)] || {},
                    };
                    resolvedDownloads.push(folderEntry);
                    continue;
                }
                const action = (item.db_id !== undefined && item.db_id !== null && topFilePolicyById[String(item.db_id)])
                    || decisions.get(`file:${item.name}`);
                if (action === 'skip') continue;
                if (action === 'overwrite' || action === 'rename') {
                    resolvedDownloads.push({ ...item, conflict_policy: action });
                } else {
                    resolvedDownloads.push(item);
                }
            }
            if (resolvedDownloads.length === 0) {
                ActionController._notify('info', window.t('ux.toast_conflict_all_skipped'));
                return;
            }
        }

        if (resolvedDownloads.length > 0) {
            resolvedDownloads.forEach(item => TransferModel.addDownload(item));
            ActionController._apiService.downloadItems(resolvedDownloads, destinationDir);
            ActionController._notify('info', window.t('ux.toast_download_queued').replace('{count}', String(resolvedDownloads.length)));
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

        const folderCandidates = folders.map(folderPath => ({
            folderPath,
            folderName: folderPath.split(/[\\/]/).filter(Boolean).pop() || folderPath,
        }));

        let allFilePolicies = {};
        if (folderCandidates.length > 0 && typeof ActionController._apiService.checkUploadConflicts === 'function') {
            let checkRes;
            try {
                checkRes = await ActionController._apiService.checkUploadConflicts(targetFolderId, folders);
            } catch (err) {
                console.error('checkUploadConflicts failed for dropped folders:', err);
                ActionController._uiManager.handleBackendError({ message: window.t('dialog.err_backend') });
                return;
            }
            if (!checkRes || checkRes.success === false) {
                ActionController._uiManager.handleBackendError(checkRes || { message: window.t('dialog.err_backend') });
                return;
            }
            const fileConflicts = (Array.isArray(checkRes.conflicts) ? checkRes.conflicts : []).filter(c => (c.type || 'file') !== 'folder');
            const skippedSameHash = Array.isArray(checkRes.skipped_same_hash) ? checkRes.skipped_same_hash : [];
            for (const entry of skippedSameHash) {
                const p = entry.local_path || entry.key;
                if (p) allFilePolicies[p] = 'skip';
            }
            if (fileConflicts.length > 0) {
                const decisions = await ActionController._resolveConflictPolicies(fileConflicts, 'upload');
                if (decisions === null) return;
                for (const conflict of fileConflicts) {
                    const key = conflict.key || `${conflict.type || 'file'}:${conflict.name}`;
                    const action = decisions.get(key);
                    const p = conflict.local_path || conflict.key;
                    if (action && p) allFilePolicies[p] = action;
                }
            }
        }

        let queuedFolders = 0;
        for (const { folderPath, folderName } of folderCandidates) {
            const folderNorm = ActionController._normalizeLocalPathKey(folderPath);
            const folderPolicies = {};
            for (const [rawKey, policy] of Object.entries(allFilePolicies)) {
                const entryNorm = ActionController._normalizeLocalPathKey(rawKey);
                if (entryNorm === folderNorm || entryNorm.startsWith(`${folderNorm}/`)) {
                    folderPolicies[rawKey] = policy;
                }
            }
            const hasFolderPolicies = Object.keys(folderPolicies).length > 0;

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
            const res = hasFolderPolicies
                ? await ActionController._apiService.uploadFolder(targetFolderId, folderPath, taskId, null, folderPolicies)
                : await ActionController._apiService.uploadFolder(targetFolderId, folderPath, taskId);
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
            const existingFiles = (ActionController._appState.currentFolderContents?.files) || [];
            const candidates = [];
            localPaths.forEach(path => {
                const fileName = String(path || '').replace(/[\\/]+$/, '').split(/[\\/]/).pop();
                if (!fileName) return;
                candidates.push({ path, fileName });
            });

            let conflicts = [];
            const skippedPathKeys = new Set();
            if (typeof ActionController._apiService.checkUploadConflicts === 'function') {
                let checkRes;
                try {
                    checkRes = await ActionController._apiService.checkUploadConflicts(parentId, localPaths);
                } catch (err) {
                    console.error('checkUploadConflicts failed for files:', err);
                    ActionController._uiManager.handleBackendError({ message: window.t('dialog.err_backend') });
                    return;
                }
                if (!checkRes || checkRes.success === false) {
                    ActionController._uiManager.handleBackendError(checkRes || { message: window.t('dialog.err_backend') });
                    return;
                }
                conflicts = (Array.isArray(checkRes.conflicts) ? checkRes.conflicts : []).filter(c => (c.type || 'file') !== 'folder');
                const skippedSameHash = Array.isArray(checkRes.skipped_same_hash) ? checkRes.skipped_same_hash : [];
                for (const entry of skippedSameHash) {
                    const k = entry.local_path || entry.key;
                    if (k) skippedPathKeys.add(ActionController._normalizeLocalPathKey(k));
                }
            } else {
                conflicts = candidates
                    .filter(c => existingFiles.some(f => f.name === c.fileName))
                    .map(c => ({ name: c.fileName, type: 'file' }));
            }

            let decisions = new Map();
            if (conflicts.length > 0) {
                const resolved = await ActionController._resolveConflictPolicies(conflicts, 'upload');
                if (resolved === null) return;
                decisions = resolved;
            }

            const decisionByPath = new Map();
            for (const conflict of conflicts) {
                const key = conflict.key || `${conflict.type || 'file'}:${conflict.name}`;
                const action = decisions.get(key);
                const p = conflict.local_path || conflict.key;
                if (action && p) {
                    decisionByPath.set(ActionController._normalizeLocalPathKey(p), action);
                }
            }

            const filesToUpload = [];
            const skippedNames = [];
            candidates.forEach(({ path, fileName }) => {
                const normKey = ActionController._normalizeLocalPathKey(path);
                if (skippedPathKeys.has(normKey)) {
                    skippedNames.push(fileName);
                    return;
                }
                const policy = decisionByPath.get(normKey) || decisions.get(`file:${fileName}`) || null;
                if (policy === 'skip') {
                    skippedNames.push(fileName);
                    return;
                }
                const fileToUploadData = {
                    localPath: path,
                    name: fileName,
                    task_id: crypto.randomUUID(),
                    parentFolderId: parentId,
                    isFolder: false,
                    conflict_policy: (policy === 'overwrite' || policy === 'rename') ? policy : null,
                };
                TransferModel.addUpload(fileToUploadData);
                filesToUpload.push(fileToUploadData);
            });

            if (filesToUpload.length === 0 && skippedNames.length > 0) {
                ActionController._notify('info', window.t('ux.toast_conflict_all_skipped'));
                return;
            }

            if (filesToUpload.length > 0) {
                ActionController._apiService.uploadFiles(
                    parentId,
                    filesToUpload.map(f => {
                        const entry = { local_path: f.localPath, task_id: f.task_id };
                        if (f.conflict_policy) entry.conflict_policy = f.conflict_policy;
                        return entry;
                    })
                );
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

            // Folders always merge seamlessly; only nested differing-hash files prompt.
            const filePolicies = {};
            if (typeof ActionController._apiService.checkUploadConflicts === 'function') {
                let checkRes;
                try {
                    checkRes = await ActionController._apiService.checkUploadConflicts(parentId, [folderPath]);
                } catch (err) {
                    console.error('checkUploadConflicts failed for folder:', err);
                    ActionController._uiManager.handleBackendError({ message: window.t('dialog.err_backend') });
                    return;
                }
                if (!checkRes || checkRes.success === false) {
                    ActionController._uiManager.handleBackendError(checkRes || { message: window.t('dialog.err_backend') });
                    return;
                }
                const fileConflicts = (Array.isArray(checkRes.conflicts) ? checkRes.conflicts : []).filter(c => (c.type || 'file') !== 'folder');
                const skippedSameHash = Array.isArray(checkRes.skipped_same_hash) ? checkRes.skipped_same_hash : [];
                for (const entry of skippedSameHash) {
                    const p = entry.local_path || entry.key;
                    if (p) filePolicies[p] = 'skip';
                }
                if (fileConflicts.length > 0) {
                    const decisions = await ActionController._resolveConflictPolicies(fileConflicts, 'upload');
                    if (decisions === null) return;
                    for (const conflict of fileConflicts) {
                        const key = conflict.key || `${conflict.type || 'file'}:${conflict.name}`;
                        const action = decisions.get(key);
                        const p = conflict.local_path || conflict.key;
                        if (action && p) filePolicies[p] = action;
                    }
                }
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

            if (Object.keys(filePolicies).length > 0) {
                ActionController._apiService.uploadFolder(parentId, folderPath, taskId, null, filePolicies);
            } else {
                ActionController._apiService.uploadFolder(parentId, folderPath, taskId);
            }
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
