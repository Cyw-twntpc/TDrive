const TDRIVE_SUPPORTED_LOCALES = Object.freeze([
    Object.freeze({ code: 'zh-TW', label: '繁體中文', shortLabel: '繁中', htmlLang: 'zh-Hant' }),
    Object.freeze({ code: 'zh-CN', label: '简体中文', shortLabel: '简中', htmlLang: 'zh-Hans' }),
    Object.freeze({ code: 'en-US', label: 'English', shortLabel: 'EN', htmlLang: 'en' }),
    Object.freeze({ code: 'ja-JP', label: '日本語', shortLabel: '日本語', htmlLang: 'ja' }),
    Object.freeze({ code: 'ko-KR', label: '한국어', shortLabel: '한국어', htmlLang: 'ko' }),
    Object.freeze({ code: 'de-DE', label: 'Deutsch', shortLabel: 'DE', htmlLang: 'de' }),
    Object.freeze({ code: 'fr-FR', label: 'Français', shortLabel: 'FR', htmlLang: 'fr' }),
    Object.freeze({ code: 'es-ES', label: 'Español', shortLabel: 'ES', htmlLang: 'es' }),
    Object.freeze({ code: 'pt-PT', label: 'Português', shortLabel: 'PT', htmlLang: 'pt-PT' }),
    Object.freeze({ code: 'ru-RU', label: 'Русский', shortLabel: 'RU', htmlLang: 'ru' }),
    Object.freeze({ code: 'hi-IN', label: 'हिन्दी', shortLabel: 'हिन्दी', htmlLang: 'hi' }),
]);

const TDRIVE_DEFAULT_LOCALE = 'en-US';

const TDRIVE_COUNTRY_TO_LOCALE = Object.freeze({
    TW: 'zh-TW',
    HK: 'zh-TW',
    MO: 'zh-TW',
    CN: 'zh-CN',
    JP: 'ja-JP',
    KR: 'ko-KR',
    DE: 'de-DE',
    AT: 'de-DE',
    CH: 'de-DE',
    LI: 'de-DE',
    FR: 'fr-FR',
    MC: 'fr-FR',
    ES: 'es-ES',
    MX: 'es-ES',
    AR: 'es-ES',
    CO: 'es-ES',
    CL: 'es-ES',
    PE: 'es-ES',
    VE: 'es-ES',
    EC: 'es-ES',
    GT: 'es-ES',
    CU: 'es-ES',
    BO: 'es-ES',
    DO: 'es-ES',
    HN: 'es-ES',
    PY: 'es-ES',
    SV: 'es-ES',
    NI: 'es-ES',
    CR: 'es-ES',
    PA: 'es-ES',
    UY: 'es-ES',
    PT: 'pt-PT',
    BR: 'pt-PT',
    AO: 'pt-PT',
    MZ: 'pt-PT',
    RU: 'ru-RU',
    BY: 'ru-RU',
    KZ: 'ru-RU',
    IN: 'hi-IN',
});

class I18nManager {
    constructor() {
        this.locale = TDRIVE_DEFAULT_LOCALE; // Default locale
        this.languageExplicit = false;
        this.translations = {};
        this.loaded = false;
        this.supportedLocales = TDRIVE_SUPPORTED_LOCALES;
    }

    /** Return metadata entry for a locale code, falling back to en-US. */
    getLocaleMeta(localeCode) {
        return TDRIVE_SUPPORTED_LOCALES.find((item) => item.code === localeCode)
            || TDRIVE_SUPPORTED_LOCALES.find((item) => item.code === TDRIVE_DEFAULT_LOCALE)
            || TDRIVE_SUPPORTED_LOCALES[0];
    }

    /** Map an ISO 3166-1 alpha-2 country code to a supported UI locale (defaults to en-US). */
    resolveLocaleFromCountry(countryCode) {
        const iso = String(countryCode || '').trim().toUpperCase();
        return TDRIVE_COUNTRY_TO_LOCALE[iso] || TDRIVE_DEFAULT_LOCALE;
    }

    /** Sync <html lang="..."> with the active locale for font shaping and accessibility. */
    _syncDocumentLang(localeCode) {
        if (typeof document !== 'undefined' && document.documentElement) {
            const meta = this.getLocaleMeta(localeCode);
            document.documentElement.lang = meta.htmlLang;
        }
    }

    async _fetchBridgeSettings() {
        if (typeof ApiService !== 'undefined' && typeof ApiService.getSettings === 'function') {
            return ApiService.getSettings();
        }
        const bridge = window.tdrive_bridge;
        if (!bridge || typeof bridge.get_settings_async !== 'function' || !bridge.queryResultReady) {
            return null;
        }
        return new Promise((resolve) => {
            const reqId = 'i18n_settings_' + Date.now().toString(36) + Math.random().toString(36).slice(2);
            let settled = false;
            const cleanup = () => {
                clearTimeout(timer);
                try { bridge.queryResultReady.disconnect(handler); } catch (e) { /* ignore */ }
            };
            const timer = setTimeout(() => {
                if (settled) return;
                settled = true;
                cleanup();
                resolve(null);
            }, 10000);
            const handler = (result) => {
                if (result && result.request_id === reqId && !settled) {
                    settled = true;
                    cleanup();
                    resolve(result.data || null);
                }
            };
            bridge.queryResultReady.connect(handler);
            try {
                bridge.get_settings_async(reqId);
            } catch (err) {
                if (!settled) {
                    settled = true;
                    cleanup();
                    resolve(null);
                }
            }
        });
    }

    async init(defaultLocale = TDRIVE_DEFAULT_LOCALE) {
        let savedLocale = defaultLocale;
        let savedExplicit = false;
        try {
            const raw = await this._fetchBridgeSettings();
            const settings = typeof raw === 'string' ? JSON.parse(raw) : (raw || {});
            if (settings.language) savedLocale = settings.language;
            if (typeof settings.languageExplicit === 'boolean') {
                savedExplicit = settings.languageExplicit;
            }
        } catch (e) {
            console.error('Failed to parse settings', e);
        }
        this.locale = savedLocale || defaultLocale;
        this.languageExplicit = savedExplicit;
        this._syncDocumentLang(this.locale);
        await this.loadTranslations(this.locale);
        this.translateDOM();
        this.loaded = true;
        document.dispatchEvent(new CustomEvent('i18nInitialized', { detail: { locale: this.locale } }));
    }
    
    async changeLanguage(newLocale, { explicit = true } = {}) {
        if (explicit) {
            this.languageExplicit = true;
            if (window.tdrive_bridge && window.tdrive_bridge.save_setting) {
                window.tdrive_bridge.save_setting('languageExplicit', JSON.stringify(true));
            }
        }
        if (this.locale === newLocale) return;
        this.locale = newLocale;
        this._syncDocumentLang(this.locale);
        if (window.tdrive_bridge && window.tdrive_bridge.save_setting) {
            window.tdrive_bridge.save_setting('language', JSON.stringify(newLocale));
        }
        await this.loadTranslations(this.locale);
        this.translateDOM();
        
        // Re-translate document title if set
        const titleEl = document.querySelector('title[data-i18n]');
        if (titleEl) {
            document.title = window.t(titleEl.getAttribute('data-i18n'));
        }
        
        // Dispatch event so other modules can re-render dynamic text
        document.dispatchEvent(new CustomEvent('i18nChanged', { detail: { locale: newLocale } }));
    }

    async loadTranslations(locale) {
        try {
            // Using a relative path that works from /web/
            const response = await fetch(`locales/${locale}.json`);
            if (!response.ok) {
                console.warn(`Failed to load locale: ${locale}. Falling back to ${TDRIVE_DEFAULT_LOCALE}.`);
                if (locale !== TDRIVE_DEFAULT_LOCALE) await this.loadTranslations(TDRIVE_DEFAULT_LOCALE);
                return;
            }
            this.translations = await response.json();
        } catch (error) {
            console.error("i18n loading error:", error);
        }
    }

    t(key) {
        if (!key) return '';
        const keys = key.split('.');
        let current = this.translations;
        for (const k of keys) {
            if (current && current.hasOwnProperty(k)) {
                current = current[k];
            } else {
                return key; // Return the key itself if missing
            }
        }
        return current;
    }

    /** Render a limited allowlist of trusted HTML tags without assigning innerHTML. */
    _renderSafeHtml(el, html) {
        const ALLOWED_TAGS = new Set(['A', 'OL', 'UL', 'LI', 'STRONG', 'B', 'EM', 'I', 'BR', 'CODE', 'SPAN', 'P']);
        const doc = new DOMParser().parseFromString(String(html || ''), 'text/html');
        const convert = (node) => {
            if (node.nodeType === Node.TEXT_NODE) {
                return document.createTextNode(node.textContent || '');
            }
            if (node.nodeType !== Node.ELEMENT_NODE) {
                return null;
            }
            const tag = node.tagName.toUpperCase();
            if (!ALLOWED_TAGS.has(tag)) {
                return document.createTextNode(node.textContent || '');
            }
            const out = document.createElement(tag.toLowerCase());
            if (tag === 'A') {
                const href = (node.getAttribute('href') || '').trim();
                if (/^https?:\/\//i.test(href)) {
                    out.setAttribute('href', href);
                }
            }
            for (const child of node.childNodes) {
                const rendered = convert(child);
                if (rendered) out.appendChild(rendered);
            }
            return out;
        };
        const nodes = [];
        for (const child of doc.body.childNodes) {
            const rendered = convert(child);
            if (rendered) nodes.push(rendered);
        }
        el.replaceChildren(...nodes);
    }

    translateDOM() {
        // Translate plain text content safely
        document.querySelectorAll('[data-i18n]').forEach(el => {
            const key = el.getAttribute('data-i18n');
            const translation = this.t(key);
            if (translation !== key) {
                el.textContent = translation;
            }
        });

        // Explicitly opt-in trusted HTML translations rendered via tag/attribute allowlist
        document.querySelectorAll('[data-i18n-html]').forEach(el => {
            const key = el.getAttribute('data-i18n-html');
            const translation = this.t(key);
            if (translation !== key) {
                this._renderSafeHtml(el, translation);
            }
        });

        // Translate placeholders
        document.querySelectorAll('[data-i18n-placeholder]').forEach(el => {
            const key = el.getAttribute('data-i18n-placeholder');
            const translation = this.t(key);
            if (translation !== key) {
                el.setAttribute('placeholder', translation);
            }
        });

        // Translate custom floating tooltips without setting native browser title attributes
        document.querySelectorAll('[data-i18n-tooltip]').forEach(el => {
            const key = el.getAttribute('data-i18n-tooltip');
            const translation = this.t(key);
            if (translation !== key) {
                el.setAttribute('data-tooltip', translation);
                el.removeAttribute('title');
                if (window.TooltipManager && typeof window.TooltipManager.refresh === 'function') {
                    window.TooltipManager.refresh(el);
                }
            }
        });
    }
}

// Global instance
window.TDRIVE_SUPPORTED_LOCALES = TDRIVE_SUPPORTED_LOCALES;
window.i18n = new I18nManager();
window.t = (key) => window.i18n.t(key);

// Auto initialize on Bridge Ready
document.addEventListener('TDriveBridgeReady', () => {
    window.i18n.init().then(() => {
        // Re-translate document title if set
        const titleEl = document.querySelector('title[data-i18n]');
        if (titleEl) {
            document.title = window.t(titleEl.getAttribute('data-i18n'));
        }
    });
});
