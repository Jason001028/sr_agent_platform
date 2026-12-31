import json
from collections import defaultdict

import pytest
from training import gpu_monitor, label_audit


def test_monitor(monkeypatch, tmp_path, capsys):
    clock = [0]
    monkeypatch.setattr(gpu_monitor.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(
        gpu_monitor.subprocess, "check_output", lambda *a, **kw: "2, 999, 85, 65, N/A"
    )
    path = tmp_path / "gpu.jsonl"
    monitor = gpu_monitor.Monitor(path, [2])
    metrics = {}
    for clock[0] in [0, 2, 3599, 3600, 3602, 7201]:
        monitor.tick(metrics)
    assert capsys.readouterr().out.count("[GPU]") == 2
    assert metrics["gpu_peak_mib"] == {"2": 999}
    assert len(path.read_text().splitlines()) == 3


def test_mask():
    spans = []
    row = {"messages": [{"tool_calls": [{"function": {"name": "do"}}]}]}
    encoded = dict(
        input_ids=[1, 2, 3, 4], labels=[-100, 2, 3, 4], loss_scale=[1, 1, 0, 1]
    )
    assert label_audit.inspect(row, lambda _: encoded, lambda _: "do", 5, spans) == (
        4,
        2,
        [],
    )
    assert spans == [[1, 2], [3, 4]]


def test_spectrum():
    np = pytest.importorskip("numpy")
    from training.analytics import spectrum

    a = np.arange(8).reshape(2, 4)
    b = np.arange(6).reshape(3, 2)
    norm, rank, values = spectrum(a, b, 2)
    assert norm == pytest.approx(np.linalg.norm(2 * b @ a))
    assert 1 < rank <= 2
    assert values == pytest.approx(np.linalg.svd(2 * b @ a, compute_uv=False)[:2])


def test_campaign(tmp_path):
    pytest.importorskip("numpy")
    from training.analytics import campaign

    (tmp_path / "tasks.jsonl").write_text(
        json.dumps(
            dict(id="A", family_id="test", prompt="foo", expected={"paths": [[]]})
        )
    )
    (tmp_path / "full").mkdir()
    (tmp_path / "full/results.jsonl").write_text(
        "\n".join(
            json.dumps(dict(id="A", eligible=x, status="pass" if x else "fail"))
            for x in (True, False)
        )
    )
    t = defaultdict(list)
    campaign(tmp_path, t)
    assert t["coverage"][0]["eligible"] == 1
    assert t["funnel"][0]["records"] == 2
    assert t["families"][0]["unavailable"] == 2


def test_render(tmp_path, monkeypatch):
    for dep in ("numpy", "matplotlib", "networkx",):
        pytest.importorskip(dep)
    import sys
    import xml.etree.ElementTree as ET

    for module in ("pptx", "openpyxl"):
        monkeypatch.setitem(sys.modules, module, None)
    from training import report_assets
    from training.figures import configure

    try:
        configure("dark", None)
    except ValueError:
        pytest.skip("no CJK font")
    (tmp_path / "training_metrics.json").write_text(
        json.dumps(dict(history=[dict(step=1, loss=0.5, learning_rate=0.001)]))
    )
    (tmp_path / "gpu.jsonl").write_text(
        json.dumps(dict(session="a", gpu=1, unix=1, elapsed=1, memory_mib=99))
    )
    audit = tmp_path / "labels.json"
    audit.write_text(
        json.dumps(
            dict(
                stats={},
                lengths=[dict(length=4, labels=1)],
                examples=[dict(length=4, labels=1, tool="test", spans=[[3, 4]])],
            )
        )
    )
    dest = tmp_path / "report"
    monkeypatch.setattr(
        "sys.argv",
        [
            "report",
            "--experiment",
            str(tmp_path),
            "--labels",
            str(audit),
            "--out",
            str(dest),
            "--dpi",
            "80",
            "--theme",
            "dark",
        ],
    )
    report_assets.main()
    files = list(dest.rglob("*.*"))
    assert len(files) == 4
    for path in files:
        assert path.suffix == ".svg"
        assert ET.parse(path).getroot().tag == "{http://www.w3.org/2000/svg}svg"
