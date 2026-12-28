"""Audit MS-SWIFT 4 text/tool training labels, without loading model weights."""
import argparse
import json
import os
from collections import Counter, defaultdict
from copy import deepcopy
from pathlib import Path
from .export_swift import preflight


def active(encoded):
    ids = encoded["input_ids"]
    labels = encoded["labels"]
    scales = encoded.get("loss_scale")
    if scales is None:
        scales = [1] * len(ids)
    if not len(ids) == len(labels) == len(scales):
        raise ValueError("encoding_length_mismatch")
    return [int(t) for t, s in zip(labels, scales) if t != -100 and s > 0]


def inspect(row, encode, decode, limit):
    original = encode(deepcopy(row))
    ids = active(original)
    text = decode(ids) if ids else ""
    errors = []
    if len(original["input_ids"]) > limit:
        errors.append("over_limit")
    if not ids:
        errors.append("no_labels")
    names = Counter(c["function"]["name"] for c in row["messages"][-1]["tool_calls"])
    if any(text.count(n) < k for n, k in names.items()):
        errors.append("target_name_missing")
    probe = deepcopy(row)
    modified = False
    for msg in probe["messages"][:-1]:
        if msg["role"] == "assistant" and msg.get("tool_calls"):
            for c in msg["tool_calls"]:
                c["function"]["name"] = "history_mask_probe"
                modified = True
    if modified and ids != active(encode(probe)):
        errors.append("history_changes_labels")
    return len(original["input_ids"]), len(ids), errors


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--model", required=True, type=Path)
    p.add_argument("--dataset", required=True, type=Path)
    p.add_argument("--max-length", required=True, type=int)
    p.add_argument("--report", required=True, type=Path)
    args = p.parse_args()
    if (
        not (args.model / "config.json").is_file()
        or args.max_length < 1
        or args.report.exists()
    ):
        p.error("Check model, max length and unused report path")
    os.environ.update(
        HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1", MODELSCOPE_OFFLINE="1"
    )
    from swift import get_processor, get_template
    from swift.dataset.preprocessor.core import MessagesPreprocessor
    from importlib.metadata import version

    preflight(args.dataset)
    processor = get_processor(str(args.model.resolve()))
    template = get_template(processor, loss_scale="last_round", max_length=None)
    template.set_mode("train")
    converter = MessagesPreprocessor()

    def encode(row):
        return template.encode(converter.preprocess(row))

    stats = defaultdict(Counter)
    failures = []
    for split in ("train", "dev"):
        with (args.dataset / (split + ".jsonl")).open(encoding="utf8") as f:
            for line, s in enumerate(f, 1):
                row = json.loads(s)
                tool = row["messages"][-1]["tool_calls"][0]["function"]["name"]
                try:
                    length, labels, errors = inspect(
                        row, encode, template.safe_decode, args.max_length
                    )
                except (
                    TypeError,
                    KeyError,
                    ValueError,
                    IndexError,
                    RuntimeError,
                ) as exc:
                    length, labels, errors = 0, 0, ["encode_" + type(exc).__name__]
                for key in (split, split + "/" + tool):
                    c = stats[key]
                    c.update(rows=1, tokens=length, supervised=labels)
                    c.update(errors)
                    c["longest"] = max(c["longest"], length)
                if errors:
                    failures.append(dict(split=split, line=line, issues=errors))
    report = dict(
        swift=version("ms-swift"),
        model=args.model.name,
        max_length=args.max_length,
        manifest=json.loads((args.dataset / "manifest.json").read_bytes()).get(
            "version"
        ),
        stats=stats,
        failures=failures,
    )
    with args.report.open("x", encoding="utf8") as f:
        json.dump(report, f, indent=2)
    print(
        "train",
        dict(stats["train"]),
        "dev",
        dict(stats["dev"]),
        "flagged",
        len(failures),
    )
    if failures:
        raise SystemExit("Inspect report before training")


if __name__ == "__main__":
    main()
