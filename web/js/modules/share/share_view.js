const ShareView = {
    RENDER_CHUNK_SIZE: 40,
    _expandedShares: new Set(),
    _previewTreeNodes: [],
    _previewExpandedAll: true,
    _renderState: {
        list: [],
        index: 0,
        chunkSize: 40,
        observer: null,
        scrollBound: false,
    },

    _getScrollContainer() {
        return document.querySelector('#page-shared .share-page-body');
    },

    _ensureScrollListener() {
        const container = ShareView._getScrollContainer();
        if (ShareView._renderState.scrollBound || !container || typeof container.addEventListener !== 'function') {
            return;
        }
        ShareView._renderState.scrollBound = true;
        container.addEventListener('scroll', () => {
            const state = ShareView._renderState;
            if (!state || state.index >= state.list.length) return;
            if (container.scrollTop + container.clientHeight >= container.scrollHeight - 240) {
                ShareView._renderNextChunk();
            }
        });
    },

    _renderNextChunk() {
        const listBody = document.getElementById('share-list-body');
        const state = ShareView._renderState;
        if (!listBody || !state || state.index >= state.list.length) return;

        const oldSentinel = listBody.querySelector('.scroll-sentinel');
        if (oldSentinel) oldSentinel.remove();

        const chunkSize = state.chunkSize || ShareView.RENDER_CHUNK_SIZE;
        const endIndex = Math.min(state.index + chunkSize, state.list.length);
        const fragment = document.createDocumentFragment();
        for (let i = state.index; i < endIndex; i++) {
            fragment.appendChild(ShareView._createShareCard(state.list[i], i - state.index));
        }
        state.index = endIndex;
        listBody.appendChild(fragment);

        if (state.index < state.list.length && typeof IntersectionObserver !== 'undefined') {
            const sentinel = document.createElement('div');
            sentinel.className = 'scroll-sentinel';
            sentinel.style.height = '10px';
            listBody.appendChild(sentinel);

            if (!state.observer) {
                state.observer = new IntersectionObserver((entries) => {
                    if (entries[0] && entries[0].isIntersecting) {
                        ShareView._renderNextChunk();
                    }
                }, { root: ShareView._getScrollContainer() || null, rootMargin: '120px' });
            }
            state.observer.observe(sentinel);
        }
    },

    renderShareList(shares, searchQuery = '') {
        const listBody = document.getElementById('share-list-body');
        const emptyState = document.getElementById('share-empty-state');
        if (!listBody || !emptyState) return;

        const query = (searchQuery || '').trim().toLowerCase();
        const filtered = (shares || []).filter(s => {
            if (!query) return true;
            return (s.title || '').toLowerCase().includes(query)
                || (s.share_token || '').toLowerCase().includes(query);
        });

        ShareView._updateStats(shares || []);
        listBody.innerHTML = '';

        if (ShareView._renderState.observer) {
            ShareView._renderState.observer.disconnect();
            ShareView._renderState.observer = null;
        }

        if (filtered.length === 0) {
            ShareView._renderState.list = [];
            ShareView._renderState.index = 0;
            listBody.classList.add('hidden');
            emptyState.classList.remove('hidden');
            return;
        }

        emptyState.classList.add('hidden');
        listBody.classList.remove('hidden');

        ShareView._ensureScrollListener();
        ShareView._renderState.list = filtered;
        ShareView._renderState.index = 0;
        ShareView._renderState.chunkSize = ShareView.RENDER_CHUNK_SIZE;
        ShareView._renderNextChunk();
    },

    _updateStats(shares) {
        const totalEl = document.getElementById('share-stat-total');
        const filesEl = document.getElementById('share-stat-files');
        const sizeEl = document.getElementById('share-stat-size');
        if (totalEl) totalEl.textContent = String(shares.length);
        const totalFiles = shares.reduce((acc, s) => acc + Number(s.file_count || 0), 0);
        const totalBytes = shares.reduce((acc, s) => acc + Number(s.raw_size || 0), 0);
        if (filesEl) filesEl.textContent = String(totalFiles);
        if (sizeEl) sizeEl.textContent = UIManager.formatBytes(totalBytes);
    },

    _createShareCard(share, idx) {
        const card = document.createElement('div');
        card.className = 'share-card';
        card.dataset.shareId = share.id;
        card.style.animationDelay = `${Math.min(idx * 35, 240)}ms`;

        const isExpanded = ShareView._expandedShares.has(share.id);
        const hasFolders = Number(share.folder_count || 0) > 0;
        const mainIcon = hasFolders ? 'fa-folder-tree' : 'fa-file-shield';

        const treeHtml = ShareView._buildTreePreviewHtml(share.structure_preview || [], 0);
        const countSummary = window.t('share.card_counts')
            .replace('{folders}', String(share.folder_count || 0))
            .replace('{files}', String(share.file_count || 0));

        card.innerHTML = `
            <div class="share-card-top">
                <div class="share-card-info">
                    <div class="share-card-icon"><i class="fas ${mainIcon}"></i></div>
                    <div class="share-card-text">
                        <h4 class="share-card-title" data-tooltip="${UIManager.escapeHtml(share.title)}" data-tooltip-truncated="true">${UIManager.escapeHtml(share.title)}</h4>
                        <div class="share-card-meta-row">
                            <span class="share-meta-chip"><i class="fas fa-clock"></i> ${UIManager.escapeHtml(share.created_at_display || '')}</span>
                            <span class="share-meta-chip"><i class="fas fa-cubes"></i> ${UIManager.escapeHtml(countSummary)}</span>
                            <span class="share-meta-chip tabular"><i class="fas fa-hard-drive"></i> ${UIManager.escapeHtml(share.size || '0 B')}</span>
                        </div>
                    </div>
                </div>
                <div class="share-card-actions">
                    <button class="share-action-btn toggle-tree" type="button">
                        <i class="fas ${isExpanded ? 'fa-chevron-up' : 'fa-chevron-down'}"></i>
                        <span>${window.t('share.btn_contents')}</span>
                    </button>
                    <button class="share-action-btn copy" type="button">
                        <i class="fas fa-copy"></i>
                        <span>${window.t('share.btn_copy_link')}</span>
                    </button>
                    <button class="share-action-btn danger delete" type="button">
                        <i class="fas fa-trash-alt"></i>
                        <span>${window.t('share.btn_delete')}</span>
                    </button>
                </div>
            </div>
            <div class="share-card-tree ${isExpanded ? '' : 'hidden'}">
                ${treeHtml || `<div class="share-tree-node">${window.t('share.empty_preview')}</div>`}
            </div>
        `;

        const toggleBtn = card.querySelector('.toggle-tree');
        const treeEl = card.querySelector('.share-card-tree');
        toggleBtn?.addEventListener('click', () => {
            const nowOpen = treeEl.classList.toggle('hidden') === false;
            if (nowOpen) ShareView._expandedShares.add(share.id);
            else ShareView._expandedShares.delete(share.id);
            const icon = toggleBtn.querySelector('i');
            if (icon) icon.className = `fas ${nowOpen ? 'fa-chevron-up' : 'fa-chevron-down'}`;
        });

        const copyBtn = card.querySelector('.copy');
        copyBtn?.addEventListener('click', () => {
            ShareController.copyShareLink(share.share_token, copyBtn);
        });

        const delBtn = card.querySelector('.delete');
        delBtn?.addEventListener('click', () => {
            ShareController.handleDeleteShare(share, card);
        });

        return card;
    },

    _buildTreePreviewHtml(nodes, depth) {
        if (!Array.isArray(nodes) || nodes.length === 0) return '';
        return nodes.map(node => {
            const pad = depth * 16;
            const isFolder = node.type === 'folder';
            const icon = isFolder ? 'fa-folder' : UIManager.getFileTypeIcon(node.name || '');
            const sizeHtml = !isFolder && typeof node.size === 'number'
                ? `<span class="share-tree-size tabular">${UIManager.formatBytes(node.size)}</span>`
                : '';
            const selfHtml = `
                <div class="share-tree-node ${isFolder ? 'is-folder' : ''}" style="padding-left: ${pad}px;">
                    <i class="${isFolder ? 'fas ' + icon : icon}"></i>
                    <span>${UIManager.escapeHtml(node.name || '')}</span>
                    ${sizeHtml}
                </div>
            `;
            const childrenHtml = isFolder ? ShareView._buildTreePreviewHtml(node.children || [], depth + 1) : '';
            return selfHtml + childrenHtml;
        }).join('');
    },

    setCreateModalStage(stage, payload = {}) {
        const loadingEl = document.getElementById('share-create-loading');
        const successEl = document.getElementById('share-create-success');
        const errorEl = document.getElementById('share-create-error');
        const cancelBtn = document.getElementById('share-create-cancel-btn');
        const gotoBtn = document.getElementById('share-goto-manage-btn');
        const doneBtn = document.getElementById('share-create-done-btn');

        loadingEl?.classList.toggle('hidden', stage !== 'loading');
        successEl?.classList.toggle('hidden', stage !== 'success');
        errorEl?.classList.toggle('hidden', stage !== 'error');
        cancelBtn?.classList.toggle('hidden', stage !== 'loading');
        doneBtn?.classList.toggle('hidden', stage === 'loading');
        gotoBtn?.classList.toggle('hidden', stage !== 'success');
        const footerEl = document.querySelector('#share-create-modal .modal-footer');
        footerEl?.classList.toggle('hidden', stage === 'loading');
        if (doneBtn) doneBtn.disabled = (stage === 'loading');

        if (stage === 'loading') {
            ShareView.updateCreateProgress(payload);
        } else if (stage === 'success') {
            const share = payload.share || {};
            const linkInput = document.getElementById('share-created-link-input');
            if (linkInput) linkInput.value = share.share_token || '';
            const summaryEl = document.getElementById('share-create-summary');
            if (summaryEl) {
                const dedupCount = Number(payload.dedup_count || 0);
                summaryEl.innerHTML = `
                    <span class="share-chip"><i class="fas fa-folder"></i> ${share.folder_count || 0}</span>
                    <span class="share-chip"><i class="fas fa-file"></i> ${share.file_count || 0}</span>
                    <span class="share-chip tabular"><i class="fas fa-hard-drive"></i> ${UIManager.escapeHtml(share.size || '0 B')}</span>
                    ${dedupCount > 0 ? `<span class="share-chip is-dedup"><i class="fas fa-bolt"></i> ${window.t('share.dedup_saved').replace('{count}', String(dedupCount))}</span>` : ''}
                `;
            }
            const copyBtn = document.getElementById('share-copy-link-btn');
            if (copyBtn) {
                copyBtn.classList.remove('copied');
                copyBtn.innerHTML = `<i class="fas fa-copy"></i> <span>${window.t('share.btn_copy_link')}</span>`;
            }
        } else if (stage === 'error') {
            const msgEl = document.getElementById('share-create-error-msg');
            if (msgEl) msgEl.textContent = payload.message || window.t('dialog.err_internal');
        }
    },

    updateCreateProgress(data = {}) {
        const stageTextEl = document.getElementById('share-create-stage-text');
        const stageSubEl = document.getElementById('share-create-stage-sub');
        const fillEl = document.getElementById('share-create-progress-fill');
        const dedupEl = document.getElementById('share-create-dedup-pill');

        const stage = data.stage || 'scanning';
        const stageKeyMap = {
            scanning: 'share.create_stage_scanning',
            forwarding: 'share.create_stage_forwarding',
            packaging: 'share.create_stage_packaging',
            done: 'share.create_success_title',
        };
        if (stageTextEl) stageTextEl.textContent = window.t(stageKeyMap[stage] || 'share.create_stage_scanning');

        const total = Number(data.total || 0);
        const current = Number(data.current || 0);
        const dedup = Number(data.dedup_count || 0);

        let pct = 15;
        if (stage === 'forwarding') {
            pct = total > 0 ? Math.min(82, 20 + Math.round((current / total) * 60)) : 55;
        } else if (stage === 'packaging') {
            pct = 90;
        } else if (stage === 'done') {
            pct = 100;
        }
        if (fillEl) fillEl.style.width = `${pct}%`;

        if (stageSubEl) {
            stageSubEl.textContent = (stage === 'forwarding' && total > 0)
                ? window.t('share.progress_counter').replace('{current}', String(current)).replace('{total}', String(total))
                : window.t('share.please_wait');
        }
        if (dedupEl) {
            dedupEl.classList.toggle('hidden', dedup <= 0);
            if (dedup > 0) {
                dedupEl.innerHTML = `<i class="fas fa-bolt"></i> ${window.t('share.dedup_saved').replace('{count}', String(dedup))}`;
            }
        }
    },

    setImportModalStage(stage, payload = {}) {
        const inputEl = document.getElementById('share-import-input-stage');
        const previewEl = document.getElementById('share-import-preview-stage');
        const loadingEl = document.getElementById('share-import-loading-stage');
        const successEl = document.getElementById('share-import-success-stage');
        const errorEl = document.getElementById('share-import-error-stage');

        const cancelBtn = document.getElementById('share-import-cancel-btn');
        const backBtn = document.getElementById('share-import-back-btn');
        const retryBtn = document.getElementById('share-import-retry-btn');
        const previewBtn = document.getElementById('share-import-preview-btn');
        const submitBtn = document.getElementById('share-import-submit-btn');
        const gotoBtn = document.getElementById('share-import-goto-btn');

        inputEl?.classList.toggle('hidden', stage !== 'input');
        previewEl?.classList.toggle('hidden', stage !== 'preview');
        loadingEl?.classList.toggle('hidden', stage !== 'loading');
        successEl?.classList.toggle('hidden', stage !== 'success');
        errorEl?.classList.toggle('hidden', stage !== 'error');

        previewBtn?.classList.toggle('hidden', stage !== 'input');
        backBtn?.classList.toggle('hidden', stage !== 'preview');
        submitBtn?.classList.toggle('hidden', stage !== 'preview');
        retryBtn?.classList.toggle('hidden', stage !== 'error');
        gotoBtn?.classList.toggle('hidden', stage !== 'success');
        if (cancelBtn) {
            cancelBtn.disabled = false;
            cancelBtn.textContent = stage === 'success' ? window.t('share.btn_done') : window.t('dialog.btn_cancel');
        }

        if (stage === 'input') {
            const valErr = document.getElementById('share-import-validation-err');
            valErr?.classList.add('hidden');
            const field = document.getElementById('share-import-input');
            field?.classList.remove('input-error', 'shake');
        } else if (stage === 'preview') {
            ShareView.renderImportPreview(payload);
        } else if (stage === 'loading') {
            ShareView.updateImportProgress(payload);
        } else if (stage === 'success') {
            const sharerCard = document.getElementById('share-import-sharer-card');
            if (sharerCard) {
                const safeAvatar = UIManager.sanitizeBase64Image(payload.sharer_avatar);
                const avatarHtml = safeAvatar
                    ? `<img class="share-sharer-avatar" src="data:image/jpeg;base64,${safeAvatar}" alt="">`
                    : `<div class="share-sharer-avatar"><i class="fas fa-user"></i></div>`;
                sharerCard.innerHTML = `
                    ${avatarHtml}
                    <div class="share-sharer-meta">
                        <div class="share-sharer-label">${window.t('share.sharer_label')}</div>
                        <div class="share-sharer-name">${UIManager.escapeHtml(payload.sharer_name || '')}</div>
                    </div>
                `;
            }
            const summaryEl = document.getElementById('share-import-summary');
            if (summaryEl) {
                const dedup = Number(payload.dedup_count || 0);
                summaryEl.innerHTML = `
                    <span class="share-chip"><i class="fas fa-folder"></i> ${payload.folder_count || 0}</span>
                    <span class="share-chip"><i class="fas fa-file"></i> ${payload.file_count || 0}</span>
                    ${dedup > 0 ? `<span class="share-chip is-dedup"><i class="fas fa-bolt"></i> ${window.t('share.dedup_saved').replace('{count}', String(dedup))}</span>` : ''}
                `;
            }
        } else if (stage === 'error') {
            const msgEl = document.getElementById('share-import-error-msg');
            if (msgEl) msgEl.textContent = payload.message || window.t('dialog.err_internal');
        }
    },

    renderImportPreview(payload = {}) {
        const heroEl = document.getElementById('share-import-preview-hero');
        const statsEl = document.getElementById('share-import-preview-stats');
        const filterInput = document.getElementById('share-import-tree-filter');
        const toggleBtn = document.getElementById('share-import-tree-toggle-btn');
        const truncatedEl = document.getElementById('share-import-preview-truncated');
        const destEl = document.getElementById('share-import-preview-dest');

        const sharerName = payload.sharer_name || 'TDrive User';
        const title = payload.title || 'Share';
        if (heroEl) {
            const safeAvatar = UIManager.sanitizeBase64Image(payload.sharer_avatar);
            const avatarHtml = safeAvatar
                ? `<img class="share-sharer-avatar" src="data:image/jpeg;base64,${safeAvatar}" alt="">`
                : `<div class="share-sharer-avatar"><i class="fas fa-user"></i></div>`;
            const selfBadge = payload.is_self_share
                ? `<span class="share-preview-self-badge">${UIManager.escapeHtml(window.t('share.preview_self_badge'))}</span>`
                : '';
            const timeLine = payload.created_at_display
                ? `<span><i class="fas fa-clock"></i> ${UIManager.escapeHtml(window.t('share.preview_shared_at').replace('{time}', payload.created_at_display))}</span>`
                : '';
            heroEl.innerHTML = `
                ${avatarHtml}
                <div class="share-preview-hero-info">
                    <div class="share-preview-title-row">
                        <h4 class="share-preview-title" data-tooltip="${UIManager.escapeHtml(title)}" data-tooltip-truncated="true">${UIManager.escapeHtml(title)}</h4>
                        ${selfBadge}
                    </div>
                    <div class="share-preview-meta-sub">
                        <span><i class="fas fa-user"></i> ${UIManager.escapeHtml(sharerName)}</span>
                        ${timeLine}
                    </div>
                </div>
            `;
        }

        if (statsEl) {
            const dedup = Number(payload.dedup_count || 0);
            const dedupChip = dedup > 0
                ? `<span class="share-chip is-dedup"><i class="fas fa-bolt"></i> ${UIManager.escapeHtml(window.t('share.dedup_saved').replace('{count}', String(dedup)))}</span>`
                : '';
            statsEl.innerHTML = `
                <span class="share-chip"><i class="fas fa-folder"></i> ${Number(payload.folder_count || 0)}</span>
                <span class="share-chip"><i class="fas fa-file"></i> ${Number(payload.file_count || 0)}</span>
                <span class="share-chip tabular"><i class="fas fa-hard-drive"></i> ${UIManager.escapeHtml(payload.size || '0 B')}</span>
                ${dedupChip}
            `;
        }

        ShareView._previewTreeNodes = Array.isArray(payload.structure_preview) ? payload.structure_preview : [];
        ShareView._previewExpandedAll = true;
        if (filterInput) filterInput.value = '';
        if (toggleBtn) toggleBtn.textContent = window.t('share.preview_collapse_all');

        if (truncatedEl) {
            const isTruncated = Boolean(payload.truncated);
            truncatedEl.classList.toggle('hidden', !isTruncated);
            if (isTruncated) {
                truncatedEl.innerHTML = `<i class="fas fa-circle-info"></i> ${UIManager.escapeHtml(window.t('share.preview_truncated').replace('{count}', '500'))}`;
            }
        }

        if (destEl) {
            destEl.innerHTML = `<i class="fas fa-inbox"></i> <span>${UIManager.escapeHtml(window.t('share.preview_dest_hint').replace('{sharer}', sharerName))}</span>`;
        }

        ShareView.renderImportPreviewTree('');
    },

    _filterPreviewNodes(nodes, query) {
        if (!query) return nodes;
        const matched = [];
        for (const node of nodes || []) {
            const name = String(node.name || '');
            const selfMatches = name.toLowerCase().includes(query);
            if (node.type === 'folder') {
                const filteredChildren = selfMatches ? (node.children || []) : ShareView._filterPreviewNodes(node.children || [], query);
                if (selfMatches || filteredChildren.length > 0) {
                    matched.push({ ...node, children: filteredChildren });
                }
            } else if (selfMatches) {
                matched.push(node);
            }
        }
        return matched;
    },

    _buildInteractivePreviewTreeHtml(nodes, depth, forceExpand = false) {
        if (!Array.isArray(nodes) || nodes.length === 0) return '';
        const collapsedCls = (ShareView._previewExpandedAll || forceExpand) ? '' : 'is-collapsed';
        return nodes.map(node => {
            const pad = depth * 18 + 6;
            if (node.type === 'folder') {
                const children = node.children || [];
                const childrenHtml = ShareView._buildInteractivePreviewTreeHtml(children, depth + 1, forceExpand);
                return `
                    <div class="share-preview-folder ${collapsedCls}">
                        <div class="share-preview-node-row is-folder" style="padding-left: ${pad}px;">
                            <i class="fas fa-chevron-down share-preview-folder-chevron"></i>
                            <i class="fas fa-folder folder-icon"></i>
                            <span class="share-preview-node-name" data-tooltip="${UIManager.escapeHtml(node.name || '')}" data-tooltip-truncated="true">${UIManager.escapeHtml(node.name || '')}</span>
                            <span class="share-preview-node-count tabular">${children.length}</span>
                        </div>
                        <div class="share-preview-children">${childrenHtml}</div>
                    </div>
                `;
            }
            const icon = UIManager.getFileTypeIcon(node.name || '');
            const sizeStr = typeof node.size === 'number' ? UIManager.formatBytes(node.size) : '';
            return `
                <div class="share-preview-node-row" style="padding-left: ${pad + 18}px;">
                    <i class="${icon}"></i>
                    <span class="share-preview-node-name" data-tooltip="${UIManager.escapeHtml(node.name || '')}" data-tooltip-truncated="true">${UIManager.escapeHtml(node.name || '')}</span>
                    <span class="share-tree-size tabular">${sizeStr}</span>
                </div>
            `;
        }).join('');
    },

    renderImportPreviewTree(filterQuery = '') {
        const treeEl = document.getElementById('share-import-preview-tree');
        if (!treeEl) return;
        const cleanQuery = (filterQuery || '').trim().toLowerCase();
        const nodes = ShareView._filterPreviewNodes(ShareView._previewTreeNodes, cleanQuery);
        if (!nodes || nodes.length === 0) {
            const msgKey = cleanQuery ? 'share.preview_no_matches' : 'share.empty_preview';
            treeEl.innerHTML = `<div class="share-preview-empty">${UIManager.escapeHtml(window.t(msgKey))}</div>`;
            return;
        }
        treeEl.innerHTML = ShareView._buildInteractivePreviewTreeHtml(nodes, 0, Boolean(cleanQuery));
    },

    toggleAllPreviewFolders() {
        ShareView._previewExpandedAll = !ShareView._previewExpandedAll;
        const toggleBtn = document.getElementById('share-import-tree-toggle-btn');
        if (toggleBtn) {
            toggleBtn.textContent = window.t(ShareView._previewExpandedAll ? 'share.preview_collapse_all' : 'share.preview_expand_all');
        }
        const filterInput = document.getElementById('share-import-tree-filter');
        ShareView.renderImportPreviewTree(filterInput?.value || '');
    },

    updateImportProgress(data = {}) {
        const isPreviewMode = data.mode === 'preview';
        const order = isPreviewMode
            ? ['parsing', 'joining', 'downloading', 'leaving']
            : ['parsing', 'joining', 'downloading', 'forwarding', 'creating_structure', 'leaving'];
        const stage = data.stage || 'parsing';
        const stageTextEl = document.getElementById('share-import-stage-text');
        const stageSubEl = document.getElementById('share-import-stage-sub');
        const fillEl = document.getElementById('share-import-progress-fill');
        const stepsEl = document.getElementById('share-import-steps');

        const keyMap = {
            parsing: 'share.import_step_parsing',
            joining: 'share.import_step_joining',
            downloading: 'share.import_step_downloading',
            forwarding: 'share.import_step_forwarding',
            creating_structure: 'share.import_step_creating',
            leaving: 'share.import_step_leaving',
            done: 'share.import_success_title',
        };
        if (stageTextEl) {
            stageTextEl.textContent = isPreviewMode && stage !== 'done'
                ? window.t('share.preview_loading_title')
                : window.t(keyMap[stage] || 'share.import_step_parsing');
        }

        const current = Number(data.current || 0);
        const total = Number(data.total || 0);
        const dedup = Number(data.dedup_count || 0);

        const basePct = isPreviewMode
            ? { parsing: 20, joining: 48, downloading: 76, leaving: 94, done: 100 }
            : { parsing: 10, joining: 25, downloading: 40, forwarding: 50, creating_structure: 88, leaving: 96, done: 100 };
        let pct = basePct[stage] || 15;
        if (stage === 'forwarding' && total > 0) {
            pct = 45 + Math.round((current / total) * 40);
        }
        if (fillEl) fillEl.style.width = `${pct}%`;

        if (stageSubEl) {
            if (stage === 'forwarding' && total > 0) {
                const baseCounter = window.t('share.progress_counter')
                    .replace('{current}', String(current))
                    .replace('{total}', String(total));
                stageSubEl.textContent = dedup > 0
                    ? `${baseCounter} · ${window.t('share.dedup_saved').replace('{count}', String(dedup))}`
                    : baseCounter;
            } else {
                stageSubEl.textContent = window.t('share.please_wait');
            }
        }

        if (stepsEl) {
            const activeIdx = order.indexOf(stage);
            stepsEl.innerHTML = order.map((stepKey, idx) => {
                let cls = 'share-step-pill';
                if (stage === 'done' || idx < activeIdx) cls += ' done';
                else if (idx === activeIdx) cls += ' active';
                return `<span class="${cls}">${window.t(keyMap[stepKey])}</span>`;
            }).join('');
        }
    },
};
