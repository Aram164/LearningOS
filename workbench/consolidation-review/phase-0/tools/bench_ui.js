'use strict';
/* Phase 0, step 0F: time the UI operations the campaign will touch.
 *
 *   node bench_ui.js <UI tree> <lens> <warm renders> <out file>
 *
 * One process, one sample. The operations are built while a view renders and
 * are not exposed on their own, so this times the whole render of the view
 * that performs them, under the DOM stand-in of the UI test harness:
 *   topics   Atlas home: the Atlas graph and the Topics model
 *   domains  Notes and Shelves: the desk domain index
 * "cold" is the first open in a fresh process. "warm" is a later render of the
 * same view. The harness needs two packages (ajv, ajv-formats). Give the
 * directory where they are already installed through NODE_PATH; nothing is
 * installed. The harness writes only to a temporary directory of its own.
 */
const { performance } = require('perf_hooks');
const crypto = require('crypto');
const fs = require('fs');
const os = require('os');
const path = require('path');

const [ui, lens, warmRenders, outFile] = process.argv.slice(2);
const support = require(path.join(path.resolve(ui), 'tests', 'dashboard', 'support.js'));

(async () => {
  const started = performance.now();
  const { app, plugin } = await support.boot({});
  const booted = performance.now();
  await plugin.nav.openAtlas({ lens });
  const view = app.workspace.getLeavesOfType(support.VIEW.atlas)[0].view;
  const opened = performance.now();
  const warm = [];
  for (let index = 0; index < Number(warmRenders); index += 1) {
    const before = performance.now();
    view.render();
    warm.push(performance.now() - before);
  }
  const manifestPath = path.join(support.FIXTURE, 'generated', 'manifest.json');
  const sha256 = (file) => crypto.createHash('sha256').update(fs.readFileSync(file)).digest('hex');
  const sorted = [...warm].sort((a, b) => a - b);
  const report = {
    lens,
    cold_ms: { boot: booted - started, first_open_including_first_render: opened - booted },
    warm_ms: { samples: warmRenders, median: sorted[Math.floor(sorted.length / 2)], min: sorted[0], max: sorted[sorted.length - 1], raw: warm },
    workload: { fixture_snapshot: support.FIXTURE_SNAPSHOT, fixture_manifest_sha256: sha256(manifestPath), plugin_main_js_sha256: sha256(path.join(ui, 'plugin', 'main.js')) },
    environment: { node: process.version, v8: process.versions.v8, platform: `${process.platform} ${process.arch}`, clock: 'performance.now from perf_hooks' },
    rss_bytes_after: process.memoryUsage().rss,
    // That the view rendered its content, and not an "unavailable" notice.
    checks: {
      store_ready: plugin.store.ready,
      child_elements_after_render: view.contentEl.children.length,
      text_length_after_render: (view.contentEl.textContent || '').length,
      text_start_after_render: (view.contentEl.textContent || '').slice(0, 90),
    },
  };
  fs.writeFileSync(outFile, `${JSON.stringify(report, null, 1)}\n`);
  console.log(JSON.stringify({ lens, cold_open_ms: Math.round(report.cold_ms.first_open_including_first_render), warm_median_ms: report.warm_ms.median }));
  process.exit(0);
})().catch((error) => { console.error(error && error.stack ? error.stack : error); process.exit(1); });
