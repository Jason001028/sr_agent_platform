// @vitest-environment jsdom
import { createPinia } from 'pinia';
import { createApp, nextTick } from 'vue';
import { expect, it, vi } from 'vitest';
import DiffLocateButton from '../DiffLocateButton.vue';
import { useDiffStore } from '../../stores/diff';

vi.mock('../../router/index.js', () => ({ default: {} }));

it('replaces the analysis action in place and cancels only after a full hold', async () => {
  vi.useFakeTimers();
  const pinia = createPinia();
  const diff = useDiffStore(pinia);
  const app = createApp(DiffLocateButton).use(pinia);
  const root = document.createElement('div');
  document.body.append(root);
  try {
    diff.open = true;
    app.mount(root);
    const footer = root.querySelector('footer')!;
    const clear = footer.querySelector('.diff-clear');
    expect(footer.firstElementChild?.getAttribute('data-e2e')).toBe('diff-analyze');

    diff.busy = true;
    await nextTick();
    const cancel = footer.querySelector<HTMLButtonElement>('[data-e2e="diff-cancel"]')!;
    expect(footer.firstElementChild).toBe(cancel);
    expect(footer.children).toHaveLength(2);
    expect(footer.lastElementChild).toBe(clear);

    cancel.click();
    cancel.dispatchEvent(new KeyboardEvent('keydown', { key: ' ' }));
    vi.advanceTimersByTime(999);
    cancel.dispatchEvent(new KeyboardEvent('keyup', { key: ' ' }));
    expect(diff.busy).toBe(true);

    cancel.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter' }));
    vi.advanceTimersByTime(1000);
    await nextTick();
    expect(diff.busy).toBe(false);
    expect(footer.firstElementChild?.getAttribute('data-e2e')).toBe('diff-analyze');
  } finally {
    app.unmount();
    root.remove();
    vi.useRealTimers();
  }
});
