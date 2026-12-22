import type { FineTuneMeta, FineTuneParams } from './fineTune';

const VALID = 1, MASK = 2, SELECTED = 4;

export function maskOutline(flags: Uint8Array, width: number, height: number): string {
  const lines: string[] = [];
  for (const horizontal of [true, false]) {
    const rows = horizontal ? height : width;
    const columns = horizontal ? width : height;
    const across = horizontal ? 1 : width, down = horizontal ? width : 1;
    for (let row = 0; row <= rows && lines.length < 30000; row++) {
      let start = -1;
      for (let col = 0; col <= columns; col++) {
        const index = row * down + col * across;
        const before = row > 0 && (flags[index - down] & SELECTED) !== 0;
        const after = row < rows && (flags[index] & SELECTED) !== 0;
        if (col < columns && before !== after) {
          if (start < 0) start = col;
        } else if (start >= 0) {
          lines.push(horizontal ? `M${start} ${row}h${col-start}` : `M${row} ${start}v${col-start}`);
          start = -1;
        }
      }
    }
  }
  // The pathological checkerboard case can contain millions of edges.
  return lines.length < 30000 ? lines.join('') : '';
}

export function roundDn(value: number): number {
  const whole = Math.floor(value);
  return value - whole === .5 ? whole + (whole & 1) : Math.round(value);
}

export function grayPixels(values: Uint16Array, flags: Uint8Array, black: number, white: number) {
  const rgba = new Uint8ClampedArray(values.length * 4);
  const gain = 255 / (white - black);
  for (let i = 0; i < values.length; i++) {
    const gray = flags[i] & VALID ? (values[i] - black) * gain : 0;
    const offset = i * 4;
    rgba[offset] = rgba[offset + 1] = rgba[offset + 2] = gray;
    rgba[offset + 3] = 255;
  }
  return rgba;
}

// rect-lab-v4 strict M. Emit only exterior preview pixels, never edit the candidate or flags.
export function previewFade(pixels: Uint16Array, flags: Uint8Array, meta: FineTuneMeta,
  brightness: number, paint: (index: number, dn: number) => void) {
  if (!meta.rectangle || Math.abs(brightness) < 8) return 0;
  const [ox, oy, width, height] = meta.box;
  const [x, y, w, h] = meta.region;
  const left = x - ox, top = y - oy, first = top * width + left;
  const sign = Math.sign(brightness);
  let changed = 0;
  function side(start: number, across: number, outward: number, length: number, room: number) {
    if (room < 8) return;
    segments: for (let offset = 0; offset + 12 <= length; offset += 32) {
      const row = new Uint16Array(Math.min(32, length - offset));
      const med = new Float64Array(8);
      const base = start + offset * across;
      for (let d = 0; d < 8; d++) {
        for (let j = 0; j < row.length; j++) {
          const i = base + d * outward + j * across;
          if (flags[i] !== VALID) continue segments;
          row[j] = pixels[i];
        }
        row.sort();
        med[d] = (row[(row.length - 1) >> 1] + row[row.length >> 1]) / 2;
      }
      if (Math.abs(med[6] - med[7]) > 2) continue;
      const background = (med[6] + med[7]) / 2;
      const bias = med.map(v => (background - v) * sign);
      if (bias[0] < Math.max(8, .25 * Math.abs(brightness)) || bias[0] > Math.abs(brightness)
        || bias[1] < 2 || bias[0] - bias[1] < 2) continue;
      let n = 2;
      while (n < 6 && bias[n] >= 2 && bias[n] < bias[n - 1]) n++;
      if (bias.subarray(n).some(v => Math.abs(v) > 2)) continue;
      for (let d = 0; d < n; d++) {
        const shift = roundDn(bias[d]) * sign;
        for (let j = 0; j < row.length; j++) {
          const i = base + d * outward + j * across;
          const dn = Math.min(meta.upper, Math.max(0, pixels[i] + shift));
          if (dn === meta.nodata || dn === pixels[i]) continue;
          paint(i, dn);
          changed++;
        }
      }
    }
  }
  side(first - width, 1, -width, w, top);
  side(first + w, width, 1, h, width - left - w);
  side(first + h * width, 1, width, w, height - top - h);
  side(first - 1, width, -1, h, left);
  return changed;
}

// Native mask membership also defines the halo used by the Python adapter.
// Match block_advanced.scaled_detail. Keep only a sliding band of horizontal
// sums and weights. Delaying normalization avoids bias around holes and edges.
const kernels = {
  7: [1, 6, 15, 20, 15, 6, 1],
  15: [1, 4, 10, 22, 43, 70, 92, 102, 92, 70, 43, 22, 10, 4, 1],
};
function scaledDetail(pixels: Uint16Array, flags: Uint8Array, width: number, scale: 7 | 15) {
  const weights = kernels[scale], radius = scale >> 1, height = pixels.length / width;
  const sums = new Float64Array(width * scale), counts = new Uint16Array(sums.length);
  const result = new Float64Array(pixels.length);
  for (let row = 0; row < height + radius; row++) {
    if (row < height) {
      const slot = (row % scale) * width;
      for (let x = 0; x < width; x++) {
        let sum = 0, count = 0;
        for (let u = Math.max(0, x-radius); u <= Math.min(width-1, x+radius); u++) {
          const i = row * width + u;
          if ((flags[i] & (VALID | MASK)) !== (VALID | MASK)) continue;
          const weight = weights[u-x+radius];
          sum += pixels[i] * weight;
          count += weight;
        }
        sums[slot+x] = sum;
        counts[slot+x] = count;
      }
    }
    const y = row - radius;
    if (y < 0) continue;
    for (let x = 0; x < width; x++) {
      const i = y * width + x;
      if (!(flags[i] & SELECTED)) continue;
      let sum = 0, count = 0;
      for (let v = Math.max(0, y-radius); v <= Math.min(height-1, row); v++) {
        const j = (v % scale) * width + x, weight = weights[v-y+radius];
        sum += sums[j] * weight;
        count += counts[j] * weight;
      }
      if (count) result[i] = pixels[i] - sum / count;
    }
  }
  return result;
}

export function prepareFineTune(pixels: Uint16Array, flags: Uint8Array, meta: FineTuneMeta) {
  const [, , width, height] = meta.box;
  const before = grayPixels(pixels, flags, meta.black, meta.white);
  const selected = new Uint32Array(flags.length);
  let selectedCount = 0;
  const detail = new Float64Array(pixels.length);
  const boundaryMean = new Float64Array(pixels.length);
  const boundaryCount = new Uint8Array(pixels.length);
  let sum = 0, count = 0;
  for (let i = 0; i < flags.length; i++) {
    if (!(flags[i] & SELECTED)) continue;
    selected[selectedCount++] = i;
    const x = i % width, y = Math.floor(i / width);
    const neighbors = [x > 0 ? i - 1 : -1, x + 1 < width ? i + 1 : -1,
      y > 0 ? i - width : -1, y + 1 < height ? i + width : -1];
    let n = 0, delta = 0, exterior = 0;
    for (const j of neighbors) {
      if (j < 0 || !(flags[j] & VALID)) continue;
      if (flags[j] & MASK) {
        delta += pixels[i] - pixels[j];
        n++;
      } else {
        exterior += pixels[j];
        boundaryCount[i]++;
      }
    }
    detail[i] = n ? delta / n : 0;
    if (boundaryCount[i]) {
      boundaryMean[i] = exterior / boundaryCount[i];
      sum += pixels[i] * boundaryCount[i] - exterior;
      count += boundaryCount[i];
    }
  }
  const contour = maskOutline(flags, width, height);
  const boundaryBefore = count ? sum / count : null;
  let cached: { scale: number; detail: Float64Array } | undefined;
  function render(params: FineTuneParams, patch?: Uint16Array, fade = false, native?: Uint16Array) {
    const scale = params.sharpness ? params.sharpScale ?? 3 : 3;
    let band: Float64Array = detail;
    if (scale !== 3) {
      if (cached?.scale !== scale) cached = { scale, detail: scaledDetail(pixels, flags, width, scale) };
      band = cached.detail;
    }
    const after = before.slice();
    let clipped = 0;
    let boundary = 0, invalid = false, changed = 0;
    const gain = 255 / (meta.white - meta.black);
    for (let k = 0; k < selectedCount; k++) {
      const i = selected[k];
      let dn: number;
      let rounded = 0;
      if (!patch || native) {
        let value = pixels[i] + band[i] * (params.sharpness / 100);
        if (params.contrast) value = meta.pivot + (value - meta.pivot) * (1 + params.contrast / 100);
        rounded = roundDn(value + params.brightness);
      }
      if (patch) {
        const [x, y, w] = meta.region;
        dn = patch[(Math.floor(i / width) + meta.box[1] - y) * w + i % width + meta.box[0] - x];
      } else {
        dn = Math.max(0, Math.min(meta.upper, rounded));
      }
      if (native) {
        native[i] = dn;
        if (dn !== pixels[i] && ((dn === 0 && rounded < 0) || (dn === meta.upper && rounded > meta.upper))) clipped++;
      }
      invalid ||= dn === meta.nodata;
      changed += Number(dn !== pixels[i]);
      const gray = (dn - meta.black) * gain;
      after[i * 4] = after[i * 4 + 1] = after[i * 4 + 2] = gray;
      boundary += (dn - boundaryMean[i]) * boundaryCount[i];
    }
    const exterior = fade && patch ? previewFade(pixels, flags, meta, params.brightness, (i, dn) => {
      const gray = (dn - meta.black) * gain;
      after[i * 4] = after[i * 4 + 1] = after[i * 4 + 2] = gray;
    }) : 0;
    return { after, clipped, invalid, changed, exterior, boundaryAfter: count ? boundary / count : null };
  }
  return { before, contour, boundaryBefore, render };
}
