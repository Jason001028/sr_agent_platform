#!/opt/sr-venv/bin/python
"""Read-only EL7 GPU incident snapshot. Only writes a new local report."""
import argparse
import json
import os
import platform
import re
import subprocess
import tempfile
from collections import deque
from datetime import datetime
from pathlib import Path

EXP = "/run/media/root/SSD/workspace/wangrz/sr-sft/experiments/4b-v5-full-20261230-175501"
KERNEL = r"NVRM|Xid|fallen off|PCIe|AER:|GPU|oom|killed process|hardware error|IOMMU"
ERROR = r"error|exception|traceback|timeout|NCCL|out of memory|failed|watchdog|exit status|Verified "


def run(args, seconds=10):
    # Never wait indefinitely after SIGKILL if a driver call is stuck in D state.
    try:
        proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                stdin=subprocess.DEVNULL, env=dict(os.environ, LC_ALL="C"))
    except OSError as exc:
        return "unavailable", str(exc)
    try:
        out = proc.communicate(timeout=seconds)[0]
        return proc.returncode, out.decode(errors="replace")
    except subprocess.TimeoutExpired as exc:
        proc.kill()
        proc.stdout.close()
        proc.poll()
        return "timeout", (exc.output or b"").decode(errors="replace")


def records(path, log):
    bad = 0
    try:
        with path.open(encoding="utf8", errors="replace") as f:
            for line in f:
                try:
                    row = json.loads(line)
                    if isinstance(row, dict):
                        yield row
                    else:
                        bad += 1
                except ValueError:
                    bad += 1
    except OSError as exc:
        log(str(exc))
    if bad:
        log(f"{path.name} 跳过 {bad} 条无效记录")


def checkpoint(folder, ranks, log):
    files = ["adapter_config.json", "adapter_model.safetensors", "optimizer.pt",
             "scheduler.pt", "trainer_state.json"]
    files += (["rng_state.pth"] if ranks == 1 else
              [f"rng_state_{i}.pth" for i in range(ranks)])
    problems = []
    for name in files:
        path = folder / name
        try:
            size = path.stat().st_size
            log(f"  {name}  {size:,} bytes")
            if not size or not path.is_file():
                problems.append(name)
            elif name.endswith(".json"):
                data = json.loads(path.read_bytes())
                if not isinstance(data, dict) or not data:
                    problems.append(name)
                elif name == "trainer_state.json":
                    step = data.get("global_step")
                    log(f"  global_step={step} max_steps={data.get('max_steps')}")
                    if folder.name != f"checkpoint-{step}":
                        problems.append("global_step")
        except (OSError, ValueError) as exc:
            problems.append(name)
            log(f"  {exc}")
    return ", ".join(problems) or "文件初检通过（未加载权重或优化器）"


def collect(a, log):
    root = a.exp
    summary = []
    log(f"采集时间 {datetime.now().astimezone().isoformat()}  主机 {platform.node()}")
    log(f"实验 {root}  日志窗口 {a.since} 至 {a.until}（服务器本地时间）")

    def probe(cmd, pattern=None, lines=100):
        log("\n$ " + " ".join(cmd))
        status, output = run(cmd)
        rows = output.splitlines()
        if pattern and status == 0:
            rows = [s for s in rows if re.search(pattern, s, re.I)]
        log(f"[exit={status}]")
        log("\n".join(rows[-lines:]) or "无匹配输出")
        if status != 0:
            summary.append(f"{' '.join(cmd[:3])} 返回 {status}")
        return rows

    log("\n[1-2] 内核与时间窗口")
    kernel = probe(["dmesg", "-T"], KERNEL)
    window = probe(["journalctl", "-k", "--since", a.since, "--until", a.until,
                    "--no-pager"], KERNEL, 200)
    for label, rows in (("内核缓冲区", kernel), ("指定窗口", window)):
        hits = [s for s in rows if re.search(r"NVRM:.*Xid|fallen off the bus", s, re.I)]
        if hits:
            summary.append(label + " 最近的 Xid/掉卡记录\n" + "\n".join(hits[-5:]))

    log("\n[3] PCIe 设备")
    probe(["lspci", "-Dnn"], "NVIDIA")
    probe(["lspci", "-vv", "-s", a.bus])
    log("\n[4] 各卡独立查询，核对 PCI 地址，索引可能变化")
    for gpu in ("0", "1", "2", "3", a.bus):
        probe(["nvidia-smi", "-i", gpu,
               "--query-gpu=index,pci.bus_id,name,memory.used,utilization.gpu,temperature.gpu,power.draw",
               "--format=csv"])
    log("\n[5] 训练进程")
    probe(["ps", "-eo", "pid,ppid,stat,etime,%cpu,%mem,args"],
          r"training\.(finetune|swift_compat)|torch\.distributed\.run|torchrun")
    log("\n[6] 断点文件")
    ck = root / "checkpoints"
    ranks = 3
    try:
        ranks = len(json.loads((root / "config.json").read_bytes())["gpus"])
    except (OSError, ValueError, TypeError, KeyError):
        log("无法读取配置，按三卡检查")
    folders = sorted((p for p in ck.glob("checkpoint-*")
                      if p.is_dir() and p.name[11:].isdigit()),
                     key=lambda p: int(p.name[11:]), reverse=True)
    if not folders:
        summary.append("未找到 checkpoint 目录，请核对实验路径")
    for folder in folders:
        log(str(folder))
        summary.append(f"{folder.name}  {checkpoint(folder, ranks, log)}")

    log("\n[7] 训练进度与异常")
    step = None
    for row in records(ck / "logging.jsonl", log):
        step = row.get("global_step/max_steps", row.get("global_step", step))
    summary.append(f"最后记录步数 {step if step is not None else '未知'}")
    for name in ("training.log", "launcher.log"):
        path = root / name
        try:
            log(f"{name} 最后修改 {datetime.fromtimestamp(path.stat().st_mtime)}")
            with path.open(encoding="utf8", errors="replace") as f:
                matches = deque((s.strip()[:500] for s in f if re.search(ERROR, s, re.I)), 40)
            log("\n".join(matches) or "无匹配异常")
        except OSError as exc:
            log(str(exc))
    log("\n[8] 最近六条成功采样")
    latest = {}
    tail = deque(maxlen=6)
    for row in records(root / "gpu.jsonl", log):
        try:
            stamp = datetime.fromtimestamp(float(row["unix"]))
            latest[str(row["gpu"])] = stamp
            tail.append(f"{stamp} {row}")
        except (KeyError, ValueError, TypeError, OverflowError, OSError):
            continue
    log("\n".join(tail) or "无有效 GPU 采样")
    for gpu, stamp in sorted(latest.items()):
        summary.append(f"GPU {gpu} 最后成功采样 {stamp}")
    log("\n===== 排查摘要 =====\n" + "\n".join(summary))
    log("采样中断时间仅供定位。断点初检不代表可直接续训。")


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--exp", type=Path, default=Path(EXP))
    p.add_argument("--since", default="2026-12-30 23:50:00")
    p.add_argument("--until", default="2026-12-31 01:00:00")
    p.add_argument("--bus", default="0000:92:00.0")
    p.add_argument("--out", type=Path, default=Path.cwd(), help="existing report directory")
    a = p.parse_args()
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf8", dir=a.out, delete=False,
            prefix=datetime.now().strftime("gpu-incident-%Y%m%d-%H%M%S-"), suffix=".txt") as f:
        def log(s):
            print(s, file=f, flush=True)
            print(s, flush=True)
        log("报告 " + f.name)
        collect(a, log)
        log("报告 " + f.name)


if __name__ == "__main__":
    main()
