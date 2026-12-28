<script setup lang="ts">
import {computed,watch} from 'vue';
import {useChatStore} from '../stores/chat';
import {cameras, ratios, turns, projectShots, dwell, type AgentConfig} from '../lib/agentDemoTimeline';
const cfg=defineModel<AgentConfig>({required:true});
const chat=useChatStore();
watch(()=>chat.sessionId,()=>{cfg.value.turn=-1;cfg.value.timings={};});
const indices=computed(()=>turns(chat.messages));
const shots=computed(()=>projectShots(chat.messages,chat.sending,cfg.value));
</script>
<template>
  <div class="agent-options">
    <label>Agent 运镜
      <select v-model="cfg.camera">
        <option v-for="(title,key) in cameras" :key="key" :value="key">{{title}}</option>
      </select>
    </label>
    <small v-if="cfg.camera==='fixed'">原比例录制当前可见对话区，不含输入框。</small>
    <template v-else>
      <label>素材来源
        <select v-model="cfg.replay" @change="cfg.turn=-1;cfg.timings={}">
          <option :value="false">实时会话</option><option :value="true">当前会话回放</option>
        </select>
      </label>
      <label v-if="cfg.replay">回放轮次
        <select v-model.number="cfg.turn" @change="cfg.timings={}">
          <option :value="-1">最近一轮</option>
          <option v-for="(i,n) in indices" :key="i" :value="i">第 {{n+1}} 轮</option>
        </select>
      </label>
      <label v-else>画面布局
        <select v-model="cfg.layout">
          <option value="solo">仅轨迹</option><option value="split">画布与轨迹 · 65/35</option>
          <option value="cut">自动切换画布</option>
        </select>
      </label>
      <label v-if="cfg.replay||cfg.layout==='solo'">输出比例
        <select v-model="cfg.ratio"><option v-for="(size,key) in ratios" :key="key" :value="key">{{key}} · {{size.join(' × ')}}</option></select>
      </label>
      <small v-else>16:9 · 1280 × 720，轨迹更新或可见画布重绘时恢复录制。</small>
      <small v-if="cfg.replay">按已保存的消息和工具回执重排时长，不重新执行任务。打开其他历史会话可切换来源。</small>
      <small v-else>跟随当前轮次的新事件。录制时长按成片计算，压缩等待时单次最多连续等待 5 分钟。</small>
      <label v-if="cfg.replay"><input type="checkbox" v-model="cfg.autoDuration"/>自动分配总时长</label>
      <label v-if="!cfg.replay"><input type="checkbox" v-model="cfg.compress"/>压缩无变化的等待</label>
      <label v-if="!cfg.replay"><input type="checkbox" v-model="cfg.autoStop"/>本轮完成后停止</label>
      <label><input type="checkbox" v-model="cfg.highlight"/>高亮当前节点</label>
      <label><input type="checkbox" v-model="cfg.extend"/>关键结果延长停留</label>
      <details>
        <summary>镜头与时间线</summary>
        <label>镜头速度<select v-model.number="cfg.speed"><option :value="850">舒缓</option><option :value="600">标准</option><option :value="360">快速</option></select></label>
        <label v-if="cfg.camera!=='follow'">聚焦倍率 {{cfg.zoom}}× <input type="range" min="1" max="1.5" step=".05" v-model.number="cfg.zoom"/></label>
        <label>聚焦位置 {{cfg.position}}% <input type="range" min="30" max="65" v-model.number="cfg.position"/></label>
        <label>节点停留 {{cfg.dwell}} 秒<input type="range" min=".8" max="3" step=".1" v-model.number="cfg.dwell"/></label>
        <label v-if="!cfg.replay && cfg.compress">静止阈值 {{cfg.wait}} 秒<input type="range" min="1" max="5" v-model.number="cfg.wait"/></label>
        <label><input type="checkbox" v-model="cfg.user"/>显示用户指令</label>
        <label><input type="checkbox" v-model="cfg.tools"/>显示工具与回执</label>
        <label v-if="!cfg.replay"><input type="checkbox" v-model="cfg.phase"/>显示执行阶段提示</label>
        <template v-if="cfg.replay">
          <small>按以下停留时长的相对比例分配录制时间，末尾保留概览。</small>
          <label v-for="shot in shots" :key="shot.id">{{shot.title}} · {{dwell(shot,cfg)}} 秒
            <input type="range" min=".5" max="6" step=".1" :value="dwell(shot,cfg)" @input="cfg.timings[shot.id]=Number(($event.target as HTMLInputElement).value)"/>
          </label>
        </template>
      </details>
    </template>
  </div>
</template>
<style scoped>
.agent-options{grid-column:1/-1;display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:8px;padding:10px;background:var(--tb-active-bg);border-radius:8px}
label{display:flex;align-items:center;gap:5px;min-width:0}
label:has(select),small,details{grid-column:1/-1}
input{accent-color:var(--tb-primary);margin:0}
input[type=range],select{margin-left:auto;min-width:0;width:58%}
select{background:var(--tb-surface);font:inherit;color:inherit;border:1px solid var(--tb-border);border-radius:5px;padding:5px}
details label{margin-top:8px}summary{cursor:pointer;font-weight:600}
small{color:var(--tb-muted);line-height:1.6;font-size:11px;display:block}
</style>
