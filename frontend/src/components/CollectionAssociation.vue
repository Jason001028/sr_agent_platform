<script setup lang="ts">
import { onBeforeUnmount, ref } from 'vue';
import { useChatStore } from '../stores/chat';

const chat = useChatStore();
const controller = new AbortController();
const position = ref(0);
const receipt = ref('');
function close() {
  controller.abort();
  chat.associationHits = [];
}
onBeforeUnmount(() => controller.abort());

async function confirm() {
  if (position.value) return;
  position.value = 1;
  const hits = chat.associationHits;
  try {
    const { associateHits } = await import('../stores/sceneCollection');
    receipt.value = await associateHits(hits, controller.signal, n => { position.value = n; });
  } catch {
    receipt.value = '关联未完成，请稍后重试';
  }
}
</script>

<template>
  <section class="collection-association" role="dialog" aria-label="本轮关联选择" @keydown.esc="close">
    <div aria-live="polite">
      <strong v-if="receipt">{{ receipt }}</strong>
      <strong v-else-if="position">正在关联 {{ position }} / {{ chat.associationHits.length }} 景</strong>
      <template v-else>
        <strong>对本轮命中的 {{ chat.associationHits.length }} 景应用「关联选择」？</strong>
        <p>每景单独一组，按左侧偏好补齐关联影像。</p>
      </template>
    </div>
    <div class="actions">
      <button type="button" @click="close">{{ receipt ? '知道了' : position ? '停止关联' : '暂不关联' }}</button>
      <button v-if="!position" type="button" class="confirm" @click="confirm">本轮关联</button>
    </div>
  </section>
</template>

<style scoped>
.collection-association {
  margin: 8px; padding: 12px 14px; border: 1px solid var(--line); border-radius: 12px;
  background: var(--surface); box-shadow: 0 -4px 18px #123b4010; font-size: 13px;
}
p { margin: 4px 0 0; font-size: 12px; opacity: .75; }
.actions { display: flex; justify-content: flex-end; gap: 8px; margin-top: 10px; }
button { padding: 5px 12px; border: 1px solid var(--line); border-radius: 8px; background: transparent; color: inherit; font: inherit; cursor: pointer; }
.confirm { background: #007d78; color: white; border-color: transparent; }
@media (prefers-reduced-motion: no-preference) {
  .collection-association { animation: rise .2s ease-out; }
  @keyframes rise { from { opacity: 0; transform: translateY(12px); } }
}
</style>
