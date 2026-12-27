let tdrive_bridge;
document.addEventListener('contextmenu', function(e) {
    e.preventDefault();
});
let selectedMethod = 'qr';
let hasQrBeenGeneratedSuccessfullyOnce = false;
let activeQrRequestSeq = 0;
let pendingClientResetPromise = null;

function triggerClientResetForMethodScreen() {
    if (!window.tdrive_bridge) return;
    if (typeof window.tdrive_bridge.reset_client_for_new_login_method_async !== 'function') return;

    let isResetSettled = false;
    const resetPromise = new Promise(resolve => {
        callLoginBridge('reset_client_for_new_login_method_async', [], result => {
            if (!result || !result.success) console.error("Failed to reset client on backend.");
            isResetSettled = true;
            resolve(result);
        });
    });
    if (!isResetSettled) {
        pendingClientResetPromise = resetPromise;
        resetPromise.finally(() => {
            if (pendingClientResetPromise === resetPromise) {
                pendingClientResetPromise = null;
            }
        });
    } else {
        pendingClientResetPromise = null;
    }
}
let selectedCountry = { iso: 'TW', dial: '+886', zh: '台灣', en: 'Taiwan' };
let userSelectedCountryManually = false;
let userSelectedLanguageManually = false;
let detectedIpCountryCode = null;
let pendingIpCountryRequestId = null;
let hasRequestedIpCountry = false;

function getCountryList() {
    if (Array.isArray(window.TDRIVE_COUNTRY_CODES) && window.TDRIVE_COUNTRY_CODES.length > 0) {
        return window.TDRIVE_COUNTRY_CODES;
    }
    return [{ iso: 'TW', dial: '+886', zh: '台灣', en: 'Taiwan' }];
}

const _regionDisplayNamesCache = new Map();

function getCountryDisplayName(country) {
    const locale = (window.i18n && window.i18n.locale) ? window.i18n.locale : 'en-US';
    if (locale === 'zh-TW') {
        return country.zh || country.en;
    }
    if (locale === 'en-US') {
        return country.en || country.zh;
    }
    if (country.iso && typeof Intl !== 'undefined' && typeof Intl.DisplayNames === 'function') {
        try {
            let formatter = _regionDisplayNamesCache.get(locale);
            if (!formatter) {
                formatter = new Intl.DisplayNames([locale], { type: 'region' });
                _regionDisplayNamesCache.set(locale, formatter);
            }
            const localized = formatter.of(country.iso);
            if (localized && localized !== country.iso) {
                return localized;
            }
        } catch (err) {
            // Fall through to bundled zh/en labels if Intl locale data is unavailable
        }
    }
    return locale.startsWith('zh') ? (country.zh || country.en) : (country.en || country.zh);
}

function findCountryByIso(iso) {
    if (!iso) return null;
    const upper = String(iso).trim().toUpperCase();
    return getCountryList().find(c => c.iso === upper) || null;
}

function findLongestCountryByDigits(digits, preferredIso) {
    const list = getCountryList();
    let bestLen = 0;
    const candidates = [];

    for (const country of list) {
        const dialDigits = country.dial.slice(1);
        if (digits.startsWith(dialDigits)) {
            if (dialDigits.length > bestLen) {
                bestLen = dialDigits.length;
                candidates.length = 0;
                candidates.push(country);
            } else if (dialDigits.length === bestLen) {
                candidates.push(country);
            }
        }
    }

    if (candidates.length === 0) return null;
    if (preferredIso) {
        const upperPreferred = String(preferredIso).toUpperCase();
        const preferred = candidates.find(c => c.iso === upperPreferred);
        if (preferred) return preferred;
    }
    return candidates[0];
}

/**
 * Normalize raw phone input into local digits, stripping formatting,
 * leading zeros, and pasted international prefixes (+ / 00).
 */
function sanitizePhoneInput(rawValue, currentCountryIso) {
    const trimmed = String(rawValue || '').trim();
    let matchedCountry = null;
    let digits = '';

    if (trimmed.startsWith('+') || trimmed.startsWith('00')) {
        const withoutIntl = trimmed.startsWith('+') ? trimmed.slice(1) : trimmed.slice(2);
        const afterPrefix = withoutIntl.replace(/\D/g, '');
        const matched = findLongestCountryByDigits(afterPrefix, currentCountryIso);
        if (matched) {
            const rest = afterPrefix.slice(matched.dial.slice(1).length);
            if (rest.length > 0 || trimmed.startsWith('+')) {
                matchedCountry = matched;
                digits = rest;
            } else {
                digits = trimmed.replace(/\D/g, '');
            }
        } else {
            digits = trimmed.replace(/\D/g, '');
        }
    } else {
        digits = trimmed.replace(/\D/g, '');
    }

    // Strip all leading zeros from local subscriber number
    digits = digits.replace(/^0+/, '');
    return { nationalNumber: digits, matchedCountry };
}

function setSelectedCountry(countryOrIso, isManual = false) {
    const resolved = typeof countryOrIso === 'string'
        ? findCountryByIso(countryOrIso)
        : (countryOrIso && countryOrIso.iso ? (findCountryByIso(countryOrIso.iso) || countryOrIso) : null);

    if (!resolved) return;

    selectedCountry = resolved;
    if (isManual) {
        userSelectedCountryManually = true;
    }

    const isoBadge = document.getElementById('selectedCountryIso');
    const dialText = document.getElementById('selectedCountryDial');
    const hiddenInput = document.getElementById('countryCode');
    if (isoBadge) isoBadge.textContent = resolved.iso;
    if (dialText) dialText.textContent = resolved.dial;
    if (hiddenInput) hiddenInput.value = resolved.dial;

    const menu = document.getElementById('countryDropdownMenu');
    if (menu && menu.classList.contains('open')) {
        const searchInput = document.getElementById('countrySearchInput');
        renderCountryOptions(searchInput ? searchInput.value : '');
    }
}

/**
 * Score a country entry against a search query (lower is better, -1 means no match).
 * Prioritizes exact and prefix matches and suppresses noisy single-character substring matches.
 */
function scoreCountryMatch(country, rawQuery) {
    const q = String(rawQuery || '').trim().toLowerCase();
    if (!q) return 0;

    if (/^\+?\d+$/.test(q)) {
        const digits = q.replace(/^\+/, '');
        const dialDigits = country.dial.slice(1);
        if (dialDigits === digits) return 0;
        if (dialDigits.startsWith(digits)) return 1;
        if (digits.length >= 2 && dialDigits.includes(digits)) return 2;
        return -1;
    }

    const iso = country.iso.toLowerCase();
    const zh = (country.zh || '').toLowerCase();
    const en = (country.en || '').toLowerCase();

    if (iso === q || zh === q || en === q) return 0;
    if (iso.startsWith(q)) return 1;
    if (zh.startsWith(q) || en.startsWith(q)) return 2;

    const enWords = en.split(/[\s\-()']+/).filter(Boolean);
    if (enWords.some(word => word.startsWith(q))) return 3;

    // Allow single-character CJK/non-ASCII substring matches while blocking single-letter English noise
    if (!/^[a-z0-9\s\-]+$/.test(q) && zh.includes(q)) return 4;
    if (q.length >= 2 && (zh.includes(q) || en.includes(q))) return 5;
    return -1;
}

function renderCountryOptions(query = '') {
    const listEl = document.getElementById('countryOptionsList');
    if (!listEl) return;

    const filtered = getCountryList()
        .map((country, index) => ({ country, index, score: scoreCountryMatch(country, query) }))
        .filter(item => item.score >= 0)
        .sort((a, b) => (a.score - b.score) || (a.index - b.index))
        .map(item => item.country);

    listEl.innerHTML = '';
    if (filtered.length === 0) {
        const emptyEl = document.createElement('div');
        emptyEl.className = 'country-empty-state';
        const emptyMsg = window.t ? window.t('login.country_no_results') : '';
        emptyEl.textContent = (emptyMsg && emptyMsg !== 'login.country_no_results')
            ? emptyMsg
            : 'No matching countries found';
        listEl.appendChild(emptyEl);
        return;
    }

    for (const country of filtered) {
        const optionBtn = document.createElement('button');
        optionBtn.type = 'button';
        optionBtn.className = 'country-option' + (country.iso === selectedCountry.iso ? ' selected' : '');
        optionBtn.dataset.iso = country.iso;
        optionBtn.setAttribute('role', 'option');
        optionBtn.setAttribute('aria-selected', country.iso === selectedCountry.iso ? 'true' : 'false');

        const isoSpan = document.createElement('span');
        isoSpan.className = 'country-iso-badge';
        isoSpan.textContent = country.iso;

        const nameSpan = document.createElement('span');
        nameSpan.className = 'country-option-name';
        nameSpan.textContent = getCountryDisplayName(country);

        const dialSpan = document.createElement('span');
        dialSpan.className = 'country-option-dial';
        dialSpan.textContent = country.dial;

        optionBtn.appendChild(isoSpan);
        optionBtn.appendChild(nameSpan);
        optionBtn.appendChild(dialSpan);

        optionBtn.addEventListener('click', () => {
            setSelectedCountry(country, true);
            closeCountryDropdown();
            document.getElementById('phoneNumber')?.focus();
        });

        listEl.appendChild(optionBtn);
    }
}

function openCountryDropdown() {
    const picker = document.getElementById('countryPicker');
    const menu = document.getElementById('countryDropdownMenu');
    const btn = document.getElementById('countryCodeBtn');
    const searchInput = document.getElementById('countrySearchInput');
    if (!picker || !menu) return;

    picker.classList.add('open');
    menu.classList.add('open');
    if (btn) btn.setAttribute('aria-expanded', 'true');
    if (searchInput) searchInput.value = '';
    renderCountryOptions('');

    const selectedEl = document.querySelector('#countryOptionsList .country-option.selected');
    if (selectedEl && typeof selectedEl.scrollIntoView === 'function') {
        selectedEl.scrollIntoView({ block: 'nearest' });
    }
    if (searchInput) searchInput.focus();
}

function closeCountryDropdown() {
    const picker = document.getElementById('countryPicker');
    const menu = document.getElementById('countryDropdownMenu');
    const btn = document.getElementById('countryCodeBtn');
    if (picker) picker.classList.remove('open');
    if (menu) menu.classList.remove('open');
    if (btn) btn.setAttribute('aria-expanded', 'false');
}

function toggleCountryDropdown() {
    const menu = document.getElementById('countryDropdownMenu');
    if (menu && menu.classList.contains('open')) {
        closeCountryDropdown();
    } else {
        openCountryDropdown();
    }
}

function handlePhoneInputChange() {
    const phoneInput = document.getElementById('phoneNumber');
    if (!phoneInput) return;
    if (phoneInput.value.trim()) {
        UIHandler.showInlineError('phoneNumber', '');
    }
}

function requestIpCountryDetection() {
    if (hasRequestedIpCountry) return;
    if (window.tdrive_bridge && typeof window.tdrive_bridge.detect_country_by_ip_async === 'function') {
        hasRequestedIpCountry = true;
        pendingIpCountryRequestId = `ip_country_${Date.now()}`;
        window.tdrive_bridge.detect_country_by_ip_async(pendingIpCountryRequestId);
    }
}

const pendingLoginRequests = new Map();

function callLoginBridge(asyncSlot, args, callback) {
    const bridge = window.tdrive_bridge;
    if (!bridge) return;
    if (typeof bridge[asyncSlot] === 'function' && bridge.queryResultReady) {
        const requestId = `login_${Date.now().toString(36)}_${Math.random().toString(36).slice(2)}`;
        const timer = setTimeout(() => {
            if (pendingLoginRequests.has(requestId)) {
                pendingLoginRequests.delete(requestId);
                if (typeof callback === 'function') {
                    callback({ success: false, error_code: 'TIMEOUT' });
                }
            }
        }, 60000);
        pendingLoginRequests.set(requestId, { callback, timer });
        bridge[asyncSlot](...args, requestId);
        return;
    }
    if (typeof callback === 'function') {
        callback({ success: false, error_code: 'BRIDGE_UNAVAILABLE' });
    }
}

async function applyInitialLanguageFromCountry(countryCode) {
    if (!countryCode || userSelectedLanguageManually) return;
    if (!window.i18n || !window.i18n.loaded || window.i18n.languageExplicit) return;
    if (typeof window.i18n.resolveLocaleFromCountry !== 'function') return;
    const targetLocale = window.i18n.resolveLocaleFromCountry(countryCode);
    if (targetLocale && targetLocale !== window.i18n.locale) {
        await window.i18n.changeLanguage(targetLocale, { explicit: false });
        syncLoginLangButtons();
    }
}

function onQueryResultReady(payload) {
    if (!payload) return;
    if (payload.request_id && pendingLoginRequests.has(payload.request_id)) {
        const entry = pendingLoginRequests.get(payload.request_id);
        pendingLoginRequests.delete(payload.request_id);
        if (entry && entry.timer) clearTimeout(entry.timer);
        if (entry && typeof entry.callback === 'function') {
            entry.callback(payload.data);
        }
        return;
    }
    if (!pendingIpCountryRequestId || payload.request_id !== pendingIpCountryRequestId) {
        return;
    }
    pendingIpCountryRequestId = null;
    if (payload.data && payload.data.success && payload.data.country_code) {
        detectedIpCountryCode = payload.data.country_code;
        if (!userSelectedCountryManually) {
            setSelectedCountry(payload.data.country_code, false);
        }
        applyInitialLanguageFromCountry(detectedIpCountryCode);
    }
}

function toggleLoginLangMenu() {
    const switcher = document.getElementById('loginLangSwitcher');
    const trigger = document.getElementById('loginLangTrigger');
    if (!switcher) return;
    const isOpen = switcher.classList.toggle('open');
    if (trigger) trigger.setAttribute('aria-expanded', isOpen ? 'true' : 'false');
}

function closeLoginLangMenu() {
    const switcher = document.getElementById('loginLangSwitcher');
    const trigger = document.getElementById('loginLangTrigger');
    if (!switcher) return;
    switcher.classList.remove('open');
    if (trigger) trigger.setAttribute('aria-expanded', 'false');
}

function syncLoginLangButtons() {
    const current = (window.i18n && window.i18n.locale) ? window.i18n.locale : 'en-US';
    let activeLabel = '';
    document.querySelectorAll('#loginLangSwitcher [data-login-lang]').forEach((btn) => {
        const isMatch = btn.dataset.loginLang === current;
        btn.classList.toggle('active', isMatch);
        btn.setAttribute('aria-pressed', isMatch ? 'true' : 'false');
        if (isMatch) activeLabel = btn.textContent.trim();
    });
    const currentLabelEl = document.getElementById('loginLangCurrent');
    if (currentLabelEl) {
        if (!activeLabel && window.i18n && typeof window.i18n.getLocaleMeta === 'function') {
            activeLabel = window.i18n.getLocaleMeta(current).label;
        }
        if (activeLabel) currentLabelEl.textContent = activeLabel;
    }
}

document.addEventListener('DOMContentLoaded', () => {
    setSelectedCountry(selectedCountry, false);
    syncLoginLangButtons();
    initWebChannel();
    setupEventListeners();
});

document.addEventListener('TDriveBridgeReady', () => {
    requestIpCountryDetection();
    syncLoginLangButtons();
});

document.addEventListener('i18nInitialized', () => {
    syncLoginLangButtons();
    if (detectedIpCountryCode) {
        applyInitialLanguageFromCountry(detectedIpCountryCode);
    }
    if (typeof ApiGuide !== 'undefined') {
        ApiGuide.updateCounter();
    }
});

document.addEventListener('i18nChanged', () => {
    syncLoginLangButtons();
    const menu = document.getElementById('countryDropdownMenu');
    if (menu && menu.classList.contains('open')) {
        const searchInput = document.getElementById('countrySearchInput');
        renderCountryOptions(searchInput ? searchInput.value : '');
    }
    if (typeof ApiGuide !== 'undefined') {
        ApiGuide.updateCounter();
    }
});

function initWebChannel() {
    if (typeof qt !== 'undefined' && qt.webChannelTransport) {
        new QWebChannel(qt.webChannelTransport, function(channel) {
            window.tdrive_bridge = channel.objects.tdrive_bridge;

            if (window.tdrive_bridge && window.tdrive_bridge.login_event) {
                window.tdrive_bridge.login_event.connect(on_login_event);
            }
            if (window.tdrive_bridge && window.tdrive_bridge.queryResultReady) {
                window.tdrive_bridge.queryResultReady.connect(onQueryResultReady);
            }
            document.dispatchEvent(new Event("TDriveBridgeReady"));
        });
    } else {
        console.warn("QWebChannel object 'qt' not found. Running in UI testing mode.");
        document.dispatchEvent(new Event("TDriveBridgeReady"));
    }
}

function setupEventListeners() {
    document.getElementById('btn-minimize').addEventListener('click', () => {
        if (window.tdrive_bridge) window.tdrive_bridge.minimize_window();
    });
    
    document.getElementById('btn-close').addEventListener('click', () => {
        if (window.tdrive_bridge) window.tdrive_bridge.close_window();
    });

    document.getElementById('submitApiBtn').addEventListener('click', submitApiCredentials);
    document.getElementById('proceedBtn').addEventListener('click', proceedWithMethod);
    document.getElementById('submitPhoneBtn').addEventListener('click', submitPhoneNumber);
    document.getElementById('submitCodeBtn').addEventListener('click', submitVerificationCode);
    document.getElementById('submitPasswordBtn').addEventListener('click', submitPassword);
    document.getElementById('centerRefreshQrBtn').addEventListener('click', startQrLogin);

    document.querySelectorAll('.method-btn').forEach(btn => {
        btn.addEventListener('click', (e) => selectMethod(e.currentTarget.dataset.method));
    });

    document.querySelectorAll('[data-target]').forEach(btn => {
        btn.addEventListener('click', (e) => {
            const targetScreen = e.currentTarget.dataset.target;
            showScreen(targetScreen);

            if (targetScreen === 'methodScreen') {
                triggerClientResetForMethodScreen();
            }
        });
    });

    const addEnterSupport = (inputId, btnId) => {
        const inputElement = document.getElementById(inputId);
        if (inputElement) {
            inputElement.addEventListener('keypress', (e) => {
                if (e.key === 'Enter') document.getElementById(btnId).click();
            });
        }
    };
    addEnterSupport('apiId', 'submitApiBtn');
    addEnterSupport('apiHash', 'submitApiBtn');
    addEnterSupport('phoneNumber', 'submitPhoneBtn');
    addEnterSupport('verificationCode', 'submitCodeBtn');
    addEnterSupport('password', 'submitPasswordBtn');

    const countryCodeBtn = document.getElementById('countryCodeBtn');
    const countrySearchInput = document.getElementById('countrySearchInput');
    const phoneNumberInput = document.getElementById('phoneNumber');

    if (countryCodeBtn) {
        countryCodeBtn.addEventListener('click', (e) => {
            e.stopPropagation();
            toggleCountryDropdown();
        });
    }

    if (countrySearchInput) {
        countrySearchInput.addEventListener('input', (e) => {
            renderCountryOptions(e.target.value);
        });
        countrySearchInput.addEventListener('keydown', (e) => {
            if (e.key === 'Escape') {
                closeCountryDropdown();
                countryCodeBtn?.focus();
            } else if (e.key === 'Enter') {
                const firstOption = document.querySelector('#countryOptionsList .country-option');
                if (firstOption) {
                    e.preventDefault();
                    firstOption.click();
                }
            }
        });
    }

    if (phoneNumberInput) {
        phoneNumberInput.addEventListener('input', handlePhoneInputChange);
    }

    document.addEventListener('click', (e) => {
        const wrapper = document.getElementById('phoneInputWrapper');
        if (wrapper && !wrapper.contains(e.target)) {
            closeCountryDropdown();
        }
        const langSwitcher = document.getElementById('loginLangSwitcher');
        if (langSwitcher && langSwitcher.classList.contains('open') && !langSwitcher.contains(e.target)) {
            closeLoginLangMenu();
        }
    });

    document.addEventListener('keydown', (e) => {
        const guideActive = document.getElementById('apiGuideScreen')?.classList.contains('active');
        if (guideActive) {
            if (e.key === 'Escape') {
                e.preventDefault();
                ApiGuide.close();
                return;
            }
            if (e.key === 'ArrowRight') {
                e.preventDefault();
                ApiGuide.next();
                return;
            }
            if (e.key === 'ArrowLeft') {
                e.preventDefault();
                ApiGuide.prev();
                return;
            }
        }
        if (e.key === 'Escape') {
            closeCountryDropdown();
            closeLoginLangMenu();
        }
    });

    // Stage 1 Language Switcher & API Setup Guide listeners
    document.getElementById('loginLangTrigger')?.addEventListener('click', (e) => {
        e.stopPropagation();
        toggleLoginLangMenu();
    });
    document.querySelectorAll('#loginLangSwitcher [data-login-lang]').forEach((btn) => {
        btn.addEventListener('click', async (e) => {
            e.stopPropagation();
            const locale = btn.dataset.loginLang;
            userSelectedLanguageManually = true;
            closeLoginLangMenu();
            if (!locale || !window.i18n || typeof window.i18n.changeLanguage !== 'function') return;
            await window.i18n.changeLanguage(locale, { explicit: true });
            syncLoginLangButtons();
        });
    });
    document.getElementById('openApiGuideBtn')?.addEventListener('click', () => ApiGuide.open(0));
    document.getElementById('apiGuideBackBtn')?.addEventListener('click', () => ApiGuide.close());
    document.getElementById('apiGuidePrevBtn')?.addEventListener('click', () => ApiGuide.prev());
    document.getElementById('apiGuideNextBtn')?.addEventListener('click', () => ApiGuide.next());
    document.getElementById('apiGuideDoneBtn')?.addEventListener('click', () => ApiGuide.close({ focusApiId: true }));
    document.querySelectorAll('.api-guide-dot').forEach(dot => {
        dot.addEventListener('click', () => {
            const idx = Number(dot.dataset.guideStep);
            if (!Number.isNaN(idx)) ApiGuide.goToStep(idx);
        });
    });
    document.querySelectorAll('[data-copy-value]').forEach(btn => {
        btn.addEventListener('click', () => ApiGuide._copyValue(btn));
    });

    // Auto-trim accidental whitespace when pasting API credentials
    ['apiId', 'apiHash'].forEach(id => {
        const input = document.getElementById(id);
        if (!input) return;
        input.addEventListener('paste', (e) => {
            const pasted = e.clipboardData?.getData('text');
            if (typeof pasted === 'string') {
                const trimmed = pasted.trim();
                if (trimmed !== pasted) {
                    e.preventDefault();
                    input.value = trimmed;
                }
            }
        });
        input.addEventListener('blur', () => {
            const trimmed = input.value.trim();
            if (trimmed !== input.value) input.value = trimmed;
        });
    });

    let isDragging = false;
    document.addEventListener('mousedown', (e) => {
        const dragArea = document.querySelector('.window-drag-area');
        if (dragArea && dragArea.contains(e.target)) {
            isDragging = true;
            if (window.tdrive_bridge) {
                window.tdrive_bridge.handle_drag_start(e.screenX, e.screenY);
            }
            e.preventDefault();
        }
    });
    
    document.addEventListener('mousemove', (e) => {
        if (isDragging && window.tdrive_bridge) {
            window.tdrive_bridge.handle_drag_move(e.screenX, e.screenY);
        }
    });
    
    document.addEventListener('mouseup', () => {
        if (isDragging) {
            isDragging = false;
            if (window.tdrive_bridge) {
                window.tdrive_bridge.handle_drag_end();
            }
        }
    });
}

const UIHandler = {
    showInlineError: (inputId, message) => {
        const errorEl = document.getElementById(`${inputId}Error`);
        const inputEl = document.getElementById(inputId);
        if (errorEl) {
            errorEl.textContent = message ? `⚠ ${message}` : '';
            message ? errorEl.classList.add('show') : errorEl.classList.remove('show');
        }
        if (inputEl) {
            if (message) {
                inputEl.classList.add('input-error', 'shake');
                setTimeout(() => {
                    inputEl.classList.remove('shake');
                }, 300);
            } else {
                inputEl.classList.remove('input-error');
            }
        }
    },
    handleBackendError: (response) => {
        alert(response.error_code ? window.t('errors.' + response.error_code) : window.t('errors.UNKNOWN'));
    },
    getErrorMessage: (response) => {
        if (!response) return window.t('errors.UNKNOWN');
        return response.error_code ? window.t('errors.' + response.error_code) : window.t('errors.UNKNOWN');
    }
};

function showScreen(screenId) {
    closeCountryDropdown();
    if (screenId !== 'qrScreen') {
        activeQrRequestSeq += 1;
        hasQrBeenGeneratedSuccessfullyOnce = false;
    }
    document.querySelectorAll('.screen').forEach(el => el.classList.remove('active'));
    document.getElementById(screenId)?.classList.add('active');
}

function setLoading(btnId, loading) {
    const btn = document.getElementById(btnId);
    if (btn) btn.classList.toggle('loading', loading);
}

function selectMethod(method) {
    selectedMethod = method;
    document.querySelectorAll('.method-btn').forEach(btn => btn.classList.remove('active'));
    document.querySelector(`.method-btn[data-method="${method}"]`)?.classList.add('active');
}

function showErrorScreen(title, message) {
    document.getElementById('errorTitle').textContent = title;
    document.getElementById('errorMessage').textContent = message;
    showScreen('errorScreen');
}

const ApiGuide = {
    currentStep: 0,
    totalSteps: 4,

    /** Open the API setup wizard at the requested 0-based step. */
    open(stepIndex = 0) {
        this.goToStep(stepIndex);
        showScreen('apiGuideScreen');
    },

    /** Navigate to a clamped step index and sync dots, counter, and footer buttons. */
    goToStep(index) {
        const clamped = Math.max(0, Math.min(this.totalSteps - 1, Number(index) || 0));
        this.currentStep = clamped;

        document.querySelectorAll('#apiGuideScreen .api-guide-step').forEach(pane => {
            pane.classList.toggle('active', Number(pane.dataset.step) === clamped);
        });
        document.querySelectorAll('#apiGuideScreen .api-guide-dot').forEach(dot => {
            dot.classList.toggle('active', Number(dot.dataset.guideStep) === clamped);
        });

        const prevBtn = document.getElementById('apiGuidePrevBtn');
        const nextBtn = document.getElementById('apiGuideNextBtn');
        const doneBtn = document.getElementById('apiGuideDoneBtn');
        const isFirst = clamped === 0;
        const isLast = clamped === this.totalSteps - 1;

        prevBtn?.classList.toggle('hidden', isFirst);
        nextBtn?.classList.toggle('hidden', isLast);
        doneBtn?.classList.toggle('hidden', !isLast);

        this.updateCounter();
    },

    next() {
        if (this.currentStep < this.totalSteps - 1) {
            this.goToStep(this.currentStep + 1);
        }
    },

    prev() {
        if (this.currentStep > 0) {
            this.goToStep(this.currentStep - 1);
        }
    },

    /** Close the wizard back to #apiScreen and optionally focus #apiId. */
    close({ focusApiId = false } = {}) {
        showScreen('apiScreen');
        if (focusApiId) {
            document.getElementById('apiId')?.focus();
        }
    },

    updateCounter() {
        const counterEl = document.getElementById('apiGuideStepCounter');
        if (!counterEl) return;
        const tpl = typeof window.t === 'function' ? window.t('login.api_guide_counter') : '';
        const text = tpl && tpl !== 'login.api_guide_counter'
            ? tpl.replace('{current}', String(this.currentStep + 1)).replace('{total}', String(this.totalSteps))
            : `${this.currentStep + 1} / ${this.totalSteps}`;
        counterEl.textContent = text;
    },

    async _copyValue(btn) {
        const val = btn?.dataset?.copyValue || '';
        if (!val) return;
        let copied = false;
        try {
            if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
                await navigator.clipboard.writeText(val);
                copied = true;
            }
        } catch (err) {
            console.debug('Clipboard API fallback triggered:', err);
        }
        if (!copied) {
            const ta = document.createElement('textarea');
            ta.value = val;
            ta.style.position = 'fixed';
            ta.style.opacity = '0';
            document.body.appendChild(ta);
            ta.select();
            try { copied = document.execCommand('copy'); } catch (_) { copied = false; }
            document.body.removeChild(ta);
        }
        const labelEl = btn.querySelector('span');
        if (copied && labelEl) {
            const copiedText = typeof window.t === 'function' ? window.t('login.api_guide_btn_copied') : 'Copied';
            const copyText = typeof window.t === 'function' ? window.t('login.api_guide_btn_copy') : 'Copy';
            btn.classList.add('is-copied');
            labelEl.textContent = copiedText !== 'login.api_guide_btn_copied' ? copiedText : 'Copied';
            clearTimeout(btn._copyResetTimer);
            btn._copyResetTimer = setTimeout(() => {
                btn.classList.remove('is-copied');
                labelEl.textContent = copyText !== 'login.api_guide_btn_copy' ? copyText : 'Copy';
            }, 1400);
        }
    }
};
window.ApiGuide = ApiGuide;

window.prefill_api_credentials = (apiId, apiHash) => {
    const apiIdInput = document.getElementById('apiId');
    const apiHashInput = document.getElementById('apiHash');
    document.getElementById('apiGuideNewBadge')?.classList.add('hidden');
    
    if (apiIdInput && apiHashInput) {
        apiIdInput.value = apiId;
        apiHashInput.value = apiHash;
    } else {
        console.error("Prefill failed: API input fields not found.");
    }
};

function submitApiCredentials() {
    ['apiId', 'apiHash'].forEach(id => UIHandler.showInlineError(id, ''));
    const apiId = document.getElementById('apiId').value.trim();
    const apiHash = document.getElementById('apiHash').value.trim();
    let hasError = false;

    if (!apiId || !/^\d+$/.test(apiId)) { UIHandler.showInlineError('apiId', window.t('validation.api_id_invalid')); hasError = true; }
    if (!apiHash) { UIHandler.showInlineError('apiHash', window.t('validation.api_hash_empty')); hasError = true; }
    if (hasError) return;

    setLoading('submitApiBtn', true);
    if(window.tdrive_bridge) {
        callLoginBridge('verify_api_credentials_async', [Number(apiId), apiHash], function(result) {
            setLoading('submitApiBtn', false);
            if (result && result.success) {
                pendingClientResetPromise = null;
                showScreen('methodScreen');
            } else {
                UIHandler.showInlineError('apiId', UIHandler.getErrorMessage(result || {}));
            }
        });
    }
}

function proceedWithMethod() {
    showScreen(selectedMethod + 'Screen');
    if (selectedMethod === 'qr') {
        hasQrBeenGeneratedSuccessfullyOnce = false;
        startQrLogin();
    }
}

function startQrLogin() {
    const requestSeq = ++activeQrRequestSeq;
    const qrContainer = document.getElementById('qrCodeContainer');
    qrContainer.classList.remove('expired');
    qrContainer.innerHTML = `<div class="qr-loading"><i class="fas fa-spinner fa-spin"></i><span>${window.t('login.qr_generating')}</span></div>
                             <div class="qr-overlay" id="qrOverlay"><button id="centerRefreshQrBtn" class="center-refresh-btn"><i class="fas fa-sync-alt"></i></button></div>`;
    document.getElementById('centerRefreshQrBtn').addEventListener('click', startQrLogin);

    const isStaleQrRequest = () => {
        const qrScreen = document.getElementById('qrScreen');
        return requestSeq !== activeQrRequestSeq || !qrScreen || !qrScreen.classList.contains('active');
    };

    const dispatchQrLogin = () => {
        if (isStaleQrRequest() || !window.tdrive_bridge) return;
        callLoginBridge('start_qr_login_async', [], function(result) {
            if (isStaleQrRequest()) return;
            if (result && result.success) {
                hasQrBeenGeneratedSuccessfullyOnce = true;
                const img = document.createElement('img');
                img.src = result.qr_url;
                qrContainer.innerHTML = '';
                qrContainer.appendChild(img);
                
                const overlay = document.createElement('div');
                overlay.className = 'qr-overlay';
                overlay.innerHTML = `<button id="centerRefreshQrBtn" class="center-refresh-btn"><i class="fas fa-sync-alt"></i></button>`;
                qrContainer.appendChild(overlay);
                document.getElementById('centerRefreshQrBtn').addEventListener('click', startQrLogin);

            } else {
                showErrorScreen(window.t('login.qr_gen_failed_title'), UIHandler.getErrorMessage(result || {}) !== window.t('errors.UNKNOWN') ? UIHandler.getErrorMessage(result || {}) : window.t('login.qr_gen_failed_desc'));
            }
        });
    };

    if (pendingClientResetPromise) {
        pendingClientResetPromise.then(dispatchQrLogin);
    } else {
        dispatchQrLogin();
    }
}

function handleQrExpired() {
    const qrContainer = document.getElementById('qrCodeContainer');
    if (qrContainer) {
        qrContainer.classList.add('expired');
    }
}

function on_login_event(event) {
    if (!event) return;
    const qrScreen = document.getElementById('qrScreen');
    if (!qrScreen || !qrScreen.classList.contains('active')) {
        return;
    }
    switch (event.status) {
        case 'completed': 
            loginSuccess(); 
            break;
        case 'password_needed': 
            showScreen('passwordScreen'); 
            break;
        case 'failed':
        default:
            if (hasQrBeenGeneratedSuccessfullyOnce) {
                handleQrExpired();
            } else {
                const errorMessage = event.error_code ? window.t('errors.' + event.error_code) : window.t('errors.UNKNOWN');
                showErrorScreen(window.t('login.login_failed_title'), errorMessage);
            }
            break;
    }
}        

function submitPhoneNumber() {
    UIHandler.showInlineError('phoneNumber', '');
    const phoneInput = document.getElementById('phoneNumber');
    const { nationalNumber, matchedCountry } = sanitizePhoneInput(phoneInput ? phoneInput.value : '', selectedCountry.iso);
    const effectiveCountry = matchedCountry || selectedCountry;

    if (!nationalNumber) { UIHandler.showInlineError('phoneNumber', window.t('validation.phone_empty')); return; }
    if (nationalNumber.length < 4) { UIHandler.showInlineError('phoneNumber', window.t('validation.phone_invalid')); return; }

    const fullPhone = `${effectiveCountry.dial}${nationalNumber}`;
    const displayPhone = `${effectiveCountry.dial} ${nationalNumber}`;

    setLoading('submitPhoneBtn', true);
    if(window.tdrive_bridge) {
        const dispatchSendCode = () => {
            callLoginBridge('send_code_request_async', [fullPhone], function(result) {
                setLoading('submitPhoneBtn', false);
                if (result && result.success) {
                    document.getElementById('verificationMessage').textContent = window.t('validation.code_sent_to') + displayPhone;
                    showScreen('verificationScreen');
                } else {
                    UIHandler.showInlineError('phoneNumber', UIHandler.getErrorMessage(result || {}));
                }
            });
        };
        if (pendingClientResetPromise) {
            pendingClientResetPromise.then(dispatchSendCode);
        } else {
            dispatchSendCode();
        }
    }
}

function submitVerificationCode() {
    UIHandler.showInlineError('verificationCode', '');
    const code = document.getElementById('verificationCode').value.trim();
    if (!code) { UIHandler.showInlineError('verificationCode', window.t('validation.code_empty')); return; }

    setLoading('submitCodeBtn', true);
    if(window.tdrive_bridge) {
        callLoginBridge('submit_verification_code_async', [code], function(result) {
            setLoading('submitCodeBtn', false);
            if (result && result.success) {
                result.password_needed ? showScreen('passwordScreen') : loginSuccess();
            } else {
                UIHandler.showInlineError('verificationCode', UIHandler.getErrorMessage(result || {}));
            }
        });
    }
}

function submitPassword() {
    UIHandler.showInlineError('password', '');
    const password = document.getElementById('password').value;
    if (!password) { UIHandler.showInlineError('password', window.t('validation.password_empty')); return; }
    
    setLoading('submitPasswordBtn', true);
    if(window.tdrive_bridge) {
        callLoginBridge('submit_password_async', [password], function(result) {
            setLoading('submitPasswordBtn', false);
            if (result && result.success) {
                loginSuccess();
            } else {
                UIHandler.showInlineError('password', UIHandler.getErrorMessage(result || {}));
            }
        });
    }
}

function loginSuccess() {
    showScreen('successScreen');
    setTimeout(() => {
        if(window.tdrive_bridge) {
            callLoginBridge('perform_post_login_initialization_async', [], function(result) {
                if (result && result.success) {
                    window.tdrive_bridge.notify_login_complete();
                } else {
                    UIHandler.handleBackendError(result || {});
                    triggerClientResetForMethodScreen();
                    showScreen('methodScreen');
                }
            });
        }
    }, 500);
}