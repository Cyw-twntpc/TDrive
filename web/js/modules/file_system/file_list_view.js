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
    VIRTUAL_SCROLL_THRESHOLD: 100,
    _itemMap: new Map(),
    _delegatedBound: false,
    _hoverPreviewTimer: null,
    _hoverPreviewActiveEl: null,
    _hoverPreviewGen: 0,
    _prewarmedVideoAt: new Map(),
    _overlayDismissBound: false,
    GRID_PREVIEW_HOVER_DELAY_MS: 450,
    _virtualScroll: {
        active: false,
        bound: false,
        rafId: 0,
        startIdx: -1,
        endIdx: -1,
        rowHeight: 52,
        gridItemWidth: 164,
        gridRowHeight: 174,
        measuredMode: null,
        resizeObserver: null,
        activeDropEl: null,
    },
    _renderState: {
        list: [],
        index: 0,
        chunkSize: 50,
        observer: null,
        appState: null,
        isGrid: false,
    },

    PREVIEW_EXTENSIONS: {
        image: ['jpg', 'jpeg', 'png', 'gif', 'webp', 'bmp', 'ico', 'tiff', 'tif', 'jfif'],
        video: ['mp4', 'mkv', 'avi', 'mov', 'wmv', 'flv', 'webm', 'm4v', 'ts', 'mts', 'm2ts'],
        audio: ['mp3', 'wav', 'flac', 'ogg', 'opus', 'm4a', 'wma', 'aac'],
        document: ['pdf', 'doc', 'docx', 'xls', 'xlsx', 'ppt', 'pptx', 'odt', 'ods', 'odp'],
        text: ['py', 'js', 'ts', 'html', 'css', 'json', 'xml', 'yaml', 'yml', 'ini',
               'md', 'sh', 'bat', 'ps1', 'sql', 'c', 'cpp', 'h', 'java', 'go', 'rs',
               'rb', 'php', 'r', 'swift', 'kt', 'scala', 'lua', 'pl', 'perl', 'tex',
               'txt', 'log', 'cfg', 'conf', 'env', 'gitignore', 'dockerfile']
    },

    isImageFile(fileName) {
        if (!fileName || !fileName.includes('.')) return false;
        const ext = fileName.split('.').pop().toLowerCase();
        return FileListView.PREVIEW_EXTENSIONS.image.includes(ext);
    },

    isAudioFile(fileName) {
        if (!fileName || !fileName.includes('.')) return false;
        const ext = fileName.split('.').pop().toLowerCase();
        return FileListView.PREVIEW_EXTENSIONS.audio.includes(ext);
    },

    isVideoFile(fileName) {
        if (!fileName || !fileName.includes('.')) return false;
        const ext = fileName.split('.').pop().toLowerCase();
        return FileListView.PREVIEW_EXTENSIONS.video.includes(ext);
    },

    _getCenterHoverOverlayEls() {
        const overlay = document.getElementById('grid-hover-preview-overlay');
        if (!overlay) return null;
        const cardEl = typeof overlay.querySelector === 'function'
            ? overlay.querySelector('.grid-hover-preview-card')
            : null;
        return {
            overlay,
            cardEl,
            thumbImg: document.getElementById('grid-hover-preview-thumb'),
            mediaImg: document.getElementById('grid-hover-preview-media'),
            captionEl: document.getElementById('grid-hover-preview-caption'),
        };
    },

    /** Position the fixed-size hover preview card centered on itemEl, clamped within #file-list-container. */
    _positionGridHoverPreview(itemEl, els) {
        if (!itemEl || !els || !els.cardEl || !els.cardEl.style) return;
        const containerEl = typeof document.getElementById === 'function'
            ? document.getElementById('file-list-container')
            : null;
        if (
            !containerEl ||
            typeof itemEl.getBoundingClientRect !== 'function' ||
            typeof containerEl.getBoundingClientRect !== 'function'
        ) {
            return;
        }
        const itemRect = itemEl.getBoundingClientRect();
        const containerRect = containerEl.getBoundingClientRect();
        const viewLeft = containerEl.scrollLeft || 0;
        const viewTop = containerEl.scrollTop || 0;
        const viewW = containerEl.clientWidth || containerRect.width || 0;
        const viewH = containerEl.clientHeight || containerRect.height || 0;
        const cardW = els.cardEl.offsetWidth || 380;
        const cardH = els.cardEl.offsetHeight || 274;
        const edgePad = 12;

        let centerX = (itemRect.left - containerRect.left) + viewLeft + (itemRect.width / 2);
        let centerY = (itemRect.top - containerRect.top) + viewTop + (itemRect.height / 2);

        if (viewW > 0) {
            const minX = viewLeft + (cardW / 2) + edgePad;
            const maxX = viewLeft + viewW - (cardW / 2) - edgePad;
            centerX = minX <= maxX ? Math.max(minX, Math.min(maxX, centerX)) : viewLeft + (viewW / 2);
        }
        if (viewH > 0) {
            const minY = viewTop + (cardH / 2) + edgePad;
            const maxY = viewTop + viewH - (cardH / 2) - edgePad;
            centerY = minY <= maxY ? Math.max(minY, Math.min(maxY, centerY)) : viewTop + (viewH / 2);
        }

        els.cardEl.style.left = `${Math.round(centerX)}px`;
        els.cardEl.style.top = `${Math.round(centerY)}px`;
    },

    _clearImgElement(imgEl) {
        if (!imgEl) return;
        imgEl.onload = null;
        imgEl.onerror = null;
        imgEl.classList.add('hidden');
        imgEl.classList.remove('is-loaded');
        if (typeof imgEl.removeAttribute === 'function') {
            imgEl.removeAttribute('src');
        } else {
            imgEl.src = '';
        }
    },

    /** Hide and clear the centered enlarged hover preview overlay. */
    _hideCenterHoverPreview() {
        FileListView._hoverPreviewGen++;
        if (FileListView._hoverPreviewTimer) {
            clearTimeout(FileListView._hoverPreviewTimer);
            FileListView._hoverPreviewTimer = null;
        }
        FileListView._hoverPreviewActiveEl = null;
        const els = FileListView._getCenterHoverOverlayEls();
        if (!els) return;
        els.overlay.classList.add('hidden');
        els.overlay.classList.remove('is-visible');
        FileListView._clearImgElement(els.thumbImg);
        FileListView._clearImgElement(els.mediaImg);
        if (els.captionEl) els.captionEl.textContent = '';
    },

    /** Resolve the static thumbnail URL for a grid card from AppState cache or card DOM. */
    _resolveCardThumbUrl(itemEl, item) {
        const appState = FileListView._renderState?.appState || (typeof AppState !== 'undefined' ? AppState : null);
        if (appState && appState.currentThumbnails && item && item.id !== undefined) {
            const cached = appState.currentThumbnails[item.id];
            if (cached) return cached;
        }
        const cardThumb = itemEl && typeof itemEl.querySelector === 'function'
            ? itemEl.querySelector('.grid-thumb-img')
            : null;
        if (cardThumb && !cardThumb.classList.contains('hidden')) {
            const src = (typeof cardThumb.getAttribute === 'function' ? cardThumb.getAttribute('src') : null) || cardThumb.src;
            if (src) return src;
        }
        return null;
    },

    _hasBlockingOverlayOrDrag() {
        const appState = FileListView._renderState?.appState || (typeof AppState !== 'undefined' ? AppState : null);
        if (appState && appState.isDragging) return true;
        if (typeof document.querySelector === 'function') {
            if (document.querySelector('.modal-overlay:not(.hidden)')) return true;
            const ctx = document.getElementById('context-menu');
            if (ctx && !ctx.classList.contains('hidden')) return true;
        }
        return false;
    },

    /** Start the 450ms hover-intent timer for the centered enlarged grid preview overlay. */
    _startGridHoverPreview(itemEl, item) {
        if (!itemEl || !item || item.id === undefined || item.id === null) return;
        if (itemEl.classList && itemEl.classList.contains('is-uploading')) return;
        if (FileListView._hasBlockingOverlayOrDrag()) return;

        if (FileListView._hoverPreviewTimer) {
            clearTimeout(FileListView._hoverPreviewTimer);
            FileListView._hoverPreviewTimer = null;
        }
        if (FileListView._hoverPreviewActiveEl && FileListView._hoverPreviewActiveEl !== itemEl) {
            FileListView._hideCenterHoverPreview();
        }
        FileListView._hoverPreviewActiveEl = itemEl;
        const gen = ++FileListView._hoverPreviewGen;

        const isVideo = FileListView.isVideoFile(item.name);
        const hasVideoPreview = isVideo && Boolean(item.preview_msg_id);

        const showOverlay = (staticThumbUrl, animatedVideoUrl) => {
            if (gen !== FileListView._hoverPreviewGen || FileListView._hoverPreviewActiveEl !== itemEl) return;
            if (itemEl.isConnected === false || FileListView._hasBlockingOverlayOrDrag()) {
                FileListView._hideCenterHoverPreview();
                return;
            }
            if (!staticThumbUrl && !animatedVideoUrl) return;
            const els = FileListView._getCenterHoverOverlayEls();
            if (!els) return;

            FileListView._clearImgElement(els.thumbImg);
            FileListView._clearImgElement(els.mediaImg);
            if (els.captionEl) els.captionEl.textContent = String(item.name || '');

            // Center fixed-size preview card over the hovered grid item, clamped within viewport bounds.
            FileListView._positionGridHoverPreview(itemEl, els);

            if (staticThumbUrl && els.thumbImg) {
                els.thumbImg.src = staticThumbUrl;
                els.thumbImg.classList.remove('hidden');
                els.thumbImg.classList.add('is-loaded');
            }

            if (animatedVideoUrl && els.mediaImg) {
                els.mediaImg.onload = () => {
                    if (gen !== FileListView._hoverPreviewGen || FileListView._hoverPreviewActiveEl !== itemEl) {
                        FileListView._clearImgElement(els.mediaImg);
                        return;
                    }
                    els.mediaImg.classList.remove('hidden');
                    els.mediaImg.classList.add('is-loaded');
                    if (els.thumbImg) {
                        els.thumbImg.classList.add('hidden');
                        els.thumbImg.classList.remove('is-loaded');
                    }
                    els.overlay.classList.remove('hidden');
                    els.overlay.classList.add('is-visible');
                };
                els.mediaImg.onerror = () => {
                    if (gen !== FileListView._hoverPreviewGen) return;
                    FileListView._clearImgElement(els.mediaImg);
                    if (!staticThumbUrl) {
                        FileListView._hideCenterHoverPreview();
                    }
                };
                els.mediaImg.src = animatedVideoUrl;
                if (els.mediaImg.complete && els.mediaImg.naturalWidth > 0 && typeof els.mediaImg.onload === 'function') {
                    els.mediaImg.onload();
                }
            }

            if (staticThumbUrl) {
                els.overlay.classList.remove('hidden');
                els.overlay.classList.add('is-visible');
            }
        };

        FileListView._hoverPreviewTimer = setTimeout(() => {
            FileListView._hoverPreviewTimer = null;
            if (gen !== FileListView._hoverPreviewGen || FileListView._hoverPreviewActiveEl !== itemEl) return;
            if (itemEl.isConnected === false || FileListView._hasBlockingOverlayOrDrag()) {
                FileListView._hideCenterHoverPreview();
                return;
            }

            const staticThumbUrl = FileListView._resolveCardThumbUrl(itemEl, item);
            if (!hasVideoPreview) {
                showOverlay(staticThumbUrl, null);
                return;
            }

            const api = typeof ApiService !== 'undefined' ? ApiService : null;
            if (!api || typeof api.getVideoPreviewUrl !== 'function') {
                showOverlay(staticThumbUrl, null);
                return;
            }

            if (typeof api.prewarmVideo === 'function') {
                const prewarmNow = Date.now();
                const lastPrewarmAt = FileListView._prewarmedVideoAt.get(item.id) || 0;
                if (prewarmNow - lastPrewarmAt >= 5000) {
                    FileListView._prewarmedVideoAt.set(item.id, prewarmNow);
                    try {
                        api.prewarmVideo(item.id);
                    } catch (e) {
                        // Ignore prewarm trigger failures; hover preview still works.
                    }
                }
            }

            const getUrl = () => {
                try {
                    return api.getVideoPreviewUrl(item.id, item.preview_msg_id);
                } catch (e) {
                    return null;
                }
            };

            const initialUrl = getUrl();
            if (!initialUrl && typeof api.getMediaServerInfo === 'function') {
                if (staticThumbUrl) showOverlay(staticThumbUrl, null);
                Promise.resolve(api.getMediaServerInfo())
                    .then(() => {
                        if (gen !== FileListView._hoverPreviewGen || FileListView._hoverPreviewActiveEl !== itemEl) return;
                        showOverlay(staticThumbUrl, getUrl());
                    })
                    .catch(() => {
                        if (gen === FileListView._hoverPreviewGen && !staticThumbUrl) {
                            FileListView._hideCenterHoverPreview();
                        }
                    });
            } else {
                showOverlay(staticThumbUrl, initialUrl);
            }
        }, FileListView.GRID_PREVIEW_HOVER_DELAY_MS);
    },

    _stopGridHoverPreview(itemEl) {
        if (FileListView._hoverPreviewActiveEl === itemEl) {
            FileListView._hideCenterHoverPreview();
        }
    },

    /** Stop the active grid hover preview and clear any pending debounce timer. */
    _stopGridVideoPreview(itemEl) {
        FileListView._stopGridHoverPreview(itemEl);
    },

    /** Stop all grid hover previews before re-rendering or virtual-scroll recycling. */
    _stopAllGridVideoPreviews() {
        FileListView._hideCenterHoverPreview();
    },

    /** Back-compat wrapper delegating to the centered hover preview overlay. */
    _startGridVideoPreview(itemEl, item) {
        FileListView._startGridHoverPreview(itemEl, item);
    },

    _getItemEntry(itemEl) {
        if (!itemEl || !itemEl.dataset) return null;
        const type = itemEl.dataset.type;
        const idStr = String(itemEl.dataset.id);
        const key = `${type}:${idStr}`;
        let entry = FileListView._itemMap.get(key);
        if (!entry && Array.isArray(FileListView._renderState?.list)) {
            entry = FileListView._renderState.list.find(
                (r) => r && r.item && String(r.item.id) === idStr && (r.isFolder ? 'folder' : 'file') === type
            );
            if (entry) FileListView._itemMap.set(key, entry);
        }
        return entry || null;
    },

    _getFilePreviewEventSpec(item) {
        if (!item || typeof item.name !== 'string' || !item.name) return null;
        const ext = item.name.includes('.')
            ? item.name.split('.').pop().toLowerCase()
            : item.name.toLowerCase();
        return [
            [FileListView.PREVIEW_EXTENSIONS.image, 'open-gallery', { id: item.id }],
            [FileListView.PREVIEW_EXTENSIONS.video, 'play-video', { id: item.id }],
            [FileListView.PREVIEW_EXTENSIONS.audio, 'play-audio', { id: item.id, name: item.name }],
            [FileListView.PREVIEW_EXTENSIONS.document, 'preview-document', { id: item.id }],
            [FileListView.PREVIEW_EXTENSIONS.text, 'preview-text', { id: item.id, name: item.name }],
        ].find(([exts]) => exts.includes(ext)) || null;
    },

    _ensureDelegatedListeners() {
        const bodyEl = FileListView.fileListBodyEl;
        if (!bodyEl || (bodyEl.dataset && bodyEl.dataset.delegatedBound === '1') || FileListView._delegatedBound) return;
        if (bodyEl.dataset) bodyEl.dataset.delegatedBound = '1';
        FileListView._delegatedBound = true;

        bodyEl.addEventListener('mousedown', (e) => {
            const itemEl = e.target.closest('.file-item');
            if (!itemEl) return;
            const entry = FileListView._getItemEntry(itemEl);
            const isLockedRoot = entry && entry.isFolder && UIManager.isSharedRoot(entry.item);
            if (isLockedRoot || itemEl.classList.contains('is-uploading')) return;
            itemEl.draggable = itemEl.classList.contains('selected');
        });

        bodyEl.addEventListener('mouseup', (e) => {
            const itemEl = e.target.closest('.file-item');
            if (itemEl) itemEl.draggable = false;
        });

        bodyEl.addEventListener('mouseover', (e) => {
            const target = e.target && typeof e.target.closest === 'function' ? e.target : null;
            const itemEl = target ? target.closest('.file-item.grid-item[data-hover-previewable="1"]') : null;
            if (!itemEl) return;
            if (e.relatedTarget && typeof itemEl.contains === 'function' && itemEl.contains(e.relatedTarget)) return;
            const entry = FileListView._getItemEntry(itemEl);
            if (!entry || entry.isFolder || !entry.item) return;
            FileListView._startGridHoverPreview(itemEl, entry.item);
        });

        bodyEl.addEventListener('mouseout', (e) => {
            const target = e.target && typeof e.target.closest === 'function' ? e.target : null;
            const itemEl = target ? target.closest('.file-item.grid-item[data-hover-previewable="1"]') : null;
            if (!itemEl) return;
            if (e.relatedTarget && typeof itemEl.contains === 'function' && itemEl.contains(e.relatedTarget)) return;
            FileListView._stopGridHoverPreview(itemEl);
        });

        bodyEl.addEventListener('contextmenu', () => FileListView._hideCenterHoverPreview());

        if (!FileListView._overlayDismissBound) {
            FileListView._overlayDismissBound = true;
            const containerEl = document.getElementById('file-list-container');
            if (containerEl && typeof containerEl.addEventListener === 'function') {
                containerEl.addEventListener('scroll', () => FileListView._hideCenterHoverPreview(), { passive: true });
                containerEl.addEventListener('wheel', () => FileListView._hideCenterHoverPreview(), { passive: true });
            }
            if (typeof window !== 'undefined' && typeof window.addEventListener === 'function') {
                window.addEventListener('blur', () => FileListView._hideCenterHoverPreview());
            }
        }

        bodyEl.addEventListener('dragstart', (e) => {
            FileListView._hideCenterHoverPreview();
            const itemEl = e.target.closest('.file-item');
            const entry = FileListView._getItemEntry(itemEl);
            const appState = FileListView._renderState.appState || (typeof AppState !== 'undefined' ? AppState : null);
            if (!itemEl || !entry || !appState) return;
            const { item, isFolder } = entry;
            const isLockedRoot = isFolder && UIManager.isSharedRoot(item);
            if (isLockedRoot || itemEl.classList.contains('is-uploading') || !itemEl.draggable) {
                e.preventDefault();
                return;
            }
            const isSelected = itemEl.classList.contains('selected');
            if (!isSelected) {
                document.querySelectorAll('.file-item.selected').forEach(el => el.classList.remove('selected'));
                appState.selectedItems.length = 0;
                itemEl.classList.add('selected');
                appState.selectedItems.push({ ...item, type: isFolder ? 'folder' : 'file' });
            }
            if (appState.selectedItems.some(i => i.type === 'folder' && UIManager.isSharedRoot(i))) {
                e.preventDefault();
                return;
            }
            appState.isDragging = true;
            appState.draggedItems = [...appState.selectedItems];
            const ghost = FileListView._createDragGhost(appState.draggedItems);
            document.body.appendChild(ghost);
            if (e.dataTransfer) {
                e.dataTransfer.setDragImage(ghost, 0, 0);
                e.dataTransfer.effectAllowed = 'move';
                e.dataTransfer.setData('text/plain', JSON.stringify(appState.draggedItems.map(i => i.id)));
            }
            setTimeout(() => ghost.parentNode && ghost.parentNode.removeChild(ghost), 0);
            requestAnimationFrame(() => {
                document.querySelectorAll('.file-item.selected').forEach(el => el.classList.add('dragging'));
            });
        });

        bodyEl.addEventListener('dragend', (e) => {
            const itemEl = e.target.closest('.file-item');
            if (itemEl) itemEl.draggable = false;
            const appState = FileListView._renderState.appState || (typeof AppState !== 'undefined' ? AppState : null);
            if (appState) {
                appState.isDragging = false;
                appState.draggedItems = [];
            }
            document.querySelectorAll('.file-item.dragging').forEach(el => el.classList.remove('dragging'));
            if (FileListView._virtualScroll.activeDropEl) {
                FileListView._virtualScroll.activeDropEl.classList.remove('drop-target');
                FileListView._virtualScroll.activeDropEl = null;
            }
        });

        bodyEl.addEventListener('dragover', (e) => {
            const appState = FileListView._renderState.appState || (typeof AppState !== 'undefined' ? AppState : null);
            if (!appState || !appState.isDragging) return;
            const folderEl = e.target.closest('.file-item[data-type="folder"]');
            if (!folderEl) return;
            const targetId = Number(folderEl.dataset.id);
            const isValid = typeof ActionController !== 'undefined' && ActionController.isValidMove(appState.draggedItems, targetId);
            if (!isValid) {
                if (e.dataTransfer) e.dataTransfer.dropEffect = 'none';
                return;
            }
            e.preventDefault();
            e.stopPropagation();
            if (e.dataTransfer) e.dataTransfer.dropEffect = 'move';
            if (FileListView._virtualScroll.activeDropEl && FileListView._virtualScroll.activeDropEl !== folderEl) {
                FileListView._virtualScroll.activeDropEl.classList.remove('drop-target');
            }
            folderEl.classList.add('drop-target');
            FileListView._virtualScroll.activeDropEl = folderEl;
        });

        bodyEl.addEventListener('dragleave', (e) => {
            const folderEl = e.target.closest('.file-item[data-type="folder"]');
            if (!folderEl) return;
            if (!e.relatedTarget || !folderEl.contains(e.relatedTarget)) {
                folderEl.classList.remove('drop-target');
                if (FileListView._virtualScroll.activeDropEl === folderEl) {
                    FileListView._virtualScroll.activeDropEl = null;
                }
            }
        });

        bodyEl.addEventListener('drop', (e) => {
            const folderEl = e.target.closest('.file-item[data-type="folder"]');
            if (!folderEl) return;
            e.preventDefault();
            e.stopPropagation();
            folderEl.classList.remove('drop-target');
            if (FileListView._virtualScroll.activeDropEl === folderEl) {
                FileListView._virtualScroll.activeDropEl = null;
            }
            const appState = FileListView._renderState.appState || (typeof AppState !== 'undefined' ? AppState : null);
            if (appState && appState.isDragging && typeof ActionController !== 'undefined') {
                ActionController.executeMove(appState.draggedItems, Number(folderEl.dataset.id));
            }
        });

        bodyEl.addEventListener('click', (e) => {
            const itemEl = e.target.closest('.file-item');
            if (!itemEl) return;
            const entry = FileListView._getItemEntry(itemEl);
            if (!entry) return;
            const { item, isFolder } = entry;
            const itemDetail = { ...item, type: isFolder ? 'folder' : 'file' };

            const addPlBtn = e.target.closest('.add-playlist-btn');
            if (addPlBtn) {
                e.stopPropagation();
                itemEl.dispatchEvent(new CustomEvent('item-add-playlist', {
                    detail: { ids: [item.id], names: [item.name] },
                    bubbles: true
                }));
                return;
            }
            if (e.target.closest('.rename-btn')) {
                e.stopPropagation();
                itemEl.dispatchEvent(new CustomEvent('item-rename', { detail: itemDetail, bubbles: true }));
                return;
            }
            if (e.target.closest('.download-btn')) {
                e.stopPropagation();
                itemEl.dispatchEvent(new CustomEvent('item-download', { detail: itemDetail, bubbles: true }));
                return;
            }
            if (e.target.closest('.delete-btn')) {
                e.stopPropagation();
                itemEl.dispatchEvent(new CustomEvent('item-delete', { detail: itemDetail, bubbles: true }));
                return;
            }

            if (isFolder && UIManager.isSharedRoot(item)) {
                itemEl.dispatchEvent(new CustomEvent('folder-dblclick', { detail: { id: item.id }, bubbles: true }));
                return;
            }

            const appState = FileListView._renderState.appState || (typeof AppState !== 'undefined' ? AppState : null);
            if (appState && typeof FileListHandler !== 'undefined' && typeof FileListHandler._handleItemSelectionClick === 'function') {
                FileListHandler._handleItemSelectionClick(e, itemEl, item, isFolder ? 'folder' : 'file', appState);
            }
        });

        bodyEl.addEventListener('dblclick', (e) => {
            if (e.target.closest('button')) return;
            const itemEl = e.target.closest('.file-item');
            if (!itemEl || itemEl.dataset.dblclickBound === '1') return;
            const entry = FileListView._getItemEntry(itemEl);
            if (!entry) return;
            const { item, isFolder } = entry;

            if (isFolder) {
                if (!UIManager.isSharedRoot(item)) {
                    itemEl.dispatchEvent(new CustomEvent('folder-dblclick', { detail: { id: item.id }, bubbles: true }));
                }
                return;
            }
            if (item.isUploading || itemEl.classList.contains('is-uploading')) return;
            const eventSpec = FileListView._getFilePreviewEventSpec(item);
            if (eventSpec) {
                itemEl.dispatchEvent(new CustomEvent(eventSpec[1], { detail: eventSpec[2], bubbles: true }));
            } else {
                itemEl.dispatchEvent(new CustomEvent('open-item-details', { detail: { ...item, type: 'file' }, bubbles: true }));
            }
        });
    },

    _ensureVirtualScrollListeners() {
        const vs = FileListView._virtualScroll;
        if (vs.bound) return;
        const container = document.getElementById('file-list-container');
        if (!container) return;
        vs.bound = true;

        const scheduleWindow = () => {
            if (!vs.active || vs.rafId) return;
            vs.rafId = requestAnimationFrame(() => {
                vs.rafId = 0;
                if (vs.active) FileListView._renderVirtualWindow(false);
            });
        };

        container.addEventListener('scroll', scheduleWindow, { passive: true });
        if (typeof ResizeObserver !== 'undefined') {
            vs.resizeObserver = new ResizeObserver(() => {
                vs.measuredMode = null;
                if (vs.active) FileListView._renderVirtualWindow(true);
            });
            vs.resizeObserver.observe(container);
        }
    },

    _renderVirtualWindow(force = false) {
        const state = FileListView._renderState;
        const vs = FileListView._virtualScroll;
        const bodyEl = FileListView.fileListBodyEl;
        const container = document.getElementById('file-list-container');
        if (!bodyEl || !container || !vs.active) return;

        const total = state.list.length;
        if (total === 0) {
            FileListView._stopAllGridVideoPreviews();
            bodyEl.innerHTML = '';
            return;
        }

        const isGrid = Boolean(state.isGrid);
        const viewportHeight = container.clientHeight || 600;
        const scrollTop = container.scrollTop || 0;
        let cols = 1;
        let rowHeight = vs.rowHeight || 52;
        if (isGrid) {
            const containerWidth = bodyEl.clientWidth || container.clientWidth || 800;
            cols = Math.max(1, Math.floor((containerWidth + 12) / (vs.gridItemWidth || 164)));
            rowHeight = vs.gridRowHeight || 174;
        }

        const totalRows = Math.ceil(total / cols);
        const overscanRows = 5;
        const startRow = Math.max(0, Math.floor(scrollTop / rowHeight) - overscanRows);
        const visibleRows = Math.max(1, Math.ceil(viewportHeight / rowHeight)) + overscanRows * 2;
        const endRow = Math.min(totalRows, startRow + visibleRows);
        const startIdx = startRow * cols;
        const endIdx = Math.min(total, endRow * cols);

        if (!force && startIdx === vs.startIdx && endIdx === vs.endIdx) {
            return;
        }
        vs.startIdx = startIdx;
        vs.endIdx = endIdx;
        state.index = endIdx;

        const topSpacerPx = startRow * rowHeight;
        const bottomSpacerPx = Math.max(0, (totalRows - endRow) * rowHeight);
        const fragment = document.createDocumentFragment();

        const topSpacer = document.createElement('div');
        topSpacer.className = 'virtual-spacer-top';
        topSpacer.style.height = `${topSpacerPx}px`;
        if (isGrid) topSpacer.style.gridColumn = '1 / -1';
        fragment.appendChild(topSpacer);

        const createFn = isGrid ? FileListView._createGridItemElement.bind(FileListView) : FileListView._createItemElement.bind(FileListView);
        const appState = state.appState;
        const hasFolderThumbCache = Boolean(
            appState &&
            appState.currentThumbnails &&
            appState.currentThumbnailsFolderId === appState.currentFolderId
        );
        const selectedKeys = new Set(
            ((appState && appState.selectedItems) || []).map((i) => `${i.type}:${i.id}`)
        );

        let firstRenderedEl = null;
        for (let i = startIdx; i < endIdx; i++) {
            const data = state.list[i];
            const el = createFn(data.item, data.isFolder, appState);
            const itemKey = `${data.isFolder ? 'folder' : 'file'}:${data.item.id}`;
            if (selectedKeys.has(itemKey)) {
                el.classList.add('selected');
            }
            if (!data.isFolder && hasFolderThumbCache && typeof FileListHandler !== 'undefined' && typeof FileListHandler._applyThumbnailToElement === 'function') {
                const cachedThumb = appState.currentThumbnails[data.item.id];
                if (cachedThumb) {
                    FileListHandler._applyThumbnailToElement(el, cachedThumb);
                }
            }
            if (!firstRenderedEl) firstRenderedEl = el;
            fragment.appendChild(el);
        }

        const bottomSpacer = document.createElement('div');
        bottomSpacer.className = 'virtual-spacer-bottom';
        bottomSpacer.style.height = `${bottomSpacerPx}px`;
        if (isGrid) bottomSpacer.style.gridColumn = '1 / -1';
        fragment.appendChild(bottomSpacer);

        FileListView._stopAllGridVideoPreviews();
        bodyEl.innerHTML = '';
        bodyEl.appendChild(fragment);

        const modeKey = isGrid ? 'grid' : 'list';
        if (firstRenderedEl && vs.measuredMode !== modeKey && firstRenderedEl.offsetHeight > 0) {
            if (isGrid) {
                vs.gridRowHeight = firstRenderedEl.offsetHeight + 12;
                if (firstRenderedEl.offsetWidth > 0) vs.gridItemWidth = firstRenderedEl.offsetWidth + 12;
            } else {
                vs.rowHeight = firstRenderedEl.offsetHeight;
            }
            vs.measuredMode = modeKey;
        }
    },

    /** No-op compatibility hook: container delegation on fileListBodyEl handles item drag/drop. */
    _bindItemDragEvents() {},

    /** Bind lightweight double-click fallback for detached item elements while attached items prefer container delegation. */
    _bindItemDoubleClick(itemEl, item, isFolder) {
        if (!itemEl) return;
        itemEl.dataset.dblclickBound = '1';
        if (isFolder) {
            const eventName = UIManager.isSharedRoot(item) ? 'click' : 'dblclick';
            itemEl.addEventListener(eventName, () => {
                itemEl.dispatchEvent(new CustomEvent('folder-dblclick', { detail: { id: item.id }, bubbles: true }));
            });
            return;
        }
        const eventSpec = FileListView._getFilePreviewEventSpec(item);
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
        const folderBytes = folders.reduce((acc, f) => acc + Number(f.raw_size || 0), 0);
        const fileBytes = files.reduce((acc, f) => acc + Number(f.raw_size || 0), 0);
        const totalBytes = folderBytes + fileBytes;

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
                const selBytes = selected.reduce((acc, item) => acc + Number(item.raw_size || 0), 0);
                selectionEl.textContent = window.t('ux.status_selected')
                    .replace('{count}', String(selected.length))
                    .replace('{size}', UIManager.formatBytes(selBytes));
            }
        }
    },

    renderLoadingSkeleton(isGrid = false) {
        if (!FileListView.fileListBodyEl) return;
        FileListView._stopAllGridVideoPreviews();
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
            if (FileListView.ftRenameBtn) {
                const canBatch = typeof ActionController !== 'undefined'
                    && typeof ActionController.canBatchRename === 'function'
                    && ActionController.canBatchRename(AppState.selectedItems, AppState);
                FileListView.ftRenameBtn.disabled = !(((count === 1) && !hasSharedZoneItem) || canBatch);
                const tipKey = count >= 2 ? 'menu.batch_rename' : 'menu.rename';
                FileListView.ftRenameBtn.setAttribute('data-i18n-tooltip', tipKey);
                if (typeof window.t === 'function') {
                    FileListView.ftRenameBtn.setAttribute('data-tooltip', window.t(tipKey));
                }
            }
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
        FileListView._stopAllGridVideoPreviews();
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

        // Prepare render list and lookup map for delegated event handling
        FileListView._ensureDelegatedListeners();
        FileListView._itemMap.clear();
        const renderList = [];
        contents.folders.forEach(f => {
            const entry = { item: f, isFolder: true };
            renderList.push(entry);
            FileListView._itemMap.set(`folder:${f.id}`, entry);
        });
        contents.files.forEach(f => {
            const entry = { item: f, isFolder: false };
            renderList.push(entry);
            FileListView._itemMap.set(`file:${f.id}`, entry);
        });

        FileListView._renderState.list = renderList;
        FileListView._renderState.index = 0;
        FileListView._renderState.appState = AppState;
        FileListView._renderState.isGrid = isGrid;
        FileListView._virtualScroll.active = renderList.length > FileListView.VIRTUAL_SCROLL_THRESHOLD;
        FileListView._virtualScroll.startIdx = -1;
        FileListView._virtualScroll.endIdx = -1;

        if (renderList.length === 0) {
            FileListView._renderEmptyState(AppState);
        } else if (FileListView._virtualScroll.active) {
            FileListView._ensureVirtualScrollListeners();
            FileListView._renderVirtualWindow(true);
        } else {
            FileListView._renderNextChunk();
        }
        FileListView.updateStatusBar(AppState);

        if (contents.files.length > 0) {
            FileListHandler.loadThumbnails(AppState.currentFolderId);
        }
    },

    _renderNextChunk() {
        FileListView._ensureDelegatedListeners();
        const state = FileListView._renderState;
        if (FileListView._virtualScroll.active) {
            FileListView._renderVirtualWindow(false);
            return;
        }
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
            if (data && data.item) {
                FileListView._itemMap.set(`${data.isFolder ? 'folder' : 'file'}:${data.item.id}`, data);
            }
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
        FileListView._bindItemDoubleClick(itemEl, item, isFolder);

        const iconClass = isFolder ? 'fas fa-folder folder-icon' : UIManager.getFileTypeIcon(item.name);
        const tileClass = typeof UIManager.getFileTileClass === 'function'
            ? UIManager.getFileTileClass(item.name, isFolder)
            : (isFolder ? 'tile-folder' : 'tile-default');
        const tileHtml = isFolder
            ? UIManager.getFolderIconTileHtml(item, 'grid')
            : `<div class="icon-tile ${tileClass}"><i class="${iconClass} grid-thumb-icon"></i></div>`;

        const fwdBadgeHtml = (!isFolder && Boolean(item.forward_key))
            ? `<span class="tg-forward-badge" data-i18n="files.tg_forward_badge" title="${UIManager.escapeHtml(window.t('files.tg_forward_notice_desc'))}"><i class="fab fa-telegram-plane"></i> ${UIManager.escapeHtml(window.t('files.tg_forward_badge'))}</span>`
            : '';
        const hasVideoPreview = !isFolder && Boolean(item.preview_msg_id) && FileListView.isVideoFile(item.name);
        const isHoverPreviewable = !isFolder && (FileListView.isImageFile(item.name) || FileListView.isVideoFile(item.name));
        if (hasVideoPreview) {
            itemEl.dataset.hasVideoPreview = '1';
            if (typeof itemEl.setAttribute === 'function') {
                itemEl.setAttribute('data-has-video-preview', '1');
            }
        }
        if (isHoverPreviewable) {
            itemEl.dataset.hoverPreviewable = '1';
            if (typeof itemEl.setAttribute === 'function') {
                itemEl.setAttribute('data-hover-previewable', '1');
            }
        }
        itemEl.innerHTML = `
            <div class="grid-thumb-container">
                ${tileHtml}
                <img class="grid-thumb-img hidden" draggable="false" />
                ${fwdBadgeHtml}
            </div>
            <div class="grid-name" data-tooltip="${UIManager.escapeHtml(displayName)}" data-tooltip-truncated="true">${UIManager.escapeHtml(displayName)}</div>
        `;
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
        const dateCellText = isSharedRootItem ? '' : UIManager.escapeHtml(item.modif_date || '');
        const typeCellText = isSharedRootItem ? '' : UIManager.escapeHtml(UIManager.getFileTypeDescription(displayName, isFolder));
        const sizeCellText = isSharedRootItem ? '' : UIManager.escapeHtml(item.size || '');

        const fwdBadgeHtml = (!isFolder && Boolean(item.forward_key))
            ? `<span class="tg-forward-badge" data-i18n="files.tg_forward_badge" title="${UIManager.escapeHtml(window.t('files.tg_forward_notice_desc'))}"><i class="fab fa-telegram-plane"></i> ${UIManager.escapeHtml(window.t('files.tg_forward_badge'))}</span>`
            : '';
        itemEl.innerHTML = `
            <div class="col file-item-col name">
                <div class="name-col-main">
                    ${tileHtml}
                    <div class="name-and-path">
                        <div class="name-wrapper">${nameHtml}${fwdBadgeHtml}</div>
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
