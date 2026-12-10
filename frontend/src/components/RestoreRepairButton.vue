<script setup lang="ts">
import { computed, nextTick, ref, watch } from 'vue';
import { useViewerStore } from '../stores/viewer';
import { useImageRefreshStore } from '../stores/imageRefresh';
import { applyRepairRestore, repairRestoreEligible, type RepairRestoreState } from '../lib/repairRestore';
import rotateIcon from '../../icon/rotate-ccw.svg?raw';

const viewer = useViewerStore();
const refresh = useImageRefreshStore();
const state = ref<RepairRestoreState | null>(null);
const checking = ref(false);
const busy = ref(false);
const error = ref('');
const confirming = ref(false);
const dialog = ref<HTMLDialogElement>();

const ready = computed(() => state.value?.available === true);
const title = computed(() => {
  if (checking.value) return '正在核对修复记录';
  if (busy.value) return '正在恢复现场';
  if (ready.value) return '把当前超分产物归档，恢复修复前的本体';
  return state.value?.reason || '本图没有可恢复的修复记录';
});

watch([
  () => viewer.activeRec?.id, () => viewer.activeRec?.sceneId, () => viewer.activeRec?.srcRev,
  () => viewer.activeRec?.previewOnly, () => viewer.activeRec?.stageKind,
], (_, __, cleanup) => {
  if (confirming.value && !busy.value) closeConfirm();
  state.value = null;
  checking.value = false;
  error.value = '';
  const rec = viewer.activeRec;
  if (!rec?.sceneId || !rec.srcRev || rec.previewOnly
      || rec.stageKind === 'nosr' || rec.stageKind === 'mask') return;
  const request = new AbortController();
  cleanup(() => request.abort());
  checking.value = true;
  void repairRestoreEligible(rec.sceneId, rec.srcRev, request.signal)
    .then(result => {
      if (request.signal.aborted) return;
      state.value = result;
      rec.mtfcAdded = result.mtfc_added === true;
    })
    .catch(() => { /* Keep the light default while the record cannot be verified. */ })
    .finally(() => { if (!request.signal.aborted) checking.value = false; });
}, { immediate: true });

async function openConfirm() {
  if (!ready.value || busy.value) return;
  error.value = '';
  confirming.value = true;
  await nextTick();
  dialog.value?.showModal();
}

function closeConfirm() {
  if (busy.value) return;
  confirming.value = false;
  dialog.value?.close();
}

async function confirmRestore() {
  const rec = viewer.activeRec;
  if (!rec?.sceneId || !rec.srcRev || !ready.value || busy.value) return;
  busy.value = true;
  error.value = '';
  try {
    const result = await applyRepairRestore(rec.sceneId, rec.srcRev);
    if (result.mtfc_reverted) {
      const directory = rec.sceneDir || rec.lqPath;
      for (const card of viewer.recs) {
        if (card === rec || (directory && (card.sceneDir || card.lqPath) === directory)) card.mtfcAdded = false;
      }
      if (directory) refresh.discardRestoredMtfc(directory);
    }
    confirming.value = false;
    dialog.value?.close();
    state.value = { available: false, reason: '修复前本体已恢复' };
    let refreshed = false;
    try {
      refreshed = await viewer.refreshFineTunedPan(rec.id, {
        token: '', scene_id: result.scene_id, revision: result.revision,
        undo_available: false, version: null,
      });
    } catch { /* The body is already restored; a refresh failure only needs a reopen. */ }
    const restoreSummary = refreshed
      ? `已恢复现场，超分产物已归档为 ${result.archive}`
      : `已恢复现场；请重新打开该景刷新画面（归档：${result.archive}）`;
    viewer.showToast(restoreSummary);
    void refresh.refreshCards(undefined, summary => viewer.showToast(`${restoreSummary}；${summary}`)).catch(() => {
      viewer.showToast(`${restoreSummary}；影像列表刷新失败`);
    });
  } catch (err) {
    error.value = err instanceof Error ? err.message : String(err);
  } finally {
    busy.value = false;
  }
}
</script>

<template>
  <button type="button" class="outbtn restore-entry" :class="{ 'restore-ready': ready }"
    data-e2e="restore-repair" :disabled="!ready || checking || busy" :title="title" @click="openConfirm">
    <span v-if="ready" class="restore-icon" aria-hidden="true" v-html="rotateIcon"></span>
    恢复现场
  </button>
  <Teleport to="body">
    <dialog v-if="confirming" ref="dialog" class="restore-dialog" aria-labelledby="restore-title"
      @cancel.prevent="closeConfirm" @keydown.stop>
      <header class="restore-head">
        <h2 id="restore-title">恢复现场</h2>
        <button type="button" aria-label="关闭" :disabled="busy" @click="closeConfirm">×</button>
      </header>
      <p class="restore-copy">
        当前超分产物将归档为 <strong>{{ state?.archive }}</strong>，修复前本体将从
        <strong>{{ state?.backup }}</strong> 恢复为 <strong>{{ state?.body }}</strong>。
      </p>
      <p v-if="state?.mtfc_added" class="restore-copy">本次补写的 MTFC 标签也会随元数据一并撤回。</p>
      <p class="restore-warn">恢复后当前超分结果不再作为本体；归档文件保留在场景目录，可人工核对。</p>
      <p v-if="error" role="alert" class="restore-error">{{ error }}</p>
      <footer class="restore-actions">
        <button type="button" :disabled="busy" @click="closeConfirm">取消</button>
        <button type="button" class="restore-confirm" :disabled="busy" data-e2e="restore-confirm" @click="confirmRestore">
          {{ busy ? '正在恢复…' : '确认恢复' }}
        </button>
      </footer>
    </dialog>
  </Teleport>
</template>

<style scoped>
.restore-entry{white-space:nowrap}
.restore-entry.restore-ready{background:#e8f5ec;border-color:#a9d6b8;color:#1f6b45}
.restore-entry.restore-ready:hover:not(:disabled){background:#ddf0e4}
.restore-icon{display:inline-flex;width:16px;height:16px;flex:none}
.restore-icon :deep(svg){display:block;width:16px;height:16px}
.restore-dialog{width:min(540px,calc(100vw - 32px));box-sizing:border-box;padding:20px 22px 18px;border:1px solid #e0e9e2;border-radius:16px;background:#f8faf8;color:#183f39;box-shadow:0 8px 28px #183f3918}
.restore-dialog::backdrop{background:#102a2357}
.restore-head{display:flex;align-items:center;gap:16px;margin:0 0 12px}
.restore-head h2{margin:0;font-size:18px;letter-spacing:.03em}
.restore-head button{margin-left:auto;background:transparent;border:0;color:#183f39;cursor:pointer;font-size:24px;line-height:1;padding:2px 6px}
.restore-copy{margin:0 0 8px;font-size:14px;line-height:1.65;color:#3d554b}
.restore-copy strong{color:#183f39;font-weight:650;overflow-wrap:anywhere}
.restore-warn{margin:0 0 14px;padding:8px 10px;border-radius:8px;background:#eef5f0;color:#526961;font-size:12px;line-height:1.6}
.restore-error{margin:0 0 10px;color:#982f28;font-size:13px}
.restore-actions{display:flex;justify-content:flex-end;gap:10px;border-top:1px solid #e0e9e2;padding-top:12px}
.restore-actions button{border:1px solid #bfd3c9;border-radius:9px;padding:8px 12px;background:#edf5ef;color:#183f39;font:inherit;font-weight:650;cursor:pointer}
.restore-actions button:disabled{opacity:.45;cursor:default}
.restore-actions .restore-confirm{background:#168273;border-color:#168273;color:#fff;transition:transform var(--motion-hover,160ms) var(--ease-sr,ease-out)}
.restore-actions .restore-confirm:active:not(:disabled){transform:scale(.965);transition-duration:var(--motion-sr-press,100ms)}
@media(prefers-reduced-motion:reduce){.restore-actions .restore-confirm{transition:none}}
</style>
