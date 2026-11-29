/**
 * @fileoverview Non-blocking stacked toast notifications with optional undo/action button.
 */
const ToastManager = {
    MAX_VISIBLE: 4,
    _activeToasts: [],

    _ensureContainer() {
        let container = document.getElementById('toast-container');
        if (!container) {
            container = document.createElement('div');
            container.id = 'toast-container';
            container.className = 'toast-container';
            container.setAttribute('aria-live', 'polite');
            document.body.appendChild(container);
        }
        return container;
    },

    _getIconClass(type) {
        switch (type) {
            case 'success': return 'fas fa-check-circle';
            case 'warning': return 'fas fa-exclamation-triangle';
            case 'error': return 'fas fa-circle-xmark';
            default: return 'fas fa-info-circle';
        }
    },

    /**
     * Display a non-blocking toast notification.
     * @param {string} message - Plain text notification message.
     * @param {Object} [options]
     * @param {'info'|'success'|'warning'|'error'} [options.type='info']
     * @param {number} [options.duration=3500]
     * @param {string|null} [options.actionLabel=null]
     * @param {Function|null} [options.onAction=null]
     * @returns {HTMLElement} Created toast element.
     */
    show(message, options = {}) {
        const type = ['info', 'success', 'warning', 'error'].includes(options.type) ? options.type : 'info';
        const duration = typeof options.duration === 'number' ? options.duration : 2000;
        const actionLabel = options.actionLabel || null;
        const onAction = typeof options.onAction === 'function' ? options.onAction : null;

        const container = ToastManager._ensureContainer();

        while (ToastManager._activeToasts.length >= ToastManager.MAX_VISIBLE) {
            const oldest = ToastManager._activeToasts[0];
            ToastManager.dismiss(oldest?.el);
        }

        const toastEl = document.createElement('div');
        toastEl.className = `toast-item toast-${type}`;
        toastEl.setAttribute('role', 'status');

        const iconEl = document.createElement('i');
        iconEl.className = `toast-icon ${ToastManager._getIconClass(type)}`;

        const msgEl = document.createElement('span');
        msgEl.className = 'toast-message';
        msgEl.textContent = String(message || '');

        toastEl.appendChild(iconEl);
        toastEl.appendChild(msgEl);

        const entry = {
            el: toastEl,
            timerId: null,
            remainingMs: duration,
            startedAt: Date.now(),
        };

        if (actionLabel && onAction) {
            const actionBtn = document.createElement('button');
            actionBtn.type = 'button';
            actionBtn.className = 'toast-action-btn';
            actionBtn.textContent = actionLabel;
            actionBtn.addEventListener('click', (e) => {
                e.stopPropagation();
                ToastManager.dismiss(toastEl);
                try {
                    onAction();
                } catch (err) {
                    console.error('Toast action callback failed:', err);
                }
            });
            toastEl.appendChild(actionBtn);
        }

        const closeBtn = document.createElement('button');
        closeBtn.type = 'button';
        closeBtn.className = 'toast-close-btn';
        closeBtn.innerHTML = '<i class="fas fa-times"></i>';
        closeBtn.addEventListener('click', (e) => {
            e.stopPropagation();
            ToastManager.dismiss(toastEl);
        });
        toastEl.appendChild(closeBtn);

        const startTimer = (ms) => {
            if (ms <= 0) return;
            entry.startedAt = Date.now();
            entry.timerId = setTimeout(() => ToastManager.dismiss(toastEl), ms);
        };

        toastEl.addEventListener('mouseenter', () => {
            if (entry.timerId) {
                clearTimeout(entry.timerId);
                entry.timerId = null;
                entry.remainingMs = Math.max(400, entry.remainingMs - (Date.now() - entry.startedAt));
            }
        });

        toastEl.addEventListener('mouseleave', () => {
            if (!entry.timerId && duration > 0 && toastEl.isConnected) {
                startTimer(entry.remainingMs);
            }
        });

        container.appendChild(toastEl);
        ToastManager._activeToasts.push(entry);
        // Commit initial opacity:0 style before applying .toast-visible so CSS transition plays cleanly
        void toastEl.offsetHeight;
        toastEl.classList.add('toast-visible');
        startTimer(duration);
        return toastEl;
    },

    dismiss(toastEl) {
        if (!toastEl || toastEl.dataset.dismissing === '1') return;
        toastEl.dataset.dismissing = '1';
        const idx = ToastManager._activeToasts.findIndex(item => item.el === toastEl);
        if (idx !== -1) {
            const [entry] = ToastManager._activeToasts.splice(idx, 1);
            if (entry.timerId) clearTimeout(entry.timerId);
        }
        toastEl.classList.remove('toast-visible');
        toastEl.classList.add('toast-leaving');
        setTimeout(() => {
            if (toastEl.parentNode) toastEl.parentNode.removeChild(toastEl);
        }, 280);
    },

    dismissAll() {
        const snapshot = ToastManager._activeToasts.map(item => item.el);
        snapshot.forEach(el => ToastManager.dismiss(el));
    },

    success(message, options = {}) {
        return ToastManager.show(message, { ...options, type: 'success' });
    },

    info(message, options = {}) {
        return ToastManager.show(message, { ...options, type: 'info' });
    },

    warning(message, options = {}) {
        return ToastManager.show(message, { ...options, type: 'warning' });
    },

    error(message, options = {}) {
        return ToastManager.show(message, { ...options, type: 'error' });
    },
};
