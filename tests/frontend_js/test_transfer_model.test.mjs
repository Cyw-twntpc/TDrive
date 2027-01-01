import test from 'node:test';
import assert from 'node:assert/strict';
import vm from 'node:vm';
import { createBrowserContext, loadScript } from './helpers.mjs';

function setupTransferContext(translations = {}) {
    const removedHistoryIds = [];
    const alerts = [];
    const ctx = createBrowserContext({
        t: (key) => (Object.prototype.hasOwnProperty.call(translations, key) ? translations[key] : key),
        TransferView: {
            _showCompletedState: false,
            _completedListDirty: false,
            currentTab: 'active',
            renderDashboard() {},
            renderTaskCard() {},
            updateSummaryPanel() {},
            _renderCompletedList() {},
            _getCloudPath: (id) => (id ? `/folder/${id}` : '/'),
        },
        TransferManager: {
            AppState: { currentFolderId: null, currentPage: 'files' },
            UIManager: {
                formatBytes: (b) => `${b}B`,
                handleBackendError: (err, opts) => alerts.push({ err, opts }),
            },
            ApiService: {
                removeTransferHistory: (id) => removedHistoryIds.push(id),
            },
            startUpdater() {},
            tick() {},
        },
    });
    loadScript(ctx, 'web/js/modules/transfer/transfer_model.js');
    ctx._removedHistoryIds = removedHistoryIds;
    ctx._alerts = alerts;
    return ctx;
}

test('TransferModel normalizes directory paths and extracts parent dirs', () => {
    const ctx = setupTransferContext();
    const result = vm.runInContext(
        `({
            normWin: TransferModel._normalizeDirPath('C:\\\\Users\\\\Demo\\\\Downloads\\\\'),
            normPosix: TransferModel._normalizeDirPath('/tmp/test///'),
            normEmpty: TransferModel._normalizeDirPath(''),
            parentWin: TransferModel._parentDirOf('C:\\\\Users\\\\Demo\\\\video.mp4'),
            parentRoot: TransferModel._parentDirOf('/video.mp4'),
            parentBare: TransferModel._parentDirOf('video.mp4'),
        })`,
        ctx
    );
    assert.equal(result.normWin, 'c:/users/demo/downloads');
    assert.equal(result.normPosix, '/tmp/test');
    assert.equal(result.normEmpty, '');
    assert.equal(result.parentWin, 'C:/Users/Demo');
    assert.equal(result.parentRoot, '/');
    assert.equal(result.parentBare, '');
});

test('TransferModel.restoreTasks pauses active tasks and caps progress at total_size', () => {
    const ctx = setupTransferContext({
        'errors.NETWORK_ERROR': 'Network interrupted',
        'transfer.unknown_name': 'Unknown',
    });
    const out = vm.runInContext(
        `TransferModel.restoreTasks({
            'u-active': {
                file_path: 'D:\\\\media\\\\clip.mp4',
                total_size: 10000000,
                transferred_parts: [0, 1],
                status: 'transferring',
                error_code: 'NETWORK_ERROR',
                created_at: 1700000000,
            },
            'u-done': {
                file_path: '/data/archive.zip',
                total_size: 500,
                transferred_parts: [],
                status: 'completed',
                created_at: 1700000001,
                updated_at: 1700000099,
            },
        }, 'upload');
        ({
            active: TransferModel.uploads.get('u-active'),
            done: TransferModel.uploadHistory.get('u-done'),
            chunkSize: TransferModel.chunkSize,
        })`,
        ctx
    );
    assert.equal(out.chunkSize, 8 * 1024 * 1024);
    assert.equal(out.active.status, 'paused');
    assert.equal(out.active.name, 'clip.mp4');
    assert.equal(out.active.progress, 10000000);
    assert.equal(out.active.message, 'Network interrupted');
    assert.equal(out.done.status, 'completed');
    assert.equal(out.done.progress, 500);
    assert.equal(out.done.completedAt, 1700000099 * 1000);
});

test('TransferModel.updateTask promotes queued tasks to transferring on positive delta and preserves progress on pause', () => {
    const ctx = setupTransferContext({
        'transfer.msg_failed': '{name}: {reason}',
        'transfer.reason_unknown': 'Unknown reason',
        'errors.DISK_FULL': 'Disk full',
    });
    const out = vm.runInContext(
        `TransferModel.addUpload({ task_id: 't1', name: 'a<b.mp4', size: 1000, localPath: '/a.mp4' });
         TransferModel.updateTask({ id: 't1', delta: 250 });
         const afterDelta = { status: TransferModel.uploads.get('t1').status, progress: TransferModel.uploads.get('t1').progress };
         TransferModel.updateTask({ id: 't1', status: 'paused', transferred: 0 });
         const afterPause = { status: TransferModel.uploads.get('t1').status, progress: TransferModel.uploads.get('t1').progress };
         TransferModel.updateTask({ id: 't1', status: 'failed', error_code: 'DISK_FULL' });
         const afterFail = { status: TransferModel.uploads.get('t1').status, alertShown: TransferModel.uploads.get('t1').alertShown };
         TransferModel.updateTask({ id: 't1', status: 'failed', error_code: 'DISK_FULL' });
         TransferModel.updateTask({ id: 't1', status: 'queued' });
         const afterRetry = { status: TransferModel.uploads.get('t1').status, alertShown: TransferModel.uploads.get('t1').alertShown, msg: TransferModel.uploads.get('t1').message };
         ({ afterDelta, afterPause, afterFail, afterRetry });`,
        ctx
    );
    assert.deepEqual(JSON.parse(JSON.stringify(out.afterDelta)), { status: 'transferring', progress: 250 });
    assert.deepEqual(JSON.parse(JSON.stringify(out.afterPause)), { status: 'paused', progress: 250 });
    assert.deepEqual(JSON.parse(JSON.stringify(out.afterFail)), { status: 'failed', alertShown: true });
    assert.equal(ctx._alerts.length, 1);
    assert.equal(ctx._alerts[0].err.message, 'a&lt;b.mp4: Disk full');
    assert.deepEqual(JSON.parse(JSON.stringify(out.afterRetry)), { status: 'queued', alertShown: false, msg: '' });
});

test('TransferModel.reorderQueue reorders only queued slots and preserves active slot positions', () => {
    const ctx = setupTransferContext();
    const order = vm.runInContext(
        `TransferModel.uploads.set('active', { id: 'active', status: 'transferring' });
         TransferModel.uploads.set('q1', { id: 'q1', status: 'queued' });
         TransferModel.uploads.set('q2', { id: 'q2', status: 'queued' });
         TransferModel.uploads.set('q3', { id: 'q3', status: 'queued' });
         const ok = TransferModel.reorderQueue('uploads', ['q3', 'q1', 'q2']);
         ({ ok, keys: Array.from(TransferModel.uploads.keys()) });`,
        ctx
    );
    assert.equal(order.ok, true);
    assert.deepEqual(order.keys, ['active', 'q3', 'q1', 'q2']);
});

test('TransferModel.checkAndArchive moves completed feedbackShown items once queue is idle', () => {
    const ctx = setupTransferContext();
    const out = vm.runInContext(
        `TransferModel.uploads.set('u1', { id: 'u1', status: 'completed', feedbackShown: true });
         TransferModel.uploads.set('u2', { id: 'u2', status: 'transferring', feedbackShown: false });
         TransferModel.checkAndArchive();
         const whileBusy = TransferModel.uploads.size;
         TransferModel.uploads.get('u2').status = 'completed';
         TransferModel.uploads.get('u2').feedbackShown = true;
         TransferModel.checkAndArchive();
         ({ whileBusy, remaining: TransferModel.uploads.size, archived: TransferModel.uploadHistory.size });`,
        ctx
    );
    assert.equal(out.whileBusy, 2);
    assert.equal(out.remaining, 0);
    assert.equal(out.archived, 2);
});

test('TransferModel routes local web_ingest and tg_local tasks into downloads map', () => {
    const ctx = setupTransferContext({ 'transfer.unknown_name': 'Unknown' });
    const out = vm.runInContext(
        `TransferModel.updateTask({
            id: 'ing_loc_1',
            task_type: 'web_ingest',
            ingest_strategy: 'tg_local',
            save_mode: 'local',
            local_path: 'D:\\\\Downloads\\\\movie.mp4',
            source_domain: 't.me',
            name: 'movie.mp4',
            status: 'transferring',
            stage: 'fetching',
            stage_progress: 40,
            progress: 40,
        });
        TransferModel.restoreTasks({
            'ing_loc_2': {
                type: 'web_ingest',
                save_path: 'D:\\\\Downloads\\\\clip.webm',
                total_size: 1234,
                status: 'completed',
                created_at: 1700000000,
                updated_at: 1700000010,
                file_details: { save_mode: 'local', ingest_strategy: 'mse_capture', title: 'clip.webm' },
            },
        }, 'download');
        ({
            inDownloads1: TransferModel.downloads.has('ing_loc_1'),
            inUploads1: TransferModel.uploads.has('ing_loc_1'),
            type1: TransferModel.downloads.get('ing_loc_1')?.type,
            saveMode1: TransferModel.downloads.get('ing_loc_1')?.saveMode,
            localPath1: TransferModel.downloads.get('ing_loc_1')?.localPath,
            histName2: TransferModel.downloadHistory.get('ing_loc_2')?.name,
            histSaveMode2: TransferModel.downloadHistory.get('ing_loc_2')?.saveMode,
            histStrat2: TransferModel.downloadHistory.get('ing_loc_2')?.ingestStrategy,
        })`,
        ctx
    );
    assert.equal(out.inDownloads1, true);
    assert.equal(out.inUploads1, false);
    assert.equal(out.type1, 'download');
    assert.equal(out.saveMode1, 'local');
    assert.equal(out.localPath1, 'D:\\Downloads\\movie.mp4');
    assert.equal(out.histName2, 'clip.webm');
    assert.equal(out.histSaveMode2, 'local');
    assert.equal(out.histStrat2, 'mse_capture');
});

test('TransferView._getIngestMeta normalizes legacy encrypting stage to uploading', () => {
    const ctx = createBrowserContext({
        t: (key) => ({
            'transfer.badge_stream': 'Stream',
            'transfer.stage_uploading': 'Uploading',
        }[key] || key),
    });
    loadScript(ctx, 'web/js/modules/transfer/transfer_view.js');
    const meta = vm.runInContext(
        `TransferView._getIngestMeta({ ingestStrategy: 'memory_stream', saveMode: 'cloud', stage: 'encrypting' })`,
        ctx
    );
    assert.equal(meta.normalizedStage, 'uploading');
    assert.equal(meta.stageLabel, 'Uploading');
    assert.equal(meta.stages.includes(meta.normalizedStage), true);
});
