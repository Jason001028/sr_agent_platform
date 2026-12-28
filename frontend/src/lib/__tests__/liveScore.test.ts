import { describe, expect, it, vi } from 'vitest';
import { evaluator } from '../blockQuality';
import { compactScore, stripCenters } from '../liveScore';
import { eligibleScore, shortlist } from '../tuneRanking';
import type { FineTuneMeta } from '../fineTune';

const p = { brightness: 0, sharpness: 0, contrast: 0 };
const W = 640, H = 160;
function sample(mode = '', shift = 0) {
  const raw = new Uint16Array(W * H);
  const clean = raw.slice();
  const flags = new Uint8Array(raw.length).fill(1);
  const meta: FineTuneMeta = {
    box: [100, 200, W, H], region: [132, 232, 576, 96], upper: 4095, black: 900, white: 1200,
    revision: 'r1', scene_id: 'test', version: null, token: 'test', brightness_step: 1, nodata: 0, pivot: 1095, count: 576 * 96, undo_available: false
  };
  for (let y = 0; y < H; y++) for (let x = 0; x < W; x++) {
    const i = y * W + x;
    const z = 9 * Math.sin(.49 * x + .2 * y) + 7 * Math.cos(.85 * x - .37 * y) + 4 * Math.sin(i * i % 733);
    clean[i] = 1000 + shift + (mode === 'flat' ? 0 : Math.round(z)) + (mode === 'shore' && x >= 320 ? 180 : 0);
    raw[i] = clean[i];
    if (x >= 32 && x < 608 && y >= 32 && y < 128) {
      flags[i] = 7;
      if (mode === 'partial' && x >= 464 || mode === 'line' && y >= 126 && x >= 96 && x < 176) continue;
      raw[i] += 95;
    } else if (mode === 'nodata' || mode === 'edge' && y < 32) flags[i] = 0;
  }
  const evaluate = evaluator(raw, flags, meta, mode === 'neighbor' ? [{ center: [200, 215], polygon: [[100, 200], [739, 200], [739, 231], [100, 231]] }] : []);
  const corrected = raw.map((v, i) => v - (flags[i] === 7 ? 95 : 0));
  return { evaluate, corrected, raw, flags, clean, meta };
}
describe('LC-1.4', () => {
  it('recovers real exterior references when a 2000×1600 SR mask is opened in full', () => {
    const template = sample().meta;
    function rate(w:number,h:number) {
      const width=w+192, height=h+192;
      const raw=new Uint16Array(width*height), flags=new Uint8Array(raw.length);
      const clean=raw.slice();
      for(let y=0;y<height;y++) for(let x=0;x<width;x++) {
        const u=x-width/2, v=y-height/2, i=y*width+x;
        const masked=u>=-1000 && u<1000 && v>=-800 && v<800;
        const selected=x>=96 && x<w+96 && y>=96 && y<h+96;
        flags[i]=selected?7:masked?3:1;
        raw[i]=1000+Math.round(9*Math.sin(.49*u+.2*v)+7*Math.cos(.85*u-.37*v)+4*Math.sin((u+v*2192)**2%733))+(masked?35:0);
        clean[i]=raw[i]-(selected?35:0);
      }
      const meta:FineTuneMeta={...template,box:[0,0,width,height],region:[96,96,w,h],rectangle:false,count:w*h};
      return evaluator(raw,flags,meta,[])(clean,{...p,brightness:-35}).rating;
    }
    expect(rate(1280,1280).after).toBeNull();
    const full=rate(2000,1600);
    expect(full.support).toBe(100);
    expect(full.after).toBeGreaterThan(full.before!);
  },20000);
  it('considers a higher safe score beyond the first six NOSR choices', () => {
    const {raw,flags,evaluate}=sample();
    const base=evaluate(raw,p).rating;
    const candidates=Array.from({length:12},(_,i)=>({...p,brightness:-84-i}));
    const ratings=shortlist(candidates[0],candidates.slice(1),150).map(q=>
      evaluate(raw.map((v,i)=>flags[i]&4?v+q.brightness:v),q).rating);
    const best=(list:typeof ratings)=>Math.max(...list.filter(r=>eligibleScore(base,r)).map(r=>r.after!));
    expect(best(ratings)).toBeGreaterThan(90);
    expect(best(ratings)).toBeGreaterThan(best(ratings.slice(0,6)));
  });
  it.each([0, 10, 20, 30, 40, 45, 50, 60, 70, 80, 90, 135])('keeps a textured rotated rectangle scorable at %i degrees', degrees => {
    const size=384, angle=degrees*Math.PI/180;
    const raw=new Uint16Array(size*size), clean=raw.slice(), flags=new Uint8Array(raw.length).fill(1);
    let left=size, top=size, right=0, bottom=0, count=0;
    for(let i=0;i<raw.length;i++) {
      const x=i%size, y=Math.floor(i/size);
      const u=(x-192)*Math.cos(angle)+(y-192)*Math.sin(angle);
      const v=(y-192)*Math.cos(angle)-(x-192)*Math.sin(angle);
      clean[i]=1000+Math.round(9*Math.sin(.49*u+.2*v)+7*Math.cos(.85*u-.37*v)+4*Math.sin(i*i%733));
      if(Math.abs(u)<=116 && Math.abs(v)<=68) {
        flags[i]=7; count++;
        left=Math.min(left,x); top=Math.min(top,y); right=Math.max(right,x); bottom=Math.max(bottom,y);
      } else if (i%199===0) flags[i]=0;
      raw[i]=clean[i]+(flags[i]===7?35:0);
    }
    const meta: FineTuneMeta = {...sample().meta,box:[0,0,size,size],
      region:[left,top,right-left+1,bottom-top+1],count,rectangle:false};
    const evaluate=evaluator(raw,flags,meta,[]);
    const rating=evaluate(clean,{...p,brightness:-35}).rating;
    expect(rating.support,rating.reason).toBe(100);
    expect(rating.after).toBeGreaterThan(rating.before!);
    expect(eligibleScore(evaluate(raw,p).rating,rating),rating.warnings.join(' ')).toBe(true);
  });
  it('uses the actual distance from an inset mask to the crop boundary', () => {
    const {raw, flags, corrected, meta} = sample();
    const q = evaluator(raw, flags, {...meta, region:meta.box, rectangle:false}, [])(corrected,p);
    expect(q.rating.support).toBe(100);
    expect(q.rating.after).not.toBeNull();
  });

  it('retains paired calibration with one invalid virtual reference per segment', () => {
    const {raw, flags, corrected, meta} = sample();
    for(let x=55;x<608;x+=48) for(const y of [12,148]) flags[y*W+x]=0;
    for(let y=55;y<128;y+=48) for(const x of [12,628]) flags[y*W+x]=0;
    const score=()=>evaluator(raw,flags,meta,[])(corrected,p).rating;
    const a=score();
    expect(a.after).not.toBeNull();
    for(let i=0;i<flags.length;i++) if(!flags[i]) raw[i]=65535;
    expect(score().items).toEqual(a.items);
  });

  it('locates a short residual on a sloping edge, including its actual pixel bounds', () => {
    const {raw,flags,meta,corrected}=sample();
    for(let x=32;x<608;x++) {
      const y=32+Math.floor((x-32)%48/2);
      for(let j=32;j<y;j++) { flags[j*W+x]=1; raw[j*W+x]=corrected[j*W+x]; }
      if(x>=130 && x<150) corrected[y*W+x]+=100;
    }
    const risk=evaluator(raw,flags,{...meta,rectangle:false},[])(corrected,p).rating.risk;
    expect(risk?.text).toContain('上边缘');
    expect(risk!.box[3]).toBeGreaterThan(1);
  });
  it.each([[1,100],[1,-100],[100,1],[100,-1]])('keeps complete windows with step %i and stride %i', (step,stride) => {
    const rows = Array.from({length:16},(_,r)=>Array.from({length:28},(_,c)=>
      5040+(c+(c>=14?1:0))*step+(c+r)*stride));
    const valid = new Set(rows.flat());
    for (const radius of [2,3]) {
      const centers = stripCenters(rows,step,radius);
      expect(centers.length).toBeGreaterThan(0);
      for (const i of centers) for (let y=-radius;y<=radius;y++) for(let x=-radius;x<=radius;x++)
        if (!valid.has(i+y*100+x)) throw new Error('kernel crossed a missing scanline');
    }
  });
  it.each([0.5, 1])('scores real texture on a rotated SR mask with slope %s', slope => {
    const size = 384;
    const raw = new Uint16Array(size*size), clean = raw.slice();
    const flags = new Uint8Array(raw.length).fill(1);
    const radius = 128;
    let count = 0;
    for(let i=0;i<raw.length;i++) {
      const x=i%size-192, y=Math.floor(i/size)-192;
      clean[i]=1000+Math.round(9*Math.sin(.49*x+.2*y)+7*Math.cos(.85*x-.37*y)+4*Math.sin(i*i%733));
      if(Math.abs(x)+Math.abs(y)/slope<=radius) { flags[i]=7; count++; }
      raw[i]=clean[i]+(flags[i]===7?35:0);
    }
    const meta: FineTuneMeta = { ...sample().meta, box:[0,0,size,size],
      region:[64,192-radius*slope,257,2*radius*slope+1],count,rectangle:false,mask_complete:false };
    const score=evaluator(raw,flags,meta,[])(clean,p).rating;
    expect(score.support).toBe(100);
    expect(score.partial).toBe(false);
    expect(score.after).toBeGreaterThan(score.before!);
  });
  it('scores native worker candidates without replacing the active compensated preview', async () => {
    const { raw, flags, corrected, meta } = sample();
    const port = { postMessage: vi.fn(), onmessage: undefined as unknown as (event: { data: object }) => void };
    vi.stubGlobal('self', port);
    try {
      await import('../fineTune.worker');
      const send = (data: object) => {
        port.onmessage({ data });
        return port.postMessage.mock.calls.at(-1)![0];
      };
      send({ type: 'open', pixels: raw, flags, meta, neighbors: [] });
      const patch = corrected.filter((_, i) => flags[i] === 7);
      const original = send({ type: 'render', sequence: 1, params: p, patch });
      const trial = send({ type: 'rank', sequence: 2, params: { ...p, brightness: -95 } });
      expect(trial.rating.after).toBeGreaterThan(trial.rating.before);
      expect(trial.rating.after).toBe(original.quality.rating.after);
      expect(send({ type: 'rank', sequence: 3, params: { ...p, brightness: 4095 } }).rating).toBeUndefined();
      expect(send({ type: 'render', sequence: 4, params: p, reuse: true }).quality.rating.after).toBe(trial.rating.after);
    } finally {
      vi.unstubAllGlobals();
    }
  });
  it('ranks only full, safe improvements with preserved detail', () => {
    const { evaluate, raw, corrected } = sample();
    const base = evaluate(raw, p).rating;
    const good = evaluate(corrected, { ...p, brightness: -95 }).rating;
    expect(eligibleScore(base, good)).toBe(true);
    expect(eligibleScore(good, good)).toBe(false);
    expect(eligibleScore(base, { ...good, partial: true })).toBe(false);
    expect(eligibleScore(base, evaluate(corrected, p, 1).rating)).toBe(false);
    good.items[4].after!.score = 0;
    expect(eligibleScore(base, good)).toBe(false);
  });
  it('never silently clips validated choices or repeats a candidate', () => {
    const alt = { ...p, brightness: -16 };
    expect(shortlist(p, [alt, alt, { ...p, brightness: 61 }, { ...p, contrast: 101 }], 60)).toEqual([p, alt]);
  });
  it.each([[1, 95], [2, 95], [2, -95], [3, 95]])('checks a %i px missed band with %i DN offset', (width, delta) => {
    const { raw, flags, meta, corrected } = sample();
    for (let y = 32 - width; y < 128 + width; y++) for (let x = 32 - width; x < 608 + width; x++) {
      const i = y * W + x;
      if (flags[i] === 1) corrected[i] = raw[i] += delta;
      else raw[i] = corrected[i] + delta;
    }
    const s = evaluator(raw, flags, meta, [])(corrected, p).rating;
    if (width > 2) {
      expect(s.after).toBeNull();
      return;
    }
    expect(s.after).toBeGreaterThan(s.before!);
    expect(s.warnings.join()).toContain('外侧窄带');
    expect(s.risk?.text).toContain(width + ' px');
  });
  it('freezes reference, independent of candidate order, display and uniform shifts', () => {
    const { evaluate, raw, corrected, meta } = sample();
    const a = evaluate(corrected, p);
    expect(a.rating.after).toBeGreaterThan(80);
    expect(a.rating.after!).toBeGreaterThan(a.rating.before!);
    expect(a.rating.items.reduce((n, r) => n + r.weight, 0)).toBe(100);
    const reset = evaluate(raw, p);
    expect(reset.rating.after).toBe(a.rating.before);
    expect(compactScore(reset.rating)).toContain('· 0 分');
    meta.black = 0;
    meta.white = 4095;
    expect(evaluate(corrected, { ...p, brightness: 120 }).rating.items).toEqual(a.rating.items);
    for (const shift of [-300, 300]) {
      const s = sample('', shift);
      expect(s.evaluate(s.corrected, p).rating.items).toEqual(a.rating.items);
    }
  });
  it('retains an independent risk at high scores and locates the actual line', () => {
    const { evaluate, corrected } = sample('line');
    const s = evaluate(corrected, p).rating;
    expect(s.after).toBeGreaterThan(85);
    expect(s.risk?.text).toMatch(/下边缘 2 px.*暗/);
    expect(s.risk?.box[1]).toBe(126);
    expect(s.risk?.section[0]).toBeGreaterThanOrEqual(96);
    expect(s.risk?.section[0]).toBeLessThan(176);
  });
  it('catches overcorrection of initially normal segments', () => {
    const { evaluate, corrected } = sample('partial');
    expect(evaluate(corrected, p).rating.risk?.text).toContain('恶化');
  });
  it.each(['edge', 'neighbor'])('marks three well-supported sides as partial for %s', mode => {
    const { evaluate, corrected } = sample(mode);
    const s = evaluate(corrected, p).rating;
    expect(s.after).toBeGreaterThan(s.before!);
    expect(compactScore(s)).toContain('部分评分');
  });
  it('uses the same available weights before and after when noise is unmeasurable', () => {
    const { raw, flags, meta } = sample();
    const clean = raw.map((_, i) => 1000 + Math.round(12*Math.sin(.6*(i%W))) + Math.round(10*Math.cos(.5*Math.floor(i/W))));
    const dn = clean.map((v,i) => v + (flags[i] === 7 ? 95 : 0));
    const s = evaluator(dn,flags,meta,[])(clean,p).rating;
    expect(s.items[5].before).toBeNull();
    expect(s.after).toBeGreaterThan(s.before!);
    expect(compactScore(s)).toContain('部分评分');
    expect(s.items.reduce((n,i)=>n+i.weight,0)).toBeCloseTo(100);
  });
  it.each(['flat', 'shore', 'nodata'])('withholds unsupported totals for %s', mode => {
    const { evaluate, corrected } = sample(mode);
    const s = evaluate(corrected, p).rating;
    expect(s.before).toBeNull();
    expect(s.after).toBeNull();
    expect(s.reason).toBeTruthy();
    expect(compactScore(s)).toBe('参考不足');
    expect(s.items.every(i => !i.after || Number.isFinite(i.after.score))).toBe(true);
  });
  it('separates a change of spatial frequency from a pure gain', () => {
    const { evaluate, corrected, flags } = sample();
    const gain = corrected.map((v, i) => flags[i] === 7 ? 1000 + 2 * (v - 1000) : v);
    const long = corrected.map((v, i) => flags[i] === 7 ? 1000 + Math.round(11 * Math.sin(i % W * .17 + Math.floor(i / W) * .07)) : v);
    const a = evaluate(gain, p).rating, b = evaluate(long, p).rating;
    expect(a.items[2].after!.score).toBeLessThan(30);
    expect(a.items[3].after!.score).toBeGreaterThan(85);
    expect(b.items[3].after!.score).toBeLessThan(a.items[3].after!.score - 30);
    expect(b.items[5].after!.score).toBeLessThan(50);
  });
  it('keeps interior anomalies separate from the weighted score', () => {
    const { evaluate, corrected } = sample();
    const before = evaluate(corrected, p);
    for (let y = 46; y < 114; y++) for (let x = 46; x < 594; x++) corrected[y * W + x] += 40;
    const after = evaluate(corrected, p);
    expect(after.rating.after).toBe(before.rating.after);
    expect(after.rating.risk?.text).toContain('块内中位数');
    expect(after.fingerprint).not.toBe(before.fingerprint);
  });
  it('reports clipping and changed invalid samples without dropping them', () => {
    const { evaluate, corrected } = sample();
    corrected[0]++;
    const q = evaluate(corrected, p, 3);
    expect(q.rating.warnings.join()).toMatch(/截断 3 px.*选区外改动 1 px/);
  });
});

