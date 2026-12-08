// Run against a production build. Uses local sample rasters and a delayed preview fixture.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { launchBrowser, startStaticServer } = require('./vue-lib');

const main = '[data-e2e="cmp-primary"]';
const arrow = '[data-e2e="cmp-open"]';
const modePanel = '#compare-mode-popover';
const capsule = '[data-e2e="click-compare"]';
const more = '[data-e2e="click-compare-more"]';
const imagePanel = '#click-compare-images';

(async () => {
  const server = await startStaticServer({ dist: path.join(__dirname, '../frontend/dist') });
  let browser;
  try {
    browser = await launchBrowser();
    const page = await browser.newPage();
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    await page.setViewport({ width: 1440, height: 930 });
    await page.evaluateOnNewDocument(() => {
      localStorage.setItem('sr.previewDiv', '16');
      const fetchReal = window.fetch;
      window.fetch = (source, init) => {
        const url = new URL(source, location.href);
        const route = url.pathname;
        if (/\/api\/scenes\/[^/]+\/siblings$/.test(route)) {
          const item = (id, kind, name) => ({ id, kind, name, exists: true, hasPreview: false, W: 1024, H: 1024 });
          const old = url.searchParams.get('suffix') === 'old';
          const items = old ? [item('old', 'product', 'PAN_old.tif')] : [
            item('pan', 'input', 'PAN.tif'), item('sr', 'product', 'PAN_SR.tif'), item('nosr', 'nosr', 'PAN_NOSR.tif'),
          ];
          if (!old && window.extraCompareOption) {
            items.push(item('remote-extra', 'product', 'PAN_extra.tif'));
            for (let i = 1; i <= 7; i++) items.push(item(`remote-version-${i}`, 'product', `PAN_version_${i}.tif`));
          }
          return Promise.resolve(Response.json({ sceneId: 'pan', lqPath: '/fixture/same-scene',
            suffix: old ? 'old' : 'SR', suffixFrom: 'query', items }));
        }
        if (route === '/api/scenes/remote-extra/preview') {
          return Promise.resolve(new Response(window.comparePreview, { headers: { 'Content-Type': 'image/jpeg' } }));
        }
        if (route === '/pending-compare-preview.jpg') {
          window.lazyRequests = (window.lazyRequests ?? 0) + 1;
          return new Promise(resolve => {
            window.releaseComparePreview = () => resolve(new Response(window.comparePreview, { headers: { 'Content-Type': 'image/jpeg' } }));
          });
        }
        if (route === '/api/queue') return Promise.resolve(Response.json({ tasks: [] }));
        if (route === '/api/queue/events') {
          const stream = new ReadableStream({ start(controller) {
            controller.enqueue(new TextEncoder().encode(': fixture connected\n\n'));
          } });
          return Promise.resolve(new Response(stream, { headers: { 'Content-Type': 'text/event-stream' } }));
        }
        if (route.startsWith('/api/')) return Promise.resolve(Response.json({}, { status: 404 }));
        return fetchReal(source, init);
      };
    });
    await page.goto(server.url + '/viewer', { waitUntil: 'domcontentloaded' });
    await page.waitForSelector(main);
    assert.ok(await page.$(main + ' svg'), '点选对比保留堆叠图标');
    assert.equal(await page.$('[data-e2e="preview-div"]'), null);
    const { pan, nosr, old, lazy } = await page.evaluate(async () => {
      const v = document.querySelector('#app').__vue_app__.config.globalProperties.$pinia._s.get('viewer');
      window.compareFixture = v;
      const jpeg = async url => {
        const bitmap = await createImageBitmap(await (await fetch(url)).blob());
        const canvas = document.createElement('canvas');
        canvas.width = bitmap.width; canvas.height = bitmap.height;
        canvas.getContext('2d').drawImage(bitmap, 0, 0);
        bitmap.close();
        return new Promise(resolve => canvas.toBlob(resolve, 'image/jpeg', .93));
      };
      const original = await jpeg('/demo_pan.webp');
      const reference = await jpeg('/demo_nosr.webp');
      const sceneDir = '/fixture/same-scene';
      const common = { W: 1024, H: 1024, sceneDir, srcRev: 'v1' };
      await v.openSceneJpg({ ...common, name: 'PAN.tif', sceneId: 'pan', stageKind: 'input' }, original);
      const pan = v.activeId;
      await v.openSceneJpg({ ...common, name: 'PAN_NOSR.tif', sceneId: 'nosr', stageKind: 'nosr' }, reference);
      const nosr = v.activeId;
      await v.openSceneJpg({ ...common, name: 'PAN_old.tif', sceneId: 'old', stageKind: 'product', stageSuffix: 'old' }, reference);
      const old = v.activeId;
      window.comparePreview = original;
      const lazy = v.insertSceneCard({ ...common, name: 'PAN_SR.tif', sceneId: 'sr', stageKind: 'product', stageSuffix: 'SR' },
        { id: 'sr', name: 'PAN_SR.tif', W: 1024, H: 1024, srcRev: 'v1',
          jpgUrl: '/pending-compare-preview.jpg', hasPreview: true, previewDiv: v.previewDiv });
      await v.activate(pan);
      v.setCtxRailOpen(false);
      v.toast = '';
      return { pan, nosr, old, lazy };
    });
    const geometry = () => page.evaluate(() => {
      const stage = document.querySelector('.viewer-body > .stage').getBoundingClientRect();
      const canvas = document.querySelector('.view-canvas');
      const toolbar = document.querySelector('.toolbar');
      return [stage.x, stage.y, stage.width, stage.height, canvas.width, canvas.height, toolbar.clientHeight];
    });
    const snapshot = () => page.evaluate(() => {
      const v = window.compareFixture;
      const { scale, ox, oy } = v.view;
      const { w, h } = v.canvasSize;
      const thumb = v.activeRec.thumb;
      return [((w / 2) - ox) / (thumb.width * scale), ((h / 2) - oy) / (thumb.height * scale), thumb.width * scale / w];
    });
    const settled = selector => page.waitForFunction(selector => {
      const el = document.querySelector(selector);
      if (!el || el.hasAttribute('data-sidebar-moving')
        || el.getAnimations().some(animation => animation.playState === 'running')) return false;
      if (el.classList.contains('compare-popover')) {
        const style = getComputedStyle(el);
        return style.opacity === '1' && style.transform === 'none';
      }
      return true;
    }, {}, selector);
    await settled('.ctx-rail');
    assert.equal(await page.evaluate(() => window.compareFixture.previewDiv), 1);
    const initial = await geometry();
    const initialView = await snapshot();
    const shots = process.env.SR_CLICK_COMPARE_SHOTS;
    async function shot(name) {
      if (!shots) return;
      fs.mkdirSync(shots, { recursive: true });
      await page.mouse.move(3, 3);
      await page.screenshot({ path: path.join(shots, name + '.png') });
    }
    await shot('01-toolbar');
    await page.focus(arrow);
    await page.keyboard.press('Enter');
    await page.waitForSelector(modePanel, { visible: true });
    await settled(modePanel);
    await page.waitForFunction(selector => document.querySelector(selector)?.contains(document.activeElement), {}, modePanel);
    assert.deepEqual(await geometry(), initial);
    assert.deepEqual(await snapshot(), initialView);
    assert.equal(await page.$eval(modePanel, el => Math.round(el.getBoundingClientRect().width)), 306);
    assert.deepEqual(await page.$$eval(modePanel + ' .cmp-mode', items => items.map(el => el.textContent.trim())),
      ['点选对比', '分屏对比', '交替对比', '退出对比']);
    await shot('02-modes');
    await page.keyboard.press('Escape');
    await page.waitForSelector(modePanel, { hidden: true });
    assert.ok(await page.$eval(arrow, el => el === document.activeElement));
    await page.click(arrow);
    await page.$eval(arrow, el => el.click());
    await page.waitForSelector(modePanel, { hidden: true });
    assert.deepEqual(await geometry(), initial);

    await page.click(main);
    await page.waitForSelector(capsule);
    await settled(main);
    const quick = id => `${capsule} .click-pair button[data-rec-id="${id}"]`;
    assert.ok(await page.$(quick(pan)));
    assert.ok(await page.$(quick(nosr)));
    await shot('03-pair');
    await page.evaluate(() => {
      const v = window.compareFixture;
      v.view.scale *= 1.7; v.view.ox -= 84; v.view.oy += 41;
      v.renderTick++;
    });
    const view = await snapshot();
    await page.click(quick(nosr));
    await page.waitForFunction(id => window.compareFixture.activeId === id, {}, nosr);
    const moved = await snapshot();
    assert.ok(moved.every((value, index) => Math.abs(value - view[index]) < 1e-6));
    await page.click(arrow);
    await settled(modePanel);
    await page.waitForSelector(`${modePanel} [data-scene-key="nosr"][aria-pressed="true"]`);
    assert.deepEqual(await page.$$eval(modePanel + ' .cmp-scene', items => items.map(el => el.textContent.trim())),
      ['输入影像', '本轮超分产物', 'NOSR', 'old']);
    const layout = await page.$eval(modePanel, el => {
      const box = el.getBoundingClientRect();
      const rows = [...el.querySelectorAll('.cmp-mode')].map(row => row.getBoundingClientRect().height);
      const cards = [...el.querySelectorAll('.cmp-scene')].map(card => card.getBoundingClientRect());
      const grid = el.querySelector('.compare-scene-grid');
      return { width: box.width, radius: getComputedStyle(el).borderRadius, rows,
        twoColumns: cards[0].top === cards[1].top && cards[2].top === cards[3].top && cards[0].left === cards[2].left,
        cardHeight: cards[0].height, gap: getComputedStyle(grid).gap };
    });
    assert.deepEqual(layout, { width: 306, radius: '11px', rows: [32, 32, 32, 32], twoColumns: true, cardHeight: 36, gap: '5px' });
    assert.equal(await page.$eval('[data-e2e="cmp-current-image"]', el => el.textContent.trim()), '当前影像 · NOSR');
    assert.deepEqual(await snapshot(), moved);
    await shot('p1-compare-popover');
    if (shots) {
      const bounds = await page.$eval(modePanel, el => {
        const { x, y, width, height } = el.getBoundingClientRect();
        const trigger = document.querySelector('.compare-split-button').getBoundingClientRect();
        return { x: x - 16, y: Math.max(0, trigger.top - 12), width: width + 32,
          height: y + height + 18 - Math.max(0, trigger.top - 12) };
      });
      await page.screenshot({ path: path.join(shots, 'p1-compare-detail.png'), clip: bounds });
    }
    await page.click(`${modePanel} [data-scene-key="pan"]`);
    await page.waitForFunction(id => window.compareFixture.activeId === id, {}, pan);
    await page.click(quick(nosr));
    await page.waitForFunction(id => window.compareFixture.activeId === id, {}, nosr);
    await page.click(more);
    await settled(imagePanel);
    assert.deepEqual(await geometry(), initial);
    assert.equal(await page.$eval(imagePanel, el => Math.round(el.getBoundingClientRect().width)), 246);
    assert.equal(await page.$$eval(imagePanel + ' button', buttons => buttons.length), 4);
    await shot('04-images');
    await page.click(`${imagePanel} button[data-rec-id="${old}"]`);
    await page.waitForFunction(id => window.compareFixture.activeId === id, {}, old);
    await page.waitForSelector(imagePanel, { hidden: true });
    assert.ok(await page.$(quick(old)));

    await page.click(more);
    await page.click(`${imagePanel} button[data-rec-id="${lazy}"]`);
    await page.waitForFunction(() => window.releaseComparePreview);
    assert.equal(await page.evaluate(() => window.compareFixture.activeId), old);
    assert.equal(await page.evaluate(() => window.compareFixture.overlay.visible), false);
    await page.click(quick(nosr));
    await page.evaluate(() => window.releaseComparePreview());
    await page.waitForFunction(id => window.compareFixture.recs.find(rec => rec.id === id)?.thumb, {}, lazy);
    assert.equal(await page.evaluate(() => window.compareFixture.activeId), nosr);
    assert.equal(await page.evaluate(() => window.lazyRequests), 1);
    await page.click(more);
    await page.click(`${imagePanel} button[data-rec-id="${lazy}"]`);
    await page.waitForFunction(id => window.compareFixture.activeId === id, {}, lazy);
    assert.equal(await page.evaluate(() => window.lazyRequests), 1);

    await page.setViewport({ width: 1050, height: 670 });
    await page.click(more);
    await settled(imagePanel);
    assert.ok(await page.$eval(imagePanel, el => {
      const panel = el.getBoundingClientRect(), stage = el.closest('.stage').getBoundingClientRect();
      return panel.left >= stage.left && panel.right <= stage.right && panel.bottom <= stage.bottom;
    }));
    await page.click('.view-canvas');
    await page.waitForSelector(imagePanel, { hidden: true });
    const narrow = await geometry();
    await page.emulateMediaFeatures([{ name: 'prefers-reduced-motion', value: 'reduce' }]);
    await page.click(arrow);
    await settled(modePanel);
    assert.ok(await page.$eval(modePanel, el => getComputedStyle(el).transitionDuration.split(',').every(duration => parseFloat(duration) < .001)));
    assert.ok(await page.$eval(modePanel, el => {
      const rect = el.getBoundingClientRect();
      return rect.left >= 0 && rect.right <= innerWidth && rect.bottom <= innerHeight;
    }));
    assert.deepEqual(await geometry(), narrow);
    await page.keyboard.press('Escape');
    await page.waitForSelector(modePanel, { hidden: true });
    await page.emulateMediaFeatures([]);
    await page.setViewport({ width: 1440, height: 930 });
    await page.click(arrow);
    await page.click('[data-e2e="cmp-mode-split"]');
    await page.waitForSelector('[data-e2e="cmp-divider"]');
    await page.evaluate(id => window.compareFixture.activate(id, 'B'), nosr);
    await page.waitForFunction(id => window.compareFixture.paneB === id, {}, nosr);
    await page.waitForSelector(modePanel, { hidden: true });
    assert.equal(await page.$(capsule), null);
    await shot('05-split');
    await page.click(main);
    await page.waitForSelector(capsule);
    await page.evaluate(id => window.compareFixture.activate(id), pan);
    await page.click(arrow);
    await page.click('[data-e2e="cmp-mode-flicker"]');
    await page.waitForSelector('[data-e2e="flicker-capsule"]', { visible: true });
    assert.equal(await page.$(capsule), null);
    await page.waitForFunction(() => window.compareFixture.flickerReady);
    const sample = await page.$eval('.view-canvas', el =>
      Array.from(el.getContext('2d').getImageData(el.width / 2, el.height / 2, 8, 8).data));
    await page.click('[data-e2e="flicker-play"]');
    await page.waitForFunction(sample => {
      if (!window.compareFixture.flickerShowingAlt) return false;
      const el = document.querySelector('.view-canvas');
      const pixels = el.getContext('2d').getImageData(el.width / 2, el.height / 2, 8, 8).data;
      return pixels[3] === 255 && pixels.some((byte, index) => byte !== sample[index]);
    }, {}, sample);
    await page.evaluate(() => { window.extraCompareOption = true; });
    await page.click(arrow);
    await page.waitForSelector(`${modePanel} [data-scene-key="remote-extra"]`);
    assert.equal(await page.$$eval(modePanel + ' .cmp-scene', items => items.length), 12);
    assert.ok(await page.$eval(modePanel, el => el.clientHeight <= 410 && el.scrollHeight > el.clientHeight));
    await page.click(`${modePanel} [data-scene-key="remote-extra"]`);
    await page.waitForFunction(() => window.compareFixture.activeRec?.sceneId === 'remote-extra');
    await page.click(main);
    await page.waitForSelector(capsule);
    await page.click(main);
    await page.waitForSelector(capsule, { hidden: true });
    assert.equal(await page.evaluate(() => window.compareFixture.compareMode), 'off');
    assert.deepEqual(errors, []);
    console.log('Click compare: geometry, keyboard, cached preview, latest selection, split and flicker pixels verified.');
  } finally {
    await browser?.close();
    server.close();
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
