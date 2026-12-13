const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

module.exports = async page => {
  const dir = 'docs/planning/block-review';
  fs.mkdirSync(dir, { recursive: true });
  page.on('pageerror', e => console.error(e));
  page.on('response', r => { if (r.status() >= 400 && r.url().includes('fine-tune')) console.error(r.url(), r.status()); });
  const snap = async name => {
    await new Promise(resolve => setTimeout(resolve, 270));
    await page.screenshot({ path: path.join(dir, name + '.png') });
  };
  const click = async selector => {
    await page.waitForSelector(selector, {visible:true,timeout:6000});
    await page.click(selector);
  };
  const count = Number(process.env.BLOCKS || 6);
  await page.setViewport({width:1920,height:1080});
  await page.evaluate(n => {
    const v = window.__viewer;
    v.enterDraw();
    for (let i=0;i<n;i++) {
      const x0=2656+768*(i%4), y0=3616+288*Math.floor(i/4);
      v.commitRect({x0,y0,x1:x0+575,y1:y0+95});
    }
    v.exitDraw();
  }, count);
  await click('[data-e2e="compression-block-repair"]:enabled');
  const auto = '.review .fine-auto:enabled';
  await page.waitForSelector(auto, {timeout:10000});
  assert.equal(await page.$$eval('.review-row', els=>els.length),count);
  if (count===6) await snap('default');
  const suggestions = new Map();
  page.on('response', async r => {
    if (!r.url().endsWith('/auto-tune') || !r.ok()) return;
    const { block } = JSON.parse(r.request().postData());
    try { suggestions.set(JSON.stringify(block.polygon), (await r.json()).recommended); }
    catch { /* Aborted by the cancellation scenario. */ }
  });
  const start = Date.now();
  await page.click(auto);
  if (count===6) await snap('progress');
  await page.waitForSelector(auto);
  console.log(count, Date.now()-start, 'ms',await page.$$eval('.review-row',els=>els.map(e=>e.innerText)));
  assert.equal(await page.$$eval('.review-image img', els=>els.length),count*2);
  if (count!==6) {
    await page.$eval('.review-row:last-child',e=>e.scrollIntoView());
    if (count===16) {
      await snap('sixteen');
      await click(auto);
      await page.waitForFunction(()=>document.querySelector('.review-row.focused .review-status').textContent==='无需调整');
      await click('.review-row.focused .review-image:enabled');
      await page.waitForSelector('.fine-images');
      await page.$eval('#fine-brightness',e=>{e.value='4';e.dispatchEvent(new Event('input'));});
      await click('.fine-dialog > .fine-footer .fine-apply:enabled');
      await click('.review > .fine-footer button:first-of-type');
      await page.waitForSelector(auto);
      assert.match(await page.$eval('.review-row.focused',e=>e.innerText),/已手动调整/);
    }
    if (count===2) {
      let requests = 0;
      page.on('request', r=>{if(r.url().endsWith('/auto-tune')) requests++;});
      await click('.review-tools button:nth-child(5)');
      await page.evaluate(()=>window.__viewer.commitRect({x0:4192,y0:3616,x1:4767,y1:3711}));
      await click('.review-resume');
      await page.waitForSelector(auto);
      assert.equal(await page.$$eval('.review-row',els=>els.length),3);
      assert.equal(requests,1);
      await page.setRequestInterception(true);
      let fail = true;
      page.on('request', r => {
        if (fail && r.url().endsWith('/auto-tune')) {
          fail = false;
          return r.respond({status:503, contentType:'application/json', body:'{}'});
        }
        return r.continue();
      });
      await click(auto);
      await page.waitForSelector(auto);
      assert.equal(await page.$$eval('.review-status.bad',els=>els.length),1);
      await click('.review-status.bad + button');
      await page.waitForSelector(auto);
      assert.equal(await page.$$eval('.review-status.good',els=>els.length),3);
    }
    return;
  }
  await page.mouse.move(2,2);
  await snap('results');
  await click('.review-tools button:nth-child(4)');
  await page.waitForSelector('.review-layer button');
  await snap('canvas');
  await click('.review-layer button.focused');
  await page.setViewport({width:1600,height:900});
  await page.hover('.review-row.focused .review-image');
  await snap('outline');
  await page.setViewport({width:1366,height:768});
  for (let index = 0; index < 6; index++) {
    await click('.review-row:nth-child(' + (index + 2) + ') .review-image');
    await page.waitForSelector('.fine-dialog > .fine-footer .fine-apply:enabled');
    await page.evaluate(async () => {
      const thumbs = document.querySelectorAll('.review-row.focused img');
      const full = document.querySelectorAll('.fine-plane canvas');
      if (full.length !== 2 || thumbs.length !== 2) throw Error('Missing pair');
      for (let i=0;i<2;i++) {
        await thumbs[i].decode();
        const c = document.createElement('canvas');
        const w = c.width = thumbs[i].naturalWidth, h = c.height = thumbs[i].naturalHeight;
        const ctx = c.getContext('2d');
        ctx.drawImage(thumbs[i],0,0);
        const low = ctx.getImageData(0,0,w,h).data;
        const {width,height} = full[i];
        const high = full[i].getContext('2d').getImageData(0,0,width,height).data;
        for (let y=0;y<h;y++) for (let x=0;x<w;x++) {
          const j = Math.floor((y+.5)*height/h)*width + Math.floor((x+.5)*width/w);
          if (low[(y*w+x)*4] !== high[j*4]) throw Error('Thumbnail differs from native preview');
        }
      }
    });
    if (index===1) {
      await page.$eval('#fine-brightness',e=>{e.value='1';e.dispatchEvent(new Event('input'));});
      await click('.fine-dialog > .fine-footer button:first-of-type');
      await page.waitForFunction(()=>document.querySelector('#fine-brightness').value==='-240');
    }
    await click('.fine-dialog > .fine-footer .fine-apply:enabled');
  }
  await click('.review-row:nth-child(2) .review-id');
  await page.waitForSelector('.fine-images');
  await click('.fine-edge input');
  await page.$eval('#fine-sharpness',e=>{e.value='13';e.dispatchEvent(new Event('input'));});
  await page.waitForSelector('.fine-dialog > .fine-footer .fine-apply:enabled');
  await snap('manual');
  await click('.fine-dialog > .fine-footer .fine-apply');
  await click(auto);
  await page.waitForSelector(auto);
  assert.match(await page.$eval('.review-row.focused',e=>e.innerText),/已手动调整/);
  await click('.review-tools button:first-child');
  await click('.review-row.focused input');
  await click('.review-row.focused input');
  await click('.review > .fine-footer .fine-apply:enabled');
  await snap('confirm');
  const saved = page.waitForResponse(r=>r.url().endsWith('/apply-blocks'));
  await click('.review-confirm .fine-apply');
  const result = await saved;
  const body = JSON.parse(result.request().postData());
  console.log(body.blocks.map(b=>[b.block_id,b.brightness,b.sharpness,b.contrast]));
  assert.equal(body.blocks.length,5);
  assert.equal(body.blocks[0].sharpness,13);
  assert.equal(body.blocks[0].edge_compensation,false);
  for (const row of body.blocks.slice(1)) {
    const expected = suggestions.get(JSON.stringify(row.polygon));
    assert.deepEqual({brightness:row.brightness,sharpness:row.sharpness,contrast:row.contrast},expected);
    assert.ok(row.edge_compensation && row.candidate);
  }
  assert.ok(new Set(body.blocks.map(b=>b.brightness)).size>1);
  const response = await result.json();
  assert.equal(result.status(),200,JSON.stringify(response));
  assert.ok(response.changed>0);
  console.log('applied',response.changed);
  await page.waitForSelector('.fine-dialog',{hidden:true});
  await click('[data-e2e="compression-block-repair"]:enabled');
  await page.waitForSelector(auto);
  const undo = page.waitForResponse(r=>r.url().endsWith('/fine-tune/undo'));
  await click('.review > .fine-footer button:first-of-type');
  assert.equal((await undo).status(),200);
  console.log('undo passed');
};
