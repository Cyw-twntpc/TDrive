/**
 * @fileoverview Shared visual helpers for #page-telegram: deterministic avatars,
 * typed file-icon tiles with broken-thumbnail fallbacks, single-active inline
 * audio/voice playback, and the in-page photo lightbox.
 */
const TelegramMediaViewer = {
    AVATAR_PALETTE: [
        '#E17076',
        '#FAA774',
        '#A695E7',
        '#7BC862',
        '#6EC9CB',
        '#65AADD',
        '#EE7AAE',
    ],

    _audioEl: null,
    _activeKey: null,
    _activeCard: null,
    _activeMsg: null,
    _lightboxItems: [],
    _lightboxIndex: 0,
    _lightboxBound: false,
    _lightboxStage: '',
    _closingLightbox: false,

    /** Resolve the global UIManager even though it is declared as a lexical const. */
    _getUIManager() {
        if (typeof UIManager !== 'undefined') return UIManager;
        if (typeof window !== 'undefined' && window.UIManager) return window.UIManager;
        return null;
    },

    /** Report a non-fatal media failure without throwing when ToastManager is absent. */
    _toastError(message) {
        if (typeof ToastManager !== 'undefined' && ToastManager && typeof ToastManager.error === 'function') {
            ToastManager.error(message);
        }
    },

    /** Deterministically pick an accessible avatar hue from a numeric seed. */
    getAvatarColor(seedId) {
        const idx = Math.abs(Number(seedId) || 0) % this.AVATAR_PALETTE.length;
        return this.AVATAR_PALETTE[idx];
    },

    /** Extract up to two uppercase initials, supporting CJK and multi-word names. */
    getInitials(title) {
        const raw = String(title || '').trim();
        if (!raw) return '?';
        const words = raw.split(/\s+/).filter(Boolean);
        if (words.length >= 2) {
            const a = Array.from(words[0])[0] || '';
            const b = Array.from(words[1])[0] || '';
            return (a + b).toUpperCase() || '?';
        }
        const chars = Array.from(words[0] || raw);
        return chars.slice(0, 2).join('').toUpperCase() || '?';
    },

    /** Build a circular avatar element with deterministic initials fallback. */
    createAvatarElement(avatarUrl, title, seedId, sizeClass = 'tg-avatar-md') {
        const el = document.createElement('div');
        el.className = `tg-avatar ${sizeClass}`.trim();
        el.style.backgroundColor = this.getAvatarColor(seedId);
        if (title) el.title = String(title);

        const renderInitials = () => {
            const old = el.querySelector('span.tg-avatar-initials');
            if (old) old.remove();
            const span = document.createElement('span');
            span.className = 'tg-avatar-initials';
            span.textContent = this.getInitials(title);
            el.appendChild(span);
        };

        const url = String(avatarUrl || '').trim();
        if (!url) {
            renderInitials();
            return el;
        }
        const img = document.createElement('img');
        img.loading = 'lazy';
        img.alt = '';
        img.addEventListener('error', () => {
            img.remove();
            renderInitials();
        });
        img.src = url;
        el.appendChild(img);
        return el;
    },

    /** Resolve icon/tile metadata for a Telegram file using TDrive's typed tiles. */
    getFileIconMeta(fileName, mediaType, mimeType) {
        const name = String(fileName || '');
        const media = String(mediaType || '').toLowerCase();
        const mime = String(mimeType || '').toLowerCase();
        const ui = this._getUIManager();
        let tile = '';
        let icon = '';
        if (ui && typeof ui.getFileTileClass === 'function') {
            tile = ui.getFileTileClass(name, false) || '';
        }
        if (ui && typeof ui.getFileTypeIcon === 'function') {
            icon = ui.getFileTypeIcon(name) || '';
        }
        const isDefault = !tile || tile === 'tile-default' || !icon || icon === 'fa-solid fa-file' || icon === 'fa-regular fa-file';
        if (isDefault) {
            if (mime === 'application/pdf' || mime.includes('pdf')) {
                tile = 'tile-pdf';
                icon = 'fa-solid fa-file-pdf';
            } else if (media === 'video' || media === 'gif' || mime.startsWith('video/')) {
                tile = 'tile-video';
                icon = 'fa-solid fa-file-video';
            } else if (media === 'audio' || media === 'voice' || mime.startsWith('audio/')) {
                tile = 'tile-audio';
                icon = 'fa-solid fa-file-audio';
            } else if (media === 'photo' || mime.startsWith('image/')) {
                tile = 'tile-image';
                icon = 'fa-solid fa-file-image';
            } else if (mime.startsWith('text/') || mime === 'application/json') {
                tile = 'tile-code';
                icon = 'fa-solid fa-file-code';
            } else {
                tile = tile || 'tile-default';
                icon = icon || 'fa-solid fa-file';
            }
        }
        let extension = '';
        const dot = name.lastIndexOf('.');
        if (dot > 0 && dot < name.length - 1) {
            extension = name.slice(dot + 1).toUpperCase().slice(0, 4);
        } else if (mime === 'application/pdf') {
            extension = 'PDF';
        } else if (media === 'video' || media === 'gif') {
            extension = media === 'gif' ? 'GIF' : 'MP4';
        } else if (media === 'audio' || media === 'voice') {
            extension = 'AUDIO';
        } else if (media === 'photo') {
            extension = 'IMG';
        }
        return { iconClass: icon, tileClass: tile, extension };
    },

    /** Build a tinted file-type icon tile element for a message or file-like object. */
    createFileIconElement(msg, extraClass = '') {
        const info = msg || {};
        const meta = this.getFileIconMeta(
            info.file_name || info.fileName || '',
            info.media_subtype || info.media_type || info.mediaType || '',
            info.mime_type || info.mimeType || ''
        );
        const tile = document.createElement('div');
        tile.className = `tg-file-icon-tile ${meta.tileClass} ${extraClass}`.trim();
        const icon = document.createElement('i');
        icon.className = meta.iconClass;
        tile.appendChild(icon);
        if (meta.extension) {
            const tag = document.createElement('span');
            tag.className = 'tg-file-ext-tag';
            tag.textContent = meta.extension;
            tile.appendChild(tag);
        }
        return tile;
    },

    /** Format a byte count through UIManager with a local fallback. */
    _formatFileSize(bytes) {
        const num = Number(bytes) || 0;
        if (num <= 0) return '';
        const ui = this._getUIManager();
        if (ui && typeof ui.formatBytes === 'function') return ui.formatBytes(num);
        const units = ['B', 'KB', 'MB', 'GB', 'TB'];
        let idx = 0;
        let value = num;
        while (value >= 1024 && idx < units.length - 1) {
            value /= 1024;
            idx += 1;
        }
        return `${parseFloat(value.toFixed(1))} ${units[idx]}`;
    },

    /** Build a thumbnail-failure card that always shows a typed icon plus filename and size. */
    createFileFallbackCard(msg, variant = 'bubble') {
        const info = msg || {};
        const mode = String(variant || 'bubble');
        const card = document.createElement('div');
        card.className = `tg-file-fallback-card${mode === 'album' ? ' is-album' : ''}${mode === 'grid' ? ' is-grid' : ''}`;
        const fallbackName = `${info.media_subtype || info.media_type || 'file'}_${info.msg_id || ''}`;
        const fileName = String(info.file_name || info.audio_title || fallbackName);
        const iconMsg = { ...info, file_name: info.file_name || fileName };
        card.appendChild(this.createFileIconElement(iconMsg, mode === 'album' ? 'tg-file-icon-sm' : ''));

        const meta = document.createElement('div');
        meta.className = 'tg-file-fallback-meta';
        const nameEl = document.createElement('div');
        nameEl.className = 'tg-file-fallback-name';
        nameEl.textContent = fileName;
        nameEl.title = fileName;
        meta.appendChild(nameEl);

        let sizeText = this._formatFileSize(info.file_size);
        if (!sizeText) {
            const metaInfo = this.getFileIconMeta(
                fileName,
                info.media_subtype || info.media_type || '',
                info.mime_type || ''
            );
            sizeText = String(info.mime_type || metaInfo.extension || '');
        }
        if (sizeText) {
            const sizeEl = document.createElement('div');
            sizeEl.className = 'tg-file-fallback-size';
            sizeEl.textContent = sizeText;
            meta.appendChild(sizeEl);
        }
        card.appendChild(meta);
        return card;
    },

    /** Attach a JS error listener that swaps a broken media thumbnail for a typed fallback. */
    attachThumbFallback(imgEl, msg, containerEl, mode = 'tile', onFallback = null) {
        if (!imgEl) return;
        imgEl.addEventListener('error', () => {
            const prevHeight = containerEl && typeof containerEl.getBoundingClientRect === 'function'
                ? containerEl.getBoundingClientRect().height
                : 0;
            if (imgEl.parentNode) imgEl.remove();
            if (!containerEl) return;
            containerEl.classList.remove('is-loading');
            containerEl.classList.add('tg-thumb-fallback');
            if (containerEl.style) {
                containerEl.style.width = '';
                containerEl.style.height = '';
            }
            while (containerEl.firstChild) containerEl.removeChild(containerEl.firstChild);
            if (msg && msg.media_subtype === 'sticker') {
                if (msg.sticker_alt) {
                    const emoji = document.createElement('span');
                    emoji.className = 'tg-sticker-fallback';
                    emoji.textContent = msg.sticker_alt;
                    containerEl.appendChild(emoji);
                    if (typeof onFallback === 'function') onFallback(containerEl, prevHeight);
                    return;
                }
                containerEl.appendChild(this.createFileIconElement(msg, 'tg-file-icon-sm'));
                if (typeof onFallback === 'function') onFallback(containerEl, prevHeight);
                return;
            }
            if (mode === 'bubble' || mode === 'album') {
                containerEl.appendChild(this.createFileFallbackCard(msg, mode));
                if (typeof onFallback === 'function') onFallback(containerEl, prevHeight);
                return;
            }
            containerEl.appendChild(this.createFileIconElement(msg, mode === 'compact' ? 'tg-file-icon-sm' : ''));
            if (typeof onFallback === 'function') onFallback(containerEl, prevHeight);
        });
    },

    /** Stable key identifying a message across card re-renders. */
    _msgKey(msg) {
        if (!msg) return '';
        return `${msg.chat_id ?? ''}:${msg.msg_id ?? msg.preview_url ?? ''}`;
    },

    /** Format seconds as M:SS or H:MM:SS for inline player labels. */
    _fmtDuration(sec) {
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

    /** Resolve a usable duration, falling back to message metadata for streams. */
    _resolveDuration(audio, msg) {
        let dur = audio && Number(audio.duration);
        if (!Number.isFinite(dur) || dur <= 0 || dur === Infinity) {
            dur = Number(msg && msg.duration_sec);
        }
        if (!Number.isFinite(dur) || dur <= 0 || dur === Infinity) return 0;
        return dur;
    },

    /** Update the play/pause icon on an audio card. */
    _setAudioIcon(cardEl, playing) {
        if (!cardEl) return;
        const icon = cardEl.querySelector('.tg-audio-play-btn i');
        if (icon) icon.className = playing ? 'fas fa-pause' : 'fas fa-play';
    },

    /** Update progress fill, waveform highlight, and time label for an audio card. */
    _syncAudioUi(cardEl, msg, ratio, current, duration) {
        if (!cardEl) return;
        const clamped = Math.max(0, Math.min(1, Number(ratio) || 0));
        const fill = cardEl.querySelector('.tg-audio-fill');
        if (fill) fill.style.width = `${Math.round(clamped * 100)}%`;
        const bars = cardEl.querySelectorAll('.tg-voice-wave-bar');
        if (bars.length) {
            bars.forEach((bar, idx) => {
                const threshold = (idx + 1) / bars.length;
                bar.classList.toggle('is-played', threshold <= clamped + 0.001);
            });
        }
        const timeEl = cardEl.querySelector('.tg-audio-time');
        if (timeEl) {
            const total = duration || this._resolveDuration(this._audioEl, msg);
            timeEl.textContent = `${this._fmtDuration(current)} / ${this._fmtDuration(total)}`;
        }
    },

    /** Toggle inline playback for an audio or voice message, ensuring one active player. */
    toggleAudio(cardEl, msg) {
        if (!msg) return;
        const key = this._msgKey(msg);
        if (this._activeKey === key && this._audioEl) {
            const audio = this._audioEl;
            if (audio.paused) {
                this._setAudioIcon(cardEl || this._activeCard, true);
                const p = audio.play();
                if (p && typeof p.catch === 'function') p.catch(() => {});
            } else {
                audio.pause();
                this._setAudioIcon(cardEl || this._activeCard, false);
            }
            return;
        }
        this.stopAudio();
        const url = String(msg.preview_url || '');
        if (!url) {
            this._toastError('Audio preview is unavailable.');
            return;
        }
        const audio = new Audio(url);
        this._audioEl = audio;
        this._activeKey = key;
        this._activeCard = cardEl || null;
        this._activeMsg = msg;

        audio.addEventListener('timeupdate', () => {
            if (this._audioEl !== audio) return;
            const dur = this._resolveDuration(audio, msg);
            const cur = Number(audio.currentTime) || 0;
            this._syncAudioUi(this._activeCard, msg, dur > 0 ? cur / dur : 0, cur, dur);
        });
        audio.addEventListener('ended', () => {
            if (this._audioEl !== audio) return;
            audio.currentTime = 0;
            const dur = this._resolveDuration(audio, msg);
            this._syncAudioUi(this._activeCard, msg, 0, 0, dur);
            this._setAudioIcon(this._activeCard, false);
        });
        audio.addEventListener('error', () => {
            if (this._audioEl !== audio) return;
            this._setAudioIcon(this._activeCard, false);
            this._activeKey = null;
            this._activeCard = null;
            this._activeMsg = null;
            this._audioEl = null;
            this._toastError('Unable to play this audio preview.');
        });
        this._setAudioIcon(cardEl, true);
        this._syncAudioUi(cardEl, msg, 0, 0, Number(msg.duration_sec) || 0);
        const p = audio.play();
        if (p && typeof p.catch === 'function') {
            p.catch(() => {
                if (this._audioEl === audio) {
                    this._setAudioIcon(this._activeCard, false);
                }
            });
        }
    },

    /** Seek the active audio/voice message using a click position on its track. */
    seekAudio(cardEl, msg, trackEl, mouseEvent) {
        if (!msg || !trackEl || !mouseEvent) return;
        const key = this._msgKey(msg);
        if (this._activeKey !== key || !this._audioEl) return;
        const rect = trackEl.getBoundingClientRect();
        const width = rect.width || 0;
        const ratio = width > 0 ? Math.max(0, Math.min(1, (mouseEvent.clientX - rect.left) / width)) : 0;
        const dur = this._resolveDuration(this._audioEl, msg);
        if (dur > 0) {
            try {
                this._audioEl.currentTime = dur * ratio;
            } catch (_err) {
                // Seeking before metadata is ready is ignored by the browser.
            }
        }
        this._syncAudioUi(cardEl || this._activeCard, msg, ratio, dur * ratio, dur);
    },

    /** Stop the active inline audio/voice player and reset its button state. */
    stopAudio() {
        if (this._audioEl) {
            const audio = this._audioEl;
            audio.pause();
            audio.onended = null;
            audio.ontimeupdate = null;
            audio.onerror = null;
            audio.src = '';
        }
        this._setAudioIcon(this._activeCard, false);
        this._audioEl = null;
        this._activeKey = null;
        this._activeCard = null;
        this._activeMsg = null;
    },

    /** Locate a lightbox element by ID without caching stale nodes. */
    _lbEl(id) {
        return document.getElementById(id);
    },

    /** Show a typed file icon placeholder inside the lightbox when all image URLs fail. */
    _showLightboxFallback(item) {
        const stage = document.querySelector('#tg-photo-lightbox .tg-lightbox-stage');
        const img = this._lbEl('tg-lightbox-img');
        if (!stage) return;
        const old = stage.querySelector('.tg-lightbox-fallback');
        if (old) old.remove();
        if (img) img.classList.add('hidden');
        const fallback = this.createFileIconElement(item || {}, 'tg-lightbox-fallback');
        stage.appendChild(fallback);
    },

    /** Render the current lightbox item, respecting full-image -> thumb fallback order. */
    _renderLightbox() {
        const box = this._lbEl('tg-photo-lightbox');
        const img = this._lbEl('tg-lightbox-img');
        const caption = this._lbEl('tg-lightbox-caption');
        const prevBtn = this._lbEl('tg-lightbox-prev-btn');
        const nextBtn = this._lbEl('tg-lightbox-next-btn');
        if (!box || !img) return;
        const stage = box.querySelector('.tg-lightbox-stage');
        if (stage) {
            const old = stage.querySelector('.tg-lightbox-fallback');
            if (old) old.remove();
        }
        const items = this._lightboxItems;
        const item = items[this._lightboxIndex];
        if (!item) return;
        img.classList.remove('hidden', 'is-zoomed');
        box.classList.remove('is-zoomed');
        const full = String(item.full_image_url || '');
        const thumb = String(item.thumb_url || '');
        const src = full || thumb;
        this._lightboxStage = full ? 'full' : (thumb ? 'thumb' : '');
        this._closingLightbox = true;
        if (src) {
            img.src = src;
        } else {
            img.removeAttribute('src');
        }
        this._closingLightbox = false;
        if (!src) this._showLightboxFallback(item);
        if (caption) {
            const label = String(item.file_name || item.text || '').trim();
            const count = `${this._lightboxIndex + 1} / ${items.length}`;
            caption.textContent = label ? `${label} · ${count}` : count;
        }
        if (prevBtn) prevBtn.disabled = items.length <= 1 || this._lightboxIndex <= 0;
        if (nextBtn) nextBtn.disabled = items.length <= 1 || this._lightboxIndex >= items.length - 1;
        box.classList.remove('hidden');
    },

    /** Bind lightbox controls, backdrop, keyboard, and image error handling once. */
    _bindLightbox() {
        if (this._lightboxBound) return;
        const box = this._lbEl('tg-photo-lightbox');
        if (!box) return;
        this._lightboxBound = true;
        const closeBtn = this._lbEl('tg-lightbox-close-btn');
        const prevBtn = this._lbEl('tg-lightbox-prev-btn');
        const nextBtn = this._lbEl('tg-lightbox-next-btn');
        const zoomBtn = this._lbEl('tg-lightbox-zoom-btn');
        const backdrop = this._lbEl('tg-lightbox-backdrop');
        const img = this._lbEl('tg-lightbox-img');
        closeBtn?.addEventListener('click', () => this.closeLightbox());
        prevBtn?.addEventListener('click', () => this.stepLightbox(-1));
        nextBtn?.addEventListener('click', () => this.stepLightbox(1));
        zoomBtn?.addEventListener('click', () => this.toggleZoom());
        backdrop?.addEventListener('click', () => this.closeLightbox());
        img?.addEventListener('click', () => this.toggleZoom());
        img?.addEventListener('error', () => {
            if (this._closingLightbox) return;
            const item = this._lightboxItems[this._lightboxIndex];
            if (!item) return;
            if (this._lightboxStage === 'full' && item.thumb_url && item.thumb_url !== item.full_image_url) {
                this._lightboxStage = 'thumb';
                img.src = item.thumb_url;
                return;
            }
            this._showLightboxFallback(item);
        });
        document.addEventListener('keydown', (evt) => {
            const overlay = this._lbEl('tg-photo-lightbox');
            if (!overlay || overlay.classList.contains('hidden')) return;
            if (evt.key === 'Escape') {
                evt.preventDefault();
                this.closeLightbox();
            } else if (evt.key === 'ArrowLeft') {
                evt.preventDefault();
                this.stepLightbox(-1);
            } else if (evt.key === 'ArrowRight') {
                evt.preventDefault();
                this.stepLightbox(1);
            }
        });
    },

    /** Open the photo lightbox at the requested index. */
    openLightbox(photoItems, startIndex = 0) {
        const items = Array.isArray(photoItems) ? photoItems.filter(Boolean) : [];
        if (!items.length) return;
        this._bindLightbox();
        this._lightboxItems = items;
        const idx = Number.isFinite(Number(startIndex)) ? Math.trunc(Number(startIndex)) : 0;
        this._lightboxIndex = Math.max(0, Math.min(items.length - 1, idx));
        this._renderLightbox();
    },

    /** Close the photo lightbox and reset transient state. */
    closeLightbox() {
        const box = this._lbEl('tg-photo-lightbox');
        const img = this._lbEl('tg-lightbox-img');
        if (box) {
            box.classList.add('hidden');
            box.classList.remove('is-zoomed');
            const fallback = box.querySelector('.tg-lightbox-fallback');
            if (fallback) fallback.remove();
        }
        if (img) {
            this._closingLightbox = true;
            img.removeAttribute('src');
            img.classList.remove('is-zoomed');
            img.classList.remove('hidden');
            this._closingLightbox = false;
        }
        this._lightboxStage = '';
        this._lightboxItems = [];
        this._lightboxIndex = 0;
    },

    /** Move to the previous/next lightbox item without wrapping past the ends. */
    stepLightbox(delta) {
        const items = this._lightboxItems;
        if (!items.length) return;
        const next = this._lightboxIndex + (Number(delta) || 0);
        const clamped = Math.max(0, Math.min(items.length - 1, next));
        if (clamped === this._lightboxIndex) return;
        this._lightboxIndex = clamped;
        this._renderLightbox();
    },

    /** Toggle zoom state on the lightbox image. */
    toggleZoom() {
        const box = this._lbEl('tg-photo-lightbox');
        const img = this._lbEl('tg-lightbox-img');
        if (!box || !img) return;
        const zoomed = !img.classList.contains('is-zoomed');
        img.classList.toggle('is-zoomed', zoomed);
        box.classList.toggle('is-zoomed', zoomed);
    },
};

window.TelegramMediaViewer = TelegramMediaViewer;
