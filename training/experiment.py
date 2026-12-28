"""Shared local experiment metadata and offline execution settings."""

import hashlib
import json
import math
import os
from pathlib import Path
import tempfile


def read(path):
    return json.loads(path.read_bytes())


def save(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False)
    with tempfile.NamedTemporaryFile(
        dir=path.parent, delete=False, mode="w", encoding="utf8"
    ) as f:
        f.write(payload + "\n")
    os.replace(f.name, path)


def offline():
    os.umask(0o077)
    os.environ.update(
        HF_HUB_OFFLINE="1",
        HF_DATASETS_OFFLINE="1",
        USE_HF="1",
        PYTHONNOUSERSITE="1",
        HF_HUB_DISABLE_TELEMETRY="1",
    )


def fingerprint(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def profile(name):
    path = (
        Path(name)
        if name.endswith(".yaml")
        else Path(__file__).with_name("profiles") / (name + ".yaml")
    )
    try:
        data = read(path)
    except json.JSONDecodeError:
        import yaml

        data = yaml.safe_load(path.read_text(encoding="utf8"))
    required = {
        "epochs",
        "max_length",
        "gradient_accumulation_steps",
        "save_steps",
        "max_steps",
    }
    if set(data) != required | {"strategy", "learning_rate"} or data[
        "strategy"
    ] not in ("lora", "qlora"):
        raise ValueError("Invalid profile keys or strategy")
    for k in required:
        if type(data[k]) is not int or (
            data[k] <= 0 and not (k == "max_steps" and data[k] == -1)
        ):
            raise ValueError(k)
    lr = data["learning_rate"]
    if type(lr) not in (int, float) or not math.isfinite(lr) or lr <= 0:
        raise ValueError("learning_rate")
    return data


def devices(value):
    ids = [int(x) for x in value.split(",")]
    if len(set(ids)) != len(ids) or not set(ids) <= {1, 2, 3}:
        raise ValueError("Expected distinct GPUs from 1,2,3")
    return ids


def quantization(strategy):
    if strategy == "lora":
        return []
    return [
        "--quant_method",
        "bnb",
        "--quant_bits",
        "4",
        "--bnb_4bit_quant_type",
        "nf4",
        "--bnb_4bit_use_double_quant",
        "true",
        "--bnb_4bit_compute_dtype",
        "bfloat16",
    ]
