"""Local two-arm, full-image SR. Production scene files are read-only."""
import json
import shlex
import shutil
import xml.etree.ElementTree as ET
from pathlib import Path

from backend.config import sr_runtime
from backend.pathguard import ensure_allowed, normalize_submit_path
from backend.services import local_exec, run_sr, scene_search

RUNNER = Path(__file__).resolve().parents[2] / "SR_code/variants/experiment_sr.py"

def submit(body):
    rt = sr_runtime()
    if rt.executor != "local" or rt.fake or not local_exec.available():
        raise ValueError("本地测试需要真实 local 执行器")
    if "report_for" in body:
        return submit_report(rt, body["report_for"])
    normalize = body.get("normalize_uint16", False)
    if type(normalize) is not bool:
        raise ValueError("normalize_uint16 必须是布尔值")
    sweep = body.get("dn_sweep", False)
    if type(sweep) is not bool:
        raise ValueError("dn_sweep 必须是布尔值")
    counts = {}
    limits = () if sweep else (("recursive", 0, 3), ("iterative", 1, 20))
    for mode, minimum, maximum in limits:
        n = body.get(mode)
        if type(n) is not int or not minimum <= n <= maximum:
            raise ValueError(f"{mode} 轮数须为 {minimum}～{maximum} 的整数")
        if n:
            counts[mode] = n
    raw = body.get("lq_path")
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("请选择 GF 场景目录")
    scene = ensure_allowed(normalize_submit_path(raw.strip()), kind="dir")
    if rt.locked_dir and scene != Path(rt.locked_dir).resolve():
        raise ValueError("目录不符合 SR_LOCKED_DIR")
    meta = ensure_allowed(scene / (scene.name + "_meta.xml"), kind="file")
    try:
        metadata = ET.parse(meta)
        solar = metadata.find(".//SolarAzimuth")
    except ET.ParseError as exc:
        raise ValueError(f"场景元数据格式错误：{exc}") from exc
    if solar is None:
        raise ValueError("元数据缺少 SolarAzimuth，无法选择 PAN")
    name = scene.name + ".tif" if solar.text else "PAN.tif"
    pinned = scene_search.gf07_pan_body(scene) if sweep else None
    source = ensure_allowed(pinned or scene / name, kind="file")
    if sweep:
        mask = Path(scene_search.derived_mask_path(scene))
        nosr = scene_search.repair_nosr_path(scene)
        for path in (mask, nosr):
            if ensure_allowed(path, kind="file") != path or path.parent != scene:
                raise ValueError("掩码和 NOSR 必须位于当前场景")
        dest = body.get("output_dir")
        if not isinstance(dest, str) or not dest.strip():
            raise ValueError("请选择已有的结果目录")
        parent = ensure_allowed(normalize_submit_path(dest.strip()), kind="dir")
        if rt.locked_dir and scene not in (parent, *parent.parents):
            raise ValueError("结果目录超出锁定场景")
        bits = (metadata.findtext(".//DataBits") or "").strip()
        if bits not in ("12", "14"):
            raise ValueError("五档试验需要元数据 DataBits 为 12 或 14")
        levels = [2**n - 1 for n in range(int(bits)-2, int(bits)+3)]
        counts = {"sweep": len(levels)}
        normalize = False
    if source.parent != scene or meta.parent != scene or (sweep and (source.name != (pinned.name if pinned else name) or meta.name != scene.name + "_meta.xml")):
        raise ValueError("输入与元数据必须位于同一场景")
    for script in (RUNNER, RUNNER.with_name("repair_sr.py"), RUNNER.with_name("code_0817_prod_slurm.py")):
        if not script.is_file() or not script.stat().st_size:
            raise ValueError(f"超分试验部署不完整，缺少或为空：{script}，请更新离线包和部署脚本")
    model = body.get("model")
    options = run_sr.options_for_model(model) if model is not None else None
    job = local_exec.reserve_job_id()
    products = scene / "sr_experiments" / str(job)
    if sweep:
        products = parent / f"dn_sweep_{job}"
    if products.parent.resolve() != products.parent or products.exists():
        raise ValueError("实验目录指向其他位置或任务目录已存在，拒绝覆盖")
    base = Path(rt.work_dir).resolve() / "sr_experiments" / str(job)
    base.mkdir(parents=True)
    shutil.copyfile(meta, base / "original.xml")
    stat = source.stat()
    data = dict(job=str(job), source=str(source), directory=str(products), counts=counts,
                revision=[stat.st_ino, stat.st_size, stat.st_mtime_ns],
                rows=[], finished=False, normalize_uint16=normalize)
    options_path = None
    if options is not None:
        data["model"] = model
        options_path = base / "espan_experiment.yml"
        options_path.write_text(options, encoding="utf8")
    if sweep:
        inputs = [source, nosr, mask, meta]
        data.update(levels=levels, mask=str(mask), nosr=str(nosr), scene=scene.name,
                    signatures={str(p): [p.stat().st_ino, p.stat().st_size, p.stat().st_mtime_ns] for p in inputs})
        config = run_sr.build_config_xml(dict(lq_path=str(scene), repair=True, mask_path=str(mask),
            repair_body_name="PAN.tif" if pinned else None, repair_nosr_name=nosr.name,
            options_yml=str(options_path) if options_path else None, cloud_limit=100, suffix="sr"))
        (base / "repair.xml").write_text(config, encoding="utf8")
    (base / "request.json").write_text(json.dumps(data), encoding="utf8")
    for mode in counts:
        if mode == "sweep":
            continue
        folder = base / mode
        folder.mkdir()
        config = run_sr.build_config_xml(dict(lq_path=str(folder), cloud_limit=100, suffix="sr",
                                             normalize_uint16=normalize,
                                             options_yml=str(options_path) if options_path else None))
        (folder / "config.xml").write_text(config, encoding="utf8")
    return launch(rt, base, data)


def submit_report(rt, previous):
    if not str(previous).isascii() or not str(previous).isdigit():
        raise ValueError("无效的历史任务编号")
    old = snapshot(int(previous))
    indices = sorted(r["index"] for r in old["rows"]
                     if r["mode"] == "iterative" and r["state"] == "COMPLETED")
    if not old["finished"] or not indices or len(indices) > 20:
        raise ValueError("请选择已结束且有迭代结果的试验")
    source = Path(old["source"])
    scene = ensure_allowed(source.parent, kind="dir")
    if rt.locked_dir and scene != Path(rt.locked_dir).resolve():
        raise ValueError("目录不符合 SR_LOCKED_DIR")
    root = Path(rt.work_dir).resolve() / "sr_experiments"
    folder = Path(old["directory"])
    if folder not in (scene / "sr_experiments" / str(previous), root / str(previous)):
        raise ValueError("历史结果目录不匹配")
    inputs = [folder / "baseline" / source.name] + [
        folder / "iterative" / f"{source.stem}_sr_round{i}.tif" for i in indices]
    if any(not p.is_file() or p.resolve() != p for p in inputs):
        raise ValueError("历史原图快照或迭代 TIF 缺失或已移位，无法补图")
    mask = Path(scene_search.derived_mask_path(scene))
    job = local_exec.reserve_job_id()
    base = root / str(job)
    base.mkdir(parents=True)
    data = dict(job=str(job), report_for=str(previous), source=str(inputs[0]),
                directory=str(folder / f"profiles_job_{job}"), rounds=indices,
                inputs=list(map(str, inputs)), model=old.get("model"), rows=[], counts={}, finished=False)
    if mask.is_file() and mask.parent == scene and mask.resolve() == mask:
        data["mask"] = str(mask)
    (base / "request.json").write_text(json.dumps(data), encoding="utf8")
    return launch(rt, base, data)


def launch(rt, base, data):
    job = int(data["job"])
    script = base / "experiment.sh"
    command = shlex.join([rt.python, str(RUNNER), str(base)])
    script.write_bytes(("#!/bin/bash\ncd " + shlex.quote(rt.bundle_dir) +
                        " || exit 1\nexec " + command + "\n").encode())
    local_exec.submit(str(script), job_id=job)
    return data


def cancel(job):
    script = Path(sr_runtime().work_dir).resolve() / "sr_experiments" / str(job) / "experiment.sh"
    if local_exec.job_for_script(script) != job:
        raise ValueError("无法确认本地试验进程，请刷新状态")
    if local_exec.status(job)["active"] and not local_exec.cancel(job):
        raise ValueError("停止失败，请刷新状态")
    return snapshot(job)


def snapshot(job):
    base = Path(sr_runtime().work_dir).resolve() / "sr_experiments" / str(job)
    path = base / "progress.json"
    data = json.loads((path if path.exists() else base / "request.json").read_text(encoding="utf8"))
    if not data["finished"]:
        status = local_exec.status(job)
        data["executor"] = status["state"]
        if not status["active"]:
            if path.exists():
                data = json.loads(path.read_text(encoding="utf8"))
            if not data["finished"]:
                log = base.parent.parent / f"experiment.{job}.out"
                cancelled = status["state"] == "CANCELLED"
                data.update(finished=True, cancelled=cancelled, executor=status["state"])
                if not cancelled:
                    reason = run_sr.task_failure_reason(dict(
                        job_id=job, batch_script=base / "experiment.sh", log_dir=log.parent,
                    ), status) if log.is_file() else None
                    data["error"] = f"执行器状态 {status['state']}，未收到完整结果，请检查 {log}"
                    if reason:
                        data["error"] = f"{reason}。{data['error']}"
                for row in data["rows"]:
                    if row["state"] == "RUNNING":
                        if cancelled:
                            row.update(state="CANCELLED")
                        else:
                            row.update(state="FAILED", error=data["error"])
    return data
