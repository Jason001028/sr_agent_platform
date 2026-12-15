<script setup lang="ts">
import {computed,onMounted,onBeforeUnmount,ref,shallowRef,watch} from 'vue';
import {useViewerStore} from '../stores/viewer';
import QualityExport from './QualityExport.vue';
import {evaluator} from '../lib/blockQuality';
import type {Report} from '../lib/qualityReport';
import {compactScore} from '../lib/liveScore';
import {openFineTune,send,restoreNote,type FineTuneMeta,type FineTuneOpenTarget,type RestoreRegion,type RestoreStats} from '../lib/fineTune';
import {grayPixels} from '../lib/fineTuneDn';
import FineTuneComparison from './FineTuneComparison.vue';

const props=defineProps<{target:FineTuneOpenTarget;joint?:{meta:FineTuneMeta;regions:RestoreRegion[];params:object}}>();
const emit=defineEmits<{close:[];accept:[RestoreRegion[]]}>();
const store=useViewerStore();
const dialog=ref<HTMLDialogElement>();
const meta=shallowRef<FineTuneMeta>();
const list=ref<RestoreRegion[]>(props.joint?.regions.map(r=>({...r}))??[]);
const index=ref(0), active=computed(()=>list.value[index.value]);
const ranges=ref(false), drawing=ref(true), raw=ref(false), cursor=ref<number>();
const error=ref(''), pending=ref(true), busy=computed(()=>store.fineTunePublication.busy);
const frame=shallowRef<{stats:RestoreStats & {candidate:string};original:Uint16Array;current:Uint16Array;out:Uint16Array;flags:Uint8Array}>();
const stats=computed(()=>frame.value?.stats);
const report=computed<Report|undefined>(()=>{
  const m=meta.value,f=frame.value;
  if(!m||!f||props.joint||pending.value||error.value)return;
  const q=evaluator(f.current,f.flags,m,[])(f.out,{brightness:0,sharpness:0,contrast:0});
  return {scope:'局部还原',status:'预评估 · 未写入',scene:m.scene_id,revision:m.revision,image:m.image_name??'PAN',
    time:new Date().toLocaleString('sv-SE'),entries:[{id:'01',q,note:'当前版本'+restoreNote(list.value,f.stats)}]};
});
const controls=[{key:'strength',label:'还原强度',max:100,unit:'%'},{key:'padding',label:'边缘过渡',max:16,unit:' px'}] as const;
const params=props.joint?.params??{brightness:0,sharpness:0,contrast:0,edge_compensation:false};
const signal=new AbortController();
let version=0, running=false, timer:ReturnType<typeof setTimeout>;
async function preview(){
  const m=meta.value;
  if(!m||running||signal.signal.aborted)return;
  running=true;
  const ticket=version;
  error.value='';
  try{
    const response=await send('restore',{...params,history:!props.joint,token:m.token,regions:list.value},signal.signal);
    const data=await response.arrayBuffer();
    if(ticket!==version)return;
    const start=4+new DataView(data).getUint32(0,true), n=m.box[2]*m.box[3];
    if(data.byteLength!==start+7*n)throw Error('预览数据不完整');
    frame.value={stats:JSON.parse(new TextDecoder().decode(new Uint8Array(data,4,start-4))),
      original:new Uint16Array(data,start,n),current:new Uint16Array(data,start+2*n,n),
      out:new Uint16Array(data,start+4*n,n),flags:new Uint8Array(data,start+6*n,n)};
  }catch(e){error.value=String(e)}
  finally{
    running=false;
    if(ticket!==version)void preview();
    else pending.value=false;
  }
}
watch(list,()=>{
  version++; pending.value=true;
  clearTimeout(timer);
  if(!running)timer=setTimeout(preview,24);
},{deep:true,flush:'sync'});
onMounted(async()=>{
  dialog.value!.showModal();
  try{
    const m=meta.value=props.joint?.meta??(await openFineTune(props.target,undefined,signal.signal)).meta;
    if(!props.joint){
      const [x,y,width,height]=m.region;
      list.value.push({x,y,width,height,padding:4,strength:100});
    }else void preview();
  }catch(e){error.value=String(e)}
});
onBeforeUnmount(()=>{clearTimeout(timer);signal.abort()});
function render(key:'original'|'current'|'out'){
  const f=frame.value,m=meta.value;
  return f&&m?grayPixels(f[key],f.flags,m.black,m.white):null;
}
const left=computed(()=>render(raw.value?'original':'current')),right=computed(()=>render('out'));
let drag:{x:number;y:number;r:RestoreRegion;mode:string;rect:DOMRect}|undefined;
function point(e:PointerEvent){
  const rect=drag?.rect??(e.currentTarget as SVGSVGElement).getBoundingClientRect();
  const [a,b,w,h]=meta.value!.box;
  return {x:a+Math.max(0,Math.min(w-1,Math.floor((e.clientX-rect.left)*w/rect.width))),
          y:b+Math.max(0,Math.min(h-1,Math.floor((e.clientY-rect.top)*h/rect.height)))};
}
function start(e:PointerEvent){
  const el=e.target as Element;
  const mode=el.getAttribute('data-mode')||'new';
  if(!drawing.value&&mode==='new')return;
  e.stopPropagation();
  const p=point(e);
  if(mode==='new'){
    list.value.push({...p,width:1,height:1,strength:100,padding:4});
    index.value=list.value.length-1;
  }else index.value=Number(el.getAttribute('data-index'));
  drag={...p,r:{...active.value!},mode,rect:(e.currentTarget as Element).getBoundingClientRect()};
  (e.currentTarget as Element).setPointerCapture(e.pointerId);
}
function move(e:PointerEvent){
  if(!drag||!active.value||!(e.currentTarget as Element).hasPointerCapture(e.pointerId))return;
  const p=point(e),{r,mode}=drag;
  const [a,b,w,h]=meta.value!.box;
  if(mode==='move'){
    active.value.x=Math.max(a,Math.min(a+w-r.width,r.x+p.x-drag.x));
    active.value.y=Math.max(b,Math.min(b+h-r.height,r.y+p.y-drag.y));
  }else Object.assign(active.value,{x:Math.min(p.x,r.x),y:Math.min(p.y,r.y),width:Math.abs(p.x-r.x)+1,height:Math.abs(p.y-r.y)+1});
}
function remove(i:number){
  list.value.splice(i,1);
  index.value=Math.max(0,Math.min(index.value,list.value.length-1));
}
async function accept(){
  if(!meta.value||!stats.value||pending.value||busy.value||error.value)return;
  const regions=list.value.map(r=>({...r}));
  if(props.joint)emit('accept',regions);
  else{
    const payload={brightness:0,sharpness:0,contrast:0,edge_compensation:false,regions,candidate:stats.value.candidate};
    if(!await store.publishFineTune(props.target.id,meta.value.token,payload)){
      error.value=store.fineTunePublication.error;
      return;
    }
  }
  emit('close');
}
</script>

<template>
<Teleport to="body">
<dialog ref="dialog" class="restore" aria-label="局部还原" @keydown.stop @cancel.prevent="drawing?drawing=false:!busy&&emit('close')">
  <header><strong>局部还原</strong>{{joint?'确认后返回调参，应用时统一写入':'当前版本备份 · 确认后写入 PAN'}}
    <QualityExport v-if="report" :report="report"/>
    <span v-if="cursor!=null&&frame">原始 {{frame.original[cursor]}}　整体修复 {{frame.current[cursor]}}　局部还原 {{frame.out[cursor]}} DN</span>
  </header>
  <FineTuneComparison v-if="meta&&frame" block :labels="[raw?'修复前原始影像':'当前修复结果','局部还原结果']" contour=""
    :width="meta.box[2]" :height="meta.box[3]" :before="left" :after="right" @inspect="cursor=$event" v-slot="{scale}">
    <svg class="restore-overlay" :viewBox="'0 0 '+meta.box[2]+' '+meta.box[3]" @pointerdown="start" @pointermove="move" @lostpointercapture="drag=undefined">
      <rect v-if="drawing" width="100%" height="100%" fill="transparent" style="pointer-events:all;cursor:crosshair"/>
      <rect v-if="ranges && joint" :x="meta.region[0]-meta.box[0]" :y="meta.region[1]-meta.box[1]"
        :width="meta.region[2]" :height="meta.region[3]" stroke="#ffbc67" fill="none" :stroke-width="1/scale" :stroke-dasharray="6/scale+' '+4/scale"/>
      <g v-if="ranges" :transform="'translate('+-meta.box[0]+' '+-meta.box[1]+')'">
        <g v-for="(r,i) in list" :key="i" :transform="'translate('+r.x+' '+r.y+')'">
          <rect :x="-r.padding" :y="-r.padding" :width="r.width+2*r.padding" :height="r.height+2*r.padding" :rx="r.padding"
            stroke="#95ffcf" fill="#a5ffd833" :stroke-width="1/scale" :stroke-dasharray="4/scale+' '+3/scale"/>
          <rect :width="r.width" :height="r.height" fill="transparent" stroke="#08654c" :stroke-width="(index===i?3:1.5)/scale"
            :data-index="i" data-mode="move" style="pointer-events:all;cursor:move"/>
          <text :y="-4/scale" fill="white" stroke="#064432" paint-order="stroke" :stroke-width="3/scale" :font-size="14/scale">{{i+1}}</text>
          <circle :cx="r.width" :cy="r.height" :r="5/scale" fill="#08654c" stroke="white" :stroke-width="1/scale"
            :data-index="i" data-mode="resize" style="pointer-events:all;cursor:nwse-resize"/>
        </g>
      </g>
    </svg>
  </FineTuneComparison>
  <section v-if="frame">
    <button :aria-pressed="drawing" @click="drawing=!drawing">{{drawing?'连续框选 · Esc 平移':'平移 · 点击框选'}}</button>
    <label><input type="checkbox" v-model="ranges">显示还原范围</label>
    <label><input type="checkbox" v-model="raw">左图看原始</label>
    <select v-model="index" :disabled="!list.length"><option v-for="(r,i) in list" :value="i" :key="i">#{{i+1}}　{{r.x}}, {{r.y}} · {{r.width}}×{{r.height}}</option></select>
    <button :disabled="!active" @click="remove(index)">删除</button><button :disabled="!active" @click="remove(list.length-1)">撤销框选</button>
  </section>
  <p v-if="error" role="alert">{{error}}</p>
  <p v-else-if="pending">正在计算原生 DN…</p>
  <p v-else-if="stats">{{list.length}} 处　核心改动 {{stats.core}} px　外围融合 {{stats.padding}} px　边界亮差 {{stats.before}} → {{stats.after}} DN
    <span v-if="report"> · {{compactScore(report.entries[0]?.q?.rating)}}</span>
    <span v-if="stats.missing"> · {{stats.missing}} 像元缺少有效数据</span>
    <span v-if="stats.after>20"> · 请检查亮暗环或框内高亮区域</span>
    <span v-if="!list.length">在任一图上拖框，开启范围后可移动和缩放矩形</span>
  </p>
  <div class="control-space">
  <section v-if="active" class="controls">
    <label v-for="c in controls" :key="c.key">{{c.label}}
      <input type="range" min="0" :max="c.max" v-model.number="active[c.key]">
      <input type="number" min="0" :max="c.max" :value="active[c.key]" @change="active[c.key]=Math.max(0,Math.min(c.max,Math.round(Number(($event.target as HTMLInputElement).value))))">{{c.unit}}
    </label>
  </section>
  </div>
  <footer><small>{{ranges&&joint?'橙线为压缩块边界 · ':''}}只改动原修复涉及的有效像元</small>
    <button :disabled="!active" @click="Object.assign(active!,{strength:100,padding:4})">重置参数</button>
    <button @click="list=[];index=0">清空选区</button><button :disabled="busy" @click="emit('close')">取消</button>
    <button class="apply" :disabled="busy||pending||!!error||!stats||(!joint&&!stats.core&&!stats.padding)" @click="accept">确认还原</button>
  </footer>
</dialog>
</Teleport>
</template>
<style scoped>
.restore-overlay{position:absolute;inset:0;width:100%;height:100%}
.restore{width:min(1120px,94vw);max-height:94vh;box-sizing:border-box;border:none;border-radius:18px;padding:20px 24px;background:#fafcfb;color:#21483e;font-size:14px;accent-color:#09644f;--tb-bg:white;--tb-border:#d8e6e1;--nav-bg:#fafcfb;--nav-fg:#184536}
.restore::backdrop{background:#0b25216b}
header,footer,section,label{display:flex;align-items:center;gap:12px;flex-wrap:wrap}
header,section{margin-bottom:14px}
strong{font-size:19px}
header span,select{margin-left:auto}
button,select,input[type=number]{border:1px solid #d2e1dc;border-radius:8px;background:white;color:inherit;padding:7px 12px;font:inherit}
button{cursor:pointer}
button:disabled{opacity:.45;cursor:default}
p,button[aria-pressed=true]{background:#e6f3ed}
p{padding:11px 14px;border-radius:9px;font-variant-numeric:tabular-nums}
p span,[role=alert]{color:#964411}
.control-space{display:flow-root;min-height:54px}
.controls label,input[type=range]{flex:1}
input[type=number]{width:80px}
footer{justify-content:flex-end;padding-top:14px;border-top:1px solid #dce8e2}
small{margin-right:auto}
.apply{background:#09644f;color:white}
</style>
