import json
import threading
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
    (scene / "GF_meta.xml").write_text(f"<root><SolarAzimuth>{solar}</SolarAzimuth><DataBits>{12 if solar else 14}</DataBits></root>")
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
    for bad in [dict(recursive=-1), dict(recursive=False), dict(normalize_uint16=1), dict(recursive=4), dict(iterative=0), dict(iterative=True)]:
        with pytest.raises(ValueError):
            service.submit({**body, **bad})
    with monkeypatch.context() as missing:
        missing.setattr(service, "RUNNER", tmp_path / "experiment_sr.py")
        missing.setattr(service.local_exec, "reserve_job_id", lambda: pytest.fail("reserved incomplete deployment"))
        with pytest.raises(ValueError, match="experiment_sr.py"):
            service.submit(body)
    template = tmp_path / "espan3_2026_gf04_tile500.yml"
    original = "max_dn: 16383\nnetwork_G:\n  which_model_G: Espan2\npath:\n  pretrain_model_G: old.pth\n"
    template.write_text(original)
    monkeypatch.setattr(service.run_sr, "DEFAULT_OPTIONS_YML", str(template))
    with pytest.raises(ValueError, match="未知"):
        service.submit(dict(body, model="../other.pth"))
    model = "Espan2-50w-newSRv4p2.pth"
    with pytest.raises(ValueError, match="缺失"):
        service.submit(dict(body, model=model))
    (tmp_path / model).write_bytes(b"test")
    job = service.submit(dict(body, model=model))
    assert job["model"] == model and template.read_text() == original
    assert calls == [12]
    with monkeypatch.context() as sweep:
        sweep.setattr(service.local_exec, "reserve_job_id", lambda: 14)
        (scene / "GF_NOSR.tif").write_bytes(b"nosr")
        mask = scene / (stem + "_mask.tif")
        mask.write_bytes(b"mask")
        plan = service.submit(dict(lq_path=str(scene), dn_sweep=True, output_dir=str(tmp_path)))
        assert plan["levels"] == ([1023, 2047, 4095, 8191, 16383] if solar else [4095, 8191, 16383, 32767, 65535])
        assert plan["mask"] == str(mask)
        assert plan["directory"] == str(tmp_path / "dn_sweep_14")
        mask.unlink()
        (scene / "GF_NOSR.tif").unlink()
    with monkeypatch.context() as solo:
        solo.setattr(service.local_exec, "reserve_job_id", lambda: 13)
        only = service.submit(dict(body, recursive=0, normalize_uint16=True))
        assert only["counts"] == {"iterative": 4} and only["normalize_uint16"]
        single = tmp_path / "sr_experiments" / "13"
        assert not (single / "recursive").exists()
        assert service.ET.parse(single / "iterative/config.xml").findtext("NormalizeUInt16") == "1"
    base = tmp_path / "sr_experiments" / "12"
    products = scene / "sr_experiments" / "12"
    assert Path(job["directory"]) == products
    assert "MaskPath" not in (base / "recursive/config.xml").read_text()
    options = base / "espan_experiment.yml"
    assert options.read_text().strip() == original.replace("old.pth", (tmp_path / model).as_posix()).strip()
    for mode in ("recursive", "iterative"):
        assert service.ET.parse(base / mode / "config.xml").findtext("OPT") == str(options)
    seen = []
    started = threading.Barrier(2)

    def process(folder, image, target, mode):
        assert folder == base / mode
        assert target.parent == products / mode
        if image.name == source.name:
            started.wait(timeout=5)
        if mode == "recursive" and image.name == source.name:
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
    recursive = [row for row in result["rows"] if row["mode"] == "recursive"]
    assert recursive[1]["error"] == "disk full"
    assert all(row["gpu"] == (1 if row["mode"] == "recursive" else 2) for row in result["rows"])
    assert [name for mode, name in seen if mode == "recursive"] == [source.name, stem + "_sr_round1.tif"]
    assert [name for mode, name in seen if mode == "iterative"] == [
        source.name, *(stem + "_sr_round%d.tif" % i for i in range(1, 4))]
    assert (products / "iterative" / (stem + "_sr_round4.tif")).read_text() == "10"
    with monkeypatch.context() as report:
        report.setattr(service.local_exec, "reserve_job_id", lambda: 15)
        plan = service.submit({"report_for": "12"})
        assert plan["rounds"] == [1, 2, 3, 4]
        assert Path(plan["inputs"][0]).read_bytes() == b"original"
        assert Path(plan["directory"]).parent == products
    assert source.read_bytes() == b"replacement"
    assert (products / "baseline" / source.name).read_bytes() == b"original"
    assert not list(base.rglob("*.tif"))
    assert all(p.suffix == ".tif" for p in products.rglob("*") if p.is_file())
    assert [Path(item["path"]) for item in scan_root(scene)] == [source]
    with pytest.raises(ValueError, match="拒绝覆盖"):
        service.submit(body)


def test_mask_regions_join_across_strips_and_scale():
    import numpy as np
    mask = np.zeros((280, 50), dtype=np.uint8)
    mask[252:256, 1:3] = 1
    mask[256:260, 3:5] = 1
    mask[10:16, 10:12] = mask[10:16, 18:20] = 1
    mask[16, 10:20] = 1
    band = SimpleNamespace(XSize=50, YSize=280,
        ReadAsArray=lambda x, y, w, h: mask[y:y+h, x:x+w])
    regions = runner.mask_regions(band, 100, 560)
    assert [sum(b-a for _, a, b in runs) for runs in regions] == [136, 64]
    mask[:] = 0
    with pytest.raises(ValueError, match="16"):
        runner.mask_regions(band, 100, 560)


def test_independent_sweep_and_profile(tmp_path, monkeypatch):
    import sys
    import numpy as np
    pytest.importorskip("matplotlib")
    scene = tmp_path / "GF"
    scene.mkdir()
    files = {"PAN.tif": b"original", "GF_NOSR.tif": b"nosr", "PAN_mask.tif": b"mask",
             "GF_meta.xml": b"meta"}
    signatures = {}
    for name, content in files.items():
        path = scene / name
        path.write_bytes(content)
        st = path.stat()
        signatures[str(path)] = [st.st_ino, st.st_size, st.st_mtime_ns]
    levels = [16383, 24575, 32767, 49151, 65535]
    output = tmp_path / "results"
    data = dict(source=str(scene / "PAN.tif"), scene="GF", directory=str(output),
                mask=str(scene / "PAN_mask.tif"), nosr=str(scene / "GF_NOSR.tif"),
                signatures=signatures, levels=levels, rows=[])
    (tmp_path / "request.json").write_text(json.dumps(data))
    (tmp_path / "repair.xml").write_text("<cfg><DatarootLQ/><MaskPath/><RepairNOSR/></cfg>")
    mask = np.zeros((64, 64), dtype=np.uint8)
    mask[5:12, 3:15] = 255
    mask[9:23, 25:40] = 255
    mask[55, 45] = 255

    def dataset(path):
        pixels = np.arange(4096, dtype=np.uint16).reshape(64, 64)
        if path.endswith("_mask.tif"):
            pixels = mask
        elif "PAN_dn" in path:
            pixels[5:12, 3:15] += 12
            pixels[9:23, 25:40] -= 8
        band = SimpleNamespace(XSize=64, YSize=64,
            ReadAsArray=lambda x, y, w, h: pixels[y:y+h, x:x+w])
        return SimpleNamespace(RasterXSize=64, RasterYSize=64, GetRasterBand=lambda i: band)

    gdal = SimpleNamespace(UseExceptions=lambda: None, Open=dataset)
    monkeypatch.setitem(sys.modules, "osgeo", SimpleNamespace(gdal=gdal))
    seen = []

    def repair(cmd, check):
        tree = service.ET.parse(cmd[cmd.index("-f")+1])
        private = Path(tree.findtext("DatarootLQ"))
        assert private != scene
        for name, content in files.items():
            assert (private / name).read_bytes() == content
        seen.append(int(tree.findtext("ExperimentMaxDN")))
        (private / "GF_meta.xml").write_bytes(b"modified")
        (private / "PAN.tif").rename(private / "PAN_old_latest.tif")
        (private / "PAN.tif").write_text(str(seen[-1]))

    with monkeypatch.context() as process:
        process.setattr(runner, "subprocess", SimpleNamespace(run=repair))
        result = runner.run(tmp_path)
    assert "error" not in result and seen == levels
    assert [int(Path(r["output"]).read_text()) for r in result["rows"]] == levels
    assert result["roi_count"] == 2
    assert Path(result["overview"]).is_file()
    records = json.loads((output / "summary.json").read_text())["regions"]
    assert [r["pixels"] for r in records] == [84, 210]
    for index, (r, delta) in enumerate(zip(records, [12, -8]), 1):
        assert [item["delta"] for item in r["results"]] == [delta]*5
        assert Path(r["profile"]) == output / "profiles" / ("ROI_%03d.jpg" % index)
        assert Path(r["profile"]).is_file()
    request = dict(report_for="12", inputs=[data["source"]] + [r["output"] for r in result["rows"]]*2,
                   rounds=list(range(1, 11)), rows=[], directory=str(tmp_path / "replot"))
    (tmp_path / "request.json").write_text(json.dumps(request))
    report = runner.run(tmp_path, process=lambda *args: pytest.fail("unexpected inference"))
    assert "error" not in report and report["roi_count"] == 1
    pages = json.loads((tmp_path / "replot/summary.json").read_text())["regions"]
    assert [v["round"] for page in pages for v in page["results"]] == request["rounds"]
    assert all(Path(page["profile"]).is_file() for page in pages)
    assert Path(result["report"]).read_bytes().startswith(bytes([255, 216]))
    assert {p.name: p.read_bytes() for p in scene.iterdir()} == files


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


def test_stop_only_matching_experiment(tmp_path, monkeypatch):
    base = tmp_path / "sr_experiments" / "42"
    base.mkdir(parents=True)
    (base / "progress.json").write_text(json.dumps(dict(
        job="42", finished=False, rows=[dict(state="RUNNING")])))
    monkeypatch.setattr(service, "sr_runtime", lambda: SimpleNamespace(work_dir=tmp_path))
    executor = service.local_exec
    stopped = []
    monkeypatch.setattr(executor, "cancel", lambda job: stopped.append(job) or True)
    monkeypatch.setattr(executor, "status", lambda job: dict(
        active=not stopped, state="CANCELLED" if stopped else "RUNNING"))
    monkeypatch.setattr(executor, "job_for_script", lambda path: 41)
    with pytest.raises(ValueError):
        service.cancel(42)
    assert not stopped
    monkeypatch.setattr(executor, "job_for_script", lambda path: 42 if path == base / "experiment.sh" else None)
    result = service.cancel(42)
    assert stopped == [42] and result["finished"] and result["cancelled"]
    assert result["rows"][0]["state"] == "CANCELLED"


def test_unknown_experiment_surfaces_launch_error(tmp_path, monkeypatch):
    base = tmp_path / "sr_experiments" / "102"
    base.mkdir(parents=True)
    (base / "request.json").write_text(json.dumps(dict(job="102", finished=False, rows=[])))
    log = tmp_path / "experiment.102.out"
    log.write_text("python: can't open file 'experiment_sr.py': [Errno 2] No such file")
    monkeypatch.setattr(service, "sr_runtime", lambda: SimpleNamespace(work_dir=tmp_path))
    monkeypatch.setattr(service.local_exec, "status", lambda job: dict(active=None, state="UNKNOWN"))
    result = service.snapshot(102)
    assert result["finished"] and "[Errno 2]" in result["error"] and str(log) in result["error"]


@pytest.mark.parametrize("mode,gpu", [("recursive", "1"), ("iterative", "2")])
def test_experiment_child_gpu(tmp_path, monkeypatch, mode, gpu):
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "0")
    target = tmp_path / "output.tif"

    def launch(command, env, **kwargs):
        assert env["CUDA_VISIBLE_DEVICES"] == gpu and env["CUDA_DEVICE_ORDER"] == "PCI_BUS_ID"
        target.touch()
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(runner.subprocess, "run", launch)
    runner.execute(tmp_path, tmp_path / "source.tif", target, mode)
    assert runner.os.environ["CUDA_VISIBLE_DEVICES"] == "0"


def test_gpu_refuses_low_memory_and_wrong_physical_card(monkeypatch):
    reply = SimpleNamespace(returncode=0, stdout=b"2, 00000000:41:00.0, 1024")
    monkeypatch.setattr(runner.subprocess, "run", lambda *args, **kwargs: reply)
    with pytest.raises(RuntimeError, match="显存不足"):
        runner.check_gpu("iterative")
    reply.stdout = b"2, 00000000:41:00.0, 8192"

    class Driver:
        def cuInit(self, flag):
            return 0

        def cuDeviceGetCount(self, count):
            count._obj.value = 1
            return 0

        def cuDeviceGetPCIBusId(self, bus, size, device):
            bus.value = self.address
            return 0

    driver = Driver()
    monkeypatch.setattr(runner.ctypes, "CDLL", lambda name: driver)
    driver.address = b"0000:01:00.0"
    with pytest.raises(RuntimeError, match="不一致"):
        runner.verify_device("iterative")
    driver.address = b"0000:41:00.0"
    runner.verify_device("iterative")
