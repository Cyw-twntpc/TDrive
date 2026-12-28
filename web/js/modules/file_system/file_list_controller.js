const _createFileListCollator = (locale) => {
    const activeLocale = (typeof locale === 'string' && locale)
        || (typeof window !== 'undefined' && window.i18n && window.i18n.locale)
        || 'en-US';
    try {
        return new Intl.Collator(activeLocale, { numeric: true, sensitivity: 'base' });
    } catch (_e) {
        return new Intl.Collator(undefined, { numeric: true, sensitivity: 'base' });
    }
};
let _FILE_NAME_COLLATOR = _createFileListCollator();
if (typeof document !== 'undefined' && typeof document.addEventListener === 'function') {
    const _refreshFileListCollator = (ev) => {
        _FILE_NAME_COLLATOR = _createFileListCollator(ev?.detail?.locale);
    };
    document.addEventListener('i18nInitialized', _refreshFileListCollator);
    document.addEventListener('i18nChanged', _refreshFileListCollator);
}

const FileListHandler = {
    _thumbLoadGen: 0,

    init(onSort, onUpdateSelection) {
        FileListHandler.setupSortableHeaders(onSort);
        // Integrate floating toolbar update into the selection callback
        const wrappedOnUpdateSelection = (AppState) => {
            FileListView.updateToolbarState(AppState);
            if (onUpdateSelection) onUpdateSelection(AppState);
        };
        FileListHandler.setupSelection(document.getElementById('file-list-container'), wrappedOnUpdateSelection);
        FileListHandler.setupFloatingToolbar();
        FileListHandler.setupContextMenu();
    },

    setupFloatingToolbar() {
        if (!FileListView.floatingToolbar) return;

        // Bind Actions
        FileListView.ftDownloadBtn.addEventListener('click', () => ActionController.handleDownload());
        FileListView.ftMoveBtn.addEventListener('click', () => ActionController.handleMove());
        FileListView.ftRenameBtn.addEventListener('click', () => {
            if (AppState.selectedItems.length === 1) {
                ActionController.handleRename(AppState.selectedItems[0]);
            } else if (typeof ActionController !== 'undefined' && typeof ActionController.canBatchRename === 'function' && ActionController.canBatchRename(AppState.selectedItems, AppState)) {
                ActionController.handleBatchRename();
            }
        });
        FileListView.ftShareBtn.addEventListener('click', () => {
            if (typeof ShareController !== 'undefined' && typeof ShareController.handleCreateShare === 'function') {
                ShareController.handleCreateShare();
            }
        });
        // Details button placeholder
        FileListView.ftDetailsBtn.addEventListener('click', () => {
            ActionController.handleDetails();
        });
        FileListView.ftTrashBtn.addEventListener('click', () => ActionController.handleDelete());
    },

    /** Parse a numeric modification timestamp with fallback for localized AM/PM display strings. */
    _parseModifTimestamp(item) {
        if (!item) return 0;
        const rawTs = item.modif_date_ts;
        if (typeof rawTs === 'number' && Number.isFinite(rawTs)) return rawTs;
        if (typeof rawTs === 'string' && rawTs.trim() !== '') {
            const parsedNum = Number(rawTs);
            if (Number.isFinite(parsedNum)) return parsedNum;
        }
        const dateStr = typeof item.modif_date === 'string' ? item.modif_date.trim() : '';
        if (!dateStr || dateStr === '-') return 0;

        // Handle backend localized format: YYYY/MM/DD (AM|PM|上午|下午) HH:MM
        const locMatch = dateStr.match(/^(\d{4})[/-](\d{1,2})[/-](\d{1,2})\s+(AM|PM|上午|下午)\s+(\d{1,2}):(\d{2})(?::(\d{2}))?$/i);
        if (locMatch) {
            const year = Number(locMatch[1]);
            const month = Number(locMatch[2]) - 1;
            const day = Number(locMatch[3]);
            const period = locMatch[4].toUpperCase();
            let hour = Number(locMatch[5]);
            const minute = Number(locMatch[6]);
            const second = locMatch[7] ? Number(locMatch[7]) : 0;
            const isPm = period === 'PM' || period === '下午';
            if (isPm && hour < 12) hour += 12;
            else if (!isPm && hour === 12) hour = 0;
            const ms = new Date(year, month, day, hour, minute, second).getTime();
            return Number.isFinite(ms) ? ms : 0;
        }

        const fallbackMs = Date.parse(dateStr);
        return Number.isFinite(fallbackMs) ? fallbackMs : 0;
    },

    _sortCategory(items, isFolder, key, order) {
        if (!Array.isArray(items) || items.length <= 1) return items ? [...items] : [];
        const dir = order === 'asc' ? 1 : -1;
        // Schwartzian transform: extract displayName / column key once in O(N) before sorting
        const decorated = items.map((item) => {
            const isSharedRoot = isFolder && UIManager.isSharedRoot(item);
            const displayName = isFolder ? UIManager.getFolderDisplayName(item) : item.name;
            let sortKey = null;
            if (key === 'type') {
                sortKey = UIManager.getFileTypeDescription(displayName, isFolder);
            } else if (key === 'date') {
                sortKey = FileListHandler._parseModifTimestamp(item);
            } else if (key === 'size') {
                sortKey = item.raw_size;
            }
            return { item, isSharedRoot, displayName, sortKey };
        });

        decorated.sort((a, b) => {
            if (a.isSharedRoot !== b.isSharedRoot) return a.isSharedRoot ? -1 : 1;
            switch (key) {
                case 'name':
                    return _FILE_NAME_COLLATOR.compare(a.displayName, b.displayName) * dir;
                case 'type':
                    return (
                        _FILE_NAME_COLLATOR.compare(a.sortKey, b.sortKey) * dir ||
                        _FILE_NAME_COLLATOR.compare(a.displayName, b.displayName)
                    );
                case 'date':
                case 'size':
                    if (a.sortKey < b.sortKey) return -1 * dir;
                    if (a.sortKey > b.sortKey) return 1 * dir;
                    return _FILE_NAME_COLLATOR.compare(a.displayName, b.displayName);
                default:
                    return 0;
            }
        });
        return decorated.map((entry) => entry.item);
    },

    sortAndRender(AppState) {
        const { key, order } = AppState.currentSort;
        const sortedFolders = FileListHandler._sortCategory(AppState.currentFolderContents.folders || [], true, key, order);
        const sortedFiles = FileListHandler._sortCategory(AppState.currentFolderContents.files || [], false, key, order);
        FileListView._updateFileListDOM({ folders: sortedFolders, files: sortedFiles }, AppState);

        // Update the sort indicators in the table header.
        document.querySelectorAll('.file-list-header .sortable').forEach(th => {
            th.classList.remove('asc', 'desc');
            if (th.dataset.sort === key) th.classList.add(order);
        });
    },

    setupSortableHeaders(onSort) {
        document.querySelectorAll('.file-list-header .sortable').forEach(th => {
            th.addEventListener('click', () => {
                const sortKey = th.dataset.sort;
                if (AppState.currentSort.key === sortKey) {
                    AppState.currentSort.order = AppState.currentSort.order === 'asc' ? 'desc' : 'asc';
                } else {
                    AppState.currentSort.key = sortKey;
                    AppState.currentSort.order = 'asc';
                }
                if (typeof SettingsHandler !== 'undefined' && typeof SettingsHandler.savePreference === 'function') {
                    SettingsHandler.savePreference('sortKey', AppState.currentSort.key);
                    SettingsHandler.savePreference('sortOrder', AppState.currentSort.order);
                    if (typeof SettingsHandler._syncWorkspaceSelects === 'function') {
                        SettingsHandler._syncWorkspaceSelects();
                    }
                }
                onSort();
            });
        });
    },

    _setupDropTarget(element, targetId) {
        element.addEventListener('dragover', (e) => {
            if (!AppState.isDragging) return;

            const isValid = ActionController.isValidMove(AppState.draggedItems, targetId);

            if (!isValid) {
                e.dataTransfer.dropEffect = 'none';
                return;
            }

            e.preventDefault(); // Allow drop
            e.stopPropagation();
            e.dataTransfer.dropEffect = 'move';
            element.classList.add('drop-target');
        });

        element.addEventListener('dragleave', () => {
            element.classList.remove('drop-target');
        });

        element.addEventListener('drop', (e) => {
            e.preventDefault();
            e.stopPropagation();
            element.classList.remove('drop-target');
            if (AppState.isDragging) {
                ActionController.executeMove(AppState.draggedItems, targetId);
            }
        });
    },

    _getSelectableEntries(appState = AppState) {
        const rendered = Array.isArray(FileListView?._renderState?.list) && FileListView._renderState.list.length > 0
            ? FileListView._renderState.list
            : [
                ...(appState.currentFolderContents?.folders || []).map(item => ({ item, isFolder: true })),
                ...(appState.currentFolderContents?.files || []).map(item => ({ item, isFolder: false })),
            ];
        return rendered
            .filter(({ item, isFolder }) => item && !item.isUploading && !(isFolder && UIManager.isSharedRoot(item)))
            .map(({ item, isFolder }) => ({ ...item, type: isFolder ? 'folder' : 'file' }));
    },

    _syncSelectionDom(appState = AppState) {
        const selectedKeys = new Set(appState.selectedItems.map(i => `${i.type}:${i.id}`));
        document.querySelectorAll('.file-item').forEach(el => {
            const key = `${el.dataset.type}:${el.dataset.id}`;
            el.classList.toggle('selected', selectedKeys.has(key));
        });
        FileListView.updateToolbarState(appState);
    },

    selectAll(appState = AppState) {
        const allSelectable = FileListHandler._getSelectableEntries(appState);
        appState.selectedItems.length = 0;
        appState.selectedItems.push(...allSelectable);
        if (allSelectable.length > 0) {
            const first = allSelectable[0];
            appState.lastSelectedAnchorKey = `${first.type}:${first.id}`;
        }
        FileListHandler._syncSelectionDom(appState);
    },

    clearSelection(appState = AppState) {
        appState.selectedItems.length = 0;
        appState.lastSelectedAnchorKey = null;
        FileListHandler._syncSelectionDom(appState);
    },

    _handleItemSelectionClick(e, element, item, type, AppState) {
        if (!element || !item || e.detail !== 1 || element.classList.contains('is-uploading')) return;
        if (element.classList.contains('is-shared-root') || (type === 'folder' && UIManager.isSharedRoot(item))) return;

        const itemWithType = { ...item, type: type };
        const clickedKey = `${type}:${itemWithType.id}`;
        const findIndex = () => AppState.selectedItems.findIndex(i => i.id === itemWithType.id && i.type === itemWithType.type);
        let itemIndex = findIndex();

        if (e.shiftKey && AppState.lastSelectedAnchorKey) {
            const ordered = FileListHandler._getSelectableEntries(AppState);
            const anchorIdx = ordered.findIndex(entry => `${entry.type}:${entry.id}` === AppState.lastSelectedAnchorKey);
            const targetIdx = ordered.findIndex(entry => `${entry.type}:${entry.id}` === clickedKey);
            if (anchorIdx !== -1 && targetIdx !== -1) {
                const start = Math.min(anchorIdx, targetIdx);
                const end = Math.max(anchorIdx, targetIdx);
                const slice = ordered.slice(start, end + 1);
                if (e.ctrlKey || e.metaKey) {
                    const existingKeys = new Set(AppState.selectedItems.map(i => `${i.type}:${i.id}`));
                    slice.forEach(entry => {
                        if (!existingKeys.has(`${entry.type}:${entry.id}`)) {
                            AppState.selectedItems.push(entry);
                        }
                    });
                } else {
                    AppState.selectedItems.length = 0;
                    AppState.selectedItems.push(...slice);
                }
                FileListHandler._syncSelectionDom(AppState);
                return;
            }
        }

        if (e.ctrlKey || e.metaKey) { // Ctrl/Cmd+click to toggle selection
            if (itemIndex > -1) {
                element.classList.remove('selected');
                AppState.selectedItems.splice(itemIndex, 1);
            } else {
                element.classList.add('selected');
                AppState.selectedItems.push(itemWithType);
            }
            AppState.lastSelectedAnchorKey = clickedKey;
        } else { // Single click to select one item
            if (AppState.selectedItems.length === 1 && itemIndex === 0) {
                AppState.lastSelectedAnchorKey = clickedKey;
                return;
            }

            document.querySelectorAll('.file-item.selected').forEach(el => el.classList.remove('selected'));
            AppState.selectedItems.length = 0;
            element.classList.add('selected');
            AppState.selectedItems.push(itemWithType);
            AppState.lastSelectedAnchorKey = clickedKey;
        }
        FileListView.updateToolbarState(AppState);
    },

    _addSelectionListener(element, item, type, AppState) {
        if (element.classList.contains('is-shared-root') || (type === 'folder' && UIManager.isSharedRoot(item))) return;
        element.addEventListener('click', (e) => {
            FileListHandler._handleItemSelectionClick(e, element, item, type, AppState);
        });
    },

    setupContextMenu() {
        const container = document.getElementById('file-list-container');
        if (!container || container.dataset.contextMenuBound === '1') return;
        container.dataset.contextMenuBound = '1';

        container.addEventListener('contextmenu', (e) => {
            if (typeof ContextMenuManager === 'undefined') return;
            e.preventDefault();
            e.stopPropagation();

            if (e.target.closest('.file-list-header')) {
                ContextMenuManager.hide();
                return;
            }

            const itemEl = e.target.closest('.file-item');
            const isSharedZone = UIManager.isInsideSharedZone(AppState.currentFolderId, AppState.folderMap);

            if (itemEl) {
                if (itemEl.classList.contains('is-uploading')) return;
                const itemId = Number(itemEl.dataset.id);
                const itemType = itemEl.dataset.type;
                const sourceList = itemType === 'folder'
                    ? (AppState.currentFolderContents?.folders || [])
                    : (AppState.currentFolderContents?.files || []);
                const itemData = sourceList.find(i => Number(i.id) === itemId);
                if (!itemData) return;

                if (itemType === 'folder' && UIManager.isSharedRoot(itemData)) {
                    ContextMenuManager.show(e.clientX, e.clientY, [
                        { id: 'open', label: window.t('ux.ctx_open'), icon: 'fas fa-folder-open', onClick: () => window.navigateTo?.(itemData.id) },
                        { id: 'details', label: window.t('menu.details'), icon: 'fas fa-info-circle', onClick: () => {
                            AppState.selectedItems = [{ ...itemData, type: 'folder' }];
                            ActionController.handleDetails();
                        } },
                    ]);
                    return;
                }

                const alreadySelected = AppState.selectedItems.some(i => Number(i.id) === itemId && i.type === itemType);
                if (!alreadySelected) {
                    AppState.selectedItems.length = 0;
                    AppState.selectedItems.push({ ...itemData, type: itemType });
                    AppState.lastSelectedAnchorKey = `${itemType}:${itemId}`;
                    FileListHandler._syncSelectionDom(AppState);
                }

                ContextMenuManager.show(e.clientX, e.clientY, FileListHandler._buildItemContextMenu(itemData, itemType, isSharedZone));
                return;
            }

            ContextMenuManager.show(e.clientX, e.clientY, FileListHandler._buildCanvasContextMenu(isSharedZone));
        });
    },

    _buildItemContextMenu(itemData, itemType, isSharedZone) {
        const selected = AppState.selectedItems;
        const single = selected.length === 1;
        const hasAudio = !isSharedZone && selected.some(i => i.type === 'file' && FileListView.isAudioFile(i.name));
        const parentShared = isSharedZone || UIManager.isInsideSharedZone(itemData.parent_id ?? AppState.currentFolderId, AppState.folderMap);
        const menu = [];

        if (single) {
            const isFolder = itemType === 'folder';
            const openLabel = isFolder ? window.t('ux.ctx_open') : window.t('ux.ctx_preview');
            menu.push({
                id: 'open',
                label: openLabel,
                icon: isFolder ? 'fas fa-folder-open' : 'fas fa-eye',
                shortcut: 'Enter',
                onClick: () => {
                    const el = document.querySelector(`.file-item[data-id="${itemData.id}"][data-type="${itemType}"]`);
                    if (isFolder) window.navigateTo?.(itemData.id);
                    else el?.dispatchEvent(new MouseEvent('dblclick', { bubbles: true }));
                },
            });
        }

        if (single && itemType === 'file' && !parentShared && FileListView.isVideoFile(itemData.name)) {
            menu.push({
                id: 'refresh-video-thumb',
                label: window.t('menu.refresh_video_thumb'),
                icon: 'fas fa-camera-rotate',
                onClick: () => ActionController.handleRefreshVideoThumbnail(itemData),
            });
        }

        menu.push({ id: 'download', label: window.t('menu.download'), icon: 'fas fa-download', onClick: () => ActionController.handleDownload() });
        if (!parentShared) {
            menu.push({
                id: 'share',
                label: window.t('menu.share'),
                icon: 'fas fa-share-alt',
                onClick: () => ShareController?.handleCreateShare?.(),
            });
        }
        if (hasAudio) {
            menu.push({
                id: 'add-playlist',
                label: window.t('music.add_to_playlist'),
                icon: 'fas fa-list-ul',
                onClick: () => {
                    const audioItems = selected.filter(i => i.type === 'file' && FileListView.isAudioFile(i.name));
                    if (audioItems.length > 0) {
                        AudioPlayerHandler?.openPlaylistPicker?.(audioItems.map(i => i.id), audioItems.map(i => i.name));
                    }
                },
            });
        }

        menu.push({ type: 'divider' });
        menu.push({ id: 'move', label: window.t('menu.move'), icon: 'fas fa-arrow-right-to-bracket', onClick: () => ActionController.handleMove() });
        const canBatchRename = typeof ActionController !== 'undefined'
            && typeof ActionController.canBatchRename === 'function'
            && ActionController.canBatchRename(selected, AppState);
        if (single && !parentShared) {
            menu.push({ id: 'rename', label: window.t('menu.rename'), icon: 'fas fa-pencil-alt', shortcut: 'F2', onClick: () => ActionController.handleRename(selected[0]) });
        } else if (canBatchRename) {
            menu.push({ id: 'rename', label: window.t('menu.batch_rename'), icon: 'fas fa-pencil-alt', shortcut: 'F2', onClick: () => ActionController.handleBatchRename() });
        }
        menu.push({ id: 'details', label: window.t('menu.details'), icon: 'fas fa-info-circle', onClick: () => ActionController.handleDetails() });
        const canRepairFiles = !parentShared
            && selected.length >= 1
            && selected.every(i => i && i.type === 'file' && !i.isUploading);
        if (canRepairFiles) {
            menu.push({
                id: 'repair',
                label: window.t('menu.repair_files'),
                icon: 'fas fa-wrench',
                onClick: () => ActionController.handleRepairFiles(),
            });
        }
        menu.push({ type: 'divider' });
        menu.push({ id: 'trash', label: window.t('menu.move_to_trash'), icon: 'fas fa-trash', danger: true, shortcut: 'Del', onClick: () => ActionController.handleDelete() });
        return menu;
    },

    _buildCanvasContextMenu(isSharedZone) {
        return [
            { id: 'new-folder', label: window.t('ux.ctx_new_folder'), icon: 'fas fa-folder-plus', disabled: isSharedZone, onClick: () => ActionController.handleNewFolder() },
            { id: 'upload-file', label: window.t('ux.ctx_upload_file'), icon: 'fas fa-file-upload', disabled: isSharedZone, onClick: () => ActionController.handleFileUpload() },
            { id: 'upload-folder', label: window.t('ux.ctx_upload_folder'), icon: 'fas fa-folder-open', disabled: isSharedZone, onClick: () => ActionController.handleFolderUpload() },
            { id: 'import-share', label: window.t('ux.ctx_import_share'), icon: 'fas fa-link', onClick: () => ShareController?.openImportModal?.() },
            { type: 'divider' },
            { id: 'toggle-view', label: window.t('ux.ctx_toggle_view'), icon: 'fas fa-th-large', onClick: () => document.getElementById('view-toggle-btn')?.click() },
            { id: 'refresh', label: window.t('ux.ctx_refresh'), icon: 'fas fa-sync-alt', onClick: () => ActionController._refreshAllCallback?.() },
        ];
    },

    setupSelection(containerEl, onUpdate) {
        SelectionManager.bind({
            containerEl,
            getSelectionBox: () => FileListView.selectionBox,
            headerSelector: '.file-list-header',
            itemSelector: '.file-item',
            selectableSelector: '.file-item:not(.is-uploading):not(.is-shared-root)',
            ignoreSelector: 'button, a',
            getScopeRoot: () => document,
            buildItemLookup: () => {
                const itemLookup = new Map();
                (AppState.currentFolderContents.folders || []).forEach(f => itemLookup.set(`folder:${f.id}`, f));
                (AppState.currentFolderContents.files || []).forEach(f => itemLookup.set(`file:${f.id}`, f));
                return itemLookup;
            },
            toSelectedEntry: (itemData, itemType) => ({ ...itemData, type: itemType }),
            onUpdate,
        });
    },

    /** Apply a base64 string or local HTTP URL thumbnail to either a grid or list item element. */
    _applyThumbnailToElement(itemEl, b64OrUrl) {
        if (!itemEl || !b64OrUrl) return;
        const src = (b64OrUrl.startsWith('http://') || b64OrUrl.startsWith('https://') || b64OrUrl.startsWith('data:'))
            ? b64OrUrl
            : `data:${b64OrUrl.startsWith('UklGR') ? 'image/webp' : 'image/jpeg'};base64,${b64OrUrl}`;

        const applyToSlot = (imgEl, iconEl) => {
            if (!imgEl) return;
            imgEl.onerror = () => {
                imgEl.onerror = null;
                imgEl.classList.add('hidden');
                imgEl.removeAttribute('src');
                if (iconEl) iconEl.classList.remove('hidden');
            };
            imgEl.loading = 'lazy';
            imgEl.src = src;
            imgEl.classList.remove('hidden');
            if (iconEl) iconEl.classList.add('hidden');
        };

        applyToSlot(itemEl.querySelector('.grid-thumb-img'), itemEl.querySelector('.grid-thumb-icon'));
        applyToSlot(itemEl.querySelector('.list-thumb-img'), itemEl.querySelector('.list-thumb-icon'));
    },

    /** Update the cached thumbnail URL and any rendered DOM card for a refreshed video. */
    updateItemThumbnail(mapId, newThumbUrl) {
        if (mapId === undefined || mapId === null || !newThumbUrl) return;
        if (typeof AppState !== 'undefined' && AppState) {
            if (!AppState.currentThumbnails || typeof AppState.currentThumbnails !== 'object') {
                AppState.currentThumbnails = {};
            }
            AppState.currentThumbnails[mapId] = newThumbUrl;
        }
        const itemEl = document.querySelector(`.file-item[data-type="file"][data-id="${mapId}"]`);
        if (itemEl) {
            FileListHandler._applyThumbnailToElement(itemEl, newThumbUrl);
        }
    },

    async loadThumbnails(folderId, force = false) {
        if (!folderId) return;
        if (typeof AppState !== 'undefined' && AppState.isSearching) return;
        if (!force && typeof AppState !== 'undefined' && AppState.currentThumbnailsFolderId === folderId && AppState.currentThumbnails) {
            return;
        }
        const loadGen = ++FileListHandler._thumbLoadGen;
        try {
            let thumbMap = null;
            let mediaInfo = null;
            if (
                typeof ApiService.getMediaServerInfo === 'function' &&
                window.tdrive_bridge &&
                typeof window.tdrive_bridge.get_media_server_info === 'function'
            ) {
                mediaInfo = await ApiService.getMediaServerInfo();
            }
            if (loadGen !== FileListHandler._thumbLoadGen) return;

            if (mediaInfo && mediaInfo.port && typeof ApiService.getThumbnailUrls === 'function') {
                const urlResult = await ApiService.getThumbnailUrls(folderId);
                if (loadGen !== FileListHandler._thumbLoadGen) return;
                if (urlResult && urlResult.success && urlResult.thumb_urls) {
                    thumbMap = urlResult.thumb_urls;
                } else if (urlResult && urlResult.success && urlResult.thumbnails) {
                    thumbMap = urlResult.thumbnails;
                }
            } else {
                const result = await ApiService.getThumbnails(folderId);
                if (loadGen !== FileListHandler._thumbLoadGen) return;
                if (result && result.success && result.thumbnails) {
                    thumbMap = result.thumbnails;
                }
            }

            if (typeof AppState !== 'undefined' && AppState.currentFolderId !== folderId) return;

            if (thumbMap) {
                AppState.currentThumbnails = thumbMap; // Cache for Gallery and virtualized chunks
                AppState.currentThumbnailsFolderId = folderId;
                const entries = Object.entries(thumbMap);
                if (entries.length === 0) return;

                // Single-pass DOM index avoids repeated querySelector lookups per item
                const itemElMap = new Map();
                if (FileListView.fileListBodyEl) {
                    FileListView.fileListBodyEl.querySelectorAll('.file-item[data-type="file"]').forEach(el => {
                        itemElMap.set(String(el.dataset.id), el);
                    });
                }

                // Batch process DOM updates using requestAnimationFrame to avoid freezing UI
                const BATCH_SIZE = 20;
                let currentIndex = 0;

                const processBatch = () => {
                    if (loadGen !== FileListHandler._thumbLoadGen) return;
                    const endIndex = Math.min(currentIndex + BATCH_SIZE, entries.length);
                    for (let i = currentIndex; i < endIndex; i++) {
                        const [fileId, thumbVal] = entries[i];
                        const itemEl = itemElMap.get(String(fileId));
                        FileListHandler._applyThumbnailToElement(itemEl, thumbVal);
                    }
                    currentIndex = endIndex;
                    if (currentIndex < entries.length) {
                        requestAnimationFrame(processBatch);
                    }
                };

                requestAnimationFrame(processBatch);
            }
        } catch (e) {
            console.error("Failed to load thumbnails:", e);
        }
    },

};
