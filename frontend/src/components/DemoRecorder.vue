<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref } from 'vue';
import { useViewerStore } from '../stores/viewer';
import { batchShots, prepareMotion, motions, type Motion } from '../lib/demoMotion';
import { useDiffStore } from '../stores/diff';
import LayerSwitch from './LayerSwitch.vue';
import AgentDemoSettings from './AgentDemoSettings.vue';
import { defaults, dwell, projectShots } from '../lib/agentDemoTimeline';
import { agentStage } from '../lib/agentDemoStage';
import { useChatStore } from '../stores/chat';
import DemoHistory from './DemoHistory.vue';
import { canvasBounds, recorder, savePng, supportsMp4, type DemoOptions, type Mode } from '../lib/demoRecorder';

const viewer = useViewerStore();

const enabled = ref(false);
const mode = ref<Mode>('Global');
const agent=ref(defaults());
const directed=computed(()=>mode.value==='Agent' && agent.value.camera!=='fixed');
const compressing=ref(false);
const format = ref<'GIF' | 'MP4'>('GIF');
const fps = ref(20);
const duration = ref(30);
const recording = ref(false);
const saving = ref(false);
const seconds = ref(0);
let stop: (() => void) | undefined;

function keydown(e: KeyboardEvent) {
  if (e.key.toLowerCase() !== 'f' || e.ctrlKey || e.metaKey || e.altKey || e.isComposing ||
      (e.target as HTMLElement)?.closest?.('input,textarea,select,[contenteditable],[role=textbox]')) return;
  e.preventDefault();
  e.stopImmediatePropagation();
  stop?.();
}

const countdown=ref(0), remaining=ref(0), hold=ref(0);
const autoLength=computed(()=>directed.value && agent.value.replay && agent.value.autoDuration);
const lengthSeconds=computed(()=>{
  if(!autoLength.value) return duration.value;
  const shots=projectShots(useChatStore().messages,false,agent.value);
  const seconds=shots.reduce((sum,s)=>sum+dwell(s,agent.value),0);
  return Math.min(120,Math.max(5,Math.ceil(seconds/.86)+2*hold.value));
});
const annotations=ref(true), masks=ref(true), heatmap=ref(true);
const paused=ref(false), preparing=ref(false), status=ref('');
const halo=ref(false), ripple=ref(false), keys=ref(false), privacy=ref(false);
const motion=ref<Motion>('manual'), speed=ref(1), zoom=ref(4);
const x=ref(50),y=ref(50);
const selecting=ref(false), crop=ref<DOMRect>();
const locked = computed(() => recording.value || saving.value || preparing.value);
const sceneReady = computed(() => {
  const rec = viewer.activeRec;
  return !!(rec?.thumb && rec.sceneId && !rec.previewOnly);
});
const needsPair = computed(() => ['horizontal','vertical','sequence'].includes(motion.value));
const warning = computed(() => {
  if (!sceneReady.value) return '请先打开可写的生产 TIFF 影像。';
  if (mode.value === 'Custom' && !crop.value) return '请先框选录制区域。';
  if (directed.value) {
    const chat=useChatStore();
    if (agent.value.replay && (chat.sending||chat.loading||chat.recovery)) return '请等待会话加载或本轮执行结束后再回放。';
    if (agent.value.replay && !projectShots(chat.messages,false,agent.value).length) return '本轮没有可回放的内容，请检查会话及显示设置。';
    return '';
  }
  if (mode.value === 'Agent') return viewer.ctxRailOpen ? '' : '请先展开右侧 Agent 对话区。';
  if (needsPair.value) {
    if (viewer.compareMode !== 'flicker' || !viewer.flickerReady) return '请先进入交替对比，选择同一场景的两幅影像。';
    if (motion.value === 'sequence' && !useDiffStore().layerFor(viewer.flickerRefRec,true)) return '请先为参考影像生成热力图和 Mask。';
  } else if (motion.value !== 'manual') {
    if (viewer.compareMode !== 'off') return '请退出对比模式后使用单景运镜。';
    if (motion.value === 'roi' && !viewer.activeRec?.maskRois?.length) return '请先在画布上绘制 ROI。';
    if (motion.value === 'trace') return useDiffStore().traceReason;
    if (motion.value === 'heat' && !useDiffStore().layerFor(viewer.activeRec,true)) return '请先为当前影像生成热力图。';
  }
  return '';
});
const draft = ref<DOMRect>();
function cancelPick(event:KeyboardEvent) {
  if (event.key !== 'Escape') return;
  event.preventDefault();
  event.stopImmediatePropagation();
  finishPick(true);
}
let anchor: [number,number]|undefined;
let pauseSession: ((paused:boolean)=>void)|undefined;
let cancelled=false;
function pick() {
  viewer.setSettingsOpen(false);
  selecting.value=true;
  draft.value=undefined;
  window.addEventListener('keydown',cancelPick,true);
}
function drag(e:PointerEvent) {
  if(!anchor) return;
  const [a,b]=anchor;
  const cx=Math.min(innerWidth,Math.max(0,e.clientX)),cy=Math.min(innerHeight,Math.max(0,e.clientY));
  draft.value=new DOMRect(Math.min(a,cx),Math.min(b,cy),Math.abs(a-cx),Math.abs(b-cy));
}
function finishPick(cancel=false) {
  anchor=undefined;
  selecting.value=false;
  window.removeEventListener('keydown',cancelPick,true);
  if(!cancel && draft.value && draft.value.width>=32 && draft.value.height>=32) crop.value=draft.value;
  draft.value=undefined;
  viewer.setSettingsOpen(true);
  void nextTick(() => {
    document.querySelector('#set-demo-title')?.scrollIntoView({block:'start'});
    document.querySelector<HTMLButtonElement>('.demo-pick')?.focus({preventScroll:true});
  });
}
function options():DemoOptions {
  return {halo:halo.value,ripple:ripple.value,keys:keys.value,privacy:privacy.value,
    names:privacy.value?viewer.recs.map(r=>r.name):[],crop:crop.value};
}
function sceneId() {
  const rec=viewer.activeRec;
  if(!rec?.thumb || rec.previewOnly || !rec.sceneId) throw Error('请先打开可写的生产 TIFF 影像');
  return rec.sceneId;
}
async function screenshot(batch=false) {
  viewer.setSettingsOpen(false);
  saving.value=true; status.value='正在导出 PNG…';
  try {
    const scene=sceneId();
    await nextTick();
    if(batch) viewer.showToast(await batchShots(scene));
    else {
      const diff=useDiffStore(), previous=diff.resultVisible;
      let session: ReturnType<typeof recorder>|undefined;
      const stage=directed.value?agentStage(scene,agent.value,{...options(),png:true}):undefined;
      try {
        if(!heatmap.value) {
          diff.resultVisible=false;
          await new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
        }
        stage?.update(0,.85);
        session=recorder(mode.value,scene,'PNG',1,{...options(),stage,halo:false,ripple:false,keys:false,png:true,
          hideMask:!masks.value,hideAnnotations:!annotations.value});
        if(!await session.sample(0)) throw Error('画面不可见');
        viewer.showToast('PNG 已保存至 '+await savePng(scene,mode.value,session.output));
      } finally {session?.stop();stage?.close();diff.resultVisible=previous;}
    }
  } catch(e) {viewer.showToast(String(e));}
  finally {saving.value=false;}
}
const sleep=(ms:number)=>new Promise<void>(resolve=>setTimeout(resolve,ms));
async function start() {
  if(mode.value==='Custom' && crop.value && (crop.value.right>innerWidth || crop.value.bottom>innerHeight)){
    crop.value=undefined;
    return;
  }
  cancelled=false;
  viewer.setSettingsOpen(false);
  preparing.value=true;
  let restore: (()=>void)|undefined;
  let stage:ReturnType<typeof agentStage>|undefined;
  try {
    const scene=sceneId();
    await nextTick();
    for(remaining.value=countdown.value; remaining.value>0 && !cancelled; remaining.value--) await sleep(1000);
    if(cancelled) return;
    if(sceneId()!==scene) throw Error('倒计时期间影像已切换');
    const action=await prepareMotion(mode.value==='Agent'?'manual':motion.value,speed.value,zoom.value,x.value,y.value);
    restore=action.restore;
    if(cancelled) return;
    action.frame(0);
    await sleep(60);
    if(cancelled) return;
    const opts=options();
    opts.seconds=lengthSeconds.value;
    if(mode.value==='Canvas' && 'canvas' in action && action.canvas instanceof HTMLCanvasElement) {
      const source=action.canvas;
      const frame=canvasBounds(source.parentElement!);
      const rect=source.getBoundingClientRect();
      const sx=source.width/rect.width, sy=source.height/rect.height;
      const width=frame.width*sx, height=frame.height*sy;
      opts.stage={width,height,async draw(ctx){
        ctx.drawImage(source,(frame.x-rect.x)*sx,(frame.y-rect.y)*sy,width,height,0,0,ctx.canvas.width,ctx.canvas.height);
      }};
    }
    if(directed.value) {
      stage=agentStage(scene,agent.value,opts);
      opts.stage=stage;
      opts.halo=opts.ripple=opts.keys=false;
    }
    const session=recorder(mode.value,scene,format.value,fps.value,opts);
    const limit=lengthSeconds.value*fps.value;
    const interval=1000/fps.value, total=lengthSeconds.value*1000, still=hold.value*1000;
    const begin=performance.now();
    const gifTimeline=mode.value==='Agent' && format.value==='GIF';
    let tick=0,endedEarly=false,last=false;
    let skipped=0, pauseAt=0, end=0, waitAt=0;
    const elapsed=()=> (compressing.value?waitAt:paused.value?pauseAt:performance.now())-begin-skipped;
    seconds.value=0;
    preparing.value=false;
    recording.value=true;
    pauseSession=(value)=>{
      if(value===paused.value) return;
      if(value) pauseAt=performance.now();
      else if(!compressing.value) skipped+=performance.now()-pauseAt;
      paused.value=value;
      session.pause(value||compressing.value);
    };
    stop=()=>{
      if(!recording.value) return;
      end=gifTimeline ? tick*interval : elapsed();
      recording.value=false;
      saving.value=true; status.value='正在保存 '+format.value+'…';
      window.removeEventListener('keydown',keydown,true);
    };
    window.addEventListener('keydown',keydown,true);
    try {
      while(recording.value && tick<limit) {
        if(document.hidden || viewer.activeRec?.sceneId!==scene){endedEarly=true;break;}
        if(paused.value){await sleep(50);continue;}
        const frameStart=performance.now();
        const ms=gifTimeline ? tick*interval : elapsed();
        if(ms>=total) break;
        seconds.value=Math.floor(ms/1000);
        const progress=Math.max(0,Math.min(1,(ms-still)/(total-2*still)));
        const frozen=(ms<still && tick>0)||last;
        if(stage && !frozen) {
          const state=stage.update(ms,progress);
          if(state==='changed'){endedEarly=true;break;}
          if(state==='done') break;
          if(state==='wait') {
            if(compressing.value && performance.now()-waitAt>300000){endedEarly=true;break;}
            if(!compressing.value) {
              waitAt=performance.now();
              compressing.value=true;
              session.pause(true);
            }
            await sleep(100);
            continue;
          }
          if(compressing.value) {
            skipped+=performance.now()-waitAt;
            compressing.value=false;
            session.pause(false);
          }
        }
        if(!frozen) action.frame(progress);
        if(progress===1 && !last) {
          last=true;
          if(!stage && motion.value!=='manual') await new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
        }
        if(!await session.sample(tick,frozen)){endedEarly=true;break;}
        tick=gifTimeline ? tick+1 : Math.max(tick+1,Math.floor(elapsed()/interval));
        if(recording.value) await sleep(Math.max(0,gifTimeline ? frameStart+interval-performance.now() : tick*interval-elapsed()));
      }
    } finally {
      stop(); session.stop(); restore(); restore=undefined;
      stop=undefined; pauseSession=undefined; paused.value=false;
    }
    const path=await session.save(Math.min(limit,Math.round(end/interval)));
    viewer.showToast(format.value+(endedEarly?' 提前结束，已保存至 ':' 已保存至 ')+path);
  } catch(e) {viewer.showToast('录制失败 · '+String(e));}
  finally {stage?.close();compressing.value=false;restore?.(); preparing.value=false; saving.value=false;}
}
onBeforeUnmount(()=>{
  cancelled=true;
  window.removeEventListener('keydown',cancelPick,true);
  stop?.();
});
</script>

<template>
  <Teleport v-if="viewer.settingsOpen" to="#demo-settings">
    <section class="demo-options" data-demo-control>
      <label class="demo-toggle">
        GIF / MP4 演示录制
        <input type="checkbox" role="switch" v-model="enabled" :disabled="locked" />
        <LayerSwitch :selected="enabled" />
      </label>
      <template v-if="enabled">
        <label>录制范围
          <select v-model="mode" :disabled="locked">
            <option value="Global">全局</option><option value="Agent">Agent</option><option value="Canvas">画布</option><option value="Custom">自定义区域</option>
          </select>
        </label>
        <label>输出格式
          <select v-model="format" :disabled="locked" @change="fps = format === 'GIF' ? 20 : 30">
            <option>GIF</option><option :disabled="!supportsMp4()">MP4</option>
          </select>
        </label>
        <small v-if="!supportsMp4()">当前浏览器不支持 H.264 MP4 录制，可使用 GIF。</small>
        <label>目标帧率
          <select v-model.number="fps" :disabled="locked">
            <option v-for="rate in format === 'GIF' ? [10,15,20,25,30] : [30,60]" :key="rate" :value="rate">{{ rate }} FPS</option>
          </select>
        </label>
        <label>录制时长
          <span v-if="autoLength">自动 · {{lengthSeconds}} 秒</span>
          <select v-else v-model.number="duration" :disabled="locked">
            <option v-for="n in [5,10,15,20,30,60,90,120]" :key="n" :value="n">{{ n }} 秒</option>
          </select>
        </label>
        <small v-if="lengthSeconds>30">为控制文件大小，长录制会自动调整 GIF 采样帧率或 MP4 码率。</small>
        <small v-else-if="fps >= 30">实际帧率受设备和界面复杂度影响，连续缩放推荐使用画布模式。</small>
        <fieldset :disabled="recording||saving||preparing">
          <button v-if="mode==='Custom'" class="demo-pick" type="button" @click="pick">{{crop?crop.width+' × '+crop.height+' · 重新框选':'框选区域'}}</button>
          <label>开始倒计时 <select v-model.number="countdown"><option v-for="n in [0,3,5]" :key="n" :value="n">{{n}} 秒</option></select></label>
          <label>首尾各停留 <select v-model.number="hold"><option v-for="n in [0,1,2]" :key="n" :value="n">{{n}} 秒</option></select></label>
          <small v-if="hold">首尾停留计入总时长，提前停止时立即结束。</small>
          <AgentDemoSettings v-if="mode==='Agent'" v-model="agent"/>
          <template v-if="!directed">
          <label class="effect"><input type="checkbox" v-model="halo"/> 鼠标跟随光圈</label>
          <label class="effect"><input type="checkbox" v-model="ripple"/> 点击涟漪</label>
          <label class="effect"><input type="checkbox" v-model="keys"/> 快捷键提示</label>
          </template>
          <label class="effect"><input type="checkbox" v-model="privacy"/> 界面文本脱敏</label>
          <small v-if="privacy">隐藏常见路径、文件名、坐标、IP、输入区及带标签的用户和任务编号。影像像素及自由文本请人工复核。</small>
          <template v-if="mode!=='Agent'">
            <label class="motion-row">自动演示 <select v-model="motion"><option v-for="(title,id) in motions" :key="id" :value="id">{{title}}</option></select></label>
            <template v-if="motion!=='manual'">
              <label class="motion-row">演示速度 <select v-model.number="speed"><option :value="1">标准</option><option :value="2">快速</option></select></label>
              <small v-if="needsPair && !warning">{{motion==='sequence'?'使用已有差异图层，最后展示对比图。':'按当前视野往返展示两幅影像。'}}</small>
              <small v-if="motion==='trace'">热力图直接切到 PAN，逐个描出当前视野内的候选轮廓。仅演示，不写入 Mask。推荐画布 · GIF · 5 秒。</small>
              <template v-if="!needsPair && motion!=='heat' && motion!=='trace'">
                <label>放大倍率 {{zoom}}× <input type="range" min="2" max="16" v-model.number="zoom"/></label>
                <label v-if="['zoom','out','tour'].includes(motion)">横向 {{x}}% <input type="range" v-model.number="x"/></label>
                <label v-if="['zoom','out','pan','tour'].includes(motion)">纵向 {{y}}% <input type="range" v-model.number="y"/></label>
                <small v-if="motion==='tour'">优先依次巡览已有 ROI，未绘制时使用预设位置。</small>
              </template>
            </template>
          </template>
        </fieldset>
        <small v-if="warning && !locked" class="demo-warning" role="status">{{warning}}</small>
        <button class="demo-start" type="button" :disabled="saving||preparing||(!recording && !!warning)" @click="recording ? stop?.() : start()">
          {{ saving ? '正在保存…' : recording ? '停止录制' : preparing ? '准备录制…' : '开始录制' }}
        </button>
        <small>按 F 停止，保存至生产目录下的 Demo 文件夹。上限 48 MB。</small>
        <fieldset :disabled="locked||!sceneReady">
          <details v-if="mode!=='Agent'">
            <summary>截图图层</summary>
            <label><input type="checkbox" v-model="annotations"/> 空间标注</label>
            <label><input type="checkbox" v-model="masks"/> Mask 与绘制层</label>
            <label><input type="checkbox" v-model="heatmap"/> 当前热力图</label>
          </details>
          <button type="button" :disabled="(mode==='Custom'&&!crop)||(directed&&!!warning)" @click="screenshot()">高清截图 PNG</button>
          <button type="button" :disabled="viewer.split" @click="screenshot(true)">同视野批量截图</button>
          <small>{{viewer.split?'批量截图需要单景或交替对比模式。':'批量截图按画布视野导出底图、已有热力图和 Mask。交替对比时另存对比图。'}}</small>
          <DemoHistory v-if="viewer.activeRec?.sceneId && !viewer.activeRec.previewOnly" :scene="viewer.activeRec.sceneId" />
        </fieldset>
      </template>
    </section>
  </Teleport>
  <Teleport to="body">
    <div v-if="selecting" class="demo-crop" data-demo-control tabindex="0"
      @pointerdown="e=>{anchor=[e.clientX,e.clientY];(e.currentTarget as HTMLElement).setPointerCapture(e.pointerId)}"
      @pointermove="drag" @pointerup="e=>{drag(e);finishPick()}" @pointercancel="finishPick(true)">
      <span>{{draft ? Math.round(draft.width)+' × '+Math.round(draft.height)+' px' : '拖动框选，最小 32 × 32 px'}} · Esc 取消</span>
      <i v-if="draft" :style="{left:draft.x+'px',top:draft.y+'px',width:draft.width+'px',height:draft.height+'px'}"/>
    </div>
    <div v-if="preparing" class="demo-status" data-demo-control>{{remaining>0?remaining+' 秒后开始':'准备录制…'}} <button @click="cancelled=true">取消</button></div>
    <div v-if="recording || saving" data-demo-control class="demo-status">
      <template v-if="recording"><span class="demo-clock" :class="{paused}">{{paused?'已暂停':compressing?'精简等待中':'录制中'}} {{ String(Math.floor(seconds/60)).padStart(2,'0') }}:{{ String(seconds%60).padStart(2,'0') }}</span>
        <button type="button" @click="stop?.()">停止 <kbd>F</kbd></button>
        <button type="button" @click="pauseSession?.(!paused)">{{paused?'继续':'暂停'}}</button>
      </template>
      <template v-else>{{ status }}</template>
    </div>
  </Teleport>
</template>

<style scoped>
.demo-options, fieldset {
  display:grid;
  grid-template-columns:repeat(2,minmax(0,1fr));
  gap:8px 12px;
  min-width:0;
  color:var(--tb-fg);
  font:inherit;
}
.demo-options { padding-bottom:12px; border-bottom:1px solid var(--tb-divider); }
fieldset { margin:0; padding:0; border:0; }
.demo-toggle, fieldset, small, details, .motion-row, .demo-start, .demo-pick,
fieldset label:has(input[type=range]), fieldset :deep(details) { grid-column:1/-1; }
label { display:flex; align-items:center; gap:6px; min-width:0; }
.demo-toggle { position:relative; justify-content:space-between; font-weight:600; cursor:pointer; min-height:30px; }
.demo-toggle input { position:absolute; z-index:1; right:0; width:36px; height:20px; opacity:0; cursor:pointer; }
.demo-toggle:has(:focus-visible), :is(button,input,select,summary):focus-visible {
  outline:2px solid var(--tb-focus); outline-offset:2px; border-radius:5px;
}
input { margin:0; accent-color:var(--tb-primary); }
input[type=range] { margin-left:auto; width:62%; }
.effect,summary { cursor:pointer; min-height:22px; }
details label { margin-top:7px; }
small { color:var(--tb-muted); font-size:11px; line-height:1.55; overflow-wrap:anywhere; }
.demo-warning { padding:6px 8px; background:var(--tb-active-bg); color:var(--tb-primary); border-radius:6px; }
select,button {
  color:inherit; background:var(--tb-bg); font:inherit; cursor:pointer;
  border:1px solid var(--tb-border); border-radius:6px; padding:4px 6px;
  min-height:30px; min-width:0;
}
select { margin-left:auto; width:calc(100% - 68px); }
select:hover,button:hover:not(:disabled){background:var(--tb-hover)}
.demo-start { background:var(--tb-primary); color:white; font-weight:600; border-color:transparent; min-height:34px; }
.demo-start:hover:not(:disabled) { background:var(--tb-primary-hover); }
:is(select,button,input):disabled { opacity:.55; cursor:not-allowed; }
.demo-crop { position:fixed; inset:0; z-index:2147483647; background:#1233; cursor:crosshair; touch-action:none; user-select:none; }
.demo-crop i { position:absolute; outline:2px solid white; box-shadow:0 0 0 100vmax #0005; pointer-events:none; }
.demo-crop span,.demo-status {
  position:fixed; z-index:2147483647; top:12px; left:50%; transform:translateX(-50%);
  display:flex; align-items:center; gap:8px; padding:6px 9px;
  background:var(--tb-surface); color:var(--tb-fg); border:1px solid var(--tb-border);
  font-size:12px; font-variant-numeric:tabular-nums; border-radius:10px; box-shadow:var(--shadow-pop);
  white-space:nowrap;
}
.demo-clock { display:flex; align-items:center; gap:6px; }
.demo-clock::before { content:''; width:8px; height:8px; background:#da454d; border-radius:50%; }
.demo-clock.paused::before { background:#c68a23; }
kbd { font:inherit; color:var(--tb-muted); }
@media(max-width:400px) {
  .demo-options label:has(select) { flex-direction:column; align-items:stretch; gap:4px; }
  .demo-options select { width:100%; }
  .demo-options,fieldset{column-gap:8px}
}
</style>
