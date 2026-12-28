<script setup lang="ts">
import { computed, ref, watch } from 'vue';
import { joinVideos, materialsUrl, supportsMp4 } from '../lib/demoRecorder';

const props=defineProps<{scene:string}>();
const files=ref<string[]>([]), selected=ref<string[]>([]);
const preview=ref(''), note=ref(''), busy=ref(false);
const url=computed(()=>materialsUrl(props.scene));
watch(url,()=>{ files.value=[]; selected.value=[]; preview.value=''; note.value=''; });
function toggle(event:Event) {
  if (!(event.target as HTMLDetailsElement).open) {
    preview.value='';
    return;
  }
  if (!busy.value && !files.value.length) void refresh();
}
async function refresh(){
  const current=url.value;
  try {
    const res=await fetch(current,{cache:'no-store'});
    if (!res.ok) throw Error();
    const names=await res.json();
    if(current===url.value) {
      if (!names.includes(preview.value)) preview.value='';
      files.value=names;
      selected.value=[];
      note.value=names.length?'':'尚无素材';
    }
  } catch { note.value='无法读取当前生产目录'; }
}
async function join(){
  const names=selected.value.slice();
  const scene=props.scene;
  preview.value='';
  busy.value=true; note.value='正在拼接，请保持页面可见…';
  try {
    let path:string;
    if(names[0].endsWith('.mp4')) {
      if(!supportsMp4()) throw Error('当前浏览器无法编码 MP4');
      path=await joinVideos(props.scene,names);
    } else {
      const res=await fetch(url.value+'/join',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(names)});
      if(!res.ok) throw Error('请检查 GIF 尺寸是否一致，合计不超过 3600 帧');
      path=(await res.json()).path;
    }
    if (props.scene===scene) {await refresh(); note.value='已保存 '+path;}
  } catch(e) {note.value=String(e);}
  finally {busy.value=false;}
}
</script>
<template>
  <details @toggle="toggle">
    <summary>素材历史与拼接</summary>
    <small>最近 100 项。按勾选顺序拼接 2～4 段同格式素材，GIF 尺寸须一致。MP4 实时转录，原片保留。</small>
    <div class="clips">
      <div v-for="name in files" :key="name" :class="{chosen:selected.includes(name)}">
        <input type="checkbox" v-model="selected" :value="name" :aria-label="'选择 '+name"
          :disabled="busy || name.endsWith('.png') || (!selected.includes(name) && (selected.length>=4 || (selected.length>0 && selected[0].slice(-4)!==name.slice(-4))))"/>
        <button type="button" @click="preview=name">{{ selected.includes(name)?selected.indexOf(name)+1+'. ':'' }}{{name}}</button>
      </div>
    </div>
    <template v-if="preview">
      <video v-if="preview.endsWith('.mp4')" :src="url+'/'+preview" controls muted />
      <img v-else :src="url+'/'+preview" alt="素材预览" />
      <a :href="url+'/'+preview" :download="preview" target="_blank" rel="noopener">打开原文件</a>
    </template>
    <button type="button" :disabled="busy" @click="refresh">刷新</button>
    <button type="button" :disabled="busy||selected.length<2" @click="join">{{busy?'拼接中…':'拼接选中片段（'+selected.length+'/4）'}}</button>
    <div role="status" aria-live="polite">{{note}}</div>
  </details>
</template>
<style scoped>
details { grid-column:1/-1; min-width:0; overflow-wrap:anywhere; }
summary { cursor:pointer; line-height:22px; }
button {
  background:var(--tb-bg); color:inherit; border:1px solid var(--tb-border);
  border-radius:6px; padding:5px 8px; font:inherit; margin-right:5px; cursor:pointer;
}
button:disabled { opacity:.5; cursor:not-allowed; }
button:hover:not(:disabled) { background:var(--tb-hover); }
.clips { max-height:180px; overflow:auto; margin:8px 0; overscroll-behavior:contain; }
.clips>div { display:flex; gap:3px; align-items:center; padding:2px; border-radius:6px; }
.chosen { background:var(--tb-active-bg); color:var(--tb-primary); }
.clips input { accent-color:var(--tb-primary); }
.clips button { text-align:left; flex:1; min-width:0; border:none; background:transparent; overflow-wrap:anywhere; }
video,img { display:block; max-width:100%; max-height:210px; margin:6px auto; }
small,[role=status] { display:block; font-size:11px; line-height:1.55; color:var(--tb-muted); margin-top:5px; }
a { display:block; color:var(--tb-primary); margin:6px 0; }
</style>
