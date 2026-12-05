import { afterEach, expect, it, vi } from 'vitest';
import { checkFineTuneReference, suggestFineTune } from '../fineTune';

const params = { brightness: 0, sharpness: 0, contrast: 0 };
const signal = new AbortController().signal;

afterEach(() => vi.unstubAllGlobals());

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
