/**
 * @fileoverview One-way effects profile resolver (gpu vs igpu) and idle-aware
 * sustained frame-drop detector that reminds users at most once per session
 * to switch rendering backend in Settings.
 */
const FrameDropMonitor = {
    CONFIG: {
        SLOW_FRAME_MS: 42,
        SEVERE_FRAME_MS: 50,
        MAX_VALID_DELTA_MS: 500,
        SUSTAINED_WINDOW_MS: 5000,
        MIN_SAMPLES_IN_WINDOW: 25,
        LOW_FPS_THRESHOLD: 24,
        SLOW_FRAME_RATIO_THRESHOLD: 0.6,
        ACTIVITY_IDLE_TIMEOUT_MS: 2000,
    },

    _profile: 'gpu',
    _lockedToIgpu: false,
    _runtimeInfo: null,
    _notifiedThisSession: false,
    _running: false,
    _activeUntilMs: 0,
    _rafId: null,
    _lastFrameTs: null,
    _samples: [],
    _listenersBound: false,
    _boundOnActivity: null,
    _boundOnVisibilityChange: null,
    _boundOnBlur: null,

    _t(key, fallback = '') {
        if (typeof window !== 'undefined' && typeof window.t === 'function') {
            try {
                const val = window.t(key);
                if (val && val !== key) return val;
            } catch (_err) {
                return fallback;
            }
        }
        return fallback;
    },

    /**
     * Probe WebGL unmasked renderer string safely, releasing the context immediately.
     * @returns {string}
     */
    detectWebGLRenderer() {
        try {
            if (typeof document === 'undefined' || typeof document.createElement !== 'function') {
                return '';
            }
            const canvas = document.createElement('canvas');
            if (!canvas || typeof canvas.getContext !== 'function') return '';
            const gl = canvas.getContext('webgl') || canvas.getContext('experimental-webgl');
            if (!gl) return '';
            let renderer = '';
            const debugExt = gl.getExtension && gl.getExtension('WEBGL_debug_renderer_info');
            if (debugExt && typeof gl.getParameter === 'function') {
                renderer = String(gl.getParameter(debugExt.UNMASKED_RENDERER_WEBGL) || '');
            } else if (typeof gl.getParameter === 'function') {
                renderer = String(gl.getParameter(gl.RENDERER) || '');
            }
            const loseExt = gl.getExtension && gl.getExtension('WEBGL_lose_context');
            if (loseExt && typeof loseExt.loseContext === 'function') {
                loseExt.loseContext();
            }
            return renderer;
        } catch (_err) {
            return '';
        }
    },

    /**
     * Return true when a WebGL renderer string belongs to an integrated GPU or software rasterizer.
     * Intel Arc discrete GPUs are explicitly excluded.
     * @param {string} rendererStr
     * @returns {boolean}
     */
    isIntegratedOrSoftwareRenderer(rendererStr) {
        const clean = String(rendererStr || '').trim().toLowerCase();
        if (!clean) return false;
        if (clean.includes('intel') && clean.includes('arc')) {
            return false;
        }
        return /swiftshader|llvmpipe|microsoft basic render|software|intel.*(uhd|iris|hd graphics)|radeon\(tm\)\s*graphics|amd radeon graphics|vega\s*\d+\s*graphics/i.test(clean);
    },

    /**
     * Resolve the active visual effects profile using a strict one-way latch:
     * once locked to 'igpu', a session never auto-upgrades back to 'gpu'.
     * @param {Object|null} runtimeInfo
     * @param {string} [webglRenderer='']
     * @returns {'gpu'|'igpu'}
     */
    resolveEffectsProfile(runtimeInfo, webglRenderer = '') {
        if (FrameDropMonitor._lockedToIgpu) {
            return 'igpu';
        }
        if (!runtimeInfo) {
            return FrameDropMonitor.isIntegratedOrSoftwareRenderer(webglRenderer) ? 'igpu' : 'gpu';
        }
        if (
            runtimeInfo.effects_profile === 'igpu'
            || runtimeInfo.gpu_rendering_enabled === false
            || runtimeInfo.active_backend === 'igpu'
            || runtimeInfo.active_backend === 'cpu'
            || FrameDropMonitor.isIntegratedOrSoftwareRenderer(webglRenderer)
        ) {
            return 'igpu';
        }
        return 'gpu';
    },

    /**
     * Apply the resolved effects profile to documentElement and start/stop monitoring.
     * @param {Object|null} runtimeInfo
     * @param {Object} [options]
     * @param {string} [options.webglRenderer]
     * @returns {{ profile: 'gpu'|'igpu', runtimeInfo: Object|null }}
     */
    applyRuntimeInfo(runtimeInfo, options = {}) {
        const webglRenderer = Object.prototype.hasOwnProperty.call(options, 'webglRenderer')
            ? String(options.webglRenderer || '')
            : FrameDropMonitor.detectWebGLRenderer();

        const profile = FrameDropMonitor.resolveEffectsProfile(runtimeInfo, webglRenderer);
        FrameDropMonitor._runtimeInfo = runtimeInfo || null;
        FrameDropMonitor._profile = profile;
        if (profile === 'igpu') {
            FrameDropMonitor._lockedToIgpu = true;
        }

        if (typeof document !== 'undefined' && document.documentElement && typeof document.documentElement.setAttribute === 'function') {
            document.documentElement.setAttribute('data-effects-profile', profile);
        }

        if (profile === 'gpu' && (!runtimeInfo || runtimeInfo.gpu_rendering_enabled !== false)) {
            FrameDropMonitor.start();
        } else {
            FrameDropMonitor.stop();
        }

        return { profile, runtimeInfo: FrameDropMonitor._runtimeInfo };
    },

    /**
     * Record a single active frame delta and evaluate the sustained frame-drop window.
     * @param {number} nowMs
     * @param {number} dtMs
     * @returns {boolean} True when the sustained frame-drop threshold fired.
     */
    recordFrameSample(nowMs, dtMs) {
        if (
            FrameDropMonitor._notifiedThisSession
            || FrameDropMonitor._profile !== 'gpu'
            || !Number.isFinite(nowMs)
            || !Number.isFinite(dtMs)
        ) {
            return false;
        }
        const cfg = FrameDropMonitor.CONFIG;
        if (dtMs <= 0 || dtMs > cfg.MAX_VALID_DELTA_MS) {
            return false;
        }

        const samples = FrameDropMonitor._samples;
        samples.push({ ts: nowMs, dt: dtMs });

        const cutoff = nowMs - cfg.SUSTAINED_WINDOW_MS;
        while (samples.length > 0 && samples[0].ts < cutoff) {
            samples.shift();
        }

        if (samples.length < cfg.MIN_SAMPLES_IN_WINDOW) {
            return false;
        }

        const spanMs = nowMs - samples[0].ts;
        if (spanMs < cfg.SUSTAINED_WINDOW_MS * 0.9) {
            return false;
        }

        let totalDt = 0;
        let slowCount = 0;
        for (let i = 0; i < samples.length; i += 1) {
            const dt = samples[i].dt;
            totalDt += dt;
            if (dt >= cfg.SLOW_FRAME_MS) {
                slowCount += 1;
            }
        }

        const avgDt = totalDt / samples.length;
        const effectiveFps = avgDt > 0 ? 1000 / avgDt : 60;
        const slowRatio = slowCount / samples.length;

        if (effectiveFps < cfg.LOW_FPS_THRESHOLD || slowRatio >= cfg.SLOW_FRAME_RATIO_THRESHOLD) {
            FrameDropMonitor._triggerFrameDropReminder();
            return true;
        }
        return false;
    },

    _triggerFrameDropReminder() {
        if (FrameDropMonitor._notifiedThisSession || FrameDropMonitor._profile !== 'gpu') {
            return;
        }
        FrameDropMonitor._notifiedThisSession = true;
        FrameDropMonitor.stop();

        if (typeof ToastManager !== 'undefined' && typeof ToastManager.warning === 'function') {
            const message = FrameDropMonitor._t(
                'ux.toast_frame_drop_detected',
                '偵測到介面持續掉幀，建議前往設定關閉「獨立顯卡硬體渲染」以切換至流暢的內顯模式',
            );
            const actionLabel = FrameDropMonitor._t('ux.btn_open_settings', '前往設定');
            ToastManager.warning(message, {
                duration: 10000,
                actionLabel,
                onAction: () => {
                    if (typeof SettingsHandler !== 'undefined' && typeof SettingsHandler.openToGraphicsSetting === 'function') {
                        SettingsHandler.openToGraphicsSetting();
                    }
                },
            });
        }
    },

    _now() {
        if (typeof performance !== 'undefined' && typeof performance.now === 'function') {
            return performance.now();
        }
        return Date.now();
    },

    _isPageVisible() {
        if (typeof document !== 'undefined' && document.hidden) {
            return false;
        }
        return true;
    },

    _scheduleNextTick() {
        if (!FrameDropMonitor._running || FrameDropMonitor._rafId !== null) return;
        if (typeof requestAnimationFrame !== 'function') return;
        FrameDropMonitor._rafId = requestAnimationFrame((ts) => {
            FrameDropMonitor._rafId = null;
            if (!FrameDropMonitor._running || FrameDropMonitor._notifiedThisSession) return;
            if (!FrameDropMonitor._isPageVisible() || ts > FrameDropMonitor._activeUntilMs) {
                FrameDropMonitor._lastFrameTs = null;
                return;
            }
            if (FrameDropMonitor._lastFrameTs !== null) {
                const dt = ts - FrameDropMonitor._lastFrameTs;
                FrameDropMonitor.recordFrameSample(ts, dt);
            }
            FrameDropMonitor._lastFrameTs = ts;
            if (FrameDropMonitor._running && !FrameDropMonitor._notifiedThisSession) {
                FrameDropMonitor._scheduleNextTick();
            }
        });
    },

    _bindListeners() {
        if (FrameDropMonitor._listenersBound || typeof window === 'undefined' || typeof window.addEventListener !== 'function') {
            return;
        }
        FrameDropMonitor._boundOnActivity = () => {
            if (!FrameDropMonitor._running || !FrameDropMonitor._isPageVisible()) return;
            FrameDropMonitor._activeUntilMs = FrameDropMonitor._now() + FrameDropMonitor.CONFIG.ACTIVITY_IDLE_TIMEOUT_MS;
            FrameDropMonitor._scheduleNextTick();
        };
        FrameDropMonitor._boundOnVisibilityChange = () => {
            if (!FrameDropMonitor._isPageVisible()) {
                FrameDropMonitor._lastFrameTs = null;
                FrameDropMonitor._samples = [];
                if (FrameDropMonitor._rafId !== null && typeof cancelAnimationFrame === 'function') {
                    cancelAnimationFrame(FrameDropMonitor._rafId);
                    FrameDropMonitor._rafId = null;
                }
            }
        };
        FrameDropMonitor._boundOnBlur = () => {
            FrameDropMonitor._lastFrameTs = null;
        };

        const passiveOpts = { passive: true, capture: true };
        window.addEventListener('pointermove', FrameDropMonitor._boundOnActivity, passiveOpts);
        window.addEventListener('wheel', FrameDropMonitor._boundOnActivity, passiveOpts);
        window.addEventListener('keydown', FrameDropMonitor._boundOnActivity, passiveOpts);
        window.addEventListener('mousedown', FrameDropMonitor._boundOnActivity, passiveOpts);
        window.addEventListener('scroll', FrameDropMonitor._boundOnActivity, passiveOpts);
        window.addEventListener('blur', FrameDropMonitor._boundOnBlur);
        if (typeof document !== 'undefined' && typeof document.addEventListener === 'function') {
            document.addEventListener('visibilitychange', FrameDropMonitor._boundOnVisibilityChange);
        }
        FrameDropMonitor._listenersBound = true;
    },

    _unbindListeners() {
        if (!FrameDropMonitor._listenersBound || typeof window === 'undefined' || typeof window.removeEventListener !== 'function') {
            return;
        }
        const passiveOpts = { passive: true, capture: true };
        window.removeEventListener('pointermove', FrameDropMonitor._boundOnActivity, passiveOpts);
        window.removeEventListener('wheel', FrameDropMonitor._boundOnActivity, passiveOpts);
        window.removeEventListener('keydown', FrameDropMonitor._boundOnActivity, passiveOpts);
        window.removeEventListener('mousedown', FrameDropMonitor._boundOnActivity, passiveOpts);
        window.removeEventListener('scroll', FrameDropMonitor._boundOnActivity, passiveOpts);
        window.removeEventListener('blur', FrameDropMonitor._boundOnBlur);
        if (typeof document !== 'undefined' && typeof document.removeEventListener === 'function') {
            document.removeEventListener('visibilitychange', FrameDropMonitor._boundOnVisibilityChange);
        }
        FrameDropMonitor._listenersBound = false;
    },

    start() {
        if (FrameDropMonitor._running || FrameDropMonitor._notifiedThisSession || FrameDropMonitor._profile !== 'gpu') {
            return;
        }
        FrameDropMonitor._running = true;
        FrameDropMonitor._samples = [];
        FrameDropMonitor._lastFrameTs = null;
        FrameDropMonitor._bindListeners();
    },

    stop() {
        FrameDropMonitor._running = false;
        FrameDropMonitor._lastFrameTs = null;
        FrameDropMonitor._samples = [];
        if (FrameDropMonitor._rafId !== null && typeof cancelAnimationFrame === 'function') {
            cancelAnimationFrame(FrameDropMonitor._rafId);
            FrameDropMonitor._rafId = null;
        }
        FrameDropMonitor._unbindListeners();
    },

    /**
     * Reset internal state for unit tests.
     */
    _resetForTests() {
        FrameDropMonitor.stop();
        FrameDropMonitor._profile = 'gpu';
        FrameDropMonitor._lockedToIgpu = false;
        FrameDropMonitor._runtimeInfo = null;
        FrameDropMonitor._notifiedThisSession = false;
        FrameDropMonitor._activeUntilMs = 0;
    },
};

if (typeof window !== 'undefined') {
    window.FrameDropMonitor = FrameDropMonitor;
}
