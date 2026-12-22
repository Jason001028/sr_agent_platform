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


MIN_AREA = 16  # Native mask pixels. Filter only after joining adjacent strips.


def mask_regions(mask, width, height, allow_empty=False):
    """8-connected horizontal runs. Only unfinished components cross strip boundaries."""
    import numpy as np
    previous, active, regions = [], {}, []
    mw, mh = mask.XSize, mask.YSize
    strip = max(1, min(256, 4000000 // mw))
    for start in range(0, mh, strip):
        block = mask.ReadAsArray(0, start, mw, min(strip, mh-start))
        if not previous and not block.any():
            continue
        for y, pixels in enumerate(block, start):
            edges = np.flatnonzero(np.diff(pixels != 0, prepend=False, append=False))
            current, i = [], 0
            for left, right in edges.reshape(-1, 2).tolist():
                while i < len(previous) and previous[i][1] < left:
                    i += 1
                j, links = i, {}
                while j < len(previous) and previous[j][0] <= right:
                    group = previous[j][2]
                    links[id(group)] = group
                    j += 1
                if links:
                    group = max(links.values(), key=len)
                    for key, other in links.items():
                        if other is group:
                            continue
                        group.extend(other)
                        del active[key]
                        for item in previous + current:
                            if item[2] is other:
                                item[2] = group
                else:
                    group = []
                    active[id(group)] = group
                group.append((y, left, right))
                current.append([left, right, group])
            live = {id(item[2]) for item in current}
            for key in list(active):
                if key not in live:
                    runs = active.pop(key)
                    if sum(b-a for _, a, b in runs) >= MIN_AREA:
                        regions.append(runs)
            previous = current
    regions.extend(r for r in active.values() if sum(b-a for _, a, b in r) >= MIN_AREA)
    if not regions and not allow_empty:
        raise ValueError("没有达到 16 像素的连通掩码区域")
    # Map half-open run boundaries to the PAN grid used by nearest-neighbour mask expansion.
    def scale(v, dst, src):
        return (2*v*dst + src-1) // (2*src)
    return [[(yy, scale(a, width, mw), scale(b, width, mw))
             for y, a, b in sorted(runs)
             for yy in range(scale(y, height, mh), scale(y+1, height, mh))]
            for runs in sorted(regions, key=min)]


def region_window(runs, width, height):
    left, right = min(a for _, a, _ in runs), max(b for _, _, b in runs)
    top, bottom = runs[0][0], runs[-1][0]+1
    mid = (top+bottom)//2
    line, _, _ = max(runs, key=lambda r: (r[2]-r[1], -abs(r[0]-mid)))
    side = max(64, int(1.5*max(right-left, bottom-top)))
    w, h = min(width, side), min(height, side)
    x = max(0, min(width-w, (left+right-w)//2))
    y = max(0, min(height-h, (top+bottom-h)//2))
    return x, y, w, h, line


def thumbnail(band, x, y, w, h, limit):
    ratio = min(1., limit/max(w, h))
    if ratio == 1:
        return band.ReadAsArray(x, y, w, h)
    return band.ReadAsArray(x, y, w, h, buf_xsize=max(1, round(w*ratio)),
                            buf_ysize=max(1, round(h*ratio)))


def region_mean(band, runs):
    total = count = 0
    for y, a, b in runs:
        total += float(band.ReadAsArray(a, y, b-a, 1).sum(dtype="float64"))
        count += b-a
    return total/count


def plot_profiles(output, window, bands, levels, runs, iteration=False):
    import matplotlib.pyplot as plt
    import numpy as np
    x, y, w, h, line = window
    images = [thumbnail(b, x, y, w, h, 768) for b in bands]
    curves = [b.ReadAsArray(x, line, w, 1)[0] for b in bands]
    means = [region_mean(b, runs) for b in bands]
    low, high = np.percentile(images[0], [1, 99])
    if low == high:
        low, high = max(0, low-100), high+100
    fig, axes = plt.subplots(2, len(levels), figsize=(max(6, 4*len(levels)), 6), squeeze=False,
                             gridspec_kw={"height_ratios": [2, 1]}, sharey="row")
    for i, level in enumerate(levels):
        top, bottom = axes[:, i]
        top.imshow(images[i+1], cmap="gray", vmin=low, vmax=high, interpolation="nearest",
                   extent=(x-.5, x+w-.5, y+h-.5, y-.5))
        top.axhline(line, color="#ff9933", lw=.8)
        label = "Round" if iteration else "Max DN"
        top.set_title("%s %d   |   ROI delta %+.2f" % (label, level, means[i+1]-means[0]))
        top.axis("off")
        for row, a, b in runs:
            if row == line:
                bottom.axvspan(a-.5, b-.5, color="#ff9933", alpha=.17)
        bottom.plot(np.arange(w)+x, curves[0], color="#777777", label="PAN input", lw=1.4)
        bottom.plot(np.arange(w)+x, curves[i+1], color="#007b89", label="SR", lw=.9)
        bottom.grid(alpha=.2)
        bottom.set_xlabel("Column (px)")
    axes[1, 0].set_ylabel("DN")
    axes[1, 0].legend(fontsize=8)
    fig.suptitle("%s   |   row %d   |   orange shading = ROI   |   display %.0f - %.0f"
                 % (output.stem, line, low, high))
    fig.tight_layout(rect=(0, 0, 1, .95))
    fig.savefig(str(output), dpi=180, format="jpg")
    plt.close(fig)
    return dict(profile=str(output), window=window, pixels=sum(b-a for _, a, b in runs),
                input_mean=means[0], results=[{("round" if iteration else "level"): l, "mean": m, "delta": m-means[0]}
                                             for l, m in zip(levels, means[1:])])


def reports(output, datasets, regions, data, save):
    import matplotlib.pyplot as plt
    import numpy as np
    from matplotlib.patches import Rectangle
    bands = [ds.GetRasterBand(1) for ds in datasets]
    width, height = bands[0].XSize, bands[0].YSize
    overview = thumbnail(bands[0], 0, 0, width, height, 1800)
    fig, ax = plt.subplots(figsize=(12, 12))
    low, high = np.percentile(overview, [1, 99])
    ax.imshow(overview, cmap="gray", vmin=low, vmax=high, extent=(0,width,height,0))
    ax.axis("off")
    overlay = np.zeros(overview.shape + (4,), dtype="uint8")
    folder = output / "profiles"
    folder.mkdir()
    stats = []
    for index, runs in enumerate(regions, 1):
        data["phase"] = "生成地块剖面 %d/%d" % (index, len(regions))
        save()
        window = region_window(runs, width, height)
        x, y, w, h, _ = window
        for row, a, b in runs:
            iy = row*overview.shape[0]//height
            ix = a*overview.shape[1]//width
            end = (b-1)*overview.shape[1]//width + 1
            overlay[iy, ix:end] = (255, 135, 20, 165)
        name = "ROI_%03d" % index
        ax.add_patch(Rectangle((x,y), w,h, fill=False, edgecolor="#ff9933", lw=1))
        ax.annotate(name, (x+w/2,y+h/2), xytext=(0,6), textcoords="offset points",
                    ha="center", color="white", fontsize=8, bbox=dict(fc="#00535a", ec="none"))
        rounds = data.get("rounds")
        labels = rounds or data["levels"]
        for start in range(0, len(labels), 5):
            suffix = "_p%d" % (start//5+1) if len(labels) > 5 else ""
            page = bands[:1] + bands[start+1:start+6]
            stats.append(plot_profiles(folder / (name+suffix+".jpg"), window, page,
                                       labels[start:start+5], runs, bool(rounds)))
    ax.imshow(overlay, extent=(0,width,height,0), interpolation="nearest")
    overview_path = output / "mask_overview.jpg"
    fig.savefig(str(overview_path), dpi=160, bbox_inches="tight")
    plt.close(fig)
    data.update(report=stats[0]["profile"], overview=str(overview_path), roi_count=len(regions))
    return stats


def iteration_report(data, save):
    import matplotlib
    matplotlib.use("Agg")
    from osgeo import gdal
    gdal.UseExceptions()
    output = Path(data["directory"])
    if output.parent.resolve() != output.parent:
        raise ValueError("历史目录已变化")
    datasets = []
    for name in data["inputs"]:
        if Path(name).resolve() != Path(name):
            raise ValueError("历史影像已移位")
        datasets.append(gdal.Open(name))
    width, height = datasets[0].RasterXSize, datasets[0].RasterYSize
    if any((ds.RasterXSize, ds.RasterYSize) != (width, height) for ds in datasets):
        raise ValueError("迭代影像和快照尺寸不一致")
    regions = []
    if data.get("mask"):
        mask = gdal.Open(data["mask"])
        if mask.RasterXSize <= width and mask.RasterYSize <= height:
            regions = mask_regions(mask.GetRasterBand(1), width, height, allow_empty=True)
    if regions:
        data["region_source"] = "使用当前场景掩码"
    else:
        side = min(width, height, 512)
        x, y = (width-side)//2, (height-side)//2
        regions = [[(row, x, x+side) for row in range(y, y+side)]]
        data["region_source"] = "无可用掩码，使用中心区域"
    output.mkdir()
    stats = reports(output, datasets, regions, data, save)
    data.pop("phase", None)
    (output / "summary.json").write_text(json.dumps(dict(data, finished=True, regions=stats)), encoding="utf8")


def sweep(base, data, save):
    import tempfile
    import xml.etree.ElementTree as ET
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot
    except ImportError as exc:
        raise RuntimeError("SR 推理环境需要安装 matplotlib：" + str(exc)) from exc
    from osgeo import gdal
    gdal.UseExceptions()
    output = Path(data["directory"])
    if output.parent.resolve() != output.parent:
        raise ValueError("结果目录已变化")
    required = sum(sig[1] for sig in data["signatures"].values())
    required += len(data["levels"]) * data["signatures"][data["source"]][1]
    if shutil.disk_usage(output.parent).free < required:
        raise ValueError("结果目录空间不足，无法保存输入副本和五档结果")
    output.mkdir()
    data["phase"] = "复制只读输入"
    save()
    with tempfile.TemporaryDirectory(dir=str(output)) as tmp:
        scene = Path(tmp) / data["scene"]
        scene.mkdir()
        for name, signature in data["signatures"].items():
            with open(name, "rb") as src, (scene / Path(name).name).open("xb") as dest:
                for step in range(2):
                    st = os.fstat(src.fileno())
                    if [st.st_ino, st.st_size, st.st_mtime_ns] != signature:
                        raise ValueError("输入已变化：" + name)
                    if not step:
                        shutil.copyfileobj(src, dest, 8*1024*1024)
        body = scene / Path(data["source"]).name
        mask = scene / Path(data["mask"]).name
        pan, m = gdal.Open(str(body)), gdal.Open(str(mask))
        regions = mask_regions(m.GetRasterBand(1), pan.RasterXSize, pan.RasterYSize)
        pan = m = None
        meta = scene / (scene.name + "_meta.xml")
        original_meta = meta.read_bytes()
        tree = ET.parse(str(base / "repair.xml"))
        for tag, path in (("DatarootLQ", scene), ("MaskPath", mask),
                          ("RepairNOSR", scene / Path(data["nosr"]).name)):
            tree.find(tag).text = str(path)
        node = ET.SubElement(tree.getroot(), "ExperimentMaxDN")
        script = Path(__file__).resolve()
        for index, level in enumerate(data["levels"], 1):
            data["phase"] = "独立回填 %d/5" % index
            target = output / ("PAN_dn%d.tif" % level)
            row = dict(mode="sweep", index=index, level=level, state="RUNNING", output=str(target))
            data["rows"].append(row)
            save()
            meta.write_bytes(original_meta)
            node.text = str(level)
            config = base / ("dn%d.xml" % level)
            tree.write(str(config), encoding="utf-8", xml_declaration=True)
            subprocess.run([sys.executable, str(script.with_name("repair_sr.py")), "-f", str(config),
                            "--sr-script", str(script.with_name("code_0817_prod_slurm.py"))], check=True)
            body.rename(target)
            body.with_name(body.stem + "_old_latest.tif").rename(body)
            row.update(state="COMPLETED")
            save()
        stats = reports(output, [gdal.Open(str(body))] + [gdal.Open(r["output"]) for r in data["rows"]],
                        regions, data, save)
    data.pop("phase", None)
    (output / "summary.json").write_text(json.dumps(dict(data, finished=True, regions=stats, min_mask_pixels=MIN_AREA)), encoding="utf8")


def run(base, process=execute, stats=measure):
    data = json.loads((base / "request.json").read_text(encoding="utf8"))

    def save():
        tmp = base / "progress.tmp"
        tmp.write_text(json.dumps(data, allow_nan=False), encoding="utf8")
        tmp.replace(base / "progress.json")

    if data.get("levels") or data.get("report_for"):
        try:
            if data.get("report_for"):
                iteration_report(data, save)
            else:
                sweep(base, data, save)
        except Exception as exc:
            traceback.print_exc()
            data["error"] = str(exc)
            if data["rows"] and data["rows"][-1]["state"] == "RUNNING":
                data["rows"][-1].update(state="FAILED", error=str(exc))
        data["finished"] = True
        save()
        return data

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
