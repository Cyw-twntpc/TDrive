/**
 * @fileoverview Global external file drag-and-drop overlay and bridge drop listener.
 */
let _lastExternalDropOverlayKey = null;
function updateExternalDropOverlay(active) {
    const overlay = document.getElementById('external-drop-overlay');
    if (!overlay) return;
    const isBlockedByInternalDrag = !active || (typeof AppState !== 'undefined' && AppState.isDragging);
    if (isBlockedByInternalDrag) {
        if (_lastExternalDropOverlayKey === 'hidden') return;
        _lastExternalDropOverlayKey = 'hidden';
        overlay.classList.add('hidden');
        overlay.classList.remove('is-blocked');
        return;
    }

    const inSharedZone = typeof AppState !== 'undefined'
        && UIManager.isInsideSharedZone(AppState.currentFolderId, AppState.folderMap);
    const currFolderId = typeof AppState !== 'undefined' ? AppState.currentFolderId : null;
    const stateKey = `visible:${Boolean(inSharedZone)}:${currFolderId}`;
    if (_lastExternalDropOverlayKey === stateKey) return;
    _lastExternalDropOverlayKey = stateKey;

    const titleEl = document.getElementById('external-drop-title');
    const subEl = document.getElementById('external-drop-sub');
    const iconEl = document.getElementById('external-drop-icon-i');

    overlay.classList.toggle('is-blocked', Boolean(inSharedZone));
    if (inSharedZone) {
        if (iconEl) iconEl.className = 'fas fa-ban';
        if (titleEl) titleEl.textContent = window.t('ux.drop_blocked_title');
        if (subEl) subEl.textContent = window.t('ux.drop_blocked_sub');
    } else {
        const currFolder = typeof AppState !== 'undefined' ? AppState.folderMap.get(AppState.currentFolderId) : null;
        const folderName = currFolder ? UIManager.getFolderDisplayName(currFolder) : 'TDrive';
        if (iconEl) iconEl.className = 'fas fa-cloud-upload-alt';
        if (titleEl) titleEl.textContent = window.t('ux.drop_upload_title').replace('{folder}', folderName);
        if (subEl) subEl.textContent = window.t('ux.drop_upload_sub');
    }
    overlay.classList.remove('hidden');
}
window.updateExternalDropOverlay = updateExternalDropOverlay;

function setupGlobalDragAndDrop() {
    const dropZone = document.body;
    let domDragDepth = 0;

    const hasExternalFiles = (e) => {
        if (typeof AppState !== 'undefined' && AppState.isDragging) return false;
        const types = e?.dataTransfer?.types;
        return Boolean(types && Array.from(types).includes('Files'));
    };

    dropZone.addEventListener('dragenter', (e) => {
        if (!hasExternalFiles(e)) return;
        e.preventDefault();
        domDragDepth += 1;
        updateExternalDropOverlay(true);
    });

    dropZone.addEventListener('dragover', (e) => {
        if (hasExternalFiles(e)) {
            updateExternalDropOverlay(true);
        }
        e.preventDefault();
        e.stopPropagation();
    });

    dropZone.addEventListener('dragleave', (e) => {
        if (hasExternalFiles(e)) {
            domDragDepth = Math.max(0, domDragDepth - 1);
            if (domDragDepth === 0) updateExternalDropOverlay(false);
        }
        e.preventDefault();
        e.stopPropagation();
    });

    dropZone.addEventListener('drop', (e) => {
        domDragDepth = 0;
        updateExternalDropOverlay(false);
        if (typeof AppState !== 'undefined' && AppState.isDragging) return;
        e.preventDefault();
        e.stopPropagation();

        if (e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files.length > 0) {
            const localPaths = Array.from(e.dataTransfer.files)
                .map(file => file.path)
                .filter(path => typeof path === 'string' && path.length > 0);
            if (localPaths.length > 0) {
                ActionController.handleExternalPathsDrop(localPaths);
            }
        }
    });

    const bindExternalDropSignal = () => {
        if (window._tdriveExternalDropBound) return;
        const bridge = window.tdrive_bridge;
        if (bridge && bridge.external_paths_dropped && typeof bridge.external_paths_dropped.connect === 'function') {
            window._tdriveExternalDropBound = true;
            bridge.external_paths_dropped.connect((pathsJson) => {
                domDragDepth = 0;
                updateExternalDropOverlay(false);
                try {
                    const parsed = typeof pathsJson === 'string' ? JSON.parse(pathsJson) : pathsJson;
                    ActionController.handleExternalPathsDrop(parsed);
                } catch (err) {
                    console.error('Failed to handle external dropped paths:', err);
                }
            });
            if (bridge.external_drag_state_changed && typeof bridge.external_drag_state_changed.connect === 'function') {
                bridge.external_drag_state_changed.connect((active) => {
                    updateExternalDropOverlay(Boolean(active));
                });
            }
        }
    };
    bindExternalDropSignal();
    document.addEventListener('TDriveBridgeReady', bindExternalDropSignal);
}
