<script setup lang="ts">
import { ref, watch, onMounted } from 'vue';
import { fmt, unit, type Quality } from '../lib/blockQuality';
import { chart } from '../lib/qualityChart';
const props = defineProps<{ q: Quality }>();
const point = defineModel<{ x: number; y: number }>('point');
const plots = ref<HTMLCanvasElement[]>([]);
const queries: ReturnType<typeof chart>[] = [];
const tip = ref(''),
  active = ref(-1),
  cursor = ref(0);
function draw() {
  plots.value.forEach((canvas, k) => (queries[k] = chart(canvas, props.q, k)));
}
onMounted(draw);
watch(() => props.q.dn, draw, { flush: 'post' });
watch(
  () => props.q.line,
  () => (queries[0] = chart(plots.value[0], props.q, 0)),
);
function hover(e: MouseEvent, k: number) {
  const r = plots.value[k].getBoundingClientRect();
  cursor.value = (e.clientX - r.left) / r.width;
  const result = queries[k](cursor.value, (e.clientY - r.top) / r.height);
  active.value = k;
  tip.value = result.tip;
  point.value = 'point' in result ? (result.point as { x: number; y: number }) : undefined;
}
</script>
<template>
  <div class="metrics">
    <div v-for="(m, k) in q.metrics" :key="m.label" :title="'可靠段 ' + m.n + '/' + q.total">
      {{ m.label }}
      <div>
        <strong>{{ fmt(m.after) }}</strong> {{ unit(k) }}
      </div>
      原始 {{ fmt(m.before) }}
      <span :class="{ bad: m.after > m.before }">{{
        !m.n
          ? '不可评价'
          : m.after > m.before
            ? '恶化 +' + fmt(m.after - m.before) + (k < 2 ? ' DN' : ' 个百分点')
            : Number.isFinite(m.rate)
              ? '↓ ' + fmt(m.rate) + '%'
              : '接近起伏'
      }}</span>
    </div>
  </div>
  <div class="plots">
    <section v-for="(title, k) in ['DN 灰度剖面', '灰度分布', 'DN 差值热力图']" :key="title">
      <b>{{ title }}</b>
      <small v-if="!k && q.line[0] === q.line[2] && q.line[1] === q.line[3]">剖面不可用，请拉开端点</small>
      <small v-else-if="!k"
        >{{
          q.line[0] === q.line[2]
            ? '纵向 · X = ' + (q.meta.box[0] + q.line[0])
            : q.line[1] === q.line[3]
              ? '横向 · Y = ' + (q.meta.box[1] + q.line[1])
              : '自由剖面'
        }}
        px</small
      >
      <small v-if="k === 2">预览 − 原图</small>
      <canvas
        ref="plots"
        @mousemove="hover($event, k)"
        @mouseleave="
          active = -1;
          point = undefined;
        "
      />
      <template v-if="active === k"
        ><output>{{ tip }}</output
        ><i v-if="!k" :style="{ left: `calc(${cursor * 100}% + ${13 - 26 * cursor}px)` }"
      /></template>
    </section>
  </div>
  <details>
    <summary>
      修改 {{ q.changed }} 像元　选区外 {{ q.outside }}　参考覆盖 {{ fmt(q.coverage) }}% · 同源局部参考　补偿
      {{ q.edge }} · 保护 {{ q.protected }}　<span class="bad">{{ q.warnings.join(' · ') }}</span>
    </summary>
    新增截断 {{ q.clipped }} · 无效变化 {{ q.invalid }} · 参考 {{ q.reference }} px · 计算 {{ fmt(q.ms) }} ms
    <p v-if="q.peak">最强残余 {{ q.peak.location }}　{{ fmt(q.peak.after.jump) }} DN</p>
    <div v-for="m in q.metrics" :key="m.label">
      {{ m.label }} · 可靠 {{ m.n }} / {{ q.total }} 段 · 最大增量 {{ fmt(m.loss) }} {{ m.location }}
    </div>
    <div v-for="d in q.details" :key="d.location">
      {{ d.location }}　亮度 {{ fmt(d.before.bias) }} → {{ fmt(d.after.bias) }}　台阶 {{ fmt(d.before.jump) }} →
      {{ fmt(d.after.jump) }} DN {{ d.overshoot ? '反向过冲' : '' }}
    </div>
  </details>
</template>
<style scoped>
.metrics,
.plots {
  display: grid;
  gap: 12px;
  margin: 11px 0;
  grid-template-columns: repeat(2, minmax(0, 1fr));
}
.metrics,
section {
  border: 1px solid #dce8e3;
  padding: 12px;
  border-radius: 14px;
}
.metrics {
  grid-template-columns: repeat(4, 1fr);
  font-size: 13px;
  color: #526d68;
}
.metrics > div + div {
  border-left: 1px solid #dce8e3;
  padding-left: 14px;
}
strong {
  font-size: 26px;
  font-weight: 550;
  color: #18332e;
}
span,
output {
  background: #e6f6ef;
  color: #07654e;
  padding: 3px 6px;
  border-radius: 6px;
}
.bad {
  color: #bb481c;
  background: #fff3e9;
}
section {
  position: relative;
}
section:first-child {
  grid-column: 1/-1;
}
small {
  color: #557679;
  margin-left: 10px;
}
canvas {
  width: 100%;
  display: block;
  cursor: crosshair;
}
output {
  position: absolute;
  top: 32px;
  left: 12%;
  font-size: 13px;
  pointer-events: none;
  z-index: 1;
}
i {
  position: absolute;
  top: 22%;
  bottom: 16%;
  border-left: 1px dashed #07876a;
  pointer-events: none;
}
summary {
  cursor: pointer;
}
details {
  font-size: 13px;
  line-height: 2;
}
@media (max-width: 720px) {
  .metrics {
    grid-template-columns: 1fr 1fr;
  }
  .plots {
    display: block;
  }
}
</style>
