<script setup lang="ts">
import { computed, ref, watch } from 'vue';
import type { DefectReport } from '../lib/diffLocate';

const props = defineProps<{ report:DefectReport; mask:string }>();
const legend:Record<string, [string,string]> = {
  blur:['模糊','#fa554e'], noise:['噪声','#489dff'], artifact:['伪影','#ff933d'],
  offset:['DN 偏移','#cc91fc'], shift:['配准待核','#ffe779'], enhanced:['增强','#52cbb2'],
  mixed:['混合','#ee8db6'], review:['待核','#999999'],
};
const reasons:Record<string,string> = {
  blur:'多尺度结构受损且纹理衰减，允许进入面积筛选', noise:'高频残差偏强，排除局部 SR',
  artifact:'疑似周期干扰、条带或光晕，建议专项复核', offset:'辐射差异，建议核对 DN',
  enhanced:'细节增强，排除局部 SR', shift:'疑似错位，请先核对配准',
  mixed:'纹理损失伴高频异常，需人工复核', invalid:'有效样本不足',
  noPeers:'邻近同类参考不足', inconclusive:'指标未形成一致结论',
};
const mode = ref('classes');
const hidden = ref<string[]>([]);
const selected = ref<DefectReport['cells'][number]>();
const map = ref('');
const src = computed(() => mode.value === 'classes' ? map.value : mode.value === 'raw' ? props.report.rawMask : props.mask);
watch(() => props.report, () => { selected.value = undefined; hidden.value = []; });
watch([() => props.report, hidden], ([report], _, cleanup) => {
  map.value = '';
  const image = new Image();
  cleanup(() => { image.onload = null; });
  image.onload = () => {
    const canvas = document.createElement('canvas');
    canvas.width = image.width;
    canvas.height = image.height;
    const ctx = canvas.getContext('2d')!;
    ctx.drawImage(image,0,0);
    const pixels = ctx.getImageData(0,0,image.width,image.height);
    const colors = report.classes.map(k => hidden.value.includes(k) ? 0 : parseInt(legend[k][1].slice(1),16));
    for (let i=0; i<pixels.data.length; i+=4) {
      const rgb = colors[pixels.data[i]-1] ?? 0;
      pixels.data[i] = rgb >> 16;
      pixels.data[i+1] = (rgb >> 8) & 255;
      pixels.data[i+2] = rgb & 255;
    }
    ctx.putImageData(pixels,0,0);
    map.value = canvas.toDataURL();
  };
  image.src = report.classMap;
}, {immediate:true, deep:true});
function inspect(e:MouseEvent) {
  const img = e.currentTarget as HTMLImageElement;
  const size = props.report.cellSize;
  const x = Math.floor(e.offsetX * img.naturalWidth / img.width / size)*size;
  const y = Math.floor(e.offsetY * img.naturalHeight / img.height / size)*size;
  selected.value = props.report.cells.find(cell => cell.x===x && cell.y===y);
}
</script>

<template>
  <details>
    <summary>候选 {{ report.rawPixels }} → 掩码 {{ report.acceptedPixels }} 网格像素</summary>
    <select v-model="mode" aria-label="筛选对照">
      <option value="classes">分类图（点击查分）</option>
      <option value="raw">原始 SSIM</option>
      <option value="mask">筛选后掩码</option>
    </select>
    <img v-if="src" :src="src" alt="筛选对照图" @click="inspect" />
    <div>分类格数 · 勾选隐藏（仅显示）</div>
    <label v-for="(count,k) in report.counts" :key="k" :style="{color:legend[k][1]}">
      <input v-model="hidden" type="checkbox" :value="k" />{{ legend[k][0] }} {{ count }}
    </label>
    <p v-if="selected">{{ legend[selected.kind][0] }} · 有效 {{ selected.valid }} px
      <template v-if="selected.confidence != null"> · 结构 {{ selected.structure }} · 模糊 {{ selected.blur }} · 噪声 {{ selected.noise }} · 伪影 {{ selected.artifact }} · 偏移 {{ selected.offset }} · 置信 {{ selected.confidence }}（规则分） · 边宽比 {{ selected.widthRatio?.toFixed(2) ?? '证据不足' }}</template>
      <template v-if="selected.nativeRatio != null"> · 原生梯度比 {{ selected.nativeRatio.toFixed(2) }}（{{ selected.referencePatches }} 个参考块）</template>
      <br />{{ reasons[selected.reason] }}
    </p>
    <p v-if="report.truncated">仅前 {{ report.cells.length }} 格提供明细。</p>
  </details>
</template>

<style scoped>
details { font-size:12px; line-height:1.7; }
img { display:block; width:100%; cursor:crosshair; image-rendering:pixelated; }
label { display:inline-flex; gap:4px; margin-right:8px; }
</style>
