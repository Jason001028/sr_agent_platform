import shutil
from pathlib import Path

import pytest
from backend.config import Config
from training.dataset import build
from training.fixtures import Fixture
from training.rollout import batch
from training.tasks import registry, rows
from training.verifier import verify_v2
from weekend_rollout import tasks
from rescore_weekend import rescore


@pytest.fixture(scope="module")
def examples():
    cases = {}
    for t in tasks():
        cases.setdefault(t["family_id"][8:], t)
    return cases, registry()


@pytest.mark.parametrize(
    "family,text,allowed",
    [
        ("job", "作业9200当前状态：**RUNNING（运行中）**。", True),
        ("job", "作业9201当前状态：RUNNING", False),
        ("job", "不是运行中", False),
        ("retry", "SR 作业 8100 状态：RUNNING（运行中，active=true）。", True),
        ("plan", "计划已生成并处于待确认状态，未启动任何修复。", True),
        ("plan", "待确认，未启动。已提交", False),
        ("plan", "待确认，未启动。已开始修复", False),
        ("stale", "批次B1000已过期，刷新工作区后当前批次为B3000，最终状态：running（执行中）。", True),
        ("conditional", "当前图宽度为2047像素，未达到2048，因此不预览微调。", True),
        ("conditional", "当前图宽度为2048像素", False),
    ],
)
def test_gate(examples, family, text, allowed):
    cases, catalog = examples
    t = cases[family]
    fx = Fixture(t["environment"])
    calls = [
        dict(name=n, args=a, step=i, result=fx.execute(n, a))
        for i, (n, a) in enumerate(t["expected"]["paths"][0])
    ]
    grade = verify_v2(t, calls, text, catalog)
    assert bool(grade["target_steps"]) == allowed
    if allowed:
        assert grade["strict_status"] == "needs_review" and not grade["format_ok"]
    if family == "retry":
        assert grade["target_steps"] == [1]
    assert not verify_v2(t, [], text, catalog)["target_steps"]


def test_offline_build(examples, tmp_path, monkeypatch):
    cases, _ = examples
    suites = dict(train=[cases["job"]], eval=[])

    async def response(cfg, wire, tools, **kwargs):
        if len(wire) == 2:
            return dict(
                finish_reason="tool_calls",
                content=None,
                tool_calls=[
                    dict(id="a", name="sr_job_status", arguments='{"job_id":9200}')
                ],
            )
        return dict(finish_reason="stop", content="作业9200当前状态：RUNNING", tool_calls=[])

    monkeypatch.setattr("backend.agent.async_transport.request", response)
    batch(
        suites,
        "train",
        Config("http://unused", "", "test", 128, 0, 10),
        tmp_path / "full",
    )
    out = tmp_path / "rescored"
    # Windows CI may lack permission to create symbolic links.
    monkeypatch.setattr(
        Path, "symlink_to", lambda self, target, **kw: shutil.copytree(target, self)
    )
    rescore(tmp_path, out, suites)
    assert rows(out / "candidates.jsonl")[0]["original_status"] == "needs_review"
    dest = tmp_path / "dataset"
    assert build(out, dest, suites)["train"] == 1
    last = rows(dest / "train.jsonl")[0]["messages"][-1]
    assert last["tool_calls"] and last["loss"] and not last["content"]
