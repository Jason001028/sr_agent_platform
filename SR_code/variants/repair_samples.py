"""Native PAN sample operations shared by SR and the fine-tune panel."""
import numpy as np

VALID, MASK, SELECTED = 1, 2, 4


class FineTuneConflict(ValueError):
    pass


def array(band, box):
    x, y, w, h = box
    values = band.ReadAsArray(x, y, w, h)
    if values is None or values.shape != (h, w):
        raise ValueError('无法完整读取原生 TIFF 窗口')
    return values


def sharpen_detail(pixels, flags, target):
    original = pixels[target]
    h, w = pixels.shape
    data = np.pad(pixels, 1)
    available = np.pad((flags & (MASK | VALID)) == (MASK | VALID), 1)
    detail = np.zeros(original.shape, dtype=np.float64)
    neighbors = np.zeros(original.shape, dtype=np.uint8)
    for dx, dy in ((0, 1), (2, 1), (1, 0), (1, 2)):
        use = available[dy:dy + h, dx:dx + w][target]
        other = data[dy:dy + h, dx:dx + w][target]
        detail[use] += original[use].astype(np.int32) - other[use]
        neighbors += use
    return detail / np.maximum(neighbors, 1)
