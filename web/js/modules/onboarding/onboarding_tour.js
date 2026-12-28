/**
 * @fileoverview Interactive Spotlight Onboarding Tour (Stage 2) for TDrive's main workspace.
 */
const OnboardingTour = {
    _initialized: false,
    _active: false,
    _currentStep: 0,
    _autoStartTimer: null,
    _resizeRaf: null,
    _initialSidebarCollapsed: null,

    STEPS: [
        {
            id: 'welcome',
            target: null,
            placement: 'center',
            requiresSidebar: false,
            icon: 'fa-rocket',
            titleKey: 'onboarding.welcome_title',
            descKey: 'onboarding.welcome_desc',
            tipKey: 'onboarding.welcome_tip',
        },
        {
            id: 'upload',
            target: '#sidebar-new-btn',
            placement: 'right',
            requiresSidebar: true,
            icon: 'fa-cloud-upload-alt',
            titleKey: 'onboarding.step_1_title',
            descKey: 'onboarding.step_1_desc',
            tipKey: 'onboarding.step_1_tip',
        },
        {
            id: 'preview',
            target: '#file-list-container',
            placement: 'inset-bottom',
            requiresSidebar: false,
            icon: 'fa-bolt',
            titleKey: 'onboarding.step_2_title',
            descKey: 'onboarding.step_2_desc',
            tipKey: 'onboarding.step_2_tip',
        },
        {
            id: 'music',
            target: '#audio-mini-pill',
            placement: 'right',
            requiresSidebar: true,
            icon: 'fa-headphones-alt',
            titleKey: 'onboarding.step_3_title',
            descKey: 'onboarding.step_3_desc',
            tipKey: 'onboarding.step_3_tip',
        },
        {
            id: 'transfer',
            target: '.nav-item[data-page="transfer"]',
            placement: 'right',
            requiresSidebar: false,
            icon: 'fa-exchange-alt',
            titleKey: 'onboarding.step_4_title',
            descKey: 'onboarding.step_4_desc',
            tipKey: 'onboarding.step_4_tip',
        },
        {
            id: 'share_trash',
            target: '.nav-item[data-page="shared"]',
            placement: 'right',
            requiresSidebar: false,
            icon: 'fa-share-alt',
            titleKey: 'onboarding.step_5_title',
            descKey: 'onboarding.step_5_desc',
            tipKey: 'onboarding.step_5_tip',
        },
        {
            id: 'security_encryption',
            target: '#settings-btn',
            placement: 'right',
            requiresSidebar: false,
            icon: 'fa-shield-alt',
            titleKey: 'onboarding.step_security_title',
            descKey: 'onboarding.step_security_desc',
            tipKey: 'onboarding.step_security_tip',
        },
        {
            id: 'settings_help',
            target: '#settings-btn',
            placement: 'right',
            requiresSidebar: false,
            icon: 'fa-sliders-h',
            titleKey: 'onboarding.step_6_title',
            descKey: 'onboarding.step_6_desc',
            tipKey: 'onboarding.step_6_tip',
        },
    ],

    _t(key, fallback = '') {
        if (typeof window.t === 'function') {
            const val = window.t(key);
            if (val && val !== key) return val;
        }
        return fallback;
    },

    init() {
        if (OnboardingTour._initialized) return;
        OnboardingTour._initialized = true;

        document.getElementById('onboarding-start-btn')?.addEventListener('click', () => OnboardingTour.next());
        document.getElementById('onboarding-skip-btn')?.addEventListener('click', () => OnboardingTour.skip());
        document.getElementById('onboarding-close-btn')?.addEventListener('click', () => OnboardingTour.skip());
        document.getElementById('onboarding-prev-btn')?.addEventListener('click', () => OnboardingTour.prev());
        document.getElementById('onboarding-next-btn')?.addEventListener('click', () => OnboardingTour.next());
        document.getElementById('onboarding-finish-btn')?.addEventListener('click', () => OnboardingTour.finish());
        document.getElementById('onboarding-open-settings-btn')?.addEventListener('click', (e) => {
            // Prevent bubbling to UIManager.setupPopovers() document click handler, which closes popovers outside .popover
            e.stopPropagation();
            const step = OnboardingTour.STEPS[OnboardingTour._currentStep];
            const openSecuritySetting = Boolean(step && step.id === 'security_encryption');
            OnboardingTour._teardown({
                persist: true,
                showSkipToast: false,
                openSettings: true,
                openSecuritySetting,
            });
        });

        const langSwitcher = document.getElementById('onboarding-lang-switcher');
        const langTrigger = document.getElementById('onboarding-lang-trigger');
        if (langTrigger) {
            langTrigger.addEventListener('click', (e) => {
                e.stopPropagation();
                OnboardingTour._toggleLangMenu();
            });
        }

        document.querySelectorAll('#onboarding-lang-switcher [data-onboarding-lang]').forEach((btn) => {
            btn.addEventListener('click', async (e) => {
                e.stopPropagation();
                const locale = btn.dataset.onboardingLang;
                OnboardingTour._closeLangMenu();
                if (!locale || !window.i18n || typeof window.i18n.changeLanguage !== 'function') return;
                await window.i18n.changeLanguage(locale);
                OnboardingTour._syncLangButtons();
            });
        });

        document.addEventListener('click', (e) => {
            if (langSwitcher && langSwitcher.classList.contains('open') && !langSwitcher.contains(e.target)) {
                OnboardingTour._closeLangMenu();
            }
        });

        OnboardingTour._syncLangButtons();

        document.addEventListener('keydown', (e) => {
            if (!OnboardingTour._active) return;
            if (document.querySelector('.modal-overlay:not(.hidden), .gallery-overlay:not(.hidden), .popover:not(.hidden)')) {
                return;
            }
            if (e.key === 'Escape') {
                e.preventDefault();
                e.stopPropagation();
                if (langSwitcher && langSwitcher.classList.contains('open')) {
                    OnboardingTour._closeLangMenu();
                    return;
                }
                OnboardingTour.skip();
            } else if (e.key === 'ArrowRight' || e.key === 'Enter') {
                // Only advance via Enter if focus is not explicitly on Skip/Prev/Open Settings buttons
                const activeId = document.activeElement?.id || '';
                if (e.key === 'Enter' && (activeId === 'onboarding-skip-btn' || activeId === 'onboarding-prev-btn' || activeId === 'onboarding-open-settings-btn' || activeId === 'onboarding-close-btn' || activeId === 'onboarding-lang-trigger')) {
                    return;
                }
                e.preventDefault();
                if (OnboardingTour._currentStep >= OnboardingTour.STEPS.length - 1) {
                    OnboardingTour.finish();
                } else {
                    OnboardingTour.next();
                }
            } else if (e.key === 'ArrowLeft') {
                e.preventDefault();
                OnboardingTour.prev();
            }
        }, true);

        window.addEventListener('resize', () => {
            if (!OnboardingTour._active) return;
            if (OnboardingTour._resizeRaf) cancelAnimationFrame(OnboardingTour._resizeRaf);
            OnboardingTour._resizeRaf = requestAnimationFrame(() => {
                OnboardingTour._resizeRaf = null;
                OnboardingTour._positionElements();
            });
        });

        document.addEventListener('i18nInitialized', () => {
            OnboardingTour._syncLangButtons();
            if (OnboardingTour._active) {
                OnboardingTour._renderStep(OnboardingTour._currentStep);
            }
        });

        document.addEventListener('i18nChanged', () => {
            OnboardingTour._syncLangButtons();
            if (OnboardingTour._active) {
                OnboardingTour._renderStep(OnboardingTour._currentStep);
            }
        });
    },

    _toggleLangMenu() {
        const switcher = document.getElementById('onboarding-lang-switcher');
        const trigger = document.getElementById('onboarding-lang-trigger');
        if (!switcher) return;
        const isOpen = switcher.classList.toggle('open');
        if (trigger) trigger.setAttribute('aria-expanded', isOpen ? 'true' : 'false');
    },

    _closeLangMenu() {
        const switcher = document.getElementById('onboarding-lang-switcher');
        const trigger = document.getElementById('onboarding-lang-trigger');
        if (!switcher) return;
        switcher.classList.remove('open');
        if (trigger) trigger.setAttribute('aria-expanded', 'false');
    },

    _syncLangButtons() {
        const current = (window.i18n && window.i18n.locale) ? window.i18n.locale : 'en-US';
        let activeLabel = '';
        document.querySelectorAll('#onboarding-lang-switcher [data-onboarding-lang]').forEach((btn) => {
            const isMatch = btn.dataset.onboardingLang === current;
            btn.classList.toggle('active', isMatch);
            btn.setAttribute('aria-pressed', isMatch ? 'true' : 'false');
            if (isMatch) activeLabel = btn.textContent.trim();
        });
        const labelEl = document.getElementById('onboarding-lang-current');
        if (labelEl) {
            if (!activeLabel && window.i18n && typeof window.i18n.getLocaleMeta === 'function') {
                activeLabel = window.i18n.getLocaleMeta(current).label;
            }
            if (activeLabel) labelEl.textContent = activeLabel;
        }
    },

    isActive() {
        return OnboardingTour._active;
    },

    /** Schedule automatic launch for first-time users when no blocking dialog is open. */
    maybeAutoStart({ hasPendingShareLink = false, delayMs = 450 } = {}) {
        clearTimeout(OnboardingTour._autoStartTimer);
        OnboardingTour._autoStartTimer = null;

        if (typeof AppState !== 'undefined' && AppState.onboardingCompleted) return;
        if (hasPendingShareLink || OnboardingTour._active) return;

        OnboardingTour._autoStartTimer = setTimeout(() => {
            OnboardingTour._autoStartTimer = null;
            if (typeof AppState !== 'undefined' && AppState.onboardingCompleted) return;
            if (OnboardingTour._active) return;
            const hasBlockingOverlay = Boolean(
                document.querySelector('.modal-overlay:not(.hidden), .gallery-overlay:not(.hidden), .popover:not(.hidden), #audio-studio[data-mode="window"]')
            );
            if (hasBlockingOverlay) return;
            OnboardingTour.start({ skipWelcome: false });
        }, delayMs);
    },

    /** Launch the interactive tour on the Files workspace. */
    start({ skipWelcome = false } = {}) {
        OnboardingTour.init();
        clearTimeout(OnboardingTour._autoStartTimer);
        OnboardingTour._autoStartTimer = null;

        if (typeof window.switchPage === 'function' && typeof AppState !== 'undefined' && AppState.currentPage !== 'files') {
            window.switchPage('files');
        }

        document.querySelectorAll('.popover:not(.hidden)').forEach((p) => p.classList.add('hidden'));

        const sidebar = document.getElementById('context-sidebar');
        if (OnboardingTour._initialSidebarCollapsed === null) {
            OnboardingTour._initialSidebarCollapsed = sidebar ? sidebar.classList.contains('collapsed') : false;
        }

        const overlay = document.getElementById('onboarding-overlay');
        if (!overlay) return;

        OnboardingTour._active = true;
        overlay.classList.remove('hidden');

        const startIdx = skipWelcome ? 1 : 0;
        OnboardingTour.goToStep(startIdx);
    },

    goToStep(index) {
        const clamped = Math.max(0, Math.min(OnboardingTour.STEPS.length - 1, Number(index) || 0));
        OnboardingTour._currentStep = clamped;
        const step = OnboardingTour.STEPS[clamped];

        if (step.requiresSidebar) {
            OnboardingTour._setSidebarExpanded(true);
        }

        OnboardingTour._renderStep(clamped);
    },

    next() {
        if (!OnboardingTour._active) return;
        if (OnboardingTour._currentStep < OnboardingTour.STEPS.length - 1) {
            OnboardingTour.goToStep(OnboardingTour._currentStep + 1);
        } else {
            OnboardingTour.finish();
        }
    },

    prev() {
        if (!OnboardingTour._active) return;
        if (OnboardingTour._currentStep > 0) {
            OnboardingTour.goToStep(OnboardingTour._currentStep - 1);
        }
    },

    finish() {
        OnboardingTour._teardown({ persist: true, showSkipToast: false, openSettings: false });
    },

    skip() {
        OnboardingTour._teardown({ persist: true, showSkipToast: true, openSettings: false });
    },

    /** Clear pending timers and hide overlay cleanly on logout without changing persisted settings. */
    reset() {
        clearTimeout(OnboardingTour._autoStartTimer);
        OnboardingTour._autoStartTimer = null;
        if (OnboardingTour._resizeRaf) {
            cancelAnimationFrame(OnboardingTour._resizeRaf);
            OnboardingTour._resizeRaf = null;
        }
        OnboardingTour._teardown({ persist: false, showSkipToast: false, openSettings: false });
    },

    _setSidebarExpanded(expanded) {
        const sidebar = document.getElementById('context-sidebar');
        const expandBtn = document.getElementById('sidebar-expand-btn');
        if (!sidebar) return;
        sidebar.classList.toggle('collapsed', !expanded);
        expandBtn?.classList.toggle('hidden', expanded);
    },

    _teardown({ persist = true, showSkipToast = false, openSettings = false, openSecuritySetting = false } = {}) {
        OnboardingTour._active = false;
        const overlay = document.getElementById('onboarding-overlay');
        overlay?.classList.add('hidden');

        if (OnboardingTour._initialSidebarCollapsed !== null) {
            OnboardingTour._setSidebarExpanded(!OnboardingTour._initialSidebarCollapsed);
            OnboardingTour._initialSidebarCollapsed = null;
        }

        if (persist) {
            if (typeof AppState !== 'undefined') {
                AppState.onboardingCompleted = true;
            }
            if (typeof SettingsHandler !== 'undefined' && typeof SettingsHandler.savePreference === 'function') {
                SettingsHandler.savePreference('onboardingCompleted', true);
            }
        }

        if (showSkipToast && typeof ToastManager !== 'undefined' && typeof ToastManager.info === 'function') {
            ToastManager.info(OnboardingTour._t('onboarding.toast_skipped', 'Press F1 anytime to replay the tour'), { duration: 3500 });
        }

        if (openSettings) {
            document.querySelectorAll('.popover:not(.hidden)').forEach((p) => p.classList.add('hidden'));
            const settingsPopover = document.getElementById('settings-popover');
            settingsPopover?.classList.remove('hidden');
            if (
                openSecuritySetting
                && typeof SettingsHandler !== 'undefined'
                && typeof SettingsHandler.openToSecuritySetting === 'function'
            ) {
                SettingsHandler.openToSecuritySetting();
            } else if (typeof SettingsHandler !== 'undefined' && typeof SettingsHandler.switchTab === 'function') {
                SettingsHandler.switchTab('general');
            }
        }
    },

    _renderStep(index) {
        const step = OnboardingTour.STEPS[index];
        if (!step) return;

        const isWelcome = index === 0;
        const isLast = index === OnboardingTour.STEPS.length - 1;
        const spotlightTotal = OnboardingTour.STEPS.length - 1;

        const card = document.getElementById('onboarding-card');
        const badgeEl = document.getElementById('onboarding-step-badge');
        const iconEl = document.getElementById('onboarding-step-icon');
        const titleEl = document.getElementById('onboarding-title');
        const descEl = document.getElementById('onboarding-desc');
        const tipBox = document.getElementById('onboarding-tip-box');
        const tipText = document.getElementById('onboarding-tip-text');
        const dotsWrap = document.getElementById('onboarding-progress-dots');

        if (card) {
            card.classList.toggle('is-welcome', isWelcome);
        }

        if (badgeEl) {
            if (isWelcome) {
                badgeEl.textContent = OnboardingTour._t('onboarding.welcome_badge', 'Welcome');
            } else {
                const tpl = OnboardingTour._t('onboarding.step_counter', '{current} / {total}');
                badgeEl.textContent = tpl
                    .replace('{current}', String(index))
                    .replace('{total}', String(spotlightTotal));
            }
        }

        if (iconEl) {
            iconEl.className = `fas ${step.icon}`;
        }
        if (titleEl) {
            titleEl.textContent = OnboardingTour._t(step.titleKey, step.id);
        }
        if (descEl) {
            descEl.textContent = OnboardingTour._t(step.descKey, '');
        }
        if (tipBox && tipText) {
            const tipContent = step.tipKey ? OnboardingTour._t(step.tipKey, '') : '';
            tipText.textContent = tipContent;
            tipBox.classList.toggle('hidden', !tipContent);
        }

        if (dotsWrap) {
            dotsWrap.classList.toggle('hidden', isWelcome);
            dotsWrap.innerHTML = '';
            for (let i = 1; i <= spotlightTotal; i += 1) {
                const dot = document.createElement('span');
                dot.className = `onboarding-dot${i === index ? ' active' : ''}`;
                dotsWrap.appendChild(dot);
            }
        }

        const startBtn = document.getElementById('onboarding-start-btn');
        const skipBtn = document.getElementById('onboarding-skip-btn');
        const prevBtn = document.getElementById('onboarding-prev-btn');
        const nextBtn = document.getElementById('onboarding-next-btn');
        const openSettingsBtn = document.getElementById('onboarding-open-settings-btn');
        const finishBtn = document.getElementById('onboarding-finish-btn');
        const langRow = document.getElementById('onboarding-lang-row');

        langRow?.classList.toggle('hidden', !isWelcome);
        OnboardingTour._syncLangButtons();

        startBtn?.classList.toggle('hidden', !isWelcome);
        skipBtn?.classList.toggle('hidden', isLast);
        prevBtn?.classList.toggle('hidden', isWelcome);
        nextBtn?.classList.toggle('hidden', isWelcome || isLast);
        openSettingsBtn?.classList.toggle('hidden', !(isLast || step.id === 'security_encryption'));
        finishBtn?.classList.toggle('hidden', !isLast);

        OnboardingTour._positionElements();
    },

    _positionElements() {
        if (!OnboardingTour._active) return;
        const step = OnboardingTour.STEPS[OnboardingTour._currentStep];
        const cutout = document.getElementById('onboarding-cutout');
        const ring = document.getElementById('onboarding-highlight-ring');
        const card = document.getElementById('onboarding-card');
        if (!step || !card) return;

        const vw = window.innerWidth || document.documentElement.clientWidth || 1024;
        const vh = window.innerHeight || document.documentElement.clientHeight || 720;
        const cardRect = card.getBoundingClientRect();
        const cardW = cardRect.width || 360;
        const cardH = cardRect.height || 240;

        const targetEl = step.target ? document.querySelector(step.target) : null;
        const rect = targetEl ? targetEl.getBoundingClientRect() : null;
        const hasVisibleTarget = Boolean(rect && rect.width > 0 && rect.height > 0);

        if (!hasVisibleTarget) {
            if (cutout) {
                cutout.setAttribute('x', '0');
                cutout.setAttribute('y', '0');
                cutout.setAttribute('width', '0');
                cutout.setAttribute('height', '0');
            }
            if (ring) {
                ring.classList.add('hidden');
            }
            const left = Math.max(16, Math.round((vw - cardW) / 2));
            const top = Math.max(16, Math.round((vh - cardH) / 2));
            card.style.left = `${left}px`;
            card.style.top = `${top}px`;
            return;
        }

        const pad = 6;
        const cutX = Math.max(0, Math.round(rect.left - pad));
        const cutY = Math.max(0, Math.round(rect.top - pad));
        const cutW = Math.min(vw - cutX, Math.round(rect.width + pad * 2));
        const cutH = Math.min(vh - cutY, Math.round(rect.height + pad * 2));

        if (cutout) {
            cutout.setAttribute('x', String(cutX));
            cutout.setAttribute('y', String(cutY));
            cutout.setAttribute('width', String(cutW));
            cutout.setAttribute('height', String(cutH));
        }

        if (ring) {
            ring.classList.remove('hidden');
            ring.style.left = `${cutX}px`;
            ring.style.top = `${cutY}px`;
            ring.style.width = `${cutW}px`;
            ring.style.height = `${cutH}px`;
        }

        const gap = 16;
        const margin = 16;
        let left;
        let top;

        if (step.placement === 'inset-bottom') {
            left = cutX + Math.round((cutW - cardW) / 2);
            top = cutY + Math.min(cutH - cardH - 24, Math.max(48, Math.round(cutH * 0.45)));
        } else if (step.placement === 'right' && (cutX + cutW + gap + cardW + margin <= vw)) {
            left = cutX + cutW + gap;
            top = cutY + Math.round((cutH - cardH) / 2);
        } else if (cutX - gap - cardW >= margin) {
            left = cutX - gap - cardW;
            top = cutY + Math.round((cutH - cardH) / 2);
        } else if (cutY + cutH + gap + cardH + margin <= vh) {
            left = cutX + Math.round((cutW - cardW) / 2);
            top = cutY + cutH + gap;
        } else {
            left = Math.round((vw - cardW) / 2);
            top = Math.max(margin, cutY - gap - cardH);
        }

        const clampedLeft = Math.max(margin, Math.min(vw - cardW - margin, Math.round(left)));
        const clampedTop = Math.max(margin, Math.min(vh - cardH - margin, Math.round(top)));
        card.style.left = `${clampedLeft}px`;
        card.style.top = `${clampedTop}px`;
    },
};
window.OnboardingTour = OnboardingTour;
