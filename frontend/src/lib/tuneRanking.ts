import type { Quality } from './blockQuality';
import type { FineTuneParams } from './fineTune';

type Rating = Quality['rating'];
export function completeScore(r: Rating) {
  return !r.partial && r.after !== null && r.before !== null && r.support === 100;
}

// Compare on the same original pixels. A higher total cannot excuse losing
// texture or structure, even if brightness and seam scores improved.
export function eligibleScore(base: Rating, trial: Rating) {
  if (!completeScore(base) || !completeScore(trial) || trial.warnings.length ||
      trial.before !== base.before || trial.after! <= Math.max(base.before!, base.after!)) return false;
  return [3, 4].every(i => {
    const original = base.items[i].before?.score;
    const current = base.items[i].after?.score;
    const next = trial.items[i].after?.score;
    return original != null && current != null && next != null && next >= Math.max(original, current) - 3;
  });
}

export function shortlist(seed: FineTuneParams, alternatives: FineTuneParams[], limit: number) {
  const seen = new Set<string>();
  return [seed, ...alternatives].filter(p => {
    const key = [p.brightness, p.sharpness, p.contrast, p.sharpness ? p.sharpScale ?? 3 : 3].join(',');
    if (seen.has(key) || ![p.brightness, p.sharpness, p.contrast].every(Number.isInteger) ||
        Math.abs(p.brightness) > limit || Math.abs(p.sharpness) > 100 || Math.abs(p.contrast) > 100) return false;
    seen.add(key);
    return true;
  }).slice(0, 32);
}
