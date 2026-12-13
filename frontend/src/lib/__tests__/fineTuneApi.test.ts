import { afterEach, expect, it, vi } from 'vitest';
import { checkFineTuneReference, openFineTune, suggestFineTune } from '../fineTune';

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
