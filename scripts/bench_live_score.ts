import fs from 'node:fs';
import path from 'node:path';
import { evaluator } from '../frontend/src/lib/blockQuality';
import type { FineTuneMeta, FineTuneParams } from '../frontend/src/lib/fineTune';

const folder = process.env.SCORE_CASES!;
const cases: { w: number; h: number; seed: number; path: string; label: string; params: FineTuneParams }[] =
  JSON.parse(fs.readFileSync(path.join(folder, 'cases.json'), 'utf8'));
const dest = 'docs/planning/block-score';
fs.mkdirSync(dest, { recursive: true });
const rows = [], perf = [];
for (const first of cases.filter(c => c.label === 'raw')) {
  const { w, h, seed } = first, W = w + 64, H = h + 64;
  const meta = { region: [32, 32, w, h], box: [0, 0, W, H], count: w * h, upper: 4095, nodata: 0 } as FineTuneMeta;
  const flags = new Uint8Array(W * H).fill(1);
  for (let i = 32; i < h + 32; i++) flags.fill(7, i * W + 32, i * W + w + 32);
  const read = (name: string) => new Uint16Array(Uint8Array.from(fs.readFileSync(path.join(folder, name))).buffer);
  const raw = read(first.path);
  const prepare = () => evaluator(raw, flags, meta, []);
  const cached = prepare();
  for (const c of cases.filter(c => c.w === w && c.seed === seed)) {
    const dn = read(c.path);
    const s = cached(dn, c.params).rating;
    rows.push({ ...c, score: s.after, baseline: s.before, items: s.items.map(i => i.after?.score), warnings: s.warnings });
    if (seed !== 7 || c.label !== 'texture') continue;
    for (const cold of [true, false]) {
      for (let i = 0; i < 24; i++) {
        const start = performance.now();
        const q = (cold ? prepare() : cached)(dn, c.params);
        perf.push({ w, h, cold, i, total: performance.now() - start, score: q.rating.ms + (cold ? q.setupMs : 0) });
      }
    }
  }
}
for (const [file, data] of [['ranking', rows], ['timing', perf]] as const)
  fs.writeFileSync(path.join(dest, file + '.json'), JSON.stringify(data, null, 2));

