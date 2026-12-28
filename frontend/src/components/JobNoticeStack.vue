<script setup lang="ts">
import { useRoute } from 'vue-router';
import { useNoticesStore } from '../stores/notices';
import { useQueueStore } from '../stores/queue';
import '../styles/task-feedback.css';

const notices = useNoticesStore();
const queue = useQueueStore();
const route = useRoute();

function detach(element: Element) {
  const card = element as HTMLElement;
  const { left, top, width } = card.getBoundingClientRect();
  Object.assign(card.style, { position: 'fixed', left: left + 'px', top: top + 'px', width: width + 'px' });
}
</script>

<template>
  <TransitionGroup tag="div" name="task-feedback" class="jn-stack" role="status" aria-live="polite"
    :class="{ 'jn-viewer': route.path === '/viewer' }" data-e2e="job-notices" @before-leave="detach">
    <div v-if="queue.reconnecting" key="offline" class="task-feedback-card jn-off" data-e2e="job-notice-offline">
      <span class="task-feedback-symbol" aria-hidden="true">!</span>
      <div class="task-feedback-copy"><strong>任务提醒已断开</strong><p>正在重连后端队列</p></div>
    </div>
    <div v-for="n in notices.items" :key="n.id" class="task-feedback-card"
      :class="{ 'task-feedback-fail': n.kind === 'fail' }"
      :data-e2e="'job-notice-' + n.kind" :data-task-id="n.taskId"
      @mouseenter="notices.pause(n.id)" @mouseleave="notices.resume(n.id)">
      <span class="task-feedback-symbol" aria-hidden="true">{{ n.kind === 'ok' ? '✓' : '!' }}</span>
      <div class="task-feedback-copy">
        <strong>{{ n.kind === 'ok' ? 'SR 已完成' : 'SR 任务失败' }}</strong>
        <p :title="n.reason || n.text">任务 #{{ n.taskId }}{{ n.reason || n.text ? ' · ' + (n.reason || n.text) : '' }}</p>
      </div>
      <button type="button" class="task-feedback-close" aria-label="关闭任务提醒"
        :data-e2e="'job-notice-close-' + n.kind" @click="notices.dismiss(n.id)">×</button>
    </div>
    <div v-if="notices.scTasks.length" key="sc" class="task-feedback-card" data-e2e="sc-reminder">
      <span class="task-feedback-symbol" aria-hidden="true">!</span>
      <div class="task-feedback-copy">
        <strong>PAN.tif 超分完成，请提交生产至 SC</strong>
        <p class="sc-note">后续需在实际软件中替换修复结果，请先完成 SC 提交。</p>
        <p :title="notices.scTasks.join('、')">任务 #{{ notices.scTasks.join('、#') }}</p>
      </div>
      <button type="button" class="task-feedback-close" aria-label="关闭 SC 提交提醒" @click="notices.dismissSc()">×</button>
    </div>
  </TransitionGroup>
</template>

<style scoped>
.task-feedback-copy .sc-note{white-space:normal}
.jn-stack{position:fixed;right:18px;bottom:18px;z-index:40;display:flex;flex-direction:column;gap:8px;width:min(320px,calc(100vw - 36px));pointer-events:none}
.jn-viewer{bottom:76px}
.jn-stack .task-feedback-card{transform-origin:bottom right}
.jn-stack .task-feedback-card{pointer-events:auto}
.jn-off .task-feedback-symbol{background:var(--surface-2);color:var(--ink-sub)}
</style>
