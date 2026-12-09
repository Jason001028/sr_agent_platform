// Run against the production-built image-open fixture and real Tile API.
const assert = require('node:assert/strict');
const fs = require('node:fs/promises');
const { setTimeout: delay } = require('node:timers/promises');
const puppeteer = require('puppeteer-core');

async function install(page) {
  await page.evaluate(() => {
    const { TileScheduler } = window.tileAuditClasses;
    const trace = window.warmAudit = { requests: [], ready: {}, demand: [], used: new Set(),
      frame: null, input: null, lookups: 0, hits: 0, competing: 0 };
    const wrapped = new WeakSet();
    const bitmapLods = new WeakMap();
    const update = TileScheduler.prototype.update;
    TileScheduler.prototype.update = function (requests, ...args) {
      if (!wrapped.has(this)) {
        wrapped.add(this);
        const read = this.read;
        this.read = (source, level, x, y, signal, prefetch) => {
          const key = `${source.key}/${level}/${x}/${y}`;
          const sample = { key, level, x, y, prefetch, start: performance.now(), aborted: false };
          trace.requests.push(sample);
          const abort = () => { sample.aborted = true; };
          signal.addEventListener('abort', abort, { once: true });
          if (prefetch && this.readingVisibleForAudit) trace.competing++;
          return read(source, level, x, y, signal, prefetch).then(tile => {
            bitmapLods.set(tile.bitmap, level);
            sample.end = performance.now();
            if (!signal.aborted) trace.ready[key] = sample;
            return tile;
          }).finally(() => signal.removeEventListener('abort', abort));
        };
      }
      const unique = new Map();
      for (const request of requests) {
        if ((unique.get(request.key)?.priority ?? Infinity) > request.priority) unique.set(request.key, request);
      }
      trace.demand = [...unique.values()].filter(request => request.level === 0)
        .map(({key, priority, x, y}) => ({key, priority, x, y}));
      const visible = trace.demand.filter(r => r.priority < 1);
      this.readingVisibleForAudit = visible.some(r => !this.cache.has(r.key));
      for (const r of visible) {
        trace.lookups++;
        if (!this.cache.has(r.key)) continue;
        trace.hits++;
        if (trace.ready[r.key]?.prefetch) trace.used.add(r.key);
      }
      return update.call(this, requests, ...args);
    };
    const clear = CanvasRenderingContext2D.prototype.clearRect;
    CanvasRenderingContext2D.prototype.clearRect = function (...args) {
      if (this.canvas.classList.contains('view-canvas') && trace.input != null && !trace.frame) {
        trace.nativeDraws = 0;
        trace.fallbackDraws = 0;
        queueMicrotask(() => {
          const layers = JSON.parse(this.canvas.dataset.tilePresentation || '[]').filter(Boolean);
          trace.frame ??= { ms: performance.now() - trace.input, layers,
            nativeDraws: trace.nativeDraws, fallbackDraws: trace.fallbackDraws };
        });
      }
      return clear.apply(this, args);
    };
    const draw = CanvasRenderingContext2D.prototype.drawImage;
    CanvasRenderingContext2D.prototype.drawImage = function (image, ...args) {
      if (this.canvas.classList.contains('view-canvas') && trace.input != null && !trace.frame && this.globalAlpha > 0) {
        if (bitmapLods.get(image) !== 0) trace.fallbackDraws++;
        else if (this.globalAlpha === 1) trace.nativeDraws++;
      }
      return draw.call(this, image, ...args);
    };
    window.addEventListener('mousemove', event => {
      if (event.buttons & 1 && trace.armed) {
        trace.input = performance.now();
        trace.armed = false;
      }
    }, true);
  });
}

async function twoUsers(api, scene) {
  const asset = await fetch(api + '/api/image-open/assets', {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ sceneId: scene.id }),
  }).then(r => r.json());
  assert.ok(asset.id, JSON.stringify(asset));
  const base = api + '/api/image-open/assets/' + asset.id + '/tiles/0/';
  const tile = async (x, y, prefetch) => {
    const start = performance.now();
    const response = await fetch(base + x + '/' + y, {
      headers: prefetch ? { 'X-SR-Tile-Priority': 'prefetch' } : {},
    });
    await response.arrayBuffer();
    assert.equal(response.status, 200);
    return { start, end: performance.now(), id: Number(response.headers.get('X-Tile-Audit-Job')) };
  };
  const solo = [], mixed = [], warm = [];
  for (let pair = 0; pair < 4; pair++) {
    for (const competing of (pair % 2 ? [true, false] : [false, true])) {
      let finished = false;
      const other = competing && (async () => {
        for (let x = 0; !finished && x < 48; x++) warm.push(await tile(x, 65 + pair, true));
      })();
      try {
        for (let x = 68; x < 80; x++) {
          (competing ? mixed : solo).push(await tile(x, 65 + pair * 2 + Number(competing), false));
        }
      } finally {
        finished = true;
        await other;
      }
    }
  }
  const { samples } = await fetch(api + '/fixture/tile-audit').then(r => r.json());
  const queue = new Map(samples.flatMap(batch => batch.jobs.map(job => [job.id, job.server_queue_ms])));
  const stats = values => {
    const sorted = values.sort((a, b) => a - b);
    return { p50: sorted[Math.ceil(sorted.length * .5) - 1], p95: sorted[Math.ceil(sorted.length * .95) - 1] };
  };
  for (const sample of [...solo, ...mixed, ...warm]) assert.ok(queue.has(sample.id), JSON.stringify(sample));
  return { count: solo.length, mixedOverlapping: mixed.filter(v => warm.some(p => p.start < v.end && p.end > v.start)).length,
    solo: stats(solo.map(v => v.end - v.start)), mixed: stats(mixed.map(v => v.end - v.start)),
    soloQueue: stats(solo.map(v => queue.get(v.id))), mixedQueue: stats(mixed.map(v => queue.get(v.id))) };
}

async function main() {
  const browser = await puppeteer.launch({ executablePath: process.env.CHROME_PATH, headless: true });
  try {
    const api = 'http://127.0.0.1:8766';
    const rows = await fetch(api + '/fixture/tile-scenes').then(r => r.json());
    const page = await browser.newPage();
    const network = [];
    page.on('request', request => {
      if (request.method() === 'GET' && /\/tiles\/\d+\/\d+\/\d+/.test(request.url())) {
        network.push({ url: request.url(), prefetch: request.headers()['x-sr-tile-priority'] === 'prefetch' });
      }
    });
    await page.setViewport({ width: 1440, height: 880, deviceScaleFactor: 1 });
    await page.goto('http://127.0.0.1:5179/tests/image-open.html?tileAudit=1&tileDebug=1');
    await page.waitForFunction(() => window.imageOpenTest);
    await install(page);
    const opened = await page.evaluate(async row => window.imageOpenTest.openScene(row), rows[0]);
    assert.equal(opened, '');
    const start = await page.evaluate(async () => {
      const s = window.imageOpenTest.store;
      s.zoomNative();
      while (s.viewAnimating) await new Promise(requestAnimationFrame);
      const { rect, rec, view } = s.panes[0];
      s.setPaneView('A', { scale: view.scale,
        ox: rect.w / 2 - 24576 * rec.thumb.width / rec.W * view.scale,
        oy: rect.h / 2 - 24576 * rec.thumb.height / rec.H * view.scale });
      return performance.now();
    });
    const ready = await page.waitForFunction(() => {
      const p = JSON.parse(document.querySelector('.view-canvas').dataset.tilePresentation || '[]')[0];
      return p?.readyLOD === 0 && performance.now();
    }, { timeout: 60000 }).then(h => h.jsonValue());
    const warm = await page.waitForFunction(() => {
      const trace = window.warmAudit;
      const ring = trace.demand.filter(r => r.priority >= 1);
      return ring.length && ring.every(r => trace.ready[r.key]) && Math.max(...ring.map(r => trace.ready[r.key].end));
    }, { timeout: 60000 }).then(h => h.jsonValue());
    const ring = await page.evaluate(() => window.warmAudit.demand.filter(r => r.priority >= 1).map(r => r.key));
    const origin = await page.$eval('.view-canvas', canvas => {
      const r = canvas.getBoundingClientRect();
      return { x: Math.floor(r.left + r.width / 2), y: Math.floor(r.top + r.height / 2) };
    });
    async function drag(dx, dy) {
      await page.mouse.move(origin.x, origin.y);
      await page.mouse.down();
      await page.evaluate(() => Object.assign(window.warmAudit, { input: null, frame: null, armed: true }));
      await page.mouse.move(origin.x + dx, origin.y + dy);
      const result = await page.waitForFunction(() => window.warmAudit.frame).then(h => h.jsonValue());
      await page.mouse.up();
      return result;
    }
    const drags = [];
    for (const [dx, dy] of [[320, 0], [-320, 0], [0, 320], [0, -320]]) {
      const before = network.length;
      const frame = await drag(dx, dy);
      const extra = network.slice(before);
      drags.push({ dx, dy, ...frame, extraRequests: extra.length,
        extraVisibleRequests: extra.filter(r => !r.prefetch && /\/tiles\/0\//.test(r.url)).length });
      await drag(-dx, -dy);
    }
    const far = await drag(1320, 0);
    await delay(350);
    const rapid = [];
    for (const [x, y] of [[-300, 0], [270, 70], [-235, -100], [290, 0], [-285, 80]]) rapid.push(await drag(x, y));
    await page.waitForFunction(() =>
      JSON.parse(document.querySelector('.view-canvas').dataset.tilePresentation || '[]')[0]?.readyLOD === 0);
    const stats = await page.evaluate(ring => {
      const t = window.warmAudit;
      const tile = document.querySelector('.view-canvas');
      const visible = t.requests.filter(r => r.level === 0 && !r.prefetch && r.end != null && !r.aborted)
        .map(r => r.end - r.start).sort((a, b) => a - b);
      const n = visible.length;
      return { visibleCount: n, visibleP50: visible[Math.ceil(n * .5) - 1], visibleP95: visible[Math.ceil(n * .95) - 1],
        hitRate: t.hits / t.lookups, ringUse: ring.filter(k => t.used.has(k)).length / ring.length,
        ringTiles: ring.length, warmHits: t.used.size, warmStartsDuringVisibleMiss: t.competing,
        nativePrefetchCompleted: t.requests.filter(r => r.level === 0 && r.prefetch && r.end && !r.aborted).length,
        nativeAborted: t.requests.filter(r => r.level === 0 && r.aborted).length,
        peakBytes: Number(tile.dataset.tilePeakBytes), requests: t.requests };
    }, ring);
    const nativeHttp = network.filter(r => /\/tiles\/0\//.test(r.url));
    const result = { browser: await browser.version(), initialL0Ms: ready - start, warmCompleteMs: warm - start,
      drags, far, rapid, ...stats, nativeHttp: nativeHttp.length,
      nativeDuplicateHttp: nativeHttp.length - new Set(nativeHttp.map(r => r.url)).size };
    if (process.env.WARM_ASSERT === '1') {
      assert.ok(drags.every(d => d.layers[0]?.readyLOD === 0 && d.fallbackDraws === 0
        && d.extraVisibleRequests === 0), JSON.stringify(drags));
      assert.equal(stats.warmStartsDuringVisibleMiss, 0);
      assert.ok(stats.peakBytes <= 128 * 1024 ** 2);
      assert.ok(stats.ringUse > 0);
      assert.equal(far.layers[0]?.readyLOD, null, JSON.stringify(far));
      assert.ok(far.fallbackDraws > 0, JSON.stringify(far));
      await page.evaluate(() => {
        const fetchImpl = window.fetch;
        const gate = window.warmPromotion = {};
        window.fetch = async (url, init) => {
          const match = /\/tiles\/0\/(\d+)\/(\d+)\?/.exec(String(url));
          if (match && !gate.tile && init?.headers?.['X-SR-Tile-Priority'] === 'prefetch'
            && [Number(match[1]), Number(match[2])].every(v => v >= 20 && v <= 27)) {
            gate.tile = { x: Number(match[1]), y: Number(match[2]), url: String(url), signal: init.signal };
            const release = new Promise(done => { gate.release = done; });
            const response = await fetchImpl(url, init);
            await release;
            return response;
          }
          return fetchImpl(url, init);
        };
        const s = window.imageOpenTest.store;
        const { rect, rec, view } = s.panes[0];
        s.setPaneView('A', { scale: view.scale,
          ox: rect.w / 2 - 12288 * rec.thumb.width / rec.W * view.scale,
          oy: rect.h / 2 - 12288 * rec.thumb.height / rec.H * view.scale });
      });
      const move = await page.waitForFunction(() => {
        const gate = window.warmPromotion;
        if (!gate.tile) return false;
        const visible = window.warmAudit.demand.filter(r => r.priority < 1);
        const side = (value, axis) => value < Math.min(...visible.map(r => r[axis])) ? 320
          : value > Math.max(...visible.map(r => r[axis])) ? -320 : 0;
        return { dx: side(gate.tile.x, 'x'), dy: side(gate.tile.y, 'y'), url: gate.tile.url };
      }).then(h => h.jsonValue());
      await drag(move.dx, move.dy);
      const promoted = await page.evaluate(() => {
        const { tile, release } = window.warmPromotion;
        const becameVisible = window.warmAudit.demand.some(r => r.x === tile.x && r.y === tile.y && r.priority < 1);
        release();
        return { becameVisible, aborted: tile.signal.aborted };
      });
      await page.waitForFunction(() =>
        JSON.parse(document.querySelector('.view-canvas').dataset.tilePresentation || '[]')[0]?.readyLOD === 0);
      const http = network.filter(r => r.url === move.url).length;
      assert.deepEqual({ ...promoted, http }, { becameVisible: true, aborted: false, http: 1 });
      result.promotion = { ...promoted, http };

      async function stretch(low, high) {
        const display = await page.evaluate(({ low, high }) => {
          const s = window.imageOpenTest.store;
          s.setStretchBounds(low, high);
          return s.activeRec.tileDisplay;
        }, { low, high });
        assert.ok(display?.startsWith('window:'));
        await page.waitForFunction(expected => {
          const canvas = document.querySelector('.view-canvas');
          const p = JSON.parse(canvas.dataset.tilePresentation || '[]')[0];
          return p?.readyLOD === 0 && window.warmAudit.demand.length > 0
            && window.warmAudit.demand.every(r => r.key.includes(expected));
        }, {}, display);
        return page.$eval('.view-canvas', canvas => {
          const { x, y, w, h } = window.imageOpenTest.store.panes[0].rect;
          return Array.from(canvas.getContext('2d').getImageData(Math.floor(x + w / 2) - 8,
            Math.floor(y + h / 2), 16, 1).data).filter((_, i) => i % 4 === 0);
        });
      }
      const bright = await stretch(1, 500);
      const dark = await stretch(64000, 65535);
      assert.notDeepEqual(bright, dark);
      result.stretch = { bright, dark };
    }
    if (process.env.WARM_TWO_USERS === '1') result.twoUsers = await twoUsers(api, rows[0]);
    const out = process.env.WARM_OUT || '.e2e/fixtures/warm-viewport.json';
    await fs.writeFile(out, JSON.stringify(result, null, 2) + '\n');
    console.log(JSON.stringify({ ...result, requests: undefined }));
  } finally {
    await browser.close();
  }
}

main().catch(error => { console.error(error); process.exitCode = 1; });
