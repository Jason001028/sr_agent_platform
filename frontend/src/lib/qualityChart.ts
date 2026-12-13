import { profile, fmt, signed, type Quality } from './blockQuality';

export function chart(canvas: HTMLCanvasElement, q: Quality, kind: number) {
  const ctx = canvas.getContext('2d')!,
    w = kind ? 460 : 960,
    h = kind ? 188 : 212;
  canvas.width = w * 2;
  canvas.height = h * 2;
  ctx.scale(2, 2);
  ctx.fillStyle = '#fff';
  ctx.fillRect(0, 0, w, h);
  ctx.font = '13px "Microsoft YaHei",sans-serif';
  const colors = ['#788da5', '#08745b', '#ce813b'];
  const text = (s: string, x: number, y: number, color = '#506b70') => {
    ctx.fillStyle = color;
    ctx.fillText(s, x, y);
  };
  if (kind === 2) {
    const [, , W, H] = q.meta.box,
      ratio = Math.min(w / W, (h - 32) / H),
      left = (w - W * ratio) / 2,
      top = (h - 32 - H * ratio) / 2;
    const source = document.createElement('canvas');
    source.width = W;
    source.height = H;
    const c = source.getContext('2d')!,
      im = c.createImageData(W, H);
    for (let i = 0; i < q.raw.length; i++) {
      const d = (q.dn[i] - q.raw[i]) / q.scale;
      const a = Math.abs(d),
        j = i * 4;
      im.data[j] = q.flags[i] & 1 ? 240 - a * (d < 0 ? 190 : 15) : 86;
      im.data[j + 1] = q.flags[i] & 1 ? 244 - a * 126 : 88;
      im.data[j + 2] = q.flags[i] & 1 ? 246 - a * (d < 0 ? 50 : 177) : 90;
      im.data[j + 3] = 255;
    }
    c.putImageData(im, 0, 0);
    ctx.drawImage(source, left, top, W * ratio, H * ratio);
    const g = ctx.createLinearGradient(108, 0, 352, 0);
    g.addColorStop(0, '#3276c4');
    g.addColorStop(0.5, '#f0f4f6');
    g.addColorStop(1, '#e17645');
    ctx.fillStyle = g;
    ctx.fillRect(108, h - 19, 244, 9);
    text('−' + q.scale + ' DN', 30, h - 9);
    text('0', 226, h - 9);
    text('+' + q.scale + ' DN', 362, h - 9);
    return (x: number, y: number) => {
      const u = Math.floor((x * w - left) / ratio),
        v = Math.floor((y * h - top) / ratio),
        i = v * W + u;
      return {
        tip:
          u < 0 || u >= W || v < 0 || v >= H
            ? ''
            : q.flags[i] & 1
              ? 'ΔDN ' + signed(q.dn[i] - q.raw[i])
              : 'NoData',
      };
    };
  }
  const samples = kind ? [] : profile(q);
  const sets = kind
    ? q.hist.map((a) => Array.from(a))
    : [samples.map((p) => p.before), samples.map((p) => p.after)];
  const n = sets[0].length,
    L = 60,
    A = w - L - 23,
    B = h - 52;
  let lo = kind ? 0 : Infinity,
    hi = -Infinity;
  for (const a of sets)
    for (const v of a)
      if (Number.isFinite(v)) {
        lo = Math.min(lo, v);
        hi = Math.max(hi, v);
      }
  if (!Number.isFinite(lo + hi)) {
    text('无有效剖面', 60, 60);
    return () => ({ tip: '无有效剖面' });
  }
  const margin = Math.max(1, (hi - lo) * 0.08);
  hi += margin;
  if (!kind) lo -= margin;
  const span = kind ? n : samples[n - 1].distance || 1;
  const X = (i: number) => L + (A * (kind ? i : samples[i].distance)) / span;
  const Y = (v: number) => 24 + (B * (hi - v)) / (hi - lo);
  if (!kind) {
    ctx.fillStyle = '#e2f4ec';
    samples.forEach((p, i) => {
      if (p.inside)
        ctx.fillRect(
          (X(i) + X(Math.max(0, i - 1))) / 2,
          24,
          (X(Math.min(n - 1, i + 1)) - X(Math.max(0, i - 1))) / 2 + 0.3,
          B,
        );
    });
  }
  for (let j = 0; j <= 4; j++) {
    const y = 24 + (B * j) / 4;
    ctx.fillStyle = '#dae6e2';
    ctx.fillRect(L, y, A, 1);
    ctx.textAlign = 'right';
    text((hi - ((hi - lo) * j) / 4).toFixed(kind ? 1 : 0), L - 7, y + 4);
    ctx.textAlign = 'center';
    if (j !== 2)
      text(String(Math.round(kind ? q.min + (n * q.bin * j) / 4 : (span * j) / 4)), L + (A * j) / 4, h - 10);
  }
  ctx.textAlign = 'left';
  text(kind ? '占比 (%)' : '灰度 (DN)', 5, 15);
  text(kind ? '灰度 (DN)' : '距离 (px)', w / 2 - 25, h - 10);
  for (const k of kind ? [2, 0, 1] : [0, 1]) {
    if (k === 2 && !q.reference) continue;
    ctx.beginPath();
    ctx.strokeStyle = colors[k];
    ctx.lineWidth = k === 1 ? 2 : 1.5;
    ctx.setLineDash(k ? [] : [5, 4]);
    let start = true;
    sets[k].forEach((v, i) => {
      if (!Number.isFinite(v)) {
        start = true;
        return;
      }
      if (start) ctx.moveTo(X(i), Y(v));
      else ctx.lineTo(X(i), Y(v));
      if (kind) ctx.lineTo(X(i + 1), Y(v));
      start = false;
    });
    ctx.stroke();
    text(['┄ 修复前', '━ 修复预览', '━ 周边'][k], w - 275 + k * 92, 15, colors[k]);
  }
  if (!kind) text('■ 选区', w - 344, 15, '#69ad94');
  return (x: number, _y: number) => {
    const t = Math.min(1, Math.max(0, (x * w - L) / A)) * span;
    if (kind) {
      const i = Math.min(n - 1, Math.floor(t)),
        a = q.min + i * q.bin;
      return {
        tip:
          a +
          '–' +
          (a + q.bin - 1) +
          ' DN · ' +
          sets.map((s, k) => ['前', '后', '周边'][k] + fmt(s[i]) + '%').join(' '),
      };
    }
    const p = samples.reduce((a, b) => (Math.abs(b.distance - t) < Math.abs(a.distance - t) ? b : a));
    return {
      point: p,
      tip:
        '(' +
        p.gx +
        ', ' +
        p.gy +
        ') ' +
        (p.inside ? '选区内' : '选区外') +
        ' · ' +
        (Number.isFinite(p.before)
          ? p.before + ' → ' + p.after + ' · ΔDN ' + signed(p.after - p.before)
          : 'NoData'),
    };
  };
}
