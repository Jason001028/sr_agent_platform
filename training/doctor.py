"""Offline diagnostics for the selected local model, GPU(s) and SFT export."""

import argparse
import importlib
from importlib.metadata import version
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import traceback

from .experiment import devices, offline, profile, read, save
from .export_swift import preflight
from .qlora import gpu_uuid
from .encoded_dataset import STAGES, verify


def arguments():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--model", type=Path, required=True)
    p.add_argument("--dataset", type=Path, required=True)
    p.add_argument("--profile", default="lora_4b")
    p.add_argument("--encoded", type=Path)
    p.add_argument("--stage", choices=["full", *STAGES], default="full")
    p.add_argument("--gpus", type=devices, required=True)
    p.add_argument("--output", type=Path, required=True)
    return p


def settings_for(a):
    settings = profile(a.profile)
    if a.stage != "full":
        if not a.encoded:
            raise ValueError("Subset stages require --encoded")
        steps = STAGES[a.stage][2]
        settings.update(
            max_steps=steps, save_steps=steps, gradient_accumulation_steps=1
        )
    return settings


def model_files(model):
    cfg = read(model / "config.json")
    index = model / "model.safetensors.index.json"
    files = (
        set(read(index)["weight_map"].values())
        if index.exists()
        else {"model.safetensors"}
    )
    from safetensors import safe_open

    if not files:
        raise ValueError("Empty weight index")
    for name in files:
        with safe_open(str(model / name), framework="pt") as f:
            if not f.keys():
                raise ValueError(name)
    return dict(
        type=cfg["model_type"],
        shards=len(files),
        bytes=sum((model / n).stat().st_size for n in files),
    )


def template(model):
    from transformers import AutoConfig, AutoTokenizer, AutoProcessor

    cfg = AutoConfig.from_pretrained(model, local_files_only=True)
    import transformers

    for arch in cfg.architectures or []:
        getattr(transformers, arch)
    tok = AutoTokenizer.from_pretrained(model, local_files_only=True)
    processor = AutoProcessor.from_pretrained(model, local_files_only=True)
    prompt = tok.apply_chat_template(
        [dict(role="user", content="查询")],
        tools=[
            dict(
                type="function",
                function=dict(
                    name="probe_tool",
                    description="probe",
                    parameters=dict(type="object", properties={}),
                ),
            )
        ],
        tokenize=False,
        add_generation_prompt=True,
    )
    if "probe_tool" not in prompt:
        raise ValueError("Chat template discarded tools")
    return [type(x).__name__ for x in (cfg, tok, processor)]


def cuda(ids, quant):
    import torch

    if torch.cuda.device_count() != len(ids):
        raise RuntimeError("CUDA device count mismatch")
    result = []
    for i in range(len(ids)):
        with torch.cuda.device(i):
            if not torch.cuda.is_bf16_supported():
                raise RuntimeError("bf16 unavailable")
            x = torch.ones(64, 64, device="cuda", dtype=torch.bfloat16)
            y = x @ x
            if quant:
                import bitsandbytes as bnb

                y = bnb.nn.Linear4bit(
                    64,
                    64,
                    compute_dtype=torch.bfloat16,
                    quant_type="nf4",
                    compress_statistics=True,
                ).cuda()(x)
            if not y.isfinite().all().item():
                raise RuntimeError("Nonfinite GPU result")
            result.append(
                dict(
                    name=torch.cuda.get_device_name(i),
                    memory=torch.cuda.mem_get_info(),
                    cuda=torch.version.cuda,
                    capability=torch.cuda.get_device_capability(),
                )
            )
    return result


def dataset(folder):
    manifest = read(folder / "manifest.json")
    if manifest.get("loss_scale") != "last_round":
        raise ValueError("Expected last_round export")
    if not manifest["dev"]:
        raise ValueError("Empty dev set")
    preflight(folder)
    return dict(train=manifest["train"], dev=manifest["dev"])


def diagnose(a, settings):
    offline()
    checks = {}

    def check(key, fn):
        try:
            checks[key] = dict(ok=True, value=fn())
        except Exception:
            checks[key] = dict(ok=False, error=traceback.format_exc())

    a.output.mkdir(parents=True, exist_ok=True)
    check("gpu_uuid", lambda: [gpu_uuid(i) for i in a.gpus])
    os.environ["CUDA_VISIBLE_DEVICES"] = ",".join(checks["gpu_uuid"].get("value", []))
    quant = settings["strategy"] == "qlora"
    for pkg in [
        "torch",
        "transformers",
        "ms-swift",
        "peft",
        "accelerate",
        "datasets",
        "safetensors",
        "qwen-vl-utils",
    ] + (["bitsandbytes"] if quant else []):

        def probe():
            importlib.import_module(
                "swift" if pkg == "ms-swift" else pkg.replace("-", "_")
            )
            return version(pkg)

        check(pkg, probe)
    check("weights", lambda: model_files(a.model))
    check("template", lambda: template(a.model))
    check("dataset", lambda: dataset(a.dataset))
    if a.encoded:
        check(
            "encoded",
            lambda: verify(
                a.encoded, a.model, a.dataset, settings["max_length"], a.stage
            ),
        )
    check("cuda", lambda: cuda(a.gpus, quant))
    for cli in ("sft", "deploy"):

        def help_check():
            r = subprocess.run(
                [sys.executable, "-m", "swift.cli." + cli, "--help"],
                capture_output=True,
                text=True,
                timeout=180,
            )
            if r.returncode:
                raise RuntimeError(r.stderr or r.stdout)
            return True

        check(cli, help_check)
    return dict(
        ok=all(v["ok"] for v in checks.values()),
        checks=checks,
        python=sys.version,
        executable=sys.executable,
        system=platform.platform(),
        libc=platform.libc_ver(),
        free_bytes=shutil.disk_usage(a.output).free,
        model=str(a.model.resolve()),
        dataset=str(a.dataset.resolve()),
        profile=settings,
        gpus=a.gpus,
    )


def main():
    a = arguments().parse_args()
    report = diagnose(a, settings_for(a))
    path = a.output / "environment.json"
    save(path, report)
    print(path, "failed:", [k for k, v in report["checks"].items() if not v["ok"]])
    for name, item in report["checks"].items():
        if not item["ok"]:
            print(name, item["error"])
        elif name == "encoded":
            print(name, item["value"])
    return int(not report["ok"])


if __name__ == "__main__":
    sys.exit(main())
