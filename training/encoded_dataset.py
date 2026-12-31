"""Offline text/tool cache. Only encoded rows cross the training boundary."""
import argparse
from copy import deepcopy
from importlib.metadata import version
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from .experiment import fingerprint, offline, read, save
from .label_audit import encoder, inspect
from .export_swift import preflight

STAGES = {"micro": (8, 4, 2), "smoke": (64, 16, 10), "pilot": (256, 32, 30)}
SPLITS = ("train", "dev")


def identity(model, dataset, limit):
    return dict(
        format=1,
        max_length=limit,
        loss_scale="last_round",
        versions={p: version(p) for p in ("ms-swift", "transformers", "tokenizers")},
        model={
            p.name: fingerprint(p)
            for p in sorted(model.iterdir())
            if p.is_file() and p.suffix in (".json", ".jinja", ".txt", ".model", ".py")
        },
        source={
            name: fingerprint(dataset / name)
            for name in ("manifest.json", "train.jsonl", "dev.jsonl")
        },
    )


def write_split(folder, dataset, split, template, encode, limit):
    entries = []
    tokens = supervised = longest = 0
    with (dataset / (split + ".jsonl")).open(encoding="utf8") as src:
        for line, raw in enumerate(src, 1):
            try:
                row = json.loads(raw)
                encoded = encode(deepcopy(row))
                size, count, errors = inspect(
                    row, encode, template.safe_decode, limit, original=encoded
                )
                if errors:
                    raise ValueError(errors)
                tool = row["messages"][-1]["tool_calls"][0]["function"]["name"]
                payload = (
                    json.dumps(encoded, separators=(",", ":"), allow_nan=False).encode()
                    + b"\n"
                )
            except Exception as exc:
                raise ValueError(f"{split}:{line}: {exc}") from exc
            shard = f"{split}-{(line-1)//512:04d}.jsonl"
            with (folder / shard).open("ab") as f:
                entries.append(
                    dict(
                        line=line,
                        file=shard,
                        offset=f.tell(),
                        length=size,
                        labels=count,
                        tool=tool,
                    )
                )
                f.write(payload)
            tokens += size
            supervised += count
            longest = max(size, longest)
            if line % 250 == 0:
                print(split, line, flush=True)
    if not entries:
        raise ValueError("Empty " + split)
    save(folder / (split + ".json"), entries)
    return dict(
        rows=len(entries), tokens=tokens, supervised=supervised, longest=longest
    )


def build(model, dataset, output, limit):
    if limit < 1 or output.exists() or output.is_symlink():
        raise ValueError("Use a positive max length and a new cache directory")
    key = identity(model, dataset, limit)
    counts = read(dataset / "manifest.json")
    if counts.get("loss_scale") != "last_round":
        raise ValueError("Expected last_round export")
    preflight(dataset)
    template, encode = encoder(model)
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output.parent) as tmp:
        folder = Path(tmp)
        stats = {}
        for split in SPLITS:
            stats[split] = write_split(folder, dataset, split, template, encode, limit)
            if stats[split]["rows"] != counts[split]:
                raise ValueError("Row count mismatch: " + split)
            print(split, stats[split], flush=True)
        if key != identity(model, dataset, limit):
            raise ValueError("Inputs changed during encoding")
        files = {p.name: fingerprint(p) for p in sorted(folder.iterdir())}
        save(folder / "manifest.json", dict(key=key, stats=stats, files=files))
        folder.rename(output)


def select(entries, n):
    if len(entries) < n:
        raise ValueError(f"Stage requires {n} rows, got {len(entries)}")
    # Stress the longest row and cover different tools before filling by source order.
    ordered = sorted(entries, key=lambda x: -x["length"])
    by_tool = {}
    for row in ordered:
        by_tool.setdefault(row["tool"], row)
    selected = list(by_tool.values())[:n]
    chosen = {r["line"] for r in selected}
    return (
        selected + [r for r in entries if r["line"] not in chosen][: n - len(selected)]
    )


class EncodedDataset:
    """Map-style dataset. Each reader owns its file position, including DDP workers."""

    def __init__(self, folder, split, stage="full"):
        self.folder = folder
        self.rows = read(folder / (split + ".json"))
        if stage != "full":
            self.rows = select(self.rows, STAGES[stage][SPLITS.index(split)])

    def __len__(self):
        return len(self.rows)

    def __getitem__(self, index):
        r = self.rows[index]
        with (self.folder / r["file"]).open("rb") as f:
            f.seek(r["offset"])
            return json.loads(f.readline())


def verify(folder, model, dataset, limit, stage):
    from .swift_compat import pipeline

    pipeline()
    manifest = read(folder / "manifest.json")
    if manifest["key"] != identity(model, dataset, limit):
        raise ValueError(
            "Stale cache: source, tokenizer, model config, version or length changed"
        )
    for name, sha in manifest["files"].items():
        if Path(name).name != name or fingerprint(folder / name) != sha:
            raise ValueError("Corrupt cache: " + name)
    template, encode = encoder(model)
    result = {}
    for split in SPLITS:
        index = split + ".json"
        if index not in manifest["files"]:
            raise ValueError("Missing index: " + split)
        entries = read(folder / index)
        if not entries or len(entries) != read(dataset / "manifest.json")[split]:
            raise ValueError("Row count mismatch: " + split)
        for i, row in enumerate(entries):
            expected = f"{split}-{i//512:04d}.jsonl"
            if (
                row["file"] != expected
                or expected not in manifest["files"]
                or row["line"] != i + 1
            ):
                raise ValueError("Invalid cache index: " + split)
        data = EncodedDataset(folder, split, stage)
        probes = select(data.rows, min(3, len(data)))
        wanted = {r["line"] for r in probes}
        with (dataset / (split + ".jsonl")).open(encoding="utf8") as f:
            raw = {i: json.loads(s) for i, s in enumerate(f, 1) if i in wanted}
        for r in probes:
            item = data[data.rows.index(r)]
            if item != encode(raw[r["line"]]):
                raise ValueError(f"Encoding mismatch {split}:{r['line']}")
            batch = template.data_collator([deepcopy(item)])
            for field in ("input_ids", "labels"):
                if batch[field][0].tolist() != item[field]:
                    raise ValueError(f"Batch changed {field} {split}:{r['line']}")
        result[split] = dict(
            rows=len(data), probes=sorted(wanted), longest=probes[0]["length"]
        )
    return result


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for name in ("model", "dataset", "output"):
        p.add_argument("--" + name, type=Path, required=True)
    p.add_argument("--max-length", type=int, required=True)
    a = p.parse_args()
    offline()
    build(a.model, a.dataset, a.output, a.max_length)
    print("Encoded", a.output)


if __name__ == "__main__":
    main()
