<script setup lang="ts">
import { computed, onMounted, onBeforeUnmount, reactive, ref, shallowRef, watch } from 'vue';
import { useViewerStore } from '../stores/viewer';
import { openFineTune, send, type FineTuneMeta, type FineTuneParams, type FineTuneOpenTarget } from '../lib/fineTune';
import { grayPixels } from '../lib/fineTuneDn';
import FineTuneComparison from './FineTuneComparison.vue';
import type { ComparisonView } from '../lib/fineTune';
import { paneRasterTransform } from '../lib/viewMath';

type Box = [number,number,number,number];
type Stats = { count:number; width:number; changed:number; before:number; after:number; outside:number; candidate:string };
const props = defineProps<{ target:FineTuneOpenTarget; initialView?:ComparisonView; joint?:{
  meta:FineTuneMeta; risk:Box; params:FineTuneParams & { candidate?:string; edge_compensation:boolean }
} }>();
const emit = defineEmits<{ close:[]; saved:[] }>();
const store = useViewerStore();
const dialog = ref<HTMLDialogElement>();
const meta = shallowRef<FineTuneMeta>();
const result = shallowRef<{ stats:Stats; before:Uint16Array; after:Uint16Array }>();
const directions = ['自动','水平','垂直'];
const direction = ref(0);
const controls = [
  { key:'sensitivity', name:'检测灵敏度', max:100, unit:'' },
  { key:'width', name:'最大带宽', max:16, unit:' px' },
  { key:'strength', name:'平滑强度', max:100, unit:'%' },
] as const;
const settings = reactive({ sensitivity:50, width:8, strength:100 });
const highlight = ref(false);
const showOutside = ref(true);
const error = ref('');
const pending = ref(true);
const cursor = ref<number>();
const params = props.joint?.params ?? { brightness:0, contrast:0, sharpness:0 };
const busy = computed(()=>store.fineTunePublication.busy);
const initial = shallowRef(props.initialView);
function viewerCamera(m:FineTuneMeta) {
  const pane = store.panes?.find(p=>p.active);
  const rec = pane?.rec;
  if (!pane || !rec?.thumb || rec.id !== props.target.id) return;
  const t = paneRasterTransform(pane.view,rec.thumb.width,rec.thumb.height,rec.W,rec.H,pane.rect,Math.min(devicePixelRatio||1,2));
  const zoom = t.x;
  if (zoom < 1 && zoom*Math.max(m.box[2],m.box[3]) < 240) return;
  const [ox,oy,w,h] = m.box;
  const [x,y,rw,rh] = m.region;
  const cx = (pane.rect.w/2-t.ox)/t.x, cy = (pane.rect.h/2-t.oy)/t.y;
  const inside = cx>=x && cx<x+rw && cy>=y && cy<y+rh;
  const v = {zoom,x:(ox+w/2-(inside?cx:x+rw/2))*zoom,y:(oy+h/2-(inside?cy:y+rh/2))*zoom};
  initial.value={layout:'pair',linked:true,divider:50,views:[v,{...v}]};
}
const search = computed<Box|undefined>(()=>{
  if (!props.joint) return;
  const [x,y,w,h] = props.joint.risk;
  const [, ,W,H] = props.joint.meta.box;
  const dx=w>h?128:24, dy=h>w?128:24;
  const l=Math.max(0,x-dx), t=Math.max(0,y-dy);
  return [l,t,Math.min(W,x+w+dx)-l,Math.min(H,y+h+dy)-t];
});
const contour = computed(()=>{
  const { box:[ox,oy], region:[x,y,w,h] } = meta.value!;
  return 'M'+(x-ox)+' '+(y-oy)+'h'+w+'v'+h+'h-'+w+'Z';
});
type Stamp = [number,number,number];
const texture = ref(false), automatic = ref(true), brushing = ref(false);
const radius = ref(6);
const strokes = shallowRef<Stamp[][]>([]);
const active = ref<Stamp[]>([]);
const hover = ref<Stamp>();
const limit = ref(false);
const stamps = computed(()=>strokes.value.flat());
const markers = ref(true);
let drawingPointer: number | undefined;
const bounds = computed<Box>(() => {
  if (search.value) return search.value;
  const {box:[ox,oy],region:[x,y,w,h]}=meta.value!;
  return [x-ox,y-oy,w,h];
});
function paint(e:PointerEvent, start=false) {
  const el=e.currentTarget as SVGSVGElement;
  if (busy.value || (start && (e.button!==0 || active.value.length))) return;
  if (start) {
    if (drawingPointer!==undefined) return;
    drawingPointer=e.pointerId;
    el.setPointerCapture(e.pointerId);
  }
  const rect=el.getBoundingClientRect();
  const x=Math.floor((e.clientX-rect.left)*meta.value!.box[2]/rect.width);
  const y=Math.floor((e.clientY-rect.top)*meta.value!.box[3]/rect.height);
  const [l,t,w,h]=bounds.value;
  if(x<l || y<t || x>=l+w || y>=t+h) { hover.value=undefined; return; }
  hover.value=[x,y,radius.value];
  if(drawingPointer!==e.pointerId) return;
  const last=active.value.at(-1);
  const d=last?Math.hypot(x-last[0],y-last[1]):0;
  if(last && d<1) return;
  const steps=Math.max(1,Math.ceil(d/Math.max(1,radius.value*.5)));
  for(let i=1;i<=steps;i++) {
    if(stamps.value.length+active.value.length>=4096) { limit.value=true; break; }
    active.value.push(last ? [Math.round(last[0]+(x-last[0])*i/steps),Math.round(last[1]+(y-last[1])*i/steps),radius.value] : [x,y,radius.value]);
  }
}
function finishStroke(e:PointerEvent) {
  if (drawingPointer!==e.pointerId) return;
  drawingPointer=undefined;
  if(active.value.length) strokes.value=[...strokes.value,active.value];
  active.value=[];
}
function brush() {
  if(!brushing.value && !texture.value) {
    texture.value=true;
    automatic.value=false;
  }
  brushing.value=!brushing.value;
  hover.value=undefined;
}
function resetBrush() {
  brushing.value=texture.value=limit.value=false;
  automatic.value=true;
  active.value=[];
}
let flags:Uint8Array;
function render(after:boolean) {
  const data=result.value, m=meta.value;
  if (!data || !m) return null;
  const rgba=grayPixels(after?data.after:data.before,flags,m.black,m.white);
  if (after && (highlight.value || (showOutside.value && data.stats.outside))) {
    for(let i=0;i<data.after.length;i++) {
      if(data.after[i]===data.before[i]) continue;
      const inside = flags[i]! & 4;
      if(highlight.value || (!inside && showOutside.value)) rgba.set(inside?[41,223,173]:[255,151,49],i*4);
    }
  }
  return rgba;
}
const before=computed(()=>render(false)), after=computed(()=>render(true));
const stats=computed(()=>result.value?.stats);
const request=new AbortController();
let sequence=0, running=false;
async function update(){
  if(running || !meta.value || request.signal.aborted) return;
  running=true;
  const ticket=sequence;
  const m=meta.value;
  error.value='';
  try {
    const response=await send('residual',{ token:m.token,...params,...settings,
      ...(m.residualBrush?{texture:texture.value,include_detected:automatic.value,stamps:texture.value?stamps.value:[]}:{}),
      direction:['auto','horizontal','vertical'][direction.value],search:search.value },request.signal);
    const data=await response.arrayBuffer();
    if(ticket!==sequence) return;
    const offset=4+new DataView(data).getUint32(0,true);
    const n=m.box[2]*m.box[3];
    if(data.byteLength!==offset+n*5) throw new Error('平滑预览数据不完整');
    flags=new Uint8Array(data,offset+n*4,n);
    result.value={ stats:JSON.parse(new TextDecoder().decode(new Uint8Array(data,4,offset-4))),
      before:new Uint16Array(data,offset,n),after:new Uint16Array(data,offset+n*2,n) };
  } catch(e) { error.value=String(e); }
  finally {
    running=false;
    if(ticket!==sequence) void update();
    else pending.value=false;
  }
}
watch([direction,settings,texture,automatic,strokes],()=>{ sequence++; pending.value=true; void update(); });
onMounted(async()=>{
  dialog.value!.showModal();
  try {
    if(props.joint) {
      meta.value=props.joint.meta;
    } else {
      const sample=await openFineTune(props.target,undefined,request.signal);
      meta.value=sample.meta;
      viewerCamera(sample.meta);
    }
    void update();
  } catch(e) { error.value=String(e); pending.value=false; }
});
onBeforeUnmount(()=>request.abort());
async function publish(){
  if(!stats.value?.changed || active.value.length || pending.value || busy.value || error.value) return;
  const payload={...params,candidate:stats.value.candidate};
  if(await store.publishFineTune(props.target.id,meta.value!.token,payload)){
    emit('saved'); emit('close');
  } else error.value=store.fineTunePublication.error;
}
</script>

<template>
  <Teleport to="body">
    <dialog ref="dialog" aria-label="残余带平滑" class="band" @cancel.prevent="!busy && emit('close')" @keydown.stop>
      <header><strong>残余带平滑</strong><span>{{joint?'压缩块候选 · 联合预览':'原生 PAN · 局部预览'}}</span>
        <span v-if="cursor!=null && result">DN {{result.before[cursor]}} → {{result.after[cursor]}}</span>
        <button :disabled="busy" @click="emit('close')" aria-label="关闭">×</button>
      </header>
      <FineTuneComparison v-if="meta && result" block smooth-minification :border="markers" :hide-risk="!markers" :initial-view="initial" :focus-box="joint?.risk" :contour="contour" :width="meta.box[2]" :height="meta.box[3]"
        :before="before" :after="after" @inspect="cursor=$event">
        <template #default="{scale}">
          <svg v-if="brushing" class="brush-plane" :viewBox="`0 0 ${meta.box[2]} ${meta.box[3]}`"
            @pointerdown.stop.prevent="paint($event,true)" @pointermove="paint($event)"
            @pointerleave="hover=undefined" @pointerup="finishStroke" @pointercancel="active=[];drawingPointer=undefined" @lostpointercapture="finishStroke">
            <rect :x="bounds[0]" :y="bounds[1]" :width="bounds[2]" :height="bounds[3]" fill="none" stroke="#ffbd59" :stroke-width="1.5/scale"/>
            <polyline v-if="active.length" :points="active.map(([x,y])=>(x+.5)+','+(y+.5)).join(' ')" fill="none" stroke="#27dab0" opacity=".55" stroke-linecap="round" stroke-linejoin="round" :stroke-width="2*radius"/>
            <circle v-if="hover" :cx="hover[0]+.5" :cy="hover[1]+.5" :r="hover[2]" stroke="white" :stroke-width="1.5/scale" fill="#11936e44"/>
          </svg>
        </template>
      </FineTuneComparison>
      <p aria-live="polite">
        <span v-if="error" role="alert">{{error}}</span>
        <template v-else-if="pending">正在计算原生 DN 预览…</template>
        <template v-else-if="!settings.strength">平滑强度 0% · 保持当前像元</template>
        <template v-else-if="texture">{{automatic?'自动融合 '+(stats?.count??0)+' 条 · ':''}}笔刷 {{strokes.length}} 笔 · 改动 {{stats?.changed.toLocaleString()}} 像元 · 仅预览，未写入
          <span v-if="brushing"> · 在橙框内涂抹，松开查看效果</span><span v-if="limit"> · 已达笔刷上限，请撤销或清空</span>
        </template>
        <template v-else-if="stats?.changed">检出 {{stats.count}} 条残余带 · 最大 {{stats.width}} px · {{stats.changed.toLocaleString()}} 像元　残差 {{stats.before.toFixed(1)}} → {{stats.after.toFixed(1)}} DN</template>
        <template v-else>未检测到明显残余带，可适当提高检测灵敏度。</template>
      </p>
      <fieldset :disabled="busy">
        <div v-if="meta?.residualBrush" class="brush-tools">
          <button :aria-pressed="!texture" @click="resetBrush">常规平滑</button>
          <button :aria-pressed="texture && automatic" title="扩大已检出带的修复范围，借用邻近纹理覆盖残余" @click="texture=true;automatic=true">一键融合全部残余带</button>
          <button :aria-pressed="brushing" @click="brush">{{brushing?'结束涂抹':'平滑笔刷'}}</button>
          <template v-if="texture">
            <label v-if="brushing">半径 {{radius}} px <input aria-label="笔刷半径" type="range" min="1" max="48" v-model.number="radius"></label>
            <label><input type="checkbox" v-model="automatic"> 包含自动检测</label>
            <button :disabled="!strokes.length" @click="strokes=strokes.slice(0,-1);limit=false">撤销一笔</button>
            <button :disabled="!strokes.length" @click="strokes=[];limit=false">清空笔迹</button>
          </template>
        </div>
        <div class="row">检测方向
          <div class="segments" :style="{'--index':direction}">
            <button v-for="(name,i) in directions" :key="name" :aria-pressed="direction===i" @click="direction=i">{{name}}</button>
          </div>
          <label><input type="checkbox" v-model="markers"> 显示轮廓</label>
          <label><input type="checkbox" role="switch" v-model="highlight"> 显示修复区域</label>
        </div>
        <div class="sliders">
          <label v-for="c in controls" :key="c.key">{{c.name}}<b>{{settings[c.key]}}{{c.unit}}</b>
            <input type="range" :aria-label="c.name" v-model.number="settings[c.key]" :min="c.key==='width'?1:0" :max="c.max">
          </label>
        </div>
      </fieldset>
      <footer>
        <span v-if="stats?.outside"><label><input v-model="showOutside" type="checkbox">橙色标记</label> · 原掩码外新增 {{stats.outside}} 像元，将一并写入</span>
        <button :disabled="busy" @click="emit('close')">取消</button>
        <button class="apply" :disabled="busy || active.length>0 || pending || !!error || !stats?.changed" @click="publish">
          {{busy?'正在写入…':joint?'确认联合写入 PAN':'确认写入 PAN'}}
        </button>
      </footer>
    </dialog>
  </Teleport>
</template>

<style scoped>
.band{width:min(1080px,94vw);max-height:94vh;box-sizing:border-box;border:none;border-radius:18px;padding:20px 24px;background:#fafcfb;color:#21483e;font-size:14px;accent-color:#09644f;--tb-bg:white;--tb-border:#d8e6e1;--nav-bg:#fafcfb;--nav-fg:#184536;--repair-outline:#44d9ac}
.band::backdrop{background:#0b25216b}
.brush-tools{display:flex;flex-wrap:wrap;align-items:center;gap:8px;margin-bottom:12px}
.brush-tools button{padding:6px 10px;font-size:13px}
.brush-tools button[aria-pressed=true]{background:#09644f;color:white;border-color:#09644f}
.brush-tools label{display:flex;align-items:center;gap:5px;font-size:13px}
.brush-plane{position:absolute;inset:0;width:100%;height:100%;pointer-events:all;touch-action:none;cursor:crosshair;z-index:2}
header,footer,.row{display:flex;align-items:center;gap:14px}
header{margin-bottom:14px;color:#59756d}
strong{font-size:19px;color:#123f34}
button{border:1px solid #d2e1dc;border-radius:8px;background:white;color:inherit;padding:8px 16px;cursor:pointer;font:inherit}
button:disabled{opacity:.45;cursor:default}
header button,.row label{margin-left:auto}
header button{font-size:20px;padding:2px 10px}
p{padding:11px 14px;border-radius:9px;background:#e6f3ed;font-variant-numeric:tabular-nums}
fieldset{border:0;margin:18px 0;padding:0}
.segments{position:relative;border-radius:20px;background:#e4eeea;padding:3px;isolation:isolate}
.segments:before{content:'';position:absolute;width:68px;inset:3px auto 3px 3px;border-radius:18px;background:#09644f;transform:translateX(calc(var(--index)*100%));transition:transform .23s cubic-bezier(.2,.75,.2,1);z-index:-1}
.segments button{background:transparent;border:0;width:68px;padding:6px}
.segments button[aria-pressed=true],.apply{color:white}
.sliders{display:grid;grid-template-columns:repeat(3,1fr);gap:36px;margin-top:18px}
.sliders input{display:block;width:100%;margin:10px 0}
b{float:right;font-variant-numeric:tabular-nums}
footer{justify-content:flex-end;padding-top:14px;border-top:1px solid #dce8e2}
footer span,[role=alert]{color:#964411;margin-right:auto}
.apply{background:#09644f;border-color:#09644f}
</style>
