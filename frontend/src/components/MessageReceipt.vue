<script setup lang="ts">
/**
 * MessageReceipt.vue — 消息中心卡堆下方的临时回执位
 * ------------------------------------------------------------------
 * 只显示一条已完成动作的即时反馈（坐标已复制、已导入 TXT 等）。
 * 一次一条；同类触发刷新当前条；约 4 秒后淡出。
 * 悬浮或键盘焦点在回执内时暂停计时，离开后按剩余时间续走。
 *
 * 回执不进入卡堆、不增加待处理数、不参与中央提示的飞入。
 * 没放进 RoiToolsTab 之外：按原型放在卡堆正下方，卡堆在其上方，
 * 因此回执出现/退场不会推动卡堆的位置或改变其展开状态。
 */
import { useMessageCenterStore } from '../stores/messageCenter';

const store = useMessageCenterStore();

function onFocusOut(event: FocusEvent) {
  const host = event.currentTarget as HTMLElement | null;
  if (!host?.contains(event.relatedTarget as Node | null)) store.resumeReceipt();
}
</script>

<template>
  <Transition name="mc-receipt">
    <div
      v-if="store.receipt"
      :key="store.receipt.id"
      class="mc-receipt-row"
      role="status"
      aria-live="polite"
      @mouseenter="store.pauseReceipt()"
      @mouseleave="store.resumeReceipt()"
      @focusin="store.pauseReceipt()"
      @focusout="onFocusOut"
    >
      <span class="mc-receipt-dot" aria-hidden="true" />
      <span class="mc-receipt-text">{{ store.receipt.text }}</span>
      <button type="button" class="mc-receipt-close" aria-label="关闭回执" @click="store.dismissReceipt()">×</button>
    </div>
  </Transition>
</template>

<style scoped>
.mc-receipt-row {
  display: flex;
  align-items: flex-start;
  gap: 7px;
  margin-top: 10px;
  padding: 7px 8px;
  border: 1px solid var(--line);
  border-radius: 8px;
  background: var(--surface);
  color: var(--ink-sub);
  font-size: 11px;
  line-height: 1.6;
}
.mc-receipt-dot {
  flex: none;
  width: 6px;
  height: 6px;
  margin-top: 5px;
  border-radius: 50%;
  background: var(--accent-2);
}
.mc-receipt-text { flex: 1 1 auto; min-width: 0; overflow-wrap: anywhere; }
.mc-receipt-close {
  display: grid;
  place-items: center;
  flex: none;
  width: 18px;
  height: 18px;
  padding: 0;
  border: 0;
  border-radius: 5px;
  background: transparent;
  color: var(--ink-sub);
  font: inherit;
  font-size: 14px;
  line-height: 1;
  cursor: pointer;
}
.mc-receipt-close:hover { background: var(--accent-soft); color: var(--accent-deep); }
.mc-receipt-close:focus-visible { outline: 2px solid var(--accent-deep); outline-offset: 2px; }
.mc-receipt-enter-active,
.mc-receipt-leave-active { transition: opacity var(--motion-fade) var(--ease-standard); }
.mc-receipt-enter-from,
.mc-receipt-leave-to { opacity: 0; }
@media (prefers-reduced-motion: reduce) {
  .mc-receipt-enter-active,
  .mc-receipt-leave-active { transition: none; }
}
</style>
