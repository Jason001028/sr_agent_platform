// Viewer test with native-DN detector output and a deterministic PAN surrogate.
const assert = require('node:assert/strict');
const { execFileSync } = require('node:child_process');
const fs = require('node:fs');
const http = require('node:http');
const path = require('node:path');
const { launchBrowser } = require('./launchBrowser');

const root = path.resolve(__dirname, '..');
const dist = path.join(root, 'frontend', 'dist');
const output = path.join(__dirname, 'artifacts', 'structured-corruption');
const fixture = JSON.parse(execFileSync(process.env.SR_E2E_PYTHON || 'python', ['-c', [
  'import base64, io, json, numpy as np',
  'from backend.tests.test_structured_corruption import scene, read_array, detect, Options, Image',
  'clean, damaged, _ = scene(); h, w = damaged.shape',
  'results = {name: detect(read_array(dn), (0, 0, w, h), Options()) for name, dn in (("damaged", damaged), ("clean", clean))}',
  'def jpg(dn):\n dst = io.BytesIO(); Image.fromarray(np.clip(dn.astype(float)/60, 0, 255).astype("uint8")).save(dst, "JPEG"); return base64.b64encode(dst.getvalue()).decode()',
  'print(json.dumps({"width":w,"height":h,"results":results,"images":{"damaged":jpg(damaged),"clean":jpg(clean)}}))',
].join('\n')], { cwd: root, encoding: 'utf8', maxBuffer: 4 * 1024 * 1024 }));

const mime = { '.html': 'text/html', '.js': 'text/javascript', '.css': 'text/css', '.svg': 'image/svg+xml' };
const expected = { sceneId: 'damaged', sourceRevision: 'fixture-v1', sourceWidth: fixture.width, sourceHeight: fixture.height };
let call;
const server = http.createServer(async (req, res) => {
  const url = new URL(req.url, 'http://localhost');
  if (url.pathname === '/api/diff/analyze') {
    let request = '';
    for await (const bytes of req) request += bytes;
    call = JSON.parse(request);
    res.setHeader('Content-Type', 'application/json');
    res.end(JSON.stringify({ status: 'running', id: call.image.sceneId }));
    return;
  }
  if (url.pathname.startsWith('/api/diff/structured/')) {
    const sceneId = url.pathname.split('/').at(-1);
    res.setHeader('Content-Type', 'application/json');
    res.end(JSON.stringify({ id: sceneId, status: 'completed', regions: fixture.results[sceneId],
      scannedBounds: [0, 0, fixture.width, fixture.height],
      source: { sceneId, width: fixture.width, height: fixture.height, sourceRevision: 'fixture-v1' } }));
    return;
  }
  if (url.pathname === '/api/queue/events') {
    res.writeHead(200, { 'Content-Type': 'text/event-stream', 'Cache-Control': 'no-cache' });
    res.write(': fixture\n\n');
    return;
  }
  if (url.pathname === '/api/queue') {
    res.writeHead(200, { 'Content-Type': 'application/json' }).end(JSON.stringify({ tasks: [] }));
    return;
  }
  if (url.pathname.startsWith('/api/')) {
    res.writeHead(404, { 'Content-Type': 'application/json' }).end('{}');
    return;
  }
  let file = path.join(dist, decodeURIComponent(url.pathname));
  if (!fs.existsSync(file) || fs.statSync(file).isDirectory()) file = path.join(dist, 'index.html');
  res.setHeader('Content-Type', mime[path.extname(file)] || 'application/octet-stream');
  res.end(fs.readFileSync(file));
});

async function run() {
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  let browser;
  try {
    browser = await launchBrowser();
    const page = await browser.newPage();
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    await page.setViewport({ width: 1600, height: 1100, deviceScaleFactor: 1 });
    await page.goto(`http://127.0.0.1:${server.address().port}/viewer`);
    const trigger = '.corruption-trigger';
    await page.waitForSelector(trigger);
    const markup = await page.$eval(trigger, button => [button.getAttribute('aria-disabled'),
      button.parentElement.previousElementSibling.querySelector('button').textContent.trim(),
      button.parentElement.nextElementSibling.className]);
    assert.deepEqual(markup, ['true', '自动巡览', 'tb-sep']);

    async function add(sceneId) {
      await page.evaluate(async ({ encoded, sceneId }) => {
        const app = document.querySelector('#app').__vue_app__;
        const viewer = app.config.globalProperties.$pinia._s.get('viewer');
        window.testViewer = viewer;
        const jpeg = await fetch(`data:image/jpeg;base64,${encoded}`).then(r => r.blob());
        viewer.addFiles([new File([jpeg], `PAN_${sceneId}.jpg`)]);
      }, { encoded: fixture.images[sceneId], sceneId });
      await page.waitForFunction(name => testViewer.recs.some(r => r.name === name && r.src && r.thumb), {}, `PAN_${sceneId}.jpg`);
      await page.evaluate(async sceneId => {
        const viewer = testViewer;
        const rec = viewer.recs.find(r => r.name === `PAN_${sceneId}.jpg`);
        rec.sceneId = sceneId;
        rec.srcRev = 'fixture-v1';
        rec.stageKind = 'input';
        await viewer.activate(rec.id);
      }, sceneId);
      await page.waitForFunction(() => document.querySelector('.corruption-trigger').getAttribute('aria-disabled') === 'false');
      const acknowledgement = await page.$('::-p-aria(知道了)');
      if (acknowledgement) await acknowledgement.click();
    }

    await add('damaged');
    await page.click(trigger);
    const issued = performance.now();
    await page.click('.corruption-fields button');
    await page.waitForFunction(() => document.querySelectorAll('.corruption-list li').length === 6);
    console.log(`Fixture submit to visible candidates: ${Math.round(performance.now() - issued)} ms`);
    assert.deepEqual(call.image, expected);
    assert.equal(call.strategy, 'structured_corruption');
    await page.evaluate(() => {
      const p = testViewer.panes[0];
      testViewer.stopViewAnim();
      testViewer.setPaneView(p.side, { scale: 1, ox: -40, oy: -35 });
    });

    const sample = async (x, y) => page.evaluate(({ x, y }) => {
      const p = testViewer.panes[0];
      const canvas = document.querySelector('.view-canvas');
      const box = canvas.getBoundingClientRect();
      const left = Math.floor(p.rect.x + p.view.ox + (x+.5)*p.rec.thumb.width/p.rec.W);
      const top = Math.floor(p.rect.y + p.view.oy + (y+.5)*p.rec.thumb.height/p.rec.H);
      return { rgb: [...canvas.getContext('2d').getImageData(left, top, 1, 1).data],
        x: box.left + left + .5, y: box.top + top + .5 };
    }, { x, y });

    const waitFrame = () => page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
    await waitFrame();
    const control = await sample(201, 477);
    const line = await sample(201, 478);
    assert.notEqual(line.rgb[0], line.rgb[2]);
    assert.equal(control.rgb[0], control.rgb[2]);
    const overlay = await sample(510, 550);
    assert.notEqual(overlay.rgb[0], overlay.rgb[2]);
    await page.click('.corruption-toggle input');
    await waitFrame();
    assert.equal((await sample(201, 478)).rgb[0], (await sample(201, 478)).rgb[2]);
    await page.click('.corruption-toggle input');
    await page.mouse.click(line.x, line.y);
    await page.waitForSelector('.corruption-details');
    assert.match(await page.$eval('.corruption-details', el => el.textContent), /水平亮线.*63 px²/s);
    fs.mkdirSync(output, { recursive: true });
    await page.screenshot({ path: path.join(output, 'overlay.png') });
    await page.keyboard.press('Escape');
    await page.mouse.click(overlay.x, overlay.y);
    await page.waitForFunction(() => document.querySelector('.corruption-details')?.textContent.includes('矩形缺损'));
    await page.screenshot({ path: path.join(output, 'cross-tile.png') });
    await page.keyboard.press('Escape');
    await page.evaluate(() => {
      const p = testViewer.panes[0];
      testViewer.setPaneView(p.side, { scale: 1, ox: -580, oy: -360 });
    });
    await waitFrame();
    const vertical = await sample(958, 840);
    assert.notEqual(vertical.rgb[0], vertical.rgb[2]);
    const nextColumn = await sample(959, 840);
    assert.equal(nextColumn.rgb[0], nextColumn.rgb[2]);
    await page.mouse.click(vertical.x, vertical.y);
    await page.waitForFunction(() => document.querySelector('.corruption-details')?.textContent.includes('垂直亮线'));
    await page.screenshot({ path: path.join(output, 'vertical-line.png') });
    await page.keyboard.press('Escape');
    await page.evaluate(() => {
      const p = testViewer.panes[0];
      const size = p.rec.thumb;
      const scale = Math.min(p.rect.w/size.width, p.rect.h/size.height);
      testViewer.setPaneView(p.side, { scale, ox: (p.rect.w-size.width*scale)/2, oy: (p.rect.h-size.height*scale)/2 });
    });
    await waitFrame();
    await page.screenshot({ path: path.join(output, 'overview.png') });

    await add('clean');
    await page.click(trigger);
    await page.click('.corruption-fields button');
    await page.waitForFunction(() => document.querySelector('.corruption-panel')?.textContent.includes('未发现疑似缺损'));
    await page.screenshot({ path: path.join(output, 'clean.png') });
    await page.evaluate(async () => {
      const viewer = testViewer;
      const panes = ['damaged', 'clean'].map(scene => viewer.recs.find(r => r.sceneId === scene).id);
      await viewer.openPreviewPair(...panes);
    });
    await page.click(trigger);
    await page.click('.corruption-fields button');
    await page.waitForFunction(() => document.querySelectorAll('.corruption-list li').length === 6);
    assert.equal(call.image.sceneId, 'damaged');
    await page.evaluate(() => testViewer.setActiveSide('B'));
    await page.waitForSelector('.corruption-panel', { hidden: true });
    await page.click(trigger);
    await page.click('.corruption-fields button');
    await page.waitForFunction(() => document.querySelector('.corruption-panel')?.textContent.includes('未发现疑似缺损'));
    assert.equal(call.image.sceneId, 'clean');
    assert.deepEqual(errors, []);
    console.log('Structured corruption Viewer checks passed. Screenshots:', output);
  } finally {
    if (browser) await browser.close();
    server.close();
  }
}

run().catch(error => { console.error(error); process.exitCode = 1; });
