from io import BytesIO
from pathlib import Path
from struct import pack

from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image

from backend.api import paths, demo_gif


def sample(color, ticks):
    buf = BytesIO()
    Image.new("RGB", (64, 32), color).save(buf, "JPEG")
    return pack(">II", ticks, buf.tell()) + buf.getvalue()


def test_demo_api(tmp_path):
    app = FastAPI()
    app.state.scenes_root = tmp_path
    app.include_router(demo_gif.router)
    source = tmp_path / "PAN.tif"
    Image.new("L", (64, 32)).save(source)
    original = source.read_bytes()
    url = "/api/scenes/" + paths.scene_id(source.name) + "/demo-gif"
    client = TestClient(app)
    data = sample("red", 2) + sample("blue", 298)
    for mode in ["Global", "Agent", "Canvas", "Canvas"]:
        response = client.post(url, params={"mode": mode}, content=data)
        assert response.status_code == 200, response.text
        dest = Path(response.json()["path"])
        assert dest.parent == tmp_path / "Demo" and dest.name.startswith(mode + "_")
        with Image.open(dest) as gif:
            assert gif.size == (64, 32) and gif.info["loop"] == 0
            assert gif.info["duration"] == 200 and gif.convert("RGB").getpixel((0,0))[0] > 240
            gif.seek(1)
            assert gif.info["duration"] == 29800 and gif.convert("RGB").getpixel((0,0))[2] > 240
    longest = data + sample("green", 900)
    assert client.post(url+"?mode=Agent", content=longest).status_code == 200
    for invalid in [b"", data[:-1], longest + sample("blue", 1), b"garbage"]:
        assert client.post(url+"?mode=Canvas", content=invalid).status_code == 422
    assert client.post(url+"?mode=../bad", content=data).status_code == 422
    assert len(list((tmp_path / "Demo").iterdir())) == 5
    assert source.read_bytes() == original


def test_fps_timing_and_video_validation(tmp_path):
    app = FastAPI()
    app.state.scenes_root = tmp_path
    app.include_router(demo_gif.router)
    Image.new("L", (32, 32)).save(tmp_path / "PAN.tif")
    url = "/api/scenes/" + paths.scene_id("PAN.tif") + "/demo-"
    client = TestClient(app)
    for rate in (10, 15, 20, 25, 30):
        body = sample("green", 1) * rate
        result = client.post(url + f"gif?mode=Agent&fps={rate}", content=body)
        assert result.status_code == 200
        with Image.open(result.json()["path"]) as gif:
            elapsed = 0
            for i in range(rate):
                gif.seek(i)
                elapsed += gif.info["duration"]
            assert elapsed == 1000
    for invalid in ("gif?fps=60", "mp4?fps=25", "mp4?fps=30", "exe?fps=60"):
        assert client.post(url + invalid + "&mode=Global", content=b"invalid").status_code == 422
    assert len(list((tmp_path / "Demo").iterdir())) == 5


def test_materials_and_gif_join(tmp_path):
    app = FastAPI()
    app.state.scenes_root = tmp_path
    app.include_router(demo_gif.router)
    Image.new("L", (32, 32)).save(tmp_path / "PAN.tif")
    client = TestClient(app)
    root = "/api/scenes/" + paths.scene_id("PAN.tif")
    history = root + "/materials"
    png = BytesIO()
    Image.new("RGB", (32, 64), "green").save(png, "PNG")
    response = client.post(root + "/demo-png?mode=Custom", content=png.getvalue())
    path = Path(response.json()["path"])
    assert path.name.startswith("Custom_")
    assert client.get(history).json() == [path.name]
    assert client.get(history + "/" + path.name).content == path.read_bytes()
    assert client.get(history + "/PAN.tif").status_code == 400
    assert client.post(root + "/demo-png?mode=Base", content=b"bad").status_code == 422
    clips = []
    for color in ("red", "blue"):
        response = client.post(root + "/demo-gif?mode=Global", content=sample(color, 3))
        clips.append(Path(response.json()["path"]).name)
    result = client.post(history + "/join", json=clips)
    assert result.status_code == 200
    with Image.open(result.json()["path"]) as gif:
        assert gif.n_frames == 2 and gif.info["loop"] == 0
        assert gif.convert("RGB").getpixel((0,0))[0] > 240
        gif.seek(1)
        assert gif.convert("RGB").getpixel((0,0))[2] > 240
        assert gif.info["duration"] == 300
    assert client.post(history + "/join", json=["../test.gif", clips[0]]).status_code == 400
    assert len(client.get(history).json()) == 4
