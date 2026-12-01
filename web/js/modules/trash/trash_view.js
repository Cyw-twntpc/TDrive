const TrashView = {
    RENDER_CHUNK_SIZE: 80,
    VIRTUAL_SCROLL_THRESHOLD: 250,
    listBody: document.getElementById('trash-list-body'),
    emptyBtn: document.getElementById('empty-trash-btn'),
    selectionBox: document.getElementById('trash-selection-box'),
    section: document.querySelector('#page-trash .file-list-section'),
    bulkActions: document.getElementById('trash-bulk-actions'),
    restoreBtn: document.getElementById('trash-restore-btn'),
    deleteBtn: document.getElementById('trash-delete-btn'),
    _thumbnails: new Map(),
    _itemMap: new Map(),
    _virtualScroll: {
        active: false,
        rafId: 0,
        startIdx: -1,
        endIdx: -1,
        rowHeight: 54,
    },
    _renderState: {
        list: [],
        index: 0,
        chunkSize: 80,
        observer: null,
        scrollBound: false,
    },

    updateBulkActionState() {
        if (AppState.selectedItems.length > 0) {
            TrashView.bulkActions.classList.remove('hidden');
        } else {
            TrashView.bulkActions.classList.add('hidden');
        }
    },

    _getItemByEl(el) {
        if (!el || !el.dataset) return null;
        const key = `${el.dataset.type}:${el.dataset.id}`;
        let item = TrashView._itemMap.get(key);
        if (!item && Array.isArray(TrashView._renderState?.list)) {
            item = TrashView._renderState.list.find(
                (i) => i && String(i.id) === String(el.dataset.id) && i.type === el.dataset.type
            );
            if (item) TrashView._itemMap.set(key, item);
        }
        return item || null;
    },

    _ensureDelegatedListeners() {
        const bodyEl = TrashView.listBody;
        if (!bodyEl || (bodyEl.dataset && bodyEl.dataset.delegatedBound === '1')) return;
        if (bodyEl.dataset) bodyEl.dataset.delegatedBound = '1';

        bodyEl.addEventListener('click', (e) => {
            const rowEl = e.target.closest('.trash-item');
            if (!rowEl) return;
            const item = TrashView._getItemByEl(rowEl);
            if (!item) return;

            if (e.target.closest('.restore-btn')) {
                e.stopPropagation();
                TrashHandler.restoreItem(item);
                return;
            }
            if (e.target.closest('.delete-btn')) {
                e.stopPropagation();
                TrashHandler.deleteItemPermanently(item);
                return;
            }
            if (typeof TrashHandler !== 'undefined' && typeof TrashHandler._handleItemSelectionClick === 'function') {
                TrashHandler._handleItemSelectionClick(e, rowEl, item);
            }
        });
    },

    _ensureScrollListener() {
        if (TrashView._renderState.scrollBound || !TrashView.section || typeof TrashView.section.addEventListener !== 'function') {
            return;
        }
        TrashView._renderState.scrollBound = true;
        TrashView.section.addEventListener('scroll', () => {
            const state = TrashView._renderState;
            const vs = TrashView._virtualScroll;
            if (vs.active) {
                if (!vs.rafId) {
                    vs.rafId = requestAnimationFrame(() => {
                        vs.rafId = 0;
                        if (vs.active) TrashView._renderVirtualWindow(false);
                    });
                }
                return;
            }
            const container = TrashView.section;
            if (!state || state.index >= state.list.length) return;
            if (container.scrollTop + container.clientHeight >= container.scrollHeight - 240) {
                TrashView._renderNextChunk();
            }
        }, { passive: true });
    },

    _renderVirtualWindow(force = false) {
        const list = TrashView._renderState.list;
        const vs = TrashView._virtualScroll;
        const bodyEl = TrashView.listBody;
        const container = TrashView.section;
        if (!bodyEl || !container || !vs.active) return;
        const total = list.length;
        if (total === 0) {
            bodyEl.innerHTML = '';
            return;
        }
        const rowHeight = vs.rowHeight || 54;
        const scrollTop = container.scrollTop || 0;
        const viewportHeight = container.clientHeight || 600;
        const overscan = 10;
        const startIdx = Math.max(0, Math.floor(scrollTop / rowHeight) - overscan);
        const visibleCount = Math.max(1, Math.ceil(viewportHeight / rowHeight)) + overscan * 2;
        const endIdx = Math.min(total, startIdx + visibleCount);

        if (!force && startIdx === vs.startIdx && endIdx === vs.endIdx) return;
        vs.startIdx = startIdx;
        vs.endIdx = endIdx;
        TrashView._renderState.index = endIdx;

        const selectedKeys = new Set(AppState.selectedItems.map((i) => `${i.type}:${i.id}`));
        const fragment = document.createDocumentFragment();
        const topSpacer = document.createElement('div');
        topSpacer.className = 'virtual-spacer-top';
        topSpacer.style.height = `${startIdx * rowHeight}px`;
        fragment.appendChild(topSpacer);

        let firstRow = null;
        for (let i = startIdx; i < endIdx; i++) {
            const el = TrashView._createTrashItemElement(list[i]);
            if (selectedKeys.has(`${list[i].type}:${list[i].id}`)) {
                el.classList.add('selected');
            }
            if (!firstRow) firstRow = el;
            fragment.appendChild(el);
        }

        const bottomSpacer = document.createElement('div');
        bottomSpacer.className = 'virtual-spacer-bottom';
        bottomSpacer.style.height = `${Math.max(0, (total - endIdx) * rowHeight)}px`;
        fragment.appendChild(bottomSpacer);

        bodyEl.innerHTML = '';
        bodyEl.appendChild(fragment);
        if (firstRow && firstRow.offsetHeight > 0) {
            vs.rowHeight = firstRow.offsetHeight;
        }
    },

    _createTrashItemElement(item) {
        const el = document.createElement('div');
        el.className = 'list-item trash-item';
        el.dataset.id = item.id;
        el.dataset.type = item.type;

        const iconClass = item.type === 'folder' ? 'fas fa-folder folder-icon' : UIManager.getFileTypeIcon(item.name);
        const tileClass = typeof UIManager.getFileTileClass === 'function'
            ? UIManager.getFileTileClass(item.name, item.type === 'folder')
            : (item.type === 'folder' ? 'tile-folder' : 'tile-default');
        const pathName = UIManager.escapeHtml(item.displayPath || window.t('trash.unknown_location'));

        el.innerHTML = `
            <div class="trash-col-name">
                <div class="trash-col-main">
                    <div class="icon-tile ${tileClass}">
                        <i class="${iconClass} list-thumb-icon"></i>
                        <img class="list-thumb-img hidden" draggable="false" />
                    </div>
                    <span data-tooltip="${UIManager.escapeHtml(item.name)}" data-tooltip-truncated="true">${UIManager.escapeHtml(item.name)}</span>
                </div>
                <div class="trash-col-actions">
                    <button class="trash-action-btn restore-btn" data-tooltip="${window.t('trash.btn_restore')}"><i class="fas fa-undo-alt"></i></button>
                    <button class="trash-action-btn delete-btn" data-tooltip="${window.t('trash.btn_delete')}"><i class="fas fa-trash-alt"></i></button>
                </div>
            </div>
            <div class="tabular">${item.trashed_date}</div>
            <div>${item.type === 'folder' ? window.t('file_list.type_folder') : window.t('file_list.type_file')}</div>
            <div class="trash-col-path" data-tooltip="${pathName}" data-tooltip-truncated="true"><span class="path-pill"><i class="fas fa-folder"></i> ${pathName}</span></div>
            <div class="tabular">${item.size}</div>
        `;

        if (item.type === 'file' && TrashView._thumbnails instanceof Map) {
            const cachedB64 = TrashView._thumbnails.get(String(item.id));
            if (cachedB64) {
                const img = el.querySelector('.list-thumb-img');
                const icon = el.querySelector('.list-thumb-icon');
                if (img) {
                    img.loading = 'lazy';
                    img.src = `data:image/jpeg;base64,${cachedB64}`;
                    img.classList.remove('hidden');
                }
                if (icon) icon.classList.add('hidden');
            }
        }
        return el;
    },

    _renderNextChunk() {
        TrashView._ensureDelegatedListeners();
        if (TrashView._virtualScroll.active) {
            TrashView._renderVirtualWindow(false);
            return;
        }
        const state = TrashView._renderState;
        if (!TrashView.listBody || state.index >= state.list.length) return;

        const oldSentinel = TrashView.listBody.querySelector('.scroll-sentinel');
        if (oldSentinel) oldSentinel.remove();

        const chunkSize = state.chunkSize || TrashView.RENDER_CHUNK_SIZE;
        const endIndex = Math.min(state.index + chunkSize, state.list.length);
        const fragment = document.createDocumentFragment();
        for (let i = state.index; i < endIndex; i++) {
            const item = state.list[i];
            if (item) TrashView._itemMap.set(`${item.type}:${item.id}`, item);
            fragment.appendChild(TrashView._createTrashItemElement(item));
        }
        state.index = endIndex;
        TrashView.listBody.appendChild(fragment);

        if (state.index < state.list.length && typeof IntersectionObserver !== 'undefined') {
            const sentinel = document.createElement('div');
            sentinel.className = 'scroll-sentinel';
            sentinel.style.height = '10px';
            TrashView.listBody.appendChild(sentinel);

            if (!state.observer) {
                state.observer = new IntersectionObserver((entries) => {
                    if (entries[0] && entries[0].isIntersecting) {
                        TrashView._renderNextChunk();
                    }
                }, { root: TrashView.section || null, rootMargin: '120px' });
            }
            state.observer.observe(sentinel);
        }
    },

    render() {
        TrashView._ensureDelegatedListeners();
        TrashView.listBody.innerHTML = '';
        TrashView._itemMap.clear();
        AppState.selectedItems.length = 0; // Reset selection on render
        TrashView.updateBulkActionState();

        if (TrashView._renderState.observer) {
            TrashView._renderState.observer.disconnect();
            TrashView._renderState.observer = null;
        }
        
        if (AppState.trashItems.length === 0) {
            TrashView._renderState.list = [];
            TrashView._renderState.index = 0;
            TrashView._virtualScroll.active = false;
            TrashView.listBody.innerHTML = `
                <div class="empty-state">
                    <i class="fas fa-trash-alt"></i>
                    <p>${window.t('trash.empty_text')}</p>
                </div>`;
            TrashView.emptyBtn.disabled = true;
            return;
        }
        
        TrashView.emptyBtn.disabled = false;
        TrashView._ensureScrollListener();
        AppState.trashItems.forEach((item) => {
            if (item) TrashView._itemMap.set(`${item.type}:${item.id}`, item);
        });
        TrashView._renderState.list = AppState.trashItems;
        TrashView._renderState.index = 0;
        TrashView._renderState.chunkSize = TrashView.RENDER_CHUNK_SIZE;
        TrashView._virtualScroll.active = AppState.trashItems.length > TrashView.VIRTUAL_SCROLL_THRESHOLD;
        TrashView._virtualScroll.startIdx = -1;
        TrashView._virtualScroll.endIdx = -1;
        if (TrashView._virtualScroll.active) {
            TrashView._renderVirtualWindow(true);
        } else {
            TrashView._renderNextChunk();
        }
    },

    _getOriginalPath(folderId) {
        if (!folderId) return window.t('transfer.path_not_exists');
        if (!AppState || !AppState.folderMap) return window.t('transfer.path_not_exists');
        
        const path = [];
        let current = AppState.folderMap.get(folderId);

        // Case 1: ID not found in current map
        if (!current) return window.t('transfer.path_not_exists');

        while (current) {
            path.unshift(UIManager.getFolderDisplayName(current));
            
            // Reached Root
            if (current.parent_id === null) {
                return path.join(' / ');
            }

            // Move up
            const next = AppState.folderMap.get(current.parent_id);
            
            // Case 2: Broken chain
            if (!next) return window.t('transfer.path_not_exists');
            
            current = next;
        }

        return path.join(' / ');
    },

};
