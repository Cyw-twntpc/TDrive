import assert from 'node:assert/strict';
import test from 'node:test';

import { createBrowserContext, loadScript } from './helpers.mjs';

function makeSettingsHandlerMock(tab) {
    const saved = {};
    return {
        _saved: saved,
        _boolVal: (val, defVal) => (typeof val === 'boolean' ? val : defVal),
        _t: (_key, fallback) => fallback,
        _parseSpeedMbps: (v) => tab.parseSpeedMbps(v),
        _parseRealtimeMbps: (v) => tab.parseRealtimeMbps(v),
        _parseIdleSeconds: (v) => tab.parseIdleSeconds(v),
        savePreference: (k, v) => { saved[k] = v; },
        _notifyAutosaved: () => {},
        _bindSwitchSetting: () => {},
        _bindSpeedLimitInput: () => {},
        _syncDependentToggleStates: () => {},
    };
}

test('SettingsTransferTab parses and clamps speed and realtime throttling parameters', () => {
    const ctx = createBrowserContext();
    loadScript(ctx, 'web/js/modules/settings/settings_transfer_tab.js');
    const tab = ctx.SettingsTransferTab;

    assert.equal(tab.parseSpeedMbps('abc'), 0);
    assert.equal(tab.parseSpeedMbps(-5), 0);
    assert.equal(tab.parseSpeedMbps(12.345), 12.35);
    assert.equal(tab.parseSpeedMbps(5000), 1024);

    assert.equal(tab.parseRealtimeMbps(''), 1.0);
    assert.equal(tab.parseRealtimeMbps(0.01), 0.1);
    assert.equal(tab.parseRealtimeMbps(2500), 1024);

    assert.equal(tab.parseIdleSeconds('NaN'), 3.0);
    assert.equal(tab.parseIdleSeconds(0.1), 0.5);
    assert.equal(tab.parseIdleSeconds(99), 30);
});

test('SettingsTransferTab applySettings and saveSettings clamp values and persist via bridge', () => {
    const savedCalls = [];
    const ctx = createBrowserContext({
        tdrive_bridge: {
            save_setting: (k, v) => savedCalls.push([k, JSON.parse(v)]),
        },
    });
    const concurrencyEl = ctx.document._registerElement('concurrency-select');
    const cacheEl = ctx.document._registerElement('preview-cache-limit-select');
    const uploadEl = ctx.document._registerElement('upload-speed-limit-input');
    const rtMbpsEl = ctx.document._registerElement('realtime-throttle-mbps-input');
    const rtIdleEl = ctx.document._registerElement('realtime-throttle-idle-input');

    loadScript(ctx, 'web/js/modules/settings/settings_transfer_tab.js');
    const tab = ctx.SettingsTransferTab;
    const handler = makeSettingsHandlerMock(tab);

    tab.applySettings(
        {
            maxConcurrentTransfers: 99,
            previewCacheLimitGb: 7, // invalid option -> falls back to 3
            uploadSpeedLimitMbps: 2000,
            realtimeDemandThrottleMbps: 0.05,
            realtimeDemandIdleSeconds: 60,
        },
        handler,
    );

    assert.equal(concurrencyEl.value, '10');
    assert.equal(cacheEl.value, '3');
    assert.equal(uploadEl.value, '1024');
    assert.equal(rtMbpsEl.value, '0.1');
    assert.equal(rtIdleEl.value, '30');

    tab.saveSettings(handler);
    const savedMap = Object.fromEntries(savedCalls);
    assert.equal(savedMap.maxConcurrentTransfers, 10);
    assert.equal(savedMap.previewCacheLimitGb, 3);
    assert.equal(savedMap.uploadSpeedLimitMbps, 1024);
    assert.equal(savedMap.realtimeDemandThrottleMbps, 0.1);
    assert.equal(savedMap.realtimeDemandIdleSeconds, 30);
});

test('SettingsIngestTab applySettings sanitizes subtitle mode and speed limit', () => {
    const ctx = createBrowserContext();
    const tempEl = ctx.document._registerElement('ingest-temp-dir-input');
    const proxyEl = ctx.document._registerElement('ingest-proxy-input');
    const subEl = ctx.document._registerElement('ingest-subtitle-mode-select');
    const speedEl = ctx.document._registerElement('ingest-speed-limit-input');
    const autoSubToggle = ctx.document._registerElement('ingest-include-autosubs-toggle');
    const sponsorToggle = ctx.document._registerElement('ingest-sponsorblock-toggle');

    loadScript(ctx, 'web/js/modules/settings/settings_ingest_tab.js');
    const tab = ctx.SettingsIngestTab;
    const handler = makeSettingsHandlerMock({});

    tab.applySettings(
        {
            ingestTempDir: 'C:\\Temp',
            ingestProxy: 'socks5://127.0.0.1:1080',
            defaultIngestSubtitleMode: 'invalid_mode',
            ingestSpeedLimitKbps: -500,
            ingestSponsorBlock: true,
        },
        handler,
    );

    assert.equal(tempEl.value, 'C:\\Temp');
    assert.equal(proxyEl.value, 'socks5://127.0.0.1:1080');
    assert.equal(subEl.value, 'none');
    assert.equal(speedEl.value, '0');
    assert.equal(autoSubToggle.checked, true);
    assert.equal(sponsorToggle.checked, true);

    tab.applySettings({ defaultIngestSubtitleMode: 'embed', ingestSpeedLimitKbps: '2048' }, handler);
    assert.equal(subEl.value, 'embed');
    assert.equal(speedEl.value, '2048');
});
