"""Run each round in a fresh model process, using the same local GPU lease as repair."""
from concurrent.futures import ThreadPoolExecutor
import ctypes
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import threading
import traceback

GPUS = {"recursive": 1, "iterative": 2}
MIN_FREE_MIB = 4096  # One model replica plus the production script's safety margin.


def check_gpu(mode):
    gpu = GPUS[mode]
    query = subprocess.run(["nvidia-smi", "-i", str(gpu), "--query-gpu=index,pci.bus_id,memory.free",
                            "--format=csv,noheader,nounits"], stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, timeout=10)
    output = query.stdout.decode(errors="replace").strip()
    if query.returncode:
        raise RuntimeError(f"无法查询 GPU {gpu}：{output[:300]}")
    index, bus, free = [part.strip() for part in output.split(",")]
    if int(index) != gpu or int(free) < MIN_FREE_MIB:
        raise RuntimeError(f"GPU {gpu} 不可用或显存不足（剩余 {free} MiB，至少需要 {MIN_FREE_MIB} MiB）")
    return bus


def verify_device(mode):
    # CUDA renumbers the one visible card to logical device 0. Verify its PCI address
    # before importing the bundle, since CUDA and nvidia-smi numbering can differ.
    bus = check_gpu(mode)
    driver = ctypes.CDLL("libcuda.so.1")
    count = ctypes.c_int()
    actual = ctypes.create_string_buffer(32)
    if (driver.cuInit(0) or driver.cuDeviceGetCount(ctypes.byref(count)) or count.value != 1
            or driver.cuDeviceGetPCIBusId(actual, len(actual), 0)
            or actual.value.decode().lower().lstrip("0") != bus.lower().lstrip("0")):
        raise RuntimeError(f"CUDA 设备与物理 GPU {GPUS[mode]} ({bus}) 不一致，停止推理")
    print(f"{mode}: GPU {GPUS[mode]} PCI {bus}", flush=True)


def infer(folder, source, target, mode):
    verify_device(mode)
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
    env = dict(os.environ, CUDA_DEVICE_ORDER="PCI_BUS_ID", CUDA_VISIBLE_DEVICES=str(GPUS[mode]))
    with log.open("wb") as stream:
        result = subprocess.run([sys.executable, __file__, str(folder), str(source),
                                 str(target), mode], env=env, stdout=stream, stderr=subprocess.STDOUT)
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


def check_capacity(folder, previous, w, h, reserved):
    if shutil.disk_usage(folder).free < w * h * 2 + sum(disk for disk, ram in reserved.values()) + 1048576:
        raise ValueError("剩余磁盘空间不足")
    # Both arms materialize the full 2x UInt16 raster before any resizing.
    info = Path("/proc/meminfo")
    if info.is_file():
        for line in info.read_text().splitlines():
            if line.startswith("MemAvailable:"):
                available = int(line.split()[1]) * 1024
                if previous["width"] * previous["height"] * 8 + sum(ram for disk, ram in reserved.values()) > available:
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
        if process is execute and "counts" in data:
            for mode in data["counts"]:
                check_gpu(mode)
        data["phase"] = "复制原图快照"
        save()
        original = stage_source(products, data)
        data["phase"] = "统计原图 DN"
        save()
        data["baseline"] = stats(original)
        data.pop("phase")
        lock = threading.Lock()
        reserved = {}

        def arm(mode, count):
            folder = products / mode
            if products != base:
                folder.mkdir()
            source, previous = original, data["baseline"]
            for index in range(1, count + 1):
                target = folder / f"{original.stem}_sr_round{index}.tif"
                row = dict(mode=mode, gpu=GPUS[mode], index=index, state="RUNNING", output=str(target))
                factor = 2 if mode == "recursive" else 1
                w, h = previous["width"] * factor, previous["height"] * factor
                try:
                    with lock:
                        data["rows"].append(row)
                        check_capacity(folder, previous, w, h, reserved)
                        reserved[mode] = (w * h * 2, previous["width"] * previous["height"] * 8)
                        save()
                    partial = target.with_suffix(".partial.tif")
                    process(base / mode, source, partial, mode)
                    current = stats(partial)
                    if (current["width"], current["height"]) != (w, h):
                        raise ValueError(f"产物尺寸异常，应为 {w} × {h}")
                    partial.replace(target)
                    with lock:
                        row.update(state="COMPLETED", stats=current)
                    source, previous = target, current
                except Exception as exc:
                    with lock:
                        row.update(state="FAILED", error=str(exc))
                    traceback.print_exc()
                    break
                finally:
                    with lock:
                        reserved.pop(mode, None)
                        save()

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(arm, mode, count) for mode, count in data["counts"].items()]
            for future in futures:
                future.result()
    except Exception as exc:
        data["error"] = str(exc)
        traceback.print_exc()
    data["finished"] = True
    save()
    return data


if __name__ == "__main__":
    if len(sys.argv) == 2:
        os.environ["CUDA_VISIBLE_DEVICES"] = ""  # Only the per-arm children run inference.
        result = run(Path(sys.argv[1]))
        sys.exit(int("error" in result or any(r["state"] == "FAILED" for r in result["rows"])))
    else:
        infer(Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[4])
