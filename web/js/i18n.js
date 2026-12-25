class I18nManager {
    constructor() {
        this.locale = 'zh-TW'; // Default locale
        this.translations = {};
        this.loaded = false;
    }

    async init(defaultLocale = 'zh-TW') {
        let savedLocale = defaultLocale;
        if (window.tdrive_bridge && window.tdrive_bridge.get_settings) {
            const settingsStr = await new Promise(resolve => window.tdrive_bridge.get_settings(resolve));
            try {
                const settings = JSON.parse(settingsStr);
                if (settings.language) savedLocale = settings.language;
            } catch (e) {
                console.error('Failed to parse settings', e);
            }
        }
        this.locale = savedLocale || defaultLocale;
        await this.loadTranslations(this.locale);
        this.translateDOM();
        this.loaded = true;
        document.dispatchEvent(new CustomEvent('i18nInitialized', { detail: { locale: this.locale } }));
    }
    
    async changeLanguage(newLocale) {
        if (this.locale === newLocale) return;
        this.locale = newLocale;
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
                console.warn(`Failed to load locale: ${locale}. Falling back to zh-TW.`);
                if (locale !== 'zh-TW') await this.loadTranslations('zh-TW');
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

    translateDOM() {
        // Translate plain text content safely
        document.querySelectorAll('[data-i18n]').forEach(el => {
            const key = el.getAttribute('data-i18n');
            const translation = this.t(key);
            if (translation !== key) {
                el.textContent = translation;
            }
        });

        // Explicitly opt-in trusted HTML translations
        document.querySelectorAll('[data-i18n-html]').forEach(el => {
            const key = el.getAttribute('data-i18n-html');
            const translation = this.t(key);
            if (translation !== key) {
                el.innerHTML = translation;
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
