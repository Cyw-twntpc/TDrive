import test from 'node:test';
import assert from 'node:assert/strict';
import vm from 'node:vm';
import { createBrowserContext, loadScript } from './helpers.mjs';

test('FileListView classifies audio files and preview event specs accurately', () => {
    const ctx = createBrowserContext();
    loadScript(ctx, 'web/js/modules/file_system/file_list_view.js');

    const out = vm.runInContext(
        `({
            isMp3: FileListView.isAudioFile('track.MP3'),
            isNoExt: FileListView.isAudioFile('README'),
            isPng: FileListView.isAudioFile('photo.png'),
            imgSpec: FileListView._getFilePreviewEventSpec({ id: 1, name: 'pic.JPG' }),
            vidSpec: FileListView._getFilePreviewEventSpec({ id: 2, name: 'movie.mkv' }),
            audSpec: FileListView._getFilePreviewEventSpec({ id: 3, name: 'song.flac' }),
            docSpec: FileListView._getFilePreviewEventSpec({ id: 4, name: 'report.pdf' }),
            txtSpec: FileListView._getFilePreviewEventSpec({ id: 5, name: 'Dockerfile' }),
            unkSpec: FileListView._getFilePreviewEventSpec({ id: 6, name: 'archive.bin' }),
        })`,
        ctx
    );
    assert.equal(out.isMp3, true);
    assert.equal(out.isNoExt, false);
    assert.equal(out.isPng, false);
    assert.equal(out.imgSpec[1], 'open-gallery');
    assert.equal(out.vidSpec[1], 'play-video');
    assert.equal(out.audSpec[1], 'play-audio');
    assert.equal(out.docSpec[1], 'preview-document');
    assert.equal(out.txtSpec[1], 'preview-text');
    assert.equal(out.unkSpec, null);
});

test('GalleryHandler filters only previewable images and mirrors current folder sort order', () => {
    const ctx = createBrowserContext({
        AppState: {
            currentFolderContents: {
                files: [
                    { id: 1, name: 'img10.png', raw_size: 300, modif_date: '2025-01-03' },
                    { id: 2, name: 'notes.txt', raw_size: 100, modif_date: '2025-01-01' },
                    { id: 3, name: 'img2.jpg', raw_size: 500, modif_date: '2025-01-02' },
                    { id: 4, name: 'cover.webp', raw_size: 200, modif_date: '2025-01-04' },
                ],
            },
            currentSort: { key: 'name', order: 'asc' },
        },
    });
    const modal = ctx.document._registerElement('gallery-modal');
    modal.classList.add('hidden');
    for (const id of ['gallery-image', 'gallery-filename', 'gallery-close-btn', 'gallery-prev-btn', 'gallery-next-btn', 'gallery-spinner', 'gallery-filmstrip']) {
        ctx.document._registerElement(id);
    }

    loadScript(ctx, 'web/js/modules/file_system/file_list_view.js');
    loadScript(ctx, 'web/js/modules/gallery/gallery_handler.js');

    const out = vm.runInContext(
        `GalleryHandler.renderFilmstrip = () => {};
         GalleryHandler.showImage = () => {};
         GalleryHandler.openGallery(3);
         const byName = { names: GalleryHandler.currentImages.map(f => f.name), idx: GalleryHandler.currentIndex };
         AppState.currentSort = { key: 'size', order: 'desc' };
         GalleryHandler.openGallery(1);
         const bySize = { names: GalleryHandler.currentImages.map(f => f.name), idx: GalleryHandler.currentIndex };
         ({ byName, bySize, hiddenAfterOpen: GalleryHandler.modal.classList.contains('hidden') });`,
        ctx
    );

    assert.deepEqual(out.byName.names, ['cover.webp', 'img2.jpg', 'img10.png']);
    assert.equal(out.byName.idx, 1);
    assert.deepEqual(out.bySize.names, ['img2.jpg', 'img10.png', 'cover.webp']);
    assert.equal(out.bySize.idx, 1);
    assert.equal(out.hiddenAfterOpen, false);
});

test('FileListView.isVideoFile matches all video extensions case-insensitively', () => {
    const ctx = createBrowserContext();
    loadScript(ctx, 'web/js/modules/file_system/file_list_view.js');

    const out = vm.runInContext(
        `(() => {
            const exts = FileListView.PREVIEW_EXTENSIONS.video;
            return {
                exts,
                lower: exts.map(ext => FileListView.isVideoFile('clip.' + ext)),
                upper: exts.map(ext => FileListView.isVideoFile('CLIP.' + ext.toUpperCase())),
                rejects: [
                    FileListView.isVideoFile('README'),
                    FileListView.isVideoFile('photo.png'),
                    FileListView.isVideoFile('song.mp3'),
                    FileListView.isVideoFile('movie.mp4.exe'),
                    FileListView.isVideoFile(''),
                    FileListView.isVideoFile(null),
                    FileListView.isVideoFile(undefined),
                ],
            };
        })()`,
        ctx
    );
    assert.ok(out.exts.length > 0);
    assert.deepEqual([...out.lower], [...out.exts].map(() => true));
    assert.deepEqual([...out.upper], [...out.exts].map(() => true));
    assert.deepEqual([...out.rejects], [false, false, false, false, false, false, false]);
});

test('Grid video cards expose preview image only when preview_msg_id and video extension exist', () => {
    const ctx = createBrowserContext({
        UIManager: {
            escapeHtml: (s) => String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;'),
            getFileTypeIcon: () => 'fas fa-file-video',
            getFileTileClass: () => 'tile-video',
            getFolderDisplayName: (folder) => folder.name,
            getFolderIconTileHtml: () => '<div class="icon-tile tile-folder"></div>',
            isSharedRoot: () => false,
            isSharedImport: () => false,
        },
    });
    loadScript(ctx, 'web/js/modules/file_system/file_list_view.js');

    const out = vm.runInContext(
        `(() => {
            const make = (item, isFolder = false) => {
                const el = FileListView._createGridItemElement(item, isFolder, {});
                return {
                    datasetFlag: el.dataset.hasVideoPreview || null,
                    attr: el.getAttribute('data-has-video-preview'),
                    html: el.innerHTML,
                };
            };
            return {
                withPreview: make({ id: 1, name: 'Movie.MP4', preview_msg_id: 501 }),
                zeroPreview: make({ id: 2, name: 'clip.mp4', preview_msg_id: 0 }),
                nullPreview: make({ id: 3, name: 'clip.mp4', preview_msg_id: null }),
                undefinedPreview: make({ id: 4, name: 'clip.mp4' }),
                imageWithPreview: make({ id: 5, name: 'cover.jpg', preview_msg_id: 600 }),
                folderWithPreview: make({ id: 6, name: 'folder.mp4', preview_msg_id: 700 }, true),
                nonPreviewVideo: make({ id: 7, name: 'README' }),
            };
        })()`,
        ctx
    );
    assert.equal(out.withPreview.datasetFlag, '1');
    assert.equal(out.withPreview.attr, '1');
    assert.ok(out.withPreview.html.includes('<img class="grid-video-preview-img hidden" draggable="false" />'));

    for (const key of [
        'zeroPreview',
        'nullPreview',
        'undefinedPreview',
        'imageWithPreview',
        'folderWithPreview',
        'nonPreviewVideo',
    ]) {
        assert.equal(out[key].datasetFlag, null, key);
        assert.equal(out[key].attr, null, key);
        assert.equal(out[key].html.includes('grid-video-preview-img'), false, key);
    }
});

test('Grid hover preview debounces 180ms, switches cleanly, and resets image state on stop/error', () => {
    const timers = [];
    let nextTimerId = 1;
    const apiState = { info: { port: 4321, token: 'tok' }, infoCalls: 0, rejectInfo: false };
    const ApiService = {
        getVideoPreviewUrl(mapId) {
            if (!apiState.info) return null;
            return `http://127.0.0.1:${apiState.info.port}/preview/video/${mapId}?token=${encodeURIComponent(apiState.info.token)}`;
        },
        async getMediaServerInfo() {
            apiState.infoCalls += 1;
            if (apiState.rejectInfo) throw new Error('media server unavailable');
            apiState.info = { port: 5555, token: 'tok' };
            return apiState.info;
        },
    };
    const ctx = createBrowserContext({
        ApiService,
        setTimeout: (fn, ms) => {
            const entry = { id: nextTimerId++, fn, ms, cleared: false, ran: false };
            timers.push(entry);
            return entry.id;
        },
        clearTimeout: (id) => {
            const entry = timers.find((t) => t.id === id);
            if (entry) entry.cleared = true;
        },
    });
    loadScript(ctx, 'web/js/modules/file_system/file_list_view.js');
    const fileListView = vm.runInContext('FileListView', ctx);

    const makeItem = (id) => {
        const itemEl = ctx._makeElement('div');
        const previewImg = ctx._makeElement('img');
        previewImg.classList.add('hidden');
        const removedAttrs = [];
        previewImg.removeAttribute = (name) => {
            removedAttrs.push(name);
            if (name === 'src') delete previewImg.src;
        };
        itemEl.querySelector = (selector) =>
            selector === '.grid-video-preview-img' ? previewImg : null;
        return { itemEl, previewImg, removedAttrs, item: { id, name: `clip-${id}.mp4` } };
    };
    const runPendingTimers = () => {
        for (const entry of timers.filter((t) => !t.cleared && !t.ran)) {
            entry.ran = true;
            entry.fn();
        }
    };

    const first = makeItem(7);
    fileListView._startGridVideoPreview(first.itemEl, first.item);
    assert.equal(timers.length, 1);
    assert.equal(timers[0].ms, 180);
    assert.equal(fileListView.GRID_PREVIEW_HOVER_DELAY_MS, 180);
    assert.equal(fileListView._hoverPreviewActiveEl, first.itemEl);
    assert.equal(first.previewImg.src, undefined);
    assert.equal(timers[0].ran, false);

    runPendingTimers();
    assert.equal(
        first.previewImg.src,
        'http://127.0.0.1:4321/preview/video/7?token=tok'
    );
    assert.equal(typeof first.previewImg.onload, 'function');
    assert.equal(typeof first.previewImg.onerror, 'function');
    first.previewImg.onload();
    assert.equal(first.previewImg.classList.contains('hidden'), false);
    assert.equal(first.previewImg.classList.contains('is-playing'), true);

    // Switching hover target before debounce cancels the old timer and resets old image.
    const second = makeItem(8);
    fileListView._startGridVideoPreview(second.itemEl, second.item);
    assert.equal(timers.length, 2);
    const third = makeItem(9);
    fileListView._startGridVideoPreview(third.itemEl, third.item);
    assert.equal(timers.length, 3);
    assert.equal(timers[1].cleared, true);
    assert.equal(second.previewImg.onload, null);
    assert.ok(second.removedAttrs.includes('src'));
    assert.equal(fileListView._hoverPreviewActiveEl, third.itemEl);
    runPendingTimers();
    assert.equal(third.previewImg.src, 'http://127.0.0.1:4321/preview/video/9?token=tok');
    assert.equal(second.previewImg.src, undefined);

    // Stopping the active card resets handlers/classes/src; stopping before timer fires cancels timer.
    fileListView._stopGridVideoPreview(third.itemEl);
    assert.equal(fileListView._hoverPreviewActiveEl, null);
    assert.equal(third.previewImg.onload, null);
    assert.equal(third.previewImg.onerror, null);
    assert.equal(third.previewImg.classList.contains('hidden'), true);
    assert.equal(third.previewImg.classList.contains('is-playing'), false);
    assert.equal(third.previewImg.src, undefined);

    const fourth = makeItem(10);
    fileListView._startGridVideoPreview(fourth.itemEl, fourth.item);
    const pendingTimer = timers[timers.length - 1];
    assert.equal(pendingTimer.cleared, false);
    fileListView._stopGridVideoPreview(fourth.itemEl);
    assert.equal(pendingTimer.cleared, true);
    assert.equal(fileListView._hoverPreviewTimer, null);
    runPendingTimers();
    assert.equal(fourth.previewImg.src, undefined);

    // Preview image error hides the overlay and clears its handlers/src.
    const fifth = makeItem(11);
    fileListView._startGridVideoPreview(fifth.itemEl, fifth.item);
    runPendingTimers();
    assert.equal(fifth.previewImg.src, 'http://127.0.0.1:4321/preview/video/11?token=tok');
    fifth.previewImg.onerror();
    assert.equal(fifth.previewImg.onload, null);
    assert.equal(fifth.previewImg.onerror, null);
    assert.equal(fifth.previewImg.classList.contains('hidden'), true);
    assert.equal(fifth.previewImg.classList.contains('is-playing'), false);
    assert.equal(fifth.previewImg.src, undefined);
});

test('Grid hover preview falls back to getMediaServerInfo and stops when media info is rejected', async () => {
    const timers = [];
    let nextTimerId = 1;
    const apiState = { info: null, infoCalls: 0, rejectInfo: false };
    const ApiService = {
        getVideoPreviewUrl(mapId) {
            if (!apiState.info) return null;
            return `http://127.0.0.1:${apiState.info.port}/preview/video/${mapId}?token=${encodeURIComponent(apiState.info.token)}`;
        },
        async getMediaServerInfo() {
            apiState.infoCalls += 1;
            if (apiState.rejectInfo) throw new Error('media server unavailable');
            apiState.info = { port: 5555, token: 'a b/c' };
            return apiState.info;
        },
    };
    const ctx = createBrowserContext({
        ApiService,
        setTimeout: (fn, ms) => {
            const entry = { id: nextTimerId++, fn, ms, cleared: false, ran: false };
            timers.push(entry);
            return entry.id;
        },
        clearTimeout: (id) => {
            const entry = timers.find((t) => t.id === id);
            if (entry) entry.cleared = true;
        },
    });
    loadScript(ctx, 'web/js/modules/file_system/file_list_view.js');
    const fileListView = vm.runInContext('FileListView', ctx);

    const makeItem = (id) => {
        const itemEl = ctx._makeElement('div');
        const previewImg = ctx._makeElement('img');
        previewImg.classList.add('hidden');
        previewImg.removeAttribute = (name) => {
            if (name === 'src') delete previewImg.src;
        };
        itemEl.querySelector = (selector) =>
            selector === '.grid-video-preview-img' ? previewImg : null;
        return { itemEl, previewImg, item: { id, name: `clip-${id}.mp4` } };
    };
    const runPendingTimers = () => {
        for (const entry of timers.filter((t) => !t.cleared && !t.ran)) {
            entry.ran = true;
            entry.fn();
        }
    };
    const flushMicrotasks = () => new Promise((resolve) => setImmediate(resolve));

    apiState.info = null;
    const first = makeItem(21);
    fileListView._startGridVideoPreview(first.itemEl, first.item);
    runPendingTimers();
    await flushMicrotasks();
    assert.equal(apiState.infoCalls, 1);
    assert.equal(
        first.previewImg.src,
        'http://127.0.0.1:5555/preview/video/21?token=a%20b%2Fc'
    );
    fileListView._stopGridVideoPreview(first.itemEl);

    apiState.info = null;
    apiState.rejectInfo = true;
    const second = makeItem(22);
    fileListView._startGridVideoPreview(second.itemEl, second.item);
    runPendingTimers();
    await flushMicrotasks();
    assert.equal(apiState.infoCalls, 2);
    assert.equal(fileListView._hoverPreviewActiveEl, null);
    assert.equal(second.previewImg.src, undefined);
    assert.equal(second.previewImg.classList.contains('hidden'), true);
});

test('Grid hover preview activates immediately for cached images (complete && naturalWidth > 0)', () => {
    const timers = [];
    let nextTimerId = 1;
    const ApiService = {
        getVideoPreviewUrl(id) {
            return `http://127.0.0.1:4321/preview/video/${id}?token=tok`;
        },
    };
    const ctx = createBrowserContext({
        ApiService,
        setTimeout: (fn, ms) => {
            const entry = { id: nextTimerId++, fn, ms, cleared: false, ran: false };
            timers.push(entry);
            return entry.id;
        },
        clearTimeout: (id) => {
            const entry = timers.find((t) => t.id === id);
            if (entry) entry.cleared = true;
        },
    });
    loadScript(ctx, 'web/js/modules/file_system/file_list_view.js');
    const fileListView = vm.runInContext('FileListView', ctx);

    const itemEl = ctx._makeElement('div');
    const previewImg = ctx._makeElement('img');
    previewImg.classList.add('hidden');
    previewImg.complete = true;
    previewImg.naturalWidth = 320;
    previewImg.removeAttribute = (name) => {
        if (name === 'src') delete previewImg.src;
    };
    itemEl.querySelector = (selector) =>
        selector === '.grid-video-preview-img' ? previewImg : null;

    fileListView._startGridVideoPreview(itemEl, { id: 55, name: 'clip-55.mp4' });
    for (const entry of timers.filter((t) => !t.cleared && !t.ran)) {
        entry.ran = true;
        entry.fn();
    }
    assert.equal(previewImg.src, 'http://127.0.0.1:4321/preview/video/55?token=tok');
    assert.equal(previewImg.classList.contains('hidden'), false);
    assert.equal(previewImg.classList.contains('is-playing'), true);
});

test('Context menu shows refresh-video-thumb only for single non-shared video files', () => {
    const UIManager = {
        escapeHtml: (s) => String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;'),
        isInsideSharedZone: () => false,
    };
    const AppState = {
        selectedItems: [],
        currentFolderId: 1,
        folderMap: new Map(),
    };
    const ctx = createBrowserContext({ UIManager, AppState });
    loadScript(ctx, 'web/js/modules/file_system/file_list_view.js');
    loadScript(ctx, 'web/js/modules/file_system/file_list_controller.js');

    const buildMenu = (itemData, itemType, selected, isSharedZone = false) => {
        ctx.AppState.selectedItems = selected;
        return vm.runInContext(
            `(() => {
                const menu = FileListHandler._buildItemContextMenu(${JSON.stringify(itemData)}, ${JSON.stringify(itemType)}, ${JSON.stringify(Boolean(isSharedZone))});
                return menu;
            })()`,
            ctx
        );
    };
    const idsOf = (itemData, itemType, selected, isSharedZone = false) =>
        buildMenu(itemData, itemType, selected, isSharedZone)
            .filter((entry) => entry && entry.id)
            .map((entry) => entry.id);

    const video = { id: 10, name: 'clip.MP4', parent_id: 1 };
    const selectedVideo = [{ ...video, type: 'file' }];
    const menu = buildMenu(video, 'file', selectedVideo);
    const refreshEntry = menu.find((entry) => entry.id === 'refresh-video-thumb');
    assert.ok(refreshEntry);
    assert.equal(refreshEntry.label, 'menu.refresh_video_thumb');
    assert.equal(refreshEntry.icon, 'fas fa-camera-rotate');

    // Clicking the refresh item delegates to ActionController with the item data.
    const clicked = vm.runInContext(
        `(() => {
            const calls = [];
            globalThis.ActionController = {
                handleRefreshVideoThumbnail: (item) => calls.push(item.id),
            };
            FileListHandler._buildItemContextMenu({ id: 10, name: 'clip.MP4', parent_id: 1 }, 'file', false)
                .find((entry) => entry.id === 'refresh-video-thumb')
                .onClick();
            return calls;
        })()`,
        ctx
    );
    assert.deepEqual([...clicked], [10]);

    // Multi-selection hides the single-item refresh entry.
    assert.equal(
        idsOf(video, 'file', [{ ...video, type: 'file' }, { id: 11, name: 'photo.jpg', type: 'file' }]).includes(
            'refresh-video-thumb'
        ),
        false
    );
    // Non-video files, folders, and shared zone/parent-shared items hide it.
    const image = { id: 12, name: 'photo.JPG', parent_id: 1 };
    assert.equal(idsOf(image, 'file', [{ ...image, type: 'file' }]).includes('refresh-video-thumb'), false);
    const folder = { id: 13, name: 'folder.mp4', parent_id: 1 };
    assert.equal(idsOf(folder, 'folder', [{ ...folder, type: 'folder' }]).includes('refresh-video-thumb'), false);
    assert.equal(idsOf(video, 'file', selectedVideo, true).includes('refresh-video-thumb'), false);
    ctx.UIManager.isInsideSharedZone = () => true;
    assert.equal(idsOf(video, 'file', selectedVideo).includes('refresh-video-thumb'), false);
    ctx.UIManager.isInsideSharedZone = () => false;

    // Uppercase/other video extensions are still eligible.
    const mkv = { id: 14, name: 'clip.MKV', parent_id: 1 };
    assert.ok(idsOf(mkv, 'file', [{ ...mkv, type: 'file' }]).includes('refresh-video-thumb'));
});
