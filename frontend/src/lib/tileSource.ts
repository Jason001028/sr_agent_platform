import { fetchAssetTile, fetchAssetTileInfo, fetchNativeDnWindow, ImageOpenError } from './imageOpen';
import type { AssetTile, AssetTileInfo, PreviewAsset } from './imageOpen';
import type { DisplayStretch } from './histogramStretch';
import { throwIfAborted } from './signals';

export const TILE_OVERVIEW_EDGE = 3200;
const STRIP_OVERVIEW_BYTES = 12 * 1024 ** 2;

export function bootstrapTileLevel(info: AssetTileInfo) {
  const whole = Math.max(0, Math.ceil(Math.log2(Math.max(info.width, info.height) / info.tileSize)));
  const alignedOverview = info.overviews.some(([width, height]) => {
    const level = Math.round(Math.log2(Math.max(info.width / width, info.height / height)));
    return level > 0 && level <= whole && Math.ceil(info.width / 2 ** level) === width
      && Math.ceil(info.height / 2 ** level) === height;
  });
  // The first frame only needs one sample per two TIFF blocks on each axis.
  // The viewport scheduler supplies the normal display LOD once it is visible.
  const sparse = info.layout === 'tiled' && !alignedOverview
    ? Math.ceil(Math.log2(Math.max(...info.block_size))) + 1 : 0;
  let level = Math.min(info.maxLevel, Math.max(whole, sparse));
  if (info.layout === 'strip' && !alignedOverview) {
    const bytesPerPixel = (Number(/\d+$/.exec(info.dtype)?.[0]) || 16) / 8 * info.band_count;
    while (level < info.maxLevel && info.width * bytesPerPixel * Math.ceil(info.height / 2 ** level) > STRIP_OVERVIEW_BYTES) level++;
  }
  return level;
}

export interface TileSource {
  asset: PreviewAsset;
  info: AssetTileInfo;
  key: string;
  display?: string;
  sampling?: 'nearest' | 'area';
  baseKey?: string;
}

export function tileDisplayKey(stretch?: DisplayStretch) {
  if (!stretch?.custom) return stretch?.mode ?? 'equal';
  const values = [stretch.low, stretch.high, ...(stretch.curve ?? []).flatMap(p => [p.x, p.y])];
  const encoded = values.map(v => (v || 0).toExponential(11));
  return Number(encoded[1]) > Number(encoded[0]) ? `window:${encoded.join(':')}` : 'linear';
}

export function withTileDisplay(source: TileSource, display: string): TileSource {
  if (!source.info.displayProfiles || (display === 'equal' && source.sampling !== 'area')) return source;
  const baseKey = source.baseKey ?? source.key;
  return { ...source, baseKey, display, key: JSON.stringify([baseKey, display, source.sampling ?? 'nearest']) };
}

export async function openTileSource(asset: PreviewAsset, signal?: AbortSignal): Promise<TileSource | null> {
  try {
    const info = await fetchAssetTileInfo(asset, signal);
    if (info.band_count !== 1 || info.tileSize !== 512 || !info.rasterVersion) return null;
    if (info.sourceVersion !== asset.sourceRev || info.width !== asset.W || info.height !== asset.H) {
      throw new ImageOpenError('影像窗口的源版本或尺寸已变化，请重新打开影像', 409);
    }
    return { asset, info, key: JSON.stringify([
      asset.source?.identity ?? asset.id, info.rasterVersion, info.band, info.stretchVersion,
    ]) };
  } catch (error) {
    if (!signal?.aborted && unavailableTiles(error)) return null;
    throw error;
  }
}

export function unavailableTiles(error: unknown): boolean {
  return error instanceof SyntaxError || (error instanceof ImageOpenError
    && (error.tileUnavailable || [404, 405, 415, 422, 501].includes(error.status)));
}

export function retryableTileRead(error: unknown): boolean {
  return (error instanceof Error && error.name === 'TimeoutError')
    || (error instanceof ImageOpenError && error.status === 503 && !error.tileUnavailable);
}

export function overviewDiv(width: number, height: number, requested: number) {
  const required = Math.max(width, height) / TILE_OVERVIEW_EDGE;
  return Math.min(32, Math.max(requested, 2 ** Math.ceil(Math.log2(required))));
}

let maxTileDecodes = 4;
export const tileDecodeLimit = () => maxTileDecodes;
export function setTileDecodeLimit(limit: number) {
  if (![4, 6, 8].includes(limit)) return;
  maxTileDecodes = limit;
  while (decoding < limit && decodeQueue.size) decodeQueue.values().next().value?.();
}
let decoding = 0;
const decodeQueue = new Set<() => void>();

/** Abort retires the consumer immediately. Native decodes keep their own bounded slot. */
export async function decodeTileBitmap(blob: Blob, signal: AbortSignal): Promise<ImageBitmap> {
  throwIfAborted(signal);
  return new Promise((resolve, reject) => {
    const abort = () => {
      decodeQueue.delete(start);
      reject(signal.reason ?? new DOMException('The operation was aborted.', 'AbortError'));
    };
    const start = () => {
      decodeQueue.delete(start);
      decoding++;
      void Promise.resolve().then(() => {
        throwIfAborted(signal);
        return createImageBitmap(blob);
      }).then(bitmap => {
        if (signal.aborted) bitmap.close();
        else resolve(bitmap);
      }, reject).finally(() => {
        signal.removeEventListener('abort', abort);
        decoding--;
        if (decoding < maxTileDecodes) decodeQueue.values().next().value?.();
      });
    };
    signal.addEventListener('abort', abort, { once: true });
    if (decoding < maxTileDecodes) start();
    else decodeQueue.add(start);
  });
}

export async function loadTile(source: TileSource, level: number, x: number, y: number, signal: AbortSignal,
  prefetch = false, onHeaders?: () => void) {
  const { tile, blob } = await fetchAssetTile(source.asset, level, x, y, signal, source.info.band,
    source.info.displayProfiles ? (source.display ?? 'equal') : undefined,
    source.sampling, source.info.displayProfiles ? source.info.stretchVersion : undefined, prefetch, onHeaders);
  const { info } = source;
  const step = 2 ** level, span = info.tileSize * step;
  const w = Math.min(span, info.width - x * span), h = Math.min(span, info.height - y * span);
  if (tile.rasterVersion !== info.rasterVersion || tile.sourceVersion !== info.sourceVersion
    || tile.stretchVersion !== info.stretchVersion || tile.band !== info.band
    || (info.displayProfiles && (tile.displayKey !== (source.display ?? 'equal')
      || tile.requestedSampling !== (source.sampling ?? 'nearest')
      || tile.resampling !== (source.sampling === 'area' && !info.categorical && source.display !== 'binary'
        && (level === 1 || level === 2) ? 'area' : 'nearest')))
    || tile.level !== level || tile.tileX !== x || tile.tileY !== y
    || tile.x !== x * span || tile.y !== y * span || tile.sourceWidth !== w || tile.sourceHeight !== h
    || tile.width !== Math.ceil(w / step) || tile.height !== Math.ceil(h / step)) {
    throw new Error('Tile source or geometry changed');
  }
  throwIfAborted(signal);
  const bitmap = await decodeTileBitmap(blob, signal);
  if (signal.aborted || bitmap.width !== tile.width || bitmap.height !== tile.height) {
    bitmap.close();
    throwIfAborted(signal);
    throw new Error('Tile bitmap dimensions changed');
  }
  return { tile, bitmap };
}

export interface DecodedTile {
  tile: AssetTile;
  bitmap: ImageBitmap;
}

/** Assemble a source window from bounded reads. Alignment follows the native tile grid. */
export async function readNativeDnWindow(source: TileSource, x: number, y: number,
  width: number, height: number, signal: AbortSignal) {
  throwIfAborted(signal);
  const dn = new Float64Array(width * height);
  const size = source.info.tileSize;
  const windows: [number, number, number, number][] = [];
  for (let top = y; top < y + height;) {
    const bottom = Math.min(y + height, (Math.floor(top / size) + 1) * size);
    for (let left = x; left < x + width;) {
      const right = Math.min(x + width, (Math.floor(left / size) + 1) * size);
      windows.push([left, top, right - left, bottom - top]);
      left = right;
    }
    top = bottom;
  }
  let next = 0;
  const reads = new AbortController();
  const abort = () => reads.abort(signal.reason);
  signal.addEventListener('abort', abort, { once: true });
  try {
    const workers = Array.from({ length: Math.min(4, windows.length) }, async () => {
      while (next < windows.length) {
        throwIfAborted(reads.signal);
        const [left, top, w, h] = windows[next++];
        const values = await fetchNativeDnWindow(source.asset, source.info, left, top, w, h, reads.signal);
        for (let row = 0; row < h; row++) {
          dn.set(values.subarray(row * w, (row + 1) * w), (top - y + row) * width + left - x);
        }
      }
    });
    await Promise.all(workers);
    return dn;
  } finally {
    reads.abort();
    signal.removeEventListener('abort', abort);
  }
}
