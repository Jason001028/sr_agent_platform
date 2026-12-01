// Requires a production frontend build and serve-fine-tune.py on port 8796.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { launchBrowser } = require('./launchBrowser');

async function run() {
  const browser = await launchBrowser();
  try {
    const page = await browser.newPage();
    await page.setViewport({ width: 1600, height: 950, deviceScaleFactor: 1 });
    await page.evaluateOnNewDocument(() => localStorage.setItem('sr.viewer.ctxTab', 'roi'));
    await page.goto('http://127.0.0.1:8796/viewer');
    await page.waitForFunction(() => window.__viewer?.openSceneJpg);
    const original = await page.evaluate(async () => {
      const meta = await (await fetch('/e2e/fine-source')).json();
      const response = await fetch(`/api/scenes/${encodeURIComponent(meta.sceneId)}/preview-drop?div=4`);
      if (!response.ok) throw new Error(await response.text());
      await window.__viewer.openSceneJpg(meta, await response.blob());
      return meta.srcRev;
    });
    await page.click('.fine-launch');
    await page.waitForSelector('.fine-images');
    assert.equal(await page.$eval('.fine-apply', b => b.disabled), true);
    await page.evaluate(() => {
      for (const [key, value] of [['brightness', 28], ['sharpness', 15], ['contrast', 8]]) {
        const input = document.querySelector('#fine-' + key);
        input.value = String(value);
        input.dispatchEvent(new Event('input', { bubbles: true }));
      }
    });
    await page.waitForFunction(() => !document.querySelector('.fine-apply')?.disabled && !!document.querySelector('.fine-delta'));
    const screen = path.resolve(__dirname, '../work/visualizations/fine-tune.png');
    fs.mkdirSync(path.dirname(screen), { recursive: true });
    await page.screenshot({ path: screen });
    await page.click('.fine-segments button:nth-child(2)');
    await page.waitForSelector('.fine-divider');
    await page.click('.fine-apply');
    await page.waitForSelector('.fine-dialog', { hidden: true, timeout: 60000 });
    assert.match(await page.$eval('.fine-entry p', el => el.textContent), /^微调已应用$/);
    const applied = await page.evaluate(async () => (await (await fetch('/e2e/fine-source')).json()).srcRev);
    assert.notEqual(applied, original);
    await page.click('.fine-undo-entry');
    await page.waitForFunction(() => document.querySelector('.fine-entry p')?.textContent === '已撤销微调', { timeout: 60000 });
    const undone = await page.evaluate(async () => (await (await fetch('/e2e/fine-source')).json()).srcRev);
    assert.notEqual(undone, applied);
    console.log('Fine-tune browser test passed on an 8192² native UInt16 BigTIFF:', screen);
  } finally {
    await browser.close();
  }
}
run().catch(error => { console.error(error); process.exitCode = 1; });
