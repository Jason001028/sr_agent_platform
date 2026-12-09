import { joinBase, type SrConfig } from './scene';
import type { Poly } from './maskgen';

export const MSS_WATER_VERSION = 'mss-ndwi.v3';

function waterUrl(cfg: SrConfig, sceneId: string) {
  return joinBase(cfg.apiBase, '/api/scenes/' + encodeURIComponent(sceneId) + '/mss-water');
}

export async function clipToPanWater(cfg: SrConfig, sceneId: string, sourceRevision: string,
                                    candidates: Poly[], radius: number, adaptive: boolean, signal: AbortSignal) {
  const response = await fetch(waterUrl(cfg, sceneId) + '/clip', {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, signal,
    body: JSON.stringify({ source_revision: sourceRevision, candidates, radius, adaptive }),
  });
  if (!response.ok) throw new Error('仅修复水面不可用：水域裁剪请求失败');
  const result = await response.json();
  if (result.status !== 'ready' || result.policy !== 'water-intersection-v1') {
    throw new Error('仅修复水面不可用：' + (result.detail || '缺少已对齐的 PAN 水体掩膜'));
  }
  return result as { policy: string; water_revision: string; polygons: { candidate: number; points: Poly }[] };
}

export async function checkPanWater(cfg: SrConfig, sceneId: string, waterRevision: string, signal: AbortSignal) {
  const response = await fetch(waterUrl(cfg, sceneId) + '/' + encodeURIComponent(waterRevision) + '/pan-water.tif',
    { method: 'HEAD', signal });
  if (!response.ok) throw new Error('PAN 水体掩膜已变更或不可用，请重新自动绘制');
}

export interface WaterReady {
  status: 'ready';
  version: typeof MSS_WATER_VERSION;
  usage: 'viewer_preview_only';
  id: string;
  profile: { threshold: number };
  sources: { pan: { preview_revision: string } };
  assets?: string[];
  alignment: { status: 'unaligned'; detail: string }
    | { status: 'aligned'; width: number; height: number; method: 'exact_embedded_geotiff_footprint' | 'gdal_affine_nearest' };
}

export function waterOverlayMatches(result: WaterReady, sceneId: string, rec: {
  sceneId: string | null; srcRev?: string | null; route: string | null; W: number; H: number;
}): boolean {
  return result.version === MSS_WATER_VERSION && result.usage === 'viewer_preview_only' && result.alignment.status === 'aligned'
    && ['exact_embedded_geotiff_footprint', 'gdal_affine_nearest'].includes(result.alignment.method)
    && rec.sceneId === sceneId && rec.route === 'jpg' && !!rec.srcRev
    && rec.srcRev === result.sources.pan.preview_revision
    && rec.W === result.alignment.width && rec.H === result.alignment.height;
}
