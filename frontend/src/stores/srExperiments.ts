import { defineStore } from 'pinia';
import { ref } from 'vue';
import { experimentRequest, HttpError, loadSrConfig, queueUrl } from '../lib/api';
import { useMessageCenterStore } from './messageCenter';

type Mode = 'sweep' | 'recursive' | 'iterative';
export const armNames = { sweep: "归一化回填", recursive: '递归超分', iterative: '迭代超分' };
export interface DN {
  width: number; height: number; minimum: number; maximum: number; mean: number; std: number;
}
interface Experiment {
  report_for?: string; rounds?: number[]; region_source?: string; overview?: string; roi_count?: number; report?: string; levels?: number[];
  job: string; normalize_uint16?: boolean; model?: string; source: string; directory: string; counts: Partial<Record<Mode, number>>;
  finished: boolean; executor?: string; phase?: string; cancelled?: boolean; error?: string; baseline?: DN;
  rows: { level?: number; delta?: number; mode: Mode; gpu?: number; index: number; state: 'RUNNING' | 'COMPLETED' | 'FAILED' | 'CANCELLED';
          output: string; stats?: DN; error?: string }[];
}

export const useExperiments = defineStore('srExperiments', () => {
  const jobs = ref<Experiment[]>([]);
  const busy = ref(false);
  const error = ref('');
  const messages = useMessageCenterStore();
  const key = 'sr-experiments:' + queueUrl(loadSrConfig());
  const reported = new Set<string>();
  let timer: number | undefined;

  function warn(id: string, groupLabel: string, reason: string) {
    if (reported.has(id + reason)) return;
    reported.add(id + reason);
    messages.report({ id: 'experiment:' + id, kind: 'sr-experiment', groupLabel,
      title: '全局超分测试异常', reason, nextStep: '在任务管理查看各轮结果和日志路径',
      prompt: false, promptText: '', actions: [] });
  }

  function accept(job: Experiment) {
    const index = jobs.value.findIndex(j => j.job === job.job);
    if (index < 0) jobs.value.unshift(job);
    else jobs.value[index] = job;
    if (job.error) warn(job.job, '#' + job.job, job.error);
    for (const row of job.rows) {
      if (row.error) warn(job.job + row.mode + row.index,
        '#' + job.job + ' ' + armNames[row.mode] + ' 第 ' + row.index + ' 轮', row.error);
    }
  }

  const pending = new Set<string>();
  const polling = new Set<string>();
  const stopping = ref(new Set<string>());
  const issues = ref<Record<string, string>>({});

  function persist() {
    const ids = jobs.value.filter((j, i) => !j.finished || i < 10).map(j => j.job);
    try { localStorage.setItem(key, JSON.stringify([...new Set([...ids, ...pending])])); }
    catch { warn('storage', '本地试验', '浏览器无法保存实验记录，刷新后可能无法恢复进度'); }
  }
  function dismiss(id?: string) {
    jobs.value = jobs.value.filter(j => !j.finished || (id !== undefined && j.job !== id));
    persist();
  }
  async function cancel(id: string) {
    if (stopping.value.has(id) || !window.confirm(`停止本地测试 #${id}？已生成的文件会保留。`)) return;
    stopping.value.add(id);
    try {
      const job = await experimentRequest<Experiment>(id, {});
      if (pending.has(id)) {
        accept(job);
        delete issues.value[id];
        if (job.finished) pending.delete(id);
      }
    } catch (e) {
      issues.value[id] = '停止未确认：' + String(e);
    } finally { stopping.value.delete(id); }
  }
  async function poll() {
    await Promise.all([...pending].map(async id => {
      if (polling.has(id) || stopping.value.has(id)) return;
      polling.add(id);
      try {
        const job = await experimentRequest<Experiment>(id);
        if (!pending.has(id) || stopping.value.has(id)) return;
        delete issues.value[id];
        accept(job);
        if (job.finished) pending.delete(id);
      } catch (e) {
        if (!pending.has(id) || stopping.value.has(id)) return;
        if (e instanceof HttpError && e.status === 404) {
          pending.delete(id);
          jobs.value = jobs.value.filter(j => j.job !== id);
          persist();
          warn('poll-' + id, '#' + id, '本地实验记录不存在，请检查服务端工作目录。');
        } else {
          issues.value[id] = '读取实验进度失败，正在重试。' + String(e);
          warn('poll-' + id, '#' + id, issues.value[id]);
        }
      } finally { polling.delete(id); }
    }));
  }
  function start() {
    try {
      const ids: string[] = JSON.parse(localStorage.getItem(key) || '[]');
      ids.forEach(id => pending.add(id));
    } catch { /* Storage may be unavailable. */ }
    void poll();
    timer = window.setInterval(() => { if (pending.size) void poll(); }, 4000);
  }
  function stop() { window.clearInterval(timer); }

  async function replot(job: Experiment) {
    const result = await send(job.source, { report_for: job.job });
    if (!result) issues.value[job.job] = error.value;
    else delete issues.value[job.job];
  }
  async function submitSweep(lq_path: string, model: string, output_dir: string) {
    if (!output_dir.trim()) { error.value = '请填写已有的结果目录'; return; }
    return send(lq_path, { dn_sweep: true, output_dir, ...(model ? { model } : {}) });
  }
  async function submit(lq_path: string, recursive: number, iterative: number, model = "Espan3.pth", normalize_uint16 = false) {
    return send(lq_path, { recursive, iterative, model, normalize_uint16 });
  }
  async function send(lq_path: string, options: object) {
    if (busy.value) return;
    busy.value = true;
    error.value = '';
    try {
      const job = await experimentRequest<Experiment>('', { lq_path, ...options });
      accept(job);
      if (!job.finished) pending.add(job.job);
      persist();
      return job;
    } catch (e) {
      error.value = String(e);
      warn('submit', lq_path || '未选择目录', error.value);
    } finally { busy.value = false; }
  }
  return { jobs, stopping, issues, dismiss, cancel, busy, error, start, stop, submit, submitSweep, replot, poll };
});
