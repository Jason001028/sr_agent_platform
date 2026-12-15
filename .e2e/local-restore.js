const assert=require('node:assert/strict');
module.exports=async page=>{
  const dir='docs/planning/block-local-restore';
  require('node:fs').mkdirSync(dir,{recursive:true});
  page.on('pageerror',e=>console.error(e.message));
  const click=async s=>{await page.waitForSelector(s,{visible:true,timeout:8000});await page.click(s)};
  await click('[data-e2e="local-restore"]:enabled');
  await page.keyboard.press('Escape');
  await page.waitForSelector('[data-e2e="local-restore"]:not(.on)');
  await page.evaluate(()=>{
    const v=window.__viewer;
    v.enterDraw(); v.commitRect({x0:3424,y0:3616,x1:3999,y1:3711}); v.exitDraw();
  });
  await click('[data-e2e="compression-block-repair"]:enabled');
  await click('.fine-edge input');
  const brightness=value=>page.$eval('[aria-label="亮度精确 DN"]',(e,v)=>{e.value=v;e.dispatchEvent(new Event('change'))},value);
  await brightness(-55);
  await click('.local-open:enabled');
  await click('.restore section input[type=checkbox]');
  const box=await page.$eval('.restore canvas',e=>e.getBoundingClientRect().toJSON());
  const draw=async(x,y,w,h,name)=>{
    const move=(a,b)=>page.mouse.move(box.x+a*box.width/768,box.y+b*box.height/288);
    await move(x+.5,y+.5);await page.mouse.down();await move(x+w-.5,y+h-.5);await page.mouse.up();
    await page.waitForSelector('.restore .apply:enabled',{timeout:5000});
    console.log(await page.$eval('.restore p',e=>e.innerText));
    const selected=await page.$eval('.restore select',e=>e.selectedOptions[0].text);
    assert.ok(selected.includes((3328+x)+', '+(3520+y)+' · '+w+'×'+h),selected);
    const shown=await page.$eval('.restore [data-mode=move]',e=>e.getBoundingClientRect().toJSON());
    assert.ok(Math.abs(shown.y-box.y-190*box.height/288)<1);
    if(name)await page.screenshot({path:dir+'/'+name+'.png'});
  };
  await draw(160,190,80,2,'single');
  assert.match(await page.$eval('.restore p',e=>e.innerText),/核心改动 160 px/);
  const measure=async()=>{
    const times=await page.evaluate(async()=>{
      const slider=document.querySelector('.restore input[type=range]');
      const times=[];
      for(let i=0;i<25;i++){
        const start=performance.now();
        slider.value=String(76+i);slider.dispatchEvent(new Event('input'));
        await new Promise(done=>{
          function tick(){if(document.querySelector('.restore .apply:enabled'))done();else requestAnimationFrame(tick)}
          requestAnimationFrame(tick);
        });
        times.push(performance.now()-start);
      }
      return times.sort((a,b)=>a-b);
    });
    console.log('P50/P95',times[12],times[23]);
  };
  await measure();
  await draw(330,130,44,27,'multi');
  await draw(640,112,52,50,'cross');
  await click('.restore section button:last-child');
  assert.equal(await page.$$eval('.restore option',a=>a.length),2);
  await draw(640,112,52,50);
  for(let i=0;i<13;i++)await draw(115+i*35,104,16,12);
  assert.equal(await page.$$eval('.restore option',a=>a.length),16);
  await measure();
  await click('.restore .apply');
  await brightness(-48);
  await click('.local-open:enabled');
  await page.waitForSelector('.restore .apply:enabled');
  assert.equal(await page.$$eval('.restore option',a=>a.length),16);
  await click('.restore .apply');
  await click('.fine-dialog .fine-apply:enabled');
  await page.waitForSelector('.fine-dialog',{hidden:true,timeout:20000});
  await click('[data-e2e="local-restore"]:enabled');
  await page.evaluate(()=>window.__viewer.commitRect({x0:3800,y0:3652,x1:3860,y1:3670}));
  await page.evaluate(()=>{
    window.restoreExports=[];
    HTMLAnchorElement.prototype.click=async function(){
      const blob=await (await fetch(this.href)).blob();
      window.restoreExports.push(this.download.endsWith('.txt')?await blob.text():new Uint8Array(await blob.arrayBuffer()).slice(0,2).join(','));
    };
  });
  for(const n of [1,2]){
    await click('.restore .exports .trigger:enabled');
    await click('.restore .menu button:nth-of-type('+n+')');
    await page.waitForFunction(i=>window.restoreExports.length===i,{timeout:12000},n);
  }
  const [txt,word]=await page.evaluate(()=>window.restoreExports);
  assert.match(txt,/边界残差融合 boundary-v1/);
  assert.equal(word,'80,75');
  await click('.restore .apply:enabled');
  await page.waitForSelector('.restore',{hidden:true,timeout:20000});
};