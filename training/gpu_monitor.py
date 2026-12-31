"""Sample selected devices. Log compact rows locally and print once an hour."""
import argparse
import json
import math
from pathlib import Path
import subprocess
import time
from uuid import uuid4


def sample(gpus):
    result = subprocess.check_output(
        [
            "nvidia-smi",
            "-i",
            ",".join(map(str, gpus)),
            "--query-gpu=index,memory.used,utilization.gpu,temperature.gpu,power.draw",
            "--format=csv,noheader,nounits",
        ],
        text=True,
        timeout=5,
    )
    rows = []
    for line in result.splitlines():
        gpu, mem, *fields = line.split(",")
        row = dict(gpu=int(gpu), memory_mib=int(mem))
        for key, field in zip(("util_pct", "temp_c", "watts"), fields):
            try:
                value = float(field)
            except ValueError:
                continue
            if math.isfinite(value):
                row[key] = value
        rows.append(row)
    return rows


class Monitor:
    def __init__(self, path, gpus):
        self.path, self.gpus = path, gpus
        self.start = time.monotonic()
        self.next_print = 3600
        self.next_log = 0
        self.session = uuid4().hex

    def tick(self, metrics):
        elapsed = time.monotonic() - self.start
        try:
            readings = sample(self.gpus)
            peaks = metrics.setdefault("gpu_peak_mib", {})
            for row in readings:
                key = str(row["gpu"])
                peaks[key] = max(peaks.get(key, 0), row["memory_mib"])
            if elapsed >= self.next_log:
                with self.path.open("a", encoding="utf8") as f:
                    for r in readings:
                        print(
                            json.dumps(
                                dict(
                                    r,
                                    session=self.session,
                                    unix=time.time(),
                                    elapsed=round(elapsed, 2),
                                )
                            ),
                            file=f,
                        )
                self.next_log = elapsed + 30
            status = readings
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            metrics["monitor_error"] = str(exc)
            status = str(exc)
        if elapsed >= self.next_print:
            print(
                "[GPU]",
                time.strftime("%Y-%m-%d %H:%M:%S"),
                status,
                "peak MiB",
                metrics.get("gpu_peak_mib", {}),
                flush=True,
            )
            self.next_print = 3600 * (int(elapsed // 3600) + 1)


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--gpus", required=True)
    args = p.parse_args()
    args.out.mkdir(exist_ok=True, parents=True)
    monitor = Monitor(args.out / "gpu.jsonl", [int(i) for i in args.gpus.split(",")])
    metrics = {}
    while True:
        monitor.tick(metrics)
        time.sleep(30)
