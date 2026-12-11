/**
 * stores/messageCenter.ts — 右侧「消息中心」的状态
 * ------------------------------------------------------------------
 * 两块互不混用的状态：
 *  * 常驻卡堆：登记（同 id 更新原记录）、中央提示引用、排序、逐条清除；
 *  * 临时回执：一次只显示一条，同类刷新当前条，约 4 秒后自动消失；
 *    不入堆、不增加待处理数、不参与飞入。
 *
 * 是否真的能继续操作仍由各业务校验决定 —— 这里不发请求、不碰画布。
 * 刷新页面不保留（待处理消息属于当前工作台会话，旧消息留着反而误导）。
 */
import { computed, ref } from 'vue';
import { defineStore } from 'pinia';
import { MESSAGE_PRIORITY, RECEIPT_LINGER_MS } from '../lib/messageCenter';
import type { MessageDraft, MessageRecord } from '../lib/messageCenter';

export interface MessageReceipt {
  /** 每次换一条才递增；同类刷新沿用同一个 id，不重播入场。 */
  id: number;
  /** 同类回执的稳定身份，例如 copy-coordinate / import-txt。 */
  key: string;
  text: string;
}

export const useMessageCenterStore = defineStore('messageCenter', () => {
  const messages = ref<MessageRecord[]>([]);
  /** 当前正在显示中央提示的记录 id（null = 不收提示）。 */
  const promptId = ref<string | null>(null);
  const pendingCount = computed(() => messages.value.length);
  const prompt = computed(() => messages.value.find(item => item.id === promptId.value) ?? null);
  /** 卡堆顺序：先按类型优先级，再按最近更新；默认露出的就是第一张。 */
  const orderedMessages = computed(() => [...messages.value].sort((a, b) =>
    MESSAGE_PRIORITY[a.kind] - MESSAGE_PRIORITY[b.kind] || b.updatedAt - a.updatedAt));
  const topMessage = computed(() => orderedMessages.value[0] ?? null);

  /** 登记一条消息；同一 id 重复触发只更新原记录，不堆积。 */
  function report(draft: MessageDraft, now = Date.now()): MessageRecord {
    const openPrompt = draft.prompt !== false;
    const existing = messages.value.find(item => item.id === draft.id);
    if (existing) {
      existing.groupLabel = draft.groupLabel;
      existing.title = draft.title;
      existing.reason = draft.reason;
      existing.nextStep = draft.nextStep;
      existing.promptText = draft.promptText;
      existing.prompt = draft.prompt;
      existing.actions = draft.actions;
      existing.detail = draft.detail;
      existing.updatedAt = now;
      existing.occurrences += 1;
      if (openPrompt) promptId.value = existing.id;
      return existing;
    }
    const record: MessageRecord = {
      ...draft,
      createdAt: now,
      updatedAt: now,
      occurrences: 1,
    };
    messages.value.push(record);
    if (openPrompt) promptId.value = record.id;
    return record;
  }

  /** 只收中央提示；记录仍留在消息中心。 */
  function dismissPrompt(id?: string) {
    if (!id || promptId.value === id) promptId.value = null;
  }

  /** ×：删掉这一条；如果它正显示在中央提示里，一并收掉。 */
  function dismiss(id: string) {
    const index = messages.value.findIndex(item => item.id === id);
    if (index < 0) return;
    messages.value.splice(index, 1);
    if (promptId.value === id) promptId.value = null;
  }

  /* ---------------- 临时回执 ---------------- */

  const receipt = ref<MessageReceipt | null>(null);
  let receiptSeq = 1;
  let receiptTimer: ReturnType<typeof setTimeout> | undefined;
  let receiptDeadline = 0;
  let receiptRemaining = 0;
  let receiptPaused = false;

  function clearReceiptTimer() {
    if (receiptTimer !== undefined) clearTimeout(receiptTimer);
    receiptTimer = undefined;
  }

  function armReceipt(ms: number) {
    clearReceiptTimer();
    receiptDeadline = Date.now() + ms;
    receiptTimer = setTimeout(() => dismissReceipt(), ms);
  }

  function dismissReceipt() {
    clearReceiptTimer();
    receipt.value = null;
    receiptDeadline = 0;
    receiptRemaining = 0;
    receiptPaused = false;
  }

  /** 显示一条即时回执。同类 key 重复触发只刷新内容与计时，不新增。 */
  function showReceipt(text: string, key = text, ms = RECEIPT_LINGER_MS) {
    if (!text) return;
    if (receipt.value?.key === key) {
      receipt.value = { ...receipt.value, text };
    } else {
      receipt.value = { id: receiptSeq++, key, text };
    }
    // 指针/焦点仍停在回执上时，替换内容后继续暂停。
    if (receiptPaused) receiptRemaining = ms;
    else armReceipt(ms);
  }

  /** 悬浮或键盘焦点进入回执：暂停计时。 */
  function pauseReceipt() {
    if (!receipt.value || receiptPaused) return;
    receiptPaused = true;
    receiptRemaining = Math.max(0, receiptDeadline - Date.now());
    clearReceiptTimer();
  }

  /** 离开回执：按剩余时间续走。 */
  function resumeReceipt() {
    if (!receipt.value || !receiptPaused) return;
    receiptPaused = false;
    armReceipt(receiptRemaining || RECEIPT_LINGER_MS);
    receiptRemaining = 0;
  }

  return {
    messages, promptId, prompt, pendingCount, orderedMessages, topMessage,
    report, dismissPrompt, dismiss,
    receipt, showReceipt, dismissReceipt, pauseReceipt, resumeReceipt,
  };
});
