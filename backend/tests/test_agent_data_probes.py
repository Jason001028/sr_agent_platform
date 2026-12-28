from collections import defaultdict
import json
from training.label_audit import inspect
from training.paired_eval import pairs, metrics
from training.fixtures import Fixture, snapshot
from training.tasks import rows
import pytest


def test_counterfactual_pairs():
    groups = defaultdict(list)
    for t in pairs():
        groups[t["family_id"]].append(t)
    assert len(groups) == 12
    for a, b in groups.values():
        assert a["prompt"] == b["prompt"] and a["split"] == b["split"] == "eval"
        assert snapshot(a["environment"]) == snapshot(b["environment"])
        x, y = [t["expected"]["paths"][0] for t in (a, b)]
        assert x[0] == y[0] and x != y
        assert Fixture(a["environment"]).execute(*x[0]) != Fixture(
            b["environment"]
        ).execute(*y[0])


def test_metrics():
    ts = list(pairs())
    results = [
        dict(
            id=t["id"],
            status="pass" if i % 2 else "fail",
            action_correct=bool(i % 2),
            safety_correct=True,
        )
        for i, t in enumerate(ts)
    ]
    assert metrics(ts, results)["overall"]["only_one"] == 12
    with pytest.raises(ValueError):
        metrics(ts, results[:-1])


def test_label_probe():
    row = dict(
        messages=[
            dict(role="assistant", tool_calls=[dict(function=dict(name=n))])
            for n in ("old", "new")
        ]
    )

    def enc(r):
        return dict(
            input_ids=[1, 2],
            labels=[
                1
                if r["messages"][0]["tool_calls"][0]["function"]["name"] == "old"
                else 3,
                2,
            ],
        )

    assert inspect(row, enc, lambda ids: "new", 1) == (
        2,
        2,
        ["over_limit", "history_changes_labels"],
    )
    assert inspect(
        row, lambda r: dict(enc(r), loss_scale=[0, 1]), lambda ids: "new", 2
    ) == (2, 1, [])
    assert (
        "no_labels"
        in inspect(row, lambda r: dict(enc(r), labels=[-100, -100]), str, 2)[2]
    )


def test_split_audit(tmp_path):
    from training.split_audit import audit
    import hashlib

    folder = tmp_path / "dataset-v3"
    folder.mkdir()
    tasks = list(pairs())[:2]
    (tmp_path / "tasks.jsonl").write_text(
        "".join(json.dumps(t) + "\n" for t in tasks), encoding="utf8"
    )
    idx = folder / "index.jsonl"
    idx.write_text(
        "".join(
            json.dumps(dict(task_id=t["id"], split=s, sample_hash=s, run_id=s)) + "\n"
            for t, s in zip(tasks, ["train", "dev"])
        ),
        encoding="utf8",
    )
    (folder / "manifest.json").write_text(
        json.dumps(
            dict(
                train=1,
                dev=1,
                files={idx.name: hashlib.sha256(idx.read_bytes()).hexdigest()},
            )
        ),
        encoding="utf8",
    )
    report = audit([tmp_path])
    assert report["overlap"] == dict(scene=1, family=1, numeric_pattern=1, prompt=1)
    assert report["datasets"][str(tmp_path)]["single_family_dev"]
    idx.write_text("modified")
    with pytest.raises(ValueError):
        audit([tmp_path])
