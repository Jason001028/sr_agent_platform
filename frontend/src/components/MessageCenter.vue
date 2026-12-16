<script setup lang="ts">
/**
 * MessageCenter.vue — 右侧工具栏（「自动修复范围」下方）的消息中心
 * ------------------------------------------------------------------
 * 结构 = 常驻卡堆 + 临时回执位：
 *  - 卡堆只收需要回看/继续处理的消息（Profile 缺项、自动绘制前置、未关联、
 *    缺盘阵目录、缺掩码区域）。默认只露出优先卡，其余消息以纸边提示；
 *    悬浮只错开纸边，点击优先卡固定展开全部卡片，逐条可清除。
 *  - 回执位只放已完成的即时反馈（坐标已复制、已导入 TXT 等）。一次一条，
 *    同类刷新、约 4 秒淡出，悬浮/焦点暂停；不入堆、不计数、不飞入。
 *
 * 中央提示按 data-message-icon 定位具体卡片；卡片收起时回退到卡堆顶部那张。
 */
import { computed, nextTick, ref, watch } from 'vue';
import router from '../router/index';
import { useDiffStore } from '../stores/diff';
import { useViewerStore } from '../stores/viewer';
import { useMessageCenterStore } from '../stores/messageCenter';
import type { MessageAction, MessageKind, MessageRecord } from '../lib/messageCenter';
import { copyText } from '../lib/clipboard';
import AppIcon from './AppIcon.vue';
import MessageReceipt from './MessageReceipt.vue';

const store = useMessageCenterStore();
const diff = useDiffStore();
const viewer = useViewerStore();
/** 卡堆固定展开（点击优先卡后保持，不随悬浮收起）。 */
const open = ref(false);
/** 展开区内当前打开详情的那一条。 */
const expanded = ref<string | null>(null);
const section = ref<HTMLElement>();

const displayed = computed(() => open.value
  ? store.orderedMessages
  : (store.topMessage ? [store.topMessage] : []));
const paperCount = computed(() => Math.min(3, Math.max(0, store.messages.length - 1)));
/** 收起时给纸边预留的高度；展开后不再占位。 */
const stackTail = computed(() => paperCount.value
  ? `${(paperCount.value - 1) * 9 + 12}px` : '0px');

const MESSAGE_ICONS: Record<MessageKind, string> = {
  'sr-experiment': 'layers',
  'water-profile': 'waves-horizontal',
  'auto-draw-blocked': 'scan-search',
  'unlinked-image': 'image',
  'missing-scene': 'map-pinned',
  'missing-mask': 'vector-polygon',
  'wand-too-complex': 'vector-polygon',
  'rect-rejected': 'scan-search',
  'morphology-stages': 'layers',
};

watch(() => store.messages.length, count => {
  if (!count) { open.value = false; expanded.value = null; }
});

/** 下一步入口：复用现有组件能力，不在消息里另写一套业务。 */
async function runAction(action: MessageAction, message: MessageRecord) {
  switch (action.kind) {
    case 'diff-panel': diff.openPanel(); break;
    case 'diff-candidates':
      window.dispatchEvent(new CustomEvent('show-diff-candidates', { detail: action.value }));
      break;
    case 'scene-library': void router.push('/scenes'); break;
    case 'link-source':
      window.dispatchEvent(new CustomEvent('open-link-source', { detail: Number(action.value) }));
      break;
    case 'draw-mask': viewer.enterDraw(); break;
    case 'copy-detail':
      if (!message.detail?.raw) break;
      if (await copyText(message.detail.raw)) store.showReceipt('诊断已复制', 'copy-message-diagnostic');
      else showDetail(message);
      break;
  }
}

function showDetail(message: MessageRecord) {
  if (!message.detail) return;
  viewer.showModal(message.title, message.detail.body, message.detail.hint, message.detail.raw);
}

/** 收起时点卡片 = 展开卡堆；展开后点卡片 = 展开该条原因/下一步。 */
function onRow(id: string) {
  if (!open.value) {
    open.value = true;
    expanded.value = null;
    return;
  }
  expanded.value = expanded.value === id ? null : id;
}

/** 清除一条；焦点落到下一条（没有就落到面板本身），键盘不丢位置。 */
function clear(id: string) {
  const index = store.orderedMessages.findIndex(item => item.id === id);
  if (index < 0) return;
  store.dismiss(id);
  if (expanded.value === id) expanded.value = null;
  void nextTick(() => {
    const rows = section.value?.querySelectorAll<HTMLButtonElement>('[data-message-row]');
    const next = rows?.[Math.min(index, Math.max(0, (rows?.length ?? 0) - 1))];
    (next ?? section.value)?.focus({ preventScroll: true });
  });
}
</script>

<template>
  <section
    ref="section"
    class="mc"
    tabindex="-1"
    aria-labelledby="message-center-title"
    data-e2e="message-center"
    @keydown.esc="open = false"
  >
    <div class="mc-head">
      <span class="mc-icon"><AppIcon name="inbox" :size="15" tint /></span>
      <h4 id="message-center-title">消息中心</h4>
      <span v-if="store.pendingCount" class="mc-count">{{ store.pendingCount }} 条待处理</span>
      <button
        v-if="open && store.messages.length"
        type="button"
        class="mc-collapse"
        aria-label="收起消息卡堆"
        @click="open = false"
      >收起</button>
    </div>

    <div v-if="viewer.activeBlocks?.length" class="staged">
      <button class="stage-apply" :disabled="viewer.fineTunePublication.busy || viewer.drawMode"
        @click="viewer.applyStagedBlocks()">{{ viewer.fineTunePublication.busy ? '处理中…' : '应用全部暂存（' + viewer.activeBlocks.length + '）' }}</button>
      <small>仅当前版本 · 刷新页面后清空</small>
      <div v-if="viewer.fineTunePublication.error" role="alert">{{ viewer.fineTunePublication.error }}</div>
      <div class="stage-list">
        <div v-for="item in viewer.activeBlocks" :key="item.region.join()" class="stage-card">
          <button :disabled="viewer.fineTunePublication.busy || viewer.drawMode" title="定位并继续微调"
            @click="viewer.requestedBlock = item">
            <strong>压缩块 · {{ item.region.slice(0,2).join(', ') }}</strong>
            <small>亮度 {{ item.params.brightness }} · 锐度 {{ item.params.sharpness }} · 对比度 {{ item.params.contrast }}</small>
          </button>
          <button :disabled="viewer.fineTunePublication.busy" aria-label="移除暂存"
            @click="viewer.stagedBlocks = viewer.stagedBlocks.filter(row => row !== item)">×</button>
        </div>
      </div>
    </div>
    <div
      v-if="store.messages.length"
      class="mc-stack"
      :class="{ open }"
      :style="{ marginBottom: open ? '0px' : stackTail }"
      data-message-stack
    >
      <span
        v-for="index in open ? 0 : paperCount"
        :key="index"
        class="mc-paper"
        :style="{ '--i': index }"
        aria-hidden="true"
      />
      <ul id="message-stack-list" class="mc-list" :class="{ collapsed: !open }">
        <li
          v-for="message in displayed"
          :key="message.id"
          class="mc-item"
          :class="{ open: open && expanded === message.id }"
        >
          <span
            class="mc-status"
            :data-message-icon="message.id"
            :aria-label="'待处理：' + message.title"
            role="img"
          >
            <AppIcon :name="MESSAGE_ICONS[message.kind]" :size="14" tint />
          </span>
          <button
            type="button"
            class="mc-row"
            :data-message-row="message.id"
            :aria-expanded="open ? expanded === message.id : false"
            :aria-controls="open ? 'message-detail-' + message.id : 'message-stack-list'"
            :aria-label="open ? undefined : '展开消息卡堆：' + message.title + '，' + message.groupLabel"
            @click="onRow(message.id)"
          >
            <span class="mc-title" :title="message.title">{{ message.title }}</span>
            <span class="mc-group" :title="message.groupLabel">{{ message.groupLabel }}</span>
          </button>
          <button
            type="button"
            class="mc-clear"
            :aria-label="'清除消息：' + message.title + '，' + message.groupLabel"
            :title="'清除：' + message.title"
            @click="clear(message.id)"
          >×</button>
          <div
            v-if="open && expanded === message.id"
            :id="'message-detail-' + message.id"
            class="mc-detail"
          >
            <p><span class="mc-detail-label">原因</span>{{ message.reason }}</p>
            <p><span class="mc-detail-label">下一步</span>{{ message.nextStep }}</p>
            <p v-if="message.detail?.hint">
              <span class="mc-detail-label">说明</span>{{ message.detail.hint }}
            </p>
            <div v-if="message.actions.length || message.detail" class="mc-actions">
              <button
                v-for="action in message.actions"
                :key="action.kind + action.label"
                type="button"
                class="mc-action"
                @click="runAction(action, message)"
              >{{ action.label }}</button>
              <button v-if="message.detail" type="button" class="mc-action" @click="showDetail(message)">查看详情</button>
            </div>
          </div>
        </li>
      </ul>
    </div>
    <p v-else class="mc-empty">暂无消息</p>

    <MessageReceipt />
  </section>
</template>

<style scoped>
.staged { margin: 8px 0; font-size: 12px; }
.staged small { display: block; margin: 4px 0; font-size: 11px; opacity: .8; }
.stage-list { max-height: 220px; overflow: auto; }
.stage-card { display: flex; margin-top: 5px; border: 1px solid var(--tb-border); border-radius: 8px; }
.staged button { padding: 7px; border: 0; border-radius: 7px; cursor: pointer; color: inherit; background: transparent; font: inherit; }
.stage-card button:first-child { flex: 1; text-align: left; }
.stage-card button:hover { background: var(--tb-hover); }
.staged button:disabled { opacity: .5; cursor: default; }
.staged .stage-apply { width: 100%; background: var(--tb-primary); color: var(--tb-primary-fg); }
.mc { min-inline-size: 0; outline: none; }
.mc-head { display: flex; align-items: center; gap: 8px; min-height: 26px; }
.mc-icon {
  display: grid;
  place-items: center;
  width: 26px;
  height: 26px;
  border-radius: 8px;
  background: var(--accent-soft);
  color: var(--accent-deep);
}
.mc-head h4 {
  margin: 0;
  color: var(--ink);
  font-size: var(--text-title, 13px);
  font-weight: 650;
  line-height: 1.2;
}
.mc-count {
  margin-left: auto;
  padding: 2px 8px;
  border: 1px solid var(--warn-line);
  border-radius: 999px;
  background: var(--warn-bg);
  color: var(--warn);
  font-size: 11px;
  line-height: 1.5;
  white-space: nowrap;
}
.mc-collapse {
  flex: none;
  padding: 2px 7px;
  border: 1px solid var(--line);
  border-radius: 999px;
  background: var(--surface);
  color: var(--ink-sub);
  font: inherit;
  font-size: 11px;
  line-height: 1.5;
  cursor: pointer;
  transition: background-color var(--motion-hover) var(--ease-standard),
    color var(--motion-hover) var(--ease-standard);
}
.mc-collapse:hover { background: var(--accent-soft); color: var(--accent-deep); }

/* 卡堆：优先卡在流内，其余消息只露出纸边；悬浮只加大纸边错位。 */
.mc-stack {
  --paper-step: 6px;
  --paper-inset: 5px;
  position: relative;
  margin-top: var(--space-2, 8px);
}
.mc-stack:hover { --paper-step: 9px; --paper-inset: 8px; }
.mc-paper {
  position: absolute;
  top: calc(100% - 8px + var(--i) * var(--paper-step));
  left: calc(var(--paper-inset) + var(--i) * 4px);
  right: calc(var(--paper-inset) + var(--i) * 4px);
  z-index: 0;
  height: 20px;
  box-sizing: border-box;
  border: 1px solid var(--line);
  border-radius: 10px;
  background: var(--surface);
  box-shadow: var(--shadow-card);
  pointer-events: none;
  transition: top var(--motion-hover) var(--ease-standard),
    left var(--motion-hover) var(--ease-standard),
    right var(--motion-hover) var(--ease-standard);
}
.mc-list {
  position: relative;
  z-index: 1;
  display: grid;
  gap: 6px;
  margin: 0;
  padding: 0;
  list-style: none;
}
.mc-item {
  display: grid;
  grid-template-columns: auto minmax(0, 1fr) auto;
  align-items: start;
  gap: 8px;
  padding: 8px;
  border: 1px solid var(--line);
  border-radius: 10px;
  background: var(--surface);
  transition: border-color var(--motion-hover) var(--ease-standard);
}
.mc-item.open { border-color: var(--warn-line); }
.mc-status {
  display: grid;
  place-items: center;
  width: 28px;
  height: 28px;
  border-radius: 8px;
  background: var(--warn-bg);
  color: var(--warn);
}
.mc-row {
  display: grid;
  gap: 2px;
  min-width: 0;
  padding: 2px 0 0;
  border: 0;
  background: none;
  color: inherit;
  font: inherit;
  text-align: left;
  cursor: pointer;
}
.mc-title {
  display: block;
  max-width: 100%;
  overflow: hidden;
  color: var(--ink);
  font-size: var(--text-body, 12.5px);
  font-weight: 600;
  line-height: 1.4;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.mc-group {
  display: block;
  max-width: 100%;
  overflow: hidden;
  color: var(--ink-sub);
  font-size: 11px;
  line-height: 1.5;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.mc-clear {
  display: grid;
  place-items: center;
  width: 22px;
  height: 22px;
  margin-top: 1px;
  padding: 0;
  border: 0;
  border-radius: 8px;
  background: transparent;
  color: var(--ink-sub);
  font: inherit;
  font-size: 16px;
  line-height: 1;
  cursor: pointer;
  transition: background-color var(--motion-hover) var(--ease-standard),
    color var(--motion-hover) var(--ease-standard);
}
.mc-clear:hover { background: var(--warn-bg); color: var(--err); }
.mc-detail {
  grid-column: 1 / -1;
  display: grid;
  gap: 5px;
  margin-top: var(--space-2, 8px);
  padding-top: var(--space-2, 8px);
  border-top: 1px solid var(--line);
  color: var(--ink-sub);
  font-size: 11px;
  line-height: 1.65;
}
.mc-detail p { display: flex; gap: 7px; margin: 0; overflow-wrap: anywhere; }
.mc-detail-label {
  flex: none;
  width: 34px;
  color: var(--ink-faint);
}
.mc-actions { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 2px; }
.mc-action {
  padding: 3px 9px;
  border: 1px solid var(--line);
  border-radius: 8px;
  background: var(--surface-2);
  color: var(--accent-deep);
  font: inherit;
  font-size: var(--text-body, 12.5px);
  line-height: 1.5;
  cursor: pointer;
  transition: background-color var(--motion-hover) var(--ease-standard),
    border-color var(--motion-hover) var(--ease-standard);
}
.mc-action:hover { background: var(--accent-soft); border-color: var(--accent-deep); }
.mc-empty { margin: var(--space-2, 8px) 0 0; color: var(--ink-faint); font-size: var(--text-body, 12.5px); line-height: 1.6; }
.mc :is(button):focus-visible { outline: 2px solid var(--accent-deep); outline-offset: 2px; }
.mc:focus-visible { outline: 2px solid var(--accent-deep); outline-offset: 4px; }
@media (max-width: 360px) {
  .mc-item { gap: 6px; padding: 7px; }
}
@media (prefers-reduced-motion: reduce) {
  .mc-paper { transition: none; }
}
</style>
