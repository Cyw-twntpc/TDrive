/**
 * @fileoverview Media ingest settings tab helper for SettingsHandler, encapsulating
 * yt-dlp, proxy, subtitle, metadata embedding, and ingest speed-limit controls.
 */
const SettingsIngestTab = {
    /**
     * Hydrates media ingest controls from the loaded settings object.
     */
    applySettings(settings, handler) {
        const ingestTempInput = document.getElementById('ingest-temp-dir-input');
        const ingestProxyInput = document.getElementById('ingest-proxy-input');
        const clipboardMediaToggle = document.getElementById('clipboard-watch-media-toggle');
        const ytdlpAutoToggle = document.getElementById('ytdlp-autoupdate-toggle');
        const subtitleModeSelect = document.getElementById('ingest-subtitle-mode-select');
        if (ingestTempInput) ingestTempInput.value = String(settings.ingestTempDir || '');
        if (ingestProxyInput) ingestProxyInput.value = String(settings.ingestProxy || '');
        if (clipboardMediaToggle) {
            clipboardMediaToggle.checked = handler._boolVal(settings.clipboardWatchMediaUrls, false);
        }
        if (ytdlpAutoToggle) {
            ytdlpAutoToggle.checked = handler._boolVal(settings.ytdlpAutoUpdate, true);
        }
        if (subtitleModeSelect) {
            subtitleModeSelect.value = ['none', 'embed', 'external_srt'].includes(settings.defaultIngestSubtitleMode)
                ? settings.defaultIngestSubtitleMode
                : 'none';
        }
        const ingestSwitchMap = [
            ['ingest-include-autosubs-toggle', settings.ingestIncludeAutoSubs, true],
            ['ingest-embed-metadata-toggle', settings.ingestEmbedMetadata, true],
            ['ingest-embed-chapters-toggle', settings.ingestEmbedChapters, true],
            ['ingest-embed-thumbnail-toggle', settings.ingestEmbedThumbnail, true],
            ['ingest-crop-audio-thumb-toggle', settings.ingestCropAudioThumbnail, true],
            ['ingest-remove-source-data-toggle', settings.ingestRemoveSourceData, false],
            ['ingest-sponsorblock-toggle', settings.ingestSponsorBlock, false],
        ];
        for (const [elId, val, defVal] of ingestSwitchMap) {
            const el = document.getElementById(elId);
            if (el) el.checked = handler._boolVal(val, defVal);
        }
        const ingestSpeedInput = document.getElementById('ingest-speed-limit-input');
        if (ingestSpeedInput) {
            const kbps = Number.parseInt(settings.ingestSpeedLimitKbps, 10);
            ingestSpeedInput.value = String(Number.isFinite(kbps) && kbps > 0 ? kbps : 0);
        }
    },

    /**
     * Binds autosave listeners for all media ingest settings controls.
     */
    setupEventListeners(handler) {
        handler._bindSwitchSetting('clipboard-watch-media-toggle', 'clipboardWatchMediaUrls');
        handler._bindSwitchSetting('ytdlp-autoupdate-toggle', 'ytdlpAutoUpdate');
        document.getElementById('ingest-temp-dir-input')?.addEventListener('change', (e) => {
            handler.savePreference('ingestTempDir', String(e.target.value || '').trim());
            handler._notifyAutosaved();
        });
        document.getElementById('ingest-proxy-input')?.addEventListener('change', (e) => {
            handler.savePreference('ingestProxy', String(e.target.value || '').trim());
            handler._notifyAutosaved();
        });
        document.getElementById('ingest-subtitle-mode-select')?.addEventListener('change', (e) => {
            const val = ['none', 'embed', 'external_srt'].includes(e.target.value) ? e.target.value : 'none';
            handler.savePreference('defaultIngestSubtitleMode', val);
            handler._notifyAutosaved();
        });
        handler._bindSwitchSetting('ingest-include-autosubs-toggle', 'ingestIncludeAutoSubs');
        handler._bindSwitchSetting('ingest-embed-metadata-toggle', 'ingestEmbedMetadata');
        handler._bindSwitchSetting('ingest-embed-chapters-toggle', 'ingestEmbedChapters');
        handler._bindSwitchSetting('ingest-embed-thumbnail-toggle', 'ingestEmbedThumbnail');
        handler._bindSwitchSetting('ingest-crop-audio-thumb-toggle', 'ingestCropAudioThumbnail');
        handler._bindSwitchSetting('ingest-remove-source-data-toggle', 'ingestRemoveSourceData');
        handler._bindSwitchSetting('ingest-sponsorblock-toggle', 'ingestSponsorBlock');
        document.getElementById('ingest-speed-limit-input')?.addEventListener('change', (e) => {
            const parsed = Number.parseInt(e.target.value, 10);
            const clean = Number.isFinite(parsed) && parsed > 0 ? parsed : 0;
            e.target.value = String(clean);
            handler.savePreference('ingestSpeedLimitKbps', clean);
            handler._notifyAutosaved();
        });
    },
};

window.SettingsIngestTab = SettingsIngestTab;
