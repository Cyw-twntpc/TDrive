import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import vm from 'node:vm';

import { createBrowserContext, REPO_ROOT } from './helpers.mjs';

function loadScript(ctx, relPath, exportName = null) {
    const abs = path.join(REPO_ROOT, relPath);
    const code = fs.readFileSync(abs, 'utf-8');
    const wrapped = exportName ? `${code}\n;globalThis.${exportName} = ${exportName};` : code;
    vm.runInContext(wrapped, ctx, { filename: abs });
}

test('zh-TW.json and en-US.json share parity for all new throttle, conflict, and delta keys', () => {
    const zh = JSON.parse(fs.readFileSync(path.join(REPO_ROOT, 'web/locales/zh-TW.json'), 'utf-8'));
    const en = JSON.parse(fs.readFileSync(path.join(REPO_ROOT, 'web/locales/en-US.json'), 'utf-8'));

    const required = [
        ['dialog', 'settings_realtime_throttle_enable'],
        ['dialog', 'settings_realtime_throttle_enable_desc'],
        ['dialog', 'settings_realtime_throttle_mbps'],
        ['dialog', 'settings_realtime_throttle_mbps_desc'],
        ['dialog', 'settings_realtime_throttle_idle'],
        ['dialog', 'settings_realtime_throttle_idle_desc'],
        ['dialog', 'conflict_title'],
        ['dialog', 'conflict_msg_upload'],
        ['dialog', 'conflict_msg_move'],
        ['dialog', 'conflict_msg_download'],
        ['dialog', 'conflict_msg_folder_merge'],
        ['dialog', 'conflict_apply_all'],
        ['dialog', 'conflict_btn_overwrite'],
        ['dialog', 'conflict_btn_rename'],
        ['dialog', 'conflict_btn_skip'],
        ['update', 'badge_delta'],
        ['ux', 'toast_conflict_all_skipped'],
    ];

    for (const [section, key] of required) {
        assert.equal(typeof zh[section]?.[key], 'string', `Missing zh-TW ${section}.${key}`);
        assert.equal(typeof en[section]?.[key], 'string', `Missing en-US ${section}.${key}`);
        assert.ok(zh[section][key].length > 0, `Empty zh-TW ${section}.${key}`);
        assert.ok(en[section][key].length > 0, `Empty en-US ${section}.${key}`);
    }
});

test('SettingsHandler clamps realtime throttle MB/s and idle seconds accurately', () => {
    const ctx = createBrowserContext();
    loadScript(ctx, 'web/js/modules/settings/settings_handler.js', 'SettingsHandler');

    assert.equal(ctx.SettingsHandler._parseRealtimeMbps('2.5'), 2.5);
    assert.equal(ctx.SettingsHandler._parseRealtimeMbps('0.01'), 0.1);
    assert.equal(ctx.SettingsHandler._parseRealtimeMbps('9999'), 1024);
    assert.equal(ctx.SettingsHandler._parseRealtimeMbps('bad'), 1);

    assert.equal(ctx.SettingsHandler._parseIdleSeconds('5'), 5);
    assert.equal(ctx.SettingsHandler._parseIdleSeconds('0.1'), 0.5);
    assert.equal(ctx.SettingsHandler._parseIdleSeconds('100'), 30);
    assert.equal(ctx.SettingsHandler._parseIdleSeconds('NaN'), 3);
});

test('ActionController _resolveConflictPolicies honors applyToAll and cancel', async () => {
    const ctx = createBrowserContext({
        window: {
            t: (k) => k,
        },
    });
    loadScript(ctx, 'web/js/modules/file_system/action_controller.js', 'ActionController');

    let calls = 0;
    ctx.ActionController._uiModals = {
        showConflictDialog: async ({ itemName, remainingCount }) => {
            calls += 1;
            if (calls === 1) {
                assert.equal(itemName, 'a.txt');
                assert.equal(remainingCount, 2);
                return { action: 'overwrite', applyToAll: true };
            }
            throw new Error('Should not prompt again after applyToAll');
        },
    };

    const decisions = await ctx.ActionController._resolveConflictPolicies(
        [
            { name: 'a.txt', type: 'file' },
            { name: 'b.txt', type: 'file' },
        ],
        'upload'
    );
    assert.equal(calls, 1);
    assert.equal(decisions.get('file:a.txt'), 'overwrite');
    assert.equal(decisions.get('file:b.txt'), 'overwrite');

    // Cancel aborts entire batch
    ctx.ActionController._uiModals.showConflictDialog = async () => ({ action: 'cancel', applyToAll: false });
    const cancelled = await ctx.ActionController._resolveConflictPolicies([{ name: 'c.txt', type: 'file' }], 'move');
    assert.equal(cancelled, null);
});

test('SystemUpdateController renders incremental badge label for delta packages only', () => {
    const ctx = createBrowserContext({
        SystemManager: {
            _latestUpdateInfo: null,
            _t: (k, fb) => (k === 'update.badge_delta' ? 'Incremental Update' : fb),
            _fmtBytes: (n) => `${n} B`,
            _formatReleaseNotesHtml: (s) => String(s || ''),
        },
    });
    const elIds = [
        'app-update-modal',
        'update-current-ver',
        'update-latest-ver',
        'update-published-date',
        'update-release-notes',
        'update-progress-wrap',
        'update-error-msg',
        'update-cancel-dl-btn',
        'update-skip-btn',
        'update-later-btn',
        'update-download-btn',
        'update-install-btn',
        'update-open-release-btn',
    ];
    for (const id of elIds) {
        ctx.document._registerElement(id);
    }
    loadScript(ctx, 'web/js/modules/system/update_controller.js', 'SystemUpdateController');

    ctx.SystemUpdateController.openUpdateModal({
        current_version: '2.4.2',
        latest_version: '2.4.3',
        is_frozen: true,
        download_url: 'https://github.com/example/TDrive-Update-2.4.2-to-2.4.3.exe',
        asset_size: 2048,
        update_package_type: 'delta',
    });
    assert.equal(
        ctx.document.getElementById('update-download-btn').textContent,
        'Download Update · Incremental Update (2048 B)'
    );

    ctx.SystemUpdateController.openUpdateModal({
        current_version: '2.4.0',
        latest_version: '2.4.3',
        is_frozen: true,
        download_url: 'https://github.com/example/TDrive-Setup-2.4.3.exe',
        asset_size: 50000,
        update_package_type: 'full',
    });
    assert.equal(
        ctx.document.getElementById('update-download-btn').textContent,
        'Download Update (50000 B)'
    );
});

function createActionHarness({
    appState = {},
    apiService = {},
    uiModals = {},
    conflictResponses = [],
    selectDirectoryPath = null,
    selectFilesPaths = null,
} = {}) {
    const notifications = [];
    const apiCalls = { moves: [], uploads: [], downloads: [], folders: [] };
    const uiCalls = {
        startProgress: 0,
        stopProgress: 0,
        locks: [],
        conflictDialogs: [],
        alerts: [],
        backendErrors: [],
        refreshed: 0,
    };
    const transfer = { uploads: [], downloads: [], updatedTasks: [] };
    let uuidSeq = 0;

    const ctx = createBrowserContext({
        UIManager: {
            escapeHtml: (s) => String(s),
            formatBytes: (n) => `${n} B`,
            handleBackendError: () => {},
            isInsideSharedZone: () => false,
            isSharedRoot: () => false,
            toggleModal: () => {},
        },
        ToastManager: {
            show: (message, options = {}) => {
                notifications.push({ message, ...options });
                return true;
            },
            success: () => true,
        },
        crypto: { randomUUID: () => `uuid-${++uuidSeq}` },
        TransferModel: {
            uploads: new Map(),
            downloads: new Map(),
            currentDownloadDestination: null,
            _normalizeDirPath: (p) => String(p || '').replace(/\\/g, '/').replace(/\/+$/, ''),
            _parentDirOf: (p) => {
                const normalized = String(p || '');
                const idx = Math.max(normalized.lastIndexOf('/'), normalized.lastIndexOf('\\'));
                return idx >= 0 ? normalized.slice(0, idx) : '';
            },
            addUpload: (item) => {
                transfer.uploads.push(item);
                ctx.TransferModel.uploads.set(item.task_id, item);
            },
            addDownload: (item) => {
                transfer.downloads.push(item);
                ctx.TransferModel.downloads.set(item.task_id, item);
            },
            updateTask: (patch) => {
                transfer.updatedTasks.push(patch);
            },
        },
    });

    loadScript(ctx, 'web/js/modules/file_system/action_controller.js', 'ActionController');

    let conflictResponseIndex = 0;
    ctx.ActionController.init({
        appState: {
            currentFolderId: 1,
            isSearching: false,
            folderMap: new Map(),
            selectedItems: [],
            currentFolderContents: { files: [], folders: [] },
            ...appState,
        },
        apiService: {
            checkNameConflicts: undefined,
            checkLocalDownloadConflicts: undefined,
            moveItems: async (...args) => {
                apiCalls.moves.push(args);
                return { success: true };
            },
            getSettings: async () => ({ useDefaultDownloadPath: true, defaultDownloadPath: 'C:/downloads' }),
            downloadItems: (...args) => {
                apiCalls.downloads.push(args);
            },
            uploadFiles: (...args) => {
                apiCalls.uploads.push(args);
            },
            uploadFolder: (...args) => {
                apiCalls.folders.push(args);
            },
            selectDirectory: async () => selectDirectoryPath,
            selectFiles: async () => selectFilesPaths,
            ...apiService,
        },
        uiModals: {
            showConflictDialog: async (options) => {
                uiCalls.conflictDialogs.push(options);
                const next = conflictResponses[conflictResponseIndex++];
                return next === undefined ? { action: 'overwrite' } : next;
            },
            showAlert: async (...args) => {
                uiCalls.alerts.push(args);
            },
            ...uiModals,
        },
        refreshAllCallback: async () => {
            uiCalls.refreshed += 1;
        },
        navigateToCallback: () => {},
        uiManager: {
            startProgress: () => {
                uiCalls.startProgress += 1;
            },
            stopProgress: () => {
                uiCalls.stopProgress += 1;
            },
            setInteractionLock: (locked) => {
                uiCalls.locks.push(locked);
            },
            handleBackendError: (res) => {
                uiCalls.backendErrors.push(res);
            },
        },
    });

    return { ctx, apiCalls, uiCalls, transfer, notifications };
}

test('ActionController.executeMove applies overwrite/rename policies with fail batch default', async () => {
    const { ctx, apiCalls, uiCalls } = createActionHarness({
        apiService: {
            checkNameConflicts: async () => ({
                success: true,
                conflicts: [
                    { name: 'a.txt', type: 'file' },
                    { name: 'Folder', type: 'folder' },
                ],
            }),
        },
        conflictResponses: [{ action: 'overwrite' }, { action: 'rename' }],
    });

    await ctx.ActionController.executeMove(
        [
            { id: 10, name: 'a.txt', type: 'file' },
            { id: 20, name: 'Folder', type: 'folder' },
        ],
        2
    );

    assert.equal(apiCalls.moves.length, 1);
    const [resolvedItems, targetFolderId, defaultPolicy] = apiCalls.moves[0];
    assert.equal(targetFolderId, 2);
    assert.equal(defaultPolicy, 'fail');
    assert.equal(resolvedItems.length, 2);
    assert.equal(resolvedItems[0].conflict_policy, 'overwrite');
    assert.equal(resolvedItems[1].conflict_policy, 'rename');
    assert.equal(uiCalls.refreshed, 1);
    assert.equal(uiCalls.startProgress, 1);
    assert.equal(uiCalls.stopProgress, 1);
});

test('ActionController.executeMove omits skipped items, aborts on cancel, and notifies all-skipped', async () => {
    // skip omits only the conflicted item and keeps the 2-argument moveItems call.
    {
        const { ctx, apiCalls } = createActionHarness({
            apiService: {
                checkNameConflicts: async () => ({
                    success: true,
                    conflicts: [{ name: 'a.txt', type: 'file' }],
                }),
            },
            conflictResponses: [{ action: 'skip' }],
        });
        await ctx.ActionController.executeMove(
            [
                { id: 10, name: 'a.txt', type: 'file' },
                { id: 11, name: 'b.txt', type: 'file' },
            ],
            2
        );
        assert.equal(apiCalls.moves.length, 1);
        assert.equal(apiCalls.moves[0].length, 2);
        assert.equal(apiCalls.moves[0][0].length, 1);
        assert.equal(apiCalls.moves[0][0][0].name, 'b.txt');
        assert.equal(Object.hasOwn(apiCalls.moves[0][0][0], 'conflict_policy'), false);
    }

    // all skipped notifies without moving or refreshing.
    {
        const { ctx, apiCalls, uiCalls, notifications } = createActionHarness({
            apiService: {
                checkNameConflicts: async () => ({
                    success: true,
                    conflicts: [{ name: 'a.txt', type: 'file' }],
                }),
            },
            conflictResponses: [{ action: 'skip' }],
        });
        await ctx.ActionController.executeMove([{ id: 10, name: 'a.txt', type: 'file' }], 2);
        assert.equal(apiCalls.moves.length, 0);
        assert.equal(uiCalls.startProgress, 0);
        assert.equal(uiCalls.refreshed, 0);
        assert.equal(
            notifications.some((n) => n.message === 'ux.toast_conflict_all_skipped' && n.type === 'info'),
            true
        );
    }

    // cancel returns early without moving.
    {
        const { ctx, apiCalls, uiCalls, notifications } = createActionHarness({
            apiService: {
                checkNameConflicts: async () => ({
                    success: true,
                    conflicts: [{ name: 'a.txt', type: 'file' }],
                }),
            },
            conflictResponses: [{ action: 'cancel' }],
        });
        await ctx.ActionController.executeMove([{ id: 10, name: 'a.txt', type: 'file' }], 2);
        assert.equal(apiCalls.moves.length, 0);
        assert.equal(uiCalls.startProgress, 0);
        assert.equal(uiCalls.refreshed, 0);
        assert.equal(notifications.length, 0);
    }
});

test('ActionController.handleFileUpload forwards conflict policies and handles skip/cancel', async () => {
    const paths = ['/tmp/a.txt', '/tmp/b.txt'];
    const collidingState = { currentFolderContents: { files: [{ name: 'a.txt' }], folders: [] } };

    // overwrite
    {
        const { ctx, apiCalls, transfer } = createActionHarness({
            appState: collidingState,
            conflictResponses: [{ action: 'overwrite' }],
        });
        await ctx.ActionController.handleFileUpload(paths);
        assert.equal(apiCalls.uploads.length, 1);
        const [parentId, entries] = apiCalls.uploads[0];
        assert.equal(parentId, 1);
        assert.equal(entries.length, 2);
        assert.equal(entries[0].local_path, '/tmp/a.txt');
        assert.equal(entries[0].conflict_policy, 'overwrite');
        assert.equal(entries[1].local_path, '/tmp/b.txt');
        assert.equal(Object.hasOwn(entries[1], 'conflict_policy'), false);
        assert.equal(transfer.uploads.length, 2);
        assert.equal(transfer.uploads[0].conflict_policy, 'overwrite');
        assert.equal(transfer.uploads[1].conflict_policy, null);
    }

    // rename
    {
        const { ctx, apiCalls } = createActionHarness({
            appState: collidingState,
            conflictResponses: [{ action: 'rename' }],
        });
        await ctx.ActionController.handleFileUpload(paths);
        assert.equal(apiCalls.uploads.length, 1);
        assert.equal(apiCalls.uploads[0][1][0].conflict_policy, 'rename');
    }

    // skip
    {
        const { ctx, apiCalls, transfer } = createActionHarness({
            appState: collidingState,
            conflictResponses: [{ action: 'skip' }],
        });
        await ctx.ActionController.handleFileUpload(paths);
        assert.equal(apiCalls.uploads.length, 1);
        const entries = apiCalls.uploads[0][1];
        assert.equal(entries.length, 1);
        assert.equal(entries[0].local_path, '/tmp/b.txt');
        assert.equal(transfer.uploads.length, 1);
        assert.equal(transfer.uploads[0].name, 'b.txt');
    }

    // all skipped
    {
        const { ctx, apiCalls, transfer, notifications } = createActionHarness({
            appState: collidingState,
            conflictResponses: [{ action: 'skip' }],
        });
        await ctx.ActionController.handleFileUpload(['/tmp/a.txt']);
        assert.equal(apiCalls.uploads.length, 0);
        assert.equal(transfer.uploads.length, 0);
        assert.equal(
            notifications.some((n) => n.message === 'ux.toast_conflict_all_skipped' && n.type === 'info'),
            true
        );
    }

    // cancel
    {
        const { ctx, apiCalls, transfer, notifications } = createActionHarness({
            appState: collidingState,
            conflictResponses: [{ action: 'cancel' }],
        });
        await ctx.ActionController.handleFileUpload(paths);
        assert.equal(apiCalls.uploads.length, 0);
        assert.equal(transfer.uploads.length, 0);
        assert.equal(notifications.length, 0);
    }
});

test('ActionController.handleFolderUpload passes selected policy and skips or aborts correctly', async () => {
    const collidingState = { currentFolderContents: { files: [], folders: [{ name: 'Folder' }] } };

    for (const policy of ['overwrite', 'rename']) {
        const { ctx, apiCalls, transfer } = createActionHarness({
            appState: collidingState,
            apiService: { selectDirectory: async () => '/tmp/Folder' },
            conflictResponses: [{ action: policy }],
        });
        await ctx.ActionController.handleFolderUpload();
        assert.equal(apiCalls.folders.length, 1);
        const args = apiCalls.folders[0];
        assert.equal(args.length, 4);
        assert.equal(args[0], 1);
        assert.equal(args[1], '/tmp/Folder');
        assert.equal(args[3], policy);
        assert.equal(transfer.uploads.length, 1);
        assert.equal(transfer.uploads[0].isFolder, true);
    }

    // skip
    {
        const { ctx, apiCalls, transfer, notifications } = createActionHarness({
            appState: collidingState,
            apiService: { selectDirectory: async () => '/tmp/Folder' },
            conflictResponses: [{ action: 'skip' }],
        });
        await ctx.ActionController.handleFolderUpload();
        assert.equal(apiCalls.folders.length, 0);
        assert.equal(transfer.uploads.length, 0);
        assert.equal(
            notifications.some((n) => n.message === 'ux.toast_conflict_all_skipped' && n.type === 'info'),
            true
        );
    }

    // cancel
    {
        const { ctx, apiCalls, transfer, notifications } = createActionHarness({
            appState: collidingState,
            apiService: { selectDirectory: async () => '/tmp/Folder' },
            conflictResponses: [{ action: 'cancel' }],
        });
        await ctx.ActionController.handleFolderUpload();
        assert.equal(apiCalls.folders.length, 0);
        assert.equal(transfer.uploads.length, 0);
        assert.equal(notifications.length, 0);
    }
});

test('ActionController.handleDownload applies policies, applyToAll, skip, all-skipped, and cancel', async () => {
    const selectedItems = [
        { id: 101, type: 'file', name: 'a.txt', raw_size: 5 },
        { id: 102, type: 'file', name: 'b.txt', raw_size: 6 },
    ];
    const conflictAll = async () => ({
        success: true,
        conflicts: [
            { name: 'a.txt', type: 'file' },
            { name: 'b.txt', type: 'file' },
        ],
    });
    const conflictA = async () => ({
        success: true,
        conflicts: [{ name: 'a.txt', type: 'file' }],
    });

    // overwrite with applyToAll resolves both conflicts from one prompt.
    {
        const { ctx, apiCalls, uiCalls, transfer } = createActionHarness({
            appState: { selectedItems },
            apiService: { checkLocalDownloadConflicts: conflictAll },
            conflictResponses: [{ action: 'overwrite', applyToAll: true }],
        });
        await ctx.ActionController.handleDownload();
        assert.equal(uiCalls.conflictDialogs.length, 1);
        assert.equal(apiCalls.downloads.length, 1);
        const [items, dest] = apiCalls.downloads[0];
        assert.equal(dest, 'C:/downloads');
        assert.equal(items.length, 2);
        assert.equal(items[0].conflict_policy, 'overwrite');
        assert.equal(items[1].conflict_policy, 'overwrite');
        assert.equal(transfer.downloads.length, 2);
        assert.equal(transfer.downloads[0].destinationDir, 'C:/downloads');
    }

    // rename only annotates the conflicted item.
    {
        const { ctx, apiCalls, transfer } = createActionHarness({
            appState: { selectedItems },
            apiService: { checkLocalDownloadConflicts: conflictA },
            conflictResponses: [{ action: 'rename' }],
        });
        await ctx.ActionController.handleDownload();
        assert.equal(apiCalls.downloads.length, 1);
        const items = apiCalls.downloads[0][0];
        assert.equal(items.length, 2);
        assert.equal(items[0].conflict_policy, 'rename');
        assert.equal(Object.hasOwn(items[1], 'conflict_policy'), false);
        assert.equal(transfer.downloads.length, 2);
    }

    // skip omits only the conflicted item.
    {
        const { ctx, apiCalls, transfer } = createActionHarness({
            appState: { selectedItems },
            apiService: { checkLocalDownloadConflicts: conflictA },
            conflictResponses: [{ action: 'skip' }],
        });
        await ctx.ActionController.handleDownload();
        assert.equal(apiCalls.downloads.length, 1);
        const items = apiCalls.downloads[0][0];
        assert.equal(items.length, 1);
        assert.equal(items[0].name, 'b.txt');
        assert.equal(transfer.downloads.length, 1);
        assert.equal(transfer.downloads[0].name, 'b.txt');
    }

    // all skipped notifies without queuing or calling downloadItems.
    {
        const { ctx, apiCalls, transfer, notifications } = createActionHarness({
            appState: { selectedItems: [selectedItems[0]] },
            apiService: { checkLocalDownloadConflicts: conflictA },
            conflictResponses: [{ action: 'skip' }],
        });
        await ctx.ActionController.handleDownload();
        assert.equal(apiCalls.downloads.length, 0);
        assert.equal(transfer.downloads.length, 0);
        assert.equal(
            notifications.some((n) => n.message === 'ux.toast_conflict_all_skipped' && n.type === 'info'),
            true
        );
    }

    // cancel leaves the download queue untouched.
    {
        const { ctx, apiCalls, transfer, notifications } = createActionHarness({
            appState: { selectedItems },
            apiService: { checkLocalDownloadConflicts: conflictA },
            conflictResponses: [{ action: 'cancel' }],
        });
        await ctx.ActionController.handleDownload();
        assert.equal(apiCalls.downloads.length, 0);
        assert.equal(transfer.downloads.length, 0);
        assert.equal(notifications.length, 0);
    }
});

test('SettingsHandler.save clamps and persists realtime throttle settings through the bridge', () => {
    const saved = new Map();
    const ctx = createBrowserContext({
        tdrive_bridge: {
            save_setting: (key, value) => {
                saved.set(key, value);
            },
        },
        ToastManager: {
            success: () => true,
            show: () => true,
        },
    });
    ctx.document.documentElement = ctx.document._registerElement('html');
    ctx.document.body = ctx.document._registerElement('body');
    const enabledToggle = ctx.document._registerElement('realtime-throttle-enabled-toggle');
    enabledToggle.checked = true;
    const mbpsInput = ctx.document._registerElement('realtime-throttle-mbps-input');
    mbpsInput.value = '9999';
    const idleInput = ctx.document._registerElement('realtime-throttle-idle-input');
    idleInput.value = '0.1';

    loadScript(ctx, 'web/js/modules/settings/settings_handler.js', 'SettingsHandler');
    ctx.SettingsHandler.save();

    assert.equal(saved.get('realtimeDemandThrottleEnabled'), 'true');
    assert.equal(saved.get('realtimeDemandThrottleMbps'), '1024');
    assert.equal(saved.get('realtimeDemandIdleSeconds'), '0.5');
    assert.equal(mbpsInput.value, '1024');
    assert.equal(idleInput.value, '0.5');

    // Second save verifies the opposite clamps and disabled serialization.
    enabledToggle.checked = false;
    mbpsInput.value = '0.01';
    idleInput.value = '100';
    ctx.SettingsHandler.save();

    assert.equal(saved.get('realtimeDemandThrottleEnabled'), 'false');
    assert.equal(saved.get('realtimeDemandThrottleMbps'), '0.1');
    assert.equal(saved.get('realtimeDemandIdleSeconds'), '30');
    assert.equal(mbpsInput.value, '0.1');
    assert.equal(idleInput.value, '30');
});
