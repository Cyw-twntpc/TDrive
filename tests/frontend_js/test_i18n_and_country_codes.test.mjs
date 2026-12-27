import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import { createBrowserContext, loadScript, readRepoJson } from './helpers.mjs';

test('I18nManager resolves nested keys, returns missing key verbatim, and handles empty keys', () => {
    const ctx = createBrowserContext();
    loadScript(ctx, 'web/js/i18n.js');
    ctx.i18n.translations = {
        common: { ok: 'OK', nested: { label: 'Label' } },
        errors: { BUSY: 'System busy' },
    };

    assert.equal(ctx.t(''), '');
    assert.equal(ctx.t('common.ok'), 'OK');
    assert.equal(ctx.t('common.nested.label'), 'Label');
    assert.equal(ctx.t('errors.BUSY'), 'System busy');
    assert.equal(ctx.t('missing.deep.key'), 'missing.deep.key');
});

test('I18nManager.loadTranslations falls back to en-US on non-OK response and applies real locale files', async () => {
    const zhTw = readRepoJson('web/locales/zh-TW.json');
    const enUs = readRepoJson('web/locales/en-US.json');
    const requested = [];
    const ctx = createBrowserContext({
        fetch: async (url) => {
            requested.push(url);
            if (url === 'locales/zh-TW.json') {
                return { ok: true, json: async () => zhTw };
            }
            if (url === 'locales/en-US.json') {
                return { ok: true, json: async () => enUs };
            }
            return { ok: false, status: 404, json: async () => ({}) };
        },
    });
    loadScript(ctx, 'web/js/i18n.js');

    await ctx.i18n.loadTranslations('xx-YY');
    assert.deepEqual(requested, ['locales/xx-YY.json', 'locales/en-US.json']);
    assert.equal(ctx.t('login.app_title'), enUs.login.app_title);

    await ctx.i18n.changeLanguage('zh-TW');
    assert.equal(ctx.i18n.locale, 'zh-TW');
    assert.equal(ctx.t('login.app_title'), zhTw.login.app_title);
    assert.ok(ctx._events.some((e) => e.type === 'i18nChanged' && e.detail.locale === 'zh-TW'));
});

test('I18nManager.resolveLocaleFromCountry maps country codes and tracks explicit language selection', async () => {
    const saved = [];
    const ctx = createBrowserContext({
        fetch: async () => ({ ok: true, json: async () => ({}) }),
        tdrive_bridge: {
            save_setting: (k, v) => saved.push([k, v]),
        },
    });
    ctx.document.documentElement = { lang: 'en' };
    loadScript(ctx, 'web/js/i18n.js');

    assert.equal(ctx.i18n.locale, 'en-US');
    assert.equal(ctx.i18n.languageExplicit, false);
    assert.equal(ctx.i18n.resolveLocaleFromCountry('TW'), 'zh-TW');
    assert.equal(ctx.i18n.resolveLocaleFromCountry('cn'), 'zh-CN');
    assert.equal(ctx.i18n.resolveLocaleFromCountry('JP'), 'ja-JP');
    assert.equal(ctx.i18n.resolveLocaleFromCountry('KR'), 'ko-KR');
    assert.equal(ctx.i18n.resolveLocaleFromCountry('DE'), 'de-DE');
    assert.equal(ctx.i18n.resolveLocaleFromCountry('FR'), 'fr-FR');
    assert.equal(ctx.i18n.resolveLocaleFromCountry('ES'), 'es-ES');
    assert.equal(ctx.i18n.resolveLocaleFromCountry('PT'), 'pt-PT');
    assert.equal(ctx.i18n.resolveLocaleFromCountry('RU'), 'ru-RU');
    assert.equal(ctx.i18n.resolveLocaleFromCountry('IN'), 'hi-IN');
    assert.equal(ctx.i18n.resolveLocaleFromCountry('US'), 'en-US');
    assert.equal(ctx.i18n.resolveLocaleFromCountry('ZZ'), 'en-US');

    // Auto-detected country switch persists language without marking languageExplicit
    await ctx.i18n.changeLanguage('ja-JP', { explicit: false });
    assert.equal(ctx.i18n.locale, 'ja-JP');
    assert.equal(ctx.i18n.languageExplicit, false);
    assert.deepEqual(saved, [['language', '"ja-JP"']]);

    // Manual switch marks languageExplicit = true
    await ctx.i18n.changeLanguage('en-US');
    assert.equal(ctx.i18n.locale, 'en-US');
    assert.equal(ctx.i18n.languageExplicit, true);
    assert.deepEqual(saved, [
        ['language', '"ja-JP"'],
        ['languageExplicit', 'true'],
        ['language', '"en-US"'],
    ]);
});

test('I18nManager.translateDOM updates text, placeholder, and custom tooltip while stripping native title', () => {
    const textEl = { getAttribute: (k) => (k === 'data-i18n' ? 'greeting' : null), textContent: '' };
    const phEl = {
        placeholder: '',
        getAttribute: (k) => (k === 'data-i18n-placeholder' ? 'search' : null),
        setAttribute(k, v) {
            this[k] = v;
        },
    };
    const tipAttrs = new Map([['title', 'native']]);
    const tipEl = {
        getAttribute: (k) => (k === 'data-i18n-tooltip' ? 'tip' : null),
        setAttribute: (k, v) => tipAttrs.set(k, v),
        removeAttribute: (k) => tipAttrs.delete(k),
    };
    const refreshed = [];

    const ctx = createBrowserContext({
        TooltipManager: { refresh: (el) => refreshed.push(el) },
    });
    ctx.document.querySelectorAll = (sel) => {
        if (sel === '[data-i18n]') return [textEl];
        if (sel === '[data-i18n-placeholder]') return [phEl];
        if (sel === '[data-i18n-tooltip]') return [tipEl];
        return [];
    };
    loadScript(ctx, 'web/js/i18n.js');
    ctx.i18n.translations = { greeting: 'Hello', search: 'Find files', tip: 'Helpful tip' };
    ctx.i18n.translateDOM();

    assert.equal(textEl.textContent, 'Hello');
    assert.equal(phEl.placeholder, 'Find files');
    assert.equal(tipAttrs.get('data-tooltip'), 'Helpful tip');
    assert.equal(tipAttrs.has('title'), false);
    assert.equal(refreshed.length, 1);
});

test('TDRIVE_COUNTRY_CODES entries are unique by ISO, valid E.164 dial prefix, and localized', () => {
    const ctx = createBrowserContext();
    loadScript(ctx, 'web/js/country_codes.js');
    const codes = vm.runInContext('window.TDRIVE_COUNTRY_CODES', ctx);

    assert.ok(Array.isArray(codes) && codes.length >= 180);
    const seenIso = new Set();
    for (const entry of codes) {
        assert.match(entry.iso, /^[A-Z]{2}$/, `Invalid ISO code: ${entry.iso}`);
        assert.ok(!seenIso.has(entry.iso), `Duplicate ISO code: ${entry.iso}`);
        seenIso.add(entry.iso);
        assert.match(entry.dial, /^\+\d{1,4}$/, `Invalid dial code for ${entry.iso}: ${entry.dial}`);
        assert.ok(entry.zh && entry.zh.trim().length > 0, `Missing zh label for ${entry.iso}`);
        assert.ok(entry.en && entry.en.trim().length > 0, `Missing en label for ${entry.iso}`);
    }
    assert.equal(codes[0].iso, 'TW');
    assert.equal(codes[0].dial, '+886');
});

function flattenLocale(obj, prefix = '', out = {}) {
    for (const [k, v] of Object.entries(obj)) {
        const key = prefix ? `${prefix}.${k}` : k;
        if (v && typeof v === 'object' && !Array.isArray(v)) {
            flattenLocale(v, key, out);
        } else {
            out[key] = v;
        }
    }
    return out;
}

test('All TDRIVE_SUPPORTED_LOCALES have full key/placeholder parity and are wired in HTML switchers', async () => {
    const ctx = createBrowserContext({
        fetch: async () => ({ ok: true, json: async () => ({}) }),
    });
    ctx.document.documentElement = { lang: 'zh-Hant' };
    loadScript(ctx, 'web/js/i18n.js');

    const supported = vm.runInContext('window.TDRIVE_SUPPORTED_LOCALES', ctx);
    assert.ok(Array.isArray(supported) && supported.length === 11);

    const baseFlat = flattenLocale(readRepoJson('web/locales/zh-TW.json'));
    const baseKeys = Object.keys(baseFlat).sort();
    const phRe = /\{\{?[^{}]+\}?\}/g;
    const emptyQuoteRe = /''|""|„\s*“|«\s*»|「\s*」|『\s*』|‘\s*’|“\s*”/;

    const indexHtml = fs.readFileSync(path.resolve('web/index.html'), 'utf-8');
    const loginHtml = fs.readFileSync(path.resolve('web/login.html'), 'utf-8');

    for (const entry of supported) {
        const flat = flattenLocale(readRepoJson(`web/locales/${entry.code}.json`));
        assert.deepEqual(Object.keys(flat).sort(), baseKeys, `Key mismatch in ${entry.code}.json`);
        for (const key of baseKeys) {
            const basePh = (String(baseFlat[key]).match(phRe) || []).sort();
            const curPh = (String(flat[key]).match(phRe) || []).sort();
            assert.deepEqual(curPh, basePh, `Placeholder mismatch in ${entry.code}.json at ${key}`);
            assert.equal(emptyQuoteRe.test(String(flat[key])), false, `Empty quote in ${entry.code}.json at ${key}`);
        }
        assert.ok(indexHtml.includes(`<option value="${entry.code}">`), `Missing #language-select option for ${entry.code}`);
        assert.ok(indexHtml.includes(`data-onboarding-lang="${entry.code}"`), `Missing onboarding switcher option for ${entry.code}`);
        assert.ok(loginHtml.includes(`data-login-lang="${entry.code}"`), `Missing login switcher option for ${entry.code}`);
    }

    await ctx.i18n.changeLanguage('ja-JP');
    assert.equal(ctx.document.documentElement.lang, 'ja');
    await ctx.i18n.changeLanguage('zh-CN');
    assert.equal(ctx.document.documentElement.lang, 'zh-Hans');
});
