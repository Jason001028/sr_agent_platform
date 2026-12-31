"""Attach to the existing 4B Full run, then train 9B on GPUs 1,2,3 only."""
import argparse
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

from training.experiment import fingerprint, offline, profile, read, save
from training.finetune import state

PY = sys.executable
GPUS = [1, 2, 3]
POLL = 60
STALL = 3600


def log(*args):
    print(time.strftime("%F %T"), *args, flush=True)


def require(ok, reason):
    if not ok:
        raise RuntimeError(reason)


def matches(cmd, module, flag, path):
    return any(cmd[i:i+2] == ["-m", module] for i in range(len(cmd))) and any(
        cmd[i:i+2] == [flag, str(path)] for i in range(len(cmd)))


def processes(exp):
    found = []
    for p in Path("/proc").glob("[0-9]*/cmdline"):
        try:
            cmd = os.fsdecode(p.read_bytes()).split("\0")
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            continue
        if matches(cmd, "training.finetune", "--output", exp):
            found.append((int(p.parent.name), "launcher"))
        elif matches(cmd, "torch.distributed.run", "--output_dir", exp / "checkpoints"):
            found.append((int(p.parent.name), "torchrun"))
        elif matches(cmd, "training.swift_compat", "--output_dir", exp / "checkpoints"):
            found.append((int(p.parent.name), "worker"))
    return found


def healthy(uuids, idle=False):
    try:
        cmd = ["nvidia-smi", "-i", "1,2,3", "--query-gpu=index,uuid,memory.used",
               "--format=csv,noheader,nounits"]
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        try:
            data = p.communicate(timeout=12)[0].decode(errors="replace")
        except subprocess.TimeoutExpired:
            p.kill()
            p.stdout.close()
            p.poll()
            log("nvidia-smi timeout")
            return False
        if p.returncode:
            log("GPU query failed", data[:300])
            return False
        readings = {}
        for line in data.strip().splitlines():
            i, uuid, used = [s.strip() for s in line.split(",")]
            readings[int(i)] = (uuid, int(used))
        return all(readings[i][0] == uid and (not idle or readings[i][1] <= 1024)
                   for i, uid in zip(GPUS, uuids))
    except (OSError, ValueError, KeyError) as exc:
        log("GPU query error", exc)
        return False


def latest(exp):
    dirs = [d for d in (exp / "checkpoints").glob("checkpoint-*")
            if d.is_dir() and d.name[11:].isdigit()]
    require(dirs, f"No checkpoint to resume in {exp}")
    path = max(dirs, key=lambda d: int(d.name[11:]))
    info = state(path)
    require(0 < info["global_step"] < info["max_steps"], "Not a resumable checkpoint")
    for i in range(3):
        require((path / f"rng_state_{i}.pth").stat().st_size, "Missing RNG state")
    return path


def verified(exp, stage):
    path = exp / "training_metrics.json"
    if not path.exists():
        return False
    m = read(path)
    if m.get("status") != "verified":
        return False
    ck = Path(m["checkpoint"])
    require(m["stage"] == stage and ck.parent == exp / "checkpoints", "Wrong experiment")
    info = read(ck / "trainer_state.json")
    require(m["step"] == info["global_step"] == info["max_steps"] > 0, "Incomplete training")
    require(fingerprint(ck / "adapter_model.safetensors") == m["adapter_sha256"],
            "Adapter hash mismatch")
    return True


def stop_ddp(exp):
    # Signal only the exact experiment's elastic agent, never arbitrary Python workers.
    targets = [pid for pid, role in processes(exp) if role == "torchrun"]
    require(len(targets) == 1, "No unique torchrun parent. Manual inspection required")
    pid = targets[0]
    require((pid, "torchrun") in processes(exp), "PID changed")
    log("TERM torchrun", pid, exp)
    os.kill(pid, signal.SIGTERM)


def watch(exp, stage, uuids, child, recover):
    bad = 0
    last = None
    changed = time.monotonic()
    while True:
        if child is not None:
            child.poll()
        if not processes(exp) and (child is None or child.poll() is not None):
            if verified(exp, stage):
                log("VERIFIED", exp)
                return True
            require(recover, f"Exited without verification: {exp}")
            return False
        path = exp / "checkpoints/logging.jsonl"
        marker = path.stat().st_mtime_ns if path.exists() else None
        if marker != last:
            last, changed = marker, time.monotonic()
            log("progress", exp.name, time.ctime(path.stat().st_mtime))
        bad = 0 if healthy(uuids) else bad + 1
        if bad >= 3 or time.monotonic() - changed > STALL:
            log("ALERT failing GPU probes:", bad, "seconds without metrics:",
                int(time.monotonic() - changed))
            require(recover, "Auto-stop disabled")
            if (exp / "checkpoints/logging.jsonl").exists() and (
                exp / "checkpoints/logging.jsonl"
            ).stat().st_mtime_ns != marker:
                continue
            stop_ddp(exp)
            for _ in range(18):
                time.sleep(10)
                if child is not None:
                    child.poll()
                if not processes(exp):
                    return verified(exp, stage)
            raise RuntimeError("Workers still alive. No new training started")
        time.sleep(POLL)


def wait_idle(queue, uuids, required):
    good = 0
    for i in range(720):
        require(not (queue / "STOP").exists(), "STOP requested")
        good = good + 1 if healthy(uuids, idle=True) else 0
        if good >= required:
            return
        if i % 10 == 0:
            log("Waiting for original GPUs 1,2,3 to be visible and idle")
        time.sleep(POLL)
    raise RuntimeError("GPUs unavailable after 12h. Hardware maintenance required")


def train(queue, exp, model, data, cache, preset, stage, uuids, recover):
    gpu = "3" if stage == "micro" else "1,2,3"
    retry = queue / (exp.name + ".retried")
    child = None
    while True:
        running = processes(exp)
        if not running and verified(exp, stage):
            log("Already verified", exp)
            return
        if not running:
            resume = (exp / "config.json").exists()
            cmd = [PY, "-u", "-m", "training.finetune", "--model", str(model),
                   "--dataset", str(data), "--encoded", str(cache), "--stage", stage,
                   "--profile", preset, "--gpus", gpu, "--output", str(exp)]
            if resume:
                require(recover and stage == "full" and not retry.exists(),
                        f"Automatic retry unavailable: {exp}")
                ck = latest(exp)
                log("Recovery candidate", ck)
                cmd += ["--resume", str(ck)]
            wait_idle(queue, uuids, 3 if resume else 1)
            require(not processes(exp), "Concurrent training detected")
            exp.mkdir(parents=True, exist_ok=True)
            if resume:
                retry.touch(exist_ok=False)
            log("START", *cmd)
            with (exp / "queue-launcher.log").open("ab") as f:
                child = subprocess.Popen(cmd, stdout=f, stderr=subprocess.STDOUT)
        else:
            log("ATTACH", exp, running)
        if watch(exp, stage, uuids, child, recover):
            return
        require(stage == "full" and (exp / "config.json").exists() and not retry.exists(),
                f"Stage failed, queue stopped: {exp}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--exp", type=Path, required=True)
    parser.add_argument("--recover", action="store_true", help="stop hung DDP and retry Full once")
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    import fcntl  # Linux host only
    offline()
    exp = args.exp.resolve()
    cfg = read(exp / "config.json")
    model, data, cache = (Path(cfg[k]) for k in ("model", "dataset", "encoded"))
    require(cfg["stage"] == "full" and cfg["gpus"] == GPUS and
            cfg["profile"] == profile("lora_4b_10k") and model.name == "Qwen3.5-4B",
            "Expected the 4B Full three-GPU configuration")
    uuids = read(exp / "environment.json")["checks"]["gpu_uuid"]["value"]
    require(len(uuids) == len(set(uuids)) == 3, "Missing original GPU identities")
    nine = model.with_name("Qwen3.5-9B")
    require((nine / "config.json").is_file(), f"Missing {nine}")
    require((cache / "manifest.json").is_file() and (data / "manifest.json").is_file(),
            "Missing cache or dataset")
    probe = healthy(uuids)
    log("4B", exp, processes(exp), "9B", nine, "GPU probe", probe)
    settings = dict(profile("lora_4b_10k"), strategy="qlora", learning_rate=5e-5, save_steps=25)
    if args.check:
        require(probe, "GPU query failed or UUID mismatch")
        os.environ["CUDA_VISIBLE_DEVICES"] = ""
        from training.doctor import model_files
        log("9B weights", model_files(nine))
        log("4B verified", verified(exp, "full"), "check only, no job started")
        return
    queue = exp / "holiday"
    queue.mkdir(exist_ok=True)
    with (exp.parent / ".holiday-123.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        require(not (queue / "STOP").exists(), "STOP requested")
        train(queue, exp, model, data, cache, "lora_4b_10k", "full", uuids, args.recover)
        encoded = queue / "cache-9b"
        preset = queue / "qlora_9b.yaml"
        if not preset.exists():
            save(preset, settings)
        require(read(preset) == settings, "9B profile changed")
        if not encoded.exists():
            wait_idle(queue, uuids, 1)
            log("Encoding 9B", encoded)
            subprocess.run([PY, "-u", "-m", "training.encoded_dataset", "--model", str(nine),
                            "--dataset", str(data), "--output", str(encoded), "--max-length", "10240"],
                           check=True, env=dict(os.environ, CUDA_VISIBLE_DEVICES=uuids[-1]), timeout=7200)
        for stage in ("micro", "pilot", "full"):
            require(not (queue / "STOP").exists(), "STOP requested")
            train(queue, queue / ("9b-" + stage), nine, data, encoded, str(preset),
                  stage, uuids, args.recover)
        log("DONE 4B + 9B")


if __name__ == "__main__":
    main()
