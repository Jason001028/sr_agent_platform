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
    monkeypatch.setenv("SR_SEARCH_SESSIONS_DIR", str(tmp_path / "sessions"))
    monkeypatch.setenv("SR_TEMP_PREVIEWS_ROOT", str(tmp_path / "cache"))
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
        from PIL import Image
        img = Image.new("L", (16, 16))
        img.putdata([230 + (i + n) % 20 for i in range(256)])
        img.save(d / (name + "_thumb.jpg"), quality=100)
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
    assert card.json()["discovery"]
    assert not _run(dict(PARAMS, production_date="../"))["ok"]


def test_repeated_production_runs_do_not_take_slots(sources):
    folder = sources[0].parent.parent.parent
    d = write_scene(folder / (BASE + "_000_L1_PAN"), BASE + "_0001_000_L1_PAN").parent
    other_run = write_tif(d, "PAN.tif")
    result = _run(dict(PARAMS, limit=2))["data"]
    assert [r["scene_id"] for r in result["results"]] == [scene_id_abs(other_run), scene_id_abs(sources[1])]
    result = _run(dict(PARAMS, limit=2, import_cards=True),
                  workspace={"items": [{"scene_id": scene_id_abs(other_run)}]})["data"]
    assert [r["scene_id"] for r in result["results"]] == list(map(scene_id_abs, sources[1:3]))


def test_duplicate_visual_candidates_are_replaced_before_classification(sources):
    prod.thumbnail(sources[1]).write_bytes(prod.thumbnail(sources[0]).read_bytes())
    prod.thumbnail(sources[3]).write_bytes(prod.thumbnail(sources[2]).read_bytes())
    images = []

    def vision(messages):
        batch = messages[0]["content"][2::2]
        images.extend(item["image_url"]["url"] for item in batch)
        return json.dumps([dict(index=i+1, match=True) for i in range(len(batch))])

    data = prod.collect(dict(PARAMS, limit=3, visual_criterion="农田"), set(), {}, None, chat=vision)
    assert len(set(images)) == len(images) == 4
    assert data["count"] == 3
    assert [r["scene_id"] for r in data["results"]] == list(map(scene_id_abs, sources[::2]))
    assert data["collection_trace"]["excluded"] == 2


def test_visual_loop(sources, tmp_path):
    events = []
    calls = []

    def chat(messages, tools):
        if not tools:
            blocks = messages[0]["content"]
            assert blocks[2]["image_url"]["url"].startswith("data:image/jpeg;base64,")
            assert "reason" not in blocks[0]["text"]
            calls.append(1)
            return {"content": json.dumps([[i, True, "农田"] for i in range(1, 5)])}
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
        "searching", "locating", "scanning", "scanning", *(["loading_thumbnail"] * 4),
        *(["analyzing"] * 4), "classifying", "matched", "matched", "rejected", "rejected", "target_reached"]
    assert progress[-1]["loaded"] == 4 and progress[-1]["satellites"] == 1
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
    assert calls == [9, 3, 3, 3, 3]


def test_last_slot_still_batches_and_caps_hits(sources):
    sizes = []
    def vision(messages):
        size = len(messages[0]["content"]) // 2
        sizes.append(size)
        return json.dumps([[i, len(sizes) == 2 or i == 1, "农田"] for i in range(1, size + 1)])

    data = prod.collect(dict(PARAMS, visual_criterion="农田", limit=2), set(), {}, None, chat=vision)
    assert sizes == [4, 2]
    assert [r["scene_id"] for r in data["results"]] == [scene_id_abs(sources[i]) for i in (0, 4)]
    assert data["collection_trace"]["rows"][-1]["reason"] == "符合条件，已满额跳过"


def test_fallback_stops_when_one_slot_filled(sources):
    sizes = []
    def vision(messages):
        sizes.append(len(messages[0]["content"]) // 2)
        return '[[1,true,"农田"]]'

    data = prod.collect(dict(PARAMS, visual_criterion="农田", limit=1), set(), {}, None, chat=vision)
    assert sizes == [4, 1]
    assert data["count"] == 1
    assert all(r["state"] == "rejected" for r in data["collection_trace"]["rows"][1:])


def test_remove_workspace_snapshot():
    result = _run(dict(remove_positions=[2]), workspace={"items": [{"scene_id": "a"}, {"scene_id": "b"}]},
                  hidden_dirs=set())
    assert result["data"]["scene_ids"] == ["b"]
    assert not _run(dict(remove_positions=[1]), workspace={}, hidden_dirs=set())["ok"]


def test_gray_cache_and_fallback(sources, monkeypatch):
    from PIL import Image
    import io
    src = sources[0]
    path = prod.thumbnail(src)
    original = path.read_bytes()
    first = prod.jpeg(src)
    with Image.open(io.BytesIO(first)) as img:
        assert img.mode == "L" and img.getextrema()[1] - img.getextrema()[0] > 160
    with monkeypatch.context() as patch:
        patch.setattr(prod, "enhance", lambda _: pytest.fail("cache miss"))
        assert prod.jpeg(src) == first
    assert path.read_bytes() == original
    backup = src.parent / (src.parent.name + ".jpg")
    backup.write_bytes(original)
    Image.new("L", (32, 32), 255).save(path)
    assert prod.jpeg(src) == first
    Image.new("L", (32, 32), 255).save(backup)
    with pytest.raises(ValueError):
        prod.jpeg(src)


def test_zero_matches_ends_without_retry(sources):
    from PIL import Image
    folder = sources[0].parent.parent
    for n in range(7, 18):
        name = f"{BASE}_{n:04}_001_L1_PAN"
        d = write_scene(folder, name).parent
        img = Image.new("L", (16, 16))
        img.putdata([230 + (i + n) % 20 for i in range(256)])
        img.save(d / (name + "_thumb.jpg"), quality=100)
        write_tif(d, "PAN.tif")
    events = []
    def chat(messages, tools):
        if tools:
            assert len(messages) == 2
            return {"finish_reason":"tool_calls", "content":None, "tool_calls":[
                {"id":"first","name":"search_scenes","arguments":json.dumps(dict(
                    PARAMS, limit=3, random_order=True, visual_criterion="沿河自然景观", import_cards=True))},
                {"id":"repeat","name":"search_scenes","arguments":json.dumps(PARAMS)}]}
        return {"content":json.dumps([dict(index=i+1,match=False)
            for i in range(len(messages[0]["content"])//2)])}
    result = run_loop(cfg(), "随机找三张沿河自然景观", chat=chat, on_step=events.append)
    assert result["ok"] and result["turns"] == 1 and "已查 17 景，命中 0 景" in result["answer"]
    assert len([e for e in events if e["type"] == "tool_result"]) == 1


def test_stop_interrupts_model_and_releases():
    import asyncio
    import threading
    from backend.agent import turn_stop
    from backend.api.platform import _chat_run_id, stop_chat_turn
    key = _chat_run_id("sid", "request")
    event = turn_stop.active[key] = threading.Event()
    token = turn_stop.current.set(event)
    released = []
    async def model():
        try:
            assert not stop_chat_turn("other", "request")["stopped"]
            assert stop_chat_turn("sid", "request")["stopped"]
            await asyncio.sleep(10)
        finally:
            released.append(True)
    try:
        with pytest.raises(InterruptedError):
            asyncio.run(turn_stop.interruptible(model()))
        assert released == [True]
    finally:
        turn_stop.current.reset(token)
        turn_stop.active.pop(key)


def test_production_report_and_viewer_actions(sources, tmp_path):
    events = []
    store = Store(tmp_path / 'viewer.sqlite')
    def chat(messages, tools):
        if not tools:
            n = (len(messages[0]['content']) - 1) // 2
            return {'content': json.dumps([[i, i == 1, 'farm'] for i in range(1,n+1)])}
        assert {'manage_collection','control_viewer','production_report'} <= {t['function']['name'] for t in tools}
        args = dict(action='export', days=2, end_date='2026-12-07', satellite='GF07',
                    product='PAN', visual_criterion='farm')
        return dict(finish_reason='tool_calls', content=None, tool_calls=[
            dict(id='r', name='production_report', arguments=json.dumps(args))])
    try:
        result = run_loop(cfg(), 'export', store=store, chat=chat, on_step=events.append,
                          viewer_snapshot={'workspace': {'items': [], 'version': 0}})
        event = next(e for e in events if e['type']=='tool_result')
        assert event['ok'], event
        data = event['data']
        assert data['counts'] == {SAT+'/PAN':6}
        assert data['missing_days'] == ['2026-12-06']
        assert data['visual_checked'] == 6
        assert data['serials'] == [sources[0].parent.name, sources[4].parent.name]
        assert result['ok']
    finally:
        store.close()


def test_viewer_commands_validate_before_dispatch():
    from backend.tools.viewer_actions import tools
    from backend.tools.contract import ToolRegistry
    registry = ToolRegistry(tools(None, None))
    assert not registry.invoke('control_viewer', {'action':'open'})['ok']
    assert not registry.invoke('control_viewer', {'action':'pixel','x':-1,'y':2})['ok']
    assert not registry.invoke('manage_collection', {'action':'remove','selected_only':False})['ok']
    assert registry.invoke('manage_collection', {'action':'sample','count':5,'balanced':True})['ok']
    assert registry.invoke('control_viewer', {'action':'open','position':3})['data']['position'] == 3


def test_report_history_retains_breakdown_without_serials():
    data = dict(action='export', total=3, counts={'GF07/PAN':3}, daily={'2026-12-07':3},
                exported=2, unknown=1, serials=['private'])
    row = _project_message(2, dict(role='tool', tool_call_id='report',
                           content=json.dumps(dict(ok=True, data=data))), {'report':'production_report'})
    assert row['data'] == {k:v for k,v in data.items() if k != 'serials'}

def test_resume_three_times_without_repeat(sources, monkeypatch):
    images = set()

    def reject(messages):
        image = messages[0]["content"][2]["image_url"]["url"]
        assert image not in images
        images.add(image)
        return '[[1,false,"农田"]]'

    params = dict(PARAMS, visual_criterion="机场", limit=2, random_order=True)
    for i in range(4):
        data = _run(dict(params, budget=1), hidden_dirs=set(), vision_chat=reject)["data"]
        assert data["status"] == "budget_reached"
        assert data["remaining"] == 5 - i
        assert data["collection_trace"]["judged"] == i + 1
        params = dict(resume_id=data["resume_id"])
        monkeypatch.setattr(prod, "candidates", lambda *a: pytest.fail("rescanned"))
    assert len(images) == 4


def test_production_metadata_before_vision(sources):
    params = dict(PARAMS, sensor="pms", date_from="2026-12-06", date_to="2026-12-06",
                  query="_0002_", visual_criterion="机场")
    result = _run(params, hidden_dirs=set(), vision_chat=lambda _: '[[1,true,"机场"]]')
    assert result["data"]["results"][0]["scene_id"] == scene_id_abs(sources[1])
    for change in [dict(sensor="SAR"), dict(date_from="2026-12-07", date_to="2026-12-08"),
                   dict(date_from="2026-12-04", date_to="2026-12-05")]:
        data = _run(dict(params, **change), hidden_dirs=set(), vision_chat=lambda _: pytest.fail("vision"))["data"]
        assert data["count"] == 0 and data["collection_trace"]["filtered"] == 1
    assert not _run(dict(params, unverified="云量小于5%"), hidden_dirs=set())["ok"]


def test_pause_then_add_from_reserve(sources):
    def pause(event):
        if event["state"] == "analyzing":
            assert prod.pause(event["token"])

    data = prod.collect(dict(PARAMS, limit=1, visual_criterion="机场"), set(), {}, None,
                        pause, lambda _: pytest.fail("paused"))
    assert data["status"] == "paused" and data["remaining"] == 6
    args = dict(resume_id=data["resume_id"])
    first = prod.collect(args, set(), {}, None, chat=lambda _: json.dumps([[i, True, "机场"] for i in range(1, 5)]))
    assert first["count"] == 1
    second = prod.collect(dict(args, additional=2), set(), {}, None, chat=lambda _: pytest.fail("repeat"))
    assert second["total_matched"] == 3
    assert [r["scene_id"] for r in second["results"]] == list(map(scene_id_abs, sources[1:3]))


def test_resume_latest_in_chat(sources, tmp_path):
    store = Store(tmp_path / "chat.db")
    sid = store.create_session()
    args = dict(PARAMS, budget=1, limit=2, visual_criterion="机场")
    events = []

    def chat(messages, tools):
        if not tools:
            return {"content": '[[1,true,"机场"]]'}
        return dict(finish_reason="tool_calls", content=None, tool_calls=[
            dict(id="next" if "resume_id" in args else "first", name="search_scenes", arguments=json.dumps(args))])

    try:
        run_loop(cfg(), "找两景", store=store, session_id=sid, chat=chat, on_step=events.append)
        args = dict(resume_id="latest", budget=1)
        result = run_loop(cfg(), "继续找", resume=True, store=store, session_id=sid, chat=chat, on_step=events.append)
        assert "累计命中 2/2" in result["answer"]
        results = [e["data"] for e in events if e["type"] == "tool_result"]
        assert results[0]["resume_id"] == results[1]["resume_id"]
        assert results[0]["results"] != results[1]["results"]
    finally:
        store.close()


def test_failed_batch_retries_only_unfinished(sources):
    def fail(messages):
        raise RuntimeError("offline")

    first = prod.collect(dict(PARAMS, limit=2, visual_criterion="机场"), set(), {}, None, chat=fail)
    assert first["status"] == "failed" and first["remaining"] == 6
    resumed = prod.collect(dict(resume_id=first["resume_id"], budget=1), set(), {}, None,
                           chat=lambda _: '[[1,true,"机场"]]')
    assert resumed["results"][0]["scene_id"] == scene_id_abs(sources[0])
    assert resumed["collection_trace"]["batches"] == 2


def test_resume_rechecks_hidden_and_preserves_filters(sources):
    first = prod.collect(dict(PARAMS, sensor="PMS", limit=3, budget=1), set(), {}, None)
    args = dict(resume_id=first["resume_id"])
    assert not _run(dict(args, sensor="SAR"), hidden_dirs=set())["ok"]
    data = _run(args, hidden_dirs={prod.scenes.dir_key(sources[1].parent)})["data"]
    assert data["status"] == "target_reached"
    assert [row["scene_id"] for row in data["results"]] == list(map(scene_id_abs, sources[2:4]))
