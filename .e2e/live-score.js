const assert = require('node:assert/strict');
const fs = require('node:fs');
module.exports = async page => {
  const dir = 'docs/planning/block-score';
  fs.mkdirSync(dir, { recursive: true });
  const click = async s => { await page.waitForSelector(s, { visible: true, timeout: 6000 }); await page.click(s) };
  const settle = async () => { await page.waitForSelector('.live-score[aria-busy=false] .item'); await new Promise(r => setTimeout(r, 220)) };
  const snap = async (name, width, height) => {
    await page.setViewport({ width, height });
    await new Promise(r => setTimeout(r, 350));
    await page.screenshot({ path: dir + '/' + name + '.png' });
    console.log(name, await page.$eval('.live-score', e => [e.innerText.slice(0, 95), e.clientHeight, e.parentNode.scrollHeight - e.parentNode.clientHeight]));
  };
  const i = Number(process.env.CASE || 0);
  await page.evaluate(i => {
    const v = window.__viewer;
    v.enterDraw();
    const x0 = 2656 + 768 * i;
    v.commitRect({ x0, y0: 3616, x1: x0 + 575, y1: 3711 });
    v.exitDraw();
  }, i);
  await click('[data-e2e="compression-block-repair"]:enabled');
  await settle();
  const read = () => page.$eval('.live-score', e => e.innerText);
  const original = await read();
  if (i === 2) {
    await snap('shore', 1600, 900);
    assert.match(original, /参考不足/);
    assert.equal(await page.$('.main.track'), null);
    return;
  }
  await click('.fine-edge input');
  await page.$eval('[aria-label="亮度精确 DN"]', e => { e.value = '-55'; e.dispatchEvent(new Event('change')) });
  await settle();
  if (i === 1) {
    assert.match(await read(), /下边缘 2 px/);
    assert.ok(parseInt(await read()) >= 85);
    await click('.locate');
    assert.equal((await page.$$('.risk-mark')).length, 2);
    await snap('line', 1600, 900);
    await click('.qenter');
    await snap('profile', 1920, 1080);
    assert.equal((await page.$$('.risk-mark')).length, 2);
    await click('.locate');
    assert.equal((await page.$$('.risk-mark')).length, 0);
    return;
  }
  await snap('expanded', 1366, 768);
  const score = await read();
  await click('.fine-zoom button');
  await click('.outline-toggle');
  assert.equal(await read(), score);
  await click('.fine-zoom button:last-child');
  await click('.live-score .toggle');
  await snap('collapsed', 1600, 900);
  await click('.live-score .toggle');
  await click('.advanced-head button');
  await snap('advanced', 1366, 768);
  await click('.fine-reset button:last-child');
  await settle();
  assert.equal(await read(), original);
  assert.match(original, /\b0 分/);
  await click('.fine-auto:enabled');
  await page.waitForSelector('.fine-auto:enabled');
  await settle();
  const suggested = await read();
  await page.$eval('#fine-denoise', e => { e.value = 100; e.dispatchEvent(new Event('input')) });
  await settle();
  assert.notEqual(await read(), suggested);
  await click('.fine-reset button:first-child');
  await settle();
  assert.equal(await read(), suggested);
};
