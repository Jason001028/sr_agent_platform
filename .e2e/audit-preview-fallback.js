// Real ImageOpen/HeavyWork fixture plus controlled browser-side failures.
const assert = require('node:assert/strict');
const fs = require('node:fs/promises');
const { setTimeout: delay } = require('node:timers/promises');
const { launchBrowser } = require('./launchBrowser');

const api = 'http://127.0.0.1:8766';
const fixture = 'http://127.0.0.1:5179/tests/image-open.html';
const assetPath = '/api/image-open/assets/';
const fixtureAsset = async () => (await fetch(api + '/fixture/asset', { method: 'POST' })).json();

async function request(path) {
  const start = performance.now();
  const response = await fetch(api + path);
  const headers = performance.now();
  const body = await response.arrayBuffer();
  const server = Object.fromEntries((response.headers.get('Server-Timing') || '').split(',')
    .filter(Boolean).map(token => { const [name, value] = token.split(';dur='); return [name, Number(value)]; }));
  return { status: response.status, ttfb_ms: headers - start, body_ms: performance.now() - headers, bytes: body.byteLength, ...server };
}

async function serverMatrix() {
  const samples = [];
  for (let i = 0; i < 6; i++) {
    for (const mode of (i % 2 ? ['jpg', 'tile', 'normal'] : ['normal', 'tile', 'jpg'])) {
      const asset = await fixtureAsset();
      const path = assetPath + asset.id;
      let isDone = false;
      let tileReplies = [];
      let tileWork;
      let jpgWork;
      if (mode === 'tile') {
        tileWork = Promise.all([0, 1].map(async lane => {
          for (let j = 0; j < 24 && !isDone; j++) {
            const result = await request(path + '/tiles/0/' + ((j * 3 + lane + i) % 19) + '/' + (i * 2 + lane));
            tileReplies.push(result.status);
          }
        }));
        // The fixture exposes execution state, so overlap is recorded rather than inferred.
        for (let j = 0; j < 20; j++) {
          const active = await fetch(api + '/fixture/activity').then(r => r.json());
          if (active.tile_workers === 2) break;
          await delay(2);
        }
      } else if (mode === 'jpg') {
        const other = await fixtureAsset();
        jpgWork = request(assetPath + other.id + '/preview?div=1');
        for (let j = 0; j < 20; j++) {
          const active = await fetch(api + '/fixture/activity').then(r => r.json());
          if (active.heavy.active) break;
          await delay(2);
        }
      }
      const overlap = await fetch(api + '/fixture/activity').then(r => r.json());
      const result = await request(path + '/preview?div=4');
      isDone = true;
      await tileWork;
      const jpg = await jpgWork;
      assert.equal(result.status, 200);
      if (jpg) assert.equal(jpg.status, 200);
      samples.push({ mode, overlap, result, tileReplies, jpg });
    }
  }
  return samples;
}

async function browserCase(browser, fault, source) {
  const page = await browser.newPage();
  try {
    await page.goto(fixture);
    await page.waitForFunction(() => window.imageOpenTest);
    await page.evaluate(({ fault, api }) => {
      const store = window.imageOpenTest.store;
      store.setPreviewDiv(4);
      window.audit = { http: [], phases: [], decoded: [], start: performance.now() };
      const log = window.audit;
      const fetchImpl = window.fetch;
      window.fetch = async (url, init) => {
        const path = new URL(url, location.href).pathname;
        if (!path.startsWith('/api/')) return fetchImpl(url, init);
        const sample = { path, start: performance.now() - log.start };
        log.http.push(sample);
        try {
          let response;
          if (fault === 'resolve409' && path === '/api/scenes/resolve') {
            response = Response.json({ detail: 'audit: source fingerprint mismatch' }, { status: 409 });
          } else if (/\/assets\/[^/]+\/preview$/.test(path)) {
            if (fault === 'timeout') {
              const signal = AbortSignal.any([init.signal, AbortSignal.timeout(250)]);
              await new Promise((_, reject) => signal.addEventListener('abort', () => reject(signal.reason), { once: true }));
            }
            if (fault === 'untimed') {
              await new Promise((_, reject) => init.signal.addEventListener('abort', () => reject(init.signal.reason), { once: true }));
            }
            if (['404', '422', '500'].includes(fault)) {
              response = Response.json({ detail: 'audit: HTTP ' + fault }, { status: Number(fault) });
            }
            if (fault === 'invalid') {
              response = new Response('audit: unusable JPEG', { headers: { 'Content-Type': 'image/jpeg', ETag: '"audit-invalid"' } });
            }
          }
          response ??= await fetchImpl(url, init);
          sample.status = response.status;
          sample.ttfb = performance.now() - log.start;
          const body = response.blob.bind(response);
          response.blob = async () => {
            const blob = await body();
            sample.body = performance.now() - log.start;
            sample.bytes = blob.size;
            return blob;
          };
          if (path === '/api/image-open/assets' && response.ok && ['stale-revision', 'expired'].includes(fault)) {
            const asset = await response.json();
            if (fault === 'expired') await fetchImpl(api + '/fixture/expire/' + asset.id, { method: 'POST' });
            else asset.sourceRev = 'audit-stale-revision';
            return Response.json(asset);
          }
          return response;
        } catch (error) {
          sample.error = error.name;
          sample.failed = performance.now() - log.start;
          throw error;
        }
      };
      const bitmap = window.createImageBitmap;
      window.createImageBitmap = async (...args) => {
        const start = performance.now();
        try { return await bitmap(...args); }
        finally { log.decoded.push({ ms: performance.now() - start, mime: args[0]?.type }); }
      };
      const WorkerImpl = window.Worker;
      window.Worker = class extends WorkerImpl {
        constructor(...args) {
          super(...args);
          this.addEventListener('message', ({ data }) => {
            if (data.type === 'phase' || data.type === 'pixels' || data.type === 'done'
                || (data.type === 'preview' && !log.phases.some(phase => phase.type === 'preview'))) {
              log.phases.push({ type: data.type, stage: data.stage, at: performance.now() - log.start });
            }
          });
        }
      };
    }, { fault, api });
    const direct = fault.startsWith('asset-');
    if (direct) {
      const asset = await fixtureAsset();
      if (fault === 'asset-expired') await fetch(api + '/fixture/expire/' + asset.id, { method: 'POST' });
      if (fault === 'asset-missing') asset.id = '0'.repeat(64);
      await page.evaluate(async asset => {
        try { await window.imageOpenTest.store.openPreviewAsset(asset); }
        catch (error) { window.audit.directError = { status: error.status, message: error.message }; }
      }, asset);
    } else {
      await (await page.$('input[type=file]')).uploadFile(source);
      if (fault === 'untimed') {
        await page.waitForFunction(() => window.audit.http.some(r => r.path.endsWith('/preview')));
        await delay(2000);
        await page.evaluate(() => {
          window.audit.waited = window.imageOpenTest.store.imageLoad.active;
          window.imageOpenTest.store.stopImageLoad();
        });
      }
    }
    await page.waitForFunction(() => {
      const store = window.imageOpenTest.store;
      return store.recs.length > 0 && !store.imageLoad.active
        && (store.recs[0].thumb || store.recs[0].status.startsWith('解码失败') || store.recs[0].status.startsWith('已停止'));
    }, { timeout: 60000 });
    return await page.evaluate(fault => {
      const store = window.imageOpenTest.store;
      const rec = store.recs[0];
      return { fault, ...window.audit, done: performance.now() - window.audit.start, route: rec.route, status: rec.status,
        detailDiv: rec.detailDiv, layout: rec.layout, linkNote: rec.linkNote, error: store.error,
        verified: rec.serverSourceVerified, width: rec.thumb?.width, height: rec.thumb?.height,
        plan: rec.previewPlan && { mode: rec.previewPlan.mode, limits: rec.previewPlan.limits, requestedDiv: rec.previewPlan.requestedDiv } };
    }, fault);
  } finally {
    await page.close();
  }
}

async function main() {
  const browser = await launchBrowser();
  try {
    const source = process.argv[2];
    const cases = ['asset-expired', 'asset-missing', 'normal', 'normal', 'normal', '404', '404', '404',
      '422', '500', 'timeout', 'invalid', 'expired', 'resolve409', 'stale-revision', 'untimed', 'normal'];
    const frontend = [];
    for (const fault of cases) {
      const row = await browserCase(browser, fault, source);
      const statuses = row.http.filter(r => r.path.endsWith('/preview')).map(r => r.status ?? r.error);
      console.log(fault, row.route, row.width, statuses, row.directError?.status);
      frontend.push(row);
    }
    for (const row of frontend) {
      if (row.fault === 'normal') assert.equal(row.plan?.mode, 'whole-jpeg');
      if (row.fault === '422') assert.equal(row.plan?.mode, 'tiles');
      if (row.fault === 'untimed') assert.ok(row.waited && !row.width);
      if (row.fault === 'asset-expired') assert.equal(row.directError?.status, 410);
      if (row.fault === 'asset-missing') assert.equal(row.directError?.status, 404);
    }
    const server = await serverMatrix();
    await fs.writeFile(process.env.PREVIEW_AUDIT_OUT || '.e2e/fixtures/preview-audit.json',
      JSON.stringify({ browser: await browser.version(), frontend, server }, null, 2));
  } finally {
    await browser.close();
  }
}

main().catch(error => { console.error(error); process.exitCode = 1; });
