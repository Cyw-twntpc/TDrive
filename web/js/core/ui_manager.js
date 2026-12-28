const UIManager = {
    escapeHtml(text) {
        if (!text) return '';
        return String(text)
            .replace(/&/g, '&amp;')
            .replace(/</g, '&lt;')
            .replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;')
            .replace(/'/g, '&#39;');
    },

    startProgress() {
        document.getElementById('global-progress-bar')?.classList.add('visible');
    },

    stopProgress() {
        document.getElementById('global-progress-bar')?.classList.remove('visible');
    },

    setInteractionLock(isLocked) {
        document.getElementById('interaction-lock-overlay')?.classList.toggle('visible', isLocked);
    },

    isSharedRoot(folder) {
        return Boolean(folder && folder.folder_type === 'shared_root');
    },

    isSharedImport(folder) {
        return Boolean(folder && folder.folder_type === 'shared_import');
    },

    isInsideSharedZone(folderId, folderMap) {
        if (!folderId || !folderMap) return false;
        let currentId = Number(folderId);
        let depth = 0;
        while (currentId && depth < 100) {
            const folder = folderMap.get(currentId);
            if (!folder) break;
            if (UIManager.isSharedRoot(folder)) return true;
            currentId = folder.parent_id;
            depth++;
        }
        return false;
    },

    getFolderDisplayName(folder) {
        if (!folder) return '';
        if (UIManager.isSharedRoot(folder)) {
            const translated = typeof window.t === 'function' ? window.t('share.imported_folder_name') : '';
            return (translated && translated !== 'share.imported_folder_name') ? translated : 'Imported Shares';
        }
        return folder.name || '';
    },

    sanitizeBase64Image(val) {
        if (typeof val !== 'string') return '';
        const cleaned = val.trim();
        if (!cleaned || cleaned.length > 350000) return '';
        return /^[A-Za-z0-9+/]+=*$/.test(cleaned) ? cleaned : '';
    },

    getFolderIconTileHtml(folder, variant = 'list') {
        const iconSizeClass = variant === 'grid' ? 'grid-thumb-icon' : 'list-thumb-icon';
        if (UIManager.isSharedRoot(folder)) {
            return `<div class="icon-tile tile-shared-root"><i class="fas fa-inbox ${iconSizeClass}"></i></div>`;
        }
        if (UIManager.isSharedImport(folder)) {
            const safeAvatar = UIManager.sanitizeBase64Image(folder && folder.icon_data);
            if (safeAvatar) {
                return `<div class="icon-tile tile-shared-import shared-avatar-tile"><img class="shared-avatar-img" src="data:image/jpeg;base64,${safeAvatar}" alt="Sharer" draggable="false" /><span class="shared-avatar-badge"><i class="fas fa-share-alt"></i></span></div>`;
            }
            return `<div class="icon-tile tile-shared-import"><i class="fas fa-user-circle ${iconSizeClass}"></i></div>`;
        }
        return `<div class="icon-tile tile-folder"><i class="fas fa-folder folder-icon ${iconSizeClass}"></i></div>`;
    },

    updateSidebarWriteState(appState) {
        const inShared = UIManager.isInsideSharedZone(appState?.currentFolderId, appState?.folderMap);
        const writeBtnIds = ['new-upload-file-btn', 'new-upload-folder-btn', 'new-create-folder-btn'];
        const blockedTip = typeof window.t === 'function' ? window.t('share.write_blocked_in_shared') : '';
        writeBtnIds.forEach(id => {
            const el = document.getElementById(id);
            if (!el) return;
            el.classList.toggle('disabled', inShared);
            if (inShared && blockedTip) {
                el.setAttribute('data-tooltip', blockedTip);
            } else {
                el.removeAttribute('data-tooltip');
            }
        });
    },
    
    getFileTileClass(fileName, isFolder = false) {
        if (isFolder) return 'tile-folder';
        if (!fileName || !fileName.includes('.')) return 'tile-default';
        const extension = fileName.split('.').pop().toLowerCase();
        switch (extension) {
            case 'jpg': case 'jpeg': case 'png': case 'gif': case 'webp':
                return 'tile-image';
            case 'mp4': case 'mkv': case 'avi': case 'mov': case 'wmv': case 'flv': case 'webm': case 'm4v': case 'ts': case 'mts': case 'm2ts':
                return 'tile-video';
            case 'mp3': case 'wav': case 'flac': case 'ogg': case 'opus': case 'm4a': case 'wma': case 'aac':
                return 'tile-audio';
            case 'pdf':
                return 'tile-pdf';
            case 'doc': case 'docx': case 'odt': case 'txt': case 'md':
                return 'tile-doc';
            case 'xls': case 'xlsx': case 'ods': case 'csv':
                return 'tile-sheet';
            case 'ppt': case 'pptx': case 'odp':
                return 'tile-doc';
            case 'zip': case 'rar': case '7z': case 'tar': case 'gz':
                return 'tile-archive';
            case 'py': case 'js': case 'ts': case 'html': case 'css': case 'json': case 'xml': case 'yaml': case 'yml': case 'sql': case 'sh':
                return 'tile-code';
            default:
                return 'tile-default';
        }
    },

    getFileTypeIcon(fileName) {
        if (!fileName || typeof fileName !== 'string' || !fileName.includes('.')) return 'fa-solid fa-file';
        const extension = fileName.split('.').pop().toLowerCase();
        switch (extension) {
            case 'txt': case 'md': return 'fa-solid fa-file-lines';
            case 'pdf': return 'fa-solid fa-file-pdf';
            case 'doc': case 'docx': return 'fa-solid fa-file-word';
            case 'xls': case 'xlsx': return 'fa-solid fa-file-excel';
            case 'ppt': case 'pptx': return 'fa-solid fa-file-powerpoint';
            case 'zip': case 'rar': case '7z': case 'tar': return 'fa-solid fa-file-zipper';
            case 'jpg': case 'jpeg': case 'png': case 'gif': return 'fa-solid fa-file-image';
            case 'mp3': case 'wav': case 'flac': case 'ogg': case 'opus': case 'm4a': case 'wma': case 'aac':
                return 'fa-solid fa-file-audio';
            case 'mp4': case 'mov': case 'avi': return 'fa-solid fa-file-video';
            case 'py': case 'js': case 'html': case 'css': case 'json': return 'fa-solid fa-file-code';
            default: return 'fa-solid fa-file';
        }
    },
    
    formatBytes(bytes) {
        if (typeof bytes !== 'number' || isNaN(bytes) || bytes <= 0) return '0 B';
        
        const k = 1024;
        const sizes = ['B', 'KB', 'MB', 'GB', 'TB'];
        
        const i = Math.floor(Math.log(bytes) / Math.log(k));
        const index = Math.max(0, Math.min(i, sizes.length - 1));
        
        return parseFloat((bytes / Math.pow(k, index)).toFixed(1)) + ' ' + sizes[index];
    },

    getFileTypeDescription(fileName, isFolder) {
        if (isFolder) return window.t('file_list.type_folder');
        const extension = fileName.split('.').pop().toLowerCase();
        if (!fileName.includes('.')) return window.t('file_list.type_file');
        switch (extension) {
            case 'txt': return window.t('file_list.type_txt');
            case 'md': return window.t('file_list.type_md');
            case 'pdf': return window.t('file_list.type_pdf');
            case 'doc': case 'docx': return window.t('file_list.type_doc');
            case 'xls': case 'xlsx': return window.t('file_list.type_xls');
            case 'ppt': case 'pptx': return window.t('file_list.type_ppt');
            case 'zip': case 'rar': case '7z': case 'tar': return (extension.toUpperCase() + ' ' + window.t('file_list.type_zip'));
            case 'jpg': case 'jpeg': return window.t('file_list.type_jpg');
            case 'png': return window.t('file_list.type_png');
            case 'gif': return window.t('file_list.type_gif');
            case 'mp3': case 'wav': case 'flac': case 'ogg': case 'opus': case 'm4a': case 'wma': case 'aac':
                return (extension.toUpperCase() + ' ' + window.t('file_list.type_audio'));
            case 'mp4': case 'mov': case 'avi': case 'mkv': return (extension.toUpperCase() + ' ' + window.t('file_list.type_video'));
            case 'py': return window.t('file_list.type_py');
            case 'js': return window.t('file_list.type_js');
            case 'html': return window.t('file_list.type_html');
            case 'css': return window.t('file_list.type_css');
            case 'json': return window.t('file_list.type_json');
            case 'exe': return window.t('file_list.type_exe');
            default: return (extension.toUpperCase() + ' ' + window.t('file_list.type_unknown'));
        }
    },

    toggleModal(modalId, show) {
        document.getElementById(modalId)?.classList.toggle('hidden', !show);
    },

    /**
     * Bind drag-safe backdrop click-to-close on a modal overlay.
     * Ignores clicks that started on inner modal content (e.g. text selection dragging out).
     * Still supports synthetic click events dispatched directly on modalEl.
     * @returns {Function} Cleanup function to remove attached listeners.
     */
    bindBackdropClose(modalEl, onClose, options = {}) {
        if (!modalEl || typeof onClose !== 'function' || typeof modalEl.addEventListener !== 'function') {
            return () => {};
        }
        let mouseDownTarget = null;
        const onMouseDown = (e) => {
            mouseDownTarget = e.target;
        };
        const onClick = (e) => {
            const canClose = typeof options.canClose === 'function' ? options.canClose() : true;
            const startedOnBackdrop = mouseDownTarget === null || mouseDownTarget === modalEl;
            mouseDownTarget = null;
            if (!canClose) return;
            if (e.target === modalEl && startedOnBackdrop) {
                if (options.stopPropagation && typeof e.stopPropagation === 'function') {
                    e.stopPropagation();
                }
                onClose(e);
            }
        };
        modalEl.addEventListener('mousedown', onMouseDown);
        modalEl.addEventListener('click', onClick);
        return () => {
            modalEl.removeEventListener('mousedown', onMouseDown);
            modalEl.removeEventListener('click', onClick);
        };
    },

    updateUserAvatar(AppState) {
        const userBtn = document.getElementById('user-btn');
        if (!userBtn) return;
        userBtn.textContent = '';
        if (typeof AppState.userAvatar === 'string' && AppState.userAvatar.startsWith('data:image/')) {
            const img = document.createElement('img');
            img.src = AppState.userAvatar;
            img.alt = 'User Avatar';
            userBtn.appendChild(img);
        } else {
            const icon = document.createElement('i');
            icon.className = 'fas fa-user-circle';
            userBtn.appendChild(icon);
        }
    },

    populateUserInfoPopover(AppState) {
        const contentEl = document.getElementById('user-info-content');
        if (AppState.userInfo) {
            const { name, phone, username } = AppState.userInfo;
            contentEl.innerHTML = `<p><strong data-i18n="dialog.info_name">${window.t('dialog.info_name')}</strong> <span>${UIManager.escapeHtml(name)}</span></p>
                                   <p><strong data-i18n="dialog.info_phone">${window.t('dialog.info_phone')}</strong> <span>${UIManager.escapeHtml(phone)}</span></p>
                                   <p><strong data-i18n="dialog.info_username">${window.t('dialog.info_username')}</strong> <span>${UIManager.escapeHtml(username)}</span></p>`;
        } else {
            contentEl.innerHTML = `<div data-i18n="file_list.loading">${window.t('file_list.loading')}</div>`;
        }
    },

    setupPopovers() {
        document.querySelectorAll('[data-popover]').forEach(btn => {
            btn.addEventListener('click', (e) => {
                e.stopPropagation();
                const popoverId = btn.dataset.popover;
                const targetPopover = document.getElementById(popoverId);
                
                const isVisible = !targetPopover.classList.contains('hidden');
                document.querySelectorAll('.popover').forEach(p => p.classList.add('hidden'));
                if (!isVisible) {
                    targetPopover.classList.remove('hidden');
                }
            });
        });

        document.addEventListener('click', (e) => {
            const target = e.target;
            if (target && typeof target.closest === 'function') {
                if (
                    target.closest('.popover')
                    || target.closest('[data-popover]')
                    || target.closest('.modal-overlay')
                ) {
                    return;
                }
            }
            if (target && target.isConnected === false) {
                return;
            }
            if (typeof document.querySelector === 'function' && document.querySelector('.modal-overlay:not(.hidden)')) {
                return;
            }
            document.querySelectorAll('.popover').forEach(p => p.classList.add('hidden'));
        });

        document.getElementById('settings-close-btn')?.addEventListener('click', () => {
            document.getElementById('settings-popover')?.classList.add('hidden');
        });
    },

    handleBackendError(response, options = null) {
        const resp = response || {};
        let title = window.t('dialog.err_title');
        let message = '';

        if (typeof resp.message === 'string' && resp.message.length > 0) {
            message = resp.message;
        } else if (resp.error_code) {
            const errKey = 'errors.' + resp.error_code;
            const translated = window.t(errKey);
            message = (translated && translated !== errKey) ? translated : window.t('dialog.err_internal');
        } else {
            message = window.t('dialog.err_internal');
        }

        switch (resp.error_code) {
            case 'ITEM_ALREADY_EXISTS':
                title = window.t('dialog.err_op_failed');
                break;
            case 'PATH_NOT_FOUND':
                title = window.t('dialog.err_item_not_found');
                break;
            case 'CONNECTION_FAILED':
                title = window.t('dialog.err_conn');
                if (!resp.message) {
                    message = window.t('dialog.err_conn_msg');
                }
                break;
            case 'FLOOD_WAIT_ERROR':
                title = window.t('dialog.err_too_frequent');
                break;
            case 'INVALID_OPERATION':
                title = window.t('dialog.err_invalid_op');
                break;
            case 'INTERNAL_ERROR':
                title = window.t('dialog.err_sys');
                break;
        }
        const showOptions = (options && options.allowHtml === true) ? { allowHtml: true } : null;
        UIModals.showAlert(title, message, 'btn-primary', null, showOptions);
    },

    _isOffline: false,
    _cloudPages: new Set(['files', 'trash', 'shared', 'telegram']),

    syncConnectionOverlayForPage(pageId) {
        const activePage = pageId || (typeof AppState !== 'undefined' && AppState.currentPage) || 'files';
        const shouldShield = Boolean(this._isOffline && this._cloudPages.has(activePage));
        this.toggleModal('connection-lost-overlay', shouldShield);
        const banner = document.getElementById('transfer-offline-banner');
        if (banner) {
            banner.classList.toggle('hidden', !this._isOffline);
        }
    },

    handleConnectionStatus(status) {
        if (status === 'bot_limit_reached') {
            if (!this._botLimitNotified) {
                this._botLimitNotified = true;
                if (typeof UIModals !== 'undefined') {
                    UIModals.showAlert(window.t('dialog.bot_limit_title'), window.t('dialog.bot_limit_msg'), 'btn-primary');
                }
            }
            return;
        }
        this._isOffline = (status === 'lost');
        if (document.body && document.body.classList) {
            document.body.classList.toggle('is-offline', this._isOffline);
        }
        this.syncConnectionOverlayForPage();
    }
};
