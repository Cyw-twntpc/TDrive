import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import { createBrowserContext, REPO_ROOT } from './helpers.mjs';

function loadScript(ctx, relPath, exportName = null) {
    const abs = path.join(REPO_ROOT, relPath);
    const code = fs.readFileSync(abs, 'utf8');
    vm.runInContext(code, ctx, { filename: abs });
    if (exportName) {
        ctx[exportName] = vm.runInContext(exportName, ctx);
    }
}

function makeEventTarget(initial = {}) {
    const listeners = new Map();
    return {
        ...initial,
        listeners,
        addEventListener(type, fn) {
            if (!listeners.has(type)) listeners.set(type, []);
            listeners.get(type).push(fn);
        },
        removeEventListener(type, fn) {
            const arr = listeners.get(type);
            if (!arr) return;
            const idx = arr.indexOf(fn);
            if (idx >= 0) arr.splice(idx, 1);
        },
        dispatchEvent(ev) {
            const arr = listeners.get(ev.type) || [];
            for (const fn of [...arr]) {
                fn(ev);
            }
        },
    };
}

test('FileListHandler._parseModifTimestamp handles numeric ts, AM/PM, 上午/下午, and invalid strings', () => {
    const ctx = createBrowserContext();
    loadScript(ctx, 'web/js/core/ui_manager.js', 'UIManager');
    loadScript(ctx, 'web/js/modules/file_system/file_list_controller.js', 'FileListHandler');
    const FLH = ctx.FileListHandler;

    assert.equal(FLH._parseModifTimestamp({ modif_date_ts: 1735413840, modif_date: '2026/12/29 AM 03:24' }), 1735413840);
    assert.equal(FLH._parseModifTimestamp({ modif_date: '-' }), 0);
    assert.equal(FLH._parseModifTimestamp({ modif_date: 'not-a-date' }), 0);

    const amTs = FLH._parseModifTimestamp({ modif_date: '2026/12/29 AM 03:24' });
    const pmTs = FLH._parseModifTimestamp({ modif_date: '2026/12/29 PM 03:24' });
    const zhAmTs = FLH._parseModifTimestamp({ modif_date: '2026/12/29 上午 03:24' });
    const zhPmTs = FLH._parseModifTimestamp({ modif_date: '2026/12/29 下午 03:24' });
    assert.equal(amTs, zhAmTs);
    assert.equal(pmTs, zhPmTs);
    assert.ok(pmTs > amTs, 'PM timestamp must be greater than AM timestamp');

    const files = [
        { id: 1, name: 'middle.txt', modif_date_ts: 200, modif_date: '2026/01/02 AM 01:00', raw_size: 10 },
        { id: 2, name: 'oldest.txt', modif_date_ts: 100, modif_date: '2026/01/01 AM 01:00', raw_size: 10 },
        { id: 3, name: 'newest.txt', modif_date_ts: 300, modif_date: '2026/01/03 AM 01:00', raw_size: 10 },
    ];
    const asc = FLH._sortCategory(files, false, 'date', 'asc').map((f) => f.id);
    const desc = FLH._sortCategory(files, false, 'date', 'desc').map((f) => f.id);
    assert.deepEqual(asc, [2, 1, 3]);
    assert.deepEqual(desc, [3, 1, 2]);
});

test('FileListHandler._buildItemContextMenu shows repair only for non-uploading files (no folders)', () => {
    const ctx = createBrowserContext({
        t: (k) => k,
        AppState: { currentFolderId: 1, folderMap: new Map(), selectedItems: [] },
        FileListView: {
            isAudioFile: () => false,
            isVideoFile: () => false,
        },
        ActionController: {
            canBatchRename: () => false,
            handleRepairFiles: () => {},
        },
    });
    loadScript(ctx, 'web/js/core/ui_manager.js', 'UIManager');
    loadScript(ctx, 'web/js/modules/file_system/file_list_controller.js', 'FileListHandler');
    const FLH = ctx.FileListHandler;

    // Pure multi-file selection -> repair shown
    ctx.AppState.selectedItems = [
        { id: 1, type: 'file', name: 'a.jpg', parent_id: 1 },
        { id: 2, type: 'file', name: 'b.mp4', parent_id: 1 },
    ];
    let menu = FLH._buildItemContextMenu(ctx.AppState.selectedItems[0], 'file', false);
    assert.ok(menu.some((it) => it.id === 'repair'));

    // Mixed file + folder selection -> repair hidden
    ctx.AppState.selectedItems = [
        { id: 1, type: 'file', name: 'a.jpg', parent_id: 1 },
        { id: 3, type: 'folder', name: 'dir', parent_id: 1 },
    ];
    menu = FLH._buildItemContextMenu(ctx.AppState.selectedItems[0], 'file', false);
    assert.ok(!menu.some((it) => it.id === 'repair'));

    // Folder-only selection -> repair hidden
    ctx.AppState.selectedItems = [{ id: 3, type: 'folder', name: 'dir', parent_id: 1 }];
    menu = FLH._buildItemContextMenu(ctx.AppState.selectedItems[0], 'folder', false);
    assert.ok(!menu.some((it) => it.id === 'repair'));

    // Shared zone -> repair hidden
    ctx.AppState.selectedItems = [{ id: 1, type: 'file', name: 'a.jpg', parent_id: 1 }];
    menu = FLH._buildItemContextMenu(ctx.AppState.selectedItems[0], 'file', true);
    assert.ok(!menu.some((it) => it.id === 'repair'));
});

test('UIManager.bindBackdropClose is drag-safe and supports synthetic clicks and cleanup', () => {
    const ctx = createBrowserContext();
    loadScript(ctx, 'web/js/core/ui_manager.js', 'UIManager');

    const inner = {};
    const modal = makeEventTarget();
    let closed = 0;
    let allowed = true;
    const unbind = ctx.UIManager.bindBackdropClose(modal, () => { closed += 1; }, { canClose: () => allowed });

    // Synthetic click directly on modal closes
    modal.dispatchEvent({ type: 'click', target: modal });
    assert.equal(closed, 1);

    // Drag from inner element releasing on backdrop must NOT close
    modal.dispatchEvent({ type: 'mousedown', target: inner });
    modal.dispatchEvent({ type: 'click', target: modal });
    assert.equal(closed, 1);

    // Click starting and ending on backdrop closes
    modal.dispatchEvent({ type: 'mousedown', target: modal });
    modal.dispatchEvent({ type: 'click', target: modal });
    assert.equal(closed, 2);

    // canClose = false blocks close
    allowed = false;
    modal.dispatchEvent({ type: 'click', target: modal });
    assert.equal(closed, 2);

    // Unbind removes listeners
    allowed = true;
    unbind();
    modal.dispatchEvent({ type: 'click', target: modal });
    assert.equal(closed, 2);
});

test('FileRepairView hides modal without cancelling background run and aborts only on Abort button', async () => {
    let cancelCalls = [];
    let resolveRepair;
    const toastCalls = [];
    const ctx = createBrowserContext({
        ToastManager: {
            show: (msg, opts) => toastCalls.push({ msg, opts }),
            info: (msg) => toastCalls.push({ msg, opts: { type: 'info' } }),
        },
        ApiService: {
            cancelRequest: async (rid) => {
                cancelCalls.push(rid);
                return true;
            },
            repairFiles: (_items, { onRequestId }) => new Promise((resolve) => {
                onRequestId('req-repair-1');
                resolveRepair = resolve;
            }),
        },
    });
    const ids = [
        'file-repair-modal',
        'file-repair-close-btn',
        'file-repair-done-btn',
        'file-repair-abort-btn',
        'file-repair-retry-btn',
        'file-repair-progress-fill',
        'file-repair-percent',
        'file-repair-stage-text',
        'file-repair-stat-total',
        'file-repair-stat-healthy',
        'file-repair-stat-repaired',
        'file-repair-stat-failed',
        'file-repair-list',
    ];
    for (const id of ids) ctx.document._registerElement(id);
    loadScript(ctx, 'web/js/core/ui_manager.js', 'UIManager');
    loadScript(ctx, 'web/js/modules/file_system/file_repair_view.js', 'FileRepairView');

    const runPromise = ctx.FileRepairView.openAndRun([{ id: 11, type: 'file', name: 'video.mp4' }]);
    assert.equal(ctx.FileRepairView._running, true);
    assert.equal(ctx.document.getElementById('file-repair-modal').classList.contains('hidden'), false);

    // Closing modal hides UI without calling cancelRequest
    ctx.FileRepairView.hideModal();
    assert.equal(ctx.document.getElementById('file-repair-modal').classList.contains('hidden'), true);
    assert.equal(cancelCalls.length, 0);

    // Re-triggering while running reopens modal without starting a second job
    await ctx.FileRepairView.openAndRun([{ id: 22, type: 'file', name: 'other.jpg' }]);
    assert.equal(ctx.document.getElementById('file-repair-modal').classList.contains('hidden'), false);
    assert.equal(toastCalls.length, 1);

    // Clicking Abort calls cancelRequest with active request id
    await ctx.FileRepairView.abortCurrentRun();
    assert.deepEqual(cancelCalls, ['req-repair-1']);

    // Finish hidden run -> shows completion toast
    ctx.FileRepairView.hideModal();
    resolveRepair({
        success: false,
        cancelled: true,
        total: 1,
        checked: 0,
        healthy: 0,
        repaired: 0,
        failed: 0,
        items: [{ map_id: 11, name: 'video.mp4', status: 'cancelled', issues: [] }],
    });
    await runPromise;
    assert.equal(ctx.FileRepairView._running, false);
    assert.equal(toastCalls.length, 2);
});
