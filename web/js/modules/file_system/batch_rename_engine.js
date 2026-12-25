/**
 * Pure ES6 batch file rename analysis, rule transformation, validation, and conflict engine.
 * Designed with zero DOM dependencies so it runs identically in Qt WebEngine and Node.js vm tests.
 */
const BatchRenameEngine = {
    WINDOWS_RESERVED_NAMES: new Set([
        'CON', 'PRN', 'AUX', 'NUL',
        'COM1', 'COM2', 'COM3', 'COM4', 'COM5', 'COM6', 'COM7', 'COM8', 'COM9',
        'LPT1', 'LPT2', 'LPT3', 'LPT4', 'LPT5', 'LPT6', 'LPT7', 'LPT8', 'LPT9',
    ]),

    /**
     * Split a filename into { stem, ext }, treating dotfiles (.env) and extensionless names as ext: ''.
     */
    splitFilename(name) {
        const str = String(name || '');
        const lastDot = str.lastIndexOf('.');
        if (lastDot <= 0 || lastDot === str.length - 1) {
            return { stem: str, ext: '' };
        }
        return {
            stem: str.slice(0, lastDot),
            ext: str.slice(lastDot),
        };
    },

    /**
     * Validate a target filename against Windows/TDrive naming constraints.
     */
    validateFilename(name) {
        if (typeof name !== 'string' || name.length === 0) {
            return { valid: false, reason: 'empty' };
        }
        if (name === '.' || name === '..') {
            return { valid: false, reason: 'reserved' };
        }
        if (name.length > 255) {
            return { valid: false, reason: 'too_long' };
        }
        if (/[\\/<>:"|?*]/.test(name)) {
            return { valid: false, reason: 'forbidden_char' };
        }
        if (name.endsWith('.') || name.endsWith(' ')) {
            return { valid: false, reason: 'trailing_dot_or_space' };
        }
        const { stem } = BatchRenameEngine.splitFilename(name);
        if (BatchRenameEngine.WINDOWS_RESERVED_NAMES.has(stem.trim().toUpperCase())) {
            return { valid: false, reason: 'reserved' };
        }
        return { valid: true, reason: null };
    },

    /**
     * Tokenize a stem preserving bracketed tags and delimiter runs as intact tokens.
     */
    tokenizeStem(stem) {
        const str = String(stem || '');
        if (!str) return [];
        const tokens = [];
        const pattern = /(\[[^\]]*\]|\([^)]*\)|【[^】]*】|\{[^}]*\}|[_\-\s.]+|[^\[\]()【】{}_\-\s.]+)/g;
        let match;
        while ((match = pattern.exec(str)) !== null) {
            if (match[0]) {
                tokens.push(match[0]);
            }
        }
        return tokens;
    },

    /**
     * Find the longest common substring (length >= 2) shared by all input strings.
     */
    findLongestCommonSubstring(strings) {
        if (!Array.isArray(strings) || strings.length < 2) return '';
        const cleaned = strings.map((s) => String(s || ''));
        if (cleaned.some((s) => s.length < 2)) return '';

        let shortest = cleaned[0];
        for (let i = 1; i < cleaned.length; i++) {
            if (cleaned[i].length < shortest.length) {
                shortest = cleaned[i];
            }
        }

        const len = shortest.length;
        // Binary search length would be faster for huge names, but stems are <= 255 chars.
        for (let subLen = len; subLen >= 2; subLen--) {
            const seen = new Set();
            for (let start = 0; start <= len - subLen; start++) {
                const candidate = shortest.slice(start, start + subLen);
                if (seen.has(candidate)) continue;
                seen.add(candidate);
                let allMatch = true;
                for (let j = 0; j < cleaned.length; j++) {
                    if (!cleaned[j].includes(candidate)) {
                        allMatch = false;
                        break;
                    }
                }
                if (allMatch) {
                    return candidate;
                }
            }
        }
        return '';
    },

    /**
     * Analyze repeating literal structure tokens and variable spans across selected filenames.
     */
    analyzeStructure(filenames, options = { includeExtension: false }) {
        const list = Array.isArray(filenames) ? filenames.map((n) => String(n || '')) : [];
        if (list.length < 2) {
            const single = list.length === 1
                ? (options && options.includeExtension ? list[0] : BatchRenameEngine.splitFilename(list[0]).stem)
                : '';
            return {
                chips: single
                    ? [{ id: 'chip_var_0', kind: 'variable', text: single, originalText: single, index: 0, removed: false, replacement: null }]
                    : [],
                perFileVariables: single ? [[single]] : [],
                lcs: '',
            };
        }

        const targets = list.map((name) =>
            options && options.includeExtension ? name : BatchRenameEngine.splitFilename(name).stem
        );
        const tokenLists = targets.map((t) => BatchRenameEngine.tokenizeStem(t));
        const lcs = BatchRenameEngine.findLongestCommonSubstring(targets);
        const minCount = Math.max(2, Math.ceil(list.length * 0.5));

        const isDelimiter = (tok) => /^[_\-\s.]+$/.test(tok);

        // Count unique file occurrences per non-delimiter token.
        const freq = new Map();
        const firstPosSum = new Map();
        const firstPosCount = new Map();
        for (const toks of tokenLists) {
            const seenInFile = new Set();
            toks.forEach((tok, idx) => {
                if (isDelimiter(tok)) return;
                if (!seenInFile.has(tok)) {
                    seenInFile.add(tok);
                    freq.set(tok, (freq.get(tok) || 0) + 1);
                    firstPosSum.set(tok, (firstPosSum.get(tok) || 0) + idx);
                    firstPosCount.set(tok, (firstPosCount.get(tok) || 0) + 1);
                }
            });
        }

        // Select repeating tokens ordered by average position, ensuring consistent relative order.
        const candidates = [];
        for (const [tok, count] of freq.entries()) {
            if (count >= minCount) {
                candidates.push({
                    tok,
                    count,
                    avgPos: firstPosSum.get(tok) / firstPosCount.get(tok),
                });
            }
        }
        candidates.sort((a, b) => a.avgPos - b.avgPos || b.count - a.count || b.tok.length - a.tok.length);

        const anchors = [];
        for (const cand of candidates) {
            if (anchors.length === 0) {
                anchors.push(cand.tok);
                continue;
            }
            // Keep candidate only if it appears strictly after the previous anchor in >= minCount files.
            const prev = anchors[anchors.length - 1];
            let orderedHits = 0;
            for (const toks of tokenLists) {
                const prevIdx = toks.indexOf(prev);
                if (prevIdx !== -1) {
                    const nextIdx = toks.indexOf(cand.tok, prevIdx + 1);
                    if (nextIdx !== -1) orderedHits++;
                }
            }
            if (orderedHits >= minCount) {
                anchors.push(cand.tok);
            }
        }

        if (anchors.length === 0) {
            return {
                chips: [{
                    id: 'chip_var_0',
                    kind: 'variable',
                    text: '{#}',
                    originalText: '{#}',
                    index: 0,
                    removed: false,
                    replacement: null,
                }],
                perFileVariables: targets.map((t) => [t]),
                lcs,
            };
        }

        // Extract per-file segments between anchors (anchors.length + 1 variable slots).
        const slotCount = anchors.length + 1;
        const perFileSlots = tokenLists.map(() => new Array(slotCount).fill(''));
        const anchorPresent = new Array(anchors.length).fill(0);

        tokenLists.forEach((toks, fileIdx) => {
            let cursor = 0;
            for (let aIdx = 0; aIdx < anchors.length; aIdx++) {
                const anchor = anchors[aIdx];
                const foundIdx = toks.indexOf(anchor, cursor);
                if (foundIdx === -1) {
                    // Anchor absent in this file: leave its slot empty and keep scanning forward.
                    continue;
                }
                anchorPresent[aIdx]++;
                const between = toks.slice(cursor, foundIdx).join('');
                perFileSlots[fileIdx][aIdx] = between;
                cursor = foundIdx + 1;
            }
            perFileSlots[fileIdx][anchors.length] = toks.slice(cursor).join('');
        });

        // Build chip sequence: [var_0, lit_0, var_1, lit_1, ... var_N] omitting always-empty variable slots.
        const chips = [];
        const perFileVariables = list.map(() => []);
        let varIndex = 0;

        for (let slotIdx = 0; slotIdx < slotCount; slotIdx++) {
            const values = perFileSlots.map((slots) => slots[slotIdx]);
            const hasAny = values.some((v) => v.length > 0);
            if (hasAny) {
                const allSame = values.every((v) => v === values[0]);
                const sample = values.find((v) => v.length > 0) || '';
                if (allSame && !isDelimiter(sample)) {
                    chips.push({
                        id: `chip_lit_slot_${slotIdx}`,
                        kind: 'literal',
                        text: sample,
                        originalText: sample,
                        index: slotIdx,
                        removed: false,
                        replacement: null,
                    });
                } else {
                    const currentVarIdx = varIndex++;
                    chips.push({
                        id: `chip_var_${currentVarIdx}`,
                        kind: 'variable',
                        text: sample || '{#}',
                        originalText: sample || '{#}',
                        index: currentVarIdx,
                        removed: false,
                        replacement: null,
                    });
                    values.forEach((v, fIdx) => {
                        perFileVariables[fIdx].push(v);
                    });
                }
            }
            if (slotIdx < anchors.length && anchorPresent[slotIdx] > 0) {
                chips.push({
                    id: `chip_lit_${slotIdx}`,
                    kind: 'literal',
                    text: anchors[slotIdx],
                    originalText: anchors[slotIdx],
                    index: slotIdx,
                    removed: false,
                    replacement: null,
                });
            }
        }

        // Collapse leading/trailing or purely empty variable-only degenerate cases cleanly.
        if (chips.length === 0) {
            return {
                chips: [{
                    id: 'chip_var_0',
                    kind: 'variable',
                    text: '{#}',
                    originalText: '{#}',
                    index: 0,
                    removed: false,
                    replacement: null,
                }],
                perFileVariables: targets.map((t) => [t]),
                lcs,
            };
        }

        return { chips, perFileVariables, lcs };
    },

    /**
     * Format a sequential token at 0-based row index using numeric or alphabetic rules.
     */
    formatSequenceValue(index, rule = {}) {
        const idx = Math.max(0, Number(index) || 0);
        const seqType = rule.seqType || 'numeric';
        if (seqType === 'alpha_upper' || seqType === 'alpha_lower') {
            let num = idx;
            let result = '';
            const baseCode = seqType === 'alpha_upper' ? 65 : 97;
            do {
                result = String.fromCharCode(baseCode + (num % 26)) + result;
                num = Math.floor(num / 26) - 1;
            } while (num >= 0);
            return result;
        }
        const start = Number.isFinite(Number(rule.start)) ? Math.floor(Number(rule.start)) : 1;
        const step = Number.isFinite(Number(rule.step)) && Number(rule.step) !== 0 ? Math.floor(Number(rule.step)) : 1;
        const padWidth = Math.max(0, Math.min(10, Math.floor(Number(rule.padWidth) || 0)));
        const value = start + idx * step;
        const sign = value < 0 ? '-' : '';
        const absStr = String(Math.abs(value));
        return sign + (padWidth > 0 ? absStr.padStart(padWidth, '0') : absStr);
    },

    /**
     * Join an affix token to base text using the selected separator strategy.
     */
    applySeparator(base, token, position = 'suffix', separator = '_') {
        const baseStr = String(base || '');
        const tokStr = String(token || '');
        if (!tokStr) return baseStr;
        if (separator === '()') {
            const wrapped = `(${tokStr})`;
            if (!baseStr) return wrapped;
            return position === 'prefix' ? `${wrapped} ${baseStr}` : `${baseStr} ${wrapped}`;
        }
        const sep = typeof separator === 'string' ? separator : '';
        if (!baseStr) return tokStr;
        return position === 'prefix' ? `${tokStr}${sep}${baseStr}` : `${baseStr}${sep}${tokStr}`;
    },

    /**
     * Compute full rename preview rows, validation statuses, duplicate guards, and regex errors.
     */
    computePreview(items, config = {}, existingSiblingNamesByFolder = new Map()) {
        const list = Array.isArray(items) ? items : [];
        if (list.length < 2) {
            return {
                rows: [],
                changedCount: 0,
                errorCount: 0,
                hasFullDuplicates: false,
                requiresAffixForDuplicates: false,
                regexErrors: {},
                canApply: false,
            };
        }

        const mode = config.mode === 'fixed' ? 'fixed' : 'structure';
        const extMode = config.extMode || 'keep'; // 'keep' | 'replace' | 'include_in_stem'
        const customExt = typeof config.customExt === 'string' ? config.customExt.trim() : '';
        const affixRules = Array.isArray(config.affixRules) ? config.affixRules : [];
        const regexRules = Array.isArray(config.regexRules) ? config.regexRules : [];
        const regexErrors = {};

        // Pre-compile regex rules once so invalid patterns report inline without throwing.
        const compiledRegexes = [];
        regexRules.forEach((rule, idx) => {
            if (!rule || !rule.pattern) return;
            const flags = rule.flags || (rule.caseInsensitive ? 'gi' : 'g');
            try {
                compiledRegexes.push({
                    regex: new RegExp(rule.pattern, flags.includes('g') ? flags : `${flags}g`),
                    replacement: typeof rule.replacement === 'string' ? rule.replacement : '',
                });
            } catch (err) {
                regexErrors[rule.id || String(idx)] = err && err.message ? err.message : 'Invalid regular expression';
            }
        });

        const structure = config.structure || null;
        const chips = Array.isArray(config.chips)
            ? config.chips
            : (structure && Array.isArray(structure.chips) ? structure.chips : []);
        const lcsTarget = config.lcsTarget || (structure ? structure.lcs : '');
        const lcsReplacement = typeof config.lcsReplacement === 'string' ? config.lcsReplacement : null;

        const includeExtInStem = extMode === 'include_in_stem';
        const activeNormalizedExt = customExt
            ? (customExt.startsWith('.') ? customExt : `.${customExt}`)
            : '';

        const rows = list.map((item, rowIndex) => {
            const oldName = String(item.name || '');
            const folderId = item.parent_id !== undefined && item.parent_id !== null
                ? Number(item.parent_id)
                : (item.folder_id !== undefined && item.folder_id !== null ? Number(item.folder_id) : 0);
            const split = BatchRenameEngine.splitFilename(oldName);
            const varList = structure && Array.isArray(structure.perFileVariables)
                ? (structure.perFileVariables[rowIndex] || [])
                : [];

            let stem = '';
            if (mode === 'fixed') {
                const fixedBase = typeof config.fixedBaseName === 'string' ? config.fixedBaseName : '';
                const seqRule = config.fixedSequence || { seqType: 'numeric', start: 1, step: 1, padWidth: 2, position: 'suffix', separator: '_' };
                const seqToken = BatchRenameEngine.formatSequenceValue(rowIndex, seqRule);
                stem = BatchRenameEngine.applySeparator(
                    fixedBase,
                    seqToken,
                    seqRule.position || 'suffix',
                    seqRule.separator !== undefined ? seqRule.separator : '_'
                );
            } else {
                // Reconstruct stem from non-removed chips in current dragged order.
                const parts = [];
                for (const chip of chips) {
                    if (!chip || chip.removed) continue;
                    if (chip.kind === 'variable') {
                        const rawVal = varList[chip.index] !== undefined ? varList[chip.index] : '';
                        const val = typeof chip.replacement === 'string' ? chip.replacement : rawVal;
                        parts.push(val);
                    } else {
                        const val = typeof chip.replacement === 'string' ? chip.replacement : (chip.text || '');
                        parts.push(val);
                    }
                }
                stem = parts.join('');

                // Apply LCS quick replacement if user provided a replacement string.
                if (lcsTarget && lcsReplacement !== null && lcsTarget.length >= 2) {
                    stem = stem.split(lcsTarget).join(lcsReplacement);
                }

                // Apply stacked affix rules in order.
                for (const rule of affixRules) {
                    if (!rule || rule.enabled === false) continue;
                    const token = rule.kind === 'sequence'
                        ? BatchRenameEngine.formatSequenceValue(rowIndex, rule)
                        : String(rule.text || '');
                    if (!token) continue;
                    stem = BatchRenameEngine.applySeparator(
                        stem,
                        token,
                        rule.position === 'prefix' ? 'prefix' : 'suffix',
                        rule.separator !== undefined ? rule.separator : ''
                    );
                }
            }

            // Apply custom regex rules from Advanced Settings.
            for (const entry of compiledRegexes) {
                stem = stem.replace(entry.regex, entry.replacement);
            }

            let newName = stem;
            if (extMode === 'replace') {
                newName = `${stem}${activeNormalizedExt}`;
            } else if (!includeExtInStem) {
                newName = `${stem}${split.ext}`;
            }

            return {
                id: item.id,
                folder_id: folderId,
                oldName,
                newName,
                status: 'ok',
                reason: null,
            };
        });

        // Build per-folder batch maps for duplicate and external collision checks.
        const batchIdsByFolder = new Map();
        const targetCountsByFolder = new Map();
        for (const row of rows) {
            if (!batchIdsByFolder.has(row.folder_id)) {
                batchIdsByFolder.set(row.folder_id, new Set());
                targetCountsByFolder.set(row.folder_id, new Map());
            }
            batchIdsByFolder.get(row.folder_id).add(Number(row.id));
            const counts = targetCountsByFolder.get(row.folder_id);
            counts.set(row.newName, (counts.get(row.newName) || 0) + 1);
        }

        // Normalize existing sibling names map so callers may pass Map<folderId, Set|Array> or plain Object (cross-realm safe).
        const getSiblingSet = (folderId) => {
            if (!existingSiblingNamesByFolder) return new Set();
            let raw;
            if (typeof existingSiblingNamesByFolder.get === 'function') {
                raw = existingSiblingNamesByFolder.get(folderId) ?? existingSiblingNamesByFolder.get(String(folderId));
            } else if (typeof existingSiblingNamesByFolder === 'object') {
                raw = existingSiblingNamesByFolder[folderId] ?? existingSiblingNamesByFolder[String(folderId)];
            }
            if (!raw) return new Set();
            if (typeof raw.has === 'function') return raw;
            return new Set(Array.isArray(raw) ? raw : []);
        };

        // Include old names of items in the same folder that stay inside the batch as allowed targets (swap/shift safe).
        const batchOldNamesByFolder = new Map();
        for (const row of rows) {
            if (!batchOldNamesByFolder.has(row.folder_id)) {
                batchOldNamesByFolder.set(row.folder_id, new Set());
            }
            batchOldNamesByFolder.get(row.folder_id).add(row.oldName);
        }

        let changedCount = 0;
        let errorCount = 0;
        let duplicateCount = 0;

        for (const row of rows) {
            const validation = BatchRenameEngine.validateFilename(row.newName);
            const counts = targetCountsByFolder.get(row.folder_id);
            const isDuplicate = (counts.get(row.newName) || 0) > 1;
            const siblingSet = getSiblingSet(row.folder_id);
            const batchOldNames = batchOldNamesByFolder.get(row.folder_id);
            const isExternalConflict = siblingSet.has(row.newName) && !batchOldNames.has(row.newName);

            if (!validation.valid) {
                row.status = 'invalid';
                row.reason = validation.reason;
                errorCount++;
            } else if (isDuplicate) {
                row.status = 'duplicate';
                row.reason = 'duplicate_in_batch';
                errorCount++;
                duplicateCount++;
            } else if (isExternalConflict) {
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

        const hasFullDuplicates = duplicateCount > 0;
        const hasRegexError = Object.keys(regexErrors).length > 0;
        const hasSequenceAffix = mode === 'fixed' || affixRules.some((r) => r && r.enabled !== false && r.kind === 'sequence');
        const requiresAffixForDuplicates = hasFullDuplicates && !hasSequenceAffix;

        return {
            rows,
            changedCount,
            errorCount,
            hasFullDuplicates,
            requiresAffixForDuplicates,
            regexErrors,
            canApply: changedCount > 0 && errorCount === 0 && !hasRegexError,
        };
    },

    /**
     * Append ' (1)', ' (2)', ... before extension only to colliding/duplicate preview targets.
     */
    autoDisambiguate(previewRows, existingSiblingNamesByFolder = new Map()) {
        const rows = Array.isArray(previewRows) ? previewRows.map((r) => ({ ...r })) : [];
        const getSiblingSet = (folderId) => {
            if (!existingSiblingNamesByFolder) return new Set();
            let raw;
            if (typeof existingSiblingNamesByFolder.get === 'function') {
                raw = existingSiblingNamesByFolder.get(folderId) ?? existingSiblingNamesByFolder.get(String(folderId));
            } else if (typeof existingSiblingNamesByFolder === 'object') {
                raw = existingSiblingNamesByFolder[folderId] ?? existingSiblingNamesByFolder[String(folderId)];
            }
            if (!raw) return new Set();
            return typeof raw.has === 'function' ? new Set(raw) : new Set(Array.isArray(raw) ? raw : []);
        };

        const batchOldByFolder = new Map();
        const usedByFolder = new Map();
        const countsByFolder = new Map();

        for (const row of rows) {
            const fid = Number(row.folder_id || 0);
            if (!batchOldByFolder.has(fid)) {
                batchOldByFolder.set(fid, new Set());
                usedByFolder.set(fid, new Set());
                countsByFolder.set(fid, new Map());
            }
            batchOldByFolder.get(fid).add(row.oldName);
            const cmap = countsByFolder.get(fid);
            cmap.set(row.newName, (cmap.get(row.newName) || 0) + 1);
        }

        // Reserve non-colliding names first so they stay untouched.
        const resolved = new Array(rows.length);
        for (let i = 0; i < rows.length; i++) {
            const row = rows[i];
            const fid = Number(row.folder_id || 0);
            const cmap = countsByFolder.get(fid);
            const siblings = getSiblingSet(fid);
            const batchOld = batchOldByFolder.get(fid);
            const used = usedByFolder.get(fid);
            const externalConflict = siblings.has(row.newName) && !batchOld.has(row.newName);
            if ((cmap.get(row.newName) || 0) === 1 && !externalConflict && !used.has(row.newName)) {
                used.add(row.newName);
                resolved[i] = row.newName;
            } else {
                resolved[i] = null;
            }
        }

        for (let i = 0; i < rows.length; i++) {
            if (resolved[i] !== null) continue;
            const row = rows[i];
            const fid = Number(row.folder_id || 0);
            const siblings = getSiblingSet(fid);
            const batchOld = batchOldByFolder.get(fid);
            const used = usedByFolder.get(fid);

            const baseCandidate = row.newName;
            const isOccupied = (candidate) =>
                used.has(candidate) || (siblings.has(candidate) && !batchOld.has(candidate));

            if (!isOccupied(baseCandidate)) {
                used.add(baseCandidate);
                resolved[i] = baseCandidate;
                continue;
            }

            const { stem, ext } = BatchRenameEngine.splitFilename(baseCandidate);
            let counter = 1;
            let candidate = `${stem} (${counter})${ext}`;
            while (isOccupied(candidate)) {
                counter++;
                candidate = `${stem} (${counter})${ext}`;
            }
            used.add(candidate);
            resolved[i] = candidate;
        }

        return resolved;
    },
};

if (typeof window !== 'undefined') {
    window.BatchRenameEngine = BatchRenameEngine;
}
if (typeof module !== 'undefined' && module.exports) {
    module.exports = BatchRenameEngine;
}
