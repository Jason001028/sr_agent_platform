// Built Vue UI + ACTUAL Python diff/geometry service on synthetic preview PNGs.
// Scene/file endpoints are fixtures; no production files, mask output or SR calls.
const assert = require('assert/strict');
const http = require('http');
const fs = require('fs');
const path = require('path');
const { spawn, spawnSync } = require('child_process');
const { launchBrowser } = require('./launchBrowser');
const root = path.resolve(__dirname, '..'), dist = path.join(root, 'frontend/dist');
const venvPython = path.join(root, '.venv/Scripts/python.exe');
const python = process.env.SR_TEST_PYTHON || (fs.existsSync(venvPython) ? venvPython : 'python');
const artifacts = process.env.SR_MASK_E2E_ARTIFACTS || path.join(__dirname, 'artifacts');
const mime = { '.html':'text/html', '.js':'text/javascript', '.css':'text/css', '.svg':'image/svg+xml' };
const forbidden = [], metrics = [];
const readOnlyPosts = new Set([
  '/api/fine-tune/compare', '/api/fine-tune/eligibility', '/api/repair-restore/eligibility',
]);
let calls = 0, legacy = false, recording;
function analyze(body) {
  return new Promise((resolve, reject) => {
    const child = spawn(python, ['-c',
      'import sys,json; from backend.services.image_diff import analyze_payload; print(json.dumps(analyze_payload(json.load(sys.stdin)),allow_nan=False))'],
      { cwd:root, windowsHide:true, env:{...process.env, PYTHONUTF8:'1'} });
    let out = '', err = '';
    child.stdout.on('data', d => out += d); child.stderr.on('data', d => err += d);
    child.on('error', reject);
    child.on('close', code => code ? reject(new Error(err)) : resolve(JSON.parse(out)));
    child.stdin.end(JSON.stringify(body));
  });
}
const server = http.createServer(async (req, res) => {
  try {
    const url = new URL(req.url, 'http://localhost');
    res.setHeader('Content-Type', 'application/json');
    if (url.pathname.endsWith('/demo-gif')) {
      const chunks=[];
      for await(const chunk of req) chunks.push(chunk);
      recording=Buffer.concat(chunks);
      res.end(JSON.stringify({path:'Demo/Canvas.gif'}));return;
    }
    if (url.pathname === '/api/diff/analyze') {
      calls++; let raw = ''; for await (const chunk of req) raw += chunk;
      const result = await analyze(JSON.parse(raw));
      if (result.autoMask) metrics.push({ elapsed_ms:result.autoMask.elapsed_ms, polygons:result.autoMask.polygons.map(p => ({
        rank:p.rank, vertices:p.vertex_count, coverage:p.coverage_ratio, sourceCoverage:p.source_polygons[0]?.coverage_ratio,
        ratio:p.area_ratio, fallback:p.fallback, needs_review:p.needs_review })) });
      if (legacy) delete result.autoMask;
      res.end(JSON.stringify(result)); return;
    }
    if (url.pathname === '/api/scenes/resolve') {
      let raw=''; for await (const chunk of req) raw+=chunk;
      const input=JSON.parse(raw);
      res.end(JSON.stringify({row:{id:input.name,name:input.name,W:256,H:256,rasterPreview:null},
        resolved:{dir:'/synthetic/scene',sr_capable:false,kind:input.name.includes('NOSR')?'nosr':'input'}})); return;
    }
    if (url.pathname === '/api/queue') { res.end('{"tasks":[]}'); return; }
    // Current file loader probes ticket support before its local JPEG fallback.
    // This fixture deliberately creates no ticket/upload; production mutations
    // below remain forbidden throughout detection and review.
    if (url.pathname === '/api/image-open/tickets') { res.statusCode=404; res.end('{}'); return; }
    if (url.pathname.endsWith('/siblings')) {
      res.end(JSON.stringify({items:['PAN.jpg','PAN_NOSR.jpg'].map((id,i)=>({id,exists:true,
        srcRev:'fixture-v1',W:256,H:256,kind:i?'nosr':'input',tourIdentity:{sequence:'fixture',role:i?'nosr':'pan'}}))})); return;
    }
    if (url.pathname.startsWith('/api/')) {
      if (req.method !== 'GET' && !(req.method === 'POST' && readOnlyPosts.has(url.pathname))) {
        forbidden.push(req.method+' '+url.pathname);
      }
      res.statusCode=404; res.end('{}'); return;
    }
    let file = path.join(dist, decodeURIComponent(url.pathname));
    if (!fs.existsSync(file) || fs.statSync(file).isDirectory()) file = path.join(dist, 'index.html');
    res.setHeader('Content-Type', mime[path.extname(file)] || 'application/octet-stream');
    res.end(fs.readFileSync(file));
  } catch (e) { res.statusCode=500; res.end(JSON.stringify({detail:e.message})); }
});
let browser;
(async () => {
  await new Promise(r => server.listen(0, '127.0.0.1', r));
  try {
    browser = await launchBrowser(); const page = await browser.newPage();
    const errors=[]; page.on('pageerror', e => errors.push(e.stack));
    await page.setViewport({width:1440,height:1000});
    await page.goto('http://127.0.0.1:'+server.address().port+'/viewer');
    await page.waitForSelector('[data-e2e=diff-open]');
    await page.click('[data-e2e=set-open]');
    const approvalSwitch = '[data-e2e=set-auto-draw-approval]';
    assert.equal(await page.$eval(approvalSwitch, el => el.getAttribute('aria-checked')), 'false');
    await page.click(approvalSwitch);
    assert.equal(await page.$eval(approvalSwitch, el => el.getAttribute('aria-checked')), 'true');
    await page.keyboard.press('Escape');
    await page.waitForSelector('[data-e2e=set-panel]', { hidden: true });
    await page.evaluate(async () => {
      const pinia=document.querySelector('#app').__vue_app__.config.globalProperties.$pinia;
      window.stores={v:pinia._s.get('viewer'),d:pinia._s.get('diff')};
      const canvas=document.createElement('canvas'); canvas.width=canvas.height=256;
      const ctx=canvas.getContext('2d');
      for(let x=0;x<256;x++){ctx.fillStyle=`rgb(${50+x/3},${50+x/3},${50+x/3})`;ctx.fillRect(x,0,1,256);}
      const base=await new Promise(r=>canvas.toBlob(r,'image/jpeg',1));
      // Keep the two blocks separate after dilation of the SSIM response.
      ctx.fillStyle='white'; ctx.fillRect(30,35,65,55); ctx.fillRect(125,35,60,55);
      ctx.beginPath();ctx.arc(165,165,35,0,2*Math.PI);ctx.fill();
      const changed=await new Promise(r=>canvas.toBlob(r,'image/jpeg',1));
      stores.v.addFiles([new File([base],'PAN.jpg'),new File([changed],'PAN_NOSR.jpg')]);
    });
    await page.waitForFunction(() => stores.v.recs.length===2 && stores.v.recs.every(r=>r.src&&r.thumb&&r.route==='jpg'));
    await page.evaluate(() => {
      const {v,d}=stores;
      v.recs.sort((a,b)=>Number(a.name.includes('NOSR'))-Number(b.name.includes('NOSR')));
      v.recs.forEach((r,i)=>{r.srcRev='fixture-v1';r.sceneDir='/synthetic/scene';r.stageKind=i?'nosr':'input';
        // Normal open/drop paths have confirmed kind/revision but no tour certificate.
        delete r.tourIdentity;});
      d.aId=v.recs[0].id;d.bId=v.recs[1].id;d.advanced.blur=false;d.advanced.openKernel=1;d.advanced.closeKernel=1;
    });
    assert.equal(await page.evaluate(()=>stores.d.analyze()),true);
    assert.equal(await page.$eval('[data-e2e=auto-mask-draw]',e=>e.disabled),false);
    assert.equal(await page.$eval('[data-e2e=auto-mask-draw]',e=>Math.round(e.getBoundingClientRect().height)),32);
    await page.evaluate(async()=>{
      const {v,d}=stores; await v.activate(v.recs[0].id);
      v.addMaskPolygon(v.activeId,[[5,5],[15,5],[15,15]]);
      window.manual=JSON.stringify(v.activeRec.maskRois);d.resultVisible=false;d.display='regions';
      window.renderBefore=v.renderTick;window.panId=v.activeId;
    });
    if (process.env.SR_TRACE_DEMO) {
      await page.evaluate(()=>stores.v.setSettingsOpen(true));
      await page.waitForSelector('.demo-toggle');
      await page.click('.demo-toggle');
      await page.select('.demo-options select','Canvas');
      await page.select('.demo-options > label:nth-of-type(5) select','5');
      await page.select('.motion-row select','trace');
      assert.equal(await page.$eval('.demo-start',b=>b.disabled),false,
        await page.evaluate(()=>document.querySelector('.demo-warning')?.textContent));
      await page.click('.demo-start');
      await page.waitForFunction(()=>stores.v.toast.includes('Canvas.gif')||stores.v.toast.includes('录制失败'),{timeout:15000});
      assert(recording,await page.evaluate(()=>stores.v.toast));
      assert(await page.evaluate(()=>JSON.stringify(stores.v.activeRec.maskRois)===manual &&
        !stores.d.autoDrawing && !stores.d.autoPreparing && !stores.d.resultVisible && stores.d.display==='regions'));
      await fs.promises.mkdir(artifacts,{recursive:true});
      const check=spawnSync(python,['-c',`
import sys
from PIL import Image,ImageSequence
from backend.api.demo_gif import encode
with open(sys.argv[1],"wb") as out:
    encode(sys.stdin.buffer.read(),out,20)
with Image.open(sys.argv[1]) as gif:
    frames=[(frame.info['duration'],frame.convert('RGB').resize((160,120))) for frame in ImageSequence.Iterator(gif)]
    assert sum(t for t,_ in frames)==5000
    import numpy as np
    elapsed=0
    heat=np.asarray(frames[0][1],dtype=float)
    for duration,frame in frames:
        delta=np.abs(np.asarray(frame)-heat).mean()
        if delta>0.1:
            assert 900<=elapsed<=1200 and delta>5, (elapsed,delta)
            break
        elapsed+=duration
    else:
        raise AssertionError('missing heatmap cut')
    assert frames[0][1].tobytes()!=frames[-1][1].tobytes()
    assert len(set(f.tobytes() for _,f in frames))>5
    print("frames",len(frames))
`,path.join(artifacts,'trace.gif')],{input:recording,cwd:root});
      assert.equal(check.status,0,check.stderr.toString());
      console.log(check.stdout.toString());
      assert.deepEqual(errors,[]);assert.deepEqual(forbidden,[]);
    }
    await page.click('[data-e2e=auto-mask-draw]');
    await page.waitForFunction(()=>!!stores.d.autoDrawing || !!stores.d.error);
    assert.equal(await page.evaluate(()=>stores.d.error),'', JSON.stringify(await page.evaluate(()=>({
      error:stores.d.error, reason:stores.d.autoDrawReason, recs:stores.v.recs.map(r=>({id:r.sceneId,rev:r.srcRev,W:r.W,H:r.H,kind:r.stageKind,identity:r.tourIdentity}))
    }))));
    await page.waitForSelector('.auto-mask-pane polygon');
    assert.equal(await page.evaluate(()=>stores.v.activeRec.maskRois.length),1,'no partial writes');
    // Initial camera focus legitimately repaints the canvas. Measure SVG-only
    // drawing after the short camera transition has settled.
    await page.evaluate(async()=>{await new Promise(r=>setTimeout(r,300));window.renderBefore=stores.v.renderTick;});
    await page.waitForFunction(()=>{
      const p=document.querySelector('.auto-mask-pane g polygon');
      return p && parseFloat(getComputedStyle(p).strokeDashoffset)===0;
    });
    await fs.promises.mkdir(artifacts,{recursive:true});
    await page.screenshot({path:path.join(artifacts,'mask-auto-draw-animation.png')});
    // CSS SVG animation must not repaint the TIFF canvas once per frame.
    assert.ok(await page.evaluate(()=>stores.v.renderTick-window.renderBefore)<4);
    await page.waitForSelector('.approval-actions button');
    await page.click('.review-progress button:first-of-type');
    assert.equal(await page.evaluate(()=>stores.d.autoDrawing?.reviewing),true,'locating a pending region keeps approval open');
    assert.equal(await page.evaluate(()=>stores.v.activeRec.maskRois.length),1,'pending approval preserves only manual masks');
    await page.evaluate(async()=>{
      const ids=stores.d.autoDrawing.polygons.map(p=>p.autoDiff.region_id);
      for(const id of ids) await stores.d.reviewAutoRegion(id,'approved');
    });
    await page.waitForFunction(()=>!stores.d.autoDrawing);
    const count=await page.evaluate(()=>stores.v.activeRec.maskRois.length);
    assert.equal(count,4,'three independent regions + existing hand mask');
    const exported = await page.evaluate(async () => {
      const {v,d} = stores;
      const {W,H,thumb,maskRois} = v.activeRec;
      const polygons = maskRois.map(poly => poly.map(([x,y]) => [
        Math.max(0, Math.min(W-1, Math.round(x*(W-1)/(thumb.width-1)))),
        Math.max(0, Math.min(H-1, Math.round(y*(H-1)/(thumb.height-1)))),
      ]));
      const saved = URL.createObjectURL, click = HTMLAnchorElement.prototype.click;
      let tiff;
      URL.createObjectURL = function(blob) {
        if (blob.type === 'image/tiff') tiff = blob;
        return saved.call(URL, blob);
      };
      HTMLAnchorElement.prototype.click = function() {};
      try { await v.genMask(); }
      finally { URL.createObjectURL = saved; HTMLAnchorElement.prototype.click = click; }
      const bytes = new Uint8Array(await tiff.arrayBuffer());
      return { W, H, polygons, policy:d.result.autoMask.geometry_policy,
        origins:maskRois.map(poly=>[poly.autoDiff?.parameter_version,poly.autoDiff?.initial_points===JSON.stringify(poly)]),
        tiff:btoa(Array.from(bytes, n=>String.fromCharCode(n)).join('')) };
    });
    assert.equal(exported.policy, 'adaptive-4to6-v1');
    const compared = spawnSync(python, ['-c', [
      'import base64,io,json,sys,numpy as np',
      'from PIL import Image',
      'from backend.services.mask import rasterize_polygons',
      'd=json.load(sys.stdin)',
      'actual=np.asarray(Image.open(io.BytesIO(base64.b64decode(d["tiff"])))) != 0',
      'expected=rasterize_polygons(d["W"],d["H"],d["polygons"]) != 0',
      'print(np.count_nonzero(actual != expected))',
      'if (actual!=expected).any(): print(np.argwhere(actual!=expected).min(0),np.argwhere(actual!=expected).max(0),actual.sum(),expected.sum(),file=sys.stderr)',
    ].join('\n')], {cwd:root, input:JSON.stringify(exported), encoding:'utf8'});
    assert.equal(compared.status, 0, compared.stderr);
    assert.equal(Number(compared.stdout), 0, 'browser-exported TIFF vs backend PIL '+compared.stderr);
    await page.screenshot({path:path.join(artifacts,'mask-auto-draw-complete.png')});
    await page.evaluate(()=>stores.v.undoRoi());
    assert.equal(await page.evaluate(()=>JSON.stringify(stores.v.activeRec.maskRois)),await page.evaluate(()=>manual));
    await page.evaluate(()=>stores.v.redoRoi());
    assert.equal(await page.evaluate(()=>stores.v.activeRec.maskRois.length),count);
    await page.emulateMediaFeatures([{name:'prefers-reduced-motion',value:'reduce'}]);
    assert.equal(await page.evaluate(()=>stores.d.autoDraw()),true);
    await page.evaluate(async()=>{
      const ids=stores.d.autoDrawing.polygons.map(p=>p.autoDiff.region_id);
      for(const id of ids) await stores.d.reviewAutoRegion(id,'approved');
    });
    assert.equal(await page.evaluate(()=>stores.v.activeRec.maskRois.length),count,'repeat replaces batch');
    assert.equal(await page.evaluate(()=>stores.d.autoDrawing),null);
    await page.emulateMediaFeatures([{name:'prefers-reduced-motion',value:'no-preference'}]);
    await page.evaluate(()=>{window.pendingDraw=stores.d.autoDraw();});
    await page.waitForSelector('.auto-mask-pane polygon');
    await page.keyboard.press('Escape');
    assert.equal(await page.evaluate(()=>pendingDraw),false);
    assert.equal(await page.evaluate(()=>stores.v.activeRec.maskRois.length),count);
    await page.click('[data-e2e=set-open]');
    await page.click(approvalSwitch);
    assert.equal(await page.$eval(approvalSwitch, el => el.getAttribute('aria-checked')), 'false');
    await page.keyboard.press('Escape');
    await page.waitForSelector('[data-e2e=set-panel]', { hidden: true });
    await page.evaluate(()=>stores.v.undoRoi());
    assert.equal(await page.evaluate(()=>JSON.stringify(stores.v.activeRec.maskRois)),await page.evaluate(()=>manual));
    await page.emulateMediaFeatures([{name:'prefers-reduced-motion',value:'reduce'}]);
    await page.click('[data-e2e=auto-mask-draw]');
    await page.waitForFunction(expected=>stores.v.activeRec.maskRois.length===expected && !stores.d.autoDrawing,{},count);
    assert.equal(await page.$('.review-progress'),null,'default approval commits without opening the review panel');
    await page.emulateMediaFeatures([{name:'prefers-reduced-motion',value:'no-preference'}]);
    await page.evaluate(()=>{window.pendingDraw=stores.d.autoDraw();});
    await page.evaluate(async()=>{await stores.v.activate(stores.v.recs[1].id);});
    assert.equal(await page.evaluate(()=>pendingDraw),false);
    assert.equal(await page.evaluate(()=>stores.v.recs[0].maskRois.length),count);
    assert.equal(await page.evaluate(()=>stores.v.recs[1].maskRois?.length||0),0);
    await page.evaluate(()=>{stores.v.recs[0].srcRev='changed';});
    assert.match(await page.$eval('[data-e2e=auto-mask-draw]',e=>e.title),/请重新执行差异分析/);
    await page.click('[data-e2e=auto-mask-draw]');
    await page.waitForSelector('.diff-popover');
    await page.waitForSelector('.mc-title[title="请重新执行差异分析"]');
    await page.keyboard.press('Escape');
    await page.evaluate(()=>{stores.v.recs[0].srcRev='fixture-v1';stores.d.clearResults();});
    assert.equal(await page.evaluate(()=>stores.v.recs[0].maskRois.length),count,'clear analysis preserves mask');
    assert.equal(await page.evaluate(()=>stores.d.analyze()),true);
    await page.waitForSelector('.auto-mask-draw.ready');
    assert.equal(await page.$('.auto-draw-hint'),null,'readiness hint stays quiet after use');
    legacy=true;
    assert.equal(await page.evaluate(()=>stores.d.analyze()),true);
    assert.match(await page.$eval('[data-e2e=auto-mask-draw]',e=>e.title),/未提供自动绘制数据/);
    assert.deepEqual(errors,[]);assert.deepEqual(forbidden,[]);
    const report={analysisCalls:calls,polygons:count-1,metrics,errors,forbidden};
    await fs.promises.writeFile(path.join(artifacts,'mask-auto-draw-report.json'),JSON.stringify(report,null,2));
    console.log(JSON.stringify(report));
  } finally { if(browser) await browser.close(); server.close(); }
})().catch(e=>{console.error(e);process.exitCode=1;});
