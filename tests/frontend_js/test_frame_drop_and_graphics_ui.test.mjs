/**
 * Zero-dependency Node.js tests for FrameDropMonitor, Settings GPU toggle
 * confirmation/restart flow, dedicated iGPU CSS suite, and locale parity.
 */
import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { createBrowserContext, loadScript, REPO_ROOT } from './helpers.mjs';

function makeToggleElement(id, checked = true) {
    const listeners = new Map();
    const attrs = new Map();
    const classes = new Set();
    return {
        id,
        checked,
        value: '',
        textContent: '',
        innerHTML: '',
        dataset: {},
        style: {},
        classList: {
            add: (...xs) => xs.forEach((x) => classes.add(x)),
            remove: (...xs) => xs.forEach((x) => classes.delete(x)),
            contains: (x) => classes.has(x),
            toggle: (x, force) => {
                if (force === undefined) {
                    if (classes.has(x)) { classes.delete(x); return false; }
                    classes.add(x); return true;
                }
                if (force) classes.add(x); else classes.delete(x);
                return Boolean(force);
            },
        },
        setAttribute: (k, v) => attrs.set(k, String(v)),
        getAttribute: (k) => (attrs.has(k) ? attrs.get(k) : null),
        removeAttribute: (k) => attrs.delete(k),
        addEventListener: (type, fn) => {
            if (!listeners.has(type)) listeners.set(type, []);
            listeners.get(type).push(fn);
        },
        removeEventListener: (type, fn) => {
            if (!listeners.has(type)) return;
            listeners.set(type, listeners.get(type).filter((f) => f !== fn));
        },
        dispatchEvent: async (evt) => {
            const list = listeners.get(evt.type) || [];
            for (const fn of list) {
                await fn({ ...evt, target: evt.target || null });
            }
        },
        querySelector: () => null,
        querySelectorAll: () => [],
        scrollIntoView: () => {},
        closest: () => null,
    };
}

test('FrameDropMonitor locks one-way to igpu and never upgrades back to gpu', () => {
    const docAttrs = new Map();
    const ctx = createBrowserContext();
    ctx.document.documentElement = {
        setAttribute: (k, v) => docAttrs.set(k, String(v)),
        getAttribute: (k) => (docAttrs.has(k) ? docAttrs.get(k) : null),
    };
    ctx.window.addEventListener = () => {};
    ctx.window.removeEventListener = () => {};
    ctx.document.removeEventListener = () => {};

    loadScript(ctx, 'web/js/modules/system/frame_drop_monitor.js');
    const fdm = ctx.window.FrameDropMonitor;
    fdm._resetForTests();

    const r1 = fdm.applyRuntimeInfo(
        { gpu_rendering_enabled: true, active_backend: 'dgpu', effects_profile: 'gpu' },
        { webglRenderer: 'ANGLE (Intel, Intel(R) UHD Graphics 770 Direct3D11)' },
    );
    assert.equal(r1.profile, 'igpu');
    assert.equal(docAttrs.get('data-effects-profile'), 'igpu');

    // Attempt to upgrade back to gpu in same session -> MUST stay igpu
    const r2 = fdm.applyRuntimeInfo(
        { gpu_rendering_enabled: true, active_backend: 'dgpu', effects_profile: 'gpu' },
        { webglRenderer: 'ANGLE (NVIDIA, NVIDIA GeForce RTX 4070 Direct3D11)' },
    );
    assert.equal(r2.profile, 'igpu');
    assert.equal(docAttrs.get('data-effects-profile'), 'igpu');
});

test('FrameDropMonitor triggers Toast once on sustained frame drops and ignores spikes', () => {
    const toastCalls = [];
    let openedSettings = false;
    const ctx = createBrowserContext({
        ToastManager: {
            warning: (msg, opts) => toastCalls.push({ msg, opts }),
        },
        SettingsHandler: {
            openToGraphicsSetting: () => { openedSettings = true; },
        },
        t: (k) => ({
            'ux.toast_frame_drop_detected': 'MOCK_FRAME_DROP_MSG',
            'ux.btn_open_settings': 'MOCK_OPEN_SETTINGS',
        }[k] || k),
    });
    ctx.document.documentElement = {
        setAttribute: () => {},
        getAttribute: () => 'gpu',
    };
    ctx.window.addEventListener = () => {};
    ctx.window.removeEventListener = () => {};
    ctx.document.removeEventListener = () => {};

    loadScript(ctx, 'web/js/modules/system/frame_drop_monitor.js');
    const fdm = ctx.window.FrameDropMonitor;
    fdm._resetForTests();
    fdm.applyRuntimeInfo(
        { gpu_rendering_enabled: true, active_backend: 'dgpu', effects_profile: 'gpu' },
        { webglRenderer: 'ANGLE (NVIDIA, NVIDIA GeForce RTX 4070 Direct3D11)' },
    );

    // Tab-switch huge gap must be ignored
    assert.equal(fdm.recordFrameSample(1000, 1200), false);
    assert.equal(toastCalls.length, 0);

    // Brief spike (< 5s window) must not fire
    for (let i = 0; i < 15; i += 1) {
        assert.equal(fdm.recordFrameSample(2000 + i * 60, 60), false);
    }
    assert.equal(toastCalls.length, 0);

    // Sustained slow frames (~16.6 FPS) spanning >= 5 seconds -> fires exactly once
    let triggered = false;
    for (let i = 0; i < 110; i += 1) {
        const res = fdm.recordFrameSample(10000 + i * 60, 60);
        if (res) {
            triggered = true;
            break;
        }
    }
    assert.equal(triggered, true);
    assert.equal(toastCalls.length, 1);
    assert.equal(toastCalls[0].opts.actionLabel, 'MOCK_OPEN_SETTINGS');

    // Action button jumps to graphics setting
    toastCalls[0].opts.onAction();
    assert.equal(openedSettings, true);

    // Subsequent drops in the same session must NOT trigger again
    for (let i = 0; i < 120; i += 1) {
        assert.equal(fdm.recordFrameSample(25000 + i * 60, 60), false);
    }
    assert.equal(toastCalls.length, 1);
});

test('Settings GPU toggle reverts on Cancel and calls restart bridge on Confirm', async () => {
    const toggle = makeToggleElement('gpu-rendering-enabled-toggle', true);
    let confirmResult = false;
    const restartCalls = [];
    const ctx = createBrowserContext({
        UIModals: {
            showConfirm: async () => confirmResult,
        },
        tdrive_bridge: {
            set_gpu_rendering_and_restart: (enabled) => restartCalls.push(enabled),
        },
        t: (k) => ({
            'ux.toast_frame_drop_detected': 'MOCK_FRAME_DROP_MSG',
            'ux.btn_open_settings': 'MOCK_OPEN_SETTINGS',
        }[k] || k),
    });
    ctx.document._registerElement('gpu-rendering-enabled-toggle', toggle);
    ctx.document.documentElement = {
        setAttribute: () => {},
        getAttribute: () => 'light',
    };

    loadScript(ctx, 'web/js/modules/settings/settings_transfer_tab.js');
    loadScript(ctx, 'web/js/modules/settings/settings_ingest_tab.js');
    loadScript(ctx, 'web/js/modules/settings/settings_handler.js');
    const sh = ctx.window.SettingsHandler;
    sh.setupEventListeners({ skipInitialLoad: true });

    // Cancel path: revert checked to true, never restart
    confirmResult = false;
    toggle.checked = false;
    await toggle.dispatchEvent({ type: 'change', target: toggle });
    assert.equal(toggle.checked, true);
    assert.deepEqual(restartCalls, []);

    // Confirm path: call set_gpu_rendering_and_restart(false)
    confirmResult = true;
    toggle.checked = false;
    await toggle.dispatchEvent({ type: 'change', target: toggle });
    assert.deepEqual(restartCalls, [false]);
});

test('Dedicated iGPU CSS suite and locale keys exist with full parity', () => {
    const cssPath = path.join(REPO_ROOT, 'web', 'css', 'themes', '_igpu_effects.css');
    assert.equal(fs.existsSync(cssPath), true);
    const css = fs.readFileSync(cssPath, 'utf-8');
    assert.ok(css.includes(':root[data-effects-profile="igpu"]'));
    assert.ok(css.includes(':root[data-theme="dark"][data-effects-profile="igpu"]'));
    assert.ok(css.includes('backdrop-filter: none !important;'));

    const zh = JSON.parse(fs.readFileSync(path.join(REPO_ROOT, 'web', 'locales', 'zh-TW.json'), 'utf-8'));
    const en = JSON.parse(fs.readFileSync(path.join(REPO_ROOT, 'web', 'locales', 'en-US.json'), 'utf-8'));
    const dialogKeys = [
        'settings_graphics_rendering',
        'settings_gpu_rendering',
        'settings_gpu_rendering_desc',
        'graphics_mode_gpu',
        'graphics_mode_igpu',
        'graphics_mode_cpu',
        'gpu_restart_confirm_title',
        'gpu_restart_confirm_to_igpu',
        'gpu_restart_confirm_to_gpu',
    ];
    for (const k of dialogKeys) {
        assert.ok(zh.dialog[k], `Missing zh-TW dialog.${k}`);
        assert.ok(en.dialog[k], `Missing en-US dialog.${k}`);
    }
    for (const k of ['toast_frame_drop_detected', 'btn_open_settings']) {
        assert.ok(zh.ux[k], `Missing zh-TW ux.${k}`);
        assert.ok(en.ux[k], `Missing en-US ux.${k}`);
    }
});
