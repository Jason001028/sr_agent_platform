<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue';
import { points, type LiveScore } from '../lib/liveScore';
const props = defineProps<{ score?: LiveScore; pending: boolean; located: boolean; smooth?: boolean; unavailable?: string }>();
const expanded = defineModel<boolean>('expanded', { required: true });
defineEmits<{ locate: []; smooth: [] }>();
const current = computed(() => props.pending || props.unavailable ? undefined : props.score);
const weakest = computed(() => current.value?.items.filter(i => i.after).sort((a, b) => a.after!.score - b.after!.score)[0]);
const tips = ['检查整体亮度', '检查接缝与过冲', '检查局部反差', '检查波纹和轮廓', '检查细线和锐化', '检查颗粒与平滑程度'];
const feedback = computed(() => {
  const s = current.value;
  if (!s) return props.unavailable || (props.pending ? '正在复算最终候选' : '暂未计算');
  const item = weakest.value;
  if (s.warnings.length) return '待复核 · ' + [s.reason, s.risk?.text, ...s.warnings.slice(s.risk ? 1 : 0)].filter(Boolean).join(' · ');
  if (s.reason) return '参考不足 · ' + s.reason;
  if (!item?.after) return '';
  if (item.after.error <= item.tau) return '亮度偏差 ' + s.items[0].after!.error.toFixed(1) + ' DN · 边界偏差 ' + s.items[1].after!.error.toFixed(1) + ' DN';
  return '当前短板 · ' + item.name + '，请' + tips[s.items.indexOf(item)];
});
function hint(i: LiveScore['items'][number]) {
  return (i.before && i.after ? '偏差 ' + i.before.error.toFixed(2) + ' → ' + i.after.error.toFixed(2) + ' ' + i.unit : i.reason)
    + ' · 对照 ' + i.n + ' 段 · 虚拟参考 ' + i.samples + ' 段 · 容差 ' + i.tau.toFixed(2) + ' ' + i.unit;
}
const visible = ref<number>();
let frame = 0;
watch(() => current.value?.after, v => {
  cancelAnimationFrame(frame);
  if (v == null) { if (!props.pending) visible.value = undefined; return; }
  const from = visible.value;
  if (from === undefined || from === v || window.matchMedia?.('(prefers-reduced-motion: reduce)').matches) {
    visible.value = v; return;
  }
  const start = performance.now();
  const tick = (now: number) => {
    const f = Math.min(1, (now - start) / 170);
    visible.value = Math.round(from + (v - from) * (1 - (1 - f) ** 3));
    if (f < 1) frame = requestAnimationFrame(tick);
  };
  frame = requestAnimationFrame(tick);
}, { immediate: true });
onBeforeUnmount(() => cancelAnimationFrame(frame));
</script>

<template>
  <section class="live-score" aria-label="局部一致性评分" :aria-busy="pending">
    <div class="score-top">
      <div class="number">{{current?.after!=null?visible:'—'}} <small>/ 100</small></div>
      <div class="headline">
        <strong title="试验评分 · 仅比较同源 PAN 局部统计，现场阈值待校准，不能替代人工复核">局部一致性评分</strong>
        <template v-if="current?.before!=null && current.after!=null">
          <span v-if="current.partial">部分评分 · {{current.sides.join('')}} · 有效权重 {{current.support}}%</span>
          <span>修复前 {{current.before}} 分</span>
          <b :class="{loss:visible!=null&&visible<current.before}">{{points(current.before,visible??current.after)}}</b>
        </template>
        <span v-else>{{pending?'更新中':current?'参考不足':'—'}}</span>
        <div v-if="current?.after!=null" class="track main"><i :style="{width:visible+'%'}"/><em :style="{left:current.before+'%'}"/></div>
      </div>
      <button class="toggle" :aria-expanded="expanded" @click="expanded=!expanded">{{expanded?'收起明细 ︿':'评分明细 ﹀'}}</button>
    </div>
    <div class="message" :class="{loss:current?.warnings.length}">
      <span>{{feedback}}</span>
      <button v-if="current?.risk" class="locate" :title="current.risk.location" @click="$emit('locate')">{{located?'取消定位':'定位'}}</button>
      <button v-if="smooth && current?.risk" class="locate" @click="$emit('smooth')">平滑修复</button>
    </div>
    <div v-if="expanded" class="score-details">
      <div v-for="i in score?.items" :key="i.name" class="item" :title="current?hint(i):''">
        <div>{{i.name}}<span class="track"><i v-if="current&&i.after" :style="{width:i.after.score+'%'}"/></span><strong>{{current&&i.after?Math.round(i.after.score):'—'}}</strong></div>
        <div><span>权重 {{+i.weight.toFixed(1)}}%</span>
          <span v-if="current&&i.before&&i.after" :class="{loss:Math.round(i.after.score)<Math.round(i.before.score)}">
            {{Math.round(i.after.score)<Math.round(i.before.score)?'变差 ':''}}{{points(i.before.score,i.after.score)}}
          </span>
          <span v-else>{{current?i.reason:'—'}}</span>
        </div>
      </div>
    </div>
  </section>
</template>

<style scoped>
.live-score{color:#18332e;background:linear-gradient(110deg,#eff9f4,#f9fcfa);border:1px solid #cde7db;border-radius:12px;padding:8px 16px;margin:5px 0 7px;font-size:13px;font-variant-numeric:tabular-nums}
.score-top,.headline,.item>div,.message{display:flex;align-items:center;gap:12px}
.number{font-size:40px;font-weight:750;letter-spacing:-1.6px;color:#09644f;line-height:44px;min-width:125px;display:flex;gap:8px;align-items:baseline}
.number small{font-size:14px;line-height:1;color:#61756f;font-weight:500;letter-spacing:0}
.headline{flex:1;flex-wrap:wrap;gap:7px 14px;color:#526c63}
.headline strong{color:#18332e;font-size:16px;cursor:help}
.headline b{background:#dbf2e7;padding:2px 8px;border-radius:6px;color:#09644f}
.track{flex:1;display:block;border-radius:8px;background:#dce9e2;height:6px;position:relative}
.main{flex-basis:100%;height:8px}
.track i{display:block;border-radius:inherit;background:#399a80;height:100%;transition:width 170ms ease-out}
.main i{background:#107e64;transition:none}
.main em{position:absolute;width:3px;height:14px;top:-3px;background:#788a84;box-shadow:0 0 0 1px white;border-radius:4px;transform:translateX(-50%)}
.live-score button{padding:2px 4px;color:#09644f;border:0;background:none;cursor:pointer;font:inherit;font-weight:650}
.live-score .locate{text-decoration:underline;text-underline-offset:3px}
.message{margin-top:3px;min-height:21px;color:#315c50}
.live-score .loss{color:#a84612}
.score-details{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:10px 30px;border-top:1px solid #d6e8df;margin-top:8px;padding-top:10px;min-height:88px}
.item>div{justify-content:space-between;gap:8px;line-height:19px;cursor:help}
.item strong{min-width:28px;text-align:right;font-size:15px}
.item>div+div{color:#526c63;font-size:12px;margin-top:1px}
.item>div+div span+span{color:#09644f}
.item>div+div span.loss{color:#a84612}
@media(max-width:850px){.score-details{grid-template-columns:repeat(2,minmax(0,1fr))}.score-top{flex-wrap:wrap}.number{min-width:100px;font-size:34px}}
@media(max-width:540px){.score-details{grid-template-columns:1fr}.headline{order:3;flex-basis:100%}.toggle{margin-left:auto}}
@media(prefers-reduced-motion:reduce){.track i{transition:none}}
</style>

