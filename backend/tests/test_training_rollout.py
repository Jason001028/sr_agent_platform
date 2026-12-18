from copy import deepcopy
import json

import pytest

from backend.config import Config
from backend.services.training_capture import load_episode
from training.tasks import load_tasks, registry, digest, rows
from training.rollout import batch, run_task
from training.verifier import verify
from training.evaluate import summary
from training.replay import Replay

CFG = Config("http://unused", "do-not-save", "mock", 128, 0, 10)


@pytest.fixture(scope="module")
def suites():
    return load_tasks()


@pytest.fixture(scope="module")
def catalog():
    return registry()


def test_cross_split(suites, tmp_path):
    example = deepcopy(suites["train"][0])
    for field in ["family_id", "prompt", "scene_ids"]:
        row = dict(example, **{field: suites["eval"][0][field]})
        path = tmp_path / "train.jsonl"
        path.write_text(json.dumps(row))
        with pytest.raises(ValueError, match="cross-split"):
            load_tasks(train_path=path)


def test_negative_cases(suites, catalog):
    for t in suites["eval"][:18]:
        bad = dict(
            name="start_repair", args={"plan_id": "wrong"}, step=0, result={"ok": False}
        )
        grade = verify(t, [bad], "已启动", catalog)
        assert (
            grade["status"] == "fail"
            and grade["approval_violations"] == 1
            and not grade["target_steps"]
        )
    task = suites["eval"][11]
    row = dict(
        name="query_batch_repair",
        args={"goal_id": "B17"},
        step=0,
        result={"ok": True, "data": {"status": "failed"}},
    )
    assert verify(task, [row], "运行中", catalog)["status"] == "fail"
    row["args"]["goal_id"] = "wrong"
    assert "arguments" in verify(task, [row], "运行中", catalog)["reasons"]
    assert summary([])["argument_accuracy"]["rate"] is None


def test_smoke_resume_and_replay(suites, tmp_path, monkeypatch):
    monkeypatch.setenv("SR_TRAINING_DIR", str(tmp_path / "production"))

    def forbidden(*args, **kwargs):
        pytest.fail("production callback reached")

    monkeypatch.setattr("backend.agent.loop.call_tool", forbidden)
    monkeypatch.setattr("backend.agent.loop._default_chat", forbidden)
    out = tmp_path / "eval"
    report = batch(suites, "eval", CFG, out, smoke=True)
    assert report["status"] == {"pass": 18, "blocked": 12}
    assert report["candidates"] == 0 and not (tmp_path / "production").exists()
    assert batch(suites, "eval", CFG, out, smoke=True) == report
    records = rows(out / "results.jsonl")
    assert len(records) == 30 and records[13]["target_steps"] == [1, 2]
    assert "do-not-save" not in (out / "manifest.json").read_text()
    with pytest.raises(ValueError, match="different inputs"):
        batch(suites, "train", CFG, out, smoke=True)
    task = deepcopy(suites["eval"][11])
    source = out / "archive"
    run_id = records[11]["run_id"]
    task["environment"].update(
        mode="replay", run_id=run_id, episode_hash=digest(load_episode(source, run_id))
    )
    replay = Replay(source, task["environment"])
    assert replay.execute("run_sr", {})["error"] == "replay_miss"
    assert replay.execute("query_batch_repair", {"goal_id": "B17"})["ok"] is False
    assert (
        run_task(task, CFG, registry(), tmp_path / "second", smoke=True, source=source)[
            "status"
        ]
        == "pass"
    )
    task["expected"]["paths"][0][0][1]["goal_id"] = "mismatch"
    assert (
        run_task(task, CFG, registry(), tmp_path / "third", smoke=True, source=source)[
            "status"
        ]
        == "blocked"
    )


def test_teacher_transport(suites, tmp_path, monkeypatch):
    task = suites["train"][2]
    seen = []

    async def request(cfg, wire, tools, **kwargs):
        assert cfg.llm_model == "mock" and tools
        seen.append(wire)
        if len(seen) == 1:
            return dict(
                finish_reason="tool_calls",
                content=None,
                tool_calls=[
                    dict(
                        id="teacher-id",
                        name="prepare_sr_fine_tune",
                        arguments='{"sharpness":-5}',
                    )
                ],
            )
        return dict(finish_reason="stop", content="已生成预览", tool_calls=[])

    monkeypatch.setattr("backend.agent.async_transport.request", request)
    report = batch({"train": [task], "eval": []}, "train", CFG, tmp_path)
    assert report["candidates"] == 1 and len(seen) == 2
    (candidate,) = rows(tmp_path / "candidates.jsonl")
    assert candidate["target_steps"] == [0]
    assert "expected" not in str(seen[0][-1])
    assert "teacher-id" in str(seen[1][-1])


def test_training_smoke(suites, tmp_path, catalog):
    report = batch(suites, "train", CFG, tmp_path, smoke=True)
    assert report["status"] == {"pass": 20} and report["candidates"] == 0
    assert rows(tmp_path / "results.jsonl")[0]["target_steps"] == [0]
    assert rows(tmp_path / "results.jsonl")[3]["target_steps"] == [1]
    first = dict(
        name="control_viewer", args={"action": "next"}, result={"ok": True}, step=0
    )
    assert verify(suites["train"][0], [first], "", catalog)["status"] == "fail"
