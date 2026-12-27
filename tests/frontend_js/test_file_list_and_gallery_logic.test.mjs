import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import { REPO_ROOT, createBrowserContext, loadScript } from './helpers.mjs';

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
    assert.equal(out.withPreview.html.includes('grid-video-preview-img'), false);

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

test('Grid hover preview debounces 450ms, displays centered overlay, switches cleanly, and guards late onload', () => {
    const timers = [];
    let nextTimerId = 1;
    const apiState = { info: { port: 4321, token: 'tok' }, infoCalls: 0, rejectInfo: false };
    const ApiService = {
        getVideoPreviewUrl(mapId, version = null) {
            if (!apiState.info) return null;
            const base = `http://127.0.0.1:${apiState.info.port}/preview/video/${mapId}?token=${encodeURIComponent(apiState.info.token)}`;
            return version !== null && version !== undefined && version !== ''
                ? `${base}&v=${encodeURIComponent(String(version))}`
                : base;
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
    const overlay = ctx._makeElement('div');
    overlay.classList.add('hidden');
    const thumbImg = ctx._makeElement('img');
    thumbImg.classList.add('hidden');
    const mediaImg = ctx._makeElement('img');
    mediaImg.classList.add('hidden');
    const captionEl = ctx._makeElement('div');
    for (const img of [thumbImg, mediaImg]) {
        img.removeAttribute = (name) => {
            if (name === 'src') delete img.src;
        };
    }
    const origGetById = ctx.document.getElementById;
    ctx.document.getElementById = (id) => {
        if (id === 'grid-hover-preview-overlay') return overlay;
        if (id === 'grid-hover-preview-thumb') return thumbImg;
        if (id === 'grid-hover-preview-media') return mediaImg;
        if (id === 'grid-hover-preview-caption') return captionEl;
        return origGetById ? origGetById(id) : null;
    };

    loadScript(ctx, 'web/js/modules/file_system/file_list_view.js');
    const fileListView = vm.runInContext('FileListView', ctx);

    const makeItem = (id, name = `clip-${id}.mp4`, preview_msg_id = 500 + id) => {
        const itemEl = ctx._makeElement('div');
        const cardThumb = ctx._makeElement('img');
        cardThumb.src = `http://127.0.0.1:4321/thumb/${id}?token=tok`;
        itemEl.querySelector = (selector) => (selector === '.grid-thumb-img' ? cardThumb : null);
        return { itemEl, cardThumb, item: { id, name, preview_msg_id } };
    };
    const runPendingTimers = () => {
        for (const entry of timers.filter((t) => !t.cleared && !t.ran)) {
            entry.ran = true;
            entry.fn();
        }
    };

    const first = makeItem(7, 'clip-7.mp4', 901);
    fileListView._startGridVideoPreview(first.itemEl, first.item);
    assert.equal(timers.length, 1);
    assert.equal(timers[0].ms, 450);
    assert.equal(fileListView.GRID_PREVIEW_HOVER_DELAY_MS, 450);
    assert.equal(fileListView._hoverPreviewActiveEl, first.itemEl);
    assert.equal(mediaImg.src, undefined);

    runPendingTimers();
    assert.equal(mediaImg.src, 'http://127.0.0.1:4321/preview/video/7?token=tok&v=901');
    assert.equal(overlay.classList.contains('hidden'), false);
    assert.equal(captionEl.textContent, 'clip-7.mp4');
    const staleOnload = mediaImg.onload;
    mediaImg.onload();
    assert.equal(mediaImg.classList.contains('hidden'), false);
    assert.equal(thumbImg.classList.contains('hidden'), true);

    // Switching hover target before debounce cancels the old timer.
    const second = makeItem(8, 'clip-8.mp4', 902);
    fileListView._startGridVideoPreview(second.itemEl, second.item);
    const third = makeItem(9, 'photo-9.jpg', null);
    fileListView._startGridVideoPreview(third.itemEl, third.item);
    assert.equal(timers[1].cleared, true);
    runPendingTimers();
    // Image file displays static thumb in centered overlay without requesting video preview.
    assert.equal(thumbImg.src, 'http://127.0.0.1:4321/thumb/9?token=tok');
    assert.equal(mediaImg.src, undefined);
    assert.equal(captionEl.textContent, 'photo-9.jpg');

    // Late onload from old card must NOT reopen/overwrite active overlay.
    staleOnload();
    assert.equal(mediaImg.src, undefined);
    assert.equal(thumbImg.src, 'http://127.0.0.1:4321/thumb/9?token=tok');

    // Stopping hides overlay and clears images.
    fileListView._stopGridVideoPreview(third.itemEl);
    assert.equal(fileListView._hoverPreviewActiveEl, null);
    assert.equal(overlay.classList.contains('hidden'), true);
    assert.equal(thumbImg.src, undefined);
    assert.equal(mediaImg.src, undefined);

    // Video preview error falls back cleanly to static thumb.
    const fifth = makeItem(11, 'clip-11.mp4', 911);
    fileListView._startGridVideoPreview(fifth.itemEl, fifth.item);
    runPendingTimers();
    mediaImg.onerror();
    assert.equal(mediaImg.src, undefined);
    assert.equal(overlay.classList.contains('hidden'), false);
    assert.equal(thumbImg.src, 'http://127.0.0.1:4321/thumb/11?token=tok');
});

test('Grid hover preview falls back to getMediaServerInfo and stops when media info is rejected', async () => {
    const timers = [];
    let nextTimerId = 1;
    const apiState = { info: null, infoCalls: 0, rejectInfo: false };
    const ApiService = {
        getVideoPreviewUrl(mapId, version = null) {
            if (!apiState.info) return null;
            const base = `http://127.0.0.1:${apiState.info.port}/preview/video/${mapId}?token=${encodeURIComponent(apiState.info.token)}`;
            return version !== null && version !== undefined && version !== ''
                ? `${base}&v=${encodeURIComponent(String(version))}`
                : base;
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
    const overlay = ctx._makeElement('div');
    overlay.classList.add('hidden');
    const thumbImg = ctx._makeElement('img');
    const mediaImg = ctx._makeElement('img');
    const captionEl = ctx._makeElement('div');
    for (const img of [thumbImg, mediaImg]) {
        img.classList.add('hidden');
        img.removeAttribute = (name) => {
            if (name === 'src') delete img.src;
        };
    }
    const origGetById = ctx.document.getElementById;
    ctx.document.getElementById = (id) => {
        if (id === 'grid-hover-preview-overlay') return overlay;
        if (id === 'grid-hover-preview-thumb') return thumbImg;
        if (id === 'grid-hover-preview-media') return mediaImg;
        if (id === 'grid-hover-preview-caption') return captionEl;
        return origGetById ? origGetById(id) : null;
    };

    loadScript(ctx, 'web/js/modules/file_system/file_list_view.js');
    const fileListView = vm.runInContext('FileListView', ctx);

    const makeItem = (id) => {
        const itemEl = ctx._makeElement('div');
        itemEl.querySelector = () => null;
        return { itemEl, item: { id, name: `clip-${id}.mp4`, preview_msg_id: 700 + id } };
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
        mediaImg.src,
        'http://127.0.0.1:5555/preview/video/21?token=a%20b%2Fc&v=721'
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
    assert.equal(mediaImg.src, undefined);
    assert.equal(overlay.classList.contains('hidden'), true);
});

test('Grid hover preview activates immediately for cached Animated WebP (complete && naturalWidth > 0)', () => {
    const timers = [];
    let nextTimerId = 1;
    const ApiService = {
        getVideoPreviewUrl(id, version = null) {
            const base = `http://127.0.0.1:4321/preview/video/${id}?token=tok`;
            return version ? `${base}&v=${version}` : base;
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
    const overlay = ctx._makeElement('div');
    overlay.classList.add('hidden');
    const thumbImg = ctx._makeElement('img');
    const mediaImg = ctx._makeElement('img');
    const captionEl = ctx._makeElement('div');
    mediaImg.complete = true;
    mediaImg.naturalWidth = 480;
    for (const img of [thumbImg, mediaImg]) {
        img.classList.add('hidden');
        img.removeAttribute = (name) => {
            if (name === 'src') delete img.src;
        };
    }
    const origGetById = ctx.document.getElementById;
    ctx.document.getElementById = (id) => {
        if (id === 'grid-hover-preview-overlay') return overlay;
        if (id === 'grid-hover-preview-thumb') return thumbImg;
        if (id === 'grid-hover-preview-media') return mediaImg;
        if (id === 'grid-hover-preview-caption') return captionEl;
        return origGetById ? origGetById(id) : null;
    };

    loadScript(ctx, 'web/js/modules/file_system/file_list_view.js');
    const fileListView = vm.runInContext('FileListView', ctx);

    const itemEl = ctx._makeElement('div');
    itemEl.querySelector = () => null;
    fileListView._startGridVideoPreview(itemEl, { id: 55, name: 'clip-55.mp4', preview_msg_id: 88 });
    for (const entry of timers.filter((t) => !t.cleared && !t.ran)) {
        entry.ran = true;
        entry.fn();
    }
    assert.equal(mediaImg.src, 'http://127.0.0.1:4321/preview/video/55?token=tok&v=88');
    assert.equal(mediaImg.classList.contains('hidden'), false);
    assert.equal(overlay.classList.contains('hidden'), false);
});

test('SettingsHandler resolves per-path, auto-media-grid, and global view modes cleanly', () => {
    const saved = [];
    const AppState = {
        viewMode: 'list',
        viewModeScope: 'per_path',
        globalViewMode: 'list',
        accountScope: 'acc1',
        currentFolderId: 10,
        isSearching: false,
        folderViewModes: {},
    };
    const ctx = createBrowserContext({
        AppState,
        tdrive_bridge: {
            save_setting: (k, v) => saved.push([k, v]),
        },
        FileListHandler: { sortAndRender: () => {} },
    });
    loadScript(ctx, 'web/js/modules/file_system/file_list_view.js');
    loadScript(ctx, 'web/js/modules/settings/settings_transfer_tab.js');
    loadScript(ctx, 'web/js/modules/settings/settings_ingest_tab.js');
    loadScript(ctx, 'web/js/modules/settings/settings_handler.js');
    const SH = vm.runInContext('SettingsHandler', ctx);

    assert.equal(SH.isMediaOnlyFolderContents({ files: [], folders: [{ id: 2 }] }), false);
    assert.equal(SH.isMediaOnlyFolderContents({ files: [{ name: 'a.jpg' }, { name: 'b.mp4' }], folders: [{ id: 2 }] }), true);
    assert.equal(SH.isMediaOnlyFolderContents({ files: [{ name: 'a.jpg' }, { name: 'notes.pdf' }], folders: [] }), false);

    // Unremembered media-only folder defaults to grid in per_path mode.
    assert.equal(SH.resolveViewModeForFolder(10, { files: [{ name: 'a.png' }], folders: [] }, AppState), 'grid');
    // Empty or subfolder-only folder defaults to list.
    assert.equal(SH.resolveViewModeForFolder(11, { files: [], folders: [{ id: 9 }] }, AppState), 'list');

    // Manual override beats auto-media-grid.
    AppState.viewMode = 'grid';
    SH.toggleActiveViewMode(AppState);
    assert.equal(AppState.folderViewModes.acc1['10'], 'list');
    assert.equal(SH.resolveViewModeForFolder(10, { files: [{ name: 'a.png' }], folders: [] }, AppState), 'list');

    // Global mode strictly ignores auto-media-grid while preserving saved folderViewModes.
    AppState.viewModeScope = 'global';
    AppState.globalViewMode = 'list';
    assert.equal(SH.resolveViewModeForFolder(12, { files: [{ name: 'movie.mp4' }], folders: [] }, AppState), 'list');
    assert.equal(AppState.folderViewModes.acc1['10'], 'list');
    assert.ok(saved.some(([k]) => k === 'folderViewModes'));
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

test('FileListHandler.updateItemThumbnail caches URL and updates grid/list slots', () => {
    const ctx = createBrowserContext({
        AppState: { currentThumbnails: undefined },
    });
    loadScript(ctx, 'web/js/modules/file_system/file_list_controller.js');

    const gridImg = ctx._makeElement('img');
    gridImg.classList.add('hidden');
    const gridIcon = ctx._makeElement('i');
    const listImg = ctx._makeElement('img');
    listImg.classList.add('hidden');
    const listIcon = ctx._makeElement('i');
    const slots = {
        '.grid-thumb-img': gridImg,
        '.grid-thumb-icon': gridIcon,
        '.list-thumb-img': listImg,
        '.list-thumb-icon': listIcon,
    };
    const itemEl = ctx._makeElement('div');
    itemEl.querySelector = (selector) => slots[selector] ?? null;
    ctx.document.querySelector = (selector) =>
        selector === '.file-item[data-type="file"][data-id="7"]' ? itemEl : null;

    const url = 'http://127.0.0.1:5555/thumb/7?token=t&v=123';
    vm.runInContext(`FileListHandler.updateItemThumbnail(7, ${JSON.stringify(url)});`, ctx);

    assert.equal(ctx.AppState.currentThumbnails[7], url);
    assert.equal(gridImg.src, url);
    assert.equal(gridImg.loading, 'lazy');
    assert.equal(gridImg.classList.contains('hidden'), false);
    assert.equal(gridIcon.classList.contains('hidden'), true);
    assert.equal(listImg.src, url);
    assert.equal(listImg.classList.contains('hidden'), false);
    assert.equal(listIcon.classList.contains('hidden'), true);

    vm.runInContext(`FileListHandler.updateItemThumbnail(8, 'data:image/jpeg;base64,abc');`, ctx);
    assert.equal(ctx.AppState.currentThumbnails[7], url);
    assert.equal(ctx.AppState.currentThumbnails[8], 'data:image/jpeg;base64,abc');
    assert.equal(Object.keys(ctx.AppState.currentThumbnails).length, 2);

    vm.runInContext(
        `FileListHandler.updateItemThumbnail(null, 'http://bad');
         FileListHandler.updateItemThumbnail(undefined, 'http://bad');
         FileListHandler.updateItemThumbnail(7, '');
         FileListHandler.updateItemThumbnail(7, null);`,
        ctx
    );
    assert.equal(Object.keys(ctx.AppState.currentThumbnails).length, 2);
    assert.equal(ctx.AppState.currentThumbnails[7], url);
    assert.equal(gridImg.src, url);
});

test('ActionController.handleRefreshVideoThumbnail updates cache and hero DOM with duplicate and failure guards', async () => {
    const setup = ({ mapId = '42', heroImgPresent = true, refreshImpl = null } = {}) => {
        const calls = [];
        const toasts = [];
        const backendErrors = [];
        const updatedItems = [];
        const apiService = {
            refreshVideoThumbnail: (id) => {
                calls.push(id);
                if (refreshImpl) return refreshImpl(id, calls.length);
                return Promise.resolve({
                    success: true,
                    thumb_url: `http://127.0.0.1:5555/thumb/${id}?token=t&v=2`,
                });
            },
        };
        const uiManager = { handleBackendError: (err) => backendErrors.push(err) };
        const ctx = createBrowserContext({
            console: { error() {}, log() {}, warn() {} },
            ApiService: apiService,
            UIManager: {
                escapeHtml: (s) => String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;'),
            },
            AppState: { currentThumbnails: {} },
            ToastManager: { show: (message, options) => toasts.push({ message, options }) },
            FileListHandler: { updateItemThumbnail: (id, url) => updatedItems.push([id, url]) },
        });
        loadScript(ctx, 'web/js/modules/file_system/action_controller.js');
        const controller = vm.runInContext('ActionController', ctx);
        controller._apiService = apiService;
        controller._uiManager = uiManager;
        const heroVisual = ctx.document._registerElement('details-hero-visual');
        heroVisual.dataset.mapId = String(mapId);
        let heroImg = null;
        if (heroImgPresent) {
            heroImg = ctx._makeElement('img');
            heroImg.src = 'http://old-thumb';
            heroImg.classList.add('hidden');
            ctx.document._registerElement('details-hero-thumb-img', heroImg);
        }
        return { ctx, calls, toasts, backendErrors, updatedItems, heroVisual, heroImg };
    };

    // Happy path updates the thumbnail cache and an existing matching hero image.
    let h = setup();
    let result = await vm.runInContext(
        `ActionController.handleRefreshVideoThumbnail({ id: 42, type: 'file', name: 'clip.mp4' })`,
        h.ctx
    );
    assert.equal(result.success, true);
    assert.deepEqual([...h.calls], [42]);
    assert.equal(h.toasts.length, 2);
    assert.equal(h.toasts[0].message, 'files.refreshing_video_thumb');
    assert.equal(h.toasts[0].options.type, 'info');
    assert.equal(h.toasts[1].message, 'files.refresh_video_thumb_success');
    assert.equal(h.toasts[1].options.type, 'success');
    assert.equal(h.updatedItems.length, 1);
    assert.deepEqual([...h.updatedItems[0]], [42, 'http://127.0.0.1:5555/thumb/42?token=t&v=2']);
    assert.equal(h.heroImg.src, 'http://127.0.0.1:5555/thumb/42?token=t&v=2');
    assert.equal(h.heroImg.classList.contains('hidden'), false);
    assert.equal(h.heroVisual.innerHTML, '');

    // Missing hero image falls back to injecting markup inside the hero visual container.
    h = setup({ heroImgPresent: false });
    await vm.runInContext(
        `ActionController.handleRefreshVideoThumbnail({ id: 42, type: 'file', name: 'clip.mp4' })`,
        h.ctx
    );
    assert.equal(
        h.heroVisual.innerHTML,
        '<img id="details-hero-thumb-img" src="http://127.0.0.1:5555/thumb/42?token=t&amp;v=2" class="details-hero-thumb">'
    );

    // Mismatched details modal mapId skips hero DOM mutation but still caches the new URL.
    h = setup({ mapId: '99' });
    await vm.runInContext(
        `ActionController.handleRefreshVideoThumbnail({ id: 42, type: 'file', name: 'clip.mp4' })`,
        h.ctx
    );
    assert.equal(h.heroImg.src, 'http://old-thumb');
    assert.equal(h.heroImg.classList.contains('hidden'), true);
    assert.equal(h.heroVisual.innerHTML, '');
    assert.equal(h.updatedItems.length, 1);

    // Duplicate clicks while a refresh is pending are ignored, and later calls proceed.
    let releaseFirst;
    const firstPending = new Promise((resolve) => {
        releaseFirst = resolve;
    });
    h = setup({
        refreshImpl: (id, n) => {
            if (n === 1) return firstPending;
            return Promise.resolve({
                success: true,
                thumb_url: `http://127.0.0.1:5555/thumb/${id}?token=t&v=3`,
            });
        },
    });
    const firstPromise = vm.runInContext(
        `ActionController.handleRefreshVideoThumbnail({ id: 7, type: 'file' })`,
        h.ctx
    );
    const duplicateResult = await vm.runInContext(
        `ActionController.handleRefreshVideoThumbnail({ id: 7, type: 'file' })`,
        h.ctx
    );
    assert.equal(duplicateResult, null);
    assert.deepEqual([...h.calls], [7]);
    releaseFirst({
        success: true,
        thumb_url: 'http://127.0.0.1:5555/thumb/7?token=t&v=2',
    });
    await firstPromise;
    assert.equal(vm.runInContext('ActionController._refreshingThumbIds.has(7)', h.ctx), false);
    const retryResult = await vm.runInContext(
        `ActionController.handleRefreshVideoThumbnail({ id: 7, type: 'file' })`,
        h.ctx
    );
    assert.equal(retryResult.success, true);
    assert.deepEqual([...h.calls], [7, 7]);

    // Unsuccessful backend results invoke handleBackendError and clear the in-flight guard.
    h = setup({
        refreshImpl: () => Promise.resolve({ success: false, error_code: 'CONNECTION_FAILED' }),
    });
    const failureResult = await vm.runInContext(
        `ActionController.handleRefreshVideoThumbnail({ id: 9, type: 'file' })`,
        h.ctx
    );
    assert.equal(failureResult.success, false);
    assert.equal(failureResult.error_code, 'CONNECTION_FAILED');
    assert.equal(h.backendErrors.length, 1);
    assert.equal(h.backendErrors[0].error_code, 'CONNECTION_FAILED');
    assert.equal(h.updatedItems.length, 0);
    assert.equal(vm.runInContext('ActionController._refreshingThumbIds.size', h.ctx), 0);
    await vm.runInContext(`ActionController.handleRefreshVideoThumbnail({ id: 9, type: 'file' })`, h.ctx);
    assert.equal(h.calls.length, 2);

    // Rejected RPCs invoke handleBackendError and clear the in-flight guard.
    h = setup({
        refreshImpl: () => Promise.reject(new Error('network down')),
    });
    const rejectedResult = await vm.runInContext(
        `ActionController.handleRefreshVideoThumbnail({ id: 10, type: 'file' })`,
        h.ctx
    );
    assert.equal(rejectedResult, null);
    assert.equal(h.backendErrors.length, 1);
    assert.equal(h.backendErrors[0].message, 'dialog.err_backend');
    assert.equal(h.updatedItems.length, 0);
    assert.equal(vm.runInContext('ActionController._refreshingThumbIds.size', h.ctx), 0);
});

test('ActionView details refresh button locks and restores state around refresh', async () => {
    const makeModal = ({ refreshImpl = null, buttonConnected = true } = {}) => {
        const calls = [];
        const uiModals = { showAlert() {} };
        const ctx = createBrowserContext({
            __uiModals: uiModals,
            AppState: {
                selectedItems: [{ id: 42, type: 'file', name: 'clip.mp4', parent_id: 1, size: 1024 }],
                currentFolderId: 1,
                folderMap: new Map(),
                currentThumbnails: {},
            },
            UIManager: {
                escapeHtml: (s) => String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;'),
                getFileTypeIcon: () => 'fas fa-file-video',
                getFileTileClass: () => 'tile-video',
                isInsideSharedZone: () => false,
            },
            FileListView: {
                isVideoFile: (name) => /\.(mp4|mkv|webm|mov)$/i.test(String(name || '')),
            },
            ActionController: {
                handleRefreshVideoThumbnail: (item) => {
                    calls.push(item.id);
                    if (refreshImpl) return refreshImpl(item, calls.length);
                    return Promise.resolve({ success: true });
                },
            },
        });
        loadScript(ctx, 'web/js/modules/file_system/action_view.js');

        const iconEl = ctx._makeElement('i');
        const button = ctx._makeElement('button');
        button.isConnected = buttonConnected;
        button.querySelector = (selector) => (selector === 'i' ? iconEl : null);
        let clickHandler = null;
        button.addEventListener = (type, handler) => {
            if (type === 'click') clickHandler = handler;
        };
        ctx.document._registerElement('details-refresh-thumb-btn', button);
        ctx.document._registerElement('adv-details-spinner', ctx._makeElement('div'));
        vm.runInContext('ActionView.showDetailsModal(AppState, __uiModals)', ctx);

        return {
            calls,
            button,
            iconEl,
            click: () => {
                assert.equal(typeof clickHandler, 'function');
                return clickHandler();
            },
        };
    };

    // Pending refresh disables the button, spins the icon, and ignores concurrent clicks.
    let release;
    const pending = new Promise((resolve) => {
        release = resolve;
    });
    let modal = makeModal({
        refreshImpl: (item, n) => (n === 1 ? pending : Promise.resolve({ success: true })),
    });
    const clickPromise = modal.click();
    assert.equal(modal.button.disabled, true);
    assert.equal(modal.iconEl.classList.contains('fa-spin'), true);
    await modal.click();
    assert.deepEqual([...modal.calls], [42]);
    release({ success: true });
    await clickPromise;
    assert.equal(modal.button.disabled, false);
    assert.equal(modal.iconEl.classList.contains('fa-spin'), false);

    // Rejected refresh still restores the button state via the finally block.
    modal = makeModal({
        refreshImpl: () => Promise.reject(new Error('refresh failed')),
    });
    await assert.rejects(modal.click());
    assert.equal(modal.button.disabled, false);
    assert.equal(modal.iconEl.classList.contains('fa-spin'), false);

    // Detached buttons are not mutated after completion.
    modal = makeModal({
        refreshImpl: () => Promise.resolve({ success: true }),
        buttonConnected: false,
    });
    await modal.click();
    assert.equal(modal.button.disabled, true);
    assert.equal(modal.iconEl.classList.contains('fa-spin'), true);
});

test('All five frontend collators rebuild on i18n events without classic-script collisions', () => {
    const ctx = createBrowserContext({ i18n: { locale: 'zh-TW' } });
    const scripts = [
        'web/js/modules/file_system/file_list_controller.js',
        'web/js/modules/file_system/file_tree_view.js',
        'web/js/modules/file_system/action_view.js',
        'web/js/modules/gallery/gallery_handler.js',
        'web/js/modules/trash/trash_controller.js',
    ];
    for (const script of scripts) {
        loadScript(ctx, script);
    }

    const readLocales = () => vm.runInContext(
        `({
            fileList: _FILE_NAME_COLLATOR.resolvedOptions().locale,
            tree: _TREE_NAME_COLLATOR.resolvedOptions().locale,
            moveTree: _MOVE_TREE_COLLATOR.resolvedOptions().locale,
            gallery: _GALLERY_NAME_COLLATOR.resolvedOptions().locale,
            trash: _TRASH_COLLATOR.resolvedOptions().locale,
        })`,
        ctx
    );

    const expectedZh = new Intl.Collator('zh-TW').resolvedOptions().locale;
    const initial = readLocales();
    assert.equal(initial.fileList, expectedZh);
    assert.equal(initial.tree, expectedZh);
    assert.equal(initial.moveTree, expectedZh);
    assert.equal(initial.gallery, expectedZh);
    assert.equal(initial.trash, expectedZh);

    const changedListeners = ctx.document._listeners?.get('i18nChanged') || [];
    assert.equal(changedListeners.length, 5);
    ctx.i18n.locale = 'en-US';
    for (const listener of changedListeners) {
        listener({ detail: { locale: 'en-US' } });
    }

    const expectedEn = new Intl.Collator('en-US').resolvedOptions().locale;
    const afterChange = readLocales();
    assert.equal(afterChange.fileList, expectedEn);
    assert.equal(afterChange.tree, expectedEn);
    assert.equal(afterChange.moveTree, expectedEn);
    assert.equal(afterChange.gallery, expectedEn);
    assert.equal(afterChange.trash, expectedEn);

    // i18nInitialized with no detail falls back to window.i18n.locale.
    ctx.i18n.locale = 'ja-JP';
    const initListeners = ctx.document._listeners?.get('i18nInitialized') || [];
    assert.equal(initListeners.length, 5);
    for (const listener of initListeners) {
        listener({});
    }
    const expectedJa = new Intl.Collator('ja-JP').resolvedOptions().locale;
    const afterInit = readLocales();
    assert.equal(afterInit.fileList, expectedJa);
    assert.equal(afterInit.gallery, expectedJa);
    assert.equal(afterInit.trash, expectedJa);
});

test('SystemManager.refreshOnLanguageChange re-renders ingest tools with updated translations', () => {
    const translations = {
        'components.status_missing': 'MISSING_ZH',
        'components.vlc_name': 'VLC_ZH',
        'components.vlc_desc': 'VLC_DESC_ZH',
        'components.libreoffice_name': 'LIBRE_ZH',
        'components.libreoffice_desc': 'LIBRE_DESC_ZH',
        'components.ffmpeg_name': 'FFMPEG_ZH',
        'components.ffmpeg_desc': 'FFMPEG_DESC_ZH',
        'components.ytdlp_name': 'YTDLP_ZH',
        'components.ytdlp_desc': 'YTDLP_DESC_ZH',
        'components.deno_ready': 'DENO_READY_ZH',
        'components.deno_missing': 'DENO_MISSING_ZH',
        'components.btn_download': 'DOWNLOAD_ZH',
    };
    const ctx = createBrowserContext({
        t: (key) => translations[key] || key,
    });
    const componentsEl = ctx.document._registerElement('settings-components-list');
    const ingestEl = ctx.document._registerElement('settings-ingest-tools-list');

    loadScript(ctx, 'web/js/modules/system/component_controller.js');
    loadScript(ctx, 'web/js/modules/system/system_manager.js');

    vm.runInContext('SystemManager.refreshOnLanguageChange();', ctx);
    assert.match(componentsEl.innerHTML, /VLC_ZH/);
    assert.match(ingestEl.innerHTML, /YTDLP_ZH/);
    assert.match(ingestEl.innerHTML, /MISSING_ZH/);

    translations['components.status_missing'] = 'MISSING_EN';
    translations['components.vlc_name'] = 'VLC_EN';
    translations['components.ytdlp_name'] = 'YTDLP_EN';
    vm.runInContext('SystemManager.refreshOnLanguageChange();', ctx);
    assert.match(componentsEl.innerHTML, /VLC_EN/);
    assert.doesNotMatch(componentsEl.innerHTML, /VLC_ZH/);
    assert.match(ingestEl.innerHTML, /YTDLP_EN/);
    assert.match(ingestEl.innerHTML, /MISSING_EN/);
});

test('MSE capture hook propagates child iframe DRM abort to top frame and drops later chunks', () => {
    const pySource = fs.readFileSync(
        path.join(REPO_ROOT, 'core_app', 'presentation', 'native_ui', 'workspace', 'isolated_profile.py'),
        'utf-8'
    );
    const match = pySource.match(/_MSE_CAPTURE_HOOK_JS\s*=\s*"""([\s\S]*?)"""/);
    assert.ok(match, 'expected to extract _MSE_CAPTURE_HOOK_JS from isolated_profile.py');
    const hookSource = match[1];

    const topReceived = [];
    const childReceived = [];
    const topListeners = [];
    const childListeners = [];

    const topSandbox = {
        console,
        frames: [],
        __tdriveDrmDetected: false,
        addEventListener(type, fn) {
            if (type === 'message') topListeners.push(fn);
        },
        postMessage(data) {
            topReceived.push(data);
            for (const fn of [...topListeners]) fn({ data });
        },
    };
    topSandbox.window = topSandbox;
    topSandbox.top = topSandbox;

    const childSandbox = {
        console,
        frames: [],
        __tdriveDrmDetected: false,
        top: topSandbox,
        addEventListener(type, fn) {
            if (type === 'message') childListeners.push(fn);
        },
        postMessage(data) {
            childReceived.push(data);
            for (const fn of [...childListeners]) fn({ data });
        },
    };
    childSandbox.window = childSandbox;
    topSandbox.frames = [childSandbox];

    const topCtx = vm.createContext(topSandbox);
    const childCtx = vm.createContext(childSandbox);
    vm.runInContext(hookSource, topCtx);
    vm.runInContext(hookSource, childCtx);

    assert.equal(topSandbox.__tdriveMseSetEnabled(true), true);
    const lastChildBeforeAbort = childReceived[childReceived.length - 1];
    assert.equal(lastChildBeforeAbort.__tdriveMseControl, true);
    assert.equal(lastChildBeforeAbort.enabled, true);

    // Queue a chunk message in the top frame before DRM fires in the child.
    const buffer = vm.runInContext('new ArrayBuffer(8)', topCtx);
    topSandbox.postMessage({
        __tdriveMseChunk: true,
        trackId: 't_1',
        mime: 'video/mp4',
        buffer,
    });

    // Child DRM abort must propagate to window.top, set drmBlocked, clear queue, and broadcast.
    childSandbox.__tdriveMseAbortDrm();
    const lastChildAfterAbort = childReceived[childReceived.length - 1];
    assert.equal(lastChildAfterAbort.__tdriveMseControl, true);
    assert.equal(lastChildAfterAbort.drmBlocked, true);
    assert.equal(lastChildAfterAbort.enabled, false);

    const drained = JSON.parse(topSandbox.__tdriveMseDrain());
    assert.equal(drained.drm, true);
    assert.deepEqual(drained.chunks, []);

    // Chunks arriving after abort must be rejected.
    const laterBuffer = vm.runInContext('new ArrayBuffer(8)', topCtx);
    topSandbox.postMessage({
        __tdriveMseChunk: true,
        trackId: 't_2',
        mime: 'video/mp4',
        buffer: laterBuffer,
    });
    const drainedAfter = JSON.parse(topSandbox.__tdriveMseDrain());
    assert.equal(drainedAfter.drm, true);
    assert.deepEqual(drainedAfter.chunks, []);
});

test('FileListView._positionGridHoverPreview centers card on hovered grid item and clamps to container edges', () => {
    const ctx = createBrowserContext();
    const containerEl = {
        scrollLeft: 0,
        scrollTop: 100,
        clientWidth: 1000,
        clientHeight: 600,
        getBoundingClientRect: () => ({ left: 50, top: 80, width: 1000, height: 600 }),
    };
    const cardEl = ctx._makeElement('div');
    cardEl.offsetWidth = 380;
    cardEl.offsetHeight = 274;
    const origGetById = ctx.document.getElementById;
    ctx.document.getElementById = (id) => {
        if (id === 'file-list-container') return containerEl;
        return origGetById ? origGetById(id) : null;
    };

    loadScript(ctx, 'web/js/modules/file_system/file_list_view.js');
    const fileListView = vm.runInContext('FileListView', ctx);

    // Middle item: centered directly on item in scroll coordinates.
    const middleItem = {
        getBoundingClientRect: () => ({ left: 450, top: 280, width: 180, height: 140 }),
    };
    fileListView._positionGridHoverPreview(middleItem, { cardEl });
    assert.equal(cardEl.style.left, '490px');
    assert.equal(cardEl.style.top, '370px');

    // Top-left edge item: clamped to stay inside container with 12px padding.
    const edgeItem = {
        getBoundingClientRect: () => ({ left: 50, top: 80, width: 160, height: 120 }),
    };
    fileListView._positionGridHoverPreview(edgeItem, { cardEl });
    assert.equal(cardEl.style.left, '202px');
    assert.equal(cardEl.style.top, '249px');
});
