<script setup lang="ts">
import { ref } from 'vue';
import { tileSettings, type TileSettings } from '../lib/imageOpen';
import { tileDecodeLimit, setTileDecodeLimit } from '../lib/tileSource';

const draft = ref<TileSettings>();
const busy = ref(false);
const status = ref('');
const decode = ref(tileDecodeLimit());
const fields = [
  ['workers', '瓦片工作线程', [2, 4, 6, 8]],
  ['pending', '待处理任务上限', [16, 32, 48]],
  ['cache', '瓦片缓存', [32, 128, 256, 512]],
  ['gdal', 'GDAL 块缓存', [0, 256, 1024, 2048]],
] as const;

async function sync(save = false) {
  if (busy.value) return;
  busy.value = true;
  status.value = save ? '正在应用…' : '正在读取…';
  try {
    draft.value = await tileSettings(save ? draft.value : undefined);
    if (save) setTileDecodeLimit(decode.value);
    status.value = save ? '已应用' : '';
  } catch (error) {
    status.value = error instanceof Error ? error.message : '瓦片设置不可用';
  } finally {
    busy.value = false;
  }
}
function reset() {
  const workers = draft.value!.defaultWorkers;
  draft.value = { workers, defaultWorkers: workers, pending: 32, cache: 32, gdal: 0 };
  decode.value = 4;
  status.value = '点击应用以恢复默认值';
}
</script>

<template>
  <details @toggle="($event.target as HTMLDetailsElement).open && !draft && sync()">
    <summary>瓦片性能</summary>
    <p>前四项由同一服务进程的用户共享，重启后恢复默认。并行解码仅当前页面有效。</p>
    <fieldset v-if="draft" :disabled="busy" @change="status = ''">
      <label v-for="[key, title, choices] in fields" :key="key">
        {{ title }}
        <select v-model.number="draft[key]">
          <option v-for="n in key === 'workers' && draft.defaultWorkers === 3 ? [2,3,4,6,8] : choices" :key="n" :value="n">
            {{ !n ? '默认 ≤128 MiB' : key === 'cache' || key === 'gdal' ? n + ' MiB' : n }}
          </option>
        </select>
      </label>
      <label>前端并行解码
        <select v-model.number="decode"><option v-for="n in [4,6,8]" :key="n" :value="n">{{ n }}</option></select>
      </label>
      <footer>
        <button type="button" @click="reset">恢复默认</button>
        <button type="button" @click="sync(true)">应用</button>
      </footer>
    </fieldset>
    <button v-else-if="!busy" type="button" @click="sync()">重新读取</button>
    <p v-if="status" role="status">{{ status }}</p>
  </details>
</template>

<style scoped>
details { border: 1px solid var(--tb-divider); border-radius: 8px; padding: 9px 10px; color: var(--tb-fg); }
summary { cursor: pointer; font-weight: 600; }
p { font-size: 12px; line-height: 1.5; opacity: .8; margin: 7px 0; overflow-wrap: anywhere; }
fieldset { border: 0; margin: 0; padding: 0; min-width: 0; display: grid; gap: 6px; }
label, footer { display: flex; align-items: center; justify-content: space-between; gap: 6px; }
select, button { font: inherit; color: inherit; background: transparent; border: 1px solid var(--tb-divider); border-radius: 5px; padding: 4px 7px; cursor: pointer; }
select { width: 130px; }
option { color: CanvasText; background: Canvas; }
footer { justify-content: flex-end; margin-top: 4px; }
footer button:last-child { background: var(--tb-primary); color: var(--tb-bg, white); }
</style>
