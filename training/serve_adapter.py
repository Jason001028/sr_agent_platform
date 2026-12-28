"""Serve one base or PEFT checkpoint on loopback using MS-SWIFT."""

import argparse
import os
from pathlib import Path
import subprocess
import sys

from .experiment import offline, quantization, read, save, fingerprint
from .qlora import gpu_uuid, verify_adapter


def command(a):
    cmd = [
        sys.executable,
        "-m",
        "swift.cli.deploy",
        "--model",
        str(a.model),
        "--use_hf",
        "true",
        "--host",
        "127.0.0.1",
        "--port",
        str(a.port),
        "--served_model_name",
        a.name,
        "--infer_backend",
        "transformers",
        "--torch_dtype",
        "bfloat16",
        "--load_args",
        "false",
        "--enable_thinking",
        "false",
        "--verbose",
        "false",
    ] + quantization(a.strategy)
    if a.adapter:
        cmd += ["--adapters", str(a.adapter)]
    return cmd


def record_service(a):
    stage = "finetuned" if a.adapter else "baseline"
    deployment = dict(
        model=str(a.model),
        model_config=fingerprint(a.model / "config.json"),
        strategy=a.strategy,
        name=a.name,
        port=a.port,
        adapter=str(a.adapter) if a.adapter else None,
        adapter_sha256=(
            fingerprint(a.adapter / "adapter_model.safetensors") if a.adapter else None
        ),
    )
    path = a.out / (stage + "-service.json")
    if path.exists() and read(path) != deployment:
        raise ValueError("Service changed. Use a new experiment.")
    if a.adapter:
        base = read(a.out / "baseline-service.json")
        if (
            any(base[k] != deployment[k] for k in ("model", "model_config", "strategy"))
            or base["name"] == a.name
        ):
            raise ValueError(
                "Use the same base and precision with a distinct served name"
            )
    save(path, deployment)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--model", required=True, type=Path)
    p.add_argument("--adapter", type=Path)
    p.add_argument("--name", required=True)
    p.add_argument(
        "--out", type=Path, help="Record deployment identity in this experiment"
    )
    p.add_argument("--gpu", required=True, type=int, choices=[1, 2, 3])
    p.add_argument("--port", type=int, default=8101)
    p.add_argument("--strategy", choices=["lora", "qlora"], default="lora")
    a = p.parse_args()
    offline()
    a.model = a.model.resolve()
    read(a.model / "config.json")
    if a.adapter:
        a.adapter = a.adapter.resolve()
        verify_adapter(a.adapter)
        base = read(a.adapter / "adapter_config.json").get("base_model_name_or_path")
        if base and Path(base).name != a.model.name:
            p.error("Adapter base mismatch")
    os.environ["CUDA_VISIBLE_DEVICES"] = gpu_uuid(a.gpu)
    if a.out:
        record_service(a)
    subprocess.run(command(a), check=True)


if __name__ == "__main__":
    main()
