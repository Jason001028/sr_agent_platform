import { apiUrl, type SceneResolveResult } from '../lib/api';
import { loadSrConfig } from '../lib/scene';
import { useViewerStore } from './viewer';
import type { CollectionResult, CollectionRow } from '../lib/api';
import { collectImportCards } from '../lib/viewerImport';

async function resolveHit(item: CollectionRow, signal?: AbortSignal) {
  const url = apiUrl(loadSrConfig(), '/api/scenes/' + encodeURIComponent(item.scene_id) + '/collection-card');
  const timeout = AbortSignal.timeout(20000);
  const response = await fetch(url, { signal: signal ? AbortSignal.any([signal, timeout]) : timeout });
  if (!response.ok) throw new Error('关联失败');
  const result = await response.json() as SceneResolveResult;
  const { row } = result;
  if (!row.W || !row.H || row.id !== item.scene_id) throw new Error('本体变化');
  return { ...result, row: { ...row, W: row.W, H: row.H } };
}

export async function associateHits(hits: CollectionRow[], signal: AbortSignal, progress: (n: number) => void) {
  const viewer = useViewerStore();
  let added = 0, failed = 0, unchanged = 0;
  for (const [index, hit] of hits.entries()) {
    if (signal.aborted) break;
    progress(index + 1);
    try {
      const seed = await resolveHit(hit, signal);
      if (signal.aborted) break;
      const { cards } = await collectImportCards([seed], signal);
      if (signal.aborted) break;
      if (!cards.length) { failed++; continue; }
      const count = viewer.appendAssociatedCards(cards);
      if (!count) unchanged++;
      added += count;
      const rec = viewer.recs.find(r => r.sceneId === hit.scene_id);
      if (rec && hit.landcover) {
        rec.collectionLabel = hit.landcover;
        rec.collectionReason = hit.reason;
      }
    } catch { if (signal.aborted) break; failed++; }
  }
  return `新增 ${added} 张关联卡片` + (unchanged ? ` · ${unchanged} 景无新增` : '') + (failed ? ` · ${failed} 景未能关联` : '');
}

export async function applyCollection(data: CollectionResult, current: () => boolean,
  report?: (message: string, updating: boolean, failed?: boolean) => void, signal?: AbortSignal) {
  const viewer = useViewerStore();
  let changed = 0, skipped = 0, failed = 0;
  if (data.source === 'remove_cards') {
    for (const sid of data.scene_ids) {
      const rec = viewer.recs.find(r => r.sceneId === sid);
      if (!rec || rec.maskRois?.length || viewer.drawMode || !current()) { skipped++; continue; }
      viewer.removeRec(rec.id);
      if (viewer.recs.includes(rec)) skipped++;
      else changed++;
    }
    const message = '已移除 ' + changed + ' 张，跳过 ' + skipped + ' 张';
    report?.(message, false, skipped > 0);
    return message;
  }
  for (const [index, item] of data.results.entries()) {
    if (!current()) break;
    report?.('正在关联 ' + (index + 1) + '/' + data.results.length + ' · 已追加 ' + changed + ' 景 · ' + item.name, true);
    if (viewer.recs.some(r => r.sceneId === item.scene_id)) { skipped++; continue; }
    try {
      const { row, resolved } = await resolveHit(item, signal);
      if (!current()) break;
      if (viewer.recs.some(r => r.sceneId === row.id || (r.sceneDir === resolved.dir && r.stageKind === 'input'))) {
        skipped++; continue;
      }
      const id = viewer.insertSceneCard({
        name: item.name, W: row.W, H: row.H, sceneId: row.id,
        lqPath: row.lq_path, sceneDir: resolved.dir, serverMaskPath: resolved.mask_path,
        stageKind: resolved.kind, stageSuffix: resolved.suffix, srcRev: row.srcRev ?? null,
      }, row, undefined, true);
      const rec = viewer.recs.find(r => r.id === id);
      if (rec && data.criterion) {
        rec.collectionLabel = item.landcover || data.criterion.match(/农田|耕地|水面|水域|河流|城市|山地|森林|云层|建筑|湖泊/)?.[0];
        rec.collectionReason = item.reason;
      }
      changed++;
    } catch { if (signal?.aborted) break; failed++; }
  }
  const message = (signal?.aborted ? '已停止，' : '') + '已追加 ' + changed + ' 景，跳过 ' + skipped + ' 景，失败 ' + failed + ' 景';
  report?.(message, false, failed > 0);
  return message;
}
