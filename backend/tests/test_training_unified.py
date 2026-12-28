import json
from pathlib import Path
from copy import deepcopy

import pytest
from training.unified import build, components, partition, checksum, verify_export
from training.tasks import load_tasks, rows, digest
from training.dataset import encode
from weekend_v5 import tasks


def export(root, cases, alter=None):
    dest = root / "dataset-v3"
    dest.mkdir(parents=True)
    path = root / "tasks.jsonl"
    path.write_bytes("".join(map(encode, cases)).encode())
    entries = []
    counts = {"train": 0, "dev": 0}
    for name in counts:
        with (dest / (name + ".jsonl")).open("wb") as f:
            for i, t in enumerate(cases):
                if name != ("train" if i % 2 else "dev"):
                    continue
                tool, args = t["expected"]["paths"][0][0]
                if i == alter:
                    args = dict(other=1)
                fn = dict(name=tool, arguments=json.dumps(args))
                row = dict(
                    messages=[
                        dict(role="system", content="test"),
                        dict(role="user", content=t["prompt"]),
                        dict(
                            role="assistant",
                            content="",
                            loss=True,
                            tool_calls=[
                                dict(
                                    type="function", id=root.name + str(i), function=fn
                                )
                            ],
                        ),
                    ],
                    tools=[],
                )
                counts[name] += 1
                entries.append(
                    dict(
                        split=name,
                        line=counts[name],
                        task_id=t["id"],
                        scene_ids=t["scene_ids"],
                        run_id=root.name + str(i),
                        step=0,
                        kind="next_action",
                        target_message=2,
                        sample_hash=digest(row),
                    )
                )
                f.write(encode(row).encode())
    (dest / "index.jsonl").write_bytes("".join(map(encode, entries)).encode())
    manifest = dict(
        counts,
        source=dict(
            split="train",
            smoke=False,
            scoring="tool_v3",
            suites_hash=digest(load_tasks(train_path=path)),
        ),
        files={f.name: checksum(f) for f in dest.glob("*.jsonl")},
        loss_scale="last_round",
    )
    manifest["version"] = digest(manifest)
    (dest / "manifest.json").write_bytes(encode(manifest).encode())
    return root


@pytest.fixture(scope="module")
def data():
    ts = []
    for t in tasks():
        if t["family_id"] in ("v5-search", "v5-timeout", "v5-viewer"):
            ts.append(t)
        if len(ts) == 30:
            break
    return ts


def test_merge(tmp_path, data):
    a = export(tmp_path / "v4", data[:19])
    b = export(tmp_path / "v5", data[15:], alter=1)
    out = tmp_path / "combined"
    m = build([a, b], out)
    assert m["exclusions"] == {"conflict": 2, "duplicate": 3}
    assert m["train"] + m["dev"] == 29 and len(m["tasks_by_family"]["dev"]) == 3
    assert not m["missing_from_dev"]
    assert build([b, a], tmp_path / "second") == m
    with pytest.raises(FileExistsError):
        build([a, b], out)
    (out / "dev.jsonl").write_text("modified")
    with pytest.raises(ValueError, match="Checksum"):
        verify_export(out)


def test_ood_and_cap(tmp_path, data):
    a = export(tmp_path / "v5", data)
    m = build([a], tmp_path / "combined", ood=["v5-viewer"], caps={"v5-search": 2})
    assert m["tasks_by_family"]["train"]["v5-search"] == 2
    assert m["dev_ood"] == sum(t["family_id"] == "v5-viewer" for t in data)
    assert m["exclusions"]["family_cap"] > 0
    assert set(m["tasks_by_family"]["dev_ood"]) == {"v5-viewer"}
    assert "v5-timeout" in m["tasks_by_family"]["dev"]


def test_lineage(data):
    ts = deepcopy(data[:9])
    ts[0]["scene_ids"] = ["img_PAN"]
    ts[1]["scene_ids"] = ["img_MSS"]
    ts[2]["parent_task_id"] = ts[1]["id"]
    ts[3]["environment"]["parent_task_id"] = ts[2]["id"]
    ts[3]["lineage_id"] = ts[4]["lineage_id"] = "parent"
    ts[4]["prompt"] = ts[5]["prompt"]
    tasks_by_id = {t["id"]: t for t in ts}
    g = components(tasks_by_id, {t["id"]: {("run", "x")} for t in ts[5:7]})
    assert len({g[t["id"]] for t in ts[:7]}) == 1
    split = partition(tasks_by_id, g, tasks_by_id, 0.1, set(), 42)
    assert len({split[t["id"]] for t in ts[:7]}) == 1


def test_corrupt(tmp_path, data):
    a = export(tmp_path / "a", data)
    (a / "dataset-v3/train.jsonl").write_text("broken")
    with pytest.raises(ValueError, match="Checksum"):
        build([a], tmp_path / "out")
    assert not (tmp_path / "out").exists()


def test_holdout(tmp_path, data):
    from training.paired_eval import pairs

    ts = deepcopy(data)
    ts[0]["prompt"] = next(pairs())["prompt"]
    a = export(tmp_path / "v", ts)
    with pytest.raises(ValueError, match="Reserved"):
        build([a], tmp_path / "out")


def test_v3_pipeline(tmp_path, monkeypatch):
    import shutil
    from itertools import islice
    from backend.config import Config
    from training.rollout import batch
    from training.dataset import build as export_v3
    from rescore_weekend import rescore
    from weekend_rollout import tasks as v4

    monkeypatch.setattr(
        Path, "symlink_to", lambda self, target, **kw: shutil.copytree(target, self)
    )
    roots = []
    for version, source, family in [
        ("v4", v4, "weekend-plan"),
        ("v5", tasks, "v5-single"),
    ]:
        root = tmp_path / version
        root.mkdir()
        roots.append(root)
        selected = list(islice((t for t in source() if t["family_id"] == family), 3))
        path = root / "tasks.jsonl"
        path.write_bytes("".join(map(encode, selected)).encode())
        suites = load_tasks(train_path=path)

        async def response(cfg, wire, tools, **kw):
            prompt = wire[1]["content"][0]["text"]
            t = next(t for t in selected if t["prompt"] in prompt)
            i = sum(m["role"] == "tool" for m in wire)
            calls = t["expected"]["paths"][0]
            if i == len(calls):
                return dict(
                    finish_reason="stop",
                    content=t["expected"]["terminal"],
                    tool_calls=[],
                )
            n, a = calls[i]
            return dict(
                finish_reason="tool_calls",
                content=None,
                tool_calls=[dict(id=f"call-{i}", name=n, arguments=json.dumps(a))],
            )

        monkeypatch.setattr("backend.agent.async_transport.request", response)
        cfg = Config("http://unused", "", "test", 128, 0, 10)
        batch(suites, "train", cfg, root / "full")
        rescore(root, root / "rescored-v3", suites, "v3")
        export_v3(root / "rescored-v3", root / "dataset-v3", suites)
    m = build(roots, tmp_path / "result")
    assert m["train"] + m["dev"] == 8
    assert m["tasks_by_family"]["dev"] == {"weekend-plan": 1, "v5-single": 1}
