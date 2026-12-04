import { rasterTransform, tileLevel } from './viewMath';
import type { PaneRect, ViewState } from './viewMath';
import { loadTile } from './tileSource';
import type { DecodedTile, TileSource } from './tileSource';
import { ImageOpenError } from './imageOpen';

const WARM_IDLE_MS = 150;
const L0_LEADING_DEPTH = 6;
const L0_RENDER_AHEAD_DEPTH = 3;
const VISIBLE = 1;
const IDLE_PREFETCH = 2;

export interface TilePane {
  source: TileSource;
  rect: PaneRect;
  view: ViewState;
  tw: number;
  th: number;
  hasOverview?: boolean;
  hasJpegFallback?: boolean;
}

interface TileRequest {
  key: string;
  source: TileSource;
  level: number;
  x: number;
  y: number;
  priority: number;
  fade: number;
}

export interface CachedTile extends DecodedTile {
  key: string;
  sourceKey: string;
  ready: number;
  fade: number;
}

export function tileRequests(pane: TilePane, dpr: number, previous?: number, direction = { x: 0, y: 0 },
  maxVisible = 96) {
  const { source, rect, view } = pane;
  const { width, height, maxLevel, tileSize } = source.info;
  const scale = rasterTransform(view, pane.tw, pane.th, width, height, rect.w, rect.h, dpr);
  let level = tileLevel(Math.max(scale.x, scale.y) * dpr, maxLevel, previous);
  const left = -scale.ox / scale.x, top = -scale.oy / scale.y;
  const right = left + rect.w / scale.x, bottom = top + rect.h / scale.y;
  if (right <= 0 || bottom <= 0 || left >= width || top >= height || !rect.w || !rect.h) {
    return { level, requests: [] };
  }
  const bounds = (span: number) => ({
    x0: Math.max(0, Math.floor(left / span)), y0: Math.max(0, Math.floor(top / span)),
    x1: Math.ceil(Math.min(right, width) / span) - 1, y1: Math.ceil(Math.min(bottom, height) / span) - 1,
  });
  let span = tileSize * 2 ** level;
  let { x0, x1, y0, y1 } = bounds(span);
  while ((x1 - x0 + 1) * (y1 - y0 + 1) > maxVisible && level < maxLevel) {
    level++;
    span *= 2;
    ({ x0, x1, y0, y1 } = bounds(span));
  }
  const cx = (Math.max(left, 0) + Math.min(right, width)) / (2 * span);
  const cy = (Math.max(top, 0) + Math.min(bottom, height)) / (2 * span);
  const requests: TileRequest[] = [];
  const fade = previous !== undefined && previous !== level ? 200 : direction.x || direction.y ? 120 : 160;
  const ring = level === 0 ? 1 : 0;
  const extraDepth = ring ? L0_LEADING_DEPTH - ring : 0;
  const horizontal = Math.abs(direction.x) >= Math.abs(direction.y);
  const leadX = horizontal ? Math.sign(direction.x) * extraDepth : 0;
  const leadY = horizontal ? 0 : Math.sign(direction.y) * extraDepth;
  const warmLeft = Math.max(0, x0 - ring + Math.min(0, leadX));
  const warmTop = Math.max(0, y0 - ring + Math.min(0, leadY));
  const warmRight = Math.min(Math.ceil(width / span) - 1, x1 + ring + Math.max(0, leadX));
  const warmBottom = Math.min(Math.ceil(height / span) - 1, y1 + ring + Math.max(0, leadY));
  for (let y = warmTop; y <= warmBottom; y++) {
    for (let x = warmLeft; x <= warmRight; x++) {
      const sideX = x < x0 ? -1 : Number(x > x1);
      const sideY = y < y0 ? -1 : Number(y > y1);
      const visible = !sideX && !sideY;
      const outer = x < x0 - ring || x > x1 + ring || y < y0 - ring || y > y1 + ring;
      if (outer && sideX && sideY) continue;
      const leadingDepth = !sideY && sideX * leadX > 0 ? Math.max(x0 - x, x - x1)
        : !sideX && sideY * leadY > 0 ? Math.max(y0 - y, y - y1) : 0;
      const renderAhead = leadingDepth > 0 && leadingDepth <= L0_RENDER_AHEAD_DEPTH;
      const ahead = sideX * direction.x > 0 || sideY * direction.y > 0;
      const distance = visible ? Math.hypot(x + .5 - cx, y + .5 - cy) : Math.hypot(
        Math.max(0, left / span - x - .5, x + .5 - right / span),
        Math.max(0, top / span - y - .5, y + .5 - bottom / span),
      );
      const tier = visible ? 0 : renderAhead ? VISIBLE : outer ? 7 : sideX && sideY ? (ahead ? 5 : 6)
        : ahead ? IDLE_PREFETCH : sideX ? 3 : 4;
      const proximity = distance / (1 + distance);
      const priority = tier + (tier === IDLE_PREFETCH
        ? .65 * (1 - Math.abs(sideX * direction.x + sideY * direction.y) / (Math.abs(direction.x) + Math.abs(direction.y)))
          + .35 * proximity
        : proximity);
      requests.push({ key: `${source.key}/${level}/${x}/${y}`, source, level, x, y, priority, fade });
    }
  }
  return { level, requests };
}

export class TileScheduler {
  readonly cache = new Map<string, CachedTile>();
  bytes = 0;
  peakBytes = 0;
  private demand = new Map<string, TileRequest>();
  private pending = new Map<string, { controller: AbortController; prefetch: boolean; hasHeaders: boolean }>();
  private failed = new Set<string>();
  private sources = new Set<string>();
  private protected = new Set<string>();
  private disposed = false;
  private warmAt = 0;
  private warmTimer: ReturnType<typeof setTimeout> | undefined;
  private retryTimers = new Map<string, ReturnType<typeof setTimeout>>();
  private retries = new Map<string, number>();

  constructor(private frame: () => void, private budget = 128 * 1024 ** 2,
    private concurrency = 6, private read = loadTile, private onFailure?: (source: TileSource) => void) {}

  hasVisibleWork(sourceKey: string) {
    return [...this.demand.values()].some(({ key, source, priority }) => source.key === sourceKey && priority < VISIBLE
      && !this.cache.has(key) && (!this.failed.has(key) || this.retryTimers.has(key)));
  }

  update(requests: TileRequest[], sources: TileSource[], protectedKeys: Set<string>, viewportChanged = false) {
    const next = new Map<string, TileRequest>();
    for (const request of requests) {
      if ((next.get(request.key)?.priority ?? Infinity) > request.priority) next.set(request.key, request);
    }
    const activeSources = new Set(sources.map(source => source.key));
    if (activeSources.size !== this.sources.size || [...activeSources].some(key => !this.sources.has(key))) {
      this.sources = activeSources;
      for (const [key, value] of this.cache) if (!activeSources.has(value.sourceKey)) this.release(key, value);
    }
    if (viewportChanged || [...next].some(([key, request]) => request.priority < VISIBLE
      && (this.demand.get(key)?.priority ?? Infinity) >= VISIBLE)) {
      this.resetWarmup();
    }
    for (const [key, request] of next) {
      if (request.priority < VISIBLE && (this.demand.get(key)?.priority ?? 0) >= VISIBLE && !this.retryTimers.has(key)) {
        this.failed.delete(key);
        this.retries.delete(key);
      }
    }
    this.demand = next;
    this.protected = protectedKeys;
    for (const [key, work] of this.pending) {
      const request = next.get(key);
      if (!request || (request.priority < VISIBLE && work.prefetch && !work.hasHeaders)) work.controller.abort();
    }
    for (const key of this.failed) if (!next.has(key)) this.failed.delete(key);
    for (const [key, timer] of this.retryTimers) {
      if (!next.has(key)) {
        clearTimeout(timer);
        this.retryTimers.delete(key);
      }
    }
    for (const key of this.retries.keys()) if (!next.has(key)) this.retries.delete(key);
    this.trim();
    this.pump();
  }

  touch(entry: CachedTile) {
    this.cache.delete(entry.key);
    this.cache.set(entry.key, entry);
  }

  private release(key: string, entry: CachedTile) {
    this.cache.delete(key);
    this.bytes -= entry.bitmap.width * entry.bitmap.height * 4;
    entry.bitmap.close();
  }

  private trim() {
    if (this.bytes <= this.budget) return;
    for (const entry of this.evictable(0)) {
      if (this.bytes <= this.budget) break;
      this.release(entry.key, entry);
    }
  }

  private evictable(priorityFloor: number) {
    return [...this.cache.values()].filter(entry => {
      const priority = this.demand.get(entry.key)?.priority ?? Infinity;
      return !this.protected.has(entry.key) && priority >= VISIBLE && priority > priorityFloor;
    })
      .sort((a, b) => (this.demand.get(b.key)?.priority ?? Number.MAX_VALUE)
        - (this.demand.get(a.key)?.priority ?? Number.MAX_VALUE));
  }

  private warmRoom(request: TileRequest, bytes: number, evict = false) {
    if (this.bytes + bytes <= this.budget) return true;
    const entries = this.evictable(request.priority);
    let available = this.budget - this.bytes;
    const victims: CachedTile[] = [];
    for (const entry of entries) {
      available += entry.bitmap.width * entry.bitmap.height * 4;
      victims.push(entry);
      if (available < bytes) continue;
      if (evict) for (const victim of victims) this.release(victim.key, victim);
      return true;
    }
    return false;
  }

  private resetWarmup() {
    clearTimeout(this.warmTimer);
    this.warmTimer = undefined;
    this.warmAt = 0;
  }

  private pump() {
    if (this.disposed) return;
    const missing = [...this.demand.values()].filter(request => !this.cache.has(request.key));
    const visible = missing.filter(request => request.priority < VISIBLE);
    const available = (request: TileRequest) => !this.pending.has(request.key) && !this.failed.has(request.key);
    if (visible.length) {
      this.resetWarmup();
      const slots = this.concurrency - this.pending.size;
      if (!slots) return;
      const work = visible.filter(available)
        .sort((a, b) => Number(a.level !== 0) - Number(b.level !== 0) || a.priority - b.priority);
      for (const request of work.slice(0, slots)) this.start(request, false);
      return;
    }
    if (this.pending.size >= this.concurrency || [...this.pending.values()].some(task => task.prefetch)) return;
    const next = missing.filter(available).sort((a, b) => a.priority - b.priority).find(request => {
      const { source: { info }, x, y, level } = request;
      const step = 2 ** level, span = info.tileSize * step;
      const w = Math.ceil(Math.min(span, info.width - x * span) / step);
      const h = Math.ceil(Math.min(span, info.height - y * span) / step);
      return this.warmRoom(request, w * h * 4);
    });
    if (!next) return;
    // Decode the leading strip as soon as the visible layer is ready. Its
    // bitmaps are drawn when they enter the viewport, using the same cache.
    if (next.priority < IDLE_PREFETCH) {
      this.start(next, true);
      return;
    }
    const now = performance.now();
    this.warmAt ||= now + WARM_IDLE_MS;
    if (now < this.warmAt) {
      this.warmTimer ??= setTimeout(() => {
        this.warmTimer = undefined;
        this.pump();
      }, Math.ceil(this.warmAt - now));
      return;
    }
    this.start(next, true);
  }

  private start(request: TileRequest, prefetch: boolean) {
    const { key, source, level, x, y } = request;
    const controller = new AbortController();
    const work = { controller, prefetch, hasHeaders: false };
    this.pending.set(key, work);
    void this.read(source, level, x, y, controller.signal, prefetch, () => { work.hasHeaders = true; }).then(decoded => {
      const current = this.demand.get(key);
      const bytes = decoded.bitmap.width * decoded.bitmap.height * 4;
      if (controller.signal.aborted || !current || !this.sources.has(source.key)
        || (current.priority >= VISIBLE && !this.warmRoom(current, bytes, true))) {
        decoded.bitmap.close();
        return;
      }
      this.bytes += bytes;
      this.retries.delete(key);
      this.cache.set(key, { ...decoded, key, sourceKey: source.key, ready: performance.now(),
        fade: !prefetch && current.priority < VISIBLE ? current.fade : 0 });
      this.trim();
      this.peakBytes = Math.max(this.peakBytes, this.bytes);
      this.frame();
    }).catch(error => {
      if (controller.signal.aborted) return;
      this.failed.add(key);
      if ((this.demand.get(key)?.priority ?? Infinity) >= VISIBLE) return;
      if (this.onFailure && error instanceof ImageOpenError && [403, 404, 409, 410].includes(error.status)) {
        this.onFailure(source);
      }
      this.retryVisible(key, error);
      this.frame();
    }).finally(() => {
      this.pending.delete(key);
      this.pump();
    });
  }

  private retryVisible(key: string, error: unknown) {
    const attempts = this.retries.get(key) ?? 0;
    const overloaded = error instanceof ImageOpenError && error.status === 503;
    if (attempts >= (overloaded ? 4 : 1)) return;
    const delay = overloaded ? Math.max(error.retryAfterMs ?? 0, 1000 * 2 ** attempts) : 700;
    if (delay > 2_147_483_647) return;
    this.retries.set(key, attempts + 1);
    this.retryTimers.set(key, setTimeout(() => {
      this.retryTimers.delete(key);
      if ((this.demand.get(key)?.priority ?? Infinity) < VISIBLE) {
        this.failed.delete(key);
        this.pump();
      }
    }, delay));
  }

  close() {
    this.disposed = true;
    this.resetWarmup();
    for (const timer of this.retryTimers.values()) clearTimeout(timer);
    this.retryTimers.clear();
    for (const { controller } of this.pending.values()) controller.abort();
    for (const [key, entry] of this.cache) this.release(key, entry);
    this.demand.clear();
    this.sources.clear();
  }
}
