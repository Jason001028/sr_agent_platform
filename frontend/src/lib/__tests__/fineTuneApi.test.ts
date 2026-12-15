import { afterEach, expect, it, vi } from 'vitest';
import { checkFineTuneReference, openFineTune, prepareStagedBlocks, type StagedBlock, writeFineTune, suggestFineTune } from '../fineTune';

const params = { brightness: 0, sharpness: 0, contrast: 0 };
const signal = new AbortController().signal;

afterEach(() => vi.unstubAllGlobals());

it('blocks partial compression previews from older servers without blocking normal fine tuning', async () => {
  const json = JSON.stringify({ box: [0, 0, 2, 2], mask_complete: false });
  const header = new TextEncoder().encode(json + (json.length % 2 ? ' ' : ''));
  const bytes = new Uint8Array(4 + header.length + 12);
  new DataView(bytes.buffer).setUint32(0, header.length, true);
  bytes.set(header, 4);
  vi.stubGlobal('fetch', async () => new Response(bytes));
  const target = { id: 1, scene_id: 'pan', center: [1, 1] as [number, number] };
  await expect(openFineTune({ ...target, compression_block: true })).rejects.toThrow('未返回完整压缩块');
  await expect(openFineTune(target)).resolves.toMatchObject({ meta: { mask_complete: false } });
});

it('rebuilds compensated candidates on one fresh token before a single batch write', async () => {
  function binary(info: object) {
    const json = JSON.stringify(info);
    const header = new TextEncoder().encode(json + (json.length % 2 ? ' ' : ''));
    const bytes = new Uint8Array(4 + header.length + 12);
    new DataView(bytes.buffer).setUint32(0, header.length, true);
    bytes.set(header, 4);
    return new Response(bytes);
  }
  const fetch = vi.fn()
    .mockResolvedValueOnce(binary({ box: [0,0,2,2], mask_complete: true, token: 'new', scene_id: '~abs', revision: 'r' }))
    .mockResolvedValueOnce(binary({ candidate: 'fresh', changed: 1, reports: [{}] }))
    .mockResolvedValueOnce(Response.json({ changed: 2 }));
  vi.stubGlobal('fetch', fetch);
  const entry = (x: number): StagedBlock => ({
    scene_id: 'pan', revision: 'r', region: [x,0,2,2], neighbors: [], smart: !!x, confirm: !!x,
    block: { center: [x,0], polygon: [[x,0],[x+1,0],[x+1,1],[x,1]] },
    params: { ...params, brightness: x+1 }, regions: [],
  });
  const { token, blocks } = await prepareStagedBlocks(1, [entry(0), entry(3)]);
  await writeFineTune(token, undefined, blocks);
  expect(fetch.mock.calls.map(([url]) => url.split('/').pop())).toEqual(['open','edge-preview','apply-blocks']);
  expect(JSON.parse(fetch.mock.calls[1][1].body)).toMatchObject({ token: 'new', block: entry(3).block, confirm: true });
  expect(JSON.parse(fetch.mock.calls[2][1].body)).toMatchObject({ token: 'new', blocks: [
    { brightness: 1, edge_compensation: false }, { brightness: 4, edge_compensation: true, candidate: 'fresh' },
  ] });
});

it.each([405, 500])('preserves HTTP %s for a rejected AutoTune POST', async status => {
  const fetch = vi.fn().mockResolvedValue(Response.json({ detail: 'Method Not Allowed' }, { status }));
  vi.stubGlobal('fetch', fetch);
  await expect(suggestFineTune('preview', params, signal)).rejects.toMatchObject({
    status,
    message: expect.stringContaining(`HTTP ${status}，/api/fine-tune/auto-tune`),
  });
  expect(fetch).toHaveBeenCalledWith('/api/fine-tune/auto-tune', expect.objectContaining({
    method: 'POST', body: JSON.stringify({ token: 'preview', ...params }),
  }));
});

it('rejects an HTML fallback in the reference check and preserves genuine reference errors', async () => {
  const fetch = vi.fn()
    .mockResolvedValueOnce(new Response('<html>Viewer</html>', { headers: { 'content-type': 'text/html' } }))
    .mockResolvedValueOnce(Response.json({ detail: 'NOSR 参考网格无法核实' }, { status: 409 }));
  vi.stubGlobal('fetch', fetch);
  await expect(checkFineTuneReference('preview', signal)).rejects.toThrow('未返回 JSON');
  await expect(checkFineTuneReference('preview', signal)).rejects.toThrow('NOSR 参考网格无法核实');
});
