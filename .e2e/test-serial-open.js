const { launchBrowser } = require('./launchBrowser');
const { startStaticServer } = require('./vue-lib');
const path = require('node:path');
const assert = require('node:assert/strict');
(async () => {
 const server = await startStaticServer({ dist: path.join(__dirname, '../frontend/dist') });
 const browser = await launchBrowser();
 let page;
 const errors = [];
 try {
  const mock = async () => page.evaluate(() => {
   window.mode = 'match';
   const fetchOriginal = window.fetch;
   window.fetch = async (url, init) => {
    const p = new URL(url, location.href).pathname;
    if (p === '/api/scenes/resolve') {
     if (window.mode !== 'match') return Response.json({detail:'fixture'}, {status:window.mode === 'empty' ? 404 : 500});
     const {name} = JSON.parse(init.body);
     return Response.json({row:{id:name,name:name+'.tif',srcRev:name,W:64,H:32},resolved:{dir:'/fixture/'+name,kind:'input',sr_capable:true}});
    }
    if (p.includes('/preview') && p.startsWith('/api/scenes/')) {
     const c = Object.assign(document.createElement('canvas'), {width:64,height:32});
     const ctx = c.getContext('2d'); ctx.fillStyle='green'; ctx.fillRect(0,0,64,32);
     return new Response(await new Promise(r=>c.toBlob(r,'image/jpeg')));
    }
    if (p.startsWith('/api/')) return Response.json({}, {status:404});
    return fetchOriginal(url,init);
   };
  });
  const trigger = '.serial-trigger', input = '#production-serial', panel = '#serial-search-panel';
  const layout = () => page.evaluate(() => {
   const rect = s => {const r=document.querySelector(s).getBoundingClientRect();return [r.x,r.y,r.width,r.height];};
   return ['.toolbar','.view-canvas','#viewer-file-list'].map(rect);
  });
  for (const width of [1440,1280]) {
   page = await browser.newPage();
   page.on('pageerror', error => errors.push(error.message));
   await page.setViewport({width,height:900});
   await page.goto(server.url + '/viewer');
   await page.waitForSelector(trigger,{timeout:10000}).catch(async e=>{console.log(errors,await page.evaluate(()=>document.body.innerText.slice(0,800)));throw e;});
   await mock();
   const before = await layout();
   const oldHeight = await page.evaluate(() => {
    const button = document.querySelector('.serial-trigger'); button.style.display='none';
    const h = document.querySelector('.toolbar').offsetHeight; button.style.display=''; return h;
   });
   await page.click(trigger);
   await page.waitForFunction(() => document.activeElement.id === 'production-serial');
   assert.deepEqual(await layout(),before);
   const bounds = await page.$eval(panel,e=>[e.getBoundingClientRect().left,e.getBoundingClientRect().right]);
   assert.ok(bounds[0]>=0&&bounds[1]<=width);
   assert.equal(before[0][3], oldHeight);
   assert.equal(await page.$eval(trigger,e=>Math.round(e.getBoundingClientRect().height)),32);
   assert.equal(await page.evaluate(async ()=>(await fetch('/icon/scan-text.svg')).ok),true);
   await page.type(input,'JXGF07D03_PMS_20260622052600_200516571_101_0006_001_L1_PAN');
   for (const mode of ['empty','error','match']) {
    await page.evaluate(mode=>window.mode=mode,mode);
    await page.keyboard.press('Enter');
    if(mode==='match') await page.waitForSelector('.serial-confirm');
    else await page.waitForFunction(mode=>document.querySelector('.serial-feedback').innerText.includes(mode==='empty'?'未找到':'查询失败'),{timeout:3000},mode);
    assert.deepEqual(await layout(),before);
   }
   assert.equal(await page.$eval('.serial-confirm',e=>e.innerText),'打开 1 组');
   assert.deepEqual(await page.$$eval('.serial-selected', rows => rows.map(row => row.innerText.trim())),
    ['将打开 1 张', '将打开 1 张']);
   const pan = '.serial-product input[aria-label="PAN"]';
   const mss = '.serial-product input[aria-label="MSS"]';
   assert.equal(await page.$$eval('.serial-product input:checked', boxes => boxes.length), 2);
   await page.click(mss);
   assert.equal(await page.$eval('.serial-confirm', button => button.innerText), '打开 1 组');
   await page.focus(pan);
   await page.keyboard.press('Space');
   assert.equal(await page.$eval('.serial-confirm', button => button.innerText), '打开 0 组');
   assert.equal(await page.$eval('.serial-confirm', button => button.disabled), true);
   await page.keyboard.press('Space');
   if (process.env.SERIAL_SCREENSHOT_DIR) await page.screenshot({ path: path.join(process.env.SERIAL_SCREENSHOT_DIR, width + '.png') });
   await page.keyboard.press('Escape');
   assert.equal(await page.evaluate(()=>document.activeElement.classList.contains('serial-trigger')),true);
   await page.click(trigger);
   await page.click('.serial-confirm');
   await page.waitForSelector(panel,{hidden:true,timeout:15000}).catch(async error=>{console.log(await page.$eval(panel,e=>e.innerText));throw error;});
   assert.equal(await page.$$eval('[data-image-group]',els=>els.length),1);
   assert.match(await page.$eval('[data-image-group]',e=>e.innerText),/1 张/);
   await page.waitForSelector('[data-image-group].serial-highlight');
   await page.click('.side-toggle[aria-controls="viewer-file-list"]');
   await page.click(trigger);
   await page.click(mss);
   await page.click('.serial-confirm');
   await page.waitForSelector(panel,{hidden:true});
   assert.equal(await page.$eval('.side-toggle[aria-controls="viewer-file-list"]', el => el.getAttribute('aria-expanded')), 'false');
   assert.match(await page.$eval('[data-image-group]',e=>e.innerText),/2 张/);
   await page.close();
  }
  assert.deepEqual(errors, []);
   console.log('Serial lookup passed at 1440px and 1280px');
 } finally { await browser.close(); await server.close(); }
})().catch(error=>{console.error(error);process.exitCode=1;});




