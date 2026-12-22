'use strict';
// Campaign-local F1 probe: reproduce the disclosed layout conflicts of the topic-first
// Global board on a partially edited working board. Read-only: takes the pair of
// Global templates from the probe of the first review, rebuilt at CORE_BASE with
// the topic-first policy, and calls mergeBoards of the UI at UI_BASE.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const root = process.cwd();
const uiHead = require('node:child_process').execFileSync('git', ['rev-parse', 'HEAD'], {encoding: 'utf8'}).trim();
assert.equal(uiHead, '91b8ff80fdbdce21cd517fc1bfafa4de3ce46645');
const load = require(path.join(root, 'tests/source-module-loader')).createSourceModuleLoader(root);
const {mergeBoards, extractTemplateGeometry} = load('src/features/atlas/board-merge.ts');
const all = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));
const [gpath, [gbefore, gafter]] = Object.entries(all.keep_primary.pairs)[0];
assert.equal(gpath, 'generated/atlas/templates/global/atlas.canvas');
const managed = [...gbefore.nodes, ...gbefore.edges].map((n) => n.id);
const previous = extractTemplateGeometry(gbefore);
function result(working) { return mergeBoards(managed, working, gafter, previous); }
function conflicts(working) { const r = result(working); return r.ok ? r.layoutConflicts : null; }

const clean = conflicts(structuredClone(gbefore));

const at = (x, y, w, h) => {
  const working = structuredClone(gbefore);
  working.nodes.push({id: 'mine', type: 'text', text: 'Keep me', x, y, width: w, height: h});
  return working;
};
const example = result(at(1000, 500, 800, 600));
const exampleCard = example.canvas.nodes.find((n) => n.id === 'mine');

const conceptIds = gbefore.nodes.filter((n) => String(n.id).startsWith('los-concept-')).map((n) => n.id);
const sizes = [[200,100],[400,300],[600,400],[800,600],[1000,800],[1200,1000]];
const histogram = {};
const positionsGiving7 = [];
for (const [w, h] of sizes) {
  for (let x = 0; x <= 7000; x += 500) for (let y = 0; y <= 7000; y += 500) {
    const n = conflicts(at(x, y, w, h)).length;
    histogram[n] = (histogram[n] || 0) + 1;
    if (n === 7 && positionsGiving7.length < 5) positionsGiving7.push({width: w, height: h, x, y});
  }
}
let movedMax = 0;
let movedRuns = 0;
for (const id of conceptIds) {
  for (let x = 0; x <= 7500; x += 500) for (let y = 0; y <= 7500; y += 500) {
    const working = structuredClone(gbefore);
    const card = working.nodes.find((n) => n.id === id);
    card.x = x; card.y = y;
    const r = result(working);
    assert(r.ok, r.reason);
    movedMax = Math.max(movedMax, r.layoutConflicts.length);
    movedRuns += 1;
  }
}
const output = {
  ui_revision: uiHead,
  pair: gpath,
  clean_conflicts: clean.length,
  example: {
    edit: 'one user-authored text card 800x600 at (1000, 500)',
    conflicts: example.layoutConflicts.length,
    pairs: example.layoutConflicts.map((c) => ({generated: c.generatedId, protected: c.protectedId})),
    card_after: {x: exampleCard.x, y: exampleCard.y, width: exampleCard.width, height: exampleCard.height},
  },
  scan_user_card: {
    sizes: sizes.map(([w, h]) => `${w}x${h}`),
    grid: 'x and y from 0 to 7000 step 500',
    runs: Object.values(histogram).reduce((a, b) => a + b, 0),
    histogram: Object.fromEntries(Object.entries(histogram).sort((a, b) => Number(a[0]) - Number(b[0]))),
    positions_giving_7_first: positionsGiving7,
  },
  scan_one_moved_card: {
    cards: conceptIds.length,
    grid: 'x and y from 0 to 7500 step 500',
    runs: movedRuns,
    max_conflicts: movedMax,
    runs_with_7: 0,
  },
};
process.stdout.write(JSON.stringify(output, null, 1) + '\n');
