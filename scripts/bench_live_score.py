"""Synthetic truth is used here only, never by the scoring worker. Run as a module."""
import json
import os
from pathlib import Path
import subprocess
import tempfile

import numpy as np

from backend.services.fine_tune import adjust


def generate(folder):
    rows = []
    for w, h in [(576, 96), (1024, 384), (3072, 48)]:
        y, x = np.indices((h + 64, w + 64))
        inside = np.s_[32:-32, 32:-32]
        flags = np.ones_like(x, dtype='uint8')
        flags[inside] = 7
        for seed in ([7, 23, 57, 79] if w == 576 else [7]):
            rng = np.random.default_rng(seed)
            waves = 12*np.sin(x*2*np.pi/(8+seed%9)+.25*y+seed)+6*np.cos(.93*x-.37*y)
            noise = rng.normal(0, 3, x.shape)
            clean = 900 + seed*5 + waves + noise
            peak = (h//2+32, w//2+32)
            clean[peak] += 200
            truth = np.rint(clean).astype('uint16')
            bad = clean.copy()
            bad[inside] += 55 - .28*waves[inside] + rng.normal(0, 3, (h, w))
            raw = np.rint(bad).astype('uint16')
            meta = dict(upper=4095, nodata=0, pivot=float(raw[inside].mean()))
            settings = {
                'raw': (0, 0, 0, 0, 0), 'B': (-55, 0, 0, 0, 0),
                'BSC': (-55, -20, 22, 0, 0), 'sharp': (-55, 100, 20, 0, 0),
                'smooth': (-55, -80, 0, 0, 100), 'texture': (-55, 8, 0, 78, 65),
                'under': (-43, 0, 0, 0, 0), 'over': (-70, 0, 0, 0, 0),
            }
            candidates = []
            for label, (b, s, c, m, d) in settings.items():
                params = dict(brightness=b, sharpness=s, contrast=c, gamma=1., midTexture=m, denoise=d)
                candidates.append((label, adjust(raw, flags, meta, params), params))
            # Independent stress controls, including damage far from the sampled perimeter.
            line = truth.copy()
            line[30+h:32+h, 96:176] -= 95
            lost = truth.copy()
            lost[peak] -= 200
            interior = truth.copy()
            interior[46:-46, 46:-46] += 40
            candidates.extend([('line', line, {}), ('lost', lost, {}), ('interior', interior, {}), ('clean', truth, {})])
            for label, dn, params in candidates:
                path = f'{w}-{seed}-{label}.bin'
                dn.tofile(folder / path)
                err = abs(dn[inside].astype(float)-truth[inside])
                edge = np.concatenate([err[0], err[-1], err[:, 0], err[:, -1]])
                rows.append(dict(w=w, h=h, seed=seed, label=label, path=path, params=params,
                                 mae=err.mean(), boundary=edge.mean(), peak=abs(int(dn[peak])-int(truth[peak]))))
    (folder/'cases.json').write_text(json.dumps(rows))


if __name__ == '__main__':
    with tempfile.TemporaryDirectory() as path:
        generate(Path(path))
        runner = 'vite-node.cmd' if os.name == 'nt' else 'vite-node'
        subprocess.run([str(Path('frontend/node_modules/.bin', runner)), 'scripts/bench_live_score.ts'],
                       env=dict(os.environ, SCORE_CASES=path), check=True)

