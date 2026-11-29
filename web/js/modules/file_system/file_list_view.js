const FileListView = {
    fileListBodyEl: document.getElementById('file-list-body'),
    breadcrumbEl: document.getElementById('breadcrumb'),
    selectionBox: document.getElementById('selection-box'),
    floatingToolbar: document.getElementById('file-floating-toolbar'),
    ftDownloadBtn: document.getElementById('ft-download-btn'),
    ftMoveBtn: document.getElementById('ft-move-btn'),
    ftRenameBtn: document.getElementById('ft-rename-btn'),
    ftShareBtn: document.getElementById('ft-share-btn'),
    ftDetailsBtn: document.getElementById('ft-details-btn'),
    ftTrashBtn: document.getElementById('ft-trash-btn'),
    ftAddPlaylistBtn: document.getElementById('ft-add-playlist-btn'),
    _renderState: {
        list: [],
        index: 0,
        chunkSize: 50,
        observer: null,
        appState: null,
        isGrid: false,
    },

    PREVIEW_EXTENSIONS: {
        image: ['jpg', 'jpeg', 'png', 'gif', 'webp'],
        video: ['mp4', 'mkv', 'avi', 'mov', 'wmv', 'flv', 'webm', 'm4v', 'ts', 'mts', 'm2ts'],
        audio: ['mp3', 'wav', 'flac', 'ogg', 'opus', 'm4a', 'wma', 'aac'],
        document: ['pdf', 'doc', 'docx', 'xls', 'xlsx', 'ppt', 'pptx', 'odt', 'ods', 'odp'],
        text: ['py', 'js', 'ts', 'html', 'css', 'json', 'xml', 'yaml', 'yml', 'ini',
               'md', 'sh', 'bat', 'ps1', 'sql', 'c', 'cpp', 'h', 'java', 'go', 'rs',
               'rb', 'php', 'r', 'swift', 'kt', 'scala', 'lua', 'pl', 'perl', 'tex',
               'txt', 'log', 'cfg', 'conf', 'env', 'gitignore', 'dockerfile']
    },

    isAudioFile(fileName) {
        if (!fileName || !fileName.includes('.')) return false;
        const ext = fileName.split('.').pop().toLowerCase();
        return FileListView.PREVIEW_EXTENSIONS.audio.includes(ext);
    },

    /** Bind shared drag-source and drop-target behavior for list and grid file items. */
    _bindItemDragEvents(itemEl, item, isFolder, AppState) {
        const isLockedRoot = isFolder && UIManager.isSharedRoot(item);
        itemEl.addEventListener('mousedown', () => {
            if (isLockedRoot || itemEl.classList.contains('is-uploading')) return;
            itemEl.draggable = itemEl.classList.contains('selected');
        });
        itemEl.addEventListener('mouseup', () => {
            itemEl.draggable = false;
        });

        itemEl.addEventListener('dragstart', (e) => {
            if (isLockedRoot || itemEl.classList.contains('is-uploading') || !itemEl.draggable) {
                e.preventDefault();
                return;
            }
            const isSelected = itemEl.classList.contains('selected');
            if (!isSelected) {
                document.querySelectorAll('.file-item.selected').forEach(el => el.classList.remove('selected'));
                AppState.selectedItems.length = 0;
                itemEl.classList.add('selected');
                AppState.selectedItems.push({ ...item, type: isFolder ? 'folder' : 'file' });
            }
            if (AppState.selectedItems.some(i => i.type === 'folder' && UIManager.isSharedRoot(i))) {
                e.preventDefault();
                return;
            }
            AppState.isDragging = true;
            AppState.draggedItems = [...AppState.selectedItems];
            const ghost = FileListView._createDragGhost(AppState.draggedItems);
            document.body.appendChild(ghost);
            e.dataTransfer.setDragImage(ghost, 0, 0);
            setTimeout(() => document.body.removeChild(ghost), 0);
            e.dataTransfer.effectAllowed = 'move';
            e.dataTransfer.setData('text/plain', JSON.stringify(AppState.draggedItems.map(i => i.id)));
            requestAnimationFrame(() => {
                document.querySelectorAll('.file-item.selected').forEach(el => el.classList.add('dragging'));
            });
        });

        itemEl.addEventListener('dragend', () => {
            itemEl.draggable = false;
            AppState.isDragging = false;
            AppState.draggedItems = [];
            document.querySelectorAll('.file-item.dragging').forEach(el => el.classList.remove('dragging'));
        });

        if (isFolder) {
            FileListHandler._setupDropTarget(itemEl, item.id);
        }
    },

    /** Bind shared click/double-click navigation or preview dispatch for list and grid items. */
    _bindItemDoubleClick(itemEl, item, isFolder) {
        if (isFolder) {
            const eventName = UIManager.isSharedRoot(item) ? 'click' : 'dblclick';
            itemEl.addEventListener(eventName, () => {
                itemEl.dispatchEvent(new CustomEvent('folder-dblclick', { detail: { id: item.id }, bubbles: true }));
            });
            return;
        }

        const ext = item.name.split('.').pop().toLowerCase();
        const eventSpec = [
            [FileListView.PREVIEW_EXTENSIONS.image, 'open-gallery', { id: item.id }],
            [FileListView.PREVIEW_EXTENSIONS.video, 'play-video', { id: item.id }],
            [FileListView.PREVIEW_EXTENSIONS.audio, 'play-audio', { id: item.id, name: item.name }],
            [FileListView.PREVIEW_EXTENSIONS.document, 'preview-document', { id: item.id }],
            [FileListView.PREVIEW_EXTENSIONS.text, 'preview-text', { id: item.id, name: item.name }],
        ].find(([exts]) => exts.includes(ext));

        itemEl.addEventListener('dblclick', () => {
            if (item.isUploading || itemEl.classList.contains('is-uploading')) return;
            if (eventSpec) {
                itemEl.dispatchEvent(new CustomEvent(eventSpec[1], { detail: eventSpec[2], bubbles: true }));
            } else {
                itemEl.dispatchEvent(new CustomEvent('open-item-details', { detail: { ...item, type: 'file' }, bubbles: true }));
            }
        });
    },

    updateStatusBar(AppState) {
        const summaryEl = document.getElementById('file-status-summary');
        const selectionEl = document.getElementById('file-status-selection');
        if (!summaryEl && !selectionEl) return;

        const folders = AppState?.currentFolderContents?.folders || [];
        const files = AppState?.currentFolderContents?.files || [];
        const totalBytes = files.reduce((acc, f) => acc + Number(f.raw_size || 0), 0);

        if (summaryEl) {
            if (folders.length === 0 && files.length === 0) {
                summaryEl.textContent = window.t('ux.status_empty');
            } else {
                summaryEl.textContent = window.t('ux.status_summary')
                    .replace('{folders}', String(folders.length))
                    .replace('{files}', String(files.length))
                    .replace('{size}', UIManager.formatBytes(totalBytes));
            }
        }

        if (selectionEl) {
            const selected = AppState?.selectedItems || [];
            if (selected.length === 0) {
                selectionEl.textContent = '';
            } else {
                const selBytes = selected.reduce((acc, item) => acc + (item.type === 'file' ? Number(item.raw_size || 0) : 0), 0);
                selectionEl.textContent = window.t('ux.status_selected')
                    .replace('{count}', String(selected.length))
                    .replace('{size}', UIManager.formatBytes(selBytes));
            }
        }
    },

    renderLoadingSkeleton(isGrid = false) {
        if (!FileListView.fileListBodyEl) return;
        FileListView.fileListBodyEl.innerHTML = '';
        FileListView.fileListBodyEl.classList.remove('is-loading');
        FileListView.fileListBodyEl.classList.toggle('grid-view', Boolean(isGrid));
        const frag = document.createDocumentFragment();
        const count = isGrid ? 8 : 6;
        for (let i = 0; i < count; i++) {
            const sk = document.createElement('div');
            sk.className = 'file-list-skeleton-row';
            if (isGrid) sk.style.height = '132px';
            frag.appendChild(sk);
        }
        FileListView.fileListBodyEl.appendChild(frag);
    },

    _renderEmptyState(AppState) {
        const container = document.createElement('div');
        container.className = 'file-list-empty-state';

        const iconWrap = document.createElement('div');
        iconWrap.className = 'file-list-empty-icon';
        const titleEl = document.createElement('h3');
        const subEl = document.createElement('p');
        const actionsEl = document.createElement('div');
        actionsEl.className = 'file-list-empty-actions';

        if (AppState?.isSearching) {
            iconWrap.innerHTML = '<i class="fas fa-search"></i>';
            titleEl.textContent = window.t('ux.empty_search_title').replace('{query}', AppState.searchTerm || '');
            subEl.textContent = window.t('ux.empty_search_sub');

            if (AppState.searchScope !== 'all') {
                const scopeBtn = document.createElement('button');
                scopeBtn.type = 'button';
                scopeBtn.className = 'btn';
                scopeBtn.innerHTML = `<i class="fas fa-globe"></i> <span>${UIManager.escapeHtml(window.t('ux.search_all_drive'))}</span>`;
                scopeBtn.addEventListener('click', () => {
                    AppState.searchScope = 'all';
                    const scopeToggle = document.getElementById('search-scope-toggle');
                    if (scopeToggle) scopeToggle.textContent = window.t('main.search_scope_all');
                    ActionController.handleSearch(AppState.searchTerm);
                });
                actionsEl.appendChild(scopeBtn);
            }

            const clearBtn = document.createElement('button');
            clearBtn.type = 'button';
            clearBtn.className = 'btn btn-secondary';
            clearBtn.innerHTML = `<i class="fas fa-times"></i> <span>${UIManager.escapeHtml(window.t('ux.exit_search'))}</span>`;
            clearBtn.addEventListener('click', () => {
                ActionController.exitSearchMode();
                ActionController._navigateToCallback?.(AppState.currentFolderId);
            });
            actionsEl.appendChild(clearBtn);
        } else if (UIManager.isInsideSharedZone(AppState?.currentFolderId, AppState?.folderMap)) {
            iconWrap.innerHTML = '<i class="fas fa-share-alt"></i>';
            titleEl.textContent = window.t('ux.empty_shared_title');
            subEl.textContent = window.t('ux.empty_shared_sub');
        } else {
            iconWrap.innerHTML = '<i class="fas fa-cloud-upload-alt"></i>';
            titleEl.textContent = window.t('ux.empty_folder_title');
            subEl.textContent = window.t('ux.empty_folder_sub');

            const uploadBtn = document.createElement('button');
            uploadBtn.type = 'button';
            uploadBtn.className = 'btn';
            uploadBtn.innerHTML = `<i class="fas fa-file-upload"></i> <span>${UIManager.escapeHtml(window.t('main.new_upload_file'))}</span>`;
            uploadBtn.addEventListener('click', () => ActionController.handleFileUpload());

            const folderBtn = document.createElement('button');
            folderBtn.type = 'button';
            folderBtn.className = 'btn btn-secondary';
            folderBtn.innerHTML = `<i class="fas fa-folder-plus"></i> <span>${UIManager.escapeHtml(window.t('main.new_create_folder'))}</span>`;
            folderBtn.addEventListener('click', () => ActionController.handleNewFolder());

            actionsEl.appendChild(uploadBtn);
            actionsEl.appendChild(folderBtn);
        }

        container.appendChild(iconWrap);
        container.appendChild(titleEl);
        container.appendChild(subEl);
        if (actionsEl.childElementCount > 0) container.appendChild(actionsEl);
        FileListView.fileListBodyEl.appendChild(container);
    },

    updateToolbarState(AppState) {
        if (!FileListView.floatingToolbar) return;

        const count = AppState.selectedItems.length;
        const countEl = document.getElementById('ft-selected-count');
        if (count > 0) {
            FileListView.floatingToolbar.classList.add('visible');
            if (countEl) {
                const tpl = window.t('file_list.selected_count');
                countEl.textContent = (tpl && tpl !== 'file_list.selected_count')
                    ? tpl.replace('{count}', String(count))
                    : `${count}`;
            }

            const hasSharedRoot = AppState.selectedItems.some(
                item => item.type === 'folder' && UIManager.isSharedRoot(item)
            );
            const hasSharedZoneItem = AppState.selectedItems.some(item => {
                if (item.type === 'folder' && UIManager.isSharedRoot(item)) return true;
                const parentId = item.parent_id ?? AppState.currentFolderId;
                return UIManager.isInsideSharedZone(parentId, AppState.folderMap);
            });

            if (FileListView.ftDownloadBtn) FileListView.ftDownloadBtn.disabled = hasSharedRoot;
            if (FileListView.ftMoveBtn) FileListView.ftMoveBtn.disabled = hasSharedRoot;
            if (FileListView.ftRenameBtn) FileListView.ftRenameBtn.disabled = (count !== 1) || hasSharedZoneItem;
            if (FileListView.ftShareBtn) FileListView.ftShareBtn.disabled = hasSharedZoneItem;
            if (FileListView.ftTrashBtn) FileListView.ftTrashBtn.disabled = hasSharedRoot;
            if (FileListView.ftDetailsBtn) FileListView.ftDetailsBtn.disabled = false;

            const addPlBtn = FileListView.ftAddPlaylistBtn || document.getElementById('ft-add-playlist-btn');
            if (addPlBtn) {
                const hasAudio = !hasSharedZoneItem && AppState.selectedItems.some(
                    item => item.type === 'file' && FileListView.isAudioFile(item.name)
                );
                addPlBtn.classList.toggle('hidden', !hasAudio);
            }
        } else {
            FileListView.floatingToolbar.classList.remove('visible');
            const addPlBtn = FileListView.ftAddPlaylistBtn || document.getElementById('ft-add-playlist-btn');
            if (addPlBtn) {
                addPlBtn.classList.add('hidden');
            }
        }
        FileListView.updateStatusBar(AppState);
    },

    updateBreadcrumb(AppState, navigateTo) {
        FileListView.breadcrumbEl.innerHTML = '';
        if (AppState.isSearching) {
            const i18nPrefix = window.t('main.search_results_for');
            const prefix = (i18nPrefix && i18nPrefix !== 'main.search_results_for') ? i18nPrefix : 'Search results for ';
            FileListView.breadcrumbEl.appendChild(document.createTextNode(prefix));
            const termSpan = document.createElement('span');
            termSpan.className = 'breadcrumb-search-term';
            termSpan.textContent = AppState.searchTerm;
            FileListView.breadcrumbEl.appendChild(termSpan);

            const exitBtn = document.createElement('button');
            exitBtn.id = 'breadcrumb-exit-search-btn';
            exitBtn.type = 'button';
            exitBtn.className = 'breadcrumb-exit-search-btn';
            exitBtn.innerHTML = `<i class="fas fa-arrow-left"></i> <span>${UIManager.escapeHtml(window.t('ux.exit_search'))}</span>`;
            exitBtn.addEventListener('click', () => {
                if (typeof ActionController !== 'undefined') ActionController.exitSearchMode();
                if (typeof navigateTo === 'function') navigateTo(AppState.currentFolderId);
            });
            FileListView.breadcrumbEl.appendChild(exitBtn);
            return;
        }

        const path = [];
        let currentId = AppState.currentFolderId;
        
        // Traverse up the folder tree to build the path.
        while (currentId) {
            const folder = AppState.folderMap.get(currentId);
            if (folder) {
                path.unshift(folder);
                currentId = folder.parent_id;
            } else {
                break; // Stop if a parent is not found (shouldn't happen in a valid tree).
            }
        }

        path.forEach((folder, index) => {
            const isLast = index === path.length - 1;
            const displayName = UIManager.getFolderDisplayName(folder);
            if (isLast) {
                // The current folder is just text, not a link.
                FileListView.breadcrumbEl.appendChild(Object.assign(document.createElement('span'), {
                    className: 'breadcrumb-current', textContent: displayName
                }));
            } else {
                const link = Object.assign(document.createElement('a'), { href: '#', textContent: displayName });
                link.addEventListener('click', (e) => { e.preventDefault(); navigateTo(folder.id); });
                
                // [Added] Make breadcrumb items drop targets
                FileListHandler._setupDropTarget(link, folder.id);

                FileListView.breadcrumbEl.appendChild(link);
                FileListView.breadcrumbEl.appendChild(Object.assign(document.createElement('span'), { className: 'separator', innerHTML: '&nbsp;&gt;&nbsp;' }));
            }
        });
    },

    _updateFileListDOM(contents, AppState) {
        FileListView.fileListBodyEl.classList.remove('is-loading');
        FileListView.fileListBodyEl.innerHTML = '';
        AppState.selectedItems.length = 0;
        AppState.lastSelectedAnchorKey = null;
        FileListView.updateToolbarState(AppState); 
        
        const isGrid = AppState.viewMode === 'grid';
        if (isGrid) {
            FileListView.fileListBodyEl.classList.add('grid-view');
        } else {
            FileListView.fileListBodyEl.classList.remove('grid-view');
        }

        // Clean up previous observer
        if (FileListView._renderState.observer) {
            FileListView._renderState.observer.disconnect();
            FileListView._renderState.observer = null;
        }

        // Prepare render list
        const renderList = [];
        contents.folders.forEach(f => renderList.push({ item: f, isFolder: true }));
        contents.files.forEach(f => renderList.push({ item: f, isFolder: false }));

        FileListView._renderState.list = renderList;
        FileListView._renderState.index = 0;
        FileListView._renderState.appState = AppState;
        FileListView._renderState.isGrid = isGrid;

        if (renderList.length === 0) {
            FileListView._renderEmptyState(AppState);
        } else {
            FileListView._renderNextChunk();
        }
        FileListView.updateStatusBar(AppState);

        if (contents.files.length > 0) {
            FileListHandler.loadThumbnails(AppState.currentFolderId);
        }
    },

    _renderNextChunk() {
        const state = FileListView._renderState;
        if (state.index >= state.list.length) return;

        const fragment = document.createDocumentFragment();
        const createFn = state.isGrid ? FileListView._createGridItemElement.bind(FileListView) : FileListView._createItemElement.bind(FileListView);

        // Remove old sentinel if exists
        const oldSentinel = FileListView.fileListBodyEl.querySelector('.scroll-sentinel');
        if (oldSentinel) oldSentinel.remove();

        const endIndex = Math.min(state.index + state.chunkSize, state.list.length);
        const hasFolderThumbCache = Boolean(
            state.appState &&
            state.appState.currentThumbnails &&
            state.appState.currentThumbnailsFolderId === state.appState.currentFolderId
        );
        for (let i = state.index; i < endIndex; i++) {
            const data = state.list[i];
            const el = createFn(data.item, data.isFolder, state.appState);
            if (!data.isFolder && hasFolderThumbCache && typeof FileListHandler !== 'undefined' && typeof FileListHandler._applyThumbnailToElement === 'function') {
                const cachedThumb = state.appState.currentThumbnails[data.item.id];
                if (cachedThumb) {
                    FileListHandler._applyThumbnailToElement(el, cachedThumb);
                }
            }
            fragment.appendChild(el);
        }
        state.index = endIndex;
        FileListView.fileListBodyEl.appendChild(fragment);

        // Add sentinel for IntersectionObserver if there are more items
        if (state.index < state.list.length) {
            const sentinel = document.createElement('div');
            sentinel.className = 'scroll-sentinel';
            sentinel.style.height = '10px'; // invisible trigger area
            FileListView.fileListBodyEl.appendChild(sentinel);

            if (!state.observer) {
                state.observer = new IntersectionObserver((entries) => {
                    if (entries[0].isIntersecting) {
                        FileListView._renderNextChunk();
                    }
                }, { root: document.getElementById('file-list-container'), rootMargin: '100px' });
            }
            state.observer.observe(sentinel);
        }
    },

    _createGridItemElement(item, isFolder, AppState) {
        const itemEl = document.createElement('div');
        const displayName = isFolder ? UIManager.getFolderDisplayName(item) : item.name;
        itemEl.className = 'list-item file-item grid-item';
        if (isFolder && UIManager.isSharedRoot(item)) itemEl.classList.add('is-shared-root');
        if (isFolder && UIManager.isSharedImport(item)) itemEl.classList.add('is-shared-import');
        itemEl.draggable = false;
        itemEl.dataset.id = item.id;
        itemEl.dataset.name = displayName;
        itemEl.dataset.type = isFolder ? 'folder' : 'file';
        
        if (item.isUploading) itemEl.classList.add('is-uploading');

        FileListView._bindItemDragEvents(itemEl, item, isFolder, AppState);
        FileListView._bindItemDoubleClick(itemEl, item, isFolder);

        const iconClass = isFolder ? 'fas fa-folder folder-icon' : UIManager.getFileTypeIcon(item.name);
        const tileClass = typeof UIManager.getFileTileClass === 'function'
            ? UIManager.getFileTileClass(item.name, isFolder)
            : (isFolder ? 'tile-folder' : 'tile-default');
        const tileHtml = isFolder
            ? UIManager.getFolderIconTileHtml(item, 'grid')
            : `<div class="icon-tile ${tileClass}"><i class="${iconClass} grid-thumb-icon"></i></div>`;

        itemEl.innerHTML = `
            <div class="grid-thumb-container">
                ${tileHtml}
                <img class="grid-thumb-img hidden" draggable="false" />
            </div>
            <div class="grid-name" data-tooltip="${UIManager.escapeHtml(displayName)}" data-tooltip-truncated="true">${UIManager.escapeHtml(displayName)}</div>
        `;

        if (!(isFolder && UIManager.isSharedRoot(item))) {
            FileListHandler._addSelectionListener(itemEl, item, isFolder ? 'folder' : 'file', AppState);
        }
        return itemEl;
    },

    _createItemElement(item, isFolder, AppState) {
        const itemEl = document.createElement('div');
        const displayName = isFolder ? UIManager.getFolderDisplayName(item) : item.name;
        const isSharedRootItem = isFolder && UIManager.isSharedRoot(item);
        const isInSharedZone = isSharedRootItem || UIManager.isInsideSharedZone(item.parent_id ?? AppState.currentFolderId, AppState.folderMap);

        itemEl.className = 'list-item file-item';
        if (isSharedRootItem) itemEl.classList.add('is-shared-root');
        if (isFolder && UIManager.isSharedImport(item)) itemEl.classList.add('is-shared-import');
        itemEl.draggable = false; // [Modified] Default to false to allow click-then-drag
        itemEl.dataset.id = item.id;
        itemEl.dataset.name = displayName;
        itemEl.dataset.type = isFolder ? 'folder' : 'file';
        
        if (item.isUploading) {
            itemEl.classList.add('is-uploading');
        }

        FileListView._bindItemDragEvents(itemEl, item, isFolder, AppState);

        let tileHtml = '';
        if (item.isUploading) {
            tileHtml = `<div class="icon-tile tile-default"><i class="fas fa-spinner fa-spin list-thumb-icon"></i></div>`;
        } else if (isFolder) {
            tileHtml = UIManager.getFolderIconTileHtml(item, 'list');
        } else {
            const iconClass = UIManager.getFileTypeIcon(item.name);
            const tileClass = typeof UIManager.getFileTileClass === 'function'
                ? UIManager.getFileTileClass(item.name, false)
                : 'tile-default';
            tileHtml = `<div class="icon-tile ${tileClass}"><i class="${iconClass} list-thumb-icon"></i><img class="list-thumb-img hidden" draggable="false" /></div>`;
        }

        // If in search mode, generate and display the item's relative path.
        let pathHtml = '';
        if (AppState.isSearching) {
            const parentPath = [];
            let currentId = item.parent_id;
            while (currentId) {
                const folder = AppState.folderMap.get(currentId);
                if (folder) {
                    parentPath.unshift(UIManager.getFolderDisplayName(folder));
                    currentId = folder.parent_id;
                } else {
                    break;
                }
            }
            if (parentPath.length > 0) {
                pathHtml = `<div class="search-result-path">${parentPath.map(UIManager.escapeHtml).join(' / ')}</div>`;
            }
        }

        // [Feature] Smart Filename Truncation (Keep Extension)
        let nameHtml = '';
        if (isFolder) {
            nameHtml = `<span>${UIManager.escapeHtml(displayName)}</span>`;
        } else {
            const lastDotIndex = item.name.lastIndexOf('.');
            if (lastDotIndex > 0 && lastDotIndex < item.name.length - 1) {
                const baseName = UIManager.escapeHtml(item.name.substring(0, lastDotIndex));
                const extName = UIManager.escapeHtml(item.name.substring(lastDotIndex));
                nameHtml = `<span class="name-part-base">${baseName}</span><span class="name-part-ext">${extName}</span>`;
            } else {
                nameHtml = `<span class="name-part-base">${UIManager.escapeHtml(item.name)}</span>`;
            }
        }

        const addPlaylistBtnHtml = (!isFolder && !isInSharedZone && FileListView.isAudioFile(item.name))
            ? `<button class="item-action-btn add-playlist-btn" data-tooltip="${window.t('music.add_to_playlist')}"><i class="fas fa-plus-circle"></i></button>`
            : '';
        const renameBtnHtml = (!isInSharedZone)
            ? `<button class="item-action-btn rename-btn" data-tooltip="${window.t('menu.rename')}"><i class="fas fa-pencil-alt"></i></button>`
            : '';
        const downloadBtnHtml = (!isSharedRootItem)
            ? `<button class="item-action-btn download-btn" data-tooltip="${window.t('menu.download')}"><i class="fas fa-download"></i></button>`
            : '';
        const deleteBtnHtml = (!isSharedRootItem)
            ? `<button class="item-action-btn delete-btn" data-tooltip="${window.t('menu.move_to_trash')}"><i class="fas fa-trash"></i></button>`
            : '';
        const dateCellText = isSharedRootItem ? '' : item.modif_date;
        const typeCellText = isSharedRootItem ? '' : UIManager.getFileTypeDescription(displayName, isFolder);
        const sizeCellText = isSharedRootItem ? '' : item.size;

        itemEl.innerHTML = `
            <div class="col file-item-col name">
                <div class="name-col-main">
                    ${tileHtml}
                    <div class="name-and-path">
                        <div class="name-wrapper">${nameHtml}</div>
                        ${pathHtml} 
                    </div>
                </div>
                <div class="name-col-actions">
                    ${addPlaylistBtnHtml}
                    ${renameBtnHtml}
                    ${downloadBtnHtml}
                    ${deleteBtnHtml}
                </div>
            </div>
            <div class="col file-item-col date">${dateCellText}</div>
            <div class="col file-item-col type">${typeCellText}</div>
            <div class="col file-item-col size">${sizeCellText}</div>
        `;
        
        FileListView._bindItemDoubleClick(itemEl, item, isFolder);

        if (!isSharedRootItem) {
            FileListHandler._addSelectionListener(itemEl, item, isFolder ? 'folder' : 'file', AppState);
        }
        
        // Dispatch custom events for actions to be handled by a central listener in main.js.
        const itemDetail = { ...item, type: isFolder ? 'folder' : 'file' };
        const addPlBtn = itemEl.querySelector('.add-playlist-btn');
        if (addPlBtn) {
            addPlBtn.addEventListener('click', e => {
                e.stopPropagation();
                itemEl.dispatchEvent(new CustomEvent('item-add-playlist', {
                    detail: { ids: [item.id], names: [item.name] },
                    bubbles: true
                }));
            });
        }
        itemEl.querySelector('.rename-btn')?.addEventListener('click', e => { e.stopPropagation(); itemEl.dispatchEvent(new CustomEvent('item-rename', { detail: itemDetail, bubbles: true })); });
        itemEl.querySelector('.download-btn')?.addEventListener('click', e => { e.stopPropagation(); itemEl.dispatchEvent(new CustomEvent('item-download', { detail: itemDetail, bubbles: true })); });
        itemEl.querySelector('.delete-btn')?.addEventListener('click', e => { e.stopPropagation(); itemEl.dispatchEvent(new CustomEvent('item-delete', { detail: itemDetail, bubbles: true })); });

        return itemEl;
    },

    _createDragGhost(items) {
        const div = document.createElement('div');
        div.id = 'drag-ghost';
        const count = items.length;
        
        if (count > 1) {
            // Multiple items: Show generic icon + total count
            // Check if mixed types or all folders/files to choose icon
            const hasFolder = items.some(i => i.type === 'folder');
            const iconClass = hasFolder ? 'fas fa-folder' : 'fas fa-file'; // Or 'fas fa-layer-group'
            
            div.innerHTML = `<i class="${iconClass}"></i> <span>${count}</span>`;
        } else {
            // Single item: Show specific icon + name
            const item = items[0];
            const iconClass = item.type === 'folder' ? 'fas fa-folder' : UIManager.getFileTypeIcon(item.name);
            div.innerHTML = `<i class="${iconClass}"></i> <span>${UIManager.escapeHtml(item.name)}</span>`;
        }
        
        return div;
    },

};
