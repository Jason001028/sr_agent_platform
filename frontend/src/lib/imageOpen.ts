import { applyPreviewResponsePlan, previewResponseBlob } from './previewPlan';
import type { PreviewSource } from './previewPlan';
import { joinBase, loadSrConfig } from './scene';
import { sourceFingerprint } from './local_preview';
import { LoadControl } from './loadControl';
import { isZeroLengthImageFile, zeroLengthImageMessage } from './imageFiles';
import { previewBlobs } from './api';
import { withRequestDeadline } from './signals';

const TILE_REQUEST_TIMEOUT_MS = 10_000;

export interface PreviewAsset {
  id: string; name: string; W: number; H: number; size: number; uploaded: boolean;
  sourceRev: string; serverPath: string | null;
  clientPath?:string;
  source?: PreviewSource;
  fingerprint: Awaited<ReturnType<typeof sourceFingerprint>>;
}
export interface PickerFile { id: string; name: string; size: number; received: number; state: string; asset?: PreviewAsset; error?: string; originalPath?:string }
export interface PickerState { state: string; files: PickerFile[]; error?:string }
const api = (path: string) => joinBase(loadSrConfig().apiBase,'/api/image-open'+path);
export class ImageOpenError extends Error {
  constructor(message: string, public status: number, public retryAfterMs?: number,
    public tileUnavailable = false) { super(message); }
}

function retryAfterMs(value: string | null) {
  if (!value) return undefined;
  const text = value.trim();
  const delay = /^\d+$/.test(text) ? Number(text) * 1000 : Date.parse(text) - Date.now();
  return Number.isFinite(delay) ? Math.max(0, delay) : undefined;
}
async function json<T>(path: string, init: RequestInit = {}): Promise<T> {
  const response = await fetch(api(path),init);
  if (!response.ok) {
    const body = await response.json().catch(()=>({detail:`HTTP ${response.status}`}));
    throw new ImageOpenError(body.detail ?? `HTTP ${response.status}`, response.status,
      retryAfterMs(response.headers.get('Retry-After')), response.headers.has('X-SR-Tile-Unavailable'));
  }
  return response.json();
}
const post = (value: unknown, signal?: AbortSignal): RequestInit => ({ method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(value),signal });
export interface TileSettings {
  workers: number; pending: number; cache: number; gdal: number; defaultWorkers: number;
}
export function tileSettings(options?: TileSettings) {
  return withRequestDeadline(TILE_REQUEST_TIMEOUT_MS, signal =>
    json<TileSettings>('/tile-settings', options ? { ...post(options, signal), method: 'PUT' } : { signal }));
}
export function createPreviewAsset(value: { experimentOutput?: boolean; path?: string; sceneId?: string; expectedSourceRev?: string;
  followMaskRevision?: boolean; fingerprint?: PreviewAsset['fingerprint'] }, signal?: AbortSignal) {
  return withRequestDeadline(TILE_REQUEST_TIMEOUT_MS, requestSignal =>
    json<PreviewAsset>('/assets', post(value, requestSignal)), signal);
}

export interface AssetTileInfo {
  width: number; height: number; tileSize: number; maxLevel: number; band_count: number;
  band: number; dtype: string; nodata: number | string | null; layout: 'strip' | 'tiled';
  compression: string; block_size: [number, number]; overviews: [number, number][];
  sourceVersion: string; rasterVersion: string; stretchVersion: string;
  displayProfiles?: boolean;
  photometric?: number | null;
  scale?: number; offset?: number; unit?: string;
  categorical?: boolean;
  cacheOnlyPreview?: boolean;
}

export interface AssetTileStats {
  min: number; max: number; p2: number; p98: number; total: number; hist: number[];
  bounds: [number, number]; state: string; rasterVersion: string;
}

export interface AssetTile {
  id: string; x: number; y: number; sourceWidth: number; sourceHeight: number;
  width: number; height: number; level: number; tileX: number; tileY: number; band: number;
  resampling: 'nearest' | 'area'; sourceVersion: string; rasterVersion: string; stretchVersion: string;
  displayKey?: string; requestedSampling?: 'nearest' | 'area';
  dnBytes: number; displayBytes: number; decodedBytes: number;
}

export function fetchAssetTileInfo(asset: PreviewAsset, signal?: AbortSignal, band = 1) {
  return withRequestDeadline(TILE_REQUEST_TIMEOUT_MS, requestSignal =>
    json<AssetTileInfo>(`/assets/${asset.id}/tiles?band=${band}`, { signal: requestSignal }), signal);
}

export function fetchAssetTileStats(asset: PreviewAsset, band: number, signal?: AbortSignal) {
  return json<AssetTileStats>(`/assets/${asset.id}/tiles/stats?band=${band}`, { signal });
}

const dnTypes = {
  '|u1': Uint8Array, '|i1': Int8Array, '<u2': Uint16Array, '<i2': Int16Array,
  '<u4': Uint32Array, '<i4': Int32Array, '<f4': Float32Array, '<f8': Float64Array,
};

export function fetchNativeDnWindow(asset: PreviewAsset, info: AssetTileInfo,
  x: number, y: number, width: number, height: number, signal: AbortSignal) {
  const query = new URLSearchParams({ x: String(x), y: String(y), width: String(width),
    height: String(height), band: String(info.band) });
  return withRequestDeadline(TILE_REQUEST_TIMEOUT_MS, async requestSignal => {
    const response = await fetch(api(`/assets/${asset.id}/raw-window?${query}`), { signal: requestSignal });
    if (!response.ok) throw new ImageOpenError('读取原生 DN 窗口失败', response.status);
    const header = JSON.parse(response.headers.get('X-SR-Raster-Window') ?? 'null');
    const data = await response.arrayBuffer();
    const TypedArray = header && dnTypes[header.dtype as keyof typeof dnTypes];
    if (!header || !TypedArray || header.x !== x || header.y !== y || header.width !== width
      || header.height !== height || header.band !== info.band || header.sourceVersion !== info.sourceVersion
      || header.rasterVersion !== info.rasterVersion || header.dnBytes !== data.byteLength
      || data.byteLength !== width * height * TypedArray.BYTES_PER_ELEMENT) {
      throw new Error('原生 DN 窗口的版本、类型或尺寸不一致');
    }
    return new TypedArray(data);
  }, signal);
}

export async function fetchAssetTile(asset: PreviewAsset, level: number, tileX: number,
  tileY: number, signal?: AbortSignal, band = 1, display?: string, sampling?: 'nearest' | 'area',
  stretchVersion?: string, prefetch = false, onHeaders?: () => void) {
  const query = new URLSearchParams({ band: String(band) });
  if (display) query.set('display', display);
  if (sampling) query.set('sampling', sampling);
  if (stretchVersion) query.set('stretchVersion', stretchVersion);
  return withRequestDeadline(TILE_REQUEST_TIMEOUT_MS, async requestSignal => {
    const options: RequestInit = { signal: requestSignal };
    if (prefetch) options.headers = { 'X-SR-Tile-Priority': 'prefetch' };
    const response = await fetch(api(`/assets/${asset.id}/tiles/${level}/${tileX}/${tileY}?${query}`), options);
    if (!response.ok) {
      const body = await response.json().catch(() => ({}));
      throw new ImageOpenError(body.detail ?? `HTTP ${response.status}`, response.status,
        retryAfterMs(response.headers.get('Retry-After')), response.headers.has('X-SR-Tile-Unavailable'));
    }
    const header = response.headers.get('X-SR-Tile');
    if (!header) throw new ImageOpenError('Missing tile metadata', response.status);
    onHeaders?.();
    return { tile: JSON.parse(header) as AssetTile, blob: await response.blob() };
  }, signal);
}
export async function createPickerSession() {
  const value = await json<{token:string;chunkBytes:number}>('/tickets',{method:'POST'});
  if (!/^[a-f0-9]{64}$/.test(value.token)) throw new Error('服务端尚未支持影像路径组件，请更新后端');
  const callback = new URL(api(`/tickets/${value.token}/selection`),location.href).href;
  const payload=btoa(String.fromCharCode(...new TextEncoder().encode(callback))).replace(/\+/g,'-').replace(/\//g,'_').replace(/=+$/,'');
  return {...value,uri:`sr-explorer://pick/${payload}`};
}
export const pickerState = (token: string, state: 'paused'|'running'|'cancelled') => json<PickerState>(`/tickets/${token}/state`,post({state}));
export async function waitPicker(token: string, control: LoadControl, progress: (value: PickerState)=>void, ready: (asset:PreviewAsset)=>Promise<void>) {
  const displayed = new Set<string>();
  const failures=new Map<string,string>();
  let updates=Promise.resolve();
  const off=control.subscribe(()=>{ updates=updates.then(()=>pickerState(token,control.signal.aborted?'cancelled':control.paused?'paused':'running')).then(()=>{},()=>{}); });
  try {
    for (;;) {
      await control.checkpoint('等待组件选择／上传影像');
      const value=await control.wait(json<PickerState>(`/tickets/${token}?seen=${[...displayed].join(',')}`,{signal:control.signal}));
      progress(value);
      if(value.state==='cancelled')return;
      for(const file of value.files) {
        if(file.state==='error')failures.set(file.id,`${file.name}：${file.error??'上传失败'}`);
        if(file.asset&&!displayed.has(file.asset.id)){
          displayed.add(file.asset.id);
          try{await ready({...file.asset,clientPath:file.originalPath});}
          catch(error){if(control.signal.aborted||(error as Error)?.name==='AbortError')throw error;failures.set(file.id,`${file.name}：${error instanceof Error?error.message:String(error)}`);}
        }
      }
      if(value.state==='error')throw new Error([...failures.values()].join('；')||value.error||'本地组件选择或上传失败');
      if(value.files.length&&value.files.every(file=>['ready','error'].includes(file.state))){
        if(failures.size)throw new Error([...failures.values()].join('；'));return;
      }
      await control.wait(new Promise(resolve=>setTimeout(resolve,500)));
    }
  } finally { off();void pickerState(token,'cancelled').catch(()=>{}); }
}
export async function uploadPreviewFile(file: File, control: LoadControl, progress:(fraction:number)=>void) {
  if (isZeroLengthImageFile(file)) throw new Error(zeroLengthImageMessage([file.name]));
  await control.checkpoint('准备服务端 JPG（上传影像）');
  let fingerprint: Awaited<ReturnType<typeof sourceFingerprint>>;
  try {
    fingerprint = await control.wait(sourceFingerprint(file));
  } catch (error) {
    if (control.signal.aborted || (error as Error)?.name === 'AbortError') throw error;
    throw new Error(`无法读取文件「${file.name}」：文件可能已被移动或删除，请刷新资源管理器后重试。`);
  }
  const session=await control.wait(createPickerSession());
  try {
    let value=await control.wait(json<PickerState>(`/tickets/${session.token}/selection`,post({files:[{name:file.name,size:file.size,fingerprint}]},control.signal)));
    const entry=value.files[0];
    if(!entry)throw new Error('上传会话无效');
    for(let offset=0;offset<file.size;) {
      await control.checkpoint(`上传影像至服务端 ${Math.floor(offset/file.size*100)}%`);
      const chunk=file.slice(offset,Math.min(file.size,offset+4*1024*1024));
      value=await control.wait(json<PickerState>(`/tickets/${session.token}/files/${entry.id}/chunks?offset=${offset}`,{
        method:'PUT',body:chunk,signal:control.signal,headers:{'Content-Type':'application/octet-stream'},
      }));
      offset+=chunk.size;progress(offset/file.size);
    }
    const result=value.files[0];
    if(!result?.asset)throw new Error(result?.error??'服务端未接收完整影像');
    return result.asset;
  } finally { void pickerState(session.token,'cancelled').catch(()=>{}); }
}
const assetPreviewTags = new WeakMap<Blob, string>();

export async function fetchPreviewAsset(asset: PreviewAsset, div: number, signal?: AbortSignal,
  onPhase?:(text:string)=>void, cacheOnly = false) {
  const statusAbort=new AbortController();let finished=false,downloading=false;
  let timer:ReturnType<typeof setTimeout>|undefined;
  const started=Date.now();
  const stop=()=>{finished=true;clearTimeout(timer);statusAbort.abort();};
  const poll=async()=>{
    try {
      const status=await json<{state:string}>(`/assets/${asset.id}/preview-status?div=${div}&progress_only=true`,{signal:statusAbort.signal});
      if(!finished&&!downloading){
        const phase=status.state==='queued'?'服务端预览正在排队':status.state==='running'?'服务端正在采样并生成 JPG':'正在核对服务端 JPG 缓存';
        onPhase?.(`${phase} · 已等待 ${Math.floor((Date.now()-started)/1000)} 秒`);
      }
    }catch{/* Advisory status never starts a second preview or hides its error. */}
    if(!finished&&!downloading)timer=setTimeout(()=>{void poll();},1500);
  };
  signal?.addEventListener('abort',stop,{once:true});
  if(signal?.aborted)stop();
  if(onPhase&&!finished){onPhase('正在核对服务端 JPG 缓存…');timer=setTimeout(()=>{void poll();},800);}
  try {
    const url = api(`/assets/${asset.id}/preview?div=${div}`);
    const key = `asset|${url}|${asset.sourceRev}`;
    const cached = previewBlobs.get(key);
    const etag = cached && assetPreviewTags.get(cached);
    const response = await fetch(cacheOnly ? url + '&cache_only=true' : url, etag
      ? { signal, cache: 'no-store', headers: { 'If-None-Match': etag } }
      : { signal });
    if (response.status === 304 && cached && etag) {
      return { blob: applyPreviewResponsePlan(cached, response.headers),
        width: Number(response.headers.get('X-SR-Preview-W')), height: Number(response.headers.get('X-SR-Preview-H')) };
    }
    if(!response.ok){const body=await response.json().catch(()=>({detail:`HTTP ${response.status}`}));throw new ImageOpenError(body.detail??'服务端 JPG 生成失败',response.status);}
    downloading=true;clearTimeout(timer);statusAbort.abort();onPhase?.('正在下载服务端 JPG…');
    const blob=await previewResponseBlob(response);
    const validator = response.headers.get('ETag');
    if (validator) {
      assetPreviewTags.set(blob, validator);
      previewBlobs.set(key, blob);
    }
    return {blob,width:Number(response.headers.get('X-SR-Preview-W')),height:Number(response.headers.get('X-SR-Preview-H'))};
  }finally{stop();signal?.removeEventListener('abort',stop);}
}
