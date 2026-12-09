import { joinBase, type SrConfig } from './scene';
import type { Poly } from './maskgen';

export const MSS_WATER_VERSION = 'mss-ndwi.v3';

function waterUrl(cfg: SrConfig, sceneId: string) {
  return joinBase(cfg.apiBase, '/api/scenes/' + encodeURIComponent(sceneId) + '/mss-water');
}

function landUrl(cfg: SrConfig, sceneId: string) {
  return joinBase(cfg.apiBase, '/api/scenes/' + encodeURIComponent(sceneId) + '/mss-land');
}

export async function clipToPanLand(cfg: SrConfig, sceneId: string, sourceRevision: string,
                                    candidates: Poly[], adaptive: boolean, signal: AbortSignal) {
  const response = await fetch(landUrl(cfg, sceneId) + '/clip', {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, signal,
    body: JSON.stringify({ source_revision: sourceRevision, candidates, adaptive }),
  });
  if (!response.ok) throw new Error('仅修复地物不可用：陆地裁剪请求失败');
  const result = await response.json();
  if (result.status !== 'ready' || result.policy !== 'land-intersection-v1' || typeof result.land_revision !== 'string') {
    throw new Error('仅修复地物不可用：' + (result.detail || '缺少可信陆地约束'));
  }
  return result as { policy: string; land_revision: string; polygons: { candidate: number; points: Poly }[] };
}

export async function checkPanLand(cfg: SrConfig, sceneId: string, landRevision: string, signal: AbortSignal) {
  const response = await fetch(landUrl(cfg, sceneId) + '/' + encodeURIComponent(landRevision), { method: 'HEAD', signal });
  if (!response.ok) throw new Error('MSS 陆地约束已变更或不可用，请重新自动绘制');
}

export async function clipToPanWater(cfg: SrConfig, sceneId: string, sourceRevision: string,
                                    candidates: Poly[] | null, radius: number, adaptive: boolean, signal: AbortSignal) {
  const response = await fetch(waterUrl(cfg, sceneId) + '/clip', {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, signal,
    body: JSON.stringify({ source_revision: sourceRevision, candidates, radius, adaptive,
      ...(candidates === null ? { whole_scene: true } : {}) }),
  });
  if (!response.ok) throw new Error('仅修复水面不可用：水域裁剪请求失败');
  const result = await response.json();
  if (result.status !== 'ready' || result.policy !== 'water-intersection-v1') {
    throw new Error('仅修复水面不可用：' + (result.detail || '缺少已对齐的 PAN 水体掩码'));
  }
  return result as { policy: string; water_revision: string; validation_asset?: 'pan-water.tif' | 'water.tif';
    polygons: { candidate: number; points: Poly }[]; truncated?: boolean };
}

export async function checkPanWater(cfg: SrConfig, sceneId: string, waterRevision: string, signal: AbortSignal,
                                    asset: 'pan-water.tif' | 'water.tif' = 'pan-water.tif') {
  const response = await fetch(waterUrl(cfg, sceneId) + '/' + encodeURIComponent(waterRevision) + '/' + asset,
    { method: 'HEAD', signal });
  if (!response.ok) throw new Error('PAN 水体掩码已变更或不可用，请重新自动绘制');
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
    | { status: 'rpc_preview' | 'rpc_ready'; method: 'paired_rpc_nearest'; width: number; height: number; assumed_height_m: number; detail: string }
    | { status: 'aligned'; width: number; height: number; method: 'exact_embedded_geotiff_footprint' | 'gdal_affine_nearest' };
}

export function waterOverlayMatches(result: WaterReady, sceneId: string, rec: {
  sceneId: string | null; srcRev?: string | null; route: string | null; W: number; H: number;
}): boolean {
  const alignment = result.alignment;
  return result.version === MSS_WATER_VERSION && result.usage === 'viewer_preview_only'
    && (((alignment.status === 'rpc_preview' || alignment.status === 'rpc_ready') && alignment.method === 'paired_rpc_nearest')
      || (alignment.status === 'aligned' && ['exact_embedded_geotiff_footprint', 'gdal_affine_nearest'].includes(alignment.method)))
    && rec.sceneId === sceneId && rec.route === 'jpg' && !!rec.srcRev
    && rec.srcRev === result.sources.pan.preview_revision
    && rec.W === alignment.width && rec.H === alignment.height;
}
