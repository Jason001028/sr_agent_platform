<script setup lang="ts">
import { computed } from 'vue'
// Example only; adapt to the actual existing diff store and running state in HEAD.
const props = defineProps<{ ready: boolean; running: boolean }>()
const iconUrl = computed(() =>
  props.ready && !props.running
    ? '/icons/auto-draw-ready.svg'
    : '/icons/auto-draw-static.svg'
)
</script>

<template>
  <!-- Reuse the project's existing click handler and button; only replace its icon. -->
  <img :key="iconUrl" :src="iconUrl" alt="" aria-hidden="true" width="16" height="16" />
</template>
