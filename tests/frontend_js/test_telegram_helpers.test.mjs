import assert from 'node:assert/strict';
import test from 'node:test';

import { createBrowserContext, loadScript } from './helpers.mjs';

function makeBrowserMock(overrides = {}) {
    return {
        _dialogSeq: 0,
        _dialogs: [],
        _dialogFilter: 'all',
        _dialogSearchQuery: '',
        _dialogsHasMore: false,
        _dialogsNextOffsetDate: 0,
        _isLoadingMoreDialogs: false,
        _swrRefreshedKeys: new Set(),
        _selectedMap: new Map(),
        _selectableOrder: [],
        _activeDialogMeta: null,
        _localDir: '',
        _t: (_key, fallback) => fallback || _key,
        _el: (tag, cls, text) => ({
            tag,
            className: cls || '',
            textContent: text || '',
            children: [],
            appendChild(c) {
                this.children.push(c);
                return c;
            },
        }),
        _setDialogLoading: () => {},
        _renderDialogs: () => {},
        _syncDrawerModeFields: () => {},
        _initLocalDirIfEmpty: () => {},
        _refreshFolderOptions: () => {},
        ...overrides,
    };
}

test('TelegramDialogList filters dialog types and resolves media labels', () => {
    const ctx = createBrowserContext();
    loadScript(ctx, 'web/js/modules/telegram/telegram_dialog_list.js');
    const list = ctx.TelegramDialogList;

    const browser = makeBrowserMock({ _dialogFilter: 'group' });
    assert.equal(list.dialogMatchesFilter(browser, { type: 'group' }), true);
    assert.equal(list.dialogMatchesFilter(browser, { type: 'supergroup' }), true);
    assert.equal(list.dialogMatchesFilter(browser, { type: 'channel' }), false);

    browser._dialogFilter = 'private';
    assert.equal(list.dialogMatchesFilter(browser, { type: 'user' }), true);
    assert.equal(list.dialogMatchesFilter(browser, { type: 'bot' }), true);
    assert.equal(list.dialogMatchesFilter(browser, { type: 'group' }), false);

    assert.equal(list.dialogMediaLabel(browser, 'video'), 'Video');
    assert.equal(list.dialogMediaLabel(browser, 'document'), 'File');
    assert.equal(list.dialogMediaLabel(browser, 'unknown_media'), '');
});

test('TelegramDialogList loadDialogs deduplicates appended pages and tracks pagination', async () => {
    let calls = 0;
    const ctx = createBrowserContext({
        ApiService: {
            listTgDialogsPage: async (opts) => {
                calls += 1;
                if (opts.offset_date === 0) {
                    return {
                        success: true,
                        dialogs: [{ id: 1, title: 'Chat A' }, { id: 2, title: 'Chat B' }],
                        has_more: true,
                        next_offset_date: 1700000100,
                        from_cache: false,
                    };
                }
                return {
                    success: true,
                    dialogs: [{ id: 2, title: 'Chat B' }, { id: 3, title: 'Chat C' }],
                    has_more: false,
                    next_offset_date: 0,
                    from_cache: false,
                };
            },
        },
    });
    loadScript(ctx, 'web/js/modules/telegram/telegram_dialog_list.js');

    let renders = 0;
    const browser = makeBrowserMock({ _renderDialogs: () => { renders += 1; } });

    await ctx.TelegramDialogList.loadDialogs(browser, '', {});
    assert.deepEqual(browser._dialogs.map((d) => d.id), [1, 2]);
    assert.equal(browser._dialogsHasMore, true);
    assert.equal(browser._dialogsNextOffsetDate, 1700000100);

    await ctx.TelegramDialogList.loadDialogs(browser, '', { append: true });
    assert.deepEqual(browser._dialogs.map((d) => d.id), [1, 2, 3]);
    assert.equal(browser._dialogsHasMore, false);
    assert.equal(calls, 2);
    assert.equal(renders, 2);
});

test('TelegramIngestActions enforces noforwards lock in drawer and selection dock', () => {
    const ctx = createBrowserContext();
    const drawer = ctx.document._registerElement('tg-ingest-drawer');
    drawer.classList.add('collapsed');
    const notice = ctx.document._registerElement('tg-noforwards-notice');
    const dock = ctx.document._registerElement('tg-selection-dock');
    const label = ctx.document._registerElement('tg-selected-count');
    const idleHint = ctx.document._registerElement('tg-dock-idle-hint');
    const clearBtn = ctx.document._registerElement('tg-dock-clear-btn');
    const forwardBtn = ctx.document._registerElement('tg-dock-forward-btn');

    const forwardRadio = ctx._makeElement('radio-forward');
    const encRadio = ctx._makeElement('radio-enc');
    const localRadio = ctx._makeElement('radio-local');
    ctx.document.querySelector = (sel) => {
        if (sel.includes('value="forward"')) return forwardRadio;
        if (sel.includes('value="encrypted"')) return encRadio;
        if (sel.includes('value="local"')) return localRadio;
        return null;
    };

    loadScript(ctx, 'web/js/modules/telegram/telegram_ingest_actions.js');
    const actions = ctx.TelegramIngestActions;

    const browser = makeBrowserMock({
        _activeDialogMeta: { noforwards: true },
        _selectedMap: new Map([['1:10', { chat_id: 1, msg_id: 10, noforwards: true }]]),
    });

    actions.openDrawer(browser, 'forward');
    assert.equal(drawer.classList.contains('collapsed'), false);
    assert.equal(forwardRadio.disabled, true);
    assert.equal(encRadio.checked, true);
    assert.equal(notice.classList.contains('hidden'), false);

    actions.updateSelectionDock(browser);
    assert.equal(dock.classList.contains('has-selection'), true);
    assert.equal(label.textContent, '1 selected');
    assert.equal(idleHint.classList.contains('hidden'), true);
    assert.equal(clearBtn.disabled, false);
    assert.equal(forwardBtn.disabled, true);
    assert.equal(forwardBtn.getAttribute('data-tooltip'), 'Forwarding is restricted in this chat.');
});

test('TelegramIngestActions.createInlineFolder force-refreshes cached folders and selects new folder', async () => {
    const selectEl = {
        value: '1',
        options: [],
        innerHTML: '',
        appendChild(opt) {
            this.options.push(opt);
        },
    };
    let getTreeCalls = 0;
    const ctx = createBrowserContext({
        AppState: {
            currentFolderId: 1,
            folderTreeData: [{ id: 1, name: 'Root' }],
            folderMap: new Map([[1, { id: 1, name: 'Root' }]]),
        },
        UIModals: {
            showPrompt: async () => 'New Subfolder',
        },
        ApiService: {
            createFolder: async () => ({ success: true, folder: { id: 42, name: 'New Subfolder' } }),
            getFolderTreeData: async () => {
                getTreeCalls += 1;
                return [
                    { id: 1, name: 'Root' },
                    { id: 42, name: 'New Subfolder' },
                ];
            },
        },
        document: {
            getElementById: (id) => (id === 'tg-target-folder-select' ? selectEl : null),
            createElement: (tag) => ({ tag, value: '', textContent: '' }),
        },
    });
    loadScript(ctx, 'web/js/modules/telegram/telegram_ingest_actions.js');

    const browser = makeBrowserMock({
        _refreshFolderOptions: (force = false) => ctx.TelegramIngestActions.refreshFolderOptions(force),
    });

    await ctx.TelegramIngestActions.createInlineFolder(browser);
    assert.equal(getTreeCalls, 1);
    assert.deepEqual(selectEl.options.map((o) => o.value), ['1', '42']);
    assert.equal(selectEl.value, '42');
});
