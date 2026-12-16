import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from backend.services import sr_experiment as service
from backend.services.scene_search import scan_root
from SR_code.variants import experiment_sr as runner


@pytest.mark.parametrize("solar,stem", [("", "PAN"), ("30", "GF")])
def test_experiment(tmp_path, monkeypatch, solar, stem):
    scene = tmp_path / "GF"
    scene.mkdir()
    source = scene / (stem + ".tif")
    source.write_bytes(b"original")
    (scene / "GF_meta.xml").write_text(f"<root><SolarAzimuth>{solar}</SolarAzimuth></root>")
    runtime = SimpleNamespace(executor="local", fake=False, locked_dir=None, python="python",
                              bundle_dir=str(tmp_path), work_dir=str(tmp_path))
    monkeypatch.setattr(service, "sr_runtime", lambda: runtime)
    monkeypatch.setattr(service, "normalize_submit_path", lambda s: s)
    monkeypatch.setattr(service, "ensure_allowed", lambda p, kind: Path(p).resolve(strict=True))
    monkeypatch.setattr(service.local_exec, "available", lambda: True)
    monkeypatch.setattr(service.local_exec, "reserve_job_id", lambda: 12)
    calls = []
    monkeypatch.setattr(service.local_exec, "submit", lambda path, job_id: calls.append(job_id))
    body = dict(lq_path=str(scene), recursive=2, iterative=4)
    for bad in [dict(recursive=4), dict(iterative=0), dict(iterative=True)]:
        with pytest.raises(ValueError):
            service.submit({**body, **bad})
    job = service.submit(body)
    assert calls == [12]
    base = tmp_path / "sr_experiments" / "12"
    products = scene / "sr_experiments" / "12"
    assert Path(job["directory"]) == products
    assert "MaskPath" not in (base / "recursive/config.xml").read_text()
    seen = []

    def process(folder, image, target, mode):
        assert folder == base / mode
        assert target.parent == products / mode
        if not seen:
            source.write_bytes(b"replacement")
        if image.name == source.name:
            assert image.read_bytes() == b"original"
        seen.append((mode, image.name))
        size = stats(image)["width"]
        if mode == "recursive" and size == 20:
            raise RuntimeError("disk full")
        target.write_text(str(size * 2 if mode == "recursive" else size))

    def stats(path):
        size = 10 if path.name == source.name else int(path.read_text())
        return dict(width=size, height=size, mean=5)

    result = runner.run(base, process, stats)
    assert result == service.snapshot(12)
    assert result["finished"] and len(result["rows"]) == 6
    assert result["rows"][1]["error"] == "disk full"
    assert seen[:3] == [("recursive", source.name), ("recursive", stem + "_sr_round1.tif"),
                        ("iterative", source.name)]
    assert seen[-1] == ("iterative", stem + "_sr_round3.tif")
    assert (products / "iterative" / (stem + "_sr_round4.tif")).read_text() == "10"
    assert source.read_bytes() == b"replacement"
    assert (products / "baseline" / source.name).read_bytes() == b"original"
    assert not list(base.rglob("*.tif"))
    assert all(p.suffix == ".tif" for p in products.rglob("*") if p.is_file())
    assert [Path(item["path"]) for item in scan_root(scene)] == [source]
    with pytest.raises(ValueError, match="拒绝覆盖"):
        service.submit(body)


def test_changed_input_fails_before_inference(tmp_path):
    source = tmp_path / "PAN.tif"
    source.write_bytes(b"replacement")
    request = dict(source=str(source), revision=[1, 0, 0], rows=[])
    (tmp_path / "request.json").write_text(json.dumps(request))
    result = runner.run(tmp_path)
    assert result["finished"] and "原图已变化" in result["error"]
    assert result["rows"] == []


def test_wrong_dimensions_are_not_published(tmp_path):
    for mode in ("recursive", "iterative"):
        (tmp_path / mode).mkdir()
    source = tmp_path / "PAN.tif"
    source.touch()
    stat = source.stat()
    request = dict(source=str(source), revision=[stat.st_ino, 0, stat.st_mtime_ns],
                   counts=dict(recursive=3, iterative=3), rows=[])
    (tmp_path / "request.json").write_text(json.dumps(request))
    def process(folder, source, target, mode):
        target.touch()
    result = runner.run(tmp_path, process, lambda p: dict(width=10 if p.name == "PAN.tif" else 11, height=10))
    assert [row["state"] for row in result["rows"]] == ["FAILED", "FAILED"]
    assert all(not Path(row["output"]).exists() for row in result["rows"])
