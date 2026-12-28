/**
 * @fileoverview Provides a simple, Promise-based API for showing standard modal dialogs.
 */
const UIModals = {
    /**
     * Shows a confirmation dialog with OK and Cancel buttons.
     * @param {string} title - The title of the modal.
     * @param {string} message - The message content (plain text by default; pass { allowHtml: true } for trusted HTML).
     * @param {string} [okClass='btn-danger'] - The CSS class for the OK button.
     * @param {Object|null} [options=null] - Optional display options ({ allowHtml?: boolean }).
     * @returns {Promise<boolean>} A promise that resolves to true if OK is clicked, false otherwise.
     */
    showConfirm(title, message, okClass = 'btn-danger', options = null) {
        return new Promise(resolve => {
            const modalId = 'confirm-modal';
            const modal = document.getElementById(modalId);
            modal.querySelector('#confirm-title').textContent = title;
            const msgEl = modal.querySelector('#confirm-message');
            if (options && options.allowHtml === true) {
                msgEl.innerHTML = message;
            } else {
                msgEl.textContent = message;
            }
            const okBtn = modal.querySelector('#confirm-ok-btn');
            const cancelBtn = modal.querySelector('#confirm-cancel-btn');
            const closeBtn = modal.querySelector('#confirm-close-btn');
            okBtn.className = `btn ${okClass}`;

            const onOk = () => { cleanup(); resolve(true); };
            const onClose = () => { cleanup(); resolve(false); };
            const onKeyDown = (e) => {
                if (e.repeat) return;
                if (modal.classList.contains('hidden')) {
                    cleanup();
                    return;
                }
                if (e.key === 'Escape') {
                    e.preventDefault();
                    e.stopPropagation();
                    onClose();
                } else if (e.key === 'Enter' && document.activeElement !== cancelBtn && document.activeElement !== closeBtn) {
                    e.preventDefault();
                    e.stopPropagation();
                    onOk();
                }
            };

            const unbindBackdrop = (typeof UIManager !== 'undefined' && typeof UIManager.bindBackdropClose === 'function')
                ? UIManager.bindBackdropClose(modal, onClose, { stopPropagation: true })
                : () => {};

            // Removes event listeners to prevent memory leaks.
            const cleanup = () => {
                UIManager.toggleModal(modalId, false);
                okBtn?.removeEventListener('click', onOk);
                cancelBtn?.removeEventListener('click', onClose);
                closeBtn?.removeEventListener('click', onClose);
                unbindBackdrop();
                document.removeEventListener('keydown', onKeyDown, true);
            };

            okBtn?.addEventListener('click', onOk);
            cancelBtn?.addEventListener('click', onClose);
            closeBtn?.addEventListener('click', onClose);
            document.addEventListener('keydown', onKeyDown, true);
            
            UIManager.toggleModal(modalId, true);
        });
    },
    
    /**
     * Shows an alert dialog with a single OK button and optional extra action button.
     * @param {string} title - The title of the modal.
     * @param {string} message - The message content (plain text by default; pass { allowHtml: true } for trusted HTML).
     * @param {string} [okClass='btn-primary'] - The CSS class for the OK button.
     * @param {Object|null} [extraAction=null] - Optional extra footer button ({ label, icon, className, onClick }).
     * @param {Object|null} [options=null] - Optional display options ({ allowHtml?: boolean }).
     * @returns {Promise<boolean>} A promise that resolves to true when the dialog is closed.
     */
    showAlert(title, message, okClass = 'btn-primary', extraAction = null, options = null) {
        return new Promise(resolve => {
            const modalId = 'alert-modal';
            const modal = document.getElementById(modalId);
            const titleEl = modal.querySelector('#alert-title');
            titleEl.removeAttribute('data-i18n');
            titleEl.textContent = title;
            const msgEl = modal.querySelector('#alert-message');
            if (options && options.allowHtml === true) {
                msgEl.innerHTML = message;
            } else {
                msgEl.textContent = message;
            }
            const okBtn = modal.querySelector('#alert-ok-btn');
            const closeBtn = modal.querySelector('#alert-close-btn');
            const footerEl = modal.querySelector('.modal-footer');
            okBtn.className = `btn ${okClass}`;

            const oldExtraBtn = footerEl?.querySelector('#alert-extra-btn');
            if (oldExtraBtn) oldExtraBtn.remove();

            let extraBtn = null;
            if (extraAction && typeof extraAction.onClick === 'function' && footerEl) {
                extraBtn = document.createElement('button');
                extraBtn.id = 'alert-extra-btn';
                extraBtn.type = 'button';
                extraBtn.className = `btn ${extraAction.className || 'btn-secondary'}`;
                const iconHtml = extraAction.icon ? `<i class="fas ${extraAction.icon}"></i> ` : '';
                extraBtn.innerHTML = `${iconHtml}<span>${UIManager.escapeHtml(extraAction.label || '')}</span>`;
                footerEl.insertBefore(extraBtn, okBtn);
            }

            const onOk = () => { cleanup(); resolve(true); };
            const onExtra = () => {
                cleanup();
                try {
                    extraAction.onClick();
                } catch (err) {
                    console.error('Alert extra action failed:', err);
                }
                resolve(true);
            };
            const onKeyDown = (e) => {
                if (e.repeat) return;
                if (modal.classList.contains('hidden')) {
                    cleanup();
                    return;
                }
                if (e.key === 'Escape' || e.key === 'Enter') {
                    e.preventDefault();
                    e.stopPropagation();
                    onOk();
                }
            };
            
            const unbindBackdrop = (typeof UIManager !== 'undefined' && typeof UIManager.bindBackdropClose === 'function')
                ? UIManager.bindBackdropClose(modal, onOk, { stopPropagation: true })
                : () => {};

            const cleanup = () => {
                UIManager.toggleModal(modalId, false);
                okBtn?.removeEventListener('click', onOk);
                closeBtn?.removeEventListener('click', onOk);
                unbindBackdrop();
                if (extraBtn) extraBtn.remove();
                document.removeEventListener('keydown', onKeyDown, true);
            };

            okBtn?.addEventListener('click', onOk);
            closeBtn?.addEventListener('click', onOk);
            if (extraBtn) extraBtn.addEventListener('click', onExtra);
            document.addEventListener('keydown', onKeyDown, true);
            
            UIManager.toggleModal(modalId, true);
        });
    },
    
    /**
     * Shows a prompt dialog with a text input field.
     * @param {string} title - The title of the modal.
     * @param {string} message - The message displayed above the input.
     * @param {string} [defaultValue=''] - The default value for the input field.
     * @param {Function|null} [asyncValidator=null] - An optional async function that returns {success: boolean, message: string}
     *                                                If success is true, the modal closes and resolves with the value.
     *                                                If success is false, the modal stays open and shows the error message.
     * @returns {Promise<string|null>} A promise that resolves with the input value, or null if cancelled.
     */
    async showPrompt(title, message, defaultValue = '', asyncValidator = null, selectionStrategy = null) {
        return new Promise(resolve => {
            const modalId = 'prompt-modal';
            const modal = document.getElementById(modalId);
            const input = modal.querySelector('#prompt-input');
            const errorEl = modal.querySelector('#prompt-error');
            const okBtn = modal.querySelector('#prompt-ok-btn');
            
            modal.querySelector('#prompt-title').textContent = title;
            modal.querySelector('#prompt-message').textContent = message;
            input.value = defaultValue;
            
            // Reset state
            errorEl.classList.add('hidden');
            errorEl.textContent = '';
            input.classList.remove('input-error', 'shake');
            okBtn.disabled = false;
            okBtn.classList.remove('loading');

            let isSubmitting = false;
            let settled = false;

            const showError = (msg) => {
                errorEl.textContent = msg;
                errorEl.classList.remove('hidden');
                input.classList.add('input-error', 'shake');
                
                // Remove shake class after animation completes so it can be re-triggered
                setTimeout(() => {
                    input.classList.remove('shake');
                }, 300);
            };

            const onOk = async () => {
                if (isSubmitting || settled) return;
                const value = input.value.trim();
                
                // Clear previous errors
                errorEl.classList.add('hidden');
                input.classList.remove('input-error');

                if (!value) {
                    showError(window.t('dialog.name_empty'));
                    return;
                }

                if (asyncValidator) {
                    isSubmitting = true;
                    okBtn.classList.add('loading');
                    okBtn.disabled = true;
                    try {
                        const result = await asyncValidator(value);
                        if (settled) return;
                        okBtn.classList.remove('loading');
                        okBtn.disabled = false;
                        isSubmitting = false;

                        if (result && !result.success) {
                            showError(result.error_code ? window.t('errors.' + result.error_code) : window.t('dialog.val_err_unknown'));
                            input.focus();
                            return; // Keep the prompt open
                        }
                    } catch (e) {
                        if (settled) return;
                        okBtn.classList.remove('loading');
                        okBtn.disabled = false;
                        isSubmitting = false;
                        showError(window.t('dialog.sys_err_retry'));
                        console.error(e);
                        return;
                    }
                }
                
                settled = true;
                cleanup();
                resolve(value);
            };

            const onClose = () => {
                if (settled) return;
                settled = true;
                cleanup();
                resolve(null);
            };
            const onKeyPress = (e) => { 
                if (e.key === 'Enter') onOk(); 
                else if (e.key === 'Escape') { e.preventDefault(); onClose(); }
                // Clear error on any typing
                errorEl.classList.add('hidden');
                input.classList.remove('input-error');
            };
            const onDocKeyDown = (e) => {
                if (modal.classList.contains('hidden')) {
                    cleanup();
                    return;
                }
                if (e.key === 'Escape') {
                    e.preventDefault();
                    e.stopPropagation();
                    onClose();
                }
            };

            const cancelBtn = modal.querySelector('#prompt-cancel-btn');
            const closeBtn = modal.querySelector('#prompt-close-btn');
            const unbindBackdrop = (typeof UIManager !== 'undefined' && typeof UIManager.bindBackdropClose === 'function')
                ? UIManager.bindBackdropClose(modal, onClose, { stopPropagation: true })
                : () => {};

            const cleanup = () => {
                UIManager.toggleModal(modalId, false);
                input.removeEventListener('keydown', onKeyPress);
                okBtn?.removeEventListener('click', onOk);
                cancelBtn?.removeEventListener('click', onClose);
                closeBtn?.removeEventListener('click', onClose);
                unbindBackdrop();
                document.removeEventListener('keydown', onDocKeyDown, true);
            };

            input.addEventListener('keydown', onKeyPress);
            okBtn?.addEventListener('click', onOk);
            cancelBtn?.addEventListener('click', onClose);
            closeBtn?.addEventListener('click', onClose);
            document.addEventListener('keydown', onDocKeyDown, true);

            UIManager.toggleModal(modalId, true);
            input.focus();
            
            if (selectionStrategy === 'filename' && defaultValue.lastIndexOf('.') > 0) {
                input.setSelectionRange(0, defaultValue.lastIndexOf('.'));
            } else {
                input.select();
            }
        });
    },

    /**
     * Shows a same-name conflict dialog allowing overwrite, rename, skip, or cancel.
     * @param {Object} options
     * @param {string} options.title - Modal title.
     * @param {string} options.message - Description text.
     * @param {string} options.itemName - Conflicting file or folder name.
     * @param {'file'|'folder'} [options.itemType='file'] - Conflicting item type.
     * @param {number} [options.remainingCount=1] - Remaining conflicts including current item.
     * @returns {Promise<{action: 'overwrite'|'rename'|'skip'|'cancel', applyToAll: boolean}>}
     */
    async showConflictDialog({ title, message, itemName, itemType = 'file', remainingCount = 1 } = {}) {
        return new Promise(resolve => {
            const modalId = 'conflict-modal';
            const modal = document.getElementById(modalId);
            if (!modal) {
                resolve({ action: 'cancel', applyToAll: false });
                return;
            }

            const titleEl = modal.querySelector('#conflict-title');
            const messageEl = modal.querySelector('#conflict-message');
            const itemNameEl = modal.querySelector('#conflict-item-name');
            const applyAllWrap = modal.querySelector('#conflict-apply-all-wrap');
            const applyAllCheckbox = modal.querySelector('#conflict-apply-all-checkbox');
            const overwriteBtn = modal.querySelector('#conflict-overwrite-btn');
            const renameBtn = modal.querySelector('#conflict-rename-btn');
            const skipBtn = modal.querySelector('#conflict-skip-btn');
            const cancelBtn = modal.querySelector('#conflict-cancel-btn');
            const closeBtn = modal.querySelector('#conflict-close-btn');

            if (titleEl) titleEl.textContent = title || window.t('dialog.conflict_title');
            if (messageEl) messageEl.textContent = message || '';
            if (itemNameEl) {
                itemNameEl.textContent = itemType === 'folder' ? `${itemName}/` : String(itemName || '');
            }
            if (applyAllCheckbox) applyAllCheckbox.checked = false;
            if (applyAllWrap) applyAllWrap.classList.toggle('hidden', !(remainingCount > 1));

            let settled = false;
            const finish = (action) => {
                if (settled) return;
                settled = true;
                const applyToAll = action !== 'cancel' && Boolean(applyAllCheckbox?.checked && remainingCount > 1);
                cleanup();
                resolve({ action, applyToAll });
            };

            const onOverwrite = () => finish('overwrite');
            const onRename = () => finish('rename');
            const onSkip = () => finish('skip');
            const onCancel = () => finish('cancel');
            const onDocKeyDown = (e) => {
                if (modal.classList.contains('hidden')) {
                    cleanup();
                    return;
                }
                if (e.key === 'Escape') {
                    e.preventDefault();
                    e.stopPropagation();
                    finish('cancel');
                }
            };

            const unbindBackdrop = (typeof UIManager !== 'undefined' && typeof UIManager.bindBackdropClose === 'function')
                ? UIManager.bindBackdropClose(modal, onCancel, { stopPropagation: true })
                : () => {};

            const cleanup = () => {
                UIManager.toggleModal(modalId, false);
                overwriteBtn?.removeEventListener('click', onOverwrite);
                renameBtn?.removeEventListener('click', onRename);
                skipBtn?.removeEventListener('click', onSkip);
                cancelBtn?.removeEventListener('click', onCancel);
                closeBtn?.removeEventListener('click', onCancel);
                unbindBackdrop();
                document.removeEventListener('keydown', onDocKeyDown, true);
            };

            overwriteBtn?.addEventListener('click', onOverwrite);
            renameBtn?.addEventListener('click', onRename);
            skipBtn?.addEventListener('click', onSkip);
            cancelBtn?.addEventListener('click', onCancel);
            closeBtn?.addEventListener('click', onCancel);
            document.addEventListener('keydown', onDocKeyDown, true);

            UIManager.toggleModal(modalId, true);
        });
    }
};