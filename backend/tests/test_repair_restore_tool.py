"""The Agent only inspects; a real Viewer click performs the restore."""
import json
import tempfile
from pathlib import Path

from SR_code.variants import repair_sr
from backend.services import repair_restore
from backend.services.viewer_context import bind_registry
from backend.tools import build_builtin_registry, repair_restore as tool


def make_scene(root: Path) -> Path:
    scene = root / "JXGF07A03_TEST_20260101000000_200500001_101_0001_001_L1_PAN"
    scene.mkdir()
    (scene / (scene.name + "_meta.xml")).write_text(
        "<Meta><SolarAzimuth></SolarAzimuth></Meta>", encoding="utf-8")
    body = scene / "PAN.tif"
    body.write_bytes(b"sr-product-pixels")
    backup = scene / "PAN_old_latest.tif"
    backup.write_bytes(b"pre-repair")
    debug = scene / "Debug"
    debug.mkdir()
    (debug / "_SRREPAIR_test.json").write_text(json.dumps({
        "mode": repair_sr.MODE,
        "output": body.as_posix(),
        "backup": backup.as_posix(),
        "backup_signature": repair_sr.signature(backup),
    }), encoding="utf-8")
    return body


def test_restore_tool_requires_bound_scene():
    registry = bind_registry(build_builtin_registry(), None, store=object())
    assert not registry.invoke(tool.TOOL_NAME, {})["ok"]


def test_restore_tool_reports_state_without_writing(monkeypatch):
    with tempfile.TemporaryDirectory() as tmp:
        body = make_scene(Path(tmp))
        monkeypatch.setattr(tool.paths, "scene_id_to_abs", lambda _id, _root: body)
        monkeypatch.setattr(tool.paths, "scenes_root", lambda: Path(tmp))
        item = build_builtin_registry().get(tool.TOOL_NAME)
        bound = tool.bound_tool(item, snapshot={"current": {
            "scene_id": "scene", "source_revision": repair_restore.inspect_scene(body.parent)["revision"],
        }})
        result = bound.run()
        assert result["ok"]
        state = result["data"]
        assert state["available"] is True
        assert "必须由用户" in state["instruction"]
        assert body.read_bytes() == b"sr-product-pixels"
        assert (body.parent / "PAN_old_latest.tif").is_file()
        assert not list((body.parent / "Debug").glob("_SRRESTORE_*.json"))
