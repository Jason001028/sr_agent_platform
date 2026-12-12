import { describe, expect, it, vi } from 'vitest';
import { clipToPanLand, clipToPanWater, drawPanWaterRuns, waterOverlayMatches, type WaterReady } from '../mssWater';

const result: WaterReady = {
  status: 'ready', version: 'mss-ndwi.v3', usage: 'viewer_preview_only', id: 'water-key', profile: { threshold: 0.3 },
  sources: { pan: { preview_revision: 'pan-rev-1' } },
  alignment: { status: 'aligned', width: 8000, height: 4000, method: 'gdal_affine_nearest' },
};
const record = { route: 'jpg', sceneId: 'pan-A', srcRev: 'pan-rev-1', W: 8000, H: 4000 };

describe('MSS water overlay', () => {
  it('renders only against the exact trusted Viewer source', () => {
    expect(waterOverlayMatches(result, 'pan-A', record)).toBe(true);
    for (const change of [{ sceneId: 'pan-B' }, { srcRev: 'stale' }, { srcRev: null }, { route: 'geo' }, { W: 8001 }]) {
      expect(waterOverlayMatches(result, 'pan-A', { ...record, ...change })).toBe(false);
    }
  });

  it('does not treat matching source dimensions as alignment evidence', () => {
    const unaligned: WaterReady = { ...result, alignment: { status: 'unaligned', detail: '未完成空间对齐' } };
    expect(waterOverlayMatches(unaligned, 'pan-A', record)).toBe(false);
  });
});

it('fills the same half-open pixel edges as the PAN image at high zoom', () => {
  const fillRect = vi.fn();
  const water = {
    width: 4, height: 3, rows: [[0, 0], [], [3, 3]], bounds: [0, 0, 3, 2] as [number, number, number, number],
    pixels: 2, center: [1.5, 1] as [number, number],
  };
  drawPanWaterRuns({ fillRect }, water, { ox: -2, oy: -1, scale: 4 }, 4, 3, 14, 11);
  expect(fillRect.mock.calls).toEqual([[0, 0, 2, 3], [10, 7, 4, 4]]);
});

it('reports the server deadline for land clipping', async () => {
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(Response.json({ detail: '水陆裁剪超时' }, { status: 504 })));
  try {
    await expect(clipToPanLand({ apiBase: '', staticBase: '' }, 'pan-A', 'rev', [],
      true, new AbortController().signal)).rejects.toThrow('水陆裁剪超时');
  } finally {
    vi.unstubAllGlobals();
  }
});

it('aborts a stalled water clipping request at the client deadline', async () => {
  vi.useFakeTimers();
  vi.stubGlobal('fetch', vi.fn((_url: string, options: RequestInit) => new Promise((_resolve, reject) => {
    const signal = options.signal!;
    signal.addEventListener('abort', () => reject(signal.reason), { once: true });
  })));
  try {
    const request = clipToPanWater({ apiBase: '', staticBase: '' }, 'pan-A', 'rev', null,
      2, false, new AbortController().signal);
    const error = expect(request).rejects.toThrow('水陆裁剪超时');
    await vi.advanceTimersByTimeAsync(95_000);
    await error;
  } finally {
    vi.unstubAllGlobals();
    vi.useRealTimers();
  }
});

it('polls a pending whole-water selection and returns the finished selection', async () => {
  vi.useFakeTimers();
  const selection = { width: 4, height: 1, rows: [[1, 2]], bounds: [1, 0, 2, 0], pixels: 2 };
  const fetchMock = vi.fn()
    .mockResolvedValueOnce(Response.json({ status: 'processing' }, { status: 202, headers: { 'Retry-After': '2' } }))
    .mockResolvedValueOnce(Response.json({ status: 'ready', policy: 'water-intersection-v1',
      water_revision: 'water-rev', selection }));
  vi.stubGlobal('fetch', fetchMock);
  try {
    const onProcessing = vi.fn();
    const result = clipToPanWater({ apiBase: '', staticBase: '' }, 'pan-A', 'rev', null, 0, false,
      new AbortController().signal, onProcessing);
    await vi.advanceTimersByTimeAsync(1999);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(onProcessing).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(1);
    await expect(result).resolves.toMatchObject({ selection });
    expect(JSON.parse(fetchMock.mock.calls[1][1].body)).toMatchObject({ deferred: true, source_revision: 'rev' });
  } finally {
    vi.unstubAllGlobals();
    vi.useRealTimers();
  }
});
