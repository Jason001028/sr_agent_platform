import json
import tempfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.agent.loop import run_loop
from backend.api.app import create_app
from backend.api.platform import _project_message
from backend.services.store import Store
from backend.api.paths import scene_id_abs
from backend.services import production_search as prod
from backend.tests import allowed_roots_env
from backend.tests.test_agent_loop import cfg
from backend.tests.test_search_scenes import write_jpg, write_scene, write_tif
from backend.tools.search_scenes import _run

SAT = "JXGF07B03"
BASE = SAT + "_PMS_20261206155306_200558014_103"
PARAMS = dict(scope="library", production_date="2026-12-07", satellite="GF07", product="PAN")


@pytest.fixture
def sources(monkeypatch):
    temp = tempfile.TemporaryDirectory(dir=".", prefix="p")
    tmp_path = Path(temp.name).resolve()
    for k, v in allowed_roots_env(tmp_path).items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("SR_SCENES_ROOT", str(tmp_path))
    monkeypatch.setenv("SR_SCENE_PATH_TEMPLATE", tmp_path.as_posix() + "/{y}/{m}/{d}/{sat}/{mid}/{name}")
    folder = tmp_path / "2026/12/07" / SAT
    (folder / "ds_task").mkdir(parents=True)
    (folder / (BASE + "_001_L1_MSS")).mkdir()
    result = []
    for n in range(1, 7):
        name = f"{BASE}_{n:04}_001_L1_PAN"
        d = write_scene(folder / (BASE + "_001_L1_PAN"), name).parent
        write_jpg(d, name + "_thumb.jpg")
        write_jpg(d, name + ".jpg", 16, 16)
        result.append(write_tif(d, "PAN.tif"))
    yield result
    temp.cleanup()


def test_discovery_and_card(sources):
    data = _run(dict(PARAMS, import_cards=True), hidden_dirs={sources[0].parent.as_posix()},
                workspace={"items": [{"scene_id": scene_id_abs(sources[1])}]})["data"]
    assert data["count"] == 4
    row = data["results"][0]
    assert row["scene_id"] == scene_id_abs(sources[2])
    assert prod.thumbnail(sources[2]).name == sources[2].parent.name + "_thumb.jpg"
    client = TestClient(create_app())
    assert client.get(row["thumbnail_url"]).content == prod.jpeg(sources[2])
    card = client.get("/api/scenes/" + row["scene_id"] + "/collection-card")
    assert card.status_code == 200, card.text
    assert card.json()["row"]["id"] == row["scene_id"]
    assert not _run(dict(PARAMS, production_date="../"))["ok"]


def test_visual_loop(sources, tmp_path):
    events = []
    calls = []

    def chat(messages, tools):
        if not tools:
            blocks = messages[0]["content"]
            assert blocks[2]["image_url"]["url"].startswith("data:image/jpeg;base64,")
            calls.append(1)
            return {"content": json.dumps([dict(index=i, match=True, landcover="农田") for i in (1, 2)])}
        if not calls:
            return {"finish_reason": "tool_calls", "content": None, "tool_calls": [
                {"id": "find", "name": "search_scenes", "arguments": json.dumps(dict(
                    PARAMS, limit=2, visual_criterion="农田", import_cards=True))}]}
        return {"finish_reason": "stop", "content": "完成", "tool_calls": []}

    store = Store(tmp_path / "trace.sqlite")
    sid = store.create_session()
    try:
        run_loop(cfg(), "收集两景农田", chat=chat, on_step=events.append, store=store, session_id=sid)
        wire = next(m for m in store.get_messages(sid) if m["role"] == "tool")
        history = _project_message(3, wire, {"find": "search_scenes"})
        trace = history["data"]["collection_trace"]
        assert trace["state"] == "target_reached" and trace["rows"][0]["landcover"] == "农田"
        assert "token" not in trace and "base64," not in wire["content"]

        def resumed(messages, tools):
            assert "collection_trace" not in json.dumps(messages)
            return {"finish_reason": "stop", "content": "完成", "tool_calls": []}
        assert run_loop(cfg(), "继续", resume=True, chat=resumed, store=store, session_id=sid)["ok"]
    finally:
        store.close()
    result = next(e for e in events if e["type"] == "tool_result")
    assert result["ok"], result
    assert result["data"]["count"] == 2 and len(calls) == 1
    progress = [e for e in events if e["type"] == "tool_progress"]
    assert [e["state"] for e in progress] == [
        "searching", "locating", "scanning", "scanning", "loading_thumbnail",
        "loading_thumbnail", "analyzing", "analyzing", "classifying", "matched", "matched", "target_reached"]
    assert progress[-1]["loaded"] == 2 and progress[-1]["satellites"] == 1
    assert "collection_trace" not in result["data"]


def test_cancel_and_missing(sources):
    prod.thumbnail(sources[0]).unlink()
    prod.thumbnail(sources[0]).unlink()
    def cancel(event):
        if event["state"] == "analyzing":
            assert prod.stop(event["token"])
    result = prod.collect(dict(PARAMS, visual_criterion="水域"), set(), {}, None,
                          cancel, lambda _: pytest.fail("stopped"))
    assert result["stopped"] and result["count"] == 0
    assert not _run(dict(PARAMS, visual_criterion="水域", vision="off"))["ok"]


def test_feedback_screening(sources, tmp_path, monkeypatch):
    monkeypatch.setenv("SR_REPAIR_ROOT", str(tmp_path))
    folder = tmp_path / "2026/12/16"
    folder.mkdir(parents=True)
    name = sources[0].parent.name.removesuffix("_PAN")
    (folder / "1.txt").write_text(f"{name},\t伪影 (问题类型:水面伪影 行列号:1,2 影像类型:PAN)\tQC", encoding="utf8")
    result = _run(dict(scope="repair", repair_date="2026-12-16", query="水面", visual_criterion="河流"),
                  hidden_dirs=set(), vision_chat=lambda _: '[{"index":1,"match":true}]')
    assert result["data"]["results"][0]["scene_id"] == scene_id_abs(sources[0])


def test_single_image_fallback_and_early_stop(sources):
    calls = []
    def vision(messages):
        calls.append(len(messages[0]["content"]))
        if calls[-1] > 3:
            raise ValueError("one image only")
        return json.dumps([{"index": 1, "match": {2: None, 3: False}.get(len(calls), True)}])

    data = prod.collect(dict(PARAMS, visual_criterion="农田", limit=2), set(), {}, None, chat=vision)
    assert data["count"] == 2 and data["scanned"] == 4
    assert calls == [5, 3, 3, 3, 3]


def test_remove_workspace_snapshot():
    result = _run(dict(remove_positions=[2]), workspace={"items": [{"scene_id": "a"}, {"scene_id": "b"}]},
                  hidden_dirs=set())
    assert result["data"]["scene_ids"] == ["b"]
    assert not _run(dict(remove_positions=[1]), workspace={}, hidden_dirs=set())["ok"]
