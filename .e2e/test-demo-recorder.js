const assert = require('node:assert/strict');
const fs = require('node:fs'), http = require('node:http'), path = require('node:path');
const {launchBrowser} = require('./launchBrowser');

(async () => {
  const root = path.resolve(__dirname,'../frontend/dist');
  const uploads = [];
  const videos = new Map();
  const server = http.createServer((req,res) => {
    const url = new URL(req.url,'http://localhost');
    if(url.pathname.endsWith('/materials')) {res.end(JSON.stringify([...videos.keys()]));return;}
    if(url.pathname.includes('/materials/')) {
      res.setHeader('Content-Type','video/mp4');
      res.end(videos.get(path.basename(url.pathname)));
      return;
    }
    if (/\/demo-(gif|mp4|png)$/.test(url.pathname)) {
      const parts = [];
      req.on('data', b => parts.push(b));
      req.on('end', () => {
        uploads.push({data:Buffer.concat(parts),url});
        res.end(JSON.stringify({path:'Demo/'+url.searchParams.get('mode')+'.'+url.pathname.slice(-3)}));
      });
      return;
    }
    if (url.pathname.startsWith('/api/')) { res.writeHead(404); res.end('{}'); return; }
    let file = path.join(root,url.pathname);
    if (!file.startsWith(root+path.sep) || !fs.existsSync(file) || fs.statSync(file).isDirectory()) file = path.join(root,'index.html');
    res.setHeader('Content-Type', {'.js':'application/javascript','.css':'text/css','.html':'text/html','.svg':'image/svg+xml'}[path.extname(file)] || 'application/octet-stream');
    res.end(fs.readFileSync(file));
  });
  await new Promise(r => server.listen(0,'127.0.0.1',r));
  let browser;
  try {
    const edge = 'C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe';
    browser = await launchBrowser({executablePath:fs.existsSync(edge)?edge:undefined,
      args:['--host-resolver-rules=MAP demo.test 127.0.0.1','--no-proxy-server']});
    const page = await browser.newPage();
    page.on('pageerror',e => console.error(e.message));
    await page.setViewport({width:1280,height:800});
    await page.goto('http://demo.test:'+server.address().port+'/viewer');
    await page.waitForSelector('.at-scroll');
    await page.evaluate(async () => {
      if (isSecureContext) throw Error('Expected plain HTTP');
      const stores = document.querySelector('#app').__vue_app__.config.globalProperties.$pinia._s;
      window.v = stores.get('viewer');
      window.chat = stores.get('chat');
      const c = document.createElement('canvas');
      c.width = c.height = 300;
      c.getContext('2d').fillRect(0,0,300,300);
      const blob = await new Promise(r => c.toBlob(r,'image/jpeg'));
      await window.__viewer.openLocalImage(new File([blob],'sample.jpg',{type:'image/jpeg'}));
    });
    await page.waitForFunction(() => v.activeRec?.thumb);
    await page.evaluate(() => { v.activeRec.sceneId='scene'; v.activeRec.previewOnly=false; chat.sessionId='demo'; });
    // Opening the local fixture triggers the unlinked-file acknowledgement.
    await page.evaluate(()=>document.querySelector('.mcp-ok')?.click());
    if(process.env.SR_AGENT_DEMO) {
      const calls=[];
      page.on('request',r=>{if(r.method()==='POST' && !r.url().includes('/demo-'))calls.push(r.url());});
      await page.evaluate(()=>{
        chat.messages=[
          {seq:1,role:'user',content:'请检查当前影像，定位异常区域并说明检测结果。'},
          {seq:2,role:'assistant',content:'我会先读取影像信息，再检查差异。',toolCalls:[{id:'t1',name:'get_current_image_info',args:{}}]},
          {seq:3,role:'tool',content:'',toolName:'get_current_image_info',toolCallId:'t1',ok:true,durationMs:543},
          {seq:4,role:'assistant',content:'',toolCalls:[{id:'t2',name:'detect_repair_item',args:{}}]},
          {seq:5,role:'tool',toolCallId:'t2',toolName:'detect_repair_item',content:'',ok:false,durationMs:2050,detail:'缺少配对影像'},
          {seq:6,role:'assistant',content:'需要补充配对影像才能继续检测。'}];
        v.setSettingsOpen(true);
      });
      await page.waitForSelector('.demo-options');
      await page.click('.demo-toggle');
      await page.select('.demo-options select','Agent');
      await page.select('.agent-options select','track');
      await page.select('.agent-options label:nth-child(2) select','true');
      if(process.env.SR_AGENT_SETTINGS) {
        await page.evaluate(()=>document.querySelector('.agent-options').scrollIntoView({block:'center'}));
        await new Promise(r=>setTimeout(r,300));
        await page.$('.set-panel').then(el=>el.screenshot({path:process.env.SR_AGENT_SETTINGS}));
        return;
      }
      await page.select('.demo-options > label:nth-of-type(5) select','5');
      await page.click('.demo-start');
      await page.waitForFunction(()=>v.toast.includes('Demo/Agent.gif'),{timeout:10000});
      const frames=[];
      let ticks=0;
      const {data}=uploads.shift();
      for(let i=0;i<data.length;){
        const n=data.readUInt32BE(i+4);
        ticks+=data.readUInt32BE(i);
        frames.push(data.subarray(i+8,i+8+n)); i+=8+n;
      }
      assert.equal(ticks,100);
      assert(!frames[0].equals(frames.at(-1)));
      console.log('replay',frames.length,ticks);
      if(process.env.SR_AGENT_FRAME) fs.writeFileSync(process.env.SR_AGENT_FRAME,frames[Math.floor(frames.length*.60)]);
      assert.deepEqual(calls,[]);
      await page.evaluate(()=>{v.toast='';v.setSettingsOpen(true);});
      await page.waitForSelector('.agent-options');
      await page.select('.agent-options label:nth-child(2) select','false');
      await page.select('.agent-options label:nth-child(3) select','split');
      await page.evaluate(()=>[...document.querySelectorAll('.demo-options button')].find(b=>b.textContent.includes('高清截图')).click());
      await page.waitForFunction(()=>v.toast.includes('Demo/Agent.png'));
      const png=uploads.shift().data;
      assert.equal(png.readUInt32BE(16),1280);assert.equal(png.readUInt32BE(20),720);
      if(process.env.SR_AGENT_FRAME) fs.writeFileSync(process.env.SR_AGENT_FRAME+'.png',png);
      console.log('split PNG',png.length);
      await page.evaluate(()=>{v.toast='';v.setSettingsOpen(true);});
      await page.waitForSelector('.agent-options');
      await page.select('.agent-options label:nth-child(3) select','solo');
      await page.select('.demo-options > label:nth-of-type(5) select','15');
      if(process.env.SR_AGENT_MP4) await page.select('.demo-options > label:nth-of-type(3) select','MP4');
      await page.click('.demo-start');
      await page.waitForFunction(()=>document.querySelector('.demo-clock')?.textContent.includes('精简等待中'),{timeout:6000});
      await new Promise(r=>setTimeout(r,1200));
      await page.evaluate(()=>{chat.sending=true;chat.messages.push({seq:7,role:'user',content:'继续检查'});});
      await new Promise(r=>setTimeout(r,400));
      await page.evaluate(()=>{chat.messages.push({seq:8,role:'assistant',content:'请先补充影像。'});chat.sending=false;});
      await page.waitForFunction(()=>v.toast.includes('Demo/Agent.'),{timeout:14000});
      const live=uploads.shift().data;
      if(process.env.SR_AGENT_MP4) {
        assert(live.includes(Buffer.from('avcC')));
        const result=await page.evaluate(async base64=>{
          const video=document.createElement('video');
          video.muted=true;
          video.src=URL.createObjectURL(new Blob([Uint8Array.from(atob(base64),c=>c.charCodeAt(0))],{type:'video/mp4'}));
          video.playbackRate=3;
          await video.play();
          await new Promise((resolve,reject)=>{video.onended=resolve;video.onerror=reject;setTimeout(()=>reject(Error('timeout')),10000);});
          return [video.videoWidth,video.videoHeight,video.currentTime];
        },live.toString('base64'));
        console.log('live MP4',result);
        assert(result[0]===900 && result[1]===1200 && result[2]<10);
        return;
      }
      let liveTicks=0;
      for(let i=0;i<live.length;){liveTicks+=live.readUInt32BE(i);i+=8+live.readUInt32BE(i+4);}
      console.log('live',liveTicks);
      assert(liveTicks<250 && liveTicks>70);
      return;
    }
    if (process.env.SR_DEMO_LAYOUT) {
      await page.evaluate(()=>v.setSettingsOpen(true));
      await page.waitForSelector('.demo-options');
      await page.click('.demo-options input');
      await page.select('.demo-options select','Canvas');
      await page.evaluate(()=>{
        const motion = document.querySelector('.demo-options option[value=sequence]').parentElement;
        motion.value='sequence';motion.dispatchEvent(new Event('change',{bubbles:true}));
        document.querySelector('#set-demo-title').scrollIntoView();
      });
      await new Promise(r=>setTimeout(r,350));
      assert(await page.$eval('.demo-start',b=>b.disabled));
      for (const width of [1280,375]) {
        await page.setViewport({width,height:800});
        await page.evaluate(()=>{
          document.querySelector('.mcp-ok')?.click();
          document.querySelector('#set-demo-title').scrollIntoView();
        });
        await new Promise(r=>setTimeout(r,250));
        const dims=await page.$eval('.demo-options',e=>[e.offsetWidth,e.scrollWidth,e.offsetHeight]);
        console.log(width,dims,await page.$eval('.set-panel',e=>[e.offsetHeight,e.getBoundingClientRect().top]));
        assert(dims[1]<=dims[0]);
        assert(await page.$eval('.demo-start',b=>b.getBoundingClientRect().bottom<=innerHeight-12));
        await page.$('.set-panel').then(el=>el.screenshot({path:process.env.SR_DEMO_LAYOUT.replace('.png','-'+width+'.png')}));
      }
      return;
    }
    if (process.env.SR_MATERIALS) {
      const open = async () => {
        await page.evaluate(()=>{v.setSettingsOpen(true);v.toast='';});
        await page.waitForSelector('.demo-options');
      };
      const press = async text => page.evaluate(text=>{
        const button=[...document.querySelectorAll('.demo-options button')].find(b=>b.textContent.includes(text));
        if(!button)throw Error(text);
        button.click();
      },text);
      const saved=async()=>{
        await page.waitForFunction(()=>!v.settingsOpen && !document.querySelector('.demo-status') && !!v.toast,{timeout:8000});
        console.log(await page.evaluate(()=>v.toast));
      };
      await open();
      await page.click('.demo-options input');
      await page.select('.demo-options select','Custom');
      await press('框选区域');
      await page.waitForSelector('.demo-crop');
      await page.mouse.move(200,200);await page.mouse.down();await page.mouse.move(560,400);await page.mouse.up();
      await page.waitForSelector('.demo-options');
      await press('重新框选');
      await page.waitForSelector('.demo-crop');
      await page.keyboard.press('Escape');
      await page.waitForSelector('.demo-pick');
      assert((await page.$eval('.demo-pick',el=>el.textContent)).includes('360 × 200'));
      await press('高清截图');
      await saved();
      const image=uploads.shift();
      assert(image.url.pathname.endsWith('demo-png'));
      assert.equal(image.data.readUInt32BE(16),360);
      assert.equal(image.data.readUInt32BE(20),200);
      await open();
      await page.evaluate(()=>{v.activeRec.maskRois=[[[10,10],[100,10],[100,100]]];});
      await press('同视野批量');
      await saved();
      assert.deepEqual(uploads.splice(0).map(f=>f.url.searchParams.get('mode')),['Base','Mask']);
      await open();
      await page.select('.demo-options select','Canvas');
      await page.evaluate(()=>{
        const set=(text,val)=>{
          const label=[...document.querySelectorAll('.demo-options label')].find(l=>l.textContent.includes(text));
          const input=label.querySelector('select,input');
          if(input.type==='checkbox') input.click();
          else { input.value=val;input.dispatchEvent(new Event('change',{bubbles:true})); }
        };
        set('自动演示','zoom'); set('录制时长','5'); set('开始倒计时','3'); set('首尾各','1');
        for(const name of ['鼠标跟随','点击涟漪','快捷键提示','文本脱敏'])set(name);
      });
      const before=await page.evaluate(()=>({...v.view}));
      await page.click('.demo-start');
      await page.waitForFunction(()=>document.querySelector('.demo-status')?.textContent.includes('秒后开始'));
      await page.waitForFunction(()=>document.querySelector('.demo-status')?.textContent.includes('录制中'));
      await page.mouse.move(600,400);
      await page.click('.demo-status button:last-child');
      await page.waitForFunction(()=>document.querySelector('.demo-status')?.textContent.includes('已暂停'));
      await new Promise(r=>setTimeout(r,500));
      await page.click('.demo-status button:last-child');
      await saved();
      const gif=uploads.shift().data;
      let i=0,ticks=0,frames=0;
      while(i<gif.length){ticks+=gif.readUInt32BE(i);i+=8+gif.readUInt32BE(i+4);frames++;}
      assert.equal(ticks,100);assert(frames>5);
      assert.deepEqual(await page.evaluate(()=>({...v.view})),before);
      console.log('materials ok',frames,ticks);
      const pair=await page.evaluate(()=>{
        const a=v.activeRec; a.sceneDir='/demo';a.srcRev='a';
        const c=document.createElement('canvas'); c.width=a.thumb.width;c.height=a.thumb.height;
        const ctx=c.getContext('2d');ctx.fillStyle='white';ctx.fillRect(0,0,c.width,c.height);
        v.recs.push({...a,id:a.id+100,name:'second',sceneId:'another',srcRev:'b',thumb:c});
        return v.openComparePair(a.id,a.id+100);
      });
      assert(pair);
      await open();
      await page.evaluate(()=>{
        const change=(id,val)=>{
          const el=document.querySelectorAll('.demo-options fieldset select')[id];
          el.value=val;el.dispatchEvent(new Event('change',{bubbles:true}));
        };
        change(0,'0');change(1,'0');change(2,'horizontal');
      });
      await page.click('.demo-start');
      await page.waitForSelector('.demo-status');
      await saved();
      const wipe=uploads.shift().data;
      const hashes=new Set();
      for(let i=0;i<wipe.length;){
        const n=wipe.readUInt32BE(i+4);
        hashes.add(wipe.subarray(i+8,i+8+n).toString('base64')); i+=8+n;
      }
      assert(hashes.size>4);
      assert.equal(await page.evaluate(()=>v.flickerShowingAlt),false);
      console.log('curtain frames',hashes.size);
      return;
    }
    for (const [mode,fmt,fps] of process.env.SR_JOIN ? [['Agent','mp4',30],['Canvas','mp4',30]] : process.env.SR_ONLY_VIDEO ? [['Canvas','mp4',60]] : [['Global','gif',20],['Agent','gif',15],['Canvas','gif',25],['Agent','mp4',30],['Canvas','mp4',60]]) {
      await page.evaluate(() => { v.toast=''; v.setSettingsOpen(true); });
      await page.waitForSelector('.demo-options');
      if (mode === 'Global' || process.env.SR_ONLY_VIDEO || (process.env.SR_JOIN && mode==='Agent')) await page.click('.demo-options input');
      await page.select('.demo-options select',mode);
      const select = n => '.demo-options label:nth-of-type('+n+') select';
      await page.select(select(3),fmt.toUpperCase());
      await page.select(select(4),String(fps));
      if (fps===60) {
        await page.select(select(5),'5');
        await page.evaluate(() => {
          const ctx = document.querySelector('.draw-canvas').getContext('2d');
          window.motion = setInterval(() => {
            ctx.fillStyle='hsl('+Math.floor(performance.now())%360+' 100% 50%)';
            ctx.fillRect(50,50,150,150);
          }, 15);
        });
      }
      await page.click('.demo-start');
      await new Promise(r => setTimeout(r,800));
      console.log(mode,await page.evaluate(() => [v.toast,document.querySelector('.demo-status')?.textContent]));
      await page.evaluate(mode => {
        chat.messages=[{seq:1,role:'assistant',content:'Recording '+mode+' '+Date.now()}];
        const ctx=document.querySelector('.draw-canvas').getContext('2d');
        ctx.fillStyle=mode==='Canvas'?'blue':'red';ctx.fillRect(50,50,150,150);
      },mode);
      if (mode==='Global') { await page.focus('.at-input'); await page.keyboard.press('f'); assert(await page.$('.demo-status button')); }
      await new Promise(r => setTimeout(r,900));
      if (fps===60 || (mode === 'Agent' && process.env.SR_DEMO_LONG)) await page.waitForFunction(() => !document.querySelector('.demo-status'),{timeout:35000});
      else if (mode === 'Canvas') await page.click('.demo-status button');
      else { await page.evaluate(() => document.activeElement.blur()); await page.keyboard.press('f'); }
      await page.waitForFunction(() => !document.querySelector('.demo-status'),{timeout:5000});
      console.log(await page.evaluate(() => v.toast));
      const {data,url} = uploads.shift();
      assert.equal(url.searchParams.get('fps'),String(fps));
      assert(url.pathname.endsWith('demo-'+fmt));
      assert(data);
      // Exercise the real API with the binary samples emitted on plain HTTP.
      const check = require('node:child_process').spawnSync('python', ['-c', `
import sys, tempfile
from pathlib import Path
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image
from backend.api import paths, demo_gif
with tempfile.TemporaryDirectory() as directory:
    root = Path(directory)
    Image.new("L",(20,20)).save(root / "PAN.tif")
    app = FastAPI()
    app.state.scenes_root = root
    app.include_router(demo_gif.router)
    response = TestClient(app).post("/api/scenes/" + paths.scene_id("PAN.tif") + "/demo-" + sys.argv[2] + "?mode=" + sys.argv[1] + "&fps=" + sys.argv[3], content=sys.stdin.buffer.read())
    assert response.status_code == 200, response.text
    if sys.argv[2] == "mp4":
        assert Path(response.json()["path"]).suffix == ".mp4"
        sys.exit()
    with Image.open(response.json()["path"]) as gif:
        assert gif.n_frames > 1 and gif.info["loop"] == 0
        gif.seek(gif.n_frames-1)
        gif.load()
        if sys.argv[1] == "Canvas":
            assert gif.convert("RGB").getpixel((100,100))[2] > 220
`, mode,fmt,String(fps)], {cwd: path.resolve(__dirname,'..'), input:data,timeout:60000});
      assert.equal(check.status,0,check.stderr?.toString() || String(check.error));
      if (fmt==='mp4') {
        videos.set(mode+'_20261224_120001.mp4',data);
        const result=await page.evaluate(async base64=>{
          clearInterval(window.motion);
          const v=document.createElement('video');
          v.src=URL.createObjectURL(new Blob([Uint8Array.from(atob(base64),c=>c.charCodeAt(0))],{type:'video/mp4'}));
          v.muted=true;
          await v.play();
          await new Promise((resolve,reject)=>{v.onended=resolve;v.onerror=reject;setTimeout(()=>reject(Error('playback timeout')),9000)});
          return [v.videoWidth,v.videoHeight,v.currentTime,v.getVideoPlaybackQuality().totalVideoFrames];
        },data.toString('base64'));
        console.log(fmt, fps, result);
        assert(result[0]>0 && result[3]>1);
        if(fps===60) assert(result[2]>4 && result[2]<6);
        continue;
      }
      const frames = [];
      let ticks = 0;
      for (let i=0;i<data.length;) {
        ticks += data.readUInt32BE(i);
        const n = data.readUInt32BE(i+4);
        frames.push(data.subarray(i+8,i+8+n)); i+=n+8;
      }
      console.log(mode,frames.length,ticks);
      if (mode==='Agent' && process.env.SR_DEMO_LONG) assert.equal(ticks,30*fps);
      assert(frames.length>1);
      if (mode==='Canvas') {
        const pixel=await page.evaluate(async src => {
          const image = new Image();
          image.src = src;
          await image.decode();
          const ctx=document.createElement('canvas').getContext('2d');
          ctx.drawImage(image,0,0);
          return [...ctx.getImageData(100,100,1,1).data];
        },'data:image/jpeg;base64,'+frames.at(-1).toString('base64'));
        assert(pixel[2]>220 && pixel[0]<30);
      }
      assert(!frames[0].equals(frames.at(-1)));
    }
    if(videos.size===2) {
      await page.evaluate(()=>v.setSettingsOpen(true));
      await page.waitForSelector('.clips');
      await page.evaluate(()=>document.querySelector('.clips').parentElement.open=true);
      await page.waitForSelector('.clips input');
      for(const input of await page.$$('.clips input')) await input.click();
      await page.evaluate(()=>document.querySelector('.clips').parentElement.open=false);
      await page.evaluate(()=>document.querySelector('.clips').parentElement.open=true);
      assert.equal(await page.$$eval('.clips input:checked',els=>els.length),2);
      console.log(await page.evaluate(()=>{
        const btn=document.querySelector('.clips').parentElement.querySelector(':scope > button:last-of-type');
        btn.click();
        return [btn.textContent,btn.disabled,document.querySelectorAll('.clips input:checked').length];
      }));
      await page.waitForFunction(()=>document.querySelector('.clips').parentElement.querySelector('[role=status]').textContent && !document.querySelector('.clips').parentElement.textContent.includes('正在拼接'),{timeout:20000});
      console.log(await page.evaluate(()=>document.querySelector('.clips').parentElement.textContent));
      const joined=uploads.shift();
      assert.equal(joined.url.searchParams.get('mode'),'Montage');
      assert(joined.data.includes(Buffer.from('avcC')));
      console.log('MP4 montage',joined.data.length);
    }
  } finally { await browser?.close(); server.close(); }
})().catch(e => { console.error(e); process.exitCode=1; });

