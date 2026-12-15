<script setup lang="ts">
import { computed, onMounted, onBeforeUnmount, reactive, ref, shallowRef, watch } from 'vue';
import { useViewerStore } from '../stores/viewer';
import { openFineTune, send, type FineTuneMeta, type FineTuneParams, type FineTuneOpenTarget } from '../lib/fineTune';
import { grayPixels } from '../lib/fineTuneDn';
import FineTuneComparison from './FineTuneComparison.vue';

type Box = [number,number,number,number];
type Stats = { count:number; width:number; changed:number; before:number; after:number; outside:number; candidate:string };
const props = defineProps<{ target:FineTuneOpenTarget; joint?:{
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
watch([direction,settings],()=>{ sequence++; pending.value=true; void update(); },{flush:'sync'});
onMounted(async()=>{
  dialog.value!.showModal();
  try {
    if(props.joint) {
      meta.value=props.joint.meta;
    } else {
      const sample=await openFineTune(props.target,undefined,request.signal);
      meta.value=sample.meta;
    }
    void update();
  } catch(e) { error.value=String(e); pending.value=false; }
});
onBeforeUnmount(()=>request.abort());
async function publish(){
  if(!stats.value || pending.value || busy.value || error.value) return;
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
      <FineTuneComparison v-if="meta && result" block border :focus-box="joint?.risk" :contour="contour" :width="meta.box[2]" :height="meta.box[3]"
        :before="before" :after="after" @inspect="cursor=$event"/>
      <p aria-live="polite">
        <span v-if="error" role="alert">{{error}}</span>
        <template v-else-if="pending">正在计算原生 DN 预览…</template>
        <template v-else-if="!settings.strength">平滑强度 0% · 保持当前像元</template>
        <template v-else-if="stats?.changed">检出 {{stats.count}} 条残余带 · 最大 {{stats.width}} px · {{stats.changed.toLocaleString()}} 像元　残差 {{stats.before.toFixed(1)}} → {{stats.after.toFixed(1)}} DN</template>
        <template v-else>未检测到明显残余带，可适当提高检测灵敏度。</template>
      </p>
      <fieldset :disabled="busy">
        <div class="row">检测方向
          <div class="segments" :style="{'--index':direction}">
            <button v-for="(name,i) in directions" :key="name" :aria-pressed="direction===i" @click="direction=i">{{name}}</button>
          </div>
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
        <button class="apply" :disabled="busy || pending || !!error || !stats?.changed" @click="publish">
          {{busy?'正在写入…':joint?'确认联合写入 PAN':'确认写入 PAN'}}
        </button>
      </footer>
    </dialog>
  </Teleport>
</template>

<style scoped>
.band{width:min(1080px,94vw);max-height:94vh;box-sizing:border-box;border:none;border-radius:18px;padding:20px 24px;background:#fafcfb;color:#21483e;font-size:14px;accent-color:#09644f;--tb-bg:white;--tb-border:#d8e6e1;--nav-bg:#fafcfb;--nav-fg:#184536;--repair-outline:#44d9ac}
.band::backdrop{background:#0b25216b}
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
