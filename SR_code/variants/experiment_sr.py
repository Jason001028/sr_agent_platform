"""Run each round in a fresh model process, using the same local GPU lease as repair."""
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import traceback


def infer(folder, source, target, mode):
    import cv2
    from osgeo import gdal
    from repair_sr import gpu_execution_lease, inference_errors
    sys.path.insert(0, str(Path.cwd()))
    import utils.util as util

    gdal.UseExceptions()
    def write(image, path, **kwargs):
        h, w = image.shape
        if mode == "iterative":
            image = cv2.resize(image, (w // 2, h // 2), interpolation=cv2.INTER_CUBIC)
        h, w = image.shape
        ds = gdal.GetDriverByName("GTiff").Create(str(target), w, h, 1, gdal.GDT_UInt16,
                                                 options=["BIGTIFF=IF_SAFER"])
        ds.GetRasterBand(1).WriteArray(image)
        ds.FlushCache()

    # All metadata/log writes stay within the private arm directory.
    shutil.copyfile(folder.parent / "original.xml", folder / (mode + "_meta.xml"))
    util.get_l1_pan_tif_rcsc = lambda *args: str(source)
    util.resize_by_sat_rcsc_2 = lambda image, *args: image
    util.writeTiff = write
    script = Path(__file__).with_name("code_0817_prod_slurm.py")
    sys.argv = [str(script), "-f", str(folder / "config.xml")]
    with gpu_execution_lease():
        try:
            runpy.run_path(str(script), run_name="__main__")
        except SystemExit as exc:
            if exc.code:
                raise
    errors = inference_errors(folder)
    if errors:
        raise RuntimeError(errors[0])


def measure(path):
    from osgeo import gdal
    gdal.UseExceptions()
    gdal.SetConfigOption("GDAL_PAM_ENABLED", "NO")
    ds = gdal.Open(str(path))
    band = ds.GetRasterBand(1)
    if ds.RasterCount != 1 or band.DataType not in (gdal.GDT_Byte, gdal.GDT_UInt16):
        raise ValueError("仅支持单波段 Byte / UInt16 PAN")
    low, high, mean, std = band.ComputeStatistics(False)
    return dict(width=ds.RasterXSize, height=ds.RasterYSize, minimum=low, maximum=high,
                mean=mean, std=std)


def execute(folder, source, target, mode):
    log = folder / target.with_suffix(".log").name
    with log.open("wb") as stream:
        result = subprocess.run([sys.executable, __file__, str(folder), str(source),
                                 str(target), mode], stdout=stream, stderr=subprocess.STDOUT)
    if result.returncode or not target.is_file():
        raise RuntimeError(f"推理退出码 {result.returncode}，未通过产物检查，详见 {log}")


def stage_source(base, data):
    source = Path(data["source"])
    folder = base / "baseline"
    folder.mkdir()
    target = folder / source.name
    if shutil.disk_usage(base).free < data["revision"][1] + 1048576:
        raise ValueError("磁盘空间不足，无法保存原图快照")
    partial = target.with_suffix(".partial.tif")
    with source.open("rb") as stream, partial.open("xb") as output:
        def check():
            stat = os.fstat(stream.fileno())
            if [stat.st_ino, stat.st_size, stat.st_mtime_ns] != data["revision"]:
                raise ValueError("提交后原图已变化，请核对场景后重新提交")
        check()
        shutil.copyfileobj(stream, output, 8 * 1024 * 1024)
        check()
    partial.replace(target)
    return target


def check_capacity(folder, previous, w, h):
    if shutil.disk_usage(folder).free < w * h * 2 + 1048576:
        raise ValueError("剩余磁盘空间不足")
    # Both arms materialize the full 2x UInt16 raster before any resizing.
    info = Path("/proc/meminfo")
    if info.is_file():
        for line in info.read_text().splitlines():
            if line.startswith("MemAvailable:"):
                available = int(line.split()[1]) * 1024
                if previous["width"] * previous["height"] * 8 > available:
                    raise ValueError("可用内存不足以容纳本轮 2× 全图，已停止本组")
                break


def run(base, process=execute, stats=measure):
    data = json.loads((base / "request.json").read_text(encoding="utf8"))

    def save():
        tmp = base / "progress.tmp"
        tmp.write_text(json.dumps(data, allow_nan=False), encoding="utf8")
        tmp.replace(base / "progress.json")

    try:
        # Older queued requests kept all products under the job work directory.
        products = Path(data.get("directory", base))
        if products != base:
            expected = Path(data["source"]).parent / "sr_experiments" / base.name
            if products != expected or products.parent.resolve() != expected.parent:
                raise ValueError("实验输出目录不在原始场景内")
            products.parent.mkdir(exist_ok=True)
            products.mkdir()
        original = stage_source(products, data)
        data["baseline"] = stats(original)
        for mode, count in data["counts"].items():
            folder = products / mode
            if products != base:
                folder.mkdir()
            source, previous = original, data["baseline"]
            for index in range(1, count + 1):
                target = folder / f"{original.stem}_sr_round{index}.tif"
                row = dict(mode=mode, index=index, state="RUNNING", output=str(target))
                data["rows"].append(row)
                save()
                try:
                    factor = 2 if mode == "recursive" else 1
                    w, h = previous["width"] * factor, previous["height"] * factor
                    check_capacity(folder, previous, w, h)
                    partial = target.with_suffix(".partial.tif")
                    process(base / mode, source, partial, mode)
                    current = stats(partial)
                    if (current["width"], current["height"]) != (w, h):
                        raise ValueError(f"产物尺寸异常，应为 {w} × {h}")
                    partial.replace(target)
                    row.update(state="COMPLETED", stats=current)
                    source, previous = target, current
                except Exception as exc:
                    row.update(state="FAILED", error=str(exc))
                    traceback.print_exc()
                    break
                finally:
                    save()
    except Exception as exc:
        data["error"] = str(exc)
        traceback.print_exc()
    data["finished"] = True
    save()
    return data


if __name__ == "__main__":
    if len(sys.argv) == 2:
        result = run(Path(sys.argv[1]))
        sys.exit(int("error" in result or any(r["state"] == "FAILED" for r in result["rows"])))
    else:
        infer(Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[4])
