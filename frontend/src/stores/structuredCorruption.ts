import { computed, ref, shallowRef, watch } from 'vue';
import { defineStore } from 'pinia';
import { apiStructuredCorruption, apiStructuredResult, cancelStructuredCorruption } from '../lib/api';
import { loadSrConfig } from '../lib/scene';
import type { CorruptionOptions, CorruptionRequest, CorruptionResult } from '../lib/structuredCorruption';
import { useViewerStore } from './viewer';

export const useStructuredCorruption = defineStore('structuredCorruption', () => {
  const viewer = useViewerStore();
  const options = ref<CorruptionOptions>({
    sensitivity: 'standard', minLineLength: 12, minRectangleArea: 96, statisticsThreshold: 3,
  });
  const result = shallowRef<CorruptionResult | null>(null);
  const selected = ref<string | null>(null);
  const visible = ref(true);
  const open = ref(false);
  const scope = ref<'full' | 'visible'>('full');
  const busy = ref(false);
  const error = ref('');
  let run: AbortController | null = null;
  let resultImageId: number | null = null;

  const disabledReason = computed(() => {
    const rec = viewer.activeRec;
    if (!rec) return '请先打开 PAN 影像';
    if ((rec.tourIdentity && rec.tourIdentity.role !== 'pan') || (rec.stageKind && rec.stageKind !== 'input')
      || (!rec.stageKind && !rec.tourIdentity && !/(?:^|_)PAN\.(?:tiff?|jpg)$/i.test(rec.name))) return '请选择 PAN 本体';
    return !rec.sceneId || !rec.srcRev || !rec.W || !rec.H ? '请关联服务端可读取的 PAN 原始 TIFF' : '';
  });

  function cancel() {
    run?.abort();
    run = null;
    busy.value = false;
  }

  watch(() => [viewer.activeRec?.id, viewer.activeRec?.sceneId, viewer.activeRec?.srcRev], () => {
    cancel();
    error.value = '';
    result.value = null;
    selected.value = null;
    open.value = false;
  }, { flush: 'sync' });

  async function start() {
    const rec = viewer.activeRec;
    if (disabledReason.value || busy.value || !rec?.sceneId || !rec.srcRev) return;
    let roi: CorruptionRequest['roi'];
    if (scope.value === 'visible') {
      const pane = viewer.panes.find(p => p.rec?.id === rec.id);
      if (!pane || !rec.thumb) return;
      const { view, rect } = pane;
      const sx = rec.W / (rec.thumb.width * view.scale), sy = rec.H / (rec.thumb.height * view.scale);
      const x = Math.max(0, Math.floor(-view.ox*sx)), y = Math.max(0, Math.floor(-view.oy*sy));
      const w = Math.min(rec.W, Math.ceil((rect.w-view.ox)*sx))-x;
      const h = Math.min(rec.H, Math.ceil((rect.h-view.oy)*sy))-y;
      if (Math.max(w, h) > 2048 || Math.min(w, h) < 3) {
        error.value = '当前视野在 PAN 内的边长需为 3–2048 px，请调整视野';
        return;
      }
      roi = { x, y, w, h };
    }
    const cfg = loadSrConfig();
    const controller = new AbortController();
    run = controller;
    let pending: string | null = null;
    result.value = null;
    selected.value = null;
    error.value = '';
    busy.value = true;
    try {
      // Let the submit acknowledge its job ID so a scene switch can still cancel server-side.
      let response = await apiStructuredCorruption(cfg, {
        strategy: 'structured_corruption',
        image: { sceneId: rec.sceneId, sourceRevision: rec.srcRev, sourceWidth: rec.W, sourceHeight: rec.H },
        structuredOptions: { ...options.value },
        roi,
      }, roi ? controller.signal : undefined);
      while (response.status === 'running') {
        pending = response.id;
        if (controller.signal.aborted) break;
        await new Promise<void>(resolve => setTimeout(resolve, 650));
        if (controller.signal.aborted) break;
        response = await apiStructuredResult(cfg, pending, controller.signal);
      }
      if (controller.signal.aborted) return;
      if (response.status !== 'completed') throw new Error(response.detail || '检测已取消');
      resultImageId = rec.id;
      visible.value = true;
      result.value = response;
    } catch (cause) {
      if (!controller.signal.aborted) error.value = cause instanceof Error ? cause.message : String(cause);
    } finally {
      if (pending && controller.signal.aborted) void cancelStructuredCorruption(cfg, pending).catch(() => {});
      if (run === controller) {
        run = null;
        busy.value = false;
      }
    }
  }

  function regionsFor(rec: { id: number; sceneId?: string | null; srcRev?: string | null; W: number; H: number }) {
    const data = result.value;
    if (!visible.value || !viewer.overlayMasterVisible || !data || resultImageId !== rec.id
      || data.source.sceneId !== rec.sceneId || data.source.sourceRevision !== rec.srcRev
      || data.source.width !== rec.W || data.source.height !== rec.H) return [];
    return data.regions;
  }

  return { options, scope, result, selected, visible, open, busy, error, disabledReason, start, cancel, regionsFor };
});
