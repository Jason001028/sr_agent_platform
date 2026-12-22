"""MS-SWIFT messages format. Train with --loss_scale last_round."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path


def swift_row(row):
    result = deepcopy(row)
    messages = result["messages"]
    for index, msg in enumerate(messages):
        if msg["role"] == "assistant":
            msg["loss"] = index == len(messages) - 1
    if messages[-1].get("loss") is not True or not messages[-1].get("tool_calls"):
        raise ValueError("missing final action")
    return result


def check_preprocessed(row, converted):
    expected = []
    for i, message in enumerate(row["messages"]):
        for call in message.get("tool_calls", []):
            fn = call["function"]
            expected.append(
                (fn["name"], json.loads(fn["arguments"]), i == len(row["messages"]) - 1)
            )
    actual = []
    for msg in converted["messages"]:
        if msg["role"] == "tool_call":
            fn = msg["content"]
            actual.append((fn["name"], fn["arguments"], msg.get("loss")))
    if not expected or actual != expected or row["tools"] != converted["tools"]:
        raise ValueError("MS-SWIFT changed tool definitions, actions or supervision")


def preflight(folder):
    from swift.dataset.preprocessor.core import MessagesPreprocessor

    processor = MessagesPreprocessor()
    manifest = json.loads((folder / "manifest.json").read_bytes())
    if not manifest["train"]:
        raise ValueError("empty train set")
    for split in ("train", "dev"):
        path = folder / (split + ".jsonl")
        if (
            hashlib.sha256(path.read_bytes()).hexdigest()
            != manifest["files"][path.name]
        ):
            raise ValueError("checksum mismatch: " + path.name)
        count = 0
        with path.open(encoding="utf8") as f:
            for count, line in enumerate(f, 1):
                row = json.loads(line)
                converted = processor.preprocess(deepcopy(row))
                check_preprocessed(row, converted)
        if count != manifest[split]:
            raise ValueError("unexpected row count")
        print(split, count)


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(
        description="Check exported messages with installed MS-SWIFT"
    )
    parser.add_argument("folder", type=Path)
    preflight(parser.parse_args().folder)
