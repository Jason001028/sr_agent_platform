import { expect, it, vi } from 'vitest';
import { TileScheduler, tileRequests } from '../tileScheduler';
import type { DecodedTile, TileSource } from '../tileSource';

const source = {
  key: 'audit', asset: { id: 'audit' },
  info: { width: 4096, height: 4096, tileSize: 512, maxLevel: 12 },
} as TileSource;

function tile(x: number, level = 0) {
  return tileRequests({
    source, rect: { x: 0, y: 0, w: 480, h: 480 },
    view: { ox: -x * 512, oy: 0, scale: 2 ** -level }, tw: 4096, th: 4096,
  }, 1).requests.find(request => request.priority < 1)!;
}

function result() {
  return { bitmap: { width: 512, height: 512, close: vi.fn() }, tile: {} } as unknown as DecodedTile;
}

// The read can finish decoding after abort. Its old bitmap must still be released.
it('holds an aborted slot until an uncancellable decode settles', async () => {
  vi.useFakeTimers();
  const late = result();
  let finish!: (value: DecodedTile) => void;
  const read = vi.fn<typeof import('../tileSource').loadTile>()
    .mockImplementationOnce(() => new Promise(resolve => { finish = resolve; }))
    .mockResolvedValueOnce(result());
  const scheduler = new TileScheduler(vi.fn(), undefined, 1, read);
  try {
    scheduler.update([tile(0)], [source], new Set());
    scheduler.update([tile(1)], [source], new Set());
    await vi.advanceTimersByTimeAsync(30_000);
    expect(read.mock.calls[0][4].aborted).toBe(true);
    expect(read).toHaveBeenCalledTimes(1);
    finish(late);
    await vi.advanceTimersByTimeAsync(0);
    expect(late.bitmap.close).toHaveBeenCalledOnce();
    expect(read).toHaveBeenCalledTimes(2);
  } finally {
    scheduler.close();
    vi.useRealTimers();
  }
});

it('retains both versions when two display keys share one asset id', async () => {
  const first = tile(0);
  const other = { ...source, key: 'audit/linear' };
  const second = { ...first, source: other, key: first.key.replace(source.key, other.key) };
  const firstDisplay = result();
  const read = vi.fn<typeof import('../tileSource').loadTile>()
    .mockResolvedValueOnce(firstDisplay)
    .mockResolvedValueOnce(result());
  const scheduler = new TileScheduler(vi.fn(), undefined, 2, read);
  try {
    scheduler.update([first, second], [source, other], new Set());
    await vi.waitFor(() => expect(scheduler.cache.has(second.key)).toBe(true));
    expect(read.mock.calls.map(call => call[0].key)).toEqual([source.key, other.key]);
    expect(scheduler.cache.get(first.key)?.bitmap).toBe(firstDisplay.bitmap);
    expect(firstDisplay.bitmap.close).not.toHaveBeenCalled();
  } finally {
    scheduler.close();
  }
});

it('dispatches a newly visible tile as foreground before any scheduled warmup', () => {
  const read = vi.fn<typeof import('../tileSource').loadTile>(() => new Promise(() => {}));
  const scheduler = new TileScheduler(vi.fn(), undefined, 1, read);
  const request = tile(0, 1);
  scheduler.update([{ ...request, priority: 2 }], [source], new Set());
  scheduler.update([request], [source], new Set());
  expect(request.level).toBe(1);
  expect(read).toHaveBeenCalledTimes(1);
  expect(read.mock.calls[0][4].aborted).toBe(false);
  expect(read.mock.calls[0][5]).toBe(false);
  scheduler.close();
});

it('can exceed its configured budget with a visible working set larger than the budget', async () => {
  const images = [result(), result()];
  const scheduler = new TileScheduler(vi.fn(), 1024 ** 2, 2,
    (_source, _level, x) => Promise.resolve(images[x]));
  const requests = [tile(0), tile(1)];
  scheduler.update(requests, [source], new Set());
  await vi.waitFor(() => expect(scheduler.bytes).toBe(2 * 1024 ** 2));
  scheduler.update([requests[1]], [source], new Set());
  expect(scheduler.bytes).toBe(1024 ** 2);
  expect(images[0].bitmap.close).toHaveBeenCalledOnce();
  scheduler.close();
});
