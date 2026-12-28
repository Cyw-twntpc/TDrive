/**
 * BatchRenameView renders and coordinates the #batch-rename-modal workflow.
 */
const BatchRenameView = {
    _cleanupFns: [],

    _t(key, fallback, params = null) {
        if (typeof window.t === 'function') {
            const val = window.t(key, params || undefined);
            if (val && val !== key) return val;
        }
        if (params && typeof fallback === 'string') {
            return fallback.replace(/\{(\w+)\}/g, (_, k) => (params[k] !== undefined ? String(params[k]) : `{${k}}`));
        }
        return fallback;
    },

    _escapeHtml(text) {
        const str = String(text ?? '');
        return str
            .replace(/&/g, '&amp;')
            .replace(/</g, '&lt;')
            .replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;')
            .replace(/'/g, '&#39;');
    },

    _teardown() {
        while (BatchRenameView._cleanupFns.length > 0) {
            const fn = BatchRenameView._cleanupFns.pop();
            try { fn(); } catch { /* ignore cleanup error */ }
        }
    },

    /**
     * Open the batch rename modal for 2+ selected files.
     */
    showBatchRenameModal(items, existingSiblingNamesByFolder, appState, uiModals, onConfirmCb) {
        const modal = document.getElementById('batch-rename-modal');
        if (!modal || !Array.isArray(items) || items.length < 2) return;
        if (typeof BatchRenameEngine === 'undefined') return;

        BatchRenameView._teardown();

        const t = BatchRenameView._t;
        const origItems = items.map((it) => ({
            id: it.id,
            name: String(it.name || ''),
            parent_id: it.parent_id !== undefined && it.parent_id !== null
                ? it.parent_id
                : (appState ? appState.currentFolderId : 0),
            type: 'file',
        }));

        const makeInitialState = () => {
            const structure = BatchRenameEngine.analyzeStructure(
                origItems.map((it) => it.name),
                { includeExtension: false }
            );
            return {
                mode: 'structure',
                orderedItems: origItems.map((it) => ({ ...it })),
                origIndexById: new Map(origItems.map((it, idx) => [String(it.id), idx])),
                structure,
                chips: structure.chips.map((c) => ({ ...c })),
                lcsReplacement: '',
                useLcsReplace: false,
                affixRules: [],
                regexRules: [],
                extMode: 'keep',
                customExt: '',
                fixedBaseName: structure.lcs ? structure.lcs.replace(/[_\-\s.]+$/g, '').trim() : '',
                fixedSequence: {
                    seqType: 'numeric',
                    start: 1,
                    step: 1,
                    padWidth: 2,
                    position: 'suffix',
                    separator: '_',
                },
                manualOverrides: null,
                busy: false,
            };
        };

        let state = makeInitialState();
        let nextRuleId = 1;
        let dragChipIdx = null;
        let dragRowIdx = null;

        const elTitle = modal.querySelector('#batch-rename-title');
        const elTabStructure = modal.querySelector('#br-tab-structure');
        const elTabFixed = modal.querySelector('#br-tab-fixed');
        const elPanelStructure = modal.querySelector('#br-panel-structure');
        const elPanelFixed = modal.querySelector('#br-panel-fixed');
        const elChipsBar = modal.querySelector('#br-chips-bar');
        const elLcsRow = modal.querySelector('#br-lcs-row');
        const elLcsToken = modal.querySelector('#br-lcs-token');
        const elLcsInput = modal.querySelector('#br-lcs-input');
        const elAffixList = modal.querySelector('#br-affix-list');
        const elAddTextAffix = modal.querySelector('#br-add-text-affix');
        const elAddSeqAffix = modal.querySelector('#br-add-seq-affix');
        const elDupGuard = modal.querySelector('#br-dup-guard');
        const elDupQuickSeq = modal.querySelector('#br-dup-quick-seq');
        const elAdvChipReplace = modal.querySelector('#br-adv-chip-replace');
        const elRegexList = modal.querySelector('#br-regex-list');
        const elAddRegex = modal.querySelector('#br-add-regex');
        const elExtMode = modal.querySelector('#br-ext-mode');
        const elCustomExt = modal.querySelector('#br-custom-ext');
        const elFixedBase = modal.querySelector('#br-fixed-base');
        const elFixedSeqType = modal.querySelector('#br-fixed-seq-type');
        const elFixedStart = modal.querySelector('#br-fixed-start');
        const elFixedStep = modal.querySelector('#br-fixed-step');
        const elFixedPad = modal.querySelector('#br-fixed-pad');
        const elFixedPos = modal.querySelector('#br-fixed-pos');
        const elFixedSep = modal.querySelector('#br-fixed-sep');
        const elFixedNumFields = modal.querySelector('#br-fixed-num-fields');
        const elPreviewBody = modal.querySelector('#br-preview-body');
        const elSummary = modal.querySelector('#br-preview-summary');
        const elReverseBtn = modal.querySelector('#br-reverse-btn');
        const elResetBtn = modal.querySelector('#br-reset-btn');
        const elAutoDisambigBtn = modal.querySelector('#br-auto-disambig-btn');
        const elConfirmBtn = modal.querySelector('#br-confirm-btn');
        const elCancelBtn = modal.querySelector('#br-cancel-btn');
        const elCloseBtn = modal.querySelector('#br-close-btn');

        if (elTitle) {
            elTitle.textContent = t('batch_rename.modal_title', `Batch Rename (${origItems.length} files)`, { count: origItems.length });
        }

        const bind = (el, evt, handler) => {
            if (!el) return;
            el.addEventListener(evt, handler);
            BatchRenameView._cleanupFns.push(() => el.removeEventListener(evt, handler));
        };

        const closeModal = () => {
            BatchRenameView._teardown();
            if (typeof UIManager !== 'undefined' && typeof UIManager.toggleModal === 'function') {
                UIManager.toggleModal('batch-rename-modal', false);
            } else {
                modal.classList.add('hidden');
            }
        };

        const getOrderedStructure = () => {
            const perFileVars = state.orderedItems.map((it) => {
                const origIdx = state.origIndexById.get(String(it.id)) ?? 0;
                return state.structure.perFileVariables[origIdx] || [];
            });
            return {
                chips: state.chips,
                perFileVariables: perFileVars,
                lcs: state.structure.lcs,
            };
        };

        const computeCurrentPreview = () => {
            const basePreview = BatchRenameEngine.computePreview(
                state.orderedItems,
                {
                    mode: state.mode,
                    structure: getOrderedStructure(),
                    chips: state.chips,
                    lcsTarget: state.useLcsReplace ? state.structure.lcs : '',
                    lcsReplacement: state.useLcsReplace ? state.lcsReplacement : null,
                    affixRules: state.affixRules,
                    regexRules: state.regexRules,
                    extMode: state.extMode,
                    customExt: state.customExt,
                    fixedBaseName: state.fixedBaseName,
                    fixedSequence: state.fixedSequence,
                },
                existingSiblingNamesByFolder
            );

            if (!state.manualOverrides) {
                return basePreview;
            }

            // Re-evaluate validation/collisions against manually disambiguated names.
            const rows = basePreview.rows.map((r) => {
                const override = state.manualOverrides.get(String(r.id));
                return {
                    ...r,
                    newName: override !== undefined ? override : r.newName,
                };
            });
            const countsByFolder = new Map();
            const batchOldByFolder = new Map();
            for (const row of rows) {
                const fid = Number(row.folder_id || 0);
                if (!countsByFolder.has(fid)) {
                    countsByFolder.set(fid, new Map());
                    batchOldByFolder.set(fid, new Set());
                }
                countsByFolder.get(fid).set(row.newName, (countsByFolder.get(fid).get(row.newName) || 0) + 1);
                batchOldByFolder.get(fid).add(row.oldName);
            }
            const getSiblings = (fid) => {
                if (!existingSiblingNamesByFolder) return new Set();
                if (existingSiblingNamesByFolder instanceof Map) {
                    const raw = existingSiblingNamesByFolder.get(fid) ?? existingSiblingNamesByFolder.get(String(fid));
                    return raw instanceof Set ? raw : new Set(Array.isArray(raw) ? raw : []);
                }
                const raw = existingSiblingNamesByFolder[fid] ?? existingSiblingNamesByFolder[String(fid)];
                return raw instanceof Set ? raw : new Set(Array.isArray(raw) ? raw : []);
            };
            let changedCount = 0;
            let errorCount = 0;
            for (const row of rows) {
                const validation = BatchRenameEngine.validateFilename(row.newName);
                const fid = Number(row.folder_id || 0);
                const dup = (countsByFolder.get(fid).get(row.newName) || 0) > 1;
                const extConflict = getSiblings(fid).has(row.newName) && !batchOldByFolder.get(fid).has(row.newName);
                if (!validation.valid) {
                    row.status = 'invalid';
                    row.reason = validation.reason;
                    errorCount++;
                } else if (dup) {
                    row.status = 'duplicate';
                    row.reason = 'duplicate_in_batch';
                    errorCount++;
                } else if (extConflict) {
                    row.status = 'conflict';
                    row.reason = 'exists_in_folder';
                    errorCount++;
                } else if (row.newName === row.oldName) {
                    row.status = 'unchanged';
                } else {
                    row.status = 'ok';
                    changedCount++;
                }
            }
            const hasRegexError = Object.keys(basePreview.regexErrors || {}).length > 0;
            return {
                ...basePreview,
                rows,
                changedCount,
                errorCount,
                hasFullDuplicates: rows.some((r) => r.status === 'duplicate'),
                requiresAffixForDuplicates: false,
                canApply: changedCount > 0 && errorCount === 0 && !hasRegexError,
            };
        };

        const renderChips = () => {
            if (!elChipsBar) return;
            elChipsBar.innerHTML = '';
            state.chips.forEach((chip, idx) => {
                const el = document.createElement('div');
                el.className = `br-chip br-chip-${chip.kind}${chip.removed ? ' is-removed' : ''}`;
                el.draggable = true;
                el.dataset.chipIdx = String(idx);

                const labelText = chip.kind === 'variable'
                    ? (typeof chip.replacement === 'string' && chip.replacement !== ''
                        ? chip.replacement
                        : `${t('batch_rename.variable_chip', 'Variable')} (${chip.originalText})`)
                    : (typeof chip.replacement === 'string' ? chip.replacement : chip.text);

                const span = document.createElement('span');
                span.className = 'br-chip-label';
                span.textContent = labelText || '(empty)';
                el.appendChild(span);

                const toggleBtn = document.createElement('button');
                toggleBtn.type = 'button';
                toggleBtn.className = 'br-chip-action';
                toggleBtn.title = chip.removed
                    ? t('batch_rename.chip_restore', 'Restore')
                    : t('batch_rename.chip_remove', 'Remove');
                toggleBtn.textContent = chip.removed ? '↺' : '×';
                toggleBtn.addEventListener('click', (e) => {
                    e.stopPropagation();
                    state.manualOverrides = null;
                    chip.removed = !chip.removed;
                    renderAll();
                });
                el.appendChild(toggleBtn);

                el.addEventListener('dragstart', (e) => {
                    dragChipIdx = idx;
                    el.classList.add('is-dragging');
                    if (e.dataTransfer) {
                        e.dataTransfer.effectAllowed = 'move';
                        e.dataTransfer.setData('text/plain', String(idx));
                    }
                });
                el.addEventListener('dragend', () => {
                    dragChipIdx = null;
                    el.classList.remove('is-dragging');
                });
                el.addEventListener('dragover', (e) => {
                    if (dragChipIdx === null || dragChipIdx === idx) return;
                    e.preventDefault();
                    el.classList.add('is-drag-over');
                });
                el.addEventListener('dragleave', () => {
                    el.classList.remove('is-drag-over');
                });
                el.addEventListener('drop', (e) => {
                    e.preventDefault();
                    el.classList.remove('is-drag-over');
                    if (dragChipIdx === null || dragChipIdx === idx) return;
                    const [moved] = state.chips.splice(dragChipIdx, 1);
                    state.chips.splice(idx, 0, moved);
                    dragChipIdx = null;
                    state.manualOverrides = null;
                    renderAll();
                });

                elChipsBar.appendChild(el);
            });

            if (elAdvChipReplace) {
                elAdvChipReplace.innerHTML = '';
                state.chips.forEach((chip) => {
                    const row = document.createElement('div');
                    row.className = 'br-adv-chip-row';
                    const lbl = document.createElement('span');
                    lbl.className = 'br-adv-chip-name';
                    lbl.textContent = chip.kind === 'variable'
                        ? `${t('batch_rename.variable_chip', 'Variable')} (${chip.originalText})`
                        : chip.originalText;
                    const inp = document.createElement('input');
                    inp.type = 'text';
                    inp.className = 'br-input';
                    inp.placeholder = t('batch_rename.keep_original', 'Keep original');
                    inp.value = typeof chip.replacement === 'string' ? chip.replacement : '';
                    inp.addEventListener('input', () => {
                        state.manualOverrides = null;
                        chip.replacement = inp.value === '' ? null : inp.value;
                        renderPreview();
                    });
                    row.appendChild(lbl);
                    row.appendChild(inp);
                    elAdvChipReplace.appendChild(row);
                });
            }
        };

        const renderAffixRules = () => {
            if (!elAffixList) return;
            elAffixList.innerHTML = '';
            state.affixRules.forEach((rule, idx) => {
                const row = document.createElement('div');
                row.className = 'br-rule-row';

                const posSel = document.createElement('select');
                posSel.className = 'br-select';
                posSel.innerHTML = `
                    <option value="prefix">${BatchRenameView._escapeHtml(t('batch_rename.pos_prefix', 'Prefix'))}</option>
                    <option value="suffix">${BatchRenameView._escapeHtml(t('batch_rename.pos_suffix', 'Suffix'))}</option>
                `;
                posSel.value = rule.position === 'prefix' ? 'prefix' : 'suffix';
                posSel.addEventListener('change', () => {
                    state.manualOverrides = null;
                    rule.position = posSel.value;
                    renderPreview();
                });
                row.appendChild(posSel);

                if (rule.kind === 'sequence') {
                    const typeSel = document.createElement('select');
                    typeSel.className = 'br-select';
                    typeSel.innerHTML = `
                        <option value="numeric">${BatchRenameView._escapeHtml(t('batch_rename.seq_numeric', '1, 2, 3'))}</option>
                        <option value="alpha_upper">${BatchRenameView._escapeHtml(t('batch_rename.seq_alpha_upper', 'A, B, C'))}</option>
                        <option value="alpha_lower">${BatchRenameView._escapeHtml(t('batch_rename.seq_alpha_lower', 'a, b, c'))}</option>
                    `;
                    typeSel.value = rule.seqType || 'numeric';
                    typeSel.addEventListener('change', () => {
                        state.manualOverrides = null;
                        rule.seqType = typeSel.value;
                        renderAffixRules();
                        renderPreview();
                    });
                    row.appendChild(typeSel);

                    if (rule.seqType === 'numeric') {
                        const startInp = document.createElement('input');
                        startInp.type = 'number';
                        startInp.className = 'br-input br-input-num';
                        startInp.title = t('batch_rename.seq_start', 'Start');
                        startInp.value = String(rule.start ?? 1);
                        startInp.addEventListener('input', () => {
                            state.manualOverrides = null;
                            rule.start = Number(startInp.value);
                            renderPreview();
                        });
                        const stepInp = document.createElement('input');
                        stepInp.type = 'number';
                        stepInp.className = 'br-input br-input-num';
                        stepInp.title = t('batch_rename.seq_step', 'Step');
                        stepInp.value = String(rule.step ?? 1);
                        stepInp.addEventListener('input', () => {
                            state.manualOverrides = null;
                            rule.step = Number(stepInp.value) || 1;
                            renderPreview();
                        });
                        const padInp = document.createElement('input');
                        padInp.type = 'number';
                        padInp.min = '0';
                        padInp.max = '8';
                        padInp.className = 'br-input br-input-num';
                        padInp.title = t('batch_rename.seq_pad', 'Digits');
                        padInp.value = String(rule.padWidth ?? 2);
                        padInp.addEventListener('input', () => {
                            state.manualOverrides = null;
                            rule.padWidth = Math.max(0, Math.min(8, Number(padInp.value) || 0));
                            renderPreview();
                        });
                        row.appendChild(startInp);
                        row.appendChild(stepInp);
                        row.appendChild(padInp);
                    }
                } else {
                    const textInp = document.createElement('input');
                    textInp.type = 'text';
                    textInp.className = 'br-input br-input-grow';
                    textInp.placeholder = t('batch_rename.affix_text_placeholder', 'Text...');
                    textInp.value = rule.text || '';
                    textInp.addEventListener('input', () => {
                        state.manualOverrides = null;
                        rule.text = textInp.value;
                        renderPreview();
                    });
                    row.appendChild(textInp);
                }

                const sepSel = document.createElement('select');
                sepSel.className = 'br-select';
                sepSel.innerHTML = `
                    <option value="_">_</option>
                    <option value="-">-</option>
                    <option value=" ">${BatchRenameView._escapeHtml(t('batch_rename.sep_space', 'Space'))}</option>
                    <option value="()">( )</option>
                    <option value="">${BatchRenameView._escapeHtml(t('batch_rename.sep_none', 'None'))}</option>
                `;
                sepSel.value = rule.separator !== undefined ? rule.separator : '_';
                sepSel.addEventListener('change', () => {
                    state.manualOverrides = null;
                    rule.separator = sepSel.value;
                    renderPreview();
                });
                row.appendChild(sepSel);

                const delBtn = document.createElement('button');
                delBtn.type = 'button';
                delBtn.className = 'br-icon-btn';
                delBtn.textContent = '×';
                delBtn.title = t('batch_rename.remove_rule', 'Remove');
                delBtn.addEventListener('click', () => {
                    state.manualOverrides = null;
                    state.affixRules.splice(idx, 1);
                    renderAffixRules();
                    renderPreview();
                });
                row.appendChild(delBtn);

                elAffixList.appendChild(row);
            });
        };

        const renderRegexRules = (regexErrors = {}) => {
            if (!elRegexList) return;
            elRegexList.innerHTML = '';
            state.regexRules.forEach((rule, idx) => {
                const wrap = document.createElement('div');
                wrap.className = 'br-regex-wrap';
                const row = document.createElement('div');
                row.className = 'br-rule-row';

                const patInp = document.createElement('input');
                patInp.type = 'text';
                patInp.className = 'br-input br-input-grow';
                patInp.placeholder = t('batch_rename.regex_pattern', 'Pattern (regex)');
                patInp.value = rule.pattern || '';
                patInp.addEventListener('input', () => {
                    state.manualOverrides = null;
                    rule.pattern = patInp.value;
                    renderPreview();
                });

                const repInp = document.createElement('input');
                repInp.type = 'text';
                repInp.className = 'br-input br-input-grow';
                repInp.placeholder = t('batch_rename.regex_replace', 'Replace with');
                repInp.value = rule.replacement || '';
                repInp.addEventListener('input', () => {
                    state.manualOverrides = null;
                    rule.replacement = repInp.value;
                    renderPreview();
                });

                const delBtn = document.createElement('button');
                delBtn.type = 'button';
                delBtn.className = 'br-icon-btn';
                delBtn.textContent = '×';
                delBtn.addEventListener('click', () => {
                    state.manualOverrides = null;
                    state.regexRules.splice(idx, 1);
                    renderRegexRules();
                    renderPreview();
                });

                row.appendChild(patInp);
                row.appendChild(repInp);
                row.appendChild(delBtn);
                wrap.appendChild(row);

                const errMsg = regexErrors[rule.id];
                if (errMsg) {
                    const errEl = document.createElement('div');
                    errEl.className = 'br-field-error';
                    errEl.textContent = errMsg;
                    wrap.appendChild(errEl);
                }

                elRegexList.appendChild(wrap);
            });
        };

        const renderPreview = () => {
            const preview = computeCurrentPreview();

            // Update regex error indicators without losing input focus.
            if (elRegexList) {
                state.regexRules.forEach((rule, idx) => {
                    const wrap = elRegexList.children[idx];
                    if (!wrap) return;
                    let errEl = wrap.querySelector('.br-field-error');
                    const errMsg = (preview.regexErrors || {})[rule.id];
                    if (errMsg) {
                        if (!errEl) {
                            errEl = document.createElement('div');
                            errEl.className = 'br-field-error';
                            wrap.appendChild(errEl);
                        }
                        errEl.textContent = errMsg;
                    } else if (errEl) {
                        errEl.remove();
                    }
                });
            }

            if (elDupGuard) {
                elDupGuard.classList.toggle('hidden', !(state.mode === 'structure' && preview.requiresAffixForDuplicates));
            }
            if (elAutoDisambigBtn) {
                const hasCollisions = preview.rows.some((r) => r.status === 'duplicate' || r.status === 'conflict');
                elAutoDisambigBtn.classList.toggle('hidden', !hasCollisions);
            }

            if (elPreviewBody) {
                elPreviewBody.innerHTML = '';
                preview.rows.forEach((row, idx) => {
                    const tr = document.createElement('tr');
                    tr.className = `br-row br-status-${row.status}`;
                    tr.draggable = true;
                    tr.dataset.rowIdx = String(idx);

                    const statusLabelMap = {
                        ok: t('batch_rename.status_ok', 'Ready'),
                        unchanged: t('batch_rename.status_unchanged', 'Unchanged'),
                        duplicate: t('batch_rename.status_duplicate', 'Duplicate'),
                        conflict: t('batch_rename.status_conflict', 'Conflict'),
                        invalid: t('batch_rename.status_invalid', 'Invalid'),
                    };

                    tr.innerHTML = `
                        <td class="br-col-drag"><span class="br-drag-handle" title="${BatchRenameView._escapeHtml(t('batch_rename.drag_reorder', 'Drag to reorder'))}">⋮⋮</span></td>
                        <td class="br-col-name" title="${BatchRenameView._escapeHtml(row.oldName)}">${BatchRenameView._escapeHtml(row.oldName)}</td>
                        <td class="br-col-arrow">→</td>
                        <td class="br-col-name br-col-new" title="${BatchRenameView._escapeHtml(row.newName)}">${BatchRenameView._escapeHtml(row.newName)}</td>
                        <td class="br-col-status"><span class="br-badge br-badge-${row.status}">${BatchRenameView._escapeHtml(statusLabelMap[row.status] || row.status)}</span></td>
                    `;

                    tr.addEventListener('dragstart', (e) => {
                        dragRowIdx = idx;
                        tr.classList.add('is-dragging');
                        if (e.dataTransfer) {
                            e.dataTransfer.effectAllowed = 'move';
                            e.dataTransfer.setData('text/plain', String(idx));
                        }
                    });
                    tr.addEventListener('dragend', () => {
                        dragRowIdx = null;
                        tr.classList.remove('is-dragging');
                    });
                    tr.addEventListener('dragover', (e) => {
                        if (dragRowIdx === null || dragRowIdx === idx) return;
                        e.preventDefault();
                        tr.classList.add('is-drag-over');
                    });
                    tr.addEventListener('dragleave', () => tr.classList.remove('is-drag-over'));
                    tr.addEventListener('drop', (e) => {
                        e.preventDefault();
                        tr.classList.remove('is-drag-over');
                        if (dragRowIdx === null || dragRowIdx === idx) return;
                        const [moved] = state.orderedItems.splice(dragRowIdx, 1);
                        state.orderedItems.splice(idx, 0, moved);
                        dragRowIdx = null;
                        state.manualOverrides = null;
                        renderPreview();
                    });

                    elPreviewBody.appendChild(tr);
                });
            }

            if (elSummary) {
                if (preview.errorCount > 0) {
                    elSummary.textContent = t(
                        'batch_rename.summary_errors',
                        `${preview.changedCount} ready, ${preview.errorCount} issue(s)`,
                        { ready: preview.changedCount, errors: preview.errorCount }
                    );
                    elSummary.classList.add('has-error');
                } else {
                    elSummary.textContent = t(
                        'batch_rename.summary_ready',
                        `${preview.changedCount} file(s) will be renamed`,
                        { count: preview.changedCount }
                    );
                    elSummary.classList.remove('has-error');
                }
            }

            if (elConfirmBtn) {
                elConfirmBtn.disabled = state.busy || !preview.canApply;
            }
        };

        const renderTabs = () => {
            const isStructure = state.mode === 'structure';
            if (elTabStructure) elTabStructure.classList.toggle('active', isStructure);
            if (elTabFixed) elTabFixed.classList.toggle('active', !isStructure);
            if (elPanelStructure) elPanelStructure.classList.toggle('hidden', !isStructure);
            if (elPanelFixed) elPanelFixed.classList.toggle('hidden', isStructure);
            if (elFixedNumFields) {
                elFixedNumFields.classList.toggle('hidden', state.fixedSequence.seqType !== 'numeric');
            }
            if (elCustomExt) {
                elCustomExt.classList.toggle('hidden', state.extMode !== 'replace');
            }
        };

        const renderAll = () => {
            renderTabs();
            if (elLcsRow) {
                const hasLcs = Boolean(state.structure.lcs && state.structure.lcs.length >= 2);
                elLcsRow.classList.toggle('hidden', !hasLcs);
                if (elLcsToken) elLcsToken.textContent = state.structure.lcs || '';
            }
            renderChips();
            renderAffixRules();
            renderRegexRules();
            renderPreview();
        };

        // Wire controls
        bind(elTabStructure, 'click', () => {
            state.mode = 'structure';
            state.manualOverrides = null;
            renderTabs();
            renderPreview();
        });
        bind(elTabFixed, 'click', () => {
            state.mode = 'fixed';
            state.manualOverrides = null;
            renderTabs();
            renderPreview();
        });
        bind(elLcsInput, 'input', () => {
            state.manualOverrides = null;
            state.lcsReplacement = elLcsInput.value;
            state.useLcsReplace = elLcsInput.value !== '';
            renderPreview();
        });
        bind(elAddTextAffix, 'click', () => {
            state.manualOverrides = null;
            state.affixRules.push({
                id: `rule_${nextRuleId++}`,
                kind: 'text',
                position: 'suffix',
                text: '',
                separator: '_',
                enabled: true,
            });
            renderAffixRules();
            renderPreview();
        });
        const addSeqAffix = () => {
            state.manualOverrides = null;
            state.affixRules.push({
                id: `rule_${nextRuleId++}`,
                kind: 'sequence',
                position: 'suffix',
                seqType: 'numeric',
                start: 1,
                step: 1,
                padWidth: 2,
                separator: '_',
                enabled: true,
            });
            renderAffixRules();
            renderPreview();
        };
        bind(elAddSeqAffix, 'click', addSeqAffix);
        bind(elDupQuickSeq, 'click', addSeqAffix);
        bind(elAddRegex, 'click', () => {
            state.manualOverrides = null;
            state.regexRules.push({
                id: `rx_${nextRuleId++}`,
                pattern: '',
                replacement: '',
                caseInsensitive: false,
            });
            renderRegexRules();
            renderPreview();
        });
        bind(elExtMode, 'change', () => {
            state.manualOverrides = null;
            const prevInclude = state.extMode === 'include_in_stem';
            state.extMode = elExtMode.value || 'keep';
            const nextInclude = state.extMode === 'include_in_stem';
            if (prevInclude !== nextInclude) {
                state.structure = BatchRenameEngine.analyzeStructure(
                    origItems.map((it) => it.name),
                    { includeExtension: nextInclude }
                );
                state.chips = state.structure.chips.map((c) => ({ ...c }));
            }
            renderAll();
        });
        bind(elCustomExt, 'input', () => {
            state.manualOverrides = null;
            state.customExt = elCustomExt.value;
            renderPreview();
        });
        bind(elFixedBase, 'input', () => {
            state.manualOverrides = null;
            state.fixedBaseName = elFixedBase.value;
            renderPreview();
        });
        bind(elFixedSeqType, 'change', () => {
            state.manualOverrides = null;
            state.fixedSequence.seqType = elFixedSeqType.value || 'numeric';
            renderTabs();
            renderPreview();
        });
        bind(elFixedStart, 'input', () => {
            state.manualOverrides = null;
            state.fixedSequence.start = Number(elFixedStart.value);
            renderPreview();
        });
        bind(elFixedStep, 'input', () => {
            state.manualOverrides = null;
            state.fixedSequence.step = Number(elFixedStep.value) || 1;
            renderPreview();
        });
        bind(elFixedPad, 'input', () => {
            state.manualOverrides = null;
            state.fixedSequence.padWidth = Math.max(0, Math.min(8, Number(elFixedPad.value) || 0));
            renderPreview();
        });
        bind(elFixedPos, 'change', () => {
            state.manualOverrides = null;
            state.fixedSequence.position = elFixedPos.value === 'prefix' ? 'prefix' : 'suffix';
            renderPreview();
        });
        bind(elFixedSep, 'change', () => {
            state.manualOverrides = null;
            state.fixedSequence.separator = elFixedSep.value;
            renderPreview();
        });
        bind(elReverseBtn, 'click', () => {
            state.manualOverrides = null;
            state.orderedItems.reverse();
            renderPreview();
        });
        bind(elResetBtn, 'click', () => {
            state = makeInitialState();
            if (elLcsInput) elLcsInput.value = '';
            if (elExtMode) elExtMode.value = 'keep';
            if (elCustomExt) elCustomExt.value = '';
            if (elFixedBase) elFixedBase.value = state.fixedBaseName;
            if (elFixedSeqType) elFixedSeqType.value = 'numeric';
            if (elFixedStart) elFixedStart.value = '1';
            if (elFixedStep) elFixedStep.value = '1';
            if (elFixedPad) elFixedPad.value = '2';
            if (elFixedPos) elFixedPos.value = 'suffix';
            if (elFixedSep) elFixedSep.value = '_';
            renderAll();
        });
        bind(elAutoDisambigBtn, 'click', () => {
            const preview = computeCurrentPreview();
            const resolved = BatchRenameEngine.autoDisambiguate(preview.rows, existingSiblingNamesByFolder);
            const map = new Map();
            preview.rows.forEach((r, idx) => map.set(String(r.id), resolved[idx]));
            state.manualOverrides = map;
            renderPreview();
        });
        bind(elCancelBtn, 'click', closeModal);
        bind(elCloseBtn, 'click', closeModal);
        if (typeof UIManager !== 'undefined' && typeof UIManager.bindBackdropClose === 'function') {
            BatchRenameView._cleanupFns.push(
                UIManager.bindBackdropClose(modal, closeModal, { canClose: () => !state.busy, stopPropagation: true })
            );
        } else {
            bind(modal, 'click', (e) => {
                if (e.target === modal && !state.busy) closeModal();
            });
        }
        const onKeyDown = (e) => {
            if (e.key === 'Escape' && !state.busy) {
                e.preventDefault();
                closeModal();
            }
        };
        document.addEventListener('keydown', onKeyDown);
        BatchRenameView._cleanupFns.push(() => document.removeEventListener('keydown', onKeyDown));

        bind(elConfirmBtn, 'click', async () => {
            const preview = computeCurrentPreview();
            if (!preview.canApply || state.busy) return;
            const changedEntries = preview.rows
                .filter((r) => r.status === 'ok' && r.newName !== r.oldName)
                .map((r) => ({ id: r.id, old_name: r.oldName, new_name: r.newName, folder_id: r.folder_id, type: 'file' }));
            if (changedEntries.length === 0) return;
            state.busy = true;
            if (elConfirmBtn) elConfirmBtn.disabled = true;
            try {
                if (typeof onConfirmCb === 'function') {
                    const ok = await onConfirmCb(changedEntries);
                    if (ok !== false) {
                        closeModal();
                        return;
                    }
                } else {
                    closeModal();
                    return;
                }
            } finally {
                state.busy = false;
                if (modal && !modal.classList.contains('hidden')) {
                    renderPreview();
                }
            }
        });

        // Initialize static inputs
        if (elLcsInput) elLcsInput.value = '';
        if (elExtMode) elExtMode.value = 'keep';
        if (elCustomExt) elCustomExt.value = '';
        if (elFixedBase) elFixedBase.value = state.fixedBaseName;
        if (elFixedSeqType) elFixedSeqType.value = 'numeric';
        if (elFixedStart) elFixedStart.value = '1';
        if (elFixedStep) elFixedStep.value = '1';
        if (elFixedPad) elFixedPad.value = '2';
        if (elFixedPos) elFixedPos.value = 'suffix';
        if (elFixedSep) elFixedSep.value = '_';

        renderAll();

        if (typeof UIManager !== 'undefined' && typeof UIManager.toggleModal === 'function') {
            UIManager.toggleModal('batch-rename-modal', true);
        } else {
            modal.classList.remove('hidden');
        }
    },
};

if (typeof window !== 'undefined') {
    window.BatchRenameView = BatchRenameView;
}
