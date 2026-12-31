import json
from backend.services.store import Store
from backend.services.trajectory import TrajectoryRecorder
import pytest


def make_trace(path):
    db = Store(path)
    try:
        recorder = TrajectoryRecorder(
            db,
            session_id=db.create_session(),
            model="DEMO / synthetic events",
            run_id="demo-synthetic",
        )
        start = recorder._started
        elapsed = 0
        for i, (name, ms) in enumerate(
            [
                ("LLM", 1340),
                ("search_scenes", 245),
                ("LLM", 1920),
                ("get_scene", 160),
                ("get_scene", 340),
                ("LLM", 2101),
                ("prepare_repair", 702),
                ("LLM", 1420),
            ]
        ):
            model = name == "LLM"
            kind = "llm_request" if model else "tool_execution"
            at = start + elapsed
            tool = None if model else name
            parent = recorder.event(
                kind + "_start",
                turn=(1, 1, 2, 2, 2, 3, 3, 4)[i],
                tool_name=tool,
                started_at=at,
                payload={"arguments": {"path": "secret/test"}},
            )
            if model and i != 2:
                recorder.event(
                    "usage",
                    status="recorded",
                    parent_event_id=parent["event_id"],
                    payload=dict(
                        prompt_tokens=500 + i * 400,
                        completion_tokens=120,
                        total_tokens=620 + i * 400,
                    ),
                )
            elapsed += ms / 1000
            recorder.event(
                kind + "_end",
                turn=(1, 1, 2, 2, 2, 3, 3, 4)[i],
                tool_name=tool,
                started_at=at,
                finished_at=start + elapsed,
                duration_ms=ms,
                parent_event_id=parent["event_id"],
                status="failed" if i == 3 else "succeeded",
            )
        recorder.finish(status="completed")
        db.finish_agent_run(
            recorder.run_id, status="completed", finished_at=start + elapsed
        )
    finally:
        db.close()


def test_collect(tmp_path):
    from training.single_trace import collect
    from collections import defaultdict

    path = tmp_path / "db.sqlite"
    make_trace(path)
    tables = defaultdict(list)
    collect(path, "demo-synthetic", tables)
    assert len(tables["timeline"]) == 8
    assert tables["timeline"][0]["total_tokens"] == 620
    assert tables["timeline"][2]["total_tokens"] is None
    assert tables["timeline"][3]["status"] == "failed"
    assert "secret/test" not in json.dumps(tables)
    with pytest.raises(ValueError):
        collect(path, "nonexistent", tables)


def test_repair_crop():
    import numpy as np
    from SR_code.variants.repair_sr import _row_sample

    a = np.arange(720 * 650, dtype=np.uint32).reshape(720, 650)
    mask = a % 7 == 0
    sample = {}
    _row_sample(sample, 0, 0, a, a + 1, mask, a[mask] + 2)
    region = np.s_[sample["y"] : sample["y"] + 640, sample["x"] : sample["x"] + 640]
    np.testing.assert_array_equal(sample["raw"], (a + mask)[region])
    np.testing.assert_array_equal(sample["final"], (a + 2 * mask)[region])
