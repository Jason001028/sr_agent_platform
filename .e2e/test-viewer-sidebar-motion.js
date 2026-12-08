const assert = require('node:assert/strict');
const path = require('node:path');
const { launchBrowser, startStaticServer } = require('./vue-lib');

const dist = path.resolve(__dirname, '../frontend/dist');

async function main() {
  const server = await startStaticServer({ dist });
  let browser;
  try {
    browser = await launchBrowser();
    const page = await browser.newPage();
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    await page.setViewport({ width: 1440, height: 900, deviceScaleFactor: 1 });
    await page.evaluateOnNewDocument(() => {
      const fetchReal = window.fetch;
      window.fetch = (source, init) => new URL(source, location.href).pathname.startsWith('/api/')
        ? Promise.resolve(Response.json({}, { status: 404 })) : fetchReal(source, init);
    });
    await page.goto(server.url + '/viewer');
    await page.waitForFunction(() => {
      const stage = document.querySelector('.viewer-body > .stage');
      return stage && document.querySelector('.view-canvas')?.width === stage.clientWidth;
    });
    const measure = () => page.evaluate(() => {
      const rect = selector => document.querySelector(selector).getBoundingClientRect();
      const view = rect('.view-canvas'), draw = rect('.draw-canvas');
      return {
        left: rect('.sidebar-shell').width, right: rect('.ctx-rail').width,
        list: rect('.sidebar').width, context: rect('.ctx-rail-content').width,
        stage: rect('.viewer-body > .stage').width, buffer: document.querySelector('.view-canvas').width,
        aligned: view.x === draw.x && view.width === draw.width,
      };
    });
    const initial = await measure();
    assert.equal(initial.left, 400);
    assert.equal(initial.right, 400);

    await page.evaluate(() => {
      const view = document.querySelector('.view-canvas');
      window.sidebarBufferChanges = [];
      new MutationObserver(() => window.sidebarBufferChanges.push(view.width))
        .observe(view, { attributes: true, attributeFilter: ['width'] });
      document.querySelector('.side-toggle').click();
      document.querySelector('.ctx-toggle').click();
    });
    await page.waitForFunction(() => {
      const left = document.querySelector('.sidebar-shell').getBoundingClientRect().width;
      return document.querySelectorAll('[data-sidebar-moving]').length === 2 && left < 340 && left > 40;
    });
    const moving = await measure();
    assert.equal(moving.list, initial.list, 'file cards retain their layout while clipped');
    assert.equal(moving.context, initial.context, 'Agent content retains its layout while clipped');
    assert.equal(moving.buffer, initial.buffer, 'canvas buffer is held during concurrent motion');
    assert.ok(moving.aligned);

    await page.$eval('.side-toggle', button => button.click());
    await page.waitForFunction(() => !document.querySelector('[data-sidebar-moving]')
      && document.querySelector('.view-canvas').width === document.querySelector('.viewer-body > .stage').clientWidth);
    const final = await measure();
    assert.equal(final.left, initial.left);
    assert.equal(final.right, 0);
    assert.deepEqual(await page.evaluate(() => window.sidebarBufferChanges), [final.buffer]);

    await page.$eval('.ctx-toggle', button => button.click());
    await page.waitForSelector('.ctx-rail[data-sidebar-moving]');
    await page.emulateMediaFeatures([{ name: 'prefers-reduced-motion', value: 'reduce' }]);
    await page.waitForFunction(() => !document.querySelector('[data-sidebar-moving]')
      && document.querySelector('.ctx-rail').clientWidth === 400);
    await page.focus('.ctx-tab');
    await page.$eval('.ctx-toggle', button => button.click());
    assert.equal(await page.evaluate(() => document.activeElement.className), 'ctx-toggle');
    await page.$eval('.ctx-toggle', button => button.click());

    for (const width of [1024, 768, 390]) {
      const railWidth = Math.min(400, (width - 104) / 2);
      await page.setViewport({ width, height: 844, deviceScaleFactor: 1 });
      await page.waitForFunction(
        expected => document.querySelector('.view-canvas').width === expected, {}, width - 52 - 2 * railWidth);
      const narrow = await measure();
      assert.equal(narrow.left, railWidth);
      assert.equal(narrow.left, narrow.right);
      assert.ok(narrow.stage > 0);
      assert.ok(await page.$eval('.ctx-toggle', button => button.getBoundingClientRect().right <= innerWidth));
    }
    assert.deepEqual(errors, []);
    console.log('PASS: stable panel layouts, rapid reversal, aligned canvases, one buffer resize, reduced motion, focus and narrow layout.');
  } finally {
    await browser?.close();
    server.close();
  }
}

main().catch(error => { console.error(error); process.exitCode = 1; });
