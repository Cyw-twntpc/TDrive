/**
 * @fileoverview Telegram Desktop-style message renderer for #page-telegram.
 * Produces DOM-only markup (no raw HTML injection) for the Timeline and Grid
 * views, including albums, reply quotes, polls, link previews, stickers,
 * inline audio/voice cards, document cards, and smart multi-select badges.
 */
const TelegramMessageRenderer = {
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

    /** Group descending messages into chronological timeline rows (date/service/album/message). */
    groupMessagesForTimeline(descMessages, tFn) {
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
        return entries;
    },

    /** Build a selection badge checkbox for an ingestible media message. */
    _makeSelectBadge(msg, ctx, selected) {
        const badge = this._el('div', 'tg-select-badge');
        const input = document.createElement('input');
        input.type = 'checkbox';
        input.className = 'tg-msg-check';
        input.checked = Boolean(selected);
        badge.appendChild(input);
        input.addEventListener('click', (e) => e.stopPropagation());
        input.addEventListener('change', () => {
            if (ctx && typeof ctx.onToggleSelect === 'function') {
                ctx.onToggleSelect(msg, input.checked);
            }
        });
        badge.addEventListener('click', (e) => {
            if (e.target === badge) {
                e.stopPropagation();
                input.checked = !input.checked;
                if (ctx && typeof ctx.onToggleSelect === 'function') {
                    ctx.onToggleSelect(msg, input.checked);
                }
            }
        });
        return badge;
    },

    /** Attach Ctrl/Meta toggle and Shift range selection listeners to a media card. */
    _bindCardSelection(cardEl, msg, ctx) {
        if (!cardEl || !msg) return;
        cardEl.addEventListener('click', (e) => {
            if (!msg.media_type) return;
            if (e.target && e.target.closest && e.target.closest('.tg-select-badge')) return;
            if (e.ctrlKey || e.metaKey) {
                e.preventDefault();
                e.stopPropagation();
                if (ctx && typeof ctx.onToggleSelect === 'function') ctx.onToggleSelect(msg);
            } else if (e.shiftKey) {
                e.preventDefault();
                e.stopPropagation();
                if (ctx && typeof ctx.onRangeSelect === 'function') ctx.onRangeSelect(msg);
            }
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
            if (msg.reply_to_msg_id !== undefined && msg.reply_to_msg_id !== null
                && ctx && typeof ctx.onJumpReply === 'function') {
                ctx.onJumpReply(msg.reply_to_msg_id);
            }
        });
        return btn;
    },

    /** Build the timestamp + lock footer shared by bubbles and albums. */
    _buildFooter(msg) {
        const footer = this._el('div', 'tg-bubble-footer');
        footer.appendChild(this._el('span', 'tg-msg-time', this.formatTime(msg && msg.date)));
        if (msg && msg.noforwards) {
            footer.appendChild(this._el('i', 'fas fa-lock'));
        }
        return footer;
    },

    /** Build a photo media block that opens the in-page lightbox. */
    _buildPhotoMedia(msg, ctx) {
        const box = this._el('div', 'tg-media-photo');
        if (msg.thumb_url) {
            const img = document.createElement('img');
            img.loading = 'lazy';
            img.alt = '';
            TelegramMediaViewer.attachThumbFallback(img, msg, box, 'compact');
            img.src = msg.thumb_url;
            box.appendChild(img);
        } else {
            box.classList.add('tg-thumb-fallback');
            box.appendChild(TelegramMediaViewer.createFileIconElement(msg, 'tg-file-icon-sm'));
        }
        box.addEventListener('click', (e) => {
            if (e.ctrlKey || e.metaKey || e.shiftKey) return;
            e.stopPropagation();
            if (ctx && typeof ctx.onOpenPhoto === 'function') ctx.onOpenPhoto(msg);
        });
        return box;
    },

    /** Build a video/GIF media block with play overlay, duration, and size badges. */
    _buildVideoMedia(msg, ctx, subtype) {
        const isGif = String(subtype || '').toLowerCase() === 'gif';
        const box = this._el('div', 'tg-media-video');
        const thumbWrap = this._el('div', 'tg-media-thumb');
        if (msg.thumb_url) {
            const img = document.createElement('img');
            img.loading = 'lazy';
            img.alt = '';
            TelegramMediaViewer.attachThumbFallback(img, msg, thumbWrap, 'tile');
            img.src = msg.thumb_url;
            thumbWrap.appendChild(img);
        } else {
            thumbWrap.appendChild(TelegramMediaViewer.createFileIconElement(msg));
        }
        box.appendChild(thumbWrap);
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
        box.addEventListener('click', (e) => {
            if (e.ctrlKey || e.metaKey || e.shiftKey) return;
            e.stopPropagation();
            if (ctx && typeof ctx.onPlayVideo === 'function') ctx.onPlayVideo(msg);
        });
        return box;
    },

    /** Build a frameless sticker block with emoji/icon fallback. */
    _buildStickerMedia(msg) {
        const wrap = this._el('div', 'tg-sticker-wrap');
        if (msg.thumb_url) {
            const img = document.createElement('img');
            img.loading = 'lazy';
            img.alt = msg.sticker_alt || '';
            TelegramMediaViewer.attachThumbFallback(img, msg, wrap, 'tile');
            img.src = msg.thumb_url;
            wrap.appendChild(img);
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

    /** Build a Telegram Desktop-style document card with thumbnail swap fallback. */
    _buildDocumentMedia(msg, ctx) {
        const card = this._el('div', 'tg-doc-card');
        if (msg.thumb_url) {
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
        if (sub) meta.appendChild(this._el('div', 'tg-doc-sub', sub));
        card.appendChild(meta);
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
        if (kind === 'sticker') return this._buildStickerMedia(msg);
        if (kind === 'voice' || kind === 'audio') return this._buildAudioMedia(msg, ctx);
        if (kind === 'document') return this._buildDocumentMedia(msg, ctx);
        if (kind === 'poll' || msg.poll) return this._buildPollMedia(msg, ctx);
        if (kind === 'webpage' || msg.webpage) return this._buildWebpageMedia(msg, ctx);
        return null;
    },

    /** Build one timeline bubble card (text and/or rich media plus select badge). */
    _buildMessageBubble(msg, ctx, opts) {
        const bubble = this._el('div', 'tg-bubble tg-msg-card');
        bubble.dataset.chatId = String(msg.chat_id ?? '');
        bubble.dataset.msgId = String(msg.msg_id ?? '');
        if (opts.selected) bubble.classList.add('selected');
        if (opts.highlighted) bubble.classList.add('is-highlighted');
        const subtype = String(msg.media_subtype || '').toLowerCase();
        if (subtype === 'sticker') bubble.classList.add('tg-bubble-sticker');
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
        const media = this._buildMediaElement(msg, ctx);
        if (media) bubble.appendChild(media);
        if (msg.text) bubble.appendChild(this._el('div', 'tg-bubble-text', msg.text));
        bubble.appendChild(this._buildFooter(msg));
        if (msg.media_type) {
            bubble.appendChild(this._makeSelectBadge(msg, ctx, opts.selected));
        }
        this._bindCardSelection(bubble, msg, ctx);
        return bubble;
    },

    /** Build a compact avatar slot for group/channel incoming runs. */
    _buildAvatarSlot(msg) {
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

    /** Build one chronological timeline message row with avatar, bubble, and optional sender header. */
    _buildMessageRow(entries, idx, ctx, flags, state) {
        const msg = entries[idx].msg;
        const outgoing = Boolean(msg.is_outgoing) && !flags.isChannel;
        const senderKey = this._senderKey(msg);
        const showSender = !outgoing && flags.isGroupLike && Boolean(msg.sender_name)
            && senderKey !== state.prevSenderKey;
        const lastInRun = this._isLastInSenderRun(entries, idx, senderKey, flags.isChannel);
        const showAvatar = !outgoing && flags.isGroupLike && Boolean(msg.sender_name || msg.sender_id) && lastInRun;
        const row = this._el('div', `tg-msg-row ${outgoing ? 'is-outgoing' : 'is-incoming'}`);
        if (showAvatar) row.appendChild(this._buildAvatarSlot(msg));
        const key = `${msg.chat_id}:${msg.msg_id}`;
        const selected = Boolean(ctx.selectedMap && typeof ctx.selectedMap.has === 'function' && ctx.selectedMap.has(key));
        const highlighted = ctx.highlightMsgId !== undefined && ctx.highlightMsgId !== null
            && Number(ctx.highlightMsgId) === Number(msg.msg_id);
        const bubble = this._buildMessageBubble(msg, ctx, { selected, highlighted, showSender, showAvatar });
        row.appendChild(bubble);
        state.prevSenderKey = outgoing ? null : senderKey;
        if (msg.media_type && Array.isArray(ctx.selectableOrder)) {
            ctx.selectableOrder.push({ key, msg });
        }
        if (String(msg.media_subtype || '').toLowerCase() === 'photo' && Array.isArray(ctx.photoItems)) {
            ctx.photoItems.push(msg);
        }
        return row;
    },

    /** Build one album media tile with thumbnail fallback, play badge, and selection. */
    _buildAlbumTile(item, ctx) {
        const subtype = String(item.media_subtype || '').toLowerCase();
        const key = `${item.chat_id}:${item.msg_id}`;
        const selected = Boolean(ctx.selectedMap && typeof ctx.selectedMap.has === 'function' && ctx.selectedMap.has(key));
        const tile = this._el('div', 'tg-album-tile tg-msg-card');
        tile.dataset.chatId = String(item.chat_id ?? '');
        tile.dataset.msgId = String(item.msg_id ?? '');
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
            TelegramMediaViewer.attachThumbFallback(img, item, thumb, 'tile');
            img.src = item.thumb_url;
            thumb.appendChild(img);
        } else {
            thumb.classList.add('tg-thumb-fallback');
            thumb.appendChild(TelegramMediaViewer.createFileIconElement(item));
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
        tile.addEventListener('click', (e) => {
            if (e.target && e.target.closest && e.target.closest('.tg-select-badge')) return;
            if (e.ctrlKey || e.metaKey) {
                if (!item.media_type) return;
                e.preventDefault();
                e.stopPropagation();
                if (typeof ctx.onToggleSelect === 'function') ctx.onToggleSelect(item);
                return;
            }
            if (e.shiftKey) {
                if (!item.media_type) return;
                e.preventDefault();
                e.stopPropagation();
                if (typeof ctx.onRangeSelect === 'function') ctx.onRangeSelect(item);
                return;
            }
            e.stopPropagation();
            if (subtype === 'video' || subtype === 'gif') {
                if (typeof ctx.onPlayVideo === 'function') ctx.onPlayVideo(item);
            } else if (subtype === 'photo') {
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

    /** Build one album row sharing a caption and footer timestamp across tiles. */
    _buildAlbumRow(entries, idx, ctx, flags, state) {
        const entry = entries[idx];
        const items = Array.isArray(entry.items) ? entry.items : [];
        if (!items.length) return null;
        const lead = entry.leadMsg || items[0];
        const last = items[items.length - 1];
        const outgoing = Boolean(lead.is_outgoing) && !flags.isChannel;
        const senderKey = this._senderKey(lead);
        const showSender = !outgoing && flags.isGroupLike && Boolean(lead.sender_name)
            && senderKey !== state.prevSenderKey;
        const lastInRun = this._isLastInSenderRun(entries, idx, senderKey, flags.isChannel);
        const showAvatar = !outgoing && flags.isGroupLike && Boolean(lead.sender_name || lead.sender_id) && lastInRun;
        const row = this._el('div', `tg-msg-row ${outgoing ? 'is-outgoing' : 'is-incoming'}`);
        if (showAvatar) row.appendChild(this._buildAvatarSlot(lead));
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
        const grid = this._el('div', 'tg-album-grid');
        grid.dataset.count = String(items.length);
        for (const item of items) {
            grid.appendChild(this._buildAlbumTile(item, ctx));
        }
        bubble.appendChild(grid);
        if (lead.text) bubble.appendChild(this._el('div', 'tg-bubble-text', lead.text));
        bubble.appendChild(this._buildFooter(last));
        row.appendChild(bubble);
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
        const entries = this.groupMessagesForTimeline(descMessages, c.t);
        const dialogMeta = c.dialogMeta || {};
        const dtype = String(dialogMeta.type || '').toLowerCase();
        const flags = {
            isChannel: dtype === 'channel',
            isGroupLike: dtype === 'group' || dtype === 'supergroup' || dtype === 'channel',
        };
        const state = { prevSenderKey: null };
        for (let i = 0; i < entries.length; i += 1) {
            const entry = entries[i];
            if (entry.kind === 'date') {
                listEl.appendChild(this._el('div', 'tg-date-divider', entry.label));
                state.prevSenderKey = null;
            } else if (entry.kind === 'service') {
                const msg = entry.msg || {};
                listEl.appendChild(this._el('div', 'tg-service-pill', msg.service_text || msg.text || ''));
                state.prevSenderKey = null;
            } else if (entry.kind === 'album') {
                const row = this._buildAlbumRow(entries, i, c, flags, state);
                if (row) listEl.appendChild(row);
            } else if (entry.kind === 'message') {
                const row = this._buildMessageRow(entries, i, c, flags, state);
                if (row) listEl.appendChild(row);
            }
        }
    },

    /** Build the Grid card thumbnail area with typed fallback and media badges. */
    _buildGridThumb(msg, ctx, subtype) {
        const thumb = this._el('div', 'tg-msg-thumb');
        if (msg.thumb_url) {
            const img = document.createElement('img');
            img.loading = 'lazy';
            img.alt = '';
            TelegramMediaViewer.attachThumbFallback(img, msg, thumb, 'tile');
            img.src = msg.thumb_url;
            thumb.appendChild(img);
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
        return thumb;
    },

    /** Handle a Grid card click: Ctrl/Shift selection, else open media preview. */
    _handleGridCardClick(cardEl, msg, ctx, subtype) {
        cardEl.addEventListener('click', (e) => {
            if (e.target && e.target.closest && e.target.closest('.tg-select-badge')) return;
            if (e.ctrlKey || e.metaKey) {
                if (!msg.media_type) return;
                e.preventDefault();
                e.stopPropagation();
                if (typeof ctx.onToggleSelect === 'function') ctx.onToggleSelect(msg);
                return;
            }
            if (e.shiftKey) {
                if (!msg.media_type) return;
                e.preventDefault();
                e.stopPropagation();
                if (typeof ctx.onRangeSelect === 'function') ctx.onRangeSelect(msg);
                return;
            }
            if (!msg.media_type) return;
            const mime = String(msg.mime_type || '').toLowerCase();
            const isImageDoc = subtype === 'document' && mime.startsWith('image/');
            if ((subtype === 'photo' || isImageDoc) && typeof ctx.onOpenPhoto === 'function') {
                ctx.onOpenPhoto(msg);
            } else if (subtype === 'audio' || subtype === 'voice') {
                TelegramMediaViewer.toggleAudio(cardEl, msg);
            } else if ((subtype === 'video' || subtype === 'gif') && typeof ctx.onPlayVideo === 'function') {
                ctx.onPlayVideo(msg);
            }
        });
    },

    /** Build one Grid media card (newest-first iteration handled by renderGrid). */
    _buildGridCard(msg, ctx) {
        const subtype = String(msg.media_subtype || msg.media_type || '').toLowerCase();
        const key = `${msg.chat_id}:${msg.msg_id}`;
        const selected = Boolean(ctx.selectedMap && typeof ctx.selectedMap.has === 'function' && ctx.selectedMap.has(key));
        const card = this._el('div', 'tg-msg-card tg-grid-card');
        card.dataset.chatId = String(msg.chat_id ?? '');
        card.dataset.msgId = String(msg.msg_id ?? '');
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
        meta.appendChild(this._el('span', '', sizeText || dateText));
        body.appendChild(meta);
        card.appendChild(body);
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
        for (const msg of items) {
            listEl.appendChild(this._buildGridCard(msg, c));
        }
    },
};

window.TelegramMessageRenderer = TelegramMessageRenderer;
