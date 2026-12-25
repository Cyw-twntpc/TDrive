import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

function loadEngine() {
    const code = fs.readFileSync('web/js/modules/file_system/batch_rename_engine.js', 'utf8');
    const sandbox = { console, window: {} };
    sandbox.window = sandbox;
    const ctx = vm.createContext(sandbox);
    vm.runInContext(code, ctx, { filename: 'batch_rename_engine.js' });
    return sandbox.BatchRenameEngine;
}

const Engine = loadEngine();

test('splitFilename and validateFilename handle dotfiles, extensionless, and invalid names', () => {
    const plain = (v) => JSON.parse(JSON.stringify(v));
    assert.deepEqual(plain(Engine.splitFilename('photo.JPG')), { stem: 'photo', ext: '.JPG' });
    assert.deepEqual(plain(Engine.splitFilename('.env')), { stem: '.env', ext: '' });
    assert.deepEqual(plain(Engine.splitFilename('README')), { stem: 'README', ext: '' });

    assert.equal(Engine.validateFilename('valid_01.jpg').valid, true);
    assert.equal(Engine.validateFilename('').valid, false);
    assert.equal(Engine.validateFilename('..').valid, false);
    assert.equal(Engine.validateFilename('bad:name.jpg').valid, false);
    assert.equal(Engine.validateFilename('trailing.').valid, false);
    assert.equal(Engine.validateFilename('trailing ').valid, false);
    assert.equal(Engine.validateFilename('CON.txt').valid, false);
    assert.equal(Engine.validateFilename(`${'a'.repeat(256)}.jpg`).valid, false);
});

test('analyzeStructure extracts repeating literal chips, variable slots, and LCS', () => {
    const analysis = Engine.analyzeStructure([
        '[SubGroup]_Show_01_1080p.mkv',
        '[SubGroup]_Show_02_1080p.mkv',
        '[SubGroup]_Show_03_1080p.mkv',
    ]);
    assert.ok(analysis.chips.some((c) => c.kind === 'literal' && c.text === '[SubGroup]'));
    assert.ok(analysis.chips.some((c) => c.kind === 'literal' && c.text === 'Show'));
    assert.ok(analysis.chips.some((c) => c.kind === 'literal' && c.text === '1080p'));
    assert.ok(analysis.chips.some((c) => c.kind === 'variable'));
    assert.ok(analysis.lcs.includes('[SubGroup]_Show_0'));

    const unrelated = Engine.analyzeStructure(['alpha.jpg', 'zeta.png']);
    assert.equal(unrelated.chips.length, 1);
    assert.equal(unrelated.chips[0].kind, 'variable');
    assert.equal(unrelated.lcs, '');
});

test('Structure mode supports chip reorder, removal, LCS replace, and stacked affix rules', () => {
    const items = [
        { id: 1, name: '[Tag]_Clip_A_1080p.mp4', parent_id: 10 },
        { id: 2, name: '[Tag]_Clip_B_1080p.mp4', parent_id: 10 },
    ];
    const structure = Engine.analyzeStructure(items.map((i) => i.name));
    const chips = structure.chips.map((c) => ({ ...c }));
    // Remove [Tag] and swap order to put 1080p before variable.
    const tagIdx = chips.findIndex((c) => c.text === '[Tag]');
    chips[tagIdx].removed = true;

    const preview = Engine.computePreview(items, {
        mode: 'structure',
        structure,
        chips,
        lcsTarget: 'Clip',
        lcsReplacement: 'Scene',
        affixRules: [
            { kind: 'text', position: 'prefix', text: '2026', separator: '_', enabled: true },
            { kind: 'sequence', position: 'suffix', seqType: 'numeric', start: 1, step: 1, padWidth: 2, separator: '()', enabled: true },
        ],
    });
    assert.equal(preview.canApply, true);
    assert.ok(preview.rows[0].newName.startsWith('2026_'));
    assert.ok(preview.rows[0].newName.includes('Scene'));
    assert.ok(!preview.rows[0].newName.includes('[Tag]'));
    assert.ok(preview.rows[0].newName.endsWith(' (01).mp4'));
    assert.ok(preview.rows[1].newName.endsWith(' (02).mp4'));
});

test('Full-duplicate guard requires differentiating affix and autoDisambiguate fixes collisions', () => {
    const items = [
        { id: 1, name: 'doc_a.pdf', parent_id: 5 },
        { id: 2, name: 'doc_b.pdf', parent_id: 5 },
    ];
    const structure = Engine.analyzeStructure(items.map((i) => i.name));
    const chips = [{ id: 'only', kind: 'literal', text: 'same', originalText: 'same', index: 0, removed: false, replacement: null }];

    const dupPreview = Engine.computePreview(items, {
        mode: 'structure',
        structure,
        chips,
    });
    assert.equal(dupPreview.hasFullDuplicates, true);
    assert.equal(dupPreview.requiresAffixForDuplicates, true);
    assert.equal(dupPreview.canApply, false);

    const resolved = Engine.autoDisambiguate(dupPreview.rows, new Map([[5, new Set(['same.pdf'])]]));
    assert.deepEqual(JSON.parse(JSON.stringify(resolved)), ['same (1).pdf', 'same (2).pdf']);
});

test('Advanced Settings handles custom regex, invalid regex errors, and extension replacement', () => {
    const items = [
        { id: 1, name: 'img_001.jpeg', parent_id: 1 },
        { id: 2, name: 'img_002.jpeg', parent_id: 1 },
    ];
    const structure = Engine.analyzeStructure(items.map((i) => i.name));

    const badRx = Engine.computePreview(items, {
        mode: 'structure',
        structure,
        chips: structure.chips,
        regexRules: [{ id: 'r1', pattern: '[unclosed', replacement: 'x' }],
    });
    assert.ok(badRx.regexErrors.r1);
    assert.equal(badRx.canApply, false);

    const goodRx = Engine.computePreview(items, {
        mode: 'structure',
        structure,
        chips: structure.chips,
        regexRules: [{ id: 'r1', pattern: '^img_', replacement: 'pic_' }],
        extMode: 'replace',
        customExt: 'jpg',
    });
    assert.equal(goodRx.canApply, true);
    assert.deepEqual(JSON.parse(JSON.stringify(goodRx.rows.map((r) => r.newName))), ['pic_001.jpg', 'pic_002.jpg']);
});

test('Fixed name + numeric and alphabetic sequence wraps Z -> AA', () => {
    assert.equal(Engine.formatSequenceValue(0, { seqType: 'alpha_upper' }), 'A');
    assert.equal(Engine.formatSequenceValue(25, { seqType: 'alpha_upper' }), 'Z');
    assert.equal(Engine.formatSequenceValue(26, { seqType: 'alpha_upper' }), 'AA');
    assert.equal(Engine.formatSequenceValue(27, { seqType: 'alpha_upper' }), 'AB');
    assert.equal(Engine.formatSequenceValue(0, { seqType: 'alpha_lower' }), 'a');

    const items = [
        { id: 1, name: 'old_1.jpg', parent_id: 1 },
        { id: 2, name: 'old_2.jpg', parent_id: 1 },
    ];
    const preview = Engine.computePreview(items, {
        mode: 'fixed',
        fixedBaseName: 'holiday',
        fixedSequence: { seqType: 'numeric', start: 10, step: 5, padWidth: 3, position: 'suffix', separator: '-' },
    });
    assert.equal(preview.canApply, true);
    assert.deepEqual(JSON.parse(JSON.stringify(preview.rows.map((r) => r.newName))), ['holiday-010.jpg', 'holiday-015.jpg']);
});
