import type { FineTuneMeta, FineTuneParams } from './fineTune';

const VALID = 1, MASK = 2, SELECTED = 4;

function maskOutline(flags: Uint8Array, width: number, height: number): string {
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

function grayPixels(values: Uint16Array, flags: Uint8Array, black: number, white: number) {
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

// Native mask membership also defines the halo used by the Python adapter.
export function prepareFineTune(pixels: Uint16Array, flags: Uint8Array, meta: FineTuneMeta) {
  const [, , width, height] = meta.box;
  const before = grayPixels(pixels, flags, meta.black, meta.white);
  const selected: number[] = [];
  const detail = new Float64Array(pixels.length);
  const boundaryMean = new Float64Array(pixels.length);
  const boundaryCount = new Uint8Array(pixels.length);
  let sum = 0, count = 0;
  for (let i = 0; i < flags.length; i++) {
    if (!(flags[i] & SELECTED)) continue;
    selected.push(i);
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
  function render(params: FineTuneParams) {
    const after = before.slice();
    let boundary = 0, invalid = false, changed = 0;
    const gain = 255 / (meta.white - meta.black);
    for (const i of selected) {
      let value = pixels[i] + detail[i] * (params.sharpness / 100);
      if (params.contrast) value = meta.pivot + (value - meta.pivot) * (1 + params.contrast / 100);
      const dn = Math.max(0, Math.min(meta.upper, roundDn(value + params.brightness)));
      invalid ||= dn === meta.nodata;
      changed += Number(dn !== pixels[i]);
      const gray = (dn - meta.black) * gain;
      after[i * 4] = after[i * 4 + 1] = after[i * 4 + 2] = gray;
      boundary += (dn - boundaryMean[i]) * boundaryCount[i];
    }
    return { after, invalid, changed, boundaryAfter: count ? boundary / count : null };
  }
  return { before, contour, boundaryBefore, render };
}
