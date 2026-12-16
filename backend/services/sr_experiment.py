"""Local two-arm, full-image SR. Production scene files are read-only."""
import json
import shlex
import shutil
import xml.etree.ElementTree as ET
from pathlib import Path

from backend.config import sr_runtime
from backend.pathguard import ensure_allowed, normalize_submit_path
from backend.services import local_exec, run_sr

RUNNER = Path(__file__).resolve().parents[2] / "SR_code/variants/experiment_sr.py"


def submit(body):
    rt = sr_runtime()
    if rt.executor != "local" or rt.fake or not local_exec.available():
        raise ValueError("本地测试需要真实 local 执行器")
    counts = {}
    for mode, maximum in (("recursive", 3), ("iterative", 20)):
        n = body.get(mode)
        if type(n) is not int or not 1 <= n <= maximum:
            raise ValueError(f"{mode} 轮数须为 1～{maximum} 的整数")
        counts[mode] = n
    raw = body.get("lq_path")
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("请选择 GF 场景目录")
    scene = ensure_allowed(normalize_submit_path(raw.strip()), kind="dir")
    if rt.locked_dir and scene != Path(rt.locked_dir).resolve():
        raise ValueError("目录不符合 SR_LOCKED_DIR")
    meta = ensure_allowed(scene / (scene.name + "_meta.xml"), kind="file")
    try:
        solar = ET.parse(meta).find(".//SolarAzimuth")
    except ET.ParseError as exc:
        raise ValueError(f"场景元数据格式错误：{exc}") from exc
    if solar is None:
        raise ValueError("元数据缺少 SolarAzimuth，无法选择 PAN")
    name = scene.name + ".tif" if solar.text else "PAN.tif"
    source = ensure_allowed(scene / name, kind="file")
    if source.parent != scene or meta.parent != scene:
        raise ValueError("输入与元数据必须位于同一场景")
    job = local_exec.reserve_job_id()
    products = scene / "sr_experiments" / str(job)
    if products.parent.resolve() != products.parent or products.exists():
        raise ValueError("实验目录指向其他位置或任务目录已存在，拒绝覆盖")
    base = Path(rt.work_dir).resolve() / "sr_experiments" / str(job)
    base.mkdir(parents=True)
    shutil.copyfile(meta, base / "original.xml")
    stat = source.stat()
    data = dict(job=str(job), source=str(source), directory=str(products), counts=counts,
                revision=[stat.st_ino, stat.st_size, stat.st_mtime_ns],
                rows=[], finished=False)
    (base / "request.json").write_text(json.dumps(data), encoding="utf8")
    for mode in counts:
        folder = base / mode
        folder.mkdir()
        config = run_sr.build_config_xml(dict(lq_path=str(folder), cloud_limit=100, suffix="sr"))
        (folder / "config.xml").write_text(config, encoding="utf8")
    script = base / "experiment.sh"
    command = shlex.join([rt.python, str(RUNNER), str(base)])
    script.write_bytes(("#!/bin/bash\ncd " + shlex.quote(rt.bundle_dir) +
                        " || exit 1\nexec " + command + "\n").encode())
    local_exec.submit(str(script), job_id=job)
    return data


def snapshot(job):
    base = Path(sr_runtime().work_dir).resolve() / "sr_experiments" / str(job)
    path = base / "progress.json"
    data = json.loads((path if path.exists() else base / "request.json").read_text(encoding="utf8"))
    if not data["finished"]:
        status = local_exec.status(job)
        if not status["active"]:
            if path.exists():
                data = json.loads(path.read_text(encoding="utf8"))
            if not data["finished"]:
                data.update(finished=True, error=f"执行器状态 {status['state']}，未收到完整结果，请检查 experiment.{job}.out")
                for row in data["rows"]:
                    if row["state"] == "RUNNING":
                        row.update(state="FAILED", error=data["error"])
    return data
