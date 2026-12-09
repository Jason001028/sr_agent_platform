// Requires the opt-in API probe and the Vite image-open fixture.
const assert = require('node:assert/strict');
const fs = require('node:fs/promises');
const { setTimeout: delay } = require('node:timers/promises');
const puppeteer = require('puppeteer-core');

const api = process.env.TILE_AUDIT_API || 'http://127.0.0.1:8766';
const fixture = 'http://127.0.0.1:5179/tests/image-open.html?tileDebug=1&tileAudit=1';
const idle = Number(process.env.TILE_AUDIT_IDLE_MS || 15000);
const cycles = Number(process.env.TILE_AUDIT_CYCLES || 48);

async function install(page) {
  await page.evaluate(async () => {
    const { TileScheduler, TileRenderer } = window.tileAuditClasses;
    const trace = window.tileAudit = { jobs: [], frames: [], hits: 0, lookups: 0, aborted_requests: 0, peak: {} };
    const demandTimes = new WeakMap();
    const bitmapJobs = new WeakMap();
    const bitmapBytes = new WeakMap();
    const blobJobs = new WeakMap();
    const rendered = new WeakSet();
    let currentJob;
    trace.liveBitmapBytes = 0;
    trace.phaseStart = performance.now();
    const peaks = (scheduler, now, pendingSince) => {
      const missing = [...scheduler.demand.values()].filter(r =>
        !scheduler.cache.has(r.key) && !scheduler.pending.has(r.key) && !scheduler.failed.has(r.key));
      const values = {
        visible_pending: missing.filter(r => r.priority < 1).length,
        prefetch_pending: missing.filter(r => r.priority >= 1).length,
        active_requests: scheduler.pending.size,
        oldest_pending_ms: Math.max(0, ...missing.map(r => now - (pendingSince.get(r.key) ?? now))),
        bitmap_cache_bytes: scheduler.bytes,
      };
      for (const [key, value] of Object.entries(values)) trace.peak[key] = Math.max(trace.peak[key] || 0, value);
    };
    const update = TileScheduler.prototype.update;
    TileScheduler.prototype.update = function (requests, ...args) {
      let pendingSince = demandTimes.get(this);
      if (!pendingSince) {
        pendingSince = new Map();
        demandTimes.set(this, pendingSince);
        const original = this.read;
        this.read = (...args) => {
          const [source, level, x, y, signal, prefetch] = args;
          const key = `${source.key}/${level}/${x}/${y}`;
          const now = performance.now();
          const job = { level, x, y, prefetch, start: now,
            tile_scheduler_wait_ms: now - (pendingSince.get(key) ?? now) };
          trace.jobs.push(job);
          const abort = () => { job.aborted = true; trace.aborted_requests++; };
          signal.addEventListener('abort', abort, { once: true });
          currentJob = job;
          try {
            return original(...args).then(result => {
              bitmapJobs.set(result.bitmap, job);
              job.ready = performance.now();
              return result;
            }, error => {
              job.error = String(error);
              throw error;
            }).finally(() => {
              signal.removeEventListener('abort', abort);
              peaks(this, performance.now(), pendingSince);
            });
          } finally {
            currentJob = undefined;
          }
        };
      }
      const now = performance.now();
      const next = new Map();
      for (const r of requests) if ((next.get(r.key)?.priority ?? Infinity) > r.priority) next.set(r.key, r);
      for (const key of pendingSince.keys()) if (!next.has(key)) pendingSince.delete(key);
      for (const r of next.values()) {
        if (this.cache.has(r.key)) pendingSince.delete(r.key);
        else if (!pendingSince.has(r.key)) pendingSince.set(r.key, now);
        if (r.priority < 1) {
          trace.lookups++;
          trace.hits += Number(this.cache.has(r.key));
        }
      }
      update.call(this, requests, ...args);
      peaks(this, performance.now(), pendingSince);
    };
    const fetchOrig = window.fetch;
    window.fetch = async (url, options) => {
      const job = currentJob;
      if (!job || !/\/tiles\/\d+\/\d+\/\d+/.test(String(url))) return fetchOrig(url, options);
      job.url = String(url);
      job.fetchStart = performance.now();
      const response = await fetchOrig(url, options);
      job.status = response.status;
      job.id = Number(response.headers.get('X-Tile-Audit-Job')) || null;
      job.ttfb_from_fetch_ms = performance.now() - job.fetchStart;
      const body = response.blob.bind(response);
      response.blob = async () => {
        const blob = await body();
        job.fetch_total_ms = performance.now() - job.fetchStart;
        blobJobs.set(blob, job);
        return blob;
      };
      return response;
    };
    const decode = window.createImageBitmap;
    window.createImageBitmap = async (blob, ...args) => {
      const job = blobJobs.get(blob);
      const start = performance.now();
      try {
        const image = await decode(blob, ...args);
        if (job) {
          const bytes = image.width * image.height * 4;
          bitmapBytes.set(image, bytes);
          trace.liveBitmapBytes += bytes;
        }
        return image;
      }
      finally { if (job) job.bitmap_decode_ms = performance.now() - start; }
    };
    const close = ImageBitmap.prototype.close;
    ImageBitmap.prototype.close = function () {
      trace.liveBitmapBytes -= bitmapBytes.get(this) || 0;
      bitmapBytes.delete(this);
      return close.call(this);
    };
    const draw = CanvasRenderingContext2D.prototype.drawImage;
    CanvasRenderingContext2D.prototype.drawImage = function (image, ...args) {
      const job = bitmapJobs.get(image);
      if (job && this.canvas.classList.contains('view-canvas') && !rendered.has(image)) {
        rendered.add(image);
        job.ready_to_first_draw_ms = performance.now() - job.ready;
      }
      return draw.call(this, image, ...args);
    };
    const render = TileRenderer.prototype.draw;
    TileRenderer.prototype.draw = function (...args) {
      const start = performance.now();
      try { return render.apply(this, args); }
      finally { trace.frames.push(performance.now() - start); }
    };
    performance.setResourceTimingBufferSize(20000);
  });
}

const getJSON = async path => {
  const response = await fetch(api + path);
  assert.ok(response.ok, `${path}: ${response.status}`);
  return response.json();
};

async function main() {
  const httpOnly = process.env.TILE_AUDIT_HTTP_ONLY === '1';
  assert.ok(httpOnly || api === 'http://127.0.0.1:8766', 'The browser fixture uses API port 8766');
  const browser = httpOnly ? null : await puppeteer.launch({ executablePath: process.env.CHROME_PATH, headless: true });
  const page = await browser?.newPage();
  page?.on('pageerror', error => console.error('Viewer error:', String(error)));
  await page?.setViewport({ width: 1440, height: 880, deviceScaleFactor: 1 });
  const report = { browser: await browser?.version(), idle, cycles, phases: {}, http: [] };
  const wait = () => page.waitForFunction(() => {
    const panes = JSON.parse(document.querySelector('.view-canvas').dataset.tilePresentation || '[]').filter(Boolean);
    return panes.length && panes.every(p => p.targetLOD === 0 && p.readyLOD === 0 && p.visible > 0);
  }, { timeout: 60000 });
  const rows = await getJSON('/fixture/tile-scenes');
  const snapshot = () => getJSON('/fixture/tile-audit?after=9007199254740991');
  async function open() {
    await page.goto(fixture);
    await page.waitForFunction(() => window.imageOpenTest);
    await install(page);
    await page.evaluate(async row => {
      const f = window.imageOpenTest;
      const error = await f.openScene(row);
      if (error) throw Error(error);
      f.store.zoomNative();
    }, rows[0]);
  }
  async function move(x, y, zoom = false) {
    await page.evaluate(async ({x,y,zoom}) => {
      const s = window.imageOpenTest.store;
      s.zoomNative();
      while (s.viewAnimating) await new Promise(requestAnimationFrame);
      const pane = s.panes[0], r = pane.rec;
      const scale = pane.view.scale * (zoom ? .5 : 1);
      s.setPaneView('A', { scale, ox: pane.rect.w / 2 - x * r.thumb.width / r.W * scale,
        oy: pane.rect.h / 2 - y * r.thumb.height / r.H * scale });
    }, { x, y, zoom });
    // Let the actual Viewer dispatch the changed demand before the next gesture.
    await page.evaluate(() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done))));
  }
  async function capture(label, cacheOnlyAllowed = false) {
    const phase = await page.evaluate(() => {
      const trace = window.tileAudit;
      const byUrl = new Map();
      for (const entry of performance.getEntriesByType('resource')) {
        if (!byUrl.has(entry.name)) byUrl.set(entry.name, []);
        byUrl.get(entry.name).push(entry);
      }
      for (const job of trace.jobs) {
        if (!Number.isFinite(job.fetch_total_ms)) continue;
        const candidates = (byUrl.get(job.url) || []).filter(e =>
          Math.abs(e.startTime - job.fetchStart) < 5 && e.responseStart > 0);
        if (candidates.length !== 1) continue;
        const e = candidates[0];
        job.resource = { pre_request_ms: e.requestStart - e.fetchStart,
          ttfb_ms: e.responseStart - e.requestStart, download_ms: e.responseEnd - e.responseStart,
          duration_ms: e.duration };
      }
      const now = performance.now();
      const data = { ...trace, elapsed_ms: now - trace.phaseStart,
        cache_hit_rate: trace.lookups ? trace.hits / trace.lookups : null };
      Object.assign(trace, { phaseStart: now, jobs: [], frames: [], hits: 0, lookups: 0, aborted_requests: 0, peak: {} });
      performance.clearResourceTimings();
      return data;
    });
    assert.ok(phase.jobs.length || cacheOnlyAllowed, 'Scheduler probe did not attach or phase had no misses');
    assert.ok(phase.jobs.some(j => j.id) || (cacheOnlyAllowed && !phase.jobs.length), 'API correlation header missing');
    phase.resources = await snapshot();
    phase.browserMetrics = await page.metrics();
    report.phases[label] = phase;
    console.log(label, phase.jobs.length, phase.aborted_requests, phase.peak);
  }
  async function browserPhases() {
    await open();
    await move(24576, 24576);
    await wait();
    await capture('initial');
    const background = await browser.newPage();
    await background.bringToFront();
    report.hidden = await page.evaluate(() => document.visibilityState);
    await delay(idle);
    await page.bringToFront();
    await background.close();
    report.resumedVisibility = await page.evaluate(() => document.visibilityState);
    if (process.env.TILE_AUDIT_SMALL_PAN === '1') {
      await move(24832, 24576);
      await wait();
      await capture('idle-small-pan', true);
    }
    await move(26112, 24576);
    await wait();
    await capture('idle-resume');
    for (let i = 0; i < cycles; i++) {
      await move(3072 + (i % 12) * 3584, 3072 + (Math.floor(i / 12) % 12) * 3584, i % 7 === 6);
      if (i % 3 === 0) await delay(120);
    }
    await move(24576, 24576);
    await wait();
    await capture('sustained-pressure');
    await move(26112, 24576);
    await wait();
    await capture('after-pressure', true);
    await open();
    await move(24576, 24576);
    await wait();
    await capture('refresh');
    if (process.env.TILE_AUDIT_SPLIT === '1') {
      await page.evaluate(async sceneId => {
        const f = window.imageOpenTest, s = f.store, a = s.activeRec;
        await f.openAsset(sceneId);
        const b = s.recs.find(r => r.W === 2300);
        a.sceneDir = b.sceneDir = '/synthetic/audit';
        if (!await s.openPreviewPair(a.id, b.id)) throw Error('split setup failed');
        s.splitLinked = true;
      }, rows[1].id);
      await move(24576, 24576);
      for (let i = 0; i < 12; i++) await move(24576 + (i % 3) * 768, 24576 + i * 128);
      await delay(750);
      await capture('split-pressure');
    }
    await page.evaluate(() => window.imageOpenTest.store.clearRecs());
    await page.waitForFunction(() => window.tileAudit.liveBitmapBytes === 0 &&
      document.querySelector('.view-canvas').dataset.tileBytes === '0');
    report.afterClear = { metrics: await page.metrics(), resources: await snapshot() };
  }
  try {
    report.before = await snapshot();
    if (page) await browserPhases();
    const asset = await fetch(api + '/api/image-open/assets', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ sceneId: rows[0].id }),
    }).then(r => r.json());
    assert.ok(asset.id, JSON.stringify(asset));
    const base = api + '/api/image-open/assets/' + asset.id;
    async function sample(label, url, etag) {
      const start = performance.now();
      const response = await fetch(url, { headers: etag ? { 'If-None-Match': etag } : {} });
      const headers = performance.now();
      await response.arrayBuffer();
      assert.equal(response.status, etag ? 304 : 200);
      report.http.push({ label, status: response.status, id: Number(response.headers.get('X-Tile-Audit-Job')),
        ttfb_ms: headers - start, total_ms: performance.now() - start });
      return response.headers.get('etag');
    }
    for (let i = 0; i < 12; i++) {
      const url = base + '/tiles/0/' + (80 + i) + '/90';
      let etag;
      for (const label of ['first', 'repeat', 'conditional']) {
        etag = await sample(label, url, label === 'conditional' ? etag : null);
      }
    }
    if (process.env.TILE_AUDIT_PREVIEW === '1') {
      for (let i = 0; i < 12; i++) await sample('no-preview', base + '/tiles/0/' + (80 + i) + '/89');
      const previewStart = performance.now();
      const preview = fetch(base + '/preview?div=4').then(async response => {
        await response.arrayBuffer();
        return { status: response.status, ms: performance.now() - previewStart };
      });
      let overlap = 0;
      for (let i = 0; i < 12; i++) {
        const state = await snapshot();
        overlap += Number(state.heavy.active > 0);
        await sample('with-preview', base + '/tiles/0/' + (80 + i) + '/88');
      }
      report.preview = { overlap, ...await preview };
    }
    const info = await fetch(base + '/tiles').then(r => r.json());
    report.layout = { width: info.width, height: info.height, layout: info.layout,
      block_size: info.block_size, compression: info.compression, overviews: info.overviews };
    report.backend = await getJSON('/fixture/tile-audit');
    const ids = report.backend.samples.flatMap(batch => batch.jobs.map(j => j.id));
    const correlated = new Set(ids);
    assert.equal(correlated.size, ids.length, 'Duplicate Job IDs in API probe');
    for (const sample of [...report.http, ...Object.values(report.phases).flatMap(p => p.jobs)]) {
      if (sample.id && !sample.aborted) assert.ok(correlated.has(sample.id), `Missing server Job ${sample.id}`);
    }
    await fs.writeFile(process.env.TILE_AUDIT_OUT || '.e2e/fixtures/tile-longrun.json', JSON.stringify(report, null, 2) + '\n');
  } finally {
    await browser?.close();
  }
}

main().catch(error => { console.error(error); process.exitCode = 1; });
