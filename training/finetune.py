"""Launch an offline MS-SWIFT SFT experiment with optional single-node DDP."""

import math
import os
from pathlib import Path
import subprocess
import sys
import time

from .doctor import arguments, settings_for
from .experiment import fingerprint, offline, quantization, read, save
from .gpu_monitor import Monitor
from .qlora import gpu_uuid, verify_adapter


def command(a, s):
    launch = [sys.executable, "-m"]
    if len(a.gpus) > 1:
        launch += [
            "torch.distributed.run",
            "--standalone",
            "--nproc_per_node",
            str(len(a.gpus)),
            "-m",
        ]
    opts = dict(
        model=a.model,
        use_hf="true",
        dataset=a.dataset / "train.jsonl",
        val_dataset=a.dataset / "dev.jsonl",
        split_dataset_ratio=0,
        loss_scale="last_round",
        tuner_type="lora",
        target_modules="all-linear",
        freeze_vit="true",
        freeze_aligner="true",
        lora_rank=16,
        lora_alpha=32,
        torch_dtype="bfloat16",
        bf16="true",
        gradient_checkpointing="true",
        max_length=s["max_length"],
        truncation_strategy="delete",
        per_device_train_batch_size=1,
        per_device_eval_batch_size=1,
        gradient_accumulation_steps=s["gradient_accumulation_steps"],
        num_train_epochs=s["epochs"],
        max_steps=s["max_steps"],
        learning_rate=s["learning_rate"],
        logging_steps=1,
        save_strategy="steps",
        save_steps=s["save_steps"],
        save_total_limit=3,
        save_only_model="false",
        eval_strategy="steps",
        eval_steps=s["save_steps"],
        report_to="none",
        seed=42,
        output_dir=a.output / "checkpoints",
        add_version="false",
    )
    if a.resume:
        opts["resume_from_checkpoint"] = a.resume
    entry = ["swift.cli.sft"]
    if getattr(a, "encoded", None):
        entry = [
            "training.swift_compat",
            "--encoded",
            str(a.encoded),
            "--stage",
            a.stage,
        ]
    return (
        launch
        + entry
        + [v for k, x in opts.items() for v in ("--" + k, str(x))]
        + quantization(s["strategy"])
    )


def state(folder):
    info = read(folder / "trainer_state.json")
    if folder.name != "checkpoint-" + str(info["global_step"]):
        raise ValueError("Checkpoint step mismatch")
    for name in ("optimizer.pt", "scheduler.pt"):
        if not (folder / name).is_file():
            raise ValueError("Missing " + name)
    verify_adapter(folder)
    return info


def train(a, cmd, previous):
    start = time.monotonic()
    metrics = dict(status="running", gpu_peak_mib={}, command=cmd)
    path = a.output / "training_metrics.json"
    save(path, metrics)
    try:
        with (a.output / "training.log").open("ab") as log:
            with subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT) as proc:
                try:
                    monitor = Monitor(a.output / "gpu.jsonl", a.gpus)
                    while proc.poll() is None:
                        monitor.tick(metrics)
                        try:
                            proc.wait(timeout=2)
                        except subprocess.TimeoutExpired:
                            pass
                except BaseException:
                    proc.terminate()
                    raise
                if proc.returncode:
                    raise subprocess.CalledProcessError(proc.returncode, cmd)
        ckpt = max(
            (
                p
                for p in (a.output / "checkpoints").glob("checkpoint-*")
                if p.name[11:].isdigit()
            ),
            key=lambda p: int(p.name[11:]),
        )
        info = state(ckpt)
        step = info["global_step"]
        history = info["log_history"]
        if step <= previous or step != info["max_steps"]:
            raise ValueError("Training did not reach a new final checkpoint")
        if getattr(a, "encoded", None):
            norms = [
                float(row["grad_norm"])
                for row in history
                if "grad_norm" in row and row["step"] > previous
            ]
            if norms:
                if not all(map(math.isfinite, norms)) or max(norms) <= 0:
                    raise ValueError("Invalid gradient norms")
                metrics["max_grad_norm"] = max(norms)
            metrics["stage"] = a.stage
        for key in ("loss", "eval_loss"):
            values = [
                float(row[key])
                for row in history
                if key in row and row["step"] > previous
            ]
            if not values or not all(map(math.isfinite, values)):
                raise ValueError("Missing or invalid " + key)
            metrics[key] = values[-1]
        metrics.update(
            status="verified",
            step=step,
            checkpoint=str(ckpt),
            history=history,
            adapter_sha256=fingerprint(ckpt / "adapter_model.safetensors"),
        )
    except BaseException as exc:
        metrics.update(status="failed", error=repr(exc))
        raise
    finally:
        metrics["elapsed_seconds"] = round(time.monotonic() - start, 2)
        save(path, metrics)
    print("Verified", ckpt)


def main():
    p = arguments()
    p.add_argument("--resume", type=Path)
    p.add_argument("--dry-run", action="store_true")
    a = p.parse_args()
    offline()
    a.model, a.dataset, a.output = (x.resolve() for x in (a.model, a.dataset, a.output))
    s = settings_for(a)
    if a.encoded:
        a.encoded = a.encoded.resolve()
    if a.resume:
        a.resume = a.resume.resolve()
    cmd = command(a, s)
    if a.dry_run:
        print(cmd)
        return
    config = dict(
        model=str(a.model),
        dataset=str(a.dataset),
        profile=s,
        gpus=a.gpus,
        model_config=fingerprint(a.model / "config.json"),
        manifest=fingerprint(a.dataset / "manifest.json"),
    )
    if a.encoded:
        config.update(
            encoded=str(a.encoded),
            stage=a.stage,
            cache_manifest=fingerprint(a.encoded / "manifest.json"),
        )
    path = a.output / "config.json"
    previous = 0
    service = a.output / "baseline-service.json"
    if service.exists():
        base = read(service)
        if (
            base["model"] != config["model"]
            or base["model_config"] != config["model_config"]
            or base["strategy"] != s["strategy"]
        ):
            p.error("Training model or precision differs from recorded baseline")
    if a.resume:
        if read(path) != config or a.resume.parent != a.output / "checkpoints":
            p.error("Resume requires the original experiment and settings")
        last = state(a.resume)
        previous = last["global_step"]
        if previous >= last["max_steps"]:
            p.error("Checkpoint has already completed training")
        for rank in range(len(a.gpus)):
            filename = "rng_state.pth" if len(a.gpus) == 1 else f"rng_state_{rank}.pth"
            if not (a.resume / filename).is_file():
                p.error("Missing " + filename)
        if any(
            int(x.name[11:]) > previous
            for x in a.resume.parent.glob("checkpoint-*")
            if x.name[11:].isdigit()
        ):
            p.error("Resume from the latest checkpoint")
    elif path.exists() or (a.output / "checkpoints").exists():
        p.error("Experiment exists, use --resume or a new output")
    subprocess.run(
        [
            sys.executable,
            "-m",
            "training.doctor",
            "--model",
            str(a.model),
            "--dataset",
            str(a.dataset),
            "--profile",
            a.profile,
            "--gpus",
            ",".join(map(str, a.gpus)),
            "--output",
            str(a.output),
            *(["--encoded", str(a.encoded), "--stage", a.stage] if a.encoded else []),
        ],
        check=True,
    )
    os.environ["CUDA_VISIBLE_DEVICES"] = ",".join(gpu_uuid(i) for i in a.gpus)
    if not a.resume:
        (a.output / "checkpoints").mkdir()
        save(path, config)
    train(a, cmd, previous)


if __name__ == "__main__":
    main()
