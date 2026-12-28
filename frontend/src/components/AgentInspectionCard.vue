<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue';
import { installButtonPress } from '../lib/buttonPress';
import { inspectionCoverage } from '../lib/agentActivity';

interface InspectionRow {
  item_id: string;
  name: string;
  status: string;
  candidate_count?: number;
  draw_count?: number;
  draw_truncated?: boolean;
  source_revisions?: [string, string];
  reason?: string;
  candidate_label?: string;
  region_id?: string;
  bbox?: [number, number, number, number];
  scene_url?: string;
  no_repair?: boolean;
  scene_thumbnail?: string;
  images?: Partial<Record<'pan' | 'nosr' | 'difference', string>>;
}

const props = defineProps<{ data?: Record<string, unknown>; embedded?: boolean }>();
const rows = computed(() => (props.data?.items ?? []) as InspectionRow[]);
const repair = computed(() => props.data?.kind === 'repair_quality');
const repairTotals = computed(() => props.data?.totals as {
  total: number; qualified: number; no_repair?: number; failed?: number; skipped?: number; manual: number; processing: number;
} | undefined);
const inlineRepair = computed(() => repair.value && props.embedded === true);
const multipleInlineRows = computed(() => inlineRepair.value && rows.value.length > 1);
const allNoRepair = computed(() => !!repairTotals.value?.total && repairTotals.value.no_repair === repairTotals.value.total);
const page = ref(0);
const pageSize = 5;
const pageCount = computed(() => Math.max(1, Math.ceil(rows.value.length / pageSize)));
watch(pageCount, count => { page.value = Math.min(page.value, count - 1); });
const visibleRows = computed(() => repair.value
  ? rows.value.slice(page.value * pageSize, (page.value + 1) * pageSize) : rows.value);
const failed = computed(() => rows.value.filter(row => row.status === 'failed').length);
const partial = computed(() => props.data?.partial === true);
const total = computed(() => props.data?.total ?? rows.value.length);
const coverage = computed(() => inspectionCoverage(props.data));
const examined = computed(() => rows.value.length - failed.value);
const candidates = computed(() => rows.value.filter(row => row.status === 'candidates').length);
const omissionLabels: Record<string, string> = { unresolved: '未进入检测', skipped: '按设置跳过', excluded: '已排除' };
const dialog = ref<HTMLDialogElement | null>(null);
const fullTable = ref<HTMLElement | null>(null);
const expanded = ref(false);
function openFullTable() {
  dialog.value?.showModal();
  expanded.value = true;
}

/* 行内「跳转至对应景」：按下回弹走查看器统一的那套（0.94 / 弹簧 260·12）。
   只在真浏览器里挂：jsdom 没有 matchMedia，单测不该被动画初始化拖住。 */
const cardRoot = ref<HTMLElement | null>(null);
let disposePress: (() => void) | undefined;
onMounted(() => {
  if (cardRoot.value && typeof window.matchMedia === 'function') {
    disposePress = installButtonPress(cardRoot.value, '.jump-scene, .result-table-button');
  }
});
onBeforeUnmount(() => disposePress?.());

/** 正在跳的行（同一时刻只放一个，避免两行并发去开景/跑差异）。 */
const jumping = ref<string | null>(null);
async function onJump(row: InspectionRow) {
  if (jumping.value) return;
  jumping.value = row.item_id;
  try {
    // 查看器 / 差异定位整条链只在真正点下去时载入：这张表在聊天页也会出现，
    // 只是渲染结果不该带上它。
    const { jumpToInspectionScene } = await import('../lib/inspectionJump');
    const settings = repair.value ? { repair: true, bounds: row.bbox }
      : { method: props.data?.detection_method, classifySsim: props.data?.classify_ssim, toneWeight: props.data?.tone_weight,
        revisions: row.source_revisions, drawStrategy: props.data?.mask_draw_strategy };
    await jumpToInspectionScene(row.name, row.scene_url ?? row.images?.pan ?? row.images?.nosr, settings);
  } finally {
    jumping.value = null;
  }
}
const inspectionColumns = [
  { role: 'pan', label: 'PAN' },
  { role: 'nosr', label: 'NOSR' },
  { role: 'difference', label: '差分结果' },
] as const;
const repairColumns = [{ role: 'pan', label: '修复前' }, { role: 'nosr', label: '修复后' }] as const;
const imageColumns = computed(() => repair.value ? repairColumns : inspectionColumns);
const unavailableThumbnails = ref(new Set<string>());
</script>

<template>
  <section ref="cardRoot" class="inspection-card" :class="{ 'inline-repair': inlineRepair }">
    <template v-if="repair && repairTotals">
      <p v-if="inlineRepair" class="inline-repair-summary">
        <strong v-if="allNoRepair">修复完成</strong>
        <strong v-else>通过 {{ repairTotals.qualified + (repairTotals.no_repair ?? 0) }} 景</strong>
        <span v-if="multipleInlineRows && repairTotals.no_repair">其中 {{ repairTotals.no_repair }} 景无需修复</span>
        <span v-if="repairTotals.manual" class="needs-attention">{{ repairTotals.manual }} 景需人工处理</span>
        <span v-if="repairTotals.failed">{{ repairTotals.failed }} 景未通过</span>
        <span v-if="repairTotals.skipped">{{ repairTotals.skipped }} 景已跳过</span>
        <span v-if="repairTotals.processing">{{ repairTotals.processing }} 景待审核或处理</span>
        <button v-if="rows.length" type="button" class="result-table-button" aria-haspopup="dialog"
          @click="openFullTable">查看整表</button>
      </p>
      <template v-else>
      <header><strong>{{ allNoRepair ? '修复完成' : '修复结果' }}</strong></header>
      <dl class="repair-totals">
        <div><dt>影像总数</dt><dd>{{ repairTotals.total }}</dd></div>
        <div><dt>通过</dt><dd>{{ repairTotals.qualified + (repairTotals.no_repair ?? 0) }}</dd></div>
        <div><dt>需要人工处理</dt><dd>{{ repairTotals.manual }}</dd></div>
        <div v-if="repairTotals.failed"><dt>未通过</dt><dd>{{ repairTotals.failed }}</dd></div>
        <div v-if="repairTotals.skipped"><dt>已跳过</dt><dd>{{ repairTotals.skipped }}</dd></div>
        <div><dt>仍在处理中</dt><dd>{{ repairTotals.processing }}</dd></div>
      </dl>
      </template>
    </template>
    <template v-else>
    <header><strong>质检结果 · 请求 {{ coverage.requested }} 景</strong><span>{{ partial ? `已返回 ${rows.length}/${total} 景` : '本轮结果已返回' }}</span></header>
    <p>仅质检 · {{ {absdiff:'绝对差异',ssim:'结构差异 SSIM',smart:'LTD 纹理退化'}[String(data?.detection_method) as 'absdiff'|'ssim'|'smart'] }}</p>
    <p class="inspection-coverage">
      <span>{{ examined }} 景已检测</span>
      <span v-if="candidates">{{ candidates }} 景有候选</span>
      <span v-if="failed">{{ failed }} 景检测失败</span>
      <span v-if="coverage.notInspected">{{ coverage.notInspected }} 景未检测</span>
    </p>
    <details v-if="coverage.omitted.length">
      <summary>查看未检测影像</summary>
      <ul class="inspection-omissions">
        <li v-for="(row, index) in coverage.omitted" :key="index">
          <strong>{{ row.name }}{{ row.count ? `（${row.count} 景）` : '' }}</strong>
          <span>{{ omissionLabels[row.kind] || omissionLabels.unresolved }} · {{ row.reason }}</span>
        </li>
      </ul>
    </details>
    </template>
    <div>
    <button v-if="rows.length && !inlineRepair" class="expand-table" type="button"
      @click="openFullTable">{{ (repair ? '展开修复记录' : '展开检测记录') + ' · ' + rows.length + ' 景' }}</button>
    <dialog v-if="rows.length" ref="dialog" :aria-label="repair ? '完整修复表格' : '完整质检表格'" @close="expanded = false">
      <header><strong>{{ repair ? '修复结果' : '质检结果' }} · {{ rows.length }} 景</strong><button class="dialog-close" type="button" autofocus @click="dialog?.close()">关闭</button></header>
      <div ref="fullTable"></div>
    </dialog>
    <Teleport :to="fullTable ?? 'body'" :disabled="!expanded">
    <div v-if="rows.length" class="table-scroll" :class="{ 'repair-table': repair }" tabindex="0" role="region" :aria-label="repair ? '修复结果表格' : '质检结果表格'">
    <table>
      <thead><tr>
        <th v-if="!repair" scope="col">景名 / 结果</th>
        <th v-for="column in imageColumns" :key="column.role" scope="col">{{ column.label }}</th>
        <th v-if="repair" class="centered-heading" scope="col">修复状态</th>
      </tr></thead>
      <tbody>
        <tr v-for="row in visibleRows" :key="row.item_id">
          <td v-if="!repair">
            <span class="scene-name" :title="row.name">{{ row.name }}</span>
            <span>{{ row.status === 'failed' ? (row.reason || '检测失败') : row.candidate_count ? row.candidate_count + ' 处候选' : '未检出候选' }}<template v-if="row.draw_count != null && row.status !== 'failed'"> · {{ row.draw_count }} 处入选绘制<template v-if="row.draw_truncated">（达到候选处理预算）</template></template></span>
            <small v-if="row.status !== 'failed' && row.reason">{{ row.reason }}</small>
            <button
              type="button"
              class="jump-scene"
              data-e2e="inspection-jump-scene"
              :disabled="!!jumping"
              :title="jumping === row.item_id
                ? '正在打开这一景并加载原图/NOSR 差异定位…'
                : '按本次质检设置加载原图与 NOSR 的差异定位，并打开点选对比'"
              @click="onJump(row)"
            >{{ jumping === row.item_id ? '跳转中…' : '跳转至对应景' }}</button>
          </td>
          <td v-for="column in imageColumns" :key="column.role">
            <template v-if="repair && row.no_repair">
              <img v-if="row.scene_thumbnail && !unavailableThumbnails.has(row.scene_thumbnail)"
                :src="row.scene_thumbnail" :alt="`${row.name} · ${column.label}`" loading="lazy"
                @error="unavailableThumbnails.add(row.scene_thumbnail)" />
              <span v-else>整景预览暂不可用</span>
            </template>
            <template v-else>
              <img v-if="row.images?.[column.role]" :src="row.images[column.role]" :alt="column.label" loading="lazy" />
              <span v-else>{{ repair ? '局部预览暂不可用' : '—' }}</span>
              <small v-if="repair && column.role === 'nosr' && row.candidate_label && row.candidate_label !== '未采用的微调候选'">
                {{ row.candidate_label }}
              </small>
            </template>
          </td>
          <td v-if="repair">
            <strong class="repair-state" :aria-label="`${row.name} · ${row.no_repair ? '无需修复' : row.status}`">{{ row.no_repair ? '无需修复' : row.status }}</strong>
            <span v-if="expanded || inlineRepair" class="scene-name" :title="row.name">{{ row.name }}</span>
            <p v-if="row.reason">{{ row.reason }}</p>
            <template v-if="expanded">
              <small v-if="row.region_id">区域 {{ row.region_id }}</small>
              <button v-if="row.scene_url" type="button" class="jump-scene" :disabled="!!jumping" @click="onJump(row)">{{ jumping === row.item_id ? '跳转中…' : '跳转至对应景' }}</button>
            </template>
          </td>
        </tr>
      </tbody>
    </table>
    </div>
    <nav v-if="repair && pageCount > 1" class="repair-pages" aria-label="修复记录分页">
      <button type="button" class="dialog-close" :disabled="page === 0" @click="page--">上一页</button>
      <span aria-live="polite">{{ page + 1 }} / {{ pageCount }}</span>
      <button type="button" class="dialog-close" :disabled="page + 1 === pageCount" @click="page++">下一页</button>
    </nav>
    </Teleport>
    </div>
    <small v-if="!repair">候选需人工判断，仅检测，不提交修复。</small>
  </section>
</template>

<style scoped>
.inspection-coverage { display:flex; flex-wrap:wrap; gap:4px 12px; }
.repair-totals{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:8px 12px;margin:8px 0}
.repair-totals div{display:flex;align-items:baseline;justify-content:space-between;gap:6px;border-bottom:1px solid var(--tb-border);padding:4px 0}
.repair-totals dt{color:var(--tb-muted)}
.repair-totals dd{margin:0;font-weight:700;font-variant-numeric:tabular-nums}
.repair-table th:first-child{width:auto}
.repair-state{display:block;margin-bottom:4px}
.repair-pages{display:flex;align-items:center;justify-content:space-between;gap:8px;margin-top:8px;font-variant-numeric:tabular-nums}
.repair-pages button:disabled{opacity:.45;cursor:default}
.inspection-omissions { max-height:200px; overflow:auto; margin:6px 0; padding-inline-start:20px; overflow-wrap:anywhere; }
.inspection-omissions span { display:block; }
.inspection-card{min-width:0;padding:12px;border:1px solid var(--tb-border);border-radius:12px;background:var(--tb-bg);color:var(--tb-fg);font-size:12px}
.inline-repair{padding:0;border:0;border-radius:0;background:transparent}
.inline-repair-summary{display:flex;flex-wrap:wrap;align-items:center;gap:4px 10px;margin:0;color:var(--tb-muted)}
.inline-repair-summary strong{color:var(--tb-fg);font-size:12px}
.inline-repair-summary .needs-attention{color:var(--err)}
header{display:flex;justify-content:space-between;gap:8px}
header span,p,small{color:var(--tb-muted);font-size:11px}
small{display:block;margin-top:8px}
button{font:inherit;cursor:pointer}
.expand-table{margin-top:10px;padding:7px 14px;border:1px solid transparent;border-radius:8px;background:var(--tb-primary);color:var(--tb-primary-fg);font-size:12px;font-weight:600;transition:background var(--motion-hover) var(--ease-standard)}
.expand-table:hover{background:var(--tb-primary-hover)}
.expand-table:focus-visible{outline:2px solid var(--tb-focus);outline-offset:2px}
.result-table-button{min-height:28px;padding:4px 10px;border:1px solid var(--tb-border);border-radius:8px;background:var(--tb-bg);color:#111;white-space:nowrap;font-size:12px;font-weight:600}
.result-table-button:hover{background:var(--tb-hover)}
.result-table-button:active{filter:brightness(.9)}
.result-table-button:focus-visible{outline:2px solid var(--tb-focus);outline-offset:2px}
/* 与工具栏「绘制掩码」同款（.outbtn 默认态）：白底、1px 描边、8px 圆角。 */
.dialog-close{display:inline-flex;align-items:center;justify-content:center;flex:none;height:32px;padding:0 10px;border:1px solid var(--tb-border);border-radius:8px;background:var(--tb-surface);color:var(--tb-fg);font-family:inherit;font-size:13px;font-weight:500;line-height:1;white-space:nowrap;cursor:pointer;transition:background var(--motion-hover) var(--ease-standard),border-color var(--motion-hover) var(--ease-standard)}
.dialog-close:hover{background:var(--tb-hover)}
.dialog-close:focus-visible{outline:2px solid var(--tb-focus);outline-offset:1px}
.table-scroll{max-height:min(360px,45vh);overflow:auto;overscroll-behavior:contain;margin-top:8px}
table{width:100%;min-width:260px;table-layout:fixed;border-collapse:separate;border-spacing:0;font-size:10px}
thead th{position:sticky;top:0;background:var(--tb-bg,white)}
dialog{box-sizing:border-box;width:min(960px,calc(100vw - 24px));max-height:90vh;padding:16px;border:1px solid var(--tb-border,#ddd);border-radius:12px;background:var(--tb-bg,white);color:var(--tb-fg,#222)}
dialog::backdrop{background:rgb(0 0 0 / 30%)}
dialog .table-scroll{max-height:75vh}
dialog .repair-table{max-height:calc(90vh - 130px)}
dialog table{font-size:13px}
dialog td img{height:140px}
th,td{padding:5px 3px;text-align:left;vertical-align:top;border-bottom:1px solid var(--tb-border);overflow-wrap:anywhere}
th:first-child{width:31%}
.centered-heading{text-align:center}
.scene-name{display:block;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font-weight:500}
/* 行内入口：白底描边，按压回弹由 lib/buttonPress 统一驱动（这里只给常态阴影，
   按下时动画自己把阴影收到 none，松手用同一条弹簧弹回）。 */
.jump-scene{display:flex;width:max-content;align-items:center;justify-content:center;height:23px;margin-top:5px;padding:0 9px;border:1px solid var(--tb-border);border-radius:7px;background:var(--tb-surface);color:var(--tb-fg);font:inherit;font-size:10.5px;font-weight:500;line-height:1;white-space:nowrap;cursor:pointer;box-shadow:0 1px 2px rgb(23 62 49 / 14%),0 2px 5px rgb(23 62 49 / 8%);transition:background var(--motion-hover) var(--ease-standard),border-color var(--motion-hover) var(--ease-standard)}
.jump-scene:hover:not(:disabled){background:var(--tb-hover);border-color:var(--tb-focus)}
.jump-scene:focus-visible{outline:2px solid var(--tb-focus);outline-offset:1px}
.jump-scene:disabled{opacity:.55;cursor:default}
td img{display:block;width:100%;height:72px;object-fit:contain;background:#eef2ef;border-radius:4px}
@media(max-width:480px){.repair-pages button{min-height:44px}}
</style>
