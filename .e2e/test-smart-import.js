// Run with the production-built image-open fixture. The scene API is stubbed in the page.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { launchBrowser } = require('./launchBrowser');

const key = 'sr.viewer.importTypes.v1';
const panel = '[data-e2e=import-type-panel]';
const submit = panel + ' button[type=submit]';
const inputFor = value => `${panel} input[value=${value}]`;
const cardFor = value => `${panel} label:has(input[value=${value}])`;
const association = '[data-e2e=import-association]';
const associationTrigger = association + ' .association-trigger';
const associationOption = value => `${association} label:has(input[value=${value}])`;

const pressFrames = (page, selector) => page.$eval(selector, el => el.getAnimations()
  .filter(a => a.effect.getKeyframes().some(frame => 'scale' in frame))
  .map(a => ({ duration: a.effect.getTiming().duration, scales: a.effect.getKeyframes().map(frame => Number(frame.scale)) })));

async function center(page, selector) {
  return page.$eval(selector, el => {
    const rect = el.getBoundingClientRect();
    return [rect.left + rect.width / 2, rect.top + rect.height / 2];
  });
}

async function main() {
  const browser = await launchBrowser();
  try {
    const page = await browser.newPage();
    await page.setViewport({ width: 1600, height: 900 });
    await page.goto(process.env.IMPORT_VIEWER_URL || 'http://127.0.0.1:5179/tests/image-open.html');
    await page.waitForFunction(() => window.imageOpenTest || window.__viewer);
    await page.evaluate(() => {
      window.imageOpenTest ??= {
        store: document.querySelector('#app').__vue_app__.config.globalProperties.$pinia._s.get('viewer'),
      };
      const fetchImpl = window.fetch;
      window.importCalls = { active: 0, peak: 0, verified: 0, pixels: 0 };
      window.fetch = async (url, init) => {
        const path = new URL(url, location.href).pathname;
        const log = window.importCalls;
        if (path === '/api/scenes/resolve') {
          const query = JSON.parse(init.body);
          if (!query.source_fingerprint?.samples?.length) return Response.json({}, { status: 409 });
          const stem = query.name.replace(/\.tif$/, '');
          log.active++;
          log.peak = Math.max(log.peak, log.active);
          await new Promise(resolve => setTimeout(resolve, 12));
          log.active--;
          log.verified++;
          return Response.json({ row: { id: stem, name: query.name, srcRev: stem, W: 1024, H: 512 },
            resolved: { dir: '/fixture/' + stem, kind: 'input', sr_capable: true } });
        }
        const match = /\/api\/scenes\/(.+)\/siblings/.exec(path);
        if (match) {
          const stem = decodeURIComponent(match[1]);
          const suffix = new URL(url, location.href).searchParams.get('suffix') ?? 'sr';
          const item = (kind, tail) => ({ kind, id: stem + tail, name: stem + tail + '.tif',
            W: 1024, H: 512, exists: true, srcRev: stem + tail, sizeBytes: 48 });
          return Response.json({ lqPath: '/fixture/' + stem, suffix, items: [
            item('input', ''), item('product', '_' + suffix),
            ...(stem.includes('_missing_') ? [] : [item('nosr', '_nosr')]),
          ] });
        }
        if (/\/preview(?:\/|$)|\/assets(?:\/|$)/.test(path)) log.pixels++;
        if (path.startsWith('/api/')) return Response.json({}, { status: 404 });
        return fetchImpl(url, init);
      };
    });
    const add = (names, drop = false) => page.evaluate(({ names, drop }) => {
      const files = new DataTransfer();
      for (const name of names) files.items.add(new File([new Uint8Array(48)], name + '.tif'));
      if (drop) {
        document.querySelector('.view-canvas').dispatchEvent(new DragEvent('drop', {
          bubbles: true, cancelable: true, dataTransfer: files,
        }));
      } else {
        const input = document.querySelector('input[type=file]');
        input.files = files.files;
        input.dispatchEvent(new Event('change', { bubbles: true }));
      }
    }, { names, drop });
    const count = n => page.waitForFunction(n => window.imageOpenTest.store.recs.length === n, {}, n);
    const stablePanel = () => page.waitForFunction(selector => {
      const element = document.querySelector(selector);
      return element && !/import-panel-(?:enter|leave)/.test(element.className);
    }, {}, panel);
    async function toggle(value, checked) {
      await page.click(cardFor(value));
      await page.waitForFunction((selector, expected) => document.querySelector(selector)?.checked === expected,
        {}, inputFor(value), checked);
    }
    async function screenshot(name) {
      if (!process.env.IMPORT_SCREENSHOT) return;
      const file = path.parse(process.env.IMPORT_SCREENSHOT);
      const dest = name ? path.join(file.dir, file.name + '-' + name + file.ext) : process.env.IMPORT_SCREENSHOT;
      await page.screenshot({ path: dest });
    }
    async function expectChecked(value, checked) {
      assert.equal(await page.$eval(inputFor(value), el => el.checked), checked);
    }
    const canvasWidth = () => page.$eval('.view-canvas', el => el.getBoundingClientRect().width);
    const width = await canvasWidth();
    assert.equal(await page.$eval(associationTrigger, el => el.getAttribute('aria-label')), '关联选择，未设置');
    for (const selector of ['.toolbar button.set-btn', '[data-e2e=ft-layers]']) {
      await page.$eval(selector, button => button.dispatchEvent(new PointerEvent('pointerdown',
        { bubbles: true, pointerId: 50, isPrimary: true, button: 0 })));
      assert.deepEqual(await pressFrames(page, selector), [{ duration: 70, scales: [1, .94] }]);
      await page.evaluate(() => window.dispatchEvent(new Event('blur')));
    }
    await add(['GF07A03_a_L1_PAN', 'GF07A03_b_L1_PAN']);
    await page.waitForSelector(panel + ' button[type=submit]', { visible: true });
    await stablePanel();
    assert.match(await page.$eval(panel, el => el.innerText), /GF 系列 · 8 张 · 4 类/);
    assert.equal(await canvasWidth(), width);
    await count(0);
    const product = cardFor('product');
    await page.mouse.move(...await center(page, product));
    await page.mouse.down();
    assert.deepEqual(await pressFrames(page, product), [{ duration: 65, scales: [1, .985] }]);
    await page.waitForFunction(selector => Number(getComputedStyle(document.querySelector(selector)).scale) <= .986, {}, product);
    await expectChecked('product', true);
    await screenshot('pressed');
    await page.mouse.up();
    assert.ok((await pressFrames(page, product)).some(frame => frame.duration === 200 && frame.scales.includes(1.005)));
    await expectChecked('product', false);

    await page.focus(inputFor('old'));
    await page.keyboard.down('Space');
    assert.equal((await pressFrames(page, cardFor('old')))[0].duration, 65);
    await page.keyboard.up('Space');
    await expectChecked('old', false);

    const client = await page.createCDPSession();
    await client.send('Emulation.setTouchEmulationEnabled', { enabled: true });
    const touch = await page.touchscreen.touchStart(...await center(page, product));
    assert.equal((await pressFrames(page, product))[0].duration, 65);
    await touch.end();
    await expectChecked('product', true);
    await client.send('Emulation.setTouchEmulationEnabled', { enabled: false });
    await client.detach();
    await toggle('product', false);

    await page.evaluate(selector => {
      const card = document.querySelector(selector);
      card.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true, pointerId: 37, isPrimary: true, button: 0 }));
      card.dispatchEvent(new PointerEvent('pointercancel', { bubbles: true, pointerId: 37, isPrimary: true }));
    }, product);
    assert.deepEqual(await pressFrames(page, product), []);
    await expectChecked('product', false);
    await page.focus(inputFor('product'));
    await page.keyboard.down('Space');
    await page.focus(submit);
    assert.deepEqual(await pressFrames(page, product), []);
    await page.keyboard.up('Space');
    await expectChecked('product', false);
    await page.evaluate(selector => {
      const card = document.querySelector(selector);
      card.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true, pointerId: 38, isPrimary: true, button: 0 }));
      card.closest('fieldset').disabled = true;
    }, product);
    assert.deepEqual(await pressFrames(page, product), []);
    await page.$eval(product, card => { card.closest('fieldset').disabled = false; });

    await page.emulateMediaFeatures([{ name: 'prefers-reduced-motion', value: 'reduce' }]);
    await page.mouse.move(...await center(page, product));
    await page.mouse.down();
    assert.deepEqual(await pressFrames(page, product), []);
    await page.mouse.up();
    await expectChecked('product', true);
    assert.equal(await page.$eval(product + ' .import-check',
      el => getComputedStyle(el, '::after').opacity), '1');
    await toggle('product', false);
    await page.emulateMediaFeatures([]);
    assert.match(await page.$eval(panel + ' button[type=submit]', el => el.innerText), /导入 4 张/);
    await page.waitForFunction(selector => {
      const root = document.querySelector(selector);
      const states = [...root.querySelectorAll('.import-option')].map(label => {
        const opacity = getComputedStyle(label.querySelector('.import-check'), '::after').opacity;
        return opacity === (label.querySelector('input').checked ? '1' : '0');
      });
      return states.length === 6 && states.every(Boolean);
    }, {}, panel);
    await screenshot('');

    // The storage failure is real for this action and leaves the selection available for retry.
    await page.evaluate(key => {
      const setItem = Storage.prototype.setItem;
      Storage.prototype.setItem = function (name, value) {
        if (name === key) throw new DOMException('fixture quota', 'QuotaExceededError');
        return setItem.call(this, name, value);
      };
      window.restoreStorage = () => { Storage.prototype.setItem = setItem; };
    }, key);
    await page.click(submit);
    await page.waitForSelector(panel + ' [role=alert]');
    assert.match(await page.$eval(panel + ' [role=alert]', el => el.innerText), /未能保存/);
    await count(0);
    await expectChecked('input', true);
    await expectChecked('product', false);
    await screenshot('retry');
    await page.evaluate(selector => {
      window.restoreStorage();
      const button = document.querySelector(selector);
      const width = button.offsetWidth;
      const observer = new MutationObserver(() => {
        if (button.textContent.includes('正在导入')) {
          window.importBusy = { width, busyWidth: button.offsetWidth, disabled: button.disabled,
            spinner: !!button.querySelector('.import-spinner') };
          observer.disconnect();
        }
      });
      observer.observe(button, { childList: true, subtree: true, characterData: true });
      const form = button.form;
      form.requestSubmit(button);
      form.requestSubmit(button);
    }, submit);
    await count(4);
    await page.waitForSelector(panel, { hidden: true });
    const busy = await page.evaluate(() => window.importBusy);
    assert.ok(busy?.disabled && busy.spinner);
    assert.equal(busy.width, busy.busyWidth);
    await page.waitForFunction(() => document.querySelector('.toast')?.textContent === '已导入 4 张');
    await page.waitForSelector('.association-hint', { visible: true });
    await page.click('.association-hint button');
    if (process.env.IMPORT_SCREENSHOT) await page.waitForFunction(() => {
      const cards = [...document.querySelectorAll('.file-item[data-rec-id]')];
      return cards.length === 4 && cards.every(card => getComputedStyle(card).opacity === '1');
    });
    await screenshot('done');
    await add(['KF02B04_missing_L1_PAN'], true);
    await count(5);
    assert.deepEqual(await page.evaluate(key => JSON.parse(localStorage.getItem(key)), key),
      { types: ['input', 'nosr'], serials: ['production', 'nonProduction'] });
    assert.match(await page.$eval('.toast', el => el.innerText), /已导入 1 张/);
    assert.equal(await page.$(panel), null);

    async function associationShot(name) {
      const dir = process.env.IMPORT_ASSOCIATION_SHOTS;
      if (!dir) return;
      fs.mkdirSync(dir, { recursive: true });
      await page.waitForFunction(() => !document.querySelector('.association-hint')
        && [...document.querySelectorAll('.sidebar .file-item[data-rec-id]')].every(card => getComputedStyle(card).opacity === '1'));
      await page.$eval('.sidebar', el => { el.scrollTop = 0; });
      await page.mouse.move(550, 55);
      const clip = await page.$eval('.sidebar', el => {
        const { x, y, width, height } = el.getBoundingClientRect();
        return { x, y, width, height: Math.floor(height) };
      });
      await page.screenshot({ path: path.join(dir, name + '.png'), clip });
    }
    const settledAssociation = () => page.waitForFunction(() => {
      const fold = document.querySelector('.association-fold');
      return !fold.getAnimations({ subtree: true }).some(animation => animation.playState === 'running');
    });
    const groupTop = () => page.$eval('.refresh-group', el => el.getBoundingClientRect().top);
    const originalCards = await page.$$('.sidebar .file-item[data-rec-id]');
    const top = await groupTop();
    assert.equal(await page.$eval(associationTrigger, el => el.offsetHeight), 32);
    await associationShot('01-collapsed');
    await page.click(associationTrigger);
    await settledAssociation();
    assert.ok(await groupTop() > top);
    assert.deepEqual(await page.$$eval(association + ' input', inputs => inputs.map(el => el.value)),
      ['input', 'product', 'nosr', 'ori', 'cloud', 'mask', 'old', 'production', 'nonProduction']);
    assert.deepEqual(await page.$$eval(association + ' .association-option', options =>
      options.map(el => getComputedStyle(el).transitionDelay.split(',')[0])),
    [0, 24, 48, 72, 96, 120, 144, 168, 192].map(ms => ms / 1000 + 's'));
    await associationShot('02-expanded');
    await page.setViewport({ width: 1366, height: 520 });
    assert.ok(await page.$eval('.association-options', el => {
      el.scrollTop = el.scrollHeight;
      return el.scrollTop > 0;
    }));
    await page.setViewport({ width: 1600, height: 900 });
    await page.$eval('.association-options', el => { el.scrollTop = 0; });
    await page.click(associationOption('input'));
    await page.click(associationOption('nosr'));
    assert.ok(await page.$eval(association + ' button[type=submit]', el => el.disabled));
    await page.click('.association-actions button[type=button]');
    await settledAssociation();
    assert.equal(await groupTop(), top);
    assert.deepEqual(await page.evaluate(key => JSON.parse(localStorage.getItem(key)).types, key), ['input', 'nosr']);
    await page.click(associationTrigger);
    await settledAssociation();
    assert.ok(await page.$eval(associationOption('input') + ' input', el => el.checked));
    const inlineProduct = associationOption('product');
    await page.mouse.move(...await center(page, inlineProduct));
    await page.mouse.down();
    assert.deepEqual(await pressFrames(page, inlineProduct), [{ duration: 65, scales: [1, .985] }]);
    await page.mouse.up();
    for (const value of ['ori', 'cloud', 'mask']) await page.click(associationOption(value));
    await page.click(associationOption('production'));
    await page.click(association + ' button[type=submit]');
    await settledAssociation();
    assert.equal(await page.$eval('.association-more', el => el.textContent), '+3');
    assert.ok(await page.$eval(associationTrigger, el => el.scrollWidth === el.clientWidth));
    assert.equal(await groupTop(), top);
    assert.ok(await page.evaluate((...cards) => cards.every((card, index) =>
      card === document.querySelectorAll('.sidebar .file-item[data-rec-id]')[index]), ...originalCards));
    assert.equal(await page.evaluate(() => window.importCalls.pixels), 0);
    await associationShot('03-saved');
    await page.click(associationTrigger);
    await page.waitForFunction(() => {
      const fold = document.querySelector('.association-fold');
      return fold.getAnimations().some(animation => animation.transitionProperty === 'grid-template-rows');
    }, { polling: 'raf' });
    await page.$eval(associationTrigger, el => el.click());
    await settledAssociation();
    assert.equal(await groupTop(), top);
    await page.emulateMediaFeatures([{ name: 'prefers-reduced-motion', value: 'reduce' }]);
    await page.click(associationTrigger);
    assert.ok(await page.$eval('.association-fold', el => el.getAnimations({ subtree: true }).every(animation => {
      const { delay, duration } = animation.effect.getTiming();
      return delay < 1 && Number(duration) < 1;
    })));
    await page.keyboard.press('Escape');
    await page.emulateMediaFeatures([]);

    await page.evaluate(() => window.imageOpenTest.store.setSettingsOpen(true));
    await page.locator('::-p-text(导入偏好)').click();
    await page.waitForSelector(panel + ' input[value=product]');
    await stablePanel();
    await expectChecked('product', true);
    await expectChecked('production', false);
    await toggle('production', true);
    for (const value of ['input', 'nosr', 'ori', 'cloud', 'mask']) await toggle(value, false);
    await page.click(panel + ' button[type=submit]');
    await page.waitForFunction(selector => document.querySelector(selector)?.getAttribute('aria-label') === '关联选择，SR 产物',
      {}, associationTrigger);
    await count(5);
    const names = Array.from({ length: 40 }, (_, i) => `GF07A03_bulk${i}_L1_PAN`);
    await add([...names, names[0]], true);
    await stablePanel();
    assert.match(await page.$eval(panel, el => el.innerText), /本次选入的影像超出上次偏好/);
    assert.match(await page.$eval(panel, el => el.innerText), /设置 → 导入偏好/);
    await toggle('input', false);
    await page.click(submit);
    await count(45);
    const result = await page.evaluate(() => ({ ...window.importCalls,
      active: window.imageOpenTest.store.activeId,
      loaded: window.imageOpenTest.store.recs.filter(rec => rec.thumb).length }));
    assert.equal(result.peak, 4);
    assert.equal(result.active, null);
    assert.equal(result.loaded, 0);
    assert.equal(result.pixels, 0);
    assert.equal(await canvasWidth(), width);
    await page.evaluate(() => window.imageOpenTest.store.openImportPreferences());
    await stablePanel();
    await page.evaluate(selector => {
      window.importOldCard = document.querySelector(selector);
      window.importOldCard.dispatchEvent(new PointerEvent('pointerdown',
        { bubbles: true, pointerId: 39, isPrimary: true, button: 0 }));
      window.imageOpenTest.store.cancelImportPanel();
    }, product);
    await page.waitForSelector(panel, { hidden: true });
    assert.equal(await page.evaluate(() => window.importOldCard?.getAnimations().length), 0);
    if (process.env.IMPORT_VIEWER_URL) {
      assert.equal(await page.$eval('.at-input', el => el.disabled), true);
      await page.evaluate(async () => {
        const chat = document.querySelector('#app').__vue_app__.config.globalProperties.$pinia._s.get('chat');
        window.importAgentSends = 0;
        chat.sessionId = 'import-feedback-fixture';
        chat.send = async () => { window.importAgentSends++; };
        const canvas = document.createElement('canvas');
        canvas.width = canvas.height = 8;
        const blob = await new Promise(done => canvas.toBlob(done, 'image/jpeg'));
        await window.__viewer.openLocalImage(new File([blob], 'local.jpg', { type: 'image/jpeg' }));
      });
      await page.waitForFunction(() => !document.querySelector('.at-input').disabled);
      const cachedBefore = await page.evaluateHandle(() => window.imageOpenTest.store.activeRec.thumb);
      await page.click(associationTrigger);
      await page.click(associationTrigger);
      await settledAssociation();
      assert.ok(await page.evaluate(thumb => thumb === window.imageOpenTest.store.activeRec.thumb, cachedBefore));
      await cachedBefore.dispose();
      await page.type('.at-input', 'test');
      await page.keyboard.press('Enter');
      await page.waitForFunction(() => window.importAgentSends === 1);
      await page.evaluate(() => window.__viewer.clearRecs());
      await page.waitForFunction(() => document.querySelector('.at-input').disabled);
      const persisted = await page.$eval(associationTrigger, el => el.getAttribute('aria-label'));
      await page.reload();
      await page.waitForFunction((selector, text) => document.querySelector(selector)?.getAttribute('aria-label') === text,
        {}, associationTrigger, persisted);
    }
    console.log(JSON.stringify(result));
  } finally {
    await browser.close();
  }
}

main().catch(error => { console.error(error); process.exitCode = 1; });
