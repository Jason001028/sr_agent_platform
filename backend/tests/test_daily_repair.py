from datetime import datetime, timedelta, timezone

from backend.tools.search_scenes import _run


def test_daily(tmp_path, monkeypatch):
    monkeypatch.setenv("SR_REPAIR_ROOT", str(tmp_path))
    today = datetime.now(timezone(timedelta(hours=8)))
    folder = tmp_path / today.strftime("%Y/%m/%d")
    folder.mkdir(parents=True)
    name = "JL1KF02B02_PMS03_20261128124514_200556275_101_0025_001_L1"
    text = f"{name},\t产品存在伪影 (问题类型:产品存在水面伪影 行列号:20930.00,6300.00 影像类型:PAN)\t李\n\n{name}\t修复通过"
    for enc in ("gbk", "utf-8-sig"):
        (folder / (enc + ".TXT")).write_bytes(text.encode(enc))
    (folder / "wrapped.txt").write_bytes(text.replace("水面伪影", "水面\r\n伪影").encode())
    (folder / "notes.txt").write_bytes(b"ignore")
    result = _run({"scope": "repair"})["data"]
    assert result["valid_files"] == 3 and result["count"] == 1 and not result["import_cards"]
    row = result["results"][0]
    assert (row["row"], row["col"], row["document_status"]) == (20930, 6300, "修复通过")
    assert _run({"scope": "repair", "query": "模糊"})["data"]["count"] == 0
    assert _run({"scope": "repair", "import_cards": True})["data"]["import_cards"]
    assert not _run({"scope": "repair", "repair_date": "../"})["ok"]
    assert (folder / "gbk.TXT").read_bytes() == text.encode("gbk")
