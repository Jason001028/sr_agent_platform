import json
from copy import deepcopy

import pytest

from backend.config import Config
from backend.services.training_capture import load_episode
from training.dataset import build, partitions, encode
from training.projector import normalize, project
from training.rollout import batch
from training.tasks import load_tasks, registry, rows


@pytest.fixture(scope="module")
def sample(tmp_path_factory):
    source = tmp_path_factory.mktemp("rollout")
    suites = load_tasks()
    suites["train"] = suites["train"][:4]
    path = suites["train"][1]
    suites["train"].append(dict(path, id="duplicate"))

    async def response(cfg, wire, tools, **kwargs):
        prompt = wire[1]["content"][0]["text"]
        if "600" in prompt:
            n = sum(m["role"] == "tool" for m in wire)
            if n == 2:
                return dict(finish_reason="stop", content="运行中", tool_calls=[])
            calls = [("sr_job_status", {"job_id": 600})]
        elif "SEG0" in prompt:
            calls = [
                (
                    "manage_collection",
                    dict(action="select", query="SEG0", product="PAN"),
                )
            ]
        elif "300" in prompt:
            calls = [
                ("control_viewer", dict(action="next")),
                ("control_viewer", dict(action="pixel", x=300, y=220)),
            ]
        elif len(wire) == 2:
            calls = [("prepare_sr_fine_tune", dict(sharpness=-5))]
        else:
            return dict(finish_reason="stop", content="预览", tool_calls=[])
        return dict(
            finish_reason="tool_calls",
            content=None,
            tool_calls=[
                dict(id=f"tool-{len(wire)}-{i}", name=name, arguments=json.dumps(args))
                for i, (name, args) in enumerate(calls)
            ],
        )

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("backend.agent.async_transport.request", response)
        report = batch(
            suites,
            "train",
            Config("http://unused", "hidden", "test", 128, 0, 10),
            source,
        )
    assert report["candidates"] == 5
    return source, suites


def test_build(sample, tmp_path):
    source, suites = sample
    out = tmp_path / "dataset"
    report = build(source, out, suites)
    assert report["train"] + report["dev"] == 4
    assert report["dev"] and report["train"]
    assert report["kinds"] == {"next_action": 3, "recovery": 1}
    assert report["exclusions"] == {"duplicate": 1}
    assert report == build(source, tmp_path / "repeat", suites)
    with pytest.raises(FileExistsError):
        build(source, out, suites)
    for line in rows(out / "index.jsonl"):
        row = rows(out / (line["split"] + ".jsonl"))[line["line"] - 1]
        assert set(row) == {"messages", "tools"} and row["tools"]
        messages = row["messages"]
        assert messages[-1]["loss"] is True
        assert all(isinstance(m["content"], str) for m in messages)
        assert not any(m.get("loss") for m in messages[:-1])
        if line["kind"] == "recovery":
            assert line["step"] == 1 and messages[-3]["loss"] is False
            assert json.loads(messages[-2]["content"])["ok"] is False
        if line["task_id"] == "train-001":
            assert len(messages[-1]["tool_calls"]) == 2


def test_corrupt_and_mismatched(sample, tmp_path):
    import shutil

    source, suites = sample
    copy = tmp_path / "input"
    shutil.copytree(source, copy)
    record = next((copy / "archive" / "episodes").glob("*/1.json"))
    record.write_bytes(b"{}")
    report = build(copy, tmp_path / "broken", suites)
    assert report["exclusions"]["invalid_archive"] == 1
    path = copy / "candidates.jsonl"
    items = rows(path)
    items[0]["target_steps"] = [9]
    path.write_text("".join(map(encode, items)), encoding="utf8")
    with pytest.raises(ValueError, match="candidate index"):
        build(copy, tmp_path / "wrong", suites)
    with pytest.raises(ValueError, match="suite mismatch"):
        build(source, tmp_path / "bad", dict(suites, eval=[]))


@pytest.mark.parametrize("split,smoke", [("eval", False), ("train", True)])
def test_reject_sources(tmp_path, split, smoke):
    (tmp_path / "manifest.json").write_text(json.dumps(dict(split=split, smoke=smoke)))
    with pytest.raises(ValueError, match="non-smoke"):
        build(tmp_path, tmp_path / "out", {})


def test_recovery_integrity(sample):
    source, suites = sample
    task = suites["train"][3]
    c = rows(source / "candidates.jsonl")[3]
    episode = load_episode(source / "archive", c["run_id"])
    catalog = registry()
    with pytest.raises(ValueError, match="verification_mismatch"):
        project(task, dict(c, target_steps=[0]), episode, catalog)
    history = episode["steps"][1]["messages"]
    changed = deepcopy(history)
    changed[-1]["tool_call_id"] = "new"
    changed[-2]["tool_calls"][0]["id"] = "new"
    assert normalize(history) == normalize(changed)
    history[-1]["content"] = "{}"
    with pytest.raises(ValueError, match="changed_observation"):
        project(task, c, episode, catalog)


def test_transitive_split():
    tasks = load_tasks()["train"][:4]
    tasks[0]["scene_ids"] = ["A_PAN"]
    tasks[1]["scene_ids"] = ["A_MSS", "B_PAN"]
    tasks[2]["scene_ids"] = ["B_MSS"]
    split = partitions(tasks, 0.25)
    assert split == partitions(list(reversed(tasks)), 0.25)
    assert len(set(split.values())) == 2
    assert len({split[t["id"]] for t in tasks[:3]}) == 1


def test_preprocessed_masks():
    from training.export_swift import check_preprocessed

    call = {"function": {"name": "sample", "arguments": "{}"}}
    row = {
        "tools": [],
        "messages": [
            {"tool_calls": [call]},
            {"role": "tool"},
            {"tool_calls": [call, call]},
        ],
    }
    converted = {
        "tools": [],
        "messages": [
            dict(role="tool_call", content=dict(name="sample", arguments={}), loss=flag)
            for flag in (False, True, True)
        ],
    }
    check_preprocessed(row, converted)
    converted["messages"][0]["loss"] = True
    with pytest.raises(ValueError, match="supervision"):
        check_preprocessed(row, converted)


def test_sensitive_context_and_missing_tool(sample):
    source, suites = sample
    c = rows(source / "candidates.jsonl")[0]
    e = load_episode(source / "archive", c["run_id"])
    t = suites["train"][0]
    catalog = registry()
    bad = deepcopy(e)
    bad["steps"][0]["messages"][0]["content"] += " password=example"
    with pytest.raises(ValueError, match="sensitive"):
        project(t, c, bad, catalog)
    e["steps"][0]["tools"] = []
    with pytest.raises(ValueError, match="invalid_call"):
        project(t, c, e, catalog)
