/**
 * @fileoverview Telegram Desktop-style message renderer for #page-telegram.
 * Produces DOM-only markup (no raw HTML injection) for the Timeline and Grid
 * views, including albums, reply quotes, polls, link previews, stickers,
 * inline audio/voice cards, document cards, and smart multi-select badges.
 */
const TelegramMessageRenderer = {
    _IMAGE_FILE_EXTENSIONS: new Set([
        'jpg', 'jpeg', 'png', 'gif', 'webp', 'bmp', 'tif', 'tiff',
        'heic', 'heif', 'avif', 'svg', 'ico', 'jfif',
    ]),

    /** Return True when a document message carries an image file sent uncompressed as a file. */
    isImageFileDocument(msg) {
        if (!msg) return false;
        const subtype = String(msg.media_subtype || '').toLowerCase();
        const mediaType = String(msg.media_type || '').toLowerCase();
        if (subtype === 'sticker') return false;
        const isDoc = subtype === 'document' || (!subtype && mediaType === 'document');
        if (!isDoc) return false;
        const mime = String(msg.mime_type || '').toLowerCase();
        if (mime.startsWith('image/')) return true;
        const name = String(msg.file_name || '');
        const dotIdx = name.lastIndexOf('.');
        if (dotIdx >= 0 && dotIdx < name.length - 1) {
            const ext = name.slice(dotIdx + 1).toLowerCase();
            if (this._IMAGE_FILE_EXTENSIONS.has(ext)) return true;
        }
        return false;
    },

    /** Classify visual media into inline photo, non-previewable image file, or unified document. */
    classifyVisualMediaKind(msg) {
        if (!msg) return null;
        const subtype = String(msg.media_subtype || '').toLowerCase();
        const mediaType = String(msg.media_type || '').toLowerCase();
        if (subtype === 'sticker') return null;
        if (subtype === 'photo' || (!subtype && mediaType === 'photo')) return 'photo';
        if (this.isImageFileDocument(msg)) return 'image-file';
        if (subtype === 'document' || (!subtype && mediaType === 'document')) return 'file';
        return null;
    },

    /** Create an element with optional class and text content. */
    _el(tag, className, text) {
        const el = document.createElement(tag);
        if (className) el.className = className;
        if (text !== undefined && text !== null) el.textContent = String(text);
        return el;
    },

    /** Resolve a localized string from ctx.t with a fallback. */
    _t(ctx, key, fallback) {
        const fn = ctx && typeof ctx.t === 'function' ? ctx.t : null;
        if (fn) {
            const val = fn(key, fallback);
            if (val && val !== key) return val;
        }
        return fallback;
    },

    /** Resolve bytes formatting through UIManager when available. */
    _formatBytes(bytes) {
        const num = Number(bytes) || 0;
        if (num <= 0) return '';
        if (typeof UIManager !== 'undefined' && UIManager && typeof UIManager.formatBytes === 'function') {
            return UIManager.formatBytes(num);
        }
        const units = ['B', 'KB', 'MB', 'GB', 'TB'];
        let idx = 0;
        let value = num;
        while (value >= 1024 && idx < units.length - 1) {
            value /= 1024;
            idx += 1;
        }
        return `${parseFloat(value.toFixed(1))} ${units[idx]}`;
    },

    /** Format a compact resolution label from media dimensions. */
    _formatResolutionTag(width, height) {
        const w = Number(width);
        const h = Number(height);
        if (!(w > 0) || !(h > 0)) return '';
        const minDim = Math.min(w, h);
        if (minDim >= 2160) return '4K';
        if (minDim >= 1440) return '2K';
        if (minDim >= 1080) return '1080p';
        if (minDim >= 720) return '720p';
        return `${w}×${h}`;
    },

    /** Extract a short uppercase file extension from a filename or MIME type. */
    _extractExtTag(fileName, mimeType) {
        const name = String(fileName || '').trim();
        const dot = name.lastIndexOf('.');
        if (dot > 0 && dot < name.length - 1) {
            const ext = name.slice(dot + 1).toUpperCase();
            if (/^[A-Z0-9]{1,4}$/.test(ext)) return ext;
        }
        const mime = String(mimeType || '').toLowerCase().split(';')[0].trim();
        const mimeMap = {
            'video/mp4': 'MP4',
            'video/x-matroska': 'MKV',
            'image/jpeg': 'JPG',
            'image/png': 'PNG',
            'image/webp': 'WEBP',
            'application/pdf': 'PDF',
        };
        if (mimeMap[mime]) return mimeMap[mime];
        const slash = mime.indexOf('/');
        if (slash >= 0) {
            const suffix = mime.slice(slash + 1).replace(/^x-/, '').toUpperCase();
            if (/^[A-Z0-9]{1,4}$/.test(suffix)) return suffix;
        }
        return '';
    },

    /** Build a compact pill that summarizes resolution and file extension. */
    _makeMediaInfoBadge(text) {
        const value = String(text || '').trim();
        if (!value) return null;
        return this._el('span', 'tg-media-badge tg-media-info-badge', value);
    },

    /** Return True when the user currently has a non-empty text selection. */
    _hasTextSelection() {
        return Boolean(typeof window !== 'undefined' && window.getSelection && window.getSelection().toString().length > 0);
    },
    /** Return True while the active multi-select mode has at least one selected item. */
    _isSelecting(ctx) {
        return Boolean(ctx && typeof ctx.isSelecting === 'function' && ctx.isSelecting());
    },

    /** Consume the click that immediately follows a triggered long-press once. */
    _consumeLongPress(el, event) {
        if (!el || el.dataset.tgLongPressed !== '1') return false;
        delete el.dataset.tgLongPressed;
        if (event) {
            event.preventDefault();
            event.stopPropagation();
            if (typeof event.stopImmediatePropagation === 'function') event.stopImmediatePropagation();
        }
        return true;
    },

    /** Hide a selection circle on hover immediately after unchecking until mouseleave. */
    _markJustDeselected(host) {
        if (!host) return;
        host.classList.add('just-deselected');
        if (host._tgDeselectCleanup) {
            host.removeEventListener('mouseleave', host._tgDeselectCleanup);
        }
        const cleanup = () => {
            host.classList.remove('just-deselected');
            host.removeEventListener('mouseleave', cleanup);
            host._tgDeselectCleanup = null;
        };
        host._tgDeselectCleanup = cleanup;
        host.addEventListener('mouseleave', cleanup);
    },

    /** Clear a stale just-deselected hover suppression when a host becomes selected again. */
    _clearJustDeselected(host) {
        if (!host) return;
        host.classList.remove('just-deselected');
        if (host._tgDeselectCleanup) {
            host.removeEventListener('mouseleave', host._tgDeselectCleanup);
            host._tgDeselectCleanup = null;
        }
    },

    /** Resolve the closest row/card host that owns selection hover suppression classes. */
    _selectionHost(el) {
        if (!el || typeof el.closest !== 'function') return el || null;
        return el.closest('.tg-msg-row, .tg-grid-card, .tg-album-tile') || el;
    },

    /** Apply a selection toggle and immediately hide the hover circle when deselecting. */
    _toggleSelectionWithPolish(el, msg, ctx, explicitChecked = null) {
        if (!msg || !ctx || typeof ctx.onToggleSelect !== 'function') return;
        const key = `${msg.chat_id}:${msg.msg_id}`;
        let nextChecked;
        if (explicitChecked === null || explicitChecked === undefined) {
            const currently = ctx.selectedMap && typeof ctx.selectedMap.has === 'function'
                ? ctx.selectedMap.has(key)
                : Boolean(el && el.classList && el.classList.contains('selected'));
            nextChecked = !currently;
        } else {
            nextChecked = Boolean(explicitChecked);
        }
        ctx.onToggleSelect(msg, nextChecked);
        const host = this._selectionHost(el);
        if (nextChecked) {
            this._clearJustDeselected(host);
        } else {
            this._markJustDeselected(host);
        }
    },

    /** Bind the shared right-click hook on a row/card-like element. */
    _bindContextMenu(el, msg, ctx) {
        if (!el || !msg) return;
        el.addEventListener('contextmenu', (e) => {
            if (!ctx || typeof ctx.onContextMenu !== 'function') return;
            e.preventDefault();
            e.stopPropagation();
            ctx.onContextMenu(e, msg);
        });
    },

    /** Format a Unix timestamp (seconds) as 24-hour HH:MM local time. */
    formatTime(unixSec) {
        const num = Number(unixSec);
        if (!Number.isFinite(num) || num <= 0) return '';
        const d = new Date(num * 1000);
        const hh = String(d.getHours()).padStart(2, '0');
        const mm = String(d.getMinutes()).padStart(2, '0');
        return `${hh}:${mm}`;
    },

    /** Format a duration in seconds as M:SS or H:MM:SS. */
    formatDuration(sec) {
        const num = Number(sec);
        if (!Number.isFinite(num) || num <= 0) return '0:00';
        const total = Math.floor(num);
        const h = Math.floor(total / 3600);
        const m = Math.floor((total % 3600) / 60);
        const s = total % 60;
        const ss = String(s).padStart(2, '0');
        if (h > 0) return `${h}:${String(m).padStart(2, '0')}:${ss}`;
        return `${m}:${ss}`;
    },

    /** Return a stable local-date key (YYYY-MM-DD) for grouping date dividers. */
    _dayKey(unixSec) {
        const num = Number(unixSec);
        if (!Number.isFinite(num) || num <= 0) return '';
        const d = new Date(num * 1000);
        return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
    },

    /** Format a calendar divider label: Today / Yesterday / YYYY/MM/DD. */
    formatDateDivider(unixSec, tFn) {
        const num = Number(unixSec);
        if (!Number.isFinite(num) || num <= 0) return '';
        const d = new Date(num * 1000);
        const now = new Date();
        const todayKey = `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, '0')}-${String(now.getDate()).padStart(2, '0')}`;
        const key = this._dayKey(num);
        const yest = new Date(now.getFullYear(), now.getMonth(), now.getDate() - 1);
        const yKey = `${yest.getFullYear()}-${String(yest.getMonth() + 1).padStart(2, '0')}-${String(yest.getDate()).padStart(2, '0')}`;
        const tr = (k, fb) => {
            if (typeof tFn === 'function') {
                const val = tFn(k, fb);
                if (val && val !== k) return val;
            }
            return fb;
        };
        if (key === todayKey) return tr('telegram.date_today', 'Today');
        if (key === yKey) return tr('telegram.date_yesterday', 'Yesterday');
        const yyyy = d.getFullYear();
        const mo = String(d.getMonth() + 1).padStart(2, '0');
        const dd = String(d.getDate()).padStart(2, '0');
        return `${yyyy}/${mo}/${dd}`;
    },

    /** Format a dialog-row timestamp: HH:MM today, or a short/older date. */
    formatDialogTime(unixSec, tFn) {
        const num = Number(unixSec);
        if (!Number.isFinite(num) || num <= 0) return '';
        const d = new Date(num * 1000);
        const now = new Date();
        const sameDay = d.getFullYear() === now.getFullYear()
            && d.getMonth() === now.getMonth()
            && d.getDate() === now.getDate();
        if (sameDay) return this.formatTime(num);
        if (d.getFullYear() === now.getFullYear()) {
            return `${d.getMonth() + 1}/${d.getDate()}`;
        }
        return `${d.getFullYear()}/${d.getMonth() + 1}/${d.getDate()}`;
    },

    /** Resolve a localized media label for a subtype/media type key. */
    _mediaLabel(ctx, subtype) {
        const map = {
            photo: ['telegram.media_photo', 'Photo'],
            video: ['telegram.media_video', 'Video'],
            gif: ['telegram.media_gif', 'GIF'],
            voice: ['telegram.media_voice', 'Voice message'],
            audio: ['telegram.media_audio', 'Audio'],
            sticker: ['telegram.media_sticker', 'Sticker'],
            document: ['telegram.media_document', 'File'],
            poll: ['telegram.media_poll', 'Poll'],
        };
        const entry = map[String(subtype || '').toLowerCase()];
        if (!entry) return this._t(ctx, 'telegram.media_document', 'File');
        return this._t(ctx, entry[0], entry[1]);
    },

    /** Compute a pre-allocated media box size from dimensions with safe fallback bounds. */
    _computeMediaBoxSize(width, height, opts = {}) {
        const maxW = Number(opts.maxW) || 340;
        const maxH = Number(opts.maxH) || 340;
        const minW = Number(opts.minW) || 120;
        const minH = Number(opts.minH) || 96;
        const fallbackW = Number(opts.fallbackW) || 260;
        const fallbackH = Number(opts.fallbackH) || 195;
        const w = Number(width);
        const h = Number(height);
        if (!Number.isFinite(w) || !Number.isFinite(h) || w <= 0 || h <= 0) {
            return { width: fallbackW, height: fallbackH };
        }
        const scale = Math.min(maxW / w, maxH / h, 1);
        let targetW = Math.round(w * scale);
        let targetH = Math.round(h * scale);
        if (targetW < minW) {
            const up = minW / Math.max(targetW, 1);
            targetW = minW;
            targetH = Math.min(maxH, Math.round(targetH * up));
        }
        if (targetH < minH) {
            const up = minH / Math.max(targetH, 1);
            targetH = minH;
            targetW = Math.min(maxW, Math.round(targetW * up));
        }
        return {
            width: Math.max(minW, Math.min(maxW, targetW)),
            height: Math.max(minH, Math.min(maxH, targetH)),
        };
    },

    /** Attach shimmer + spinner loading states and fade-in transition to a media thumbnail. */
    _attachProgressiveImage(imgEl, boxEl, msg, fallbackMode, ctx) {
        if (!imgEl || !boxEl) return;
        boxEl.classList.add('is-loading');
        const loader = this._el('div', 'tg-media-loader');
        loader.appendChild(this._el('span', 'tg-media-spinner'));
        boxEl.appendChild(loader);
        imgEl.className = 'tg-media-img';
        imgEl.decoding = 'async';
        const finishLoad = () => {
            boxEl.classList.remove('is-loading');
            boxEl.classList.add('is-loaded');
            const activeLoader = boxEl.querySelector('.tg-media-loader');
            if (activeLoader) activeLoader.remove();
        };
        imgEl.addEventListener('load', finishLoad);
        TelegramMediaViewer.attachThumbFallback(imgEl, msg, boxEl, fallbackMode, (el, prevH) => {
            if (ctx && typeof ctx.onMediaHeightChanged === 'function') {
                ctx.onMediaHeightChanged(el, prevH);
            }
            const bubble = el && el.closest ? el.closest('.tg-bubble') : null;
            if (bubble && !bubble.querySelector('.tg-bubble-footer') && msg) {
                bubble.appendChild(this._buildFooter(msg, 'default'));
            }
        });
        imgEl.src = msg.thumb_url;
        if (imgEl.complete && imgEl.naturalWidth > 0) {
            finishLoad();
        }
    },

    /** Return True when trimmed text contains 1-3 standalone emoji clusters and no text/links. */
    _isEmojiOnlyText(text) {
        const raw = String(text || '').trim();
        if (!raw) return false;
        const compact = raw.replace(/\s+/g, '');
        if (!compact || /[A-Za-z0-9]/.test(compact)) return false;
        try {
            return /^(?:\p{Extended_Pictographic}(?:\uFE0F|\u200D\p{Extended_Pictographic}|[\u{1F3FB}-\u{1F3FF}])*){1,3}$/u.test(compact);
        } catch (_err) {
            return false;
        }
    },

    /** Build a curved inline SVG tail for the last bubble in a sender run. */
    _buildBubbleTail() {
        const ns = 'http://www.w3.org/2000/svg';
        const svg = document.createElementNS(ns, 'svg');
        svg.setAttribute('class', 'tg-bubble-tail');
        svg.setAttribute('viewBox', '0 0 9 16');
        svg.setAttribute('aria-hidden', 'true');
        const path = document.createElementNS(ns, 'path');
        path.setAttribute('d', 'M9 0v16H0c5-1 8-5 9-16z');
        path.setAttribute('fill', 'currentColor');
        svg.appendChild(path);
        return svg;
    },

    /** Group descending messages into chronological timeline rows (date/unread/service/album/message). */
    groupMessagesForTimeline(descMessages, tFn, firstUnreadMsgId = null) {
        const source = Array.isArray(descMessages) ? descMessages.slice() : [];
        source.sort((a, b) => Number(a && a.msg_id) - Number(b && b.msg_id));
        const entries = [];
        let lastDayKey = '';
        const emitDate = (msg) => {
            const num = Number(msg && msg.date);
            if (!Number.isFinite(num) || num <= 0) return;
            const dayKey = this._dayKey(num);
            if (!dayKey || dayKey === lastDayKey) return;
            lastDayKey = dayKey;
            entries.push({
                kind: 'date',
                label: this.formatDateDivider(num, tFn),
                dayKey,
            });
        };
        for (const msg of source) {
            if (!msg) continue;
            emitDate(msg);
            const subtype = String(msg.media_subtype || '').toLowerCase();
            if (subtype === 'service') {
                entries.push({ kind: 'service', msg });
                continue;
            }
            const gid = msg.grouped_id === undefined || msg.grouped_id === null ? '' : String(msg.grouped_id);
            const isAlbumItem = Boolean(gid) && (subtype === 'photo' || subtype === 'video' || subtype === 'gif');
            if (isAlbumItem) {
                const last = entries[entries.length - 1];
                if (last && last.kind === 'album' && last.grouped_id === gid) {
                    last.items.push(msg);
                    if (!last.leadMsg.text && msg.text) last.leadMsg = msg;
                } else {
                    entries.push({
                        kind: 'album',
                        grouped_id: gid,
                        items: [msg],
                        leadMsg: msg,
                    });
                }
                continue;
            }
            entries.push({ kind: 'message', msg });
        }
        const unreadId = Number(firstUnreadMsgId);
        if (Number.isFinite(unreadId) && unreadId > 0) {
            const insertIdx = entries.findIndex((entry) => {
                if (entry.kind === 'date') return false;
                if (entry.kind === 'album') {
                    const minId = Math.min(...entry.items.map((it) => Number(it.msg_id)));
                    return minId >= unreadId;
                }
                return Number(entry.msg && entry.msg.msg_id) >= unreadId;
            });
            if (insertIdx >= 0) {
                entries.splice(insertIdx, 0, { kind: 'unread', msgId: unreadId });
            }
        }
        return entries;
    },

    /** Trim trailing punctuation while preserving balanced parentheses in a URL match. */
    _trimLinkTrailing(url) {
        let candidate = String(url || '');
        while (candidate.length > 0) {
            const last = candidate[candidate.length - 1];
            if (last === '.' || last === ',' || last === ';' || last === ':' || last === '!' || last === '?') {
                candidate = candidate.slice(0, -1);
                continue;
            }
            if (last === ')') {
                const opens = (candidate.match(/\(/g) || []).length;
                const closes = (candidate.match(/\)/g) || []).length;
                if (closes > opens) {
                    candidate = candidate.slice(0, -1);
                    continue;
                }
            }
            break;
        }
        return candidate;
    },

    /** Normalize matched URLs so bare t.me/ links open via the HTTPS route. */
    _normalizeLinkUrl(url) {
        const raw = String(url || '').trim();
        if (!raw) return '';
        if (/^(?:https?:\/\/|tg:\/\/)/i.test(raw)) return raw;
        if (/^(?:www\.)?(?:t\.me|telegram\.me)\//i.test(raw)) return `https://${raw}`;
        return raw;
    },

    /** Append plain text with safe DOM-only anchor elements for URLs and Telegram links. */
    _appendLinkifiedText(containerEl, text, ctx) {
        if (!containerEl) return;
        const raw = String(text || '');
        if (!raw) return;
        const urlRe = /(?:https?:\/\/[^\s<>"]+|tg:\/\/[^\s<>"]+|(?:https?:\/\/)?(?:www\.)?(?:t\.me|telegram\.me)\/[^\s<>"]+)/gi;
        const appendText = (segment) => {
            if (segment) containerEl.appendChild(document.createTextNode(segment));
        };
        let lastIndex = 0;
        for (const match of raw.matchAll(urlRe)) {
            const original = match[0];
            const start = match.index;
            const trimmed = this._trimLinkTrailing(original);
            if (!trimmed) continue;
            const normalized = this._normalizeLinkUrl(trimmed);
            appendText(raw.slice(lastIndex, start));
            const link = this._el('a', 'tg-msg-link', trimmed);
            link.setAttribute('href', '#');
            link.dataset.href = normalized;
            link.addEventListener('click', (e) => {
                e.preventDefault();
                e.stopPropagation();
                if (this._isSelecting(ctx)) return;
                if (ctx && typeof ctx.onOpenLink === 'function') ctx.onOpenLink(normalized);
            });
            containerEl.appendChild(link);
            lastIndex = start + trimmed.length;
        }
        appendText(raw.slice(lastIndex));
    },

    /** Bind a 450ms pointer long-press that enters selection mode for ingestible media. */
    _bindLongPress(el, msg, ctx) {
        if (!el || !msg) return;
        let timer = null;
        let startX = 0;
        let startY = 0;
        const clearTimer = () => {
            if (timer) {
                clearTimeout(timer);
                timer = null;
            }
        };
        const cleanup = () => {
            clearTimer();
            window.removeEventListener('pointerup', onCancel, true);
            window.removeEventListener('pointercancel', onCancel, true);
            window.removeEventListener('scroll', onCancel, true);
        };
        const onCancel = () => cleanup();
        const cancelIfMoved = (evt) => {
            const dx = Math.abs(Number(evt.clientX) - startX);
            const dy = Math.abs(Number(evt.clientY) - startY);
            if (dx > 6 || dy > 6) cleanup();
        };
        el.addEventListener('pointerdown', (e) => {
            if (e.button !== 0) return;
            if (e.target && e.target.closest
                && e.target.closest('.tg-select-badge, a.tg-msg-link, button, input, textarea, select')) {
                return;
            }
            // Rows delegate bubble content to the bubble's own long-press handler.
            if (el.classList.contains('tg-msg-row') && e.target && e.target.closest
                && e.target.closest('.tg-bubble')) {
                return;
            }
            if (this._hasTextSelection()) return;
            cleanup();
            startX = Number(e.clientX) || 0;
            startY = Number(e.clientY) || 0;
            window.addEventListener('pointerup', onCancel, true);
            window.addEventListener('pointercancel', onCancel, true);
            window.addEventListener('scroll', onCancel, true);
            timer = setTimeout(() => {
                cleanup();
                if (!msg.media_type || this._hasTextSelection()) return;
                el.dataset.tgLongPressed = '1';
                if (ctx && typeof ctx.onToggleSelect === 'function') {
                    ctx.onToggleSelect(msg, true);
                }
            }, 450);
        });
        el.addEventListener('pointermove', (e) => {
            if (!timer) return;
            cancelIfMoved(e);
        });
        el.addEventListener('click', (e) => {
            if (el.dataset.tgLongPressed !== '1') return;
            this._consumeLongPress(el, e);
        }, true);
    },

    /** Build a selection badge with a hidden native checkbox and circular visual check. */
    _makeSelectBadge(msg, ctx, selected) {
        const badge = this._el('div', 'tg-select-badge');
        const input = document.createElement('input');
        input.type = 'checkbox';
        input.className = 'tg-msg-check';
        input.checked = Boolean(selected);
        const circle = this._el('span', 'tg-check-circle');
        circle.appendChild(this._el('i', 'fas fa-check'));
        badge.appendChild(input);
        badge.appendChild(circle);

        const applyToggle = (nextChecked) => {
            input.checked = Boolean(nextChecked);
            this._toggleSelectionWithPolish(badge, msg, ctx, input.checked);
        };
        input.addEventListener('click', (e) => e.stopPropagation());
        input.addEventListener('change', () => applyToggle(input.checked));
        badge.addEventListener('click', (e) => {
            e.stopPropagation();
            if (e.target === input) return;
            applyToggle(!input.checked);
        });
        return badge;
    },

    /** Bind consistent selection, preview, long-press, and context-menu behavior to a card. */
    _bindCardSelection(cardEl, msg, ctx) {
        if (!cardEl || !msg) return;
        this._bindLongPress(cardEl, msg, ctx);
        this._bindContextMenu(cardEl, msg, ctx);
        cardEl.addEventListener('click', (e) => {
            if (!msg.media_type) return;
            if (e.target && e.target.closest
                && e.target.closest('.tg-select-badge, a.tg-msg-link')) return;
            if (this._consumeLongPress(cardEl, e)) return;
            if (this._hasTextSelection()) return;
            if (e.shiftKey) {
                e.preventDefault();
                e.stopPropagation();
                if (ctx && typeof ctx.onRangeSelect === 'function') ctx.onRangeSelect(msg);
                return;
            }
            if (e.ctrlKey || e.metaKey) {
                e.preventDefault();
                e.stopPropagation();
                this._toggleSelectionWithPolish(cardEl, msg, ctx, null);
                return;
            }
            if (this._isSelecting(ctx)) {
                e.preventDefault();
                e.stopPropagation();
                this._toggleSelectionWithPolish(cardEl, msg, ctx, null);
            }
        });
    },

    /** Bind row-gutter selection, long-press, context menu, and Ctrl/Shift range selection. */
    _bindRowSelection(rowEl, msg, ctx) {
        if (!rowEl || !msg) return;
        this._bindLongPress(rowEl, msg, ctx);
        this._bindContextMenu(rowEl, msg, ctx);
        rowEl.addEventListener('click', (e) => {
            if (!msg.media_type) return;
            if (e.target && e.target.closest
                && e.target.closest('.tg-select-badge, a.tg-msg-link')) return;
            if (this._consumeLongPress(rowEl, e)) return;
            if (this._hasTextSelection()) return;
            const insideBubble = Boolean(e.target && e.target.closest && e.target.closest('.tg-bubble'));
            if (insideBubble) return;
            if (e.shiftKey) {
                e.preventDefault();
                e.stopPropagation();
                if (ctx && typeof ctx.onRangeSelect === 'function') ctx.onRangeSelect(msg);
                return;
            }
            if (e.ctrlKey || e.metaKey) {
                e.preventDefault();
                e.stopPropagation();
                this._toggleSelectionWithPolish(rowEl, msg, ctx, null);
                return;
            }
            e.preventDefault();
            e.stopPropagation();
            this._toggleSelectionWithPolish(rowEl, msg, ctx, null);
        });
    },

    /** Build a clickable reply quote block for reply messages. */
    _buildReplyQuote(msg, ctx) {
        if (!msg || (!msg.reply_preview && !msg.reply_to_msg_id)) return null;
        const preview = msg.reply_preview || null;
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'tg-reply-quote';
        if (msg.reply_to_msg_id !== undefined && msg.reply_to_msg_id !== null) {
            btn.dataset.replyTo = String(msg.reply_to_msg_id);
        }
        if (preview && preview.sender_name) {
            btn.appendChild(this._el('span', 'tg-reply-quote-name', preview.sender_name));
        }
        let text = '';
        if (preview) {
            text = preview.text || (preview.media_subtype ? this._mediaLabel(ctx, preview.media_subtype) : '');
        }
        if (!text) text = this._t(ctx, 'telegram.reply_unavailable', 'Original message');
        btn.appendChild(this._el('span', 'tg-reply-quote-text', text));
        btn.addEventListener('click', (e) => {
            e.stopPropagation();
            if (e.shiftKey && msg.media_type) {
                e.preventDefault();
                if (ctx && typeof ctx.onRangeSelect === 'function') ctx.onRangeSelect(msg);
                return;
            }
            if ((e.ctrlKey || e.metaKey || this._isSelecting(ctx)) && msg.media_type) {
                e.preventDefault();
                this._toggleSelectionWithPolish(btn, msg, ctx, null);
                return;
            }
            if (this._isSelecting(ctx)) return;
            if (msg.reply_to_msg_id !== undefined && msg.reply_to_msg_id !== null
                && ctx && typeof ctx.onJumpReply === 'function') {
                ctx.onJumpReply(msg.reply_to_msg_id);
            }
        });
        return btn;
    },

    /** Build the timestamp + lock footer shared by bubbles and albums. */
    _buildFooter(msg, variant = 'default') {
        const variantClass = variant && variant !== 'default' ? ` is-${variant}` : '';
        const footer = this._el('div', `tg-bubble-footer${variantClass}`);
        footer.appendChild(this._el('span', 'tg-msg-time', this.formatTime(msg && msg.date)));
        if (msg && msg.noforwards) {
            footer.appendChild(this._el('i', 'fas fa-lock'));
        }
        return footer;
    },

    /** Build a photo media block with pre-allocated dimensions, shimmer loader, and fallback. */
    _buildPhotoMedia(msg, ctx) {
        const box = this._el('div', 'tg-media-photo tg-kind-photo');
        if (msg.thumb_url) {
            const size = this._computeMediaBoxSize(msg.width, msg.height, {
                maxW: 340, maxH: 340, minW: 150, minH: 100, fallbackW: 260, fallbackH: 195,
            });
            box.style.width = `${size.width}px`;
            box.style.height = `${size.height}px`;
            const img = document.createElement('img');
            img.loading = 'lazy';
            img.alt = '';
            box.appendChild(img);
            this._attachProgressiveImage(img, box, msg, 'bubble', ctx);
        } else {
            box.classList.add('tg-thumb-fallback');
            box.appendChild(TelegramMediaViewer.createFileFallbackCard(msg, 'bubble'));
        }
        const photoPill = this._el(
            'span',
            'tg-file-kind-pill tg-pill-photo',
            this._t(ctx, 'telegram.badge_photo_preview', 'Photo')
        );
        if (!box.classList.contains('tg-thumb-fallback')) {
            box.appendChild(photoPill);
        }
        const resTag = this._formatResolutionTag(msg.width, msg.height);
        const extTag = this._extractExtTag(msg.file_name, msg.mime_type);
        const infoBadge = this._makeMediaInfoBadge([extTag, resTag].filter(Boolean).join(' · '));
        if (infoBadge && !box.classList.contains('tg-thumb-fallback')) box.appendChild(infoBadge);
        box.addEventListener('click', (e) => {
            if (this._consumeLongPress(box.closest('.tg-msg-card') || box, e)) return;
            if (this._isSelecting(ctx)) return;
            if (e.ctrlKey || e.metaKey || e.shiftKey) return;
            if (this._hasTextSelection()) return;
            if (box.classList.contains('tg-thumb-fallback') || !(msg.full_image_url || msg.thumb_url)) return;
            e.stopPropagation();
            if (ctx && typeof ctx.onOpenPhoto === 'function') ctx.onOpenPhoto(msg);
        });
        return box;
    },

    /** Build a video/GIF media block with pre-allocated dimensions, loader, play overlay, and badges. */
    _buildVideoMedia(msg, ctx, subtype) {
        const isGif = String(subtype || '').toLowerCase() === 'gif';
        const box = this._el('div', 'tg-media-video');
        if (msg.thumb_url) {
            const size = this._computeMediaBoxSize(msg.width, msg.height, {
                maxW: 320, maxH: 240, minW: 180, minH: 110, fallbackW: 288, fallbackH: 162,
            });
            box.style.width = `${size.width}px`;
            box.style.height = `${size.height}px`;
            const thumbWrap = this._el('div', 'tg-media-thumb');
            const img = document.createElement('img');
            img.loading = 'lazy';
            img.alt = '';
            thumbWrap.appendChild(img);
            box.appendChild(thumbWrap);
            this._attachProgressiveImage(img, box, msg, 'bubble', ctx);
        } else {
            box.classList.add('tg-thumb-fallback');
            box.appendChild(TelegramMediaViewer.createFileFallbackCard(msg, 'bubble'));
        }
        const play = this._el('div', 'tg-media-play-badge');
        play.appendChild(this._el('i', 'fas fa-play'));
        if (!isGif) play.title = this._t(ctx, 'telegram.video_play_hint', 'Click to play in video player');
        box.appendChild(play);
        const durationText = isGif ? 'GIF' : (Number(msg.duration_sec) > 0 ? this.formatDuration(msg.duration_sec) : '');
        if (durationText) {
            box.appendChild(this._el('span', 'tg-media-badge tg-media-duration', durationText));
        }
        const sizeText = this._formatBytes(msg.file_size);
        if (sizeText) box.appendChild(this._el('span', 'tg-media-badge tg-media-size', sizeText));
        const resTag = this._formatResolutionTag(msg.width, msg.height);
        const extTag = this._extractExtTag(msg.file_name, msg.mime_type);
        const infoBadge = this._makeMediaInfoBadge([resTag, extTag].filter(Boolean).join(' · '));
        if (infoBadge && !box.classList.contains('tg-thumb-fallback')) box.appendChild(infoBadge);
        box.addEventListener('click', (e) => {
            if (this._consumeLongPress(box.closest('.tg-msg-card') || box, e)) return;
            if (this._isSelecting(ctx)) return;
            if (e.ctrlKey || e.metaKey || e.shiftKey) return;
            if (this._hasTextSelection()) return;
            e.stopPropagation();
            if (ctx && typeof ctx.onPlayVideo === 'function') ctx.onPlayVideo(msg);
        });
        return box;
    },

    /** Build a frameless sticker block with pre-allocated box, loader, and emoji/icon fallback. */
    _buildStickerMedia(msg, ctx) {
        const wrap = this._el('div', 'tg-sticker-wrap');
        if (msg.thumb_url) {
            const size = this._computeMediaBoxSize(msg.width, msg.height, {
                maxW: 160, maxH: 160, minW: 96, minH: 96, fallbackW: 148, fallbackH: 148,
            });
            wrap.style.width = `${size.width}px`;
            wrap.style.height = `${size.height}px`;
            const img = document.createElement('img');
            img.loading = 'lazy';
            img.alt = msg.sticker_alt || '';
            wrap.appendChild(img);
            this._attachProgressiveImage(img, wrap, msg, 'tile', ctx);
        } else if (msg.sticker_alt) {
            wrap.appendChild(this._el('span', 'tg-sticker-fallback', msg.sticker_alt));
        } else {
            wrap.appendChild(TelegramMediaViewer.createFileIconElement(msg, 'tg-file-icon-sm'));
        }
        return wrap;
    },

    /** Build an inline audio/voice card with play button and seekable track. */
    _buildAudioMedia(msg, ctx) {
        const subtype = String(msg.media_subtype || '').toLowerCase();
        const isVoice = subtype === 'voice';
        const card = this._el('div', 'tg-audio-card');
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'tg-audio-play-btn';
        btn.title = this._t(ctx, 'telegram.audio_play', 'Play');
        btn.appendChild(this._el('i', 'fas fa-play'));
        btn.addEventListener('click', (e) => {
            e.stopPropagation();
            const cardHost = card.closest('.tg-msg-row') || card;
            if (this._consumeLongPress(card.closest('.tg-msg-card') || cardHost, e)) return;
            if (e.shiftKey) {
                e.preventDefault();
                if (ctx && typeof ctx.onRangeSelect === 'function') ctx.onRangeSelect(msg);
                return;
            }
            if (e.ctrlKey || e.metaKey || this._isSelecting(ctx)) {
                e.preventDefault();
                this._toggleSelectionWithPolish(cardHost, msg, ctx, null);
                return;
            }
            TelegramMediaViewer.toggleAudio(card, msg);
        });
        const body = this._el('div', 'tg-audio-body');
        const titleText = isVoice
            ? this._t(ctx, 'telegram.media_voice', 'Voice message')
            : (msg.audio_title || msg.file_name || this._t(ctx, 'telegram.media_audio', 'Audio'));
        body.appendChild(this._el('div', 'tg-audio-title', titleText));
        if (!isVoice && msg.audio_performer) {
            body.appendChild(this._el('div', 'tg-audio-subtitle', msg.audio_performer));
        }
        const track = this._el('div', isVoice ? 'tg-audio-track is-voice' : 'tg-audio-track');
        if (isVoice) {
            const wave = this._el('div', 'tg-voice-waveform');
            const heights = [6, 12, 18, 9, 15, 7, 17, 11, 5, 14, 19, 8, 13, 6, 16, 10, 18, 7, 12, 9, 15, 5, 11, 8];
            for (const h of heights) {
                const bar = this._el('span', 'tg-voice-wave-bar');
                bar.style.height = `${h}px`;
                wave.appendChild(bar);
            }
            track.appendChild(wave);
        }
        if (!isVoice) {
            track.appendChild(this._el('div', 'tg-audio-fill'));
        }
        track.addEventListener('click', (e) => {
            e.stopPropagation();
            if (e.shiftKey) {
                e.preventDefault();
                if (ctx && typeof ctx.onRangeSelect === 'function') ctx.onRangeSelect(msg);
                return;
            }
            if (e.ctrlKey || e.metaKey || this._isSelecting(ctx)) {
                e.preventDefault();
                this._toggleSelectionWithPolish(card, msg, ctx, null);
                return;
            }
            TelegramMediaViewer.seekAudio(card, msg, track, e);
        });
        body.appendChild(track);
        const metaRow = this._el('div', 'tg-audio-meta-row');
        const total = Number(msg.duration_sec) > 0 ? this.formatDuration(msg.duration_sec) : '0:00';
        metaRow.appendChild(this._el('span', 'tg-audio-time', `0:00 / ${total}`));
        const sizeText = this._formatBytes(msg.file_size);
        if (sizeText) metaRow.appendChild(this._el('span', 'tg-audio-size', sizeText));
        body.appendChild(metaRow);
        card.appendChild(btn);
        card.appendChild(body);
        return card;
    },

    /** Build a Telegram Desktop-style document card with image-file vs unified file styling. */
    _buildDocumentMedia(msg, ctx) {
        const visualKind = this.classifyVisualMediaKind(msg) || 'file';
        const isImageFile = visualKind === 'image-file';
        const card = this._el('div', `tg-doc-card tg-kind-${visualKind}`);
        if (isImageFile) {
            // File-transferred images never render inline preview thumbnails in chat bubbles.
            card.appendChild(TelegramMediaViewer.createFileIconElement(msg, 'tg-tile-image-file'));
        } else if (msg.thumb_url) {
            const thumb = this._el('div', 'tg-doc-thumb');
            const img = document.createElement('img');
            img.loading = 'lazy';
            img.alt = '';
            TelegramMediaViewer.attachThumbFallback(img, msg, thumb, 'tile');
            img.src = msg.thumb_url;
            thumb.appendChild(img);
            card.appendChild(thumb);
        } else {
            // No visual thumbnail: render the typed file icon directly (no broken image request).
            card.appendChild(TelegramMediaViewer.createFileIconElement(msg));
        }
        const meta = this._el('div', 'tg-doc-meta');
        const name = msg.file_name || this._t(ctx, 'telegram.media_document', 'File');
        meta.appendChild(this._el('div', 'tg-doc-name', name));
        const sizeText = this._formatBytes(msg.file_size);
        const sub = sizeText || String(msg.mime_type || '');
        if (sub || isImageFile) {
            const subRow = this._el('div', 'tg-doc-sub');
            if (isImageFile) {
                subRow.appendChild(this._el(
                    'span',
                    'tg-file-kind-pill tg-pill-image-file',
                    this._t(ctx, 'telegram.badge_image_file', 'Image File')
                ));
            }
            if (sub) {
                subRow.appendChild(this._el('span', 'tg-doc-sub-text', sub));
            }
            meta.appendChild(subRow);
        }
        card.appendChild(meta);
        card.addEventListener('click', (e) => {
            if (this._consumeLongPress(card.closest('.tg-msg-card') || card, e)) return;
            if (this._isSelecting(ctx)) return;
            if (e.ctrlKey || e.metaKey || e.shiftKey) return;
            if (this._hasTextSelection()) return;
            e.stopPropagation();
            if (ctx && typeof ctx.onOpenFile === 'function') ctx.onOpenFile(msg);
        });
        return card;
    },

    /** Build a poll card with question, flags, option bars, and total votes. */
    _buildPollMedia(msg, ctx) {
        const poll = msg.poll;
        if (!poll) return null;
        const card = this._el('div', 'tg-poll-card');
        card.appendChild(this._el('div', 'tg-poll-question', poll.question || ''));
        const flags = [];
        if (poll.quiz) flags.push(this._t(ctx, 'telegram.poll_quiz', 'Quiz'));
        flags.push(this._t(ctx, 'telegram.poll_anonymous', 'Anonymous Poll'));
        if (poll.closed) flags.push(this._t(ctx, 'telegram.poll_closed', 'Closed'));
        card.appendChild(this._el('div', 'tg-poll-subtitle', flags.join(' · ')));
        const options = Array.isArray(poll.options) ? poll.options : [];
        for (const option of options) {
            const opt = option || {};
            const row = this._el('div', 'tg-poll-option');
            const head = this._el('div', 'tg-poll-option-head');
            head.appendChild(this._el('span', 'tg-poll-option-text', opt.text || ''));
            const pct = Math.max(0, Math.min(100, Number(opt.percent) || 0));
            head.appendChild(this._el('span', 'tg-poll-option-pct', `${pct}%`));
            row.appendChild(head);
            const bar = this._el('div', 'tg-poll-bar');
            const fill = this._el('div', 'tg-poll-bar-fill');
            fill.style.width = `${pct}%`;
            bar.appendChild(fill);
            row.appendChild(bar);
            card.appendChild(row);
        }
        const tpl = this._t(ctx, 'telegram.poll_votes', '{count} votes');
        const total = tpl.split('{count}').join(String(Number(poll.total_voters) || 0));
        card.appendChild(this._el('div', 'tg-poll-total', total));
        return card;
    },

    /** Build a link-preview card with site name, title, and clamped description. */
    _buildWebpageMedia(msg, ctx) {
        const wp = msg.webpage;
        if (!wp) return null;
        const card = this._el('div', 'tg-webpage-card');
        const site = wp.site_name || wp.url || '';
        if (site) card.appendChild(this._el('div', 'tg-webpage-site', site));
        if (wp.title) card.appendChild(this._el('div', 'tg-webpage-title', wp.title));
        if (wp.description) card.appendChild(this._el('div', 'tg-webpage-desc', wp.description));
        if (!site && !wp.title && !wp.description) return null;
        return card;
    },

    /** Dispatch to the rich media builder matching the message subtype. */
    _buildMediaElement(msg, ctx) {
        if (!msg) return null;
        const subtype = String(msg.media_subtype || '').toLowerCase();
        const mediaType = String(msg.media_type || '').toLowerCase();
        const kind = subtype || mediaType;
        if (kind === 'photo') return this._buildPhotoMedia(msg, ctx);
        if (kind === 'video' || kind === 'gif') return this._buildVideoMedia(msg, ctx, kind);
        if (kind === 'sticker') return this._buildStickerMedia(msg, ctx);
        if (kind === 'voice' || kind === 'audio') return this._buildAudioMedia(msg, ctx);
        if (kind === 'document') return this._buildDocumentMedia(msg, ctx);
        if (kind === 'poll' || msg.poll) return this._buildPollMedia(msg, ctx);
        if (kind === 'webpage' || msg.webpage) return this._buildWebpageMedia(msg, ctx);
        return null;
    },

    /** Build the non-intrusive hover quick-actions toolbar for a message bubble. */
    _buildQuickActionsBar(msg, ctx) {
        if (!msg) return null;
        const bar = this._el('div', 'tg-bubble-quick-actions');
        const addButton = (action, iconClass, tooltipKey, fallback, handler) => {
            const btn = document.createElement('button');
            btn.type = 'button';
            btn.className = 'tg-quick-action-btn';
            btn.dataset.quickAction = action;
            const label = this._t(ctx, tooltipKey, fallback);
            btn.setAttribute('data-tooltip', label);
            btn.setAttribute('aria-label', label);
            btn.removeAttribute('title');
            btn.appendChild(this._el('i', iconClass));
            btn.addEventListener('click', (e) => {
                e.preventDefault();
                e.stopPropagation();
                if (typeof handler === 'function') handler();
            });
            bar.appendChild(btn);
        };
        if (msg.text) {
            addButton('copy', 'fas fa-copy', 'telegram.quick_copy', 'Copy text', () => {
                if (ctx && typeof ctx.onCopyText === 'function') ctx.onCopyText(msg.text);
            });
        }
        const subtype = String(msg.media_subtype || '').toLowerCase();
        const mediaType = String(msg.media_type || '').toLowerCase();
        const isWebpage = subtype === 'webpage' || Boolean(msg.webpage);
        let previewAction = null;
        if (!isWebpage) {
            if ((subtype === 'photo' || mediaType === 'photo') && (msg.full_image_url || msg.thumb_url)) {
                previewAction = () => {
                    if (ctx && typeof ctx.onOpenPhoto === 'function') ctx.onOpenPhoto(msg);
                };
            } else if (subtype === 'video' || subtype === 'gif' || mediaType === 'video') {
                previewAction = () => {
                    if (ctx && typeof ctx.onPlayVideo === 'function') ctx.onPlayVideo(msg);
                };
            } else if (subtype === 'audio' || subtype === 'voice' || mediaType === 'audio') {
                previewAction = () => {
                    const host = bar.closest ? bar.closest('.tg-msg-card') : null;
                    const card = host && host.querySelector ? (host.querySelector('.tg-audio-card') || host) : host;
                    TelegramMediaViewer.toggleAudio(card, msg);
                };
            }
        }
        if (previewAction) {
            addButton('preview', 'fas fa-eye', 'telegram.quick_preview', 'Preview', previewAction);
        }
        if (msg.media_type && !isWebpage && ctx && typeof ctx.onQuickIngest === 'function') {
            addButton('send', 'fas fa-cloud-arrow-up', 'telegram.quick_send', 'Quick save / download', () => {
                ctx.onQuickIngest(msg);
            });
        }
        return bar.children.length > 0 ? bar : null;
    },

    /** Build one timeline bubble card (text and/or rich media plus select badge). */
    _buildMessageBubble(msg, ctx, opts) {
        const bubble = this._el('div', 'tg-bubble tg-msg-card');
        bubble.dataset.chatId = String(msg.chat_id ?? '');
        bubble.dataset.msgId = String(msg.msg_id ?? '');
        if (opts.selected) bubble.classList.add('selected');
        if (opts.highlighted) bubble.classList.add('is-highlighted');
        const subtype = String(msg.media_subtype || '').toLowerCase();
        const isSticker = subtype === 'sticker';
        if (isSticker) bubble.classList.add('tg-bubble-sticker');
        const visualKind = this.classifyVisualMediaKind(msg);
        if (visualKind) bubble.classList.add(`tg-kind-${visualKind}`);
        if (opts.showSender && msg.sender_name) {
            const sender = this._el('div', 'tg-bubble-sender', msg.sender_name);
            sender.style.color = TelegramMediaViewer.getAvatarColor(msg.sender_id ?? msg.sender_name);
            bubble.appendChild(sender);
        }
        if (msg.forwarded_from) {
            const tpl = this._t(ctx, 'telegram.forwarded_from', 'Forwarded from {name}');
            bubble.appendChild(this._el('div', 'tg-bubble-forward', tpl.split('{name}').join(String(msg.forwarded_from))));
        }
        const reply = this._buildReplyQuote(msg, ctx);
        if (reply) bubble.appendChild(reply);
        const isWebpage = subtype === 'webpage' || Boolean(msg.webpage);
        const media = isWebpage ? null : this._buildMediaElement(msg, ctx);
        const isEmojiOnly = !media && !reply && !msg.forwarded_from && !isWebpage && this._isEmojiOnlyText(msg.text);
        if (isEmojiOnly) bubble.classList.add('tg-bubble-emoji-only');
        if (media) bubble.appendChild(media);
        if (msg.text) {
            const textEl = this._el('div', 'tg-bubble-text');
            this._appendLinkifiedText(textEl, msg.text, ctx);
            if (!isWebpage && !isEmojiOnly) {
                const textWrap = this._el('div', 'tg-bubble-text-wrap');
                const spacer = this._el('span', `tg-inline-time-spacer${msg.noforwards ? ' has-lock' : ''}`);
                textEl.appendChild(spacer);
                textWrap.appendChild(textEl);
                textWrap.appendChild(this._buildFooter(msg, 'inline'));
                bubble.appendChild(textWrap);
            } else {
                bubble.appendChild(textEl);
            }
        }
        if (isWebpage) {
            const webpageCard = this._buildWebpageMedia(msg, ctx);
            if (webpageCard) bubble.appendChild(webpageCard);
        }
        if (isEmojiOnly || isSticker) {
            bubble.appendChild(this._buildFooter(msg, 'pill'));
        } else if (media && !msg.text && !isWebpage && (subtype === 'photo' || subtype === 'video' || subtype === 'gif')) {
            if (!media.classList.contains('tg-thumb-fallback')) {
                media.appendChild(this._buildFooter(msg, 'media-overlay'));
            } else {
                bubble.appendChild(this._buildFooter(msg, 'default'));
            }
        } else if (!msg.text || isWebpage) {
            bubble.appendChild(this._buildFooter(msg, 'default'));
        }
        if (opts.lastInRun && !isSticker && !isEmojiOnly) {
            bubble.appendChild(this._buildBubbleTail());
        }
        const quickActions = this._buildQuickActionsBar(msg, ctx);
        if (quickActions) bubble.appendChild(quickActions);
        if (msg.media_type) {
            bubble.appendChild(this._makeSelectBadge(msg, ctx, opts.selected));
        }
        this._bindCardSelection(bubble, msg, ctx);
        return bubble;
    },

    /** Build a compact avatar slot (or empty alignment spacer) for group/channel incoming runs. */
    _buildAvatarSlot(msg, isSpacer = false) {
        if (isSpacer) {
            const spacer = this._el('div', 'tg-msg-avatar-slot is-spacer');
            spacer.setAttribute('aria-hidden', 'true');
            return spacer;
        }
        const slot = this._el('div', 'tg-msg-avatar-slot');
        slot.appendChild(TelegramMediaViewer.createAvatarElement(
            msg.sender_avatar_url,
            msg.sender_name,
            msg.sender_id !== undefined && msg.sender_id !== null ? msg.sender_id : msg.sender_name,
            'tg-avatar-sm'
        ));
        return slot;
    },

    /** Stable sender identifier used to detect consecutive same-sender runs. */
    _senderKey(msg) {
        if (!msg) return '';
        const raw = msg.sender_id !== undefined && msg.sender_id !== null ? msg.sender_id : msg.sender_name;
        return raw === undefined || raw === null ? '' : String(raw);
    },

    /** Return True when the next message/album entry starts a new outgoing or sender run. */
    _isLastInSenderRun(entries, idx, senderKey, isChannel) {
        const next = entries[idx + 1];
        if (!next) return true;
        if (next.kind !== 'message' && next.kind !== 'album') return true;
        const nextMsg = next.kind === 'album' ? (next.leadMsg || (next.items && next.items[0])) : next.msg;
        if (!nextMsg) return true;
        const nextOutgoing = Boolean(nextMsg.is_outgoing) && !isChannel;
        if (nextOutgoing) return true;
        return this._senderKey(nextMsg) !== senderKey;
    },

    /** Build one chronological timeline message row with uniform avatar gutter and run classes. */
    _buildMessageRow(entries, idx, ctx, flags, state) {
        const msg = entries[idx].msg;
        const outgoing = Boolean(msg.is_outgoing) && !flags.isChannel;
        const senderKey = this._senderKey(msg);
        const firstInRun = senderKey !== state.prevSenderKey;
        const showSender = !outgoing && flags.isGroupLike && Boolean(msg.sender_name) && firstInRun;
        const lastInRun = this._isLastInSenderRun(entries, idx, senderKey, flags.isChannel);
        const showAvatar = !outgoing && flags.isGroupLike && Boolean(msg.sender_name || msg.sender_id) && lastInRun;
        let runClass = 'is-run-middle';
        if (firstInRun && lastInRun) runClass = 'is-run-single';
        else if (firstInRun) runClass = 'is-run-first';
        else if (lastInRun) runClass = 'is-run-last';
        const row = this._el('div', `tg-msg-row ${outgoing ? 'is-outgoing' : 'is-incoming'} ${runClass}`);
        if (msg.media_type) row.classList.add('is-selectable');
        if (!outgoing && flags.isGroupLike) {
            row.appendChild(this._buildAvatarSlot(msg, !showAvatar));
        }
        const key = `${msg.chat_id}:${msg.msg_id}`;
        const selected = Boolean(ctx.selectedMap && typeof ctx.selectedMap.has === 'function' && ctx.selectedMap.has(key));
        if (selected) row.classList.add('selected');
        const highlighted = ctx.highlightMsgId !== undefined && ctx.highlightMsgId !== null
            && Number(ctx.highlightMsgId) === Number(msg.msg_id);
        const bubble = this._buildMessageBubble(msg, ctx, { selected, highlighted, showSender, showAvatar, lastInRun });
        row.appendChild(bubble);
        this._bindRowSelection(row, msg, ctx);
        state.prevSenderKey = outgoing ? null : senderKey;
        if (msg.media_type && Array.isArray(ctx.selectableOrder)) {
            ctx.selectableOrder.push({ key, msg });
        }
        if (String(msg.media_subtype || '').toLowerCase() === 'photo' && Array.isArray(ctx.photoItems)) {
            ctx.photoItems.push(msg);
        }
        return row;
    },

    /** Build one album media tile with thumbnail fallback, play badge, and unified selection. */
    _buildAlbumTile(item, ctx) {
        const subtype = String(item.media_subtype || '').toLowerCase();
        const visualKind = this.classifyVisualMediaKind(item);
        const key = `${item.chat_id}:${item.msg_id}`;
        const selected = Boolean(ctx.selectedMap && typeof ctx.selectedMap.has === 'function' && ctx.selectedMap.has(key));
        const tile = this._el('div', 'tg-album-tile tg-msg-card');
        if (visualKind) tile.classList.add(`tg-kind-${visualKind}`);
        tile.dataset.chatId = String(item.chat_id ?? '');
        tile.dataset.msgId = String(item.msg_id ?? '');
        if (item.media_type) tile.classList.add('is-selectable');
        if (selected) tile.classList.add('selected');
        if (ctx.highlightMsgId !== undefined && ctx.highlightMsgId !== null
            && Number(ctx.highlightMsgId) === Number(item.msg_id)) {
            tile.classList.add('is-highlighted');
        }
        const thumb = this._el('div', 'tg-album-thumb');
        if (item.thumb_url) {
            const img = document.createElement('img');
            img.loading = 'lazy';
            img.alt = '';
            thumb.appendChild(img);
            this._attachProgressiveImage(img, thumb, item, 'album', ctx);
        } else {
            thumb.classList.add('tg-thumb-fallback');
            thumb.appendChild(TelegramMediaViewer.createFileFallbackCard(item, 'album'));
        }
        tile.appendChild(thumb);
        if (subtype === 'video' || subtype === 'gif') {
            const play = this._el('div', 'tg-media-play-badge');
            play.appendChild(this._el('i', 'fas fa-play'));
            tile.appendChild(play);
            const dur = subtype === 'gif' ? 'GIF' : (Number(item.duration_sec) > 0 ? this.formatDuration(item.duration_sec) : '');
            if (dur) tile.appendChild(this._el('span', 'tg-media-badge tg-media-duration', dur));
        }
        if (item.media_type) tile.appendChild(this._makeSelectBadge(item, ctx, selected));
        this._bindLongPress(tile, item, ctx);
        this._bindContextMenu(tile, item, ctx);
        tile.addEventListener('click', (e) => {
            if (e.target && e.target.closest && e.target.closest('.tg-select-badge, a.tg-msg-link')) return;
            if (this._consumeLongPress(tile, e)) return;
            if (this._hasTextSelection()) return;
            if (!item.media_type) return;
            if (e.shiftKey) {
                e.preventDefault();
                e.stopPropagation();
                if (typeof ctx.onRangeSelect === 'function') ctx.onRangeSelect(item);
                return;
            }
            if (e.ctrlKey || e.metaKey) {
                e.preventDefault();
                e.stopPropagation();
                this._toggleSelectionWithPolish(tile, item, ctx, null);
                return;
            }
            if (this._isSelecting(ctx)) {
                e.preventDefault();
                e.stopPropagation();
                this._toggleSelectionWithPolish(tile, item, ctx, null);
                return;
            }
            e.stopPropagation();
            if (subtype === 'video' || subtype === 'gif') {
                if (typeof ctx.onPlayVideo === 'function') ctx.onPlayVideo(item);
            } else if (subtype === 'photo') {
                if (thumb.classList.contains('tg-thumb-fallback')) return;
                if (!(item.full_image_url || item.thumb_url)) return;
                if (typeof ctx.onOpenPhoto === 'function') ctx.onOpenPhoto(item);
            }
        });
        if (item.media_type && Array.isArray(ctx.selectableOrder)) {
            ctx.selectableOrder.push({ key, msg: item });
        }
        if (subtype === 'photo' && Array.isArray(ctx.photoItems)) {
            ctx.photoItems.push(item);
        }
        return tile;
    },

    /** Build the whole-album select/deselect toolbar for an album row. */
    _buildAlbumToolbar(items, ctx, groupedId) {
        const selectable = items.filter((it) => it && Boolean(it.media_type));
        if (selectable.length === 0) return null;
        const total = selectable.length;
        const selectedMap = ctx && ctx.selectedMap;
        const isSelected = (item) => Boolean(
            selectedMap && typeof selectedMap.has === 'function'
            && selectedMap.has(`${item.chat_id}:${item.msg_id}`)
        );
        let selectedCount = 0;
        for (const item of selectable) {
            if (isSelected(item)) selectedCount += 1;
        }
        const toolbar = this._el('div', 'tg-album-toolbar');
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'tg-album-select-all-btn';
        btn.dataset.groupedId = String(groupedId ?? '');
        btn.appendChild(this._el('i', 'fas fa-check-double'));
        const label = this._el('span', 'tg-album-select-label', '');
        let labelKey = 'telegram.album_select_all';
        let fallback = 'Select album ({count})';
        if (selectedCount === total) {
            labelKey = 'telegram.album_deselect_all';
            fallback = 'Deselect album ({count})';
        } else if (selectedCount > 0) {
            labelKey = 'telegram.album_selected_partial';
            fallback = '{selected}/{total} selected';
        }
        const text = this._t(ctx, labelKey, fallback)
            .split('{count}').join(String(total))
            .split('{selected}').join(String(selectedCount))
            .replace('{total}', String(total));
        label.textContent = text;
        btn.classList.toggle('is-active', total > 0 && selectedCount === total);
        btn.addEventListener('click', (e) => {
            e.preventDefault();
            e.stopPropagation();
            let currentSelected = 0;
            for (const item of selectable) {
                if (isSelected(item)) currentSelected += 1;
            }
            if (ctx && typeof ctx.onToggleAlbumSelect === 'function') {
                ctx.onToggleAlbumSelect(selectable, currentSelected < total);
            }
        });
        btn.appendChild(label);
        toolbar.appendChild(btn);
        return toolbar;
    },

    /** Build one album row sharing a caption and footer timestamp across tiles. */
    _buildAlbumRow(entries, idx, ctx, flags, state) {
        const entry = entries[idx];
        const items = Array.isArray(entry.items) ? entry.items : [];
        if (!items.length) return null;
        const lead = entry.leadMsg || items[0];
        const last = items[items.length - 1];
        const outgoing = Boolean(lead.is_outgoing) && !flags.isChannel;
        const senderKey = this._senderKey(lead);
        const firstInRun = senderKey !== state.prevSenderKey;
        const showSender = !outgoing && flags.isGroupLike && Boolean(lead.sender_name) && firstInRun;
        const lastInRun = this._isLastInSenderRun(entries, idx, senderKey, flags.isChannel);
        const showAvatar = !outgoing && flags.isGroupLike && Boolean(lead.sender_name || lead.sender_id) && lastInRun;
        let runClass = 'is-run-middle';
        if (firstInRun && lastInRun) runClass = 'is-run-single';
        else if (firstInRun) runClass = 'is-run-first';
        else if (lastInRun) runClass = 'is-run-last';
        const row = this._el('div', `tg-msg-row ${outgoing ? 'is-outgoing' : 'is-incoming'} ${runClass}`);
        const rowMsg = lead && lead.media_type ? lead : items.find((it) => it && it.media_type);
        if (rowMsg) row.classList.add('is-selectable');
        if (!outgoing && flags.isGroupLike) {
            row.appendChild(this._buildAvatarSlot(lead, !showAvatar));
        }
        const bubble = this._el('div', 'tg-bubble tg-bubble-album');
        if (showSender && lead.sender_name) {
            const sender = this._el('div', 'tg-bubble-sender', lead.sender_name);
            sender.style.color = TelegramMediaViewer.getAvatarColor(lead.sender_id ?? lead.sender_name);
            bubble.appendChild(sender);
        }
        if (lead.forwarded_from) {
            const tpl = this._t(ctx, 'telegram.forwarded_from', 'Forwarded from {name}');
            bubble.appendChild(this._el('div', 'tg-bubble-forward', tpl.split('{name}').join(String(lead.forwarded_from))));
        }
        const reply = this._buildReplyQuote(lead, ctx);
        if (reply) bubble.appendChild(reply);
        const albumToolbar = this._buildAlbumToolbar(items, ctx, entry.grouped_id);
        if (albumToolbar) bubble.appendChild(albumToolbar);
        const grid = this._el('div', 'tg-album-grid');
        grid.dataset.count = String(items.length);
        for (const item of items) {
            grid.appendChild(this._buildAlbumTile(item, ctx));
        }
        bubble.appendChild(grid);
        if (lead.text) {
            const textEl = this._el('div', 'tg-bubble-text');
            this._appendLinkifiedText(textEl, lead.text, ctx);
            bubble.appendChild(textEl);
        }
        bubble.appendChild(this._buildFooter(last));
        if (lastInRun) bubble.appendChild(this._buildBubbleTail());
        row.appendChild(bubble);
        if (rowMsg) this._bindRowSelection(row, rowMsg, ctx);
        state.prevSenderKey = outgoing ? null : senderKey;
        return row;
    },

    /** Render the desktop timeline view into listEl without mutating descMessages. */
    renderTimeline(listEl, descMessages, ctx) {
        if (!listEl) return;
        const c = ctx || {};
        if (!Array.isArray(c.selectableOrder)) c.selectableOrder = [];
        c.selectableOrder.length = 0;
        if (!Array.isArray(c.photoItems)) c.photoItems = [];
        c.photoItems.length = 0;
        listEl.replaceChildren();
        const entries = this.groupMessagesForTimeline(descMessages, c.t, c.firstUnreadMsgId);
        const dialogMeta = c.dialogMeta || {};
        const dtype = String(dialogMeta.type || '').toLowerCase();
        const flags = {
            isChannel: dtype === 'channel',
            isGroupLike: dtype === 'group' || dtype === 'supergroup' || dtype === 'channel',
        };
        const state = { prevSenderKey: null };
        const animateEnter = Boolean(c.animateEnter);
        listEl.classList.toggle('tg-animate-enter', animateEnter);
        let enterIdx = 0;
        const applyEnterIdx = (el) => {
            if (!animateEnter || !el || enterIdx >= 14) return;
            if (el.style && typeof el.style.setProperty === 'function') {
                el.style.setProperty('--tg-enter-idx', String(enterIdx));
            }
            enterIdx += 1;
        };
        for (let i = 0; i < entries.length; i += 1) {
            const entry = entries[i];
            if (entry.kind === 'date') {
                listEl.appendChild(this._el('div', 'tg-date-divider', entry.label));
                state.prevSenderKey = null;
            } else if (entry.kind === 'unread') {
                const divider = this._el('div', 'tg-unread-divider');
                divider.id = 'tg-unread-divider';
                divider.dataset.unreadMsgId = String(entry.msgId);
                divider.appendChild(this._el('span', '', this._t(c, 'telegram.unread_divider', 'Unread messages')));
                listEl.appendChild(divider);
                state.prevSenderKey = null;
            } else if (entry.kind === 'service') {
                const msg = entry.msg || {};
                listEl.appendChild(this._el('div', 'tg-service-pill', msg.service_text || msg.text || ''));
                state.prevSenderKey = null;
            } else if (entry.kind === 'album') {
                const row = this._buildAlbumRow(entries, i, c, flags, state);
                if (row) {
                    applyEnterIdx(row);
                    listEl.appendChild(row);
                }
            } else if (entry.kind === 'message') {
                const row = this._buildMessageRow(entries, i, c, flags, state);
                if (row) {
                    applyEnterIdx(row);
                    listEl.appendChild(row);
                }
            }
        }
    },

    /** Build the Grid card thumbnail area with typed fallback and media badges. */
    _buildGridThumb(msg, ctx, subtype) {
        const thumb = this._el('div', 'tg-msg-thumb');
        const visualKind = this.classifyVisualMediaKind(msg);
        if (visualKind === 'image-file') {
            thumb.classList.add('tg-thumb-fallback', 'tg-kind-image-file');
            thumb.appendChild(TelegramMediaViewer.createFileFallbackCard(msg, 'grid'));
            thumb.appendChild(this._el(
                'span',
                'tg-file-kind-pill tg-pill-image-file',
                this._t(ctx, 'telegram.badge_image_file', 'Image File')
            ));
        } else if (msg.thumb_url) {
            const img = document.createElement('img');
            img.loading = 'lazy';
            img.alt = '';
            thumb.appendChild(img);
            this._attachProgressiveImage(img, thumb, msg, 'tile', ctx);
        } else {
            thumb.classList.add('tg-thumb-fallback');
            thumb.appendChild(TelegramMediaViewer.createFileIconElement(msg));
        }
        if (subtype === 'video' || subtype === 'gif') {
            const play = this._el('div', 'tg-media-play-badge');
            play.appendChild(this._el('i', 'fas fa-play'));
            thumb.appendChild(play);
            const dur = subtype === 'gif' ? 'GIF' : (Number(msg.duration_sec) > 0 ? this.formatDuration(msg.duration_sec) : '');
            if (dur) thumb.appendChild(this._el('span', 'tg-media-badge tg-media-duration', dur));
        } else if ((subtype === 'audio' || subtype === 'voice') && !msg.thumb_url) {
            const icon = this._el('div', 'tg-media-play-badge');
            icon.appendChild(this._el('i', 'fas fa-headphones'));
            thumb.appendChild(icon);
        }
        if (subtype === 'photo' && !msg.thumb_url) {
            thumb.appendChild(this._el('div', 'tg-media-badge tg-media-duration', this._t(ctx, 'telegram.media_photo', 'Photo')));
        }
        if (subtype === 'video' || subtype === 'gif' || subtype === 'photo' || subtype === 'document') {
            const resTag = this._formatResolutionTag(msg.width, msg.height);
            const extTag = this._extractExtTag(msg.file_name, msg.mime_type);
            const infoBadge = this._makeMediaInfoBadge([resTag, extTag].filter(Boolean).join(' · '));
            if (infoBadge) thumb.appendChild(infoBadge);
        }
        return thumb;
    },

    /** Handle a Grid card click: modifiers/active selection, else consistent media preview. */
    _handleGridCardClick(cardEl, msg, ctx, subtype) {
        cardEl.addEventListener('click', (e) => {
            if (e.target && e.target.closest && e.target.closest('.tg-select-badge, a.tg-msg-link')) return;
            if (this._consumeLongPress(cardEl, e)) return;
            if (this._hasTextSelection()) return;
            if (!msg.media_type) return;
            if (e.shiftKey) {
                e.preventDefault();
                e.stopPropagation();
                if (typeof ctx.onRangeSelect === 'function') ctx.onRangeSelect(msg);
                return;
            }
            if (e.ctrlKey || e.metaKey) {
                e.preventDefault();
                e.stopPropagation();
                this._toggleSelectionWithPolish(cardEl, msg, ctx, null);
                return;
            }
            if (this._isSelecting(ctx)) {
                e.preventDefault();
                e.stopPropagation();
                this._toggleSelectionWithPolish(cardEl, msg, ctx, null);
                return;
            }
            if (subtype === 'photo') {
                const thumb = cardEl.querySelector('.tg-msg-thumb');
                if (!thumb || thumb.classList.contains('tg-thumb-fallback')) return;
                if (!(msg.full_image_url || msg.thumb_url)) return;
                if (typeof ctx.onOpenPhoto === 'function') ctx.onOpenPhoto(msg);
            } else if (subtype === 'video' || subtype === 'gif') {
                if (typeof ctx.onPlayVideo === 'function') ctx.onPlayVideo(msg);
            } else if (subtype === 'audio' || subtype === 'voice') {
                TelegramMediaViewer.toggleAudio(cardEl, msg);
            } else if (subtype === 'document') {
                if (typeof ctx.onOpenFile === 'function') ctx.onOpenFile(msg);
            }
        });
    },

    /** Build one Grid media card (newest-first iteration handled by renderGrid). */
    _buildGridCard(msg, ctx) {
        const subtype = String(msg.media_subtype || msg.media_type || '').toLowerCase();
        const key = `${msg.chat_id}:${msg.msg_id}`;
        const selected = Boolean(ctx.selectedMap && typeof ctx.selectedMap.has === 'function' && ctx.selectedMap.has(key));
        const card = this._el('div', 'tg-msg-card tg-grid-card');
        const visualKind = this.classifyVisualMediaKind(msg);
        if (visualKind) card.classList.add(`tg-kind-${visualKind}`);
        card.dataset.chatId = String(msg.chat_id ?? '');
        card.dataset.msgId = String(msg.msg_id ?? '');
        if (msg.media_type) card.classList.add('is-selectable');
        if (selected) card.classList.add('selected');
        if (ctx.highlightMsgId !== undefined && ctx.highlightMsgId !== null
            && Number(ctx.highlightMsgId) === Number(msg.msg_id)) {
            card.classList.add('is-highlighted');
        }
        if (msg.media_type) card.appendChild(this._makeSelectBadge(msg, ctx, selected));
        card.appendChild(this._buildGridThumb(msg, ctx, subtype));
        const body = this._el('div', 'tg-grid-msg-body');
        const fallbackName = subtype ? this._mediaLabel(ctx, subtype) : this._t(ctx, 'telegram.media_document', 'File');
        const title = msg.file_name || msg.audio_title || msg.text || fallbackName;
        body.appendChild(this._el('div', 'tg-msg-title', String(title)));
        const meta = this._el('div', 'tg-msg-meta');
        meta.appendChild(this._el('span', '', subtype ? this._mediaLabel(ctx, subtype) : 'Text'));
        const sizeText = this._formatBytes(msg.file_size);
        const dateText = this.formatDialogTime(msg.date, ctx.t);
        const extTag = this._extractExtTag(msg.file_name, msg.mime_type);
        meta.appendChild(this._el('span', '', [extTag, sizeText || dateText].filter(Boolean).join(' · ')));
        body.appendChild(meta);
        card.appendChild(body);
        this._bindLongPress(card, msg, ctx);
        this._bindContextMenu(card, msg, ctx);
        this._handleGridCardClick(card, msg, ctx, subtype);
        if (msg.media_type && Array.isArray(ctx.selectableOrder)) {
            ctx.selectableOrder.push({ key, msg });
        }
        if (subtype === 'photo' && Array.isArray(ctx.photoItems)) {
            ctx.photoItems.push(msg);
        }
        return card;
    },

    /** Render the pure media Grid view in descending (newest-first) order. */
    renderGrid(listEl, descMessages, ctx) {
        if (!listEl) return;
        const c = ctx || {};
        if (!Array.isArray(c.selectableOrder)) c.selectableOrder = [];
        c.selectableOrder.length = 0;
        if (!Array.isArray(c.photoItems)) c.photoItems = [];
        c.photoItems.length = 0;
        listEl.replaceChildren();
        const source = Array.isArray(descMessages) ? descMessages : [];
        const mediaItems = source.filter((m) => m && Boolean(m.media_type));
        const items = mediaItems.length ? mediaItems : source.filter(Boolean);
        const animateEnter = Boolean(c.animateEnter);
        listEl.classList.toggle('tg-animate-enter', animateEnter);
        items.forEach((msg, idx) => {
            const card = this._buildGridCard(msg, c);
            if (animateEnter && idx < 14 && card.style && typeof card.style.setProperty === 'function') {
                card.style.setProperty('--tg-enter-idx', String(idx));
            }
            listEl.appendChild(card);
        });
    },
};

window.TelegramMessageRenderer = TelegramMessageRenderer;
