<script setup lang="ts">
/**
 * MessageCenterPrompt.vue — 消息中心的中央提示与「飞入右栏」动效
 * ------------------------------------------------------------------
 * 只有 messageCenter store 的 promptId 指向某条记录时才显示；中央提示与右侧
 * 消息行共享同一条记录（标题、影像组）。
 *
 * 点「知道了」：
 *  1. 先量中央提示卡片与右侧目标行状态图标的实际位置；
 *  2. 立即收掉中央提示并把焦点还给触发前的元素 → 画布马上可操作；
 *  3. 用 Motion 驱动一个独立的固定定位外壳，从卡片位置沿短弧飞向图标，
 *     起步沿飞行方向拉宽 16% / 压扁 18%，文字提前淡出，末端缩进图标；
 *  4. 落位后目标图标轻弹一次。
 * 目标行不可见（侧栏收起 / 在 Agent 页签）或减少动态效果时，只收提示、保留记录。
 *
 * 飞行层 pointer-events: none，右栏文字、行高与滚动位置都不受影响。
 */
import { computed, nextTick, onBeforeUnmount, ref, watch } from 'vue';
import { animate } from 'motion';
import { useMessageCenterStore } from '../stores/messageCenter';
import { MESSAGE_FLY_BOUNCE_MS, MESSAGE_FLY_MS } from '../lib/motion';

const store = useMessageCenterStore();
const prompt = computed(() => store.prompt);
const card = ref<HTMLElement>();
const okButton = ref<HTMLButtonElement>();
const flightEl = ref<HTMLElement>();
const flightText = ref<HTMLElement>();
const flying = ref(false);
const flightStyle = ref<Record<string, string>>({});
const flightTitle = ref('');
let returnFocus: HTMLElement | null = null;
let acknowledging = false;
let flight: ReturnType<typeof animate> | null = null;
let bounce: ReturnType<typeof animate> | null = null;

const reducedMotion = () => typeof window !== 'undefined' && !!window.matchMedia?.('(prefers-reduced-motion: reduce)').matches;

function restoreFocus() {
  if (returnFocus?.isConnected) returnFocus.focus({ preventScroll: true });
  returnFocus = null;
}

watch(() => store.promptId, async (id, previous) => {
  if (id && !previous) {
    returnFocus = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    await nextTick();
    okButton.value?.focus({ preventScroll: true });
  } else if (id && id !== previous) {
    // 提示内容换成另一条记录：卡片复用，不覆盖原来的返回焦点。
    await nextTick();
    okButton.value?.focus({ preventScroll: true });
  } else if (!id && previous && !acknowledging) {
    // 右侧 × 或其它入口关掉了提示：记录已由 store 处理，这里只还焦点。
    restoreFocus();
  }
});

function iconTarget(id: string): HTMLElement | null {
  const escaped = typeof CSS !== 'undefined' && CSS.escape
    ? CSS.escape(id)
    : id.replace(/["\\]/g, '\\$&');
  // 卡堆收起时只渲染优先卡；其余记录飞入卡堆顶部那张即可。
  return document.querySelector<HTMLElement>(`[data-message-icon="${escaped}"]`)
    ?? document.querySelector<HTMLElement>('[data-message-stack] [data-message-icon]');
}

function onScreen(rect: DOMRect): boolean {
  return rect.width > 1 && rect.height > 1
    && rect.bottom > 0 && rect.right > 0
    && rect.top < window.innerHeight && rect.left < window.innerWidth;
}

function bounceIcon(target: HTMLElement) {
  if (reducedMotion()) return;
  bounce?.stop();
  bounce = animate(target, { scale: [1, 1.3, 1] }, {
    duration: MESSAGE_FLY_BOUNCE_MS / 1000,
    ease: [0.34, 1.56, 0.64, 1],
    onComplete: () => {
      bounce = null;
      target.style.removeProperty('transform');
    },
  });
}

async function acknowledge() {
  const id = store.promptId;
  if (!id || acknowledging) return;
  acknowledging = true;
  flightTitle.value = prompt.value?.title ?? '';

  const cardRect = card.value?.getBoundingClientRect();
  const target = iconTarget(id);
  const targetRect = target?.getBoundingClientRect();
  const canFly = !!cardRect && !!targetRect && onScreen(cardRect) && onScreen(targetRect) && !reducedMotion();

  // 提示先关：画布立即可操作；记录留在消息中心。
  store.dismissPrompt(id);
  restoreFocus();
  if (!canFly || !cardRect || !targetRect || !target) {
    acknowledging = false;
    return;
  }

  flightStyle.value = {
    left: `${cardRect.left}px`,
    top: `${cardRect.top}px`,
    width: `${cardRect.width}px`,
    height: `${cardRect.height}px`,
  };
  flying.value = true;
  await nextTick();
  const shell = flightEl.value;
  if (!shell) {
    flying.value = false;
    flightStyle.value = {};
    acknowledging = false;
    return;
  }

  const cx = cardRect.left + cardRect.width / 2;
  const cy = cardRect.top + cardRect.height / 2;
  const dx = targetRect.left + targetRect.width / 2 - cx;
  const dy = targetRect.top + targetRect.height / 2 - cy;
  const distance = Math.hypot(dx, dy);
  const arc = Math.min(48, distance * 0.14);
  const horizontal = Math.abs(dx) >= Math.abs(dy);
  const finalScale = Math.max(0.05,
    Math.min(0.96, targetRect.width / cardRect.width, targetRect.height / cardRect.height));

  // 沿飞行方向起步：横向飞就拉宽、压扁；竖向飞则相反。
  const startX = horizontal ? 1.16 : 0.82;
  const startY = horizontal ? 0.82 : 1.16;

  flightText.value && animate(flightText.value, { opacity: [1, 0] }, {
    duration: MESSAGE_FLY_MS * 0.28 / 1000,
    ease: 'easeOut',
  });

  flight = animate(shell, {
    x: [0, dx * 0.55 + (horizontal ? 0 : arc), dx],
    y: [0, dy * 0.55 + (horizontal ? -arc : 0), dy],
    scaleX: [startX, 0.92, finalScale],
    scaleY: [startY, 0.94, finalScale],
    opacity: [1, 1, 0],
  }, {
    duration: MESSAGE_FLY_MS / 1000,
    ease: [0.22, 0.68, 0.3, 1],
    onComplete: () => {
      flight = null;
      flying.value = false;
      flightStyle.value = {};
      acknowledging = false;
      bounceIcon(target);
    },
  });
}

onBeforeUnmount(() => {
  flight?.stop();
  bounce?.stop();
});
</script>

<template>
  <Teleport to="body">
    <div v-if="prompt" class="mcp-layer">
      <div
        ref="card"
        class="mcp-card"
        role="dialog"
        aria-modal="false"
        aria-labelledby="message-center-prompt-title"
      >
        <span id="message-center-prompt-title" class="mcp-title">{{ prompt.title }}</span>
        <p class="mcp-body">
          {{ prompt.groupLabel }}<template v-if="prompt.promptText"> · {{ prompt.promptText }}</template>
        </p>
        <button ref="okButton" type="button" class="mcp-ok" @click="acknowledge">知道了</button>
      </div>
    </div>
    <div
      v-if="flying"
      ref="flightEl"
      class="mcp-flight"
      :style="flightStyle"
      aria-hidden="true"
    >
      <span ref="flightText" class="mcp-flight-text">{{ flightTitle }}</span>
    </div>
  </Teleport>
</template>

<style scoped>
.mcp-layer {
  position: fixed;
  inset: 0;
  z-index: 110;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 24px;
  pointer-events: none;
}
.mcp-card {
  display: grid;
  gap: 8px;
  width: min(360px, 100%);
  box-sizing: border-box;
  padding: 18px 20px 14px;
  border: 1px solid var(--line);
  border-radius: var(--r-panel);
  background: var(--surface);
  box-shadow: var(--shadow-pop);
  pointer-events: auto;
}
.mcp-title { color: var(--ink); font-size: 15px; font-weight: 600; line-height: 1.4; }
.mcp-body { margin: 0; color: var(--ink-sub); font-size: 13px; line-height: 1.6; }
.mcp-ok {
  justify-self: end;
  margin-top: 2px;
  padding: 6px 16px;
  border: 1px solid var(--ok-line);
  border-radius: 8px;
  background: var(--surface-2);
  color: var(--accent-deep);
  font: inherit;
  font-size: 13px;
  cursor: pointer;
}
.mcp-ok:hover { background: var(--chrome); }
.mcp-ok:focus-visible { outline: 2px solid var(--tb-focus); outline-offset: 2px; }
.mcp-flight {
  position: fixed;
  z-index: 120;
  display: grid;
  align-content: start;
  justify-items: start;
  box-sizing: border-box;
  padding: 18px 20px;
  overflow: hidden;
  border: 1px solid var(--line);
  border-radius: var(--r-panel);
  background: var(--surface);
  box-shadow: var(--shadow-pop);
  transform-origin: center;
  pointer-events: none;
  will-change: transform, opacity;
}
.mcp-flight-text {
  max-width: 100%;
  overflow: hidden;
  color: var(--ink);
  font-size: 15px;
  font-weight: 600;
  line-height: 1.4;
  white-space: nowrap;
  text-overflow: ellipsis;
}
</style>
