import test from 'node:test';
import assert from 'node:assert/strict';
import vm from 'node:vm';
import { createBrowserContext, loadScript } from './helpers.mjs';

function setupAudioContext(apiOverrides = {}) {
    const played = [];
    const preloaded = [];
    const ctx = createBrowserContext({
        ApiService: {
            playAudio: async (id) => {
                played.push(id);
                return { success: true, state: { status: 'playing' } };
            },
            preloadAudio: (id) => preloaded.push(id),
            getAllAudioFiles: async () => ({ success: true, items: [] }),
            ...apiOverrides,
        },
    });
    vm.runInContext(
        `const AudioPlayerHandler = {
            _queue: [],
            _currentIndex: -1,
            _currentTrack: null,
            _playbackState: 'stopped',
            _currentMs: 0,
            _durationMs: 0,
            _seekGuardTargetMs: null,
            _seekGuardUntil: 0,
            _loopMode: 'off',
            _lastEndedTriggerKey: null,
            _lastErrorTriggerKey: null,
            _lastRenderedQueueKey: null,
            _libraryDirty: false,
            _playRequestSeq: 0,
            _shuffleOrder: [],
            _shufflePos: -1,
            _playHistory: [],
            _mode: 'bar',
            _studioView: 'all',
            _allAudioFiles: [],
            _barQueueCollapsed: false,
            _t: (_k, fb) => fb,
            _extractTrackExt: (n) => (n && n.includes('.') ? n.split('.').pop().toUpperCase() : ''),
            _renderTransportUI() {},
            _renderStudioTrackList() {},
            _renderStudioSidebar() {},
            _loadActivePlaylistDetail: async () => {},
            updateVisibilityForPage() {},
            setMode(m) { this._mode = m; },
            handleBackendState() {},
            seekTo: async (ms) => { AudioPlayerHandler._currentMs = ms; },
            stopPlayback: async () => { AudioPlayerHandler._playbackState = 'stopped'; AudioPlayerHandler._queue = []; AudioPlayerHandler._currentIndex = -1; AudioPlayerHandler._currentTrack = null; },
        };`,
        ctx
    );
    loadScript(ctx, 'web/js/modules/audio/audio_queue_store.js');
    ctx._played = played;
    ctx._preloaded = preloaded;
    return ctx;
}

test('AudioPlayerHandler._rebuildShuffleDeck creates a valid permutation with anchor first', () => {
    const ctx = setupAudioContext();
    const out = vm.runInContext(
        `AudioPlayerHandler._queue = [{id:1},{id:2},{id:3},{id:4},{id:5}];
         AudioPlayerHandler._rebuildShuffleDeck(2);
         ({ order: AudioPlayerHandler._shuffleOrder, pos: AudioPlayerHandler._shufflePos });`,
        ctx
    );
    assert.equal(out.pos, 0);
    assert.equal(out.order[0], 2);
    assert.deepEqual([...out.order].sort((a, b) => a - b), [0, 1, 2, 3, 4]);
});

test('AudioPlayerHandler._getUpcomingPreloadTrack respects off, loop-all, loop-one, and missing tracks', () => {
    const ctx = setupAudioContext();
    const out = vm.runInContext(
        `AudioPlayerHandler._queue = [{id:10},{id:20, missing:true},{id:30}];
         AudioPlayerHandler._loopMode = 'off';
         const offAtEnd = AudioPlayerHandler._getUpcomingPreloadTrack(2);
         const offSkipMissing = AudioPlayerHandler._getUpcomingPreloadTrack(0);
         AudioPlayerHandler._loopMode = 'loop-all';
         const wrapAll = AudioPlayerHandler._getUpcomingPreloadTrack(2);
         AudioPlayerHandler._loopMode = 'loop-one';
         const loopOne = AudioPlayerHandler._getUpcomingPreloadTrack(0);
         ({ offAtEnd, offSkipMissing, wrapAllId: wrapAll?.id ?? null, loopOne });`,
        ctx
    );
    assert.equal(out.offAtEnd, null);
    assert.equal(out.offSkipMissing, null);
    assert.equal(out.wrapAllId, 10);
    assert.equal(out.loopOne, null);
});

test('AudioPlayerHandler.cycleLoopMode cycles through all four modes and persists to localStorage', () => {
    const ctx = setupAudioContext();
    const modes = vm.runInContext(
        `const seen = [];
         for (let i = 0; i < 4; i++) {
             AudioPlayerHandler.cycleLoopMode();
             seen.push(AudioPlayerHandler._loopMode);
         }
         seen;`,
        ctx
    );
    assert.deepEqual(JSON.parse(JSON.stringify(modes)), ['loop-all', 'loop-one', 'shuffle', 'off']);
    assert.equal(ctx._storage.get('tdrive_audio_loop_mode'), 'off');
});

test('AudioPlayerHandler.handleCloudFilesChanged prunes deleted tracks and keeps current track index aligned', async () => {
    const ctx = setupAudioContext({
        getAllAudioFiles: async () => ({
            success: true,
            items: [
                { id: 2, name: 'two-renamed.mp3' },
                { id: 3, name: 'three.flac' },
            ],
        }),
    });
    const out = await vm.runInContext(
        `(async () => {
            AudioPlayerHandler._queue = [
                { id: 1, name: 'one.mp3' },
                { id: 2, name: 'two.mp3' },
                { id: 3, name: 'three.flac' },
            ];
            AudioPlayerHandler._currentIndex = 1;
            AudioPlayerHandler._currentTrack = AudioPlayerHandler._queue[1];
            AudioPlayerHandler._playbackState = 'playing';
            await AudioPlayerHandler.handleCloudFilesChanged();
            return {
                ids: AudioPlayerHandler._queue.map(t => t.id),
                currentIndex: AudioPlayerHandler._currentIndex,
                currentName: AudioPlayerHandler._currentTrack?.name,
            };
        })()`,
        ctx
    );
    assert.deepEqual(JSON.parse(JSON.stringify(out.ids)), [2, 3]);
    assert.equal(out.currentIndex, 0);
    assert.equal(out.currentName, 'two-renamed.mp3');
});

test('AudioPlayerHandler._removeQueueIndex adjusts current index when removing an earlier track', async () => {
    const ctx = setupAudioContext();
    const out = await vm.runInContext(
        `(async () => {
            AudioPlayerHandler._queue = [{id:1},{id:2},{id:3}];
            AudioPlayerHandler._currentIndex = 2;
            AudioPlayerHandler._currentTrack = AudioPlayerHandler._queue[2];
            AudioPlayerHandler._playHistory = [{ index: 1, id: 2 }];
            await AudioPlayerHandler._removeQueueIndex(0);
            return {
                ids: AudioPlayerHandler._queue.map(t => t.id),
                currentIndex: AudioPlayerHandler._currentIndex,
                history: AudioPlayerHandler._playHistory,
            };
        })()`,
        ctx
    );
    assert.deepEqual(JSON.parse(JSON.stringify(out.ids)), [2, 3]);
    assert.equal(out.currentIndex, 1);
    assert.deepEqual(JSON.parse(JSON.stringify(out.history)), [{ index: 0, id: 2 }]);
});
