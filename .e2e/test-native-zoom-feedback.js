// Run with serve-local-load.mjs and serve-image-open-api.py. Tile responses are
// generated in the browser to control when L0 reaches the production renderer.
const assert = require('node:assert/strict');
const { launchBrowser } = require('./launchBrowser');

async function main() {
  const browser = await launchBrowser();
  try {
    const page = await browser.newPage();
    await page.setViewport({ width: 1440, height: 880 });
    await page.goto('http://127.0.0.1:5179/tests/image-open.html?tileDebug=1');
    await page.waitForFunction(() => window.imageOpenTest);
    await page.evaluate(async () => {
      const asset = await (await fetch('http://127.0.0.1:8766/api/image-open/assets', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ path: 'X:\\native-source.tif' }),
      })).json();
      const info = { width: asset.W, height: asset.H, tileSize: 512, maxLevel: 3,
        band: 1, band_count: 1, layout: 'strip', block_size: [asset.W, 1], overviews: [],
        dtype: 'uint16', sourceVersion: asset.sourceRev, rasterVersion: 'fixture', stretchVersion: 'equal' };
      const fetchOriginal = window.fetch;
      window.holdNativeTiles = false;
      window.fetch = async (url, options) => {
        const { pathname } = new URL(url, location.href);
        if (pathname.endsWith('/tiles')) return Response.json(info);
        const match = pathname.match(/\/tiles\/(\d+)\/(\d+)\/(\d+)$/);
        if (!match) return fetchOriginal(url, options);
        const [level, tileX, tileY] = match.slice(1).map(Number);
        while (level === 0 && window.holdNativeTiles && !options?.signal?.aborted) {
          await new Promise(resolve => setTimeout(resolve, 20));
        }
        const step = 2 ** level, span = step * info.tileSize;
        const x = tileX * span, y = tileY * span;
        const sourceWidth = Math.min(span, info.width - x), sourceHeight = Math.min(span, info.height - y);
        const width = Math.ceil(sourceWidth / step), height = Math.ceil(sourceHeight / step);
        const tile = { ...info, level, tileX, tileY, x, y, sourceWidth, sourceHeight, width, height,
          resampling: 'nearest', decodedBytes: width * height * 4 };
        const canvas = Object.assign(document.createElement('canvas'), { width, height });
        canvas.getContext('2d').fillRect(0, 0, width, height);
        const blob = await new Promise(resolve => canvas.toBlob(resolve));
        return new Response(blob, { headers: { 'X-SR-Tile': JSON.stringify(tile) } });
      };
      await window.imageOpenTest.store.openPreviewAsset(asset);
      window.holdNativeTiles = true;
    });
    const trigger = '[data-e2e="native-zoom"]';
    const status = (expected) => page.waitForFunction(
      text => document.querySelector('.sb-status')?.textContent.includes(text), {}, expected);
    const loading = '\u6b63\u5728\u52a0\u8f7d\u539f\u751f\u7ec6\u8282';
    const ready = 'L0 \u5df2\u5c31\u7eea';
    await page.waitForSelector(trigger, { timeout: 5000 }).catch(async error => {
      const detail = await page.evaluate(() => {
        const { activeRec } = window.imageOpenTest.store;
        return { status: activeRec?.status, error: activeRec?.linkNote, tiled: !!activeRec?.tileSource,
          paintedMode: activeRec?.paintedMode, text: document.querySelector('.sb-status')?.textContent };
      });
      throw new Error(JSON.stringify(detail), { cause: error });
    });
    assert.match(await page.$eval(trigger, el => getComputedStyle(el.querySelector('.app-icon')).maskImage), /maximize\.svg/);
    await page.$eval(trigger, button => {
      const { store } = window.imageOpenTest;
      window.nativeTransition = new Promise(resolve => {
        button.addEventListener('click', () => {
          const pane = store.panes.find(pane => pane.active);
          const { w, h } = pane.rect;
          const { W, H, thumb } = pane.rec;
          const scale = Math.max(W / thumb.width, H / thumb.height) / Math.min(devicePixelRatio || 1, 2);
          const atCenter = view => [(w / 2 - view.ox) / view.scale, (h / 2 - view.oy) / view.scale];
          const anchor = atCenter(pane.view);
          const start = pane.view.scale;
          let drift = 0;
          let intermediate = 0;
          const sample = () => {
            const view = store.view;
            const current = atCenter(view);
            drift = Math.max(drift, Math.hypot(current[0] - anchor[0], current[1] - anchor[1]));
            if (view.scale > start && view.scale < scale) intermediate++;
            if (store.viewAnimating) requestAnimationFrame(sample);
            else resolve({ drift, intermediate, scale, final: view.scale });
          };
          requestAnimationFrame(sample);
        }, { capture: true, once: true });
      });
    });
    await page.click(trigger);
    await page.waitForSelector('.native-zoom-cue');
    await status(loading);
    const transition = await page.evaluate(() => window.nativeTransition);
    assert.ok(transition.intermediate > 0, 'native zoom must paint intermediate scales');
    assert.ok(transition.drift < 1e-8, 'the image position under the pane centre must stay fixed');
    assert.equal(transition.final, transition.scale);
    assert.equal(await page.$eval('.view-canvas', canvas =>
      canvas.getContext('2d').getImageData(canvas.width / 2, canvas.height / 2, 1, 1).data[3]), 255);
    await page.waitForSelector('.native-zoom-cue', { hidden: true });
    await page.evaluate(() => { window.holdNativeTiles = false; });
    await status(ready);
    await page.evaluate(() => {
      window.nativeStatusChanges = [];
      const status = document.querySelector('.sb-status');
      new MutationObserver(() => window.nativeStatusChanges.push(status.textContent))
        .observe(status, { subtree: true, childList: true, characterData: true });
    });
    await page.emulateMediaFeatures([{ name: 'prefers-reduced-motion', value: 'reduce' }]);
    await page.click(trigger);
    await status(ready);
    await page.waitForFunction(() => !document.querySelector('.native-zoom-cue'));
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
    assert.equal(await page.evaluate(text => window.nativeStatusChanges.some(value => value.includes(text)), loading), false);
    const reduced = await page.$eval(trigger, button => {
      const { store } = window.imageOpenTest;
      const { scale, ox, oy } = store.view;
      const { w, h } = store.activePaneRect();
      store.setPaneView('A', { scale: scale / 2, ox: (ox + w / 2) / 2, oy: (oy + h / 2) / 2 });
      button.click();
      return { exact: store.view.scale === scale, animating: store.viewAnimating };
    });
    assert.deepEqual(reduced, { exact: true, animating: false });
    const bounds = await page.$eval('.view-canvas', canvas => {
      const rect = canvas.getBoundingClientRect();
      return { x: rect.left + rect.width / 2, y: rect.top + rect.height / 2 };
    });
    await page.mouse.move(bounds.x, bounds.y);
    await page.mouse.wheel({ deltaY: 180 });
    await page.waitForFunction(() => !document.querySelector('.sb-status')?.textContent.includes('1:1'));
    await page.emulateMediaFeatures([{ name: 'prefers-reduced-motion', value: 'no-preference' }]);
    const interrupted = await page.evaluate(async () => {
      const { store } = window.imageOpenTest;
      store.zoomNative();
      const started = store.viewAnimating;
      await new Promise(resolve => requestAnimationFrame(resolve));
      store.onPan(37, 12);
      const afterPan = { ...store.view };
      await new Promise(resolve => setTimeout(resolve, 220));
      return { started, afterPan, final: { ...store.view }, animating: store.viewAnimating };
    });
    assert.equal(interrupted.started, true);
    assert.equal(interrupted.animating, false);
    assert.deepEqual(interrupted.final, interrupted.afterPan);
    await page.evaluate(async () => {
      const { store } = window.imageOpenTest;
      store.setCompareMode('split');
      const canvas = Object.assign(document.createElement('canvas'), { width: 128, height: 128 });
      const blob = await new Promise(resolve => canvas.toBlob(resolve, 'image/jpeg'));
      await store.openLocalImage(new File([blob], 'other.jpg', { type: 'image/jpeg' }), 'B');
      store.setActiveSide('A');
    });
    await page.emulateMediaFeatures([{ name: 'prefers-reduced-motion', value: 'no-preference' }]);
    await page.click(trigger);
    const cue = await page.$eval('.native-zoom-cue', node => Number.parseFloat(node.style.left));
    const center = await page.evaluate(() => window.imageOpenTest.store.activePaneRect().w / 2);
    assert.equal(cue, center);
    await status(ready);
    await page.evaluate(() => window.imageOpenTest.store.setActiveSide('B'));
    await page.waitForFunction(() => !document.querySelector('.sb-status')?.textContent.includes('1:1'));
    await page.evaluate(() => window.imageOpenTest.store.setActiveSide('A'));
    await status(ready);
    console.log('Native viewport feedback passed');
  } finally {
    await browser.close();
  }
}

main().catch(error => { console.error(error); process.exitCode = 1; });

