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
    loadScript(ctx, 'web/js/modules/settings/settings_transfer_tab.js', 'SettingsTransferTab');
    loadScript(ctx, 'web/js/modules/settings/settings_ingest_tab.js', 'SettingsIngestTab');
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

test('ActionController.executeMove merges folders seamlessly and applies file conflict policies', async () => {
    const { ctx, apiCalls, uiCalls } = createActionHarness({
        apiService: {
            checkNameConflicts: async () => ({
                success: true,
                conflicts: [
                    { id: 10, key: 'file:10', name: 'a.txt', display_name: 'a.txt', type: 'file' },
                    { id: 21, key: 'file:21', name: 'nested.txt', display_name: 'Folder/nested.txt', type: 'file' },
                ],
                skipped_same_hash: [
                    { id: 22, key: 'file:22', name: 'same.txt', display_name: 'Folder/same.txt', type: 'file' },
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

    assert.equal(uiCalls.conflictDialogs.length, 2);
    assert.equal(uiCalls.conflictDialogs[1].itemName, 'Folder/nested.txt');
    assert.equal(apiCalls.moves.length, 1);
    const [resolvedItems, targetFolderId, defaultPolicy] = apiCalls.moves[0];
    assert.equal(targetFolderId, 2);
    assert.equal(defaultPolicy, 'fail');
    assert.equal(resolvedItems.length, 2);
    assert.equal(resolvedItems[0].conflict_policy, 'overwrite');
    assert.equal(resolvedItems[1].conflict_policy, 'overwrite');
    assert.deepEqual({ ...resolvedItems[1].file_conflict_policies }, {
        10: 'overwrite',
        21: 'rename',
        22: 'skip',
    });
    assert.equal(uiCalls.refreshed, 1);
    assert.equal(uiCalls.startProgress, 1);
    assert.equal(uiCalls.stopProgress, 1);
});

test('ActionController fails closed on conflict pre-check errors and attaches empty policy maps on folders', async () => {
    // executeMove aborts when checkNameConflicts returns success: false
    {
        const { ctx, apiCalls, uiCalls } = createActionHarness({
            apiService: {
                checkNameConflicts: async () => ({ success: false, error_code: 'INTERNAL_ERROR' }),
            },
        });
        await ctx.ActionController.executeMove([{ id: 20, name: 'Folder', type: 'folder' }], 2);
        assert.equal(apiCalls.moves.length, 0);
        assert.equal(uiCalls.backendErrors.length, 1);
    }

    // executeMove attaches empty file_conflict_policies on folders when pre-check succeeds with 0 conflicts
    {
        const { ctx, apiCalls, notifications } = createActionHarness({
            apiService: {
                checkNameConflicts: async () => ({ success: true, conflicts: [], skipped_same_hash: [] }),
                moveItems: async (...args) => {
                    apiCalls.moves.push(args);
                    return { success: true, moved: 0, merged: 1, overwritten: 0, skipped: 0 };
                },
            },
        });
        await ctx.ActionController.executeMove([{ id: 20, name: 'Folder', type: 'folder' }], 2);
        assert.equal(apiCalls.moves.length, 1);
        assert.deepEqual({ ...apiCalls.moves[0][0][0].file_conflict_policies }, {});
        assert.equal(notifications.some((n) => n.type === 'success'), true);
    }

    // handleFolderUpload aborts when checkUploadConflicts throws
    {
        const { ctx, apiCalls, uiCalls, transfer } = createActionHarness({
            apiService: {
                selectDirectory: async () => '/tmp/Folder',
                checkUploadConflicts: async () => { throw new Error('network'); },
            },
        });
        await ctx.ActionController.handleFolderUpload();
        assert.equal(apiCalls.folders.length, 0);
        assert.equal(transfer.uploads.length, 0);
        assert.equal(uiCalls.backendErrors.length, 1);
    }

    // handleDownload aborts when checkLocalDownloadConflicts fails, and passes {} when clean
    {
        const { ctx, apiCalls, uiCalls } = createActionHarness({
            appState: { selectedItems: [{ id: 50, type: 'folder', name: 'Docs', raw_size: 100 }] },
            apiService: {
                checkLocalDownloadConflicts: async () => ({ success: false, error_code: 'INTERNAL_ERROR' }),
            },
        });
        await ctx.ActionController.handleDownload();
        assert.equal(apiCalls.downloads.length, 0);
        assert.equal(uiCalls.backendErrors.length, 1);
    }
    {
        const { ctx, apiCalls } = createActionHarness({
            appState: { selectedItems: [{ id: 50, type: 'folder', name: 'Docs', raw_size: 100 }] },
            apiService: {
                checkLocalDownloadConflicts: async () => ({ success: true, conflicts: [], skipped_same_hash: [] }),
            },
        });
        await ctx.ActionController.handleDownload();
        assert.equal(apiCalls.downloads.length, 1);
        assert.deepEqual({ ...apiCalls.downloads[0][0][0].file_conflict_policies }, {});
    }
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

test('ActionController.handleFolderUpload merges seamlessly and sends per-file policies', async () => {
    const collidingState = { currentFolderContents: { files: [], folders: [{ name: 'Folder' }] } };

    // No nested conflicts -> merges silently with zero dialogs
    {
        const { ctx, apiCalls, uiCalls, transfer } = createActionHarness({
            appState: collidingState,
            apiService: {
                selectDirectory: async () => '/tmp/Folder',
                checkUploadConflicts: async () => ({
                    success: true,
                    conflicts: [],
                    skipped_same_hash: [
                        { key: '/tmp/Folder/same.txt', local_path: '/tmp/Folder/same.txt', name: 'same.txt', display_name: 'Folder/same.txt', type: 'file' },
                    ],
                }),
            },
        });
        await ctx.ActionController.handleFolderUpload();
        assert.equal(uiCalls.conflictDialogs.length, 0);
        assert.equal(apiCalls.folders.length, 1);
        assert.equal(apiCalls.folders[0][0], 1);
        assert.equal(apiCalls.folders[0][1], '/tmp/Folder');
        assert.equal(apiCalls.folders[0][3], null);
        assert.deepEqual({ ...apiCalls.folders[0][4] }, { '/tmp/Folder/same.txt': 'skip' });
        assert.equal(transfer.uploads.length, 1);
        assert.equal(transfer.uploads[0].isFolder, true);
    }

    // Nested differing-hash file prompts once and forwards decision
    {
        const { ctx, apiCalls, uiCalls } = createActionHarness({
            appState: collidingState,
            apiService: {
                selectDirectory: async () => '/tmp/Folder',
                checkUploadConflicts: async () => ({
                    success: true,
                    conflicts: [
                        { key: '/tmp/Folder/diff.txt', local_path: '/tmp/Folder/diff.txt', name: 'diff.txt', display_name: 'Folder/diff.txt', type: 'file' },
                    ],
                    skipped_same_hash: [],
                }),
            },
            conflictResponses: [{ action: 'rename' }],
        });
        await ctx.ActionController.handleFolderUpload();
        assert.equal(uiCalls.conflictDialogs.length, 1);
        assert.equal(uiCalls.conflictDialogs[0].itemName, 'Folder/diff.txt');
        assert.equal(apiCalls.folders.length, 1);
        assert.deepEqual({ ...apiCalls.folders[0][4] }, { '/tmp/Folder/diff.txt': 'rename' });
    }

    // Cancel aborts folder upload
    {
        const { ctx, apiCalls, transfer } = createActionHarness({
            appState: collidingState,
            apiService: {
                selectDirectory: async () => '/tmp/Folder',
                checkUploadConflicts: async () => ({
                    success: true,
                    conflicts: [
                        { key: '/tmp/Folder/diff.txt', local_path: '/tmp/Folder/diff.txt', name: 'diff.txt', display_name: 'Folder/diff.txt', type: 'file' },
                    ],
                    skipped_same_hash: [],
                }),
            },
            conflictResponses: [{ action: 'cancel' }],
        });
        await ctx.ActionController.handleFolderUpload();
        assert.equal(apiCalls.folders.length, 0);
        assert.equal(transfer.uploads.length, 0);
    }
});

test('ActionController auto-skips same-hash files on upload and folder download', async () => {
    // Upload auto-skips matching hash with zero dialogs
    {
        const { ctx, apiCalls, uiCalls, notifications } = createActionHarness({
            apiService: {
                checkUploadConflicts: async () => ({
                    success: true,
                    conflicts: [],
                    skipped_same_hash: [
                        { key: '/tmp/same.txt', local_path: '/tmp/same.txt', name: 'same.txt', display_name: 'same.txt', type: 'file' },
                    ],
                }),
            },
        });
        await ctx.ActionController.handleFileUpload(['/tmp/same.txt']);
        assert.equal(uiCalls.conflictDialogs.length, 0);
        assert.equal(apiCalls.uploads.length, 0);
        assert.equal(
            notifications.some((n) => n.message === 'ux.toast_conflict_all_skipped' && n.type === 'info'),
            true
        );
    }

    // Folder download merges seamlessly and passes per-file hash-skip + user decisions
    {
        const { ctx, apiCalls, uiCalls } = createActionHarness({
            appState: {
                selectedItems: [{ id: 50, type: 'folder', name: 'Docs', raw_size: 100 }],
            },
            apiService: {
                checkLocalDownloadConflicts: async () => ({
                    success: true,
                    conflicts: [
                        { key: 'folder:50:2', folder_db_id: 50, db_id: 2, name: 'diff.txt', display_name: 'Docs/diff.txt', type: 'file' },
                    ],
                    skipped_same_hash: [
                        { key: 'folder:50:1', folder_db_id: 50, db_id: 1, name: 'same.txt', display_name: 'Docs/same.txt', type: 'file' },
                    ],
                }),
            },
            conflictResponses: [{ action: 'overwrite' }],
        });
        await ctx.ActionController.handleDownload();
        assert.equal(uiCalls.conflictDialogs.length, 1);
        assert.equal(uiCalls.conflictDialogs[0].itemName, 'Docs/diff.txt');
        assert.equal(apiCalls.downloads.length, 1);
        const dlItem = apiCalls.downloads[0][0][0];
        assert.equal(dlItem.conflict_policy, 'overwrite');
        assert.deepEqual({ ...dlItem.file_conflict_policies }, { 1: 'skip', 2: 'overwrite' });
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

    loadScript(ctx, 'web/js/modules/settings/settings_transfer_tab.js', 'SettingsTransferTab');
    loadScript(ctx, 'web/js/modules/settings/settings_ingest_tab.js', 'SettingsIngestTab');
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

test('TransferView._formatSidebarSpeed enforces strictly at most 3 digits', () => {
    const ctx = createBrowserContext();
    loadScript(ctx, 'web/js/modules/transfer/transfer_view.js', 'TransferView');

    const fmt = (v) => ctx.TransferView._formatSidebarSpeed(v);
    assert.equal(fmt(0), '-- B/s');
    assert.equal(fmt(-10), '-- B/s');
    assert.equal(fmt(NaN), '-- B/s');
    assert.equal(fmt(Infinity), '-- B/s');
    assert.equal(fmt(999.4), '999 B/s');
    assert.equal(fmt(999.6), '1 KB/s');
    assert.equal(fmt(1500), '1.5 KB/s');
    assert.equal(fmt(123.4 * 1024), '123 KB/s');
    assert.equal(fmt(99.94 * 1024), '99.9 KB/s');
    assert.equal(fmt(99.96 * 1024), '100 KB/s');
    assert.equal(fmt(1000 * 1024), '1 MB/s');
    assert.equal(fmt(2 * 1024 * 1024), '2 MB/s');
});

test('TransferView.sortCompleted shows triangle only on the active button', () => {
    const ctx = createBrowserContext();
    const timeIcon = { className: 'fas fa-sort-down' };
    const nameIcon = { className: 'fas fa-sort-down hidden' };
    const timeEl = {
        dataset: { sort: 'time' },
        classList: {
            active: true,
            toggle(cls, force) {
                if (cls === 'active') this.active = Boolean(force);
            },
        },
        querySelector: (sel) => (sel === 'i' ? timeIcon : null),
    };
    const nameEl = {
        dataset: { sort: 'name' },
        classList: {
            active: false,
            toggle(cls, force) {
                if (cls === 'active') this.active = Boolean(force);
            },
        },
        querySelector: (sel) => (sel === 'i' ? nameIcon : null),
    };
    ctx.document.querySelectorAll = (sel) => (sel === '.sort-item' ? [timeEl, nameEl] : []);
    loadScript(ctx, 'web/js/modules/transfer/transfer_view.js', 'TransferView');
    ctx.TransferView._renderCompletedList = () => {};

    ctx.TransferView.sortCompleted('name');
    assert.equal(timeEl.classList.active, false);
    assert.equal(timeIcon.className, 'fas fa-sort-down hidden');
    assert.equal(nameEl.classList.active, true);
    assert.equal(nameIcon.className, 'fas fa-sort-down');

    ctx.TransferView.sortCompleted('name');
    assert.equal(timeIcon.className, 'fas fa-sort-down hidden');
    assert.equal(nameIcon.className, 'fas fa-sort-up');
});

test('FileListView.updateStatusBar includes subfolder raw_size in summary and selection', () => {
    const ctx = createBrowserContext({
        UIManager: { formatBytes: (n) => `${n} B` },
    });
    ctx.window.t = (k) => {
        if (k === 'ux.status_summary') return '{folders}F/{files}f/{size}';
        if (k === 'ux.status_selected') return '{count}:{size}';
        return k;
    };
    const summaryEl = ctx.document._registerElement('file-status-summary');
    const selectionEl = ctx.document._registerElement('file-status-selection');
    loadScript(ctx, 'web/js/modules/file_system/file_list_view.js', 'FileListView');

    ctx.FileListView.updateStatusBar({
        currentFolderContents: {
            folders: [{ id: 1, raw_size: 300 }, { id: 2, raw_size: null }],
            files: [{ id: 3, raw_size: 200 }],
        },
        selectedItems: [
            { id: 1, type: 'folder', raw_size: 300 },
            { id: 3, type: 'file', raw_size: 200 },
        ],
    });
    assert.equal(summaryEl.textContent, '2F/1f/500 B');
    assert.equal(selectionEl.textContent, '2:500 B');
});

test('TransferManager.resumeAll resumes tasks by descending progress ratio with FIFO ties', () => {
    const resumed = [];
    const ctx = createBrowserContext({
        TransferModel: {
            uploads: new Map([
                ['u_zero', { id: 'u_zero', status: 'paused', size: 100, progress: 0 }],
                ['u_high_a', { id: 'u_high_a', status: 'paused', size: 100, progress: 80 }],
                ['u_bad_size', { id: 'u_bad_size', status: 'paused', size: 0, progress: 10 }],
            ]),
            downloads: new Map([
                ['d_mid', { id: 'd_mid', status: 'failed', size: 200, progress: 60 }],
                ['d_high_b', { id: 'd_high_b', status: 'paused', size: 100, progress: 80 }],
                ['d_active', { id: 'd_active', status: 'transferring', size: 100, progress: 99 }],
            ]),
        },
    });
    loadScript(ctx, 'web/js/modules/transfer/transfer_controller.js', 'TransferManager');
    ctx.TransferManager.resumeTask = (id) => resumed.push(id);

    ctx.TransferManager.resumeAll();
    assert.deepEqual(resumed, ['u_high_a', 'd_high_b', 'd_mid', 'u_zero', 'u_bad_size']);
});

test('SystemManager schedules hourly background update check and deduplicates repeat toasts', async () => {
    const intervals = [];
    const timeouts = [];
    const toasts = [];
    const ctx = createBrowserContext({
        ToastManager: {
            info: (msg) => toasts.push(msg),
            warning: () => {},
            success: () => {},
        },
        ApiService: {
            getSettings: async () => ({ autoCheckUpdates: true }),
            checkForUpdates: async () => ({
                success: true,
                current_version: '2.10.0',
                latest_version: '2.11.0',
                update_available: true,
                is_skipped: false,
            }),
        },
    });
    ctx.setTimeout = (fn, ms) => {
        timeouts.push({ fn, ms });
        return timeouts.length;
    };
    ctx.setInterval = (fn, ms) => {
        intervals.push({ fn, ms });
        return intervals.length;
    };
    ctx.clearInterval = () => {};
    ctx.document._registerElement('settings-update-badge');
    ctx.document._registerElement('settings-tab-update-dot');
    ctx.document._registerElement('settings-app-version');
    ctx.document._registerElement('settings-update-status');
    ctx.document._registerElement('settings-open-update-btn');

    loadScript(ctx, 'web/js/modules/system/update_controller.js', 'SystemUpdateController');
    loadScript(ctx, 'web/js/modules/system/system_manager.js', 'SystemManager');
    ctx.SystemManager.refreshSettingsComponents = () => {};

    ctx.SystemManager.init();
    assert.equal(timeouts.length, 1);
    assert.equal(timeouts[0].ms, 2000);
    assert.equal(intervals.length, 1);
    assert.equal(intervals[0].ms, 60 * 60 * 1000);

    await ctx.SystemManager._runStartupUpdateCheck();
    await ctx.SystemManager._runStartupUpdateCheck();
    assert.equal(toasts.length, 1);
    assert.equal(ctx.document.getElementById('settings-update-badge').classList.contains('hidden'), false);
});
