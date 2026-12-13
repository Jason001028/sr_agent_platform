const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
module.exports = async (page) => {
  const dir = path.resolve('docs/planning/block-quality');
  fs.mkdirSync(dir, { recursive: true });
  const cdp = await page.createCDPSession();
  await cdp.send('Page.setDownloadBehavior', { behavior: 'allow', downloadPath: dir });
  page.on('pageerror', console.error);
  page.on('response', (r) => {
    if (r.status() >= 400) console.log(r.url(), r.status());
  });
  const delay = (ms) => new Promise((r) => setTimeout(r, ms));
  const click = async (s) => {
    await page.waitForSelector(s, { visible: true, timeout: 8000 });
    await page.click(s);
  };
  const snap = async (name, width, height) => {
    await page.setViewport({ width, height });
    await delay(350);
    await page.screenshot({ path: path.join(dir, name + '.png') });
  };
  await page.evaluate(() => {
    const WorkerClass = window.Worker;
    window.Worker = class extends WorkerClass {
      constructor(...args) {
        super(...args);
        this.addEventListener('message', (e) => {
          if (e.data.quality)
            window.qualityTiming = {
              end: performance.now(),
              ms: e.data.quality.ms,
              params: e.data.quality.params,
            };
        });
      }
    };
  });
  const count = Number(process.env.BLOCKS || 6);
  await page.evaluate((n) => {
    const v = window.__viewer;
    v.enterDraw();
    for (let i = 0; i < n; i++) {
      const x0 = 2656 + 768 * (i % 4),
        y0 = 3616 + 288 * Math.floor(i / 4);
      v.commitRect({ x0, y0, x1: x0 + 575, y1: y0 + 95 });
    }
    v.exitDraw();
  }, count);
  await click('[data-e2e="compression-block-repair"]:enabled');
  const auto = '[data-e2e="fine-auto-tune"]:enabled';
  await click(auto);
  await page.waitForSelector(auto);
  await click('.qenter:enabled');
  if (count > 1) {
    await snap('batch' + count, 1920, 1080);
    console.log(await page.$eval('.analysis', (e) => e.innerText.slice(0, 300)));
    await click('.qrow button:enabled');
  }
  await page.waitForSelector('.metrics', { timeout: 6000 });
  await snap('single', 1366, 768);
  const metrics = () => page.$eval('.metrics', (e) => e.innerText);
  const original = await metrics();
  console.log(original);
  const pos = await page.$eval('.fine-images line', (e) => {
    const r = e.getBoundingClientRect();
    return [r.x, r.y + r.height / 2];
  });
  await page.mouse.move(...pos);
  await page.mouse.down();
  await page.mouse.move(pos[0] + 56, pos[1], { steps: 10 });
  await page.mouse.up();
  const xLine = () =>
    page.$$eval('.fine-images line:first-of-type', (els) => els.map((e) => Number(e.getAttribute('x1'))));
  const coords = await xLine();
  assert.ok(coords[0] > 384);
  assert.equal(coords[0], coords[1]);
  await page.hover('.plots canvas');
  await page.waitForSelector('.fine-plane circle:nth-of-type(3)');
  assert.equal(original, await metrics());
  await snap('hover', 1600, 900);
  await page.$eval('.qsliders input', (e) => {
    for (const v of [-40, -32, 20]) {
      e.value = v;
      e.dispatchEvent(new Event('input'));
    }
  });

  await page.waitForFunction(
    (old) => document.querySelector('.metrics') && document.querySelector('.metrics').innerText !== old,
    { timeout: 2500 },
    original,
  );
  console.log('updated', await metrics());
  if (count !== 6) return;
  assert.equal(await page.evaluate(() => window.qualityTiming.params.brightness), 20);
  const same = await metrics();
  await page.$eval('.qtools input[type=number]', (e) => {
    e.value = '870';
    e.dispatchEvent(new Event('change'));
  });
  await click('.fine-zoom button');
  assert.deepEqual(coords, await xLine());
  assert.equal(same, await metrics());
  await click('.fine-zoom button:last-child');
  await page.$eval('.qtools input[type=number]', (e) =>
    e.parentElement.parentElement.querySelector('button').click(),
  );
  // Delay a real response even after it has reached the browser.
  await page.evaluate(async () => {
    const original = window.fetch;
    let release, received;
    const held = new Promise((resolve) => {
      release = resolve;
    });
    const sent = new Promise((resolve) => {
      received = resolve;
    });
    window.fetch = async (...args) => {
      const response = await original(...args);
      if (String(args[0]).endsWith('edge-preview') && JSON.parse(args[1].body).brightness === 12) {
        const copy = new Response(await response.arrayBuffer());
        received();
        await held;
        return copy;
      }
      return response;
    };
    const change = (n) => {
      const e = document.querySelector('.qsliders input');
      e.value = String(n);
      e.dispatchEvent(new Event('input'));
    };
    change(12);
    await sent;
    if (!document.querySelector('.trigger').disabled) throw Error('stale export enabled');
    window.qualityTiming = null;
    change(20);
    for (let i = 0; i < 100 && !window.qualityTiming; i++) await new Promise((r) => setTimeout(r, 20));
    release();
    window.fetch = original;
  });
  await delay(300);
  assert.equal(await page.evaluate(() => window.qualityTiming.params.brightness), 20);
  assert.equal(same, await metrics());
  if (process.env.BENCH) {
    const samples = await page.evaluate(async () => {
      const result = [];
      const frame = () => new Promise((r) => requestAnimationFrame(r));
      const input = document.querySelector('.qsliders input');
      for (let i = 0; i < 25; i++) {
        window.qualityTiming = null;
        const start = performance.now();
        input.value = String(i - 4);
        input.dispatchEvent(new Event('input'));
        while (!window.qualityTiming && performance.now() - start < 3000) await frame();
        await frame();
        const { ms, end, params } = window.qualityTiming;
        if (params.brightness !== i - 4) throw Error('stale candidate');
        const req = performance
          .getEntriesByType('resource')
          .filter((e) => e.name.endsWith('edge-preview'))
          .at(-1);
        const now = performance.now();
        result.push([ms, req.duration, now - end, now - start]);
      }
      return result;
    });
    console.log(
      'P50/P95',
      JSON.stringify(
        samples[0].map((_, i) => {
          const a = samples.map((s) => s[i]).sort((a, b) => a - b);
          return [a[12], a[23]];
        }),
      ),
    );
  }
  const save = async (name, doc, full = false) => {
    const before = new Set(fs.readdirSync(dir));
    await click('.trigger:enabled');
    if (full) {
      await click('.menu input');
      await snap('menu', 1600, 900);
    }
    await click('.menu button:nth-of-type(' + (doc ? 2 : 1) + ')');
    for (let i = 0; i < 100; i++) {
      await delay(100);
      const file = fs.readdirSync(dir).find((f) => !before.has(f) && f.endsWith(doc ? '.docx' : '.txt'));
      if (!file || !fs.statSync(path.join(dir, file)).size) continue;
      await delay(200);
      const target = path.join(dir, name + path.extname(file));
      fs.renameSync(path.join(dir, file), target);
      console.log(file);
      if (!doc) {
        const data = fs.readFileSync(target, 'utf8');
        assert.ok(!data.includes('token'));
        if (name === 'preview') assert.match(data, /B 20 DN/);
        if (name === 'formal') assert.match(data, /正式 · 写入已核验[\s\S]+未写入/);
        if (name === 'undo') assert.match(data, /已撤销/);
      }
      return;
    }
    throw Error(await page.$eval('.exports', (e) => e.innerText));
  };
  await save('preview', false);
  const rows = fs.readFileSync(path.join(dir, 'preview.txt'), 'utf8').split(/\r?\n/);
  const metricsText = await metrics();
  for (const name of ['亮度偏差', '边界跳变', '对比度偏差', '纹理偏差']) {
    const values = rows.find((line) => line.startsWith(name + ' ')).split('\t');
    assert.ok(metricsText.includes(values[1]) && metricsText.includes(values[2]));
  }
  await save('preview', true, true);
  await click('.qtools button:last-child');
  const frame=await page.$eval('.fine-images canvas',e=>{
    const r=e.getBoundingClientRect();
    return {x:r.x,y:r.y,w:r.width,h:r.height};
  });
  await page.mouse.click(frame.x+frame.w*.35,frame.y+frame.h*.22);
  await page.mouse.click(frame.x+frame.w*.65,frame.y+frame.h*.75);
  const getLine=()=>page.$eval('.fine-images line',e=>['x1','y1','x2','y2'].map(k=>Number(e.getAttribute(k))));
  const drawn=await getLine();
  assert.ok(drawn[2]-drawn[0]>220 && drawn[3]-drawn[1]>140,JSON.stringify(drawn));
  const endpoint=await page.$eval('.fine-frame:last-child [data-end="2"]',e=>{
    const r=e.getBoundingClientRect();return [r.x+r.width/2,r.y+r.height/2];
  });
  await page.mouse.move(...endpoint);await page.mouse.down();
  await page.mouse.move(endpoint[0]+20,endpoint[1]-10,{steps:5});await page.mouse.up();
  const adjusted=await getLine();
  assert.equal(adjusted[0],drawn[0]);assert.ok(adjusted[2]>drawn[2]);
  assert.equal(await metrics(),same);
  await click('.qtools button[title]');
  const located=await getLine();
  assert.ok(located[0]===located[2]||located[1]===located[3]);
  await click('.fine-edge input');
  await page.waitForSelector('.metrics');
  assert.match(await page.$eval('.analysis details summary',e=>e.innerText),/补偿\s*关闭/);
  await click('.fine-edge input');
  await page.waitForSelector('.metrics');
  await click('.qsliders button');
  await page.waitForSelector('.metrics');
  await click('.tabs button:nth-child(2):enabled');
  await click('.qreturn');
  await click('.review > .fine-footer .fine-apply:enabled');
  await page.setRequestInterception(true);
  let fail = true;
  page.on('request', (req) => {
    if (fail && req.url().endsWith('/apply-blocks')) {
      fail = false;
      return req.respond({
        status: 422,
        contentType: 'application/json',
        body: JSON.stringify({ detail: '验收注入写入失败' }),
      });
    }
    return req.continue();
  });
  await click('.review-confirm .fine-apply');
  await page.waitForSelector('.fine-dialog > .fine-error');
  await click('.fine-head button[aria-label="关闭"]');
  await save('failed', false);
  await save('failed', true);
  assert.match(fs.readFileSync(path.join(dir, 'failed.txt'), 'utf8'), /提交失败/);
  await click('[data-e2e="compression-block-repair"]:enabled');
  await click(auto);
  await page.waitForSelector(auto);
  await click('.review > .fine-footer .fine-apply:enabled');
  await click('.review-confirm .fine-apply');
  await page.waitForSelector('.fine-dialog', { hidden: true, timeout: 12000 });
  await save('formal', false);
  await save('formal', true);
  await click('[data-e2e="compression-block-repair"]:enabled');
  await page.waitForSelector(auto);
  await click('.review > .fine-footer button:first-of-type');
  await page.waitForSelector('.fine-dialog', { hidden: true });
  await save('undo', false);
  await save('undo', true);
};
