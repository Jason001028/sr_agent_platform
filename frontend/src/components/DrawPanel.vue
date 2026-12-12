<script setup lang="ts">
/**
 * DrawPanel.vue — 掩码绘制浮动面板（tif-viewer.html #drawPanel 直译）
 * ------------------------------------------------------------------
 * 矩形/多边形/魔棒/选择矩形块/删除 + 魔棒容差 + 合并重叠/撤销/清空/导出掩码JSON/完成 + ROI 计数。
 * 合并期间禁用按钮（merging 守卫）；面板随 drawMode 显隐。
 */
import { computed } from 'vue';
import { useViewerStore } from '../stores/viewer';
import type { OwnedPoly } from '../lib/maskHistory';

const store = useViewerStore();
const roiCount = computed(() => store.getRois().length);
const reviewCount = computed(() => store.getRois().filter(p => (p as OwnedPoly).autoDiff?.needs_review).length);

/** 这次画的掩码落在哪张图上。**只在对比模式下显示** —— 单屏模式只有一个格子，
 *  「画在哪张」没有第二种答案。分屏里却真的会看错：两张图并排，人容易以为「画在我
 *  正在看的那半」。掩码只认活动侧（与掩码/云量/统计同一条规则），所以把活动侧与
 *  文件名直接写在面板上。 */
const target = computed(() => {
  if (!store.compareOn) return '';
  const side = store.split ? (store.activeSide === 'B' ? '右' : '左') + ' · ' : '';
  return side + (store.activeRec ? store.activeRec.name : '空');
});
</script>

<template>
  <div v-if="store.drawMode" class="draw-panel">
    <span
      v-if="target"
      class="target"
      data-e2e="draw-target"
      title="掩码画在活动侧那张影像上（分屏里点哪半哪半就是活动侧）"
    >画在：{{ target }}</span>
    <button
      type="button"
      :class="{ on: store.drawTool === 'polygon' }"
      @click="store.setDrawTool('polygon')"
      title="Space + 左键 / 中键平移；滚轮缩放；Backspace 撤点；Enter / 双击 / 右键闭合；Esc 取消"
    >多边形</button>
    <button
      type="button"
      :class="{ on: store.drawTool === 'rect' }"
      @click="store.setDrawTool('rect')"
    >矩形</button>
    <button
      type="button"
      :class="{ on: store.drawTool === 'wand' }"
      @click="store.setDrawTool('wand')"
    >魔棒</button>
    <button
      type="button"
      :class="{ on: store.drawTool === 'rectBlock' }"
      title="单击矩形内部，沿水平和垂直边界选择整块区域"
      @click="store.setDrawTool('rectBlock')"
    >选择矩形块</button>
    <template v-if="store.drawTool === 'wand'">
      <span class="lbl">容差</span>
      <input v-model.number="store.wandTol" type="number" min="0" max="255" />
    </template>
    <button
      type="button"
      :class="{ on: store.drawTool === 'del' }"
      @click="store.setDrawTool('del')"
    >删除</button>

    <span class="sep"></span>

    <button
      type="button"
      :disabled="store.merging"
      @click="store.mergeRois()"
    >合并重叠</button>
    <button type="button" @click="store.undoRoi()">撤销</button>
    <button type="button" :disabled="!store.canRedoMask" @click="store.redoRoi()" title="重做上一批区域（Ctrl+Shift+Z）">重做</button>
    <button type="button" @click="store.clearRois()">清空</button>
    <button type="button" @click="store.exportMaskJson()">导出掩码JSON</button>

    <span class="sep"></span>

    <span v-if="roiCount" class="lbl">ROI {{ roiCount }} 个</span>
    <span v-if="reviewCount" class="lbl" role="status" title="自动区域存在面积膨胀或孔洞填充，请逐个确认">{{ reviewCount }} 个待复核</span>
    <button type="button" @click="store.exitDraw()">完成</button>
  </div>
</template>

<style scoped>
.draw-panel {
  position: absolute;
  left: 12px;
  top: 12px;
  z-index: 15;
  display: inline-flex;
  flex-wrap: wrap;
  box-sizing: border-box;
  max-width: calc(100% - 24px);
  align-items: center;
  gap: 6px;
  padding: 8px 10px;
  background: color-mix(in srgb, var(--tb-surface) 92%, transparent);
  backdrop-filter: blur(8px);
  border: 1px solid var(--tb-border);
  border-radius: 12px;
  box-shadow: var(--shadow-pop);
}
.draw-panel button {
  height: 28px;
  padding: 0 11px;
  background: var(--surface-2);
  color: var(--ink-body);
  font-size: 12px;
  border: 1px solid transparent;
  border-radius: 7px;
  cursor: pointer;
  white-space: nowrap;
  transition: background var(--motion-hover) var(--ease-standard), color var(--motion-hover) var(--ease-standard);
}
.draw-panel button:hover { background: var(--tb-hover); color: var(--ink); }
.draw-panel button.on { background: var(--accent-soft); color: var(--accent-deep); border-color: var(--accent-2); }
.draw-panel button:disabled { opacity: 0.5; cursor: wait; }
.draw-panel .lbl { color: var(--ink-sub); font-size: 11px; margin: 0 2px; }
/* 「画在：左 · <文件名>」：文件名可能很长，截断而不是把面板撑开。
   中性配色（不涂左右两侧的蓝/杏）—— 它在两个活动侧下是同一枚芯片，涂了侧色就成了
   「这半是左边」的标识，而它说的是「这次的落笔在活动侧」。 */
.draw-panel .target {
  max-width: 220px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  padding: 2px 8px;
  border-radius: var(--r-pill);
  background: var(--surface-2);
  border: 1px solid var(--line);
  color: var(--ink-body);
  font-size: 11px;
  font-weight: 600;
}
.draw-panel .sep { width: 1px; height: 18px; background: var(--line); margin: 0 2px; }
.draw-panel input[type=number] {
  width: 54px;
  height: 28px;
  padding: 0 6px;
  background: var(--surface-2);
  color: var(--ink);
  font-size: 12px;
  border: 1px solid var(--line);
  border-radius: 7px;
  transition: border-color var(--motion-hover) var(--ease-standard);
}
.draw-panel input[type=number]:focus { outline: none; border-color: var(--accent-3); }
</style>
