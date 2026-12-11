// @vitest-environment jsdom
import { createApp, nextTick } from 'vue';
import { expect, it, vi } from 'vitest';
import SRSubmitFeedback from '../SRSubmitFeedback.vue';
import { HttpError, type QueueSubmitResult } from '../../lib/api';

it('locks the toolbar button until the real receipt and compact transition are ready', async () => {
  vi.useFakeTimers();
  let finish!: (receipt: QueueSubmitResult) => void;
  const submit = vi.fn(() => new Promise<QueueSubmitResult>(resolve => { finish = resolve; }));
  const accepted = vi.fn();
  const root = document.createElement('div');
  document.body.append(root);
  const app = createApp(SRSubmitFeedback, { compact: true, submit, onAccepted: accepted });
  app.mount(root);
  try {
    const button = root.querySelector<HTMLButtonElement>('.sr-submit')!;
    button.click();
    button.click();
    expect(submit).toHaveBeenCalledOnce();
    await nextTick();
    expect(button.disabled).toBe(true);
    expect(button.getAttribute('aria-busy')).toBe('true');
    expect(button.querySelector('.sr-spinner')).not.toBeNull();
    finish({ task_id: 42, job_id: 52, status: 'SUBMITTED', state: 'PENDING', config_xml: null, log_dir: null });
    await vi.advanceTimersByTimeAsync(239);
    expect(button.classList.contains('submitting')).toBe(true);
    expect(accepted).not.toHaveBeenCalled();
    await vi.advanceTimersByTimeAsync(1);
    expect(button.classList.contains('accepted')).toBe(true);
    expect(button.textContent).toContain('已提交');
    expect(button.getAttribute('aria-busy')).toBe('false');
    expect(accepted).toHaveBeenCalledWith(42, true);
  } finally {
    app.unmount();
    root.remove();
    vi.useRealTimers();
  }
});

it('dismisses a compact submission error instead of leaving the panel stuck', async () => {
  const submit = vi.fn(() => Promise.reject(new HttpError(422, '该目录缺少掩码文件：/x/mask.tif')));
  const root = document.createElement('div');
  document.body.append(root);
  const app = createApp(SRSubmitFeedback, { compact: true, submit });
  app.mount(root);
  try {
    const button = root.querySelector<HTMLButtonElement>('.sr-submit')!;
    button.click();
    await new Promise(resolve => setTimeout(resolve, 0));
    await nextTick();
    const status = root.querySelector<HTMLElement>('.sr-status')!;
    expect(status.classList.contains('sr-status-visible')).toBe(true);
    expect(status.textContent).toContain('提交失败');
    const close = status.querySelector<HTMLButtonElement>('.sr-status-close')!;
    close.click();
    await nextTick();
    expect(status.classList.contains('sr-status-visible')).toBe(false);
    expect(button.disabled).toBe(false);
    expect(status.textContent?.trim()).toBe('');
  } finally {
    app.unmount();
    root.remove();
  }
});
