/**
 * @fileoverview Custom desktop right-click context menu with viewport clamping and keyboard support.
 */
const ContextMenuManager = {
    _menuEl: null,
    _boundOutsideHandlers: false,
    _focusedIndex: -1,
    _enabledButtons: [],

    _ensureMenuElement() {
        if (!ContextMenuManager._menuEl || !ContextMenuManager._menuEl.isConnected) {
            let el = document.getElementById('tdrive-context-menu');
            if (!el) {
                el = document.createElement('div');
                el.id = 'tdrive-context-menu';
                el.className = 'tdrive-context-menu hidden unselectable';
                el.setAttribute('role', 'menu');
                document.body.appendChild(el);
            }
            ContextMenuManager._menuEl = el;
        }
        ContextMenuManager._bindGlobalDismiss();
        return ContextMenuManager._menuEl;
    },

    _bindGlobalDismiss() {
        if (ContextMenuManager._boundOutsideHandlers) return;
        ContextMenuManager._boundOutsideHandlers = true;

        document.addEventListener('mousedown', (e) => {
            if (!ContextMenuManager.isOpen()) return;
            if (!e.target.closest('#tdrive-context-menu')) {
                ContextMenuManager.hide();
            }
        });

        document.addEventListener('keydown', (e) => {
            if (!ContextMenuManager.isOpen()) return;
            if (e.key === 'Escape') {
                e.preventDefault();
                e.stopPropagation();
                ContextMenuManager.hide();
                return;
            }
            if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
                e.preventDefault();
                ContextMenuManager._moveFocus(e.key === 'ArrowDown' ? 1 : -1);
                return;
            }
            if (e.key === 'Enter' && ContextMenuManager._focusedIndex >= 0) {
                const btn = ContextMenuManager._enabledButtons[ContextMenuManager._focusedIndex];
                if (btn) {
                    e.preventDefault();
                    btn.click();
                }
            }
        }, true);

        window.addEventListener('blur', () => ContextMenuManager.hide());
        window.addEventListener('resize', () => ContextMenuManager.hide());
        document.getElementById('file-list-container')?.addEventListener('scroll', () => ContextMenuManager.hide(), { passive: true });
    },

    _moveFocus(delta) {
        const buttons = ContextMenuManager._enabledButtons;
        if (!buttons.length) return;
        if (ContextMenuManager._focusedIndex >= 0 && buttons[ContextMenuManager._focusedIndex]) {
            buttons[ContextMenuManager._focusedIndex].classList.remove('is-focused');
        }
        ContextMenuManager._focusedIndex = (ContextMenuManager._focusedIndex + delta + buttons.length) % buttons.length;
        buttons[ContextMenuManager._focusedIndex].classList.add('is-focused');
    },

    isOpen() {
        const el = ContextMenuManager._menuEl || document.getElementById('tdrive-context-menu');
        return Boolean(el && !el.classList.contains('hidden'));
    },

    hide() {
        const el = ContextMenuManager._menuEl || document.getElementById('tdrive-context-menu');
        if (el) {
            el.classList.add('hidden');
            el.innerHTML = '';
        }
        ContextMenuManager._focusedIndex = -1;
        ContextMenuManager._enabledButtons = [];
    },

    /**
     * Render and display the context menu clamped inside the viewport.
     * @param {number} clientX
     * @param {number} clientY
     * @param {Array<Object>} items
     */
    show(clientX, clientY, items = []) {
        const menuEl = ContextMenuManager._ensureMenuElement();
        menuEl.innerHTML = '';
        ContextMenuManager._focusedIndex = -1;
        ContextMenuManager._enabledButtons = [];

        const validItems = [];
        for (const item of items) {
            if (!item) continue;
            if (item.type === 'divider') {
                if (validItems.length === 0 || validItems[validItems.length - 1].type === 'divider') continue;
            }
            validItems.push(item);
        }
        while (validItems.length > 0 && validItems[validItems.length - 1].type === 'divider') {
            validItems.pop();
        }
        if (validItems.length === 0) {
            ContextMenuManager.hide();
            return;
        }

        validItems.forEach((item) => {
            if (item.type === 'divider') {
                const div = document.createElement('div');
                div.className = 'context-menu-divider';
                div.setAttribute('role', 'separator');
                menuEl.appendChild(div);
                return;
            }

            const btn = document.createElement('button');
            btn.type = 'button';
            btn.className = 'context-menu-item';
            btn.setAttribute('role', 'menuitem');
            if (item.id) btn.dataset.menuId = item.id;
            if (item.danger) btn.classList.add('is-danger');
            if (item.disabled) {
                btn.classList.add('is-disabled');
                btn.disabled = true;
            }

            const leftSpan = document.createElement('span');
            leftSpan.className = 'context-menu-left';
            const icon = document.createElement('i');
            icon.className = item.icon || 'fas fa-circle';
            const label = document.createElement('span');
            label.textContent = item.label || '';
            leftSpan.appendChild(icon);
            leftSpan.appendChild(label);
            btn.appendChild(leftSpan);

            if (item.shortcut) {
                const shortcut = document.createElement('span');
                shortcut.className = 'context-menu-shortcut';
                shortcut.textContent = item.shortcut;
                btn.appendChild(shortcut);
            }

            btn.addEventListener('click', (e) => {
                e.stopPropagation();
                if (item.disabled) return;
                ContextMenuManager.hide();
                if (typeof item.onClick === 'function') {
                    item.onClick();
                }
            });

            if (!item.disabled) {
                ContextMenuManager._enabledButtons.push(btn);
            }
            menuEl.appendChild(btn);
        });

        menuEl.classList.remove('hidden');
        menuEl.style.left = '0px';
        menuEl.style.top = '0px';

        const padding = 8;
        const rect = menuEl.getBoundingClientRect();
        const maxLeft = Math.max(padding, window.innerWidth - rect.width - padding);
        const maxTop = Math.max(padding, window.innerHeight - rect.height - padding);
        const finalX = Math.max(padding, Math.min(clientX, maxLeft));
        const finalY = Math.max(padding, Math.min(clientY, maxTop));
        menuEl.style.left = `${finalX}px`;
        menuEl.style.top = `${finalY}px`;
    },
};
