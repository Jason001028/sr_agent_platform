"""Single-GPU offline QLoRA smoke test for Dataset Builder exports."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys

from .export_swift import preflight


def command(model, dataset, output, max_length):
    return [
        sys.executable, "-m", "swift.cli.sft",
        "--model", str(model), "--use_hf", "true",
        "--dataset", str(dataset / "train.jsonl"), "--split_dataset_ratio", "0",
        "--loss_scale", "last_round", "--tuner_type", "lora",
        "--target_modules", "all-linear", "--freeze_vit", "true",
        "--freeze_aligner", "true", "--lora_rank", "16", "--lora_alpha", "32",
        "--quant_method", "bnb", "--quant_bits", "4",
        "--bnb_4bit_quant_type", "nf4", "--bnb_4bit_use_double_quant", "true",
        "--bnb_4bit_compute_dtype", "bfloat16", "--torch_dtype", "bfloat16",
        "--bf16", "true", "--gradient_checkpointing", "true",
        "--max_length", str(max_length), "--truncation_strategy", "delete",
        "--per_device_train_batch_size", "1", "--gradient_accumulation_steps", "1",
        "--max_steps", "2", "--learning_rate", "0.0001", "--logging_steps", "1",
        "--save_steps", "2", "--eval_strategy", "no", "--report_to", "none",
        "--output_dir", str(output), "--add_version", "false",
    ]


def gpu_uuid(index):
    if index not in (1, 2, 3):
        raise ValueError("Only GPU 1, 2 or 3 allowed")
    info = subprocess.check_output([
        "nvidia-smi", "-i", str(index), "--query-gpu=uuid,memory.used",
        "--format=csv,noheader,nounits",
    ], text=True)
    uuid, used = info.strip().split(",")
    if not uuid.startswith("GPU-") or int(used) > 1024:
        raise RuntimeError("GPU unavailable or in use: " + info)
    return uuid


def verify_adapter(folder):
    # PEFT's default initialization sets LoRA B to zero.
    from safetensors import safe_open

    config = json.loads((folder / "adapter_config.json").read_bytes())
    if config["peft_type"] != "LORA" or config.get("init_lora_weights", True) is not True:
        raise ValueError("Expected standard zero-B LoRA initialization")
    updated = False
    with safe_open(str(folder / "adapter_model.safetensors"), framework="pt") as f:
        for name in f.keys():
            weight = f.get_tensor(name)
            if not weight.isfinite().all().item():
                raise ValueError("Non-finite adapter tensor: " + name)
            if "lora_B." in name and weight.count_nonzero().item():
                updated = True
    if not updated:
        raise ValueError("No nonzero LoRA B weights in checkpoint")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("model", "dataset", "output"):
        parser.add_argument("--" + key, type=Path, required=True)
    parser.add_argument("--gpu", type=int, required=True, choices=(1, 2, 3))
    parser.add_argument("--max-length", type=int, default=4096)
    args = parser.parse_args()
    model, dataset, output = (p.resolve() for p in (args.model, args.dataset, args.output))
    if not (model / "config.json").is_file() or args.max_length <= 0:
        parser.error("Expected local model directory and positive max length")
    if output.exists():
        parser.error("Choose a new output directory")
    os.environ.update(
        HF_HUB_OFFLINE="1", HF_DATASETS_OFFLINE="1", USE_HF="1",
        CUDA_VISIBLE_DEVICES=gpu_uuid(args.gpu), PYTHONNOUSERSITE="1",
    )
    preflight(dataset)
    cmd = command(model, dataset, output, args.max_length)
    output.mkdir(parents=True)
    (output / "command.json").write_text(json.dumps(cmd, indent=2), encoding="utf8")
    subprocess.run(cmd, check=True)
    checkpoint = output / "checkpoint-2"
    verify_adapter(checkpoint)
    print("Verified finite adapter with nonzero LoRA B:", checkpoint)


if __name__ == "__main__":
    main()
