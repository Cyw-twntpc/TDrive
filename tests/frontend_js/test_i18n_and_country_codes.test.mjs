import test from 'node:test';
import assert from 'node:assert/strict';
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

test('I18nManager.loadTranslations falls back to zh-TW on non-OK response and applies real locale files', async () => {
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

    await ctx.i18n.loadTranslations('fr-FR');
    assert.deepEqual(requested, ['locales/fr-FR.json', 'locales/zh-TW.json']);
    assert.equal(ctx.t('login.app_title'), zhTw.login.app_title);

    await ctx.i18n.changeLanguage('en-US');
    assert.equal(ctx.i18n.locale, 'en-US');
    assert.equal(ctx.t('login.app_title'), enUs.login.app_title);
    assert.ok(ctx._events.some((e) => e.type === 'i18nChanged' && e.detail.locale === 'en-US'));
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
