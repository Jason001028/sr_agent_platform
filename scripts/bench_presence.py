"""Local 60k strip benchmark. Run with python -m scripts.bench_presence."""
from pathlib import Path
import time
import tempfile
import numpy as np
import tifffile
import psutil
from backend.services.structured_corruption import NativeStripWindows, Options, detect
from backend.services.raster_window import SparseStrips, RasterInfo
from backend.services.preview_jpg import probe_tiff


def run(path, case, presence):
    size = 60000
    info = RasterInfo(size, size, 1, 'uint16', None, 'strip', 'NONE', (size, 16), ())
    strips = SparseStrips.open(path, probe_tiff(path))
    diag = {}

    class CountingStrips(SparseStrips):
        def read(self, *args, **kwargs):
            data = super().read(*args, **kwargs)
            diag['patchBytes'] = diag.get('patchBytes', 0) + data.nbytes
            return data

        def read_contiguous_rows(self, *args, **kwargs):
            data = super().read_contiguous_rows(*args, **kwargs)
            diag['bytes'] = diag.get('bytes', 0) + data.nbytes
            return data

    strips = CountingStrips(**vars(strips))
    start, cpu = time.perf_counter(), time.process_time()
    with NativeStripWindows(path, info, strips, lambda: None, full_scene=True) as read:
        kwargs = dict(presence=True) if presence else {}
        result = detect(read, (0, 0, size, size), Options(), diagnostics=diag, **kwargs)
    print(case, round(time.perf_counter()-start, 4), round(time.process_time()-cpu, 4),
          psutil.Process().memory_info().peak_wset, diag, result if presence else len(result), flush=True)


if __name__ == '__main__':
    import sys
    import subprocess
    if len(sys.argv) > 1:
        run(Path(sys.argv[1]), sys.argv[2], sys.argv[2] != 'baseline')
        sys.exit()
    Path('work').mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir='work') as temp:
        path = Path(temp)/'PAN.tif'
        data = tifffile.memmap(path, shape=(60000, 60000), dtype='uint16', bigtiff=True, rowsperstrip=16)
        rng = np.random.default_rng(17)
        for y in range(0, 60000, 120):
            data[y:y+120] = rng.integers(1900, 2101, (120, 60000), dtype=np.uint16)
        data.flush()
        for case, pos in [('T01', 100), ('T02', 30000), ('T03', 59950), ('T04', None)]:
            if pos:
                box = np.s_[pos:pos+12, pos:pos+8]
                saved = data[box].copy()
                data[box] = 65535
                data.flush()
            for label in (['baseline', case] if case == 'T01' else [case]):
                subprocess.run([sys.executable, '-m', 'scripts.bench_presence', str(path), label], check=True)
            if pos:
                data[box] = saved
        del data
