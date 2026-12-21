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
