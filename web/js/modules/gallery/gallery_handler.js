/**
 * @fileoverview Manages the full-screen image gallery with filmstrip and preloading.
 */
const _createGalleryCollator = (locale) => {
    const activeLocale = (typeof locale === 'string' && locale)
        || (typeof window !== 'undefined' && window.i18n && window.i18n.locale)
        || 'zh-TW';
    try {
        return new Intl.Collator(activeLocale, { numeric: true, sensitivity: 'base' });
    } catch (_e) {
        return new Intl.Collator(undefined, { numeric: true, sensitivity: 'base' });
    }
};
let _GALLERY_NAME_COLLATOR = _createGalleryCollator();
if (typeof document !== 'undefined' && typeof document.addEventListener === 'function') {
    const _refreshGalleryCollator = (ev) => {
        _GALLERY_NAME_COLLATOR = _createGalleryCollator(ev?.detail?.locale);
    };
    document.addEventListener('i18nInitialized', _refreshGalleryCollator);
    document.addEventListener('i18nChanged', _refreshGalleryCollator);
}

const GalleryHandler = {
    _initialized: false,
    modal: null,
    imageEl: null,
    filenameEl: null,
    closeBtn: null,
    prevBtn: null,
    nextBtn: null,
    spinner: null,
    filmstripEl: null,

    currentImages: [], // Array of file objects {id, name, ...}
    currentIndex: -1,
    _showReqSeq: 0,
    
    // Drag to scroll variables
    isDown: false,
    startX: 0,
    scrollLeft: 0,
    _filmstripObserver: null,

    init() {
        if (this._initialized) return;
        this.modal = document.getElementById('gallery-modal');
        if (!this.modal) return; // HTML not injected yet
        this._initialized = true;

        this.imageEl = document.getElementById('gallery-image');
        this.filenameEl = document.getElementById('gallery-filename');
        this.closeBtn = document.getElementById('gallery-close-btn');
        this.prevBtn = document.getElementById('gallery-prev-btn');
        this.nextBtn = document.getElementById('gallery-next-btn');
        this.spinner = document.getElementById('gallery-spinner');
        this.filmstripEl = document.getElementById('gallery-filmstrip');

        this.closeBtn.addEventListener('click', () => this.close());
        this.prevBtn.addEventListener('click', (e) => { e.stopPropagation(); this.nav(-1); });
        this.nextBtn.addEventListener('click', (e) => { e.stopPropagation(); this.nav(1); });
        
        // Toggle Fullscreen
        this.imageEl.addEventListener('click', (e) => {
            e.stopPropagation();
            this.modal.classList.toggle('fullscreen-mode');
        });

        // Drag to scroll logic for filmstrip
        this.filmstripEl.addEventListener('mousedown', (e) => {
            this.isDown = true;
            this.filmstripEl.classList.add('active'); // Optional: for cursor grabbing style if needed
            this.startX = e.pageX - this.filmstripEl.offsetLeft;
            this.scrollLeft = this.filmstripEl.scrollLeft;
        });
        
        this.filmstripEl.addEventListener('mouseleave', () => {
            this.isDown = false;
        });
        
        this.filmstripEl.addEventListener('mouseup', () => {
            this.isDown = false;
        });
        
        this.filmstripEl.addEventListener('mousemove', (e) => {
            if (!this.isDown) return;
            e.preventDefault();
            const x = e.pageX - this.filmstripEl.offsetLeft;
            const walk = (x - this.startX) * 2; // Scroll-fast
            this.filmstripEl.scrollLeft = this.scrollLeft - walk;
        });

        // Delegated click handler for filmstrip items
        this.filmstripEl.addEventListener('click', (e) => {
            const item = e.target.closest('.filmstrip-item');
            if (!item || item.dataset.index === undefined) return;
            e.stopPropagation();
            const idx = Number(item.dataset.index);
            if (!Number.isNaN(idx)) this.showImage(idx);
        });

        // Keyboard nav
        document.addEventListener('keydown', (e) => {
            if (this.modal.classList.contains('hidden')) return;
            if (e.key === 'Escape') {
                e.preventDefault();
                e.stopPropagation();
                e.stopImmediatePropagation();
                this.close();
            } else if (e.key === 'ArrowLeft') {
                e.preventDefault();
                e.stopPropagation();
                e.stopImmediatePropagation();
                this.nav(-1);
            } else if (e.key === 'ArrowRight') {
                e.preventDefault();
                e.stopPropagation();
                e.stopImmediatePropagation();
                this.nav(1);
            } else if (e.code === 'Space' || e.key === ' ') {
                e.preventDefault();
                e.stopPropagation();
                e.stopImmediatePropagation();
            }
        });
    },

    openGallery(startFileId) {
        if (!this.modal) this.init(); // Lazy init if needed
        
        // Filter images from current folder
        const imageExts = (typeof FileListView !== 'undefined' && Array.isArray(FileListView.PREVIEW_EXTENSIONS?.image))
            ? FileListView.PREVIEW_EXTENSIONS.image
            : ['jpg', 'jpeg', 'png', 'gif', 'webp', 'bmp', 'ico', 'tiff', 'tif', 'jfif'];
        let images = AppState.currentFolderContents.files.filter(f => {
            const ext = f.name.split('.').pop().toLowerCase();
            return imageExts.includes(ext);
        });

        if (images.length === 0) return;

        // Apply same sorting as file list
        const { key, order } = AppState.currentSort;
        images.sort((a, b) => {
            let valA, valB;
            switch (key) {
                case 'name':
                    return _GALLERY_NAME_COLLATOR.compare(a.name, b.name) * (order === 'asc' ? 1 : -1);
                case 'type':
                    // For gallery, we know they are all images, but extension might differ
                    valA = a.name.split('.').pop().toLowerCase();
                    valB = b.name.split('.').pop().toLowerCase();
                    return _GALLERY_NAME_COLLATOR.compare(valA, valB) * (order === 'asc' ? 1 : -1);
                case 'date':
                    valA = new Date(a.modif_date);
                    valB = new Date(b.modif_date);
                    break;
                case 'size':
                    valA = a.raw_size;
                    valB = b.raw_size;
                    break;
                default: return 0;
            }
            if (valA < valB) return order === 'asc' ? -1 : 1;
            if (valA > valB) return order === 'asc' ? 1 : -1;
            return _GALLERY_NAME_COLLATOR.compare(a.name, b.name);
        });

        this.currentImages = images;
        this.currentIndex = this.currentImages.findIndex(f => f.id === startFileId);
        if (this.currentIndex === -1) this.currentIndex = 0;

        this.renderFilmstrip();
        this.showImage(this.currentIndex);
        this.modal.classList.remove('hidden');
    },

    close() {
        this._showReqSeq += 1;
        if (typeof this._abortPendingImageLoad === 'function') {
            this._abortPendingImageLoad();
            this._abortPendingImageLoad = null;
        }
        if (this._filmstripObserver) {
            this._filmstripObserver.disconnect();
            this._filmstripObserver = null;
        }
        this.modal.classList.add('hidden');
        this.imageEl.src = '';
        if (this.filmstripEl) this.filmstripEl.innerHTML = '';
        this.currentImages = [];
    },

    _getImageMimeType(fileName) {
        const ext = (fileName && fileName.includes('.')) ? fileName.split('.').pop().toLowerCase() : '';
        if (ext === 'png') return 'image/png';
        if (ext === 'gif') return 'image/gif';
        if (ext === 'webp') return 'image/webp';
        return 'image/jpeg';
    },

    nav(direction) {
        let newIndex = this.currentIndex + direction;
        if (newIndex < 0) newIndex = this.currentImages.length - 1; // Loop
        if (newIndex >= this.currentImages.length) newIndex = 0; // Loop
        this.showImage(newIndex);
    },

    async showImage(index) {
        if (typeof this._abortPendingImageLoad === 'function') {
            this._abortPendingImageLoad();
            this._abortPendingImageLoad = null;
        }
        const reqSeq = ++this._showReqSeq;
        this.currentIndex = index;
        const file = this.currentImages[index];
        
        this.filenameEl.textContent = file.name;
        this.spinner.classList.remove('hidden');
        this.imageEl.classList.add('loading');
        
        // Update Filmstrip Highlight
        const thumbs = this.filmstripEl.querySelectorAll('.filmstrip-item');
        thumbs.forEach(t => t.classList.remove('active'));
        if (thumbs[index]) {
            thumbs[index].classList.add('active');
            thumbs[index].scrollIntoView({ behavior: 'smooth', block: 'nearest', inline: 'center' });
        }

        try {
            let previewUrl = null;
            if (
                typeof ApiService.getMediaServerInfo === 'function' &&
                typeof window !== 'undefined' &&
                window.tdrive_bridge &&
                typeof window.tdrive_bridge.get_media_server_info === 'function'
            ) {
                await ApiService.getMediaServerInfo();
                if (reqSeq !== this._showReqSeq || this.modal.classList.contains('hidden')) {
                    return;
                }
                previewUrl = typeof ApiService.getImagePreviewUrl === 'function'
                    ? ApiService.getImagePreviewUrl(file.id)
                    : null;
            }

            if (previewUrl) {
                const imgEl = this.imageEl;
                let loaded = false;
                if (imgEl.src === previewUrl && imgEl.complete && imgEl.naturalWidth > 0) {
                    loaded = true;
                } else {
                    if (imgEl.src === previewUrl) {
                        imgEl.src = '';
                    }
                    loaded = await new Promise((resolve) => {
                        let settled = false;
                        const finish = (ok) => {
                            if (settled) return;
                            settled = true;
                            imgEl.removeEventListener('load', onLoad);
                            imgEl.removeEventListener('error', onErr);
                            if (this._abortPendingImageLoad === abortFn) {
                                this._abortPendingImageLoad = null;
                            }
                            resolve(ok);
                        };
                        const onLoad = () => finish(true);
                        const onErr = () => finish(false);
                        const abortFn = () => finish(false);
                        this._abortPendingImageLoad = abortFn;
                        imgEl.addEventListener('load', onLoad, { once: true });
                        imgEl.addEventListener('error', onErr, { once: true });
                        imgEl.src = previewUrl;
                    });
                }
                if (reqSeq !== this._showReqSeq || this.modal.classList.contains('hidden')) {
                    return;
                }
                if (loaded) {
                    return;
                }
            }

            const result = await ApiService.getPreview(file.id);
            if (reqSeq !== this._showReqSeq || this.modal.classList.contains('hidden')) {
                return;
            }
            if (result.success && result.preview) {
                const mimeType = this._getImageMimeType(file.name);
                this.imageEl.src = `data:${mimeType};base64,${result.preview}`;
            } else {
                // Fallback or error placeholder
                console.warn("Preview load failed for", file.name);
            }
        } catch (e) {
            if (reqSeq === this._showReqSeq) {
                console.error("Error loading preview:", e);
            }
        } finally {
            if (reqSeq === this._showReqSeq) {
                this.spinner.classList.add('hidden');
                this.imageEl.classList.remove('loading');
                if (!this.modal.classList.contains('hidden')) {
                    this.preloadImages(index);
                }
            }
        }
    },

    renderFilmstrip() {
        if (this._filmstripObserver) {
            this._filmstripObserver.disconnect();
            this._filmstripObserver = null;
        }
        this.filmstripEl.innerHTML = '';
        const fragment = document.createDocumentFragment();
        const deferThumbnails = this.currentImages.length > 100 && typeof IntersectionObserver !== 'undefined';

        if (deferThumbnails) {
            this._filmstripObserver = new IntersectionObserver((entries) => {
                for (const entry of entries) {
                    if (!entry.isIntersecting) continue;
                    const img = entry.target;
                    if (img.dataset.src) {
                        img.src = img.dataset.src;
                        delete img.dataset.src;
                    }
                    this._filmstripObserver.unobserve(img);
                }
            }, { root: this.filmstripEl, rootMargin: '200px' });
        }

        this.currentImages.forEach((file, index) => {
            if (!file) return; // Safeguard

            const div = document.createElement('div');
            div.className = 'filmstrip-item';
            div.dataset.index = String(index);

            const img = document.createElement('img');
            img.dataset.id = file.id;
            img.loading = 'lazy';
            img.src = 'img/transfer.png';

            let resolvedSrc = null;
            // 1. Try Cache (HTTP URL or base64)
            const cachedThumb = AppState.currentThumbnails && AppState.currentThumbnails[file.id];
            if (cachedThumb) {
                resolvedSrc = (cachedThumb.startsWith('http://') || cachedThumb.startsWith('https://') || cachedThumb.startsWith('data:'))
                    ? cachedThumb
                    : `data:image/jpeg;base64,${cachedThumb}`;
            }
            // 2. Try DOM (Fallback)
            else {
                const listImg = document.querySelector(`.file-item[data-id="${file.id}"] .grid-thumb-img`);
                if (listImg && !listImg.classList.contains('hidden') && (listImg.src.startsWith('data:') || listImg.src.startsWith('http://'))) {
                    resolvedSrc = listImg.src;
                }
            }

            if (resolvedSrc) {
                if (deferThumbnails) {
                    img.dataset.src = resolvedSrc;
                    this._filmstripObserver.observe(img);
                } else {
                    img.src = resolvedSrc;
                }
            }

            div.appendChild(img);
            fragment.appendChild(div);
        });
        this.filmstripEl.appendChild(fragment);
    },

    preloadImages(currentIndex) {
        const total = this.currentImages.length;
        const preloadCount = Math.min(3, Math.max(0, total - 1));
        const seen = new Set([currentIndex]);
        for (let i = 1; i <= preloadCount; i++) {
            const nextIndex = (currentIndex + i) % total;
            if (seen.has(nextIndex)) continue;
            seen.add(nextIndex);

            const file = this.currentImages[nextIndex];
            // Fire and forget - warm backend LRU cache without base64 IPC when HTTP server is active
            if (file && file.id) {
                const httpPreviewUrl = typeof ApiService.getImagePreviewUrl === 'function'
                    ? ApiService.getImagePreviewUrl(file.id)
                    : null;
                if (httpPreviewUrl && typeof ApiService.preloadImage === 'function') {
                    ApiService.preloadImage(file.id);
                } else {
                    ApiService.getPreview(file.id).catch(e => console.warn("Preload failed", e));
                }
            }
        }
    }
};