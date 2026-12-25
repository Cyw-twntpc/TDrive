const _createActionViewCollator = (locale) => {
    const activeLocale = (typeof locale === 'string' && locale)
        || (typeof window !== 'undefined' && window.i18n && window.i18n.locale)
        || 'zh-TW';
    try {
        return new Intl.Collator(activeLocale, { numeric: true, sensitivity: 'base' });
    } catch (_e) {
        return new Intl.Collator(undefined, { numeric: true, sensitivity: 'base' });
    }
};
let _MOVE_TREE_COLLATOR = _createActionViewCollator();
if (typeof document !== 'undefined' && typeof document.addEventListener === 'function') {
    const _refreshActionViewCollator = (ev) => {
        _MOVE_TREE_COLLATOR = _createActionViewCollator(ev?.detail?.locale);
    };
    document.addEventListener('i18nInitialized', _refreshActionViewCollator);
    document.addEventListener('i18nChanged', _refreshActionViewCollator);
}

const ActionView = {
    showMoveModal(appState, uiManager, uiModals, onConfirmCb) {
        const modalId = 'move-modal';
        const treeContainer = document.getElementById('move-tree-container');
        const confirmBtn = document.getElementById('move-confirm-btn');
        const cancelBtn = document.getElementById('move-cancel-btn');
        const closeBtn = document.getElementById('move-close-btn');
        let selectedTargetId = null;

        const getPathToCurrent = () => {
            const path = [];
            let current = appState.currentFolderId;
            while (current) {
                path.unshift(current);
                const folder = appState.folderMap.get(current);
                current = folder ? folder.parent_id : null;
            }
            return path;
        };
        const expandedIds = new Set(getPathToCurrent());
        const movingFolderIds = new Set(
            appState.selectedItems.filter(i => i.type === 'folder').map(i => i.id)
        );

        // Pre-index and pre-sort children once instead of O(F^2) filtering on every expand toggle
        const childrenOf = new Map();
        const roots = [];
        for (const f of appState.folderTreeData) {
            if (f.parent_id === null) {
                roots.push(f);
            } else {
                let list = childrenOf.get(f.parent_id);
                if (!list) {
                    list = [];
                    childrenOf.set(f.parent_id, list);
                }
                list.push(f);
            }
        }
        const sortFolders = (arr) => arr.sort((a, b) => {
            const aSR = UIManager.isSharedRoot(a);
            const bSR = UIManager.isSharedRoot(b);
            if (aSR && !bSR) return -1;
            if (!aSR && bSR) return 1;
            return _MOVE_TREE_COLLATOR.compare(UIManager.getFolderDisplayName(a), UIManager.getFolderDisplayName(b));
        });
        for (const list of childrenOf.values()) {
            sortFolders(list);
        }

        const renderMoveTree = () => {
            treeContainer.innerHTML = '';

            const createNode = (folder, level) => {
                if (movingFolderIds.has(folder.id)) return null;
                const nodeEl = document.createElement('div');
                nodeEl.className = 'tree-node';
                nodeEl.style.paddingLeft = `${level * 20}px`;
                const contentEl = document.createElement('div');
                contentEl.className = 'tree-content';
                contentEl.dataset.id = folder.id;

                const children = childrenOf.get(folder.id) || [];
                const hasChildren = children.length > 0;

                let toggleIcon = '';
                if (hasChildren) {
                    const isExpanded = expandedIds.has(folder.id);
                    toggleIcon = `<i class="fas ${isExpanded ? 'fa-caret-down' : 'fa-caret-right'} tree-toggle"></i>`;
                } else {
                    toggleIcon = `<span class="tree-toggle-placeholder"></span>`;
                }

                const displayName = UIManager.getFolderDisplayName(folder);
                const isLockedTarget = UIManager.isInsideSharedZone(folder.id, appState.folderMap);
                const folderIconClass = UIManager.isSharedRoot(folder) ? 'fa-inbox' : 'fa-folder';
                const lockBadge = isLockedTarget ? `<i class="fas fa-lock move-lock-icon"></i>` : '';

                contentEl.innerHTML = `${toggleIcon} <i class="fas ${folderIconClass}"></i> <span class="folder-name">${UIManager.escapeHtml(displayName)}</span>${lockBadge}`;

                if (isLockedTarget) {
                    contentEl.classList.add('move-target-locked');
                    contentEl.setAttribute('data-tooltip', window.t('share.move_into_blocked'));
                } else if (!appState.isSearching && folder.id === appState.currentFolderId) {
                    contentEl.classList.add('current-location');
                    contentEl.setAttribute('data-tooltip', window.t('dialog.current_location'));
                }

                contentEl.addEventListener('click', (e) => {
                    if (e.target.classList.contains('tree-toggle')) {
                        e.stopPropagation();
                        if (expandedIds.has(folder.id)) expandedIds.delete(folder.id);
                        else expandedIds.add(folder.id);
                        renderMoveTree(); 
                        return;
                    }
                    if (isLockedTarget || (!appState.isSearching && folder.id === appState.currentFolderId)) return;
                    document.querySelectorAll('#move-tree-container .tree-content.selected').forEach(el => el.classList.remove('selected'));
                    contentEl.classList.add('selected');
                    selectedTargetId = folder.id;
                    confirmBtn.disabled = false;
                });
                nodeEl.appendChild(contentEl);

                if (hasChildren && expandedIds.has(folder.id)) {
                    const childrenContainer = document.createElement('div');
                    children.forEach(child => {
                        const childNode = createNode(child, level + 1);
                        if (childNode) childrenContainer.appendChild(childNode);
                    });
                    nodeEl.appendChild(childrenContainer);
                }

                return nodeEl;
            };

            roots.forEach(root => {
                const rootNode = createNode(root, 0);
                if (rootNode) treeContainer.appendChild(rootNode);
            });
        };

        renderMoveTree();
        confirmBtn.disabled = true; 
        uiManager.toggleModal(modalId, true);
        return new Promise(resolve => {
            let settled = false;
            const onConfirm = async () => {
                if (settled || selectedTargetId === null) return;
                settled = true;
                cleanup();
                await onConfirmCb(selectedTargetId);
                resolve();
            };
            const onCancel = () => {
                if (settled) return;
                settled = true;
                cleanup();
                resolve();
            };
            const onKeyDown = (e) => {
                if (e.key === 'Escape') {
                    e.preventDefault();
                    e.stopPropagation();
                    onCancel();
                }
            };
            const cleanup = () => {
                uiManager.toggleModal(modalId, false);
                confirmBtn.removeEventListener('click', onConfirm);
                cancelBtn.removeEventListener('click', onCancel);
                closeBtn.removeEventListener('click', onCancel);
                document.removeEventListener('keydown', onKeyDown, true);
            };
            confirmBtn.addEventListener('click', onConfirm);
            cancelBtn.addEventListener('click', onCancel);
            closeBtn.addEventListener('click', onCancel);
            document.addEventListener('keydown', onKeyDown, true);
        });
    },

    showDetailsModal(appState, uiModals) {
        const items = appState.selectedItems;
        if (items.length === 0) return;

        let contentHTML = '';
        if (items.length === 1) {
            const item = items[0];
            const displayName = item.type === 'folder' ? UIManager.getFolderDisplayName(item) : item.name;
            const sizeStr = item.type === 'file' ? (item.size || '--') : '--';
            const dateStr = item.modif_date || item.created_at || item.uploaded_at || '--';
            const iconClass = item.type === 'folder' ? 'fas fa-folder folder-icon' : UIManager.getFileTypeIcon(item.name);
            
            let pathStr = '';
            let currentId = item.parent_id || appState.currentFolderId;
            const pathArr = [];
            while (currentId) {
                const folder = appState.folderMap.get(currentId);
                if (folder) {
                    pathArr.unshift(UIManager.getFolderDisplayName(folder));
                    currentId = folder.parent_id;
                } else break;
            }
            if (pathArr.length > 0) pathStr = pathArr.join('/') + '/';
            else pathStr = '/';

            let typeStr = window.t('file_list.type_file');
            if (item.type === 'folder') {
                typeStr = window.t('file_list.type_folder');
            } else {
                const parts = item.name.split('.');
                if (parts.length > 1) {
                    const ext = parts.pop().toLowerCase();
                    const extKey = `file_list.type_${ext}`;
                    const translatedExt = window.t(extKey);
                    
                    if (translatedExt !== extKey) {
                        typeStr = translatedExt;
                    } else {
                        typeStr = ext.toUpperCase() + ' ' + window.t('file_list.type_file');
                    }
                }
            }

            const tileClass = typeof UIManager.getFileTileClass === 'function'
                ? UIManager.getFileTileClass(item.name, item.type === 'folder')
                : (item.type === 'folder' ? 'tile-folder' : 'tile-default');
            const isVideoRefreshable = item.type === 'file'
                && typeof FileListView !== 'undefined'
                && typeof FileListView.isVideoFile === 'function'
                && FileListView.isVideoFile(item.name)
                && !(typeof UIManager !== 'undefined'
                    && typeof UIManager.isInsideSharedZone === 'function'
                    && UIManager.isInsideSharedZone(item.parent_id ?? appState.currentFolderId, appState.folderMap));
            let visualHtml = item.type === 'folder'
                ? UIManager.getFolderIconTileHtml(item, 'grid').replace('icon-tile', 'icon-tile details-hero-tile')
                : `<div class="icon-tile ${tileClass} details-hero-tile"><i class="${iconClass}"></i></div>`;
            const rawThumb = item.type === 'file' && appState.currentThumbnails ? appState.currentThumbnails[item.id] : null;
            if (rawThumb && typeof rawThumb === 'string') {
                const thumbSrc = (/^(https?:|data:image\/)/i.test(rawThumb))
                    ? rawThumb
                    : `data:image/jpeg;base64,${rawThumb}`;
                const thumbIdAttr = isVideoRefreshable ? ' id="details-hero-thumb-img"' : '';
                visualHtml = `<img${thumbIdAttr} src="${UIManager.escapeHtml(thumbSrc)}" class="details-hero-thumb">`;
            }
            if (isVideoRefreshable) {
                visualHtml = `<div id="details-hero-visual" data-map-id="${UIManager.escapeHtml(String(item.id))}">${visualHtml}</div>`;
            }
            const refreshThumbBtnHtml = isVideoRefreshable
                ? `<button type="button" id="details-refresh-thumb-btn" class="btn btn-secondary details-refresh-thumb-btn">
                    <i class="fas fa-sync-alt"></i> <span>${UIManager.escapeHtml(window.t('menu.refresh_video_thumb'))}</span>
                </button>`
                : '';

            contentHTML = `
                <div class="details-hero">
                    ${visualHtml}
                    <h3 class="details-hero-title">${UIManager.escapeHtml(displayName)}</h3>
                    ${refreshThumbBtnHtml}
                </div>
                <table class="details-table">
                    <tr><td>${UIManager.escapeHtml(window.t('dialog.detail_name'))}</td><td>${UIManager.escapeHtml(displayName)}</td></tr>
                    <tr><td>${UIManager.escapeHtml(window.t('dialog.detail_type'))}</td><td>${UIManager.escapeHtml(typeStr)}</td></tr>
                    <tr><td>${UIManager.escapeHtml(window.t('dialog.detail_size'))}</td><td class="tabular">${UIManager.escapeHtml(sizeStr)}</td></tr>
                    <tr><td>${UIManager.escapeHtml(window.t('dialog.detail_date'))}</td><td class="tabular">${UIManager.escapeHtml(dateStr)}</td></tr>
                    <tr><td>${UIManager.escapeHtml(window.t('dialog.detail_path'))}</td><td>${UIManager.escapeHtml(pathStr)}</td></tr>
                </table>
                ${(item.type === 'file' && Boolean(item.forward_key)) ? `
                    <div class="details-forward-notice" id="details-forward-notice">
                        <div class="details-forward-notice-title">
                            <i class="fab fa-telegram-plane"></i>
                            <span>${UIManager.escapeHtml(window.t('files.tg_forward_notice_title'))}</span>
                        </div>
                        <div class="details-forward-notice-desc">${UIManager.escapeHtml(window.t('files.tg_forward_notice_desc'))}</div>
                        <button type="button" id="details-jump-tg-btn" class="btn btn-secondary">
                            <i class="fas fa-location-arrow"></i> ${UIManager.escapeHtml(window.t('files.btn_jump_original_tg'))}
                        </button>
                    </div>
                ` : ''}
                <div id="adv-details-container" class="details-adv-container">
                    <div id="adv-details-spinner" class="details-spinner">
                        <i class="fas fa-spinner fa-spin"></i> ${window.t('main.loading')}
                    </div>
                    <table id="adv-details-table" class="details-table" style="display: none;">
                    </table>
                </div>
            `;

            const multiDownloadAction = !items.some(i => i.type === 'folder' && UIManager.isSharedRoot(i))
                ? {
                    label: window.t('menu.download'),
                    icon: 'fa-download',
                    className: 'btn-secondary',
                    onClick: () => {
                        if (typeof ActionController !== 'undefined' && typeof ActionController.handleDownload === 'function') {
                            ActionController.handleDownload();
                        }
                    },
                }
                : null;
            uiModals.showAlert(window.t('dialog.details_title'), contentHTML, 'btn-primary', multiDownloadAction, { allowHtml: true });
            
            const titleEl = document.getElementById('alert-title');
            if (titleEl) {
                titleEl.removeAttribute('data-i18n');
                titleEl.textContent = window.t('dialog.details_title');
            }

            const refreshThumbBtn = document.getElementById('details-refresh-thumb-btn');
            if (refreshThumbBtn && isVideoRefreshable) {
                refreshThumbBtn.addEventListener('click', async () => {
                    if (typeof ActionController === 'undefined' || typeof ActionController.handleRefreshVideoThumbnail !== 'function') return;
                    if (refreshThumbBtn.disabled) return;
                    const iconEl = typeof refreshThumbBtn.querySelector === 'function'
                        ? refreshThumbBtn.querySelector('i')
                        : null;
                    refreshThumbBtn.disabled = true;
                    if (iconEl && iconEl.classList) iconEl.classList.add('fa-spin');
                    try {
                        await ActionController.handleRefreshVideoThumbnail(item);
                    } finally {
                        if (refreshThumbBtn.isConnected !== false) {
                            refreshThumbBtn.disabled = false;
                            if (iconEl && iconEl.classList) iconEl.classList.remove('fa-spin');
                        }
                    }
                });
            }

            const jumpTgBtn = document.getElementById('details-jump-tg-btn');
            if (jumpTgBtn) {
                jumpTgBtn.addEventListener('click', async () => {
                    if (typeof ApiService?.getOriginalTgSource !== 'function') return;
                    jumpTgBtn.disabled = true;
                    try {
                        const res = await ApiService.getOriginalTgSource(item.id);
                        if (res && res.success && res.source) {
                            document.getElementById('alert-modal')?.classList.add('hidden');
                            if (typeof window.switchPage === 'function') window.switchPage('telegram');
                            if (typeof TelegramBrowser !== 'undefined' && typeof TelegramBrowser.jumpToMessage === 'function') {
                                TelegramBrowser.jumpToMessage(res.source.src_chat_id, res.source.src_msg_id);
                            }
                        } else {
                            ToastManager?.warning?.(window.t('files.tg_source_not_found'));
                        }
                    } finally {
                        jumpTgBtn.disabled = false;
                    }
                });
            }

            const spinner = document.getElementById('adv-details-spinner');
            if (item.type === 'folder') {
                spinner.style.display = 'none';
            } else {
                const renderDetails = (response) => {
                    spinner.style.display = 'none';
                    if (response && response.success && response.metadata && Object.keys(response.metadata).length > 0) {
                        const table = document.getElementById('adv-details-table');
                        let rows = '';
                        for (const [key, value] of Object.entries(response.metadata)) {
                            const translatedKey = window.t(`meta.${key}`) || key;
                            rows += `<tr><td>${UIManager.escapeHtml(translatedKey)}:</td><td>${UIManager.escapeHtml(value)}</td></tr>`;
                        }
                        table.innerHTML = rows;
                        table.style.display = 'table';
                    }
                };
                if (typeof ApiService !== 'undefined' && typeof ApiService.getFileExtendedDetails === 'function') {
                    ApiService.getFileExtendedDetails(item.id).then(renderDetails).catch((e) => {
                        spinner.style.display = 'none';
                        console.error('Failed to fetch extended details', e);
                    });
                } else if (window.tdrive_bridge && window.tdrive_bridge.get_file_extended_details) {
                    window.tdrive_bridge.get_file_extended_details(item.id, (responseStr) => {
                        try {
                            renderDetails(JSON.parse(responseStr));
                        } catch (e) {
                            spinner.style.display = 'none';
                            console.error('Failed to parse extended details', e);
                        }
                    });
                } else {
                    spinner.style.display = 'none';
                }
            }
        } else {
            let totalSize = 0;
            let folderCount = 0;
            let fileCount = 0;

            items.forEach(item => {
                if (item.type === 'folder') {
                    folderCount++;
                } else {
                    fileCount++;
                    totalSize += (item.raw_size || 0);
                }
            });

            contentHTML = `
                <div class="details-hero">
                    <div class="icon-tile tile-folder details-hero-tile"><i class="fas fa-layer-group"></i></div>
                    <h3 class="details-hero-title">${items.length} ${window.t('dialog.items_selected')}</h3>
                </div>
                <table class="details-table">
                    <tr><td>${window.t('dialog.detail_folders')}</td><td class="tabular">${folderCount}</td></tr>
                    <tr><td>${window.t('dialog.detail_files')}</td><td class="tabular">${fileCount}</td></tr>
                    <tr><td>${window.t('dialog.detail_total_size')}</td><td class="tabular">${UIManager.formatBytes(totalSize)}</td></tr>
                </table>
            `;
            
            const multiDownloadAction = !items.some(i => i.type === 'folder' && UIManager.isSharedRoot(i))
                ? {
                    label: window.t('menu.download'),
                    icon: 'fa-download',
                    className: 'btn-secondary',
                    onClick: () => {
                        if (typeof ActionController !== 'undefined' && typeof ActionController.handleDownload === 'function') {
                            ActionController.handleDownload();
                        }
                    },
                }
                : null;
            uiModals.showAlert(window.t('dialog.details_title'), contentHTML, 'btn-primary', multiDownloadAction, { allowHtml: true });
        }
    }
};
