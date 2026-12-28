"""Save browser H.264 recordings or encode timed JPEG samples as looping GIFs."""
import re
from datetime import datetime
from io import BytesIO
from pathlib import Path
from struct import unpack
from tempfile import NamedTemporaryFile
from typing import Literal
from threading import Lock

from fastapi import APIRouter, HTTPException, Request, Body
from fastapi.responses import FileResponse
from starlette.concurrency import run_in_threadpool
from PIL import GifImagePlugin, Image, ImageSequence, UnidentifiedImageError

from backend.api import paths

router = APIRouter()
LIMIT = 48 * 1024**2
_encoder = Lock()


def encode(data, stream, fps):
    offset = elapsed = 0
    size = None
    while offset < len(data):
        if len(data) - offset < 8:
            raise ValueError
        ticks, length = unpack(">II", data[offset:offset+8])
        offset += 8
        elapsed += ticks
        if not ticks or elapsed > 120 * fps or not 0 < length <= len(data)-offset:
            raise ValueError
        with Image.open(BytesIO(data[offset:offset+length]), formats=["JPEG"]) as image:
            if max(image.size) > 1280 or (size and size != image.size):
                raise ValueError
            frame = image.convert("RGB").quantize(256, method=2)
        offset += length
        if not size:
            stream.writelines(GifImagePlugin.getheader(frame, info={"loop": 0})[0])
        # Round cumulative time to GIF centiseconds so fractional delays do not drift.
        delay = round(elapsed * 100 / fps) - round((elapsed - ticks) * 100 / fps)
        stream.writelines(GifImagePlugin.getdata(frame, duration=delay*10, include_color_table=bool(size)))
        size = frame.size
    if not size:
        raise ValueError
    stream.write(b";")


def validate_mp4(data):
    # Only accept complete ISO BMFF boxes from the browser's AVC recorder.
    offset = 0
    boxes = set()
    while offset < len(data):
        length = int.from_bytes(data[offset:offset+4], "big")
        tag = bytes(data[offset+4:offset+8])
        if length < 8 or offset + length > len(data) or (not offset and tag != b"ftyp"):
            raise ValueError
        if tag == b"moov" and b"avcC" not in data[offset:offset+length]:
            raise ValueError
        boxes.add(tag)
        offset += length
    if not {b"ftyp", b"moov", b"mdat"} <= boxes:
        raise ValueError


def demo_directory(source, *, create=False):
    parent = source.resolve(strict=True).parent
    directory = parent / "Demo"
    if create:
        directory.mkdir(exist_ok=True)
    if directory.is_symlink() or directory.resolve() != directory:
        raise HTTPException(403, "Invalid Demo directory")
    return directory


def save_demo(source, mode, data, fmt, fps, *, clips=None):
    directory = demo_directory(source, create=True)
    output = NamedTemporaryFile(dir=directory, suffix=".tmp", delete=False)
    temp = Path(output.name)
    try:
        with output:
            if clips:
                with _encoder:
                    join_gifs(clips, output)
            elif fmt == "png":
                with Image.open(BytesIO(data), formats=["PNG"]) as image:
                    if max(image.size) > 4096 or image.width * image.height > 10000000:
                        raise ValueError
                    image.convert("RGB").save(output, "PNG", compress_level=3)
            elif fmt == "mp4":
                validate_mp4(data)
                output.write(data)
            else:
                with _encoder:
                    encode(data, output, fps)
        name = mode + datetime.now().strftime("_%Y%m%d_%H%M%S")
        for n in range(1000):
            dest = directory / (name + (f"_{n}" if n else "") + "." + fmt)
            try:
                dest.touch(exist_ok=False)
            except FileExistsError:
                continue
            temp.replace(dest)
            return {"path": str(dest)}
        raise HTTPException(409, "Filename conflict")
    finally:
        temp.unlink(missing_ok=True)


@router.post("/api/scenes/{scene_id}/demo-{fmt}")
async def demo_gif(scene_id: str, mode: Literal["Global", "Agent", "Canvas", "Custom", "Montage", "Base", "Heatmap", "Mask", "Comparison"], request: Request,
                   fmt: Literal["gif", "mp4", "png"], fps: int = 10):
    if fmt != "png" and mode not in ("Global", "Agent", "Canvas", "Custom", "Montage"):
        raise HTTPException(422, "Invalid mode")
    if fps not in ((30, 60) if fmt == "mp4" else (10, 15, 20, 25, 30)):
        raise HTTPException(422, "Unsupported recording rate")
    source = production_source(scene_id, request)
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > LIMIT:
            raise HTTPException(413, "Recording too large")
        data.extend(chunk)
    try:
        return await run_in_threadpool(save_demo, source, mode, data, fmt, fps)
    except (ValueError, UnidentifiedImageError) as exc:
        raise HTTPException(422, "Invalid recording") from exc

def production_source(scene_id, request):
    source = paths.scene_id_to_abs(scene_id, request.app.state.scenes_root)
    if source.suffix.lower() not in (".tif", ".tiff"):
        raise HTTPException(415, "Production TIFF required")
    return source


NAME = re.compile(r"(?:Global|Agent|Canvas|Custom|Montage|Base|Heatmap|Mask|Comparison)_\d{8}_\d{6}(?:_\d+)?\.(?:png|gif|mp4)")


def media_path(directory, name):
    if not NAME.fullmatch(name):
        raise HTTPException(400, "Invalid recording name")
    path = directory / name
    if path.is_symlink() or path.resolve().parent != directory or not path.is_file():
        raise HTTPException(404, "Recording unavailable")
    return path


@router.get("/api/scenes/{scene_id}/materials")
def materials(scene_id: str, request: Request):
    directory = demo_directory(production_source(scene_id, request))
    if not directory.is_dir():
        return []
    items = [p for p in directory.iterdir() if NAME.fullmatch(p.name) and not p.is_symlink() and p.is_file()]
    return [p.name for p in sorted(items, key=lambda p: p.stat().st_mtime_ns, reverse=True)[:100]]


@router.get("/api/scenes/{scene_id}/materials/{name}")
def material(scene_id: str, name: str, request: Request):
    directory = demo_directory(production_source(scene_id, request))
    return FileResponse(media_path(directory, name), headers={"X-Content-Type-Options": "nosniff"})


def join_gifs(paths, output):
    size = None
    count = 0
    for path in paths:
        with Image.open(path, formats=["GIF"]) as gif:
            if max(gif.size) > 1280 or (size and gif.size != size):
                raise ValueError
            for image in ImageSequence.Iterator(gif):
                count += 1
                if count > 3600:
                    raise ValueError
                frame = image.convert("RGB").quantize(256, method=2)
                if not size:
                    output.writelines(GifImagePlugin.getheader(frame, info={"loop": 0})[0])
                output.writelines(GifImagePlugin.getdata(frame, duration=image.info.get("duration", 100),
                                                          include_color_table=bool(size)))
                size = gif.size
    output.write(b";")


@router.post("/api/scenes/{scene_id}/materials/join")
def join_materials(scene_id: str, request: Request, names: list[str] = Body(...)):
    source = production_source(scene_id, request)
    directory = demo_directory(source)
    if not 2 <= len(names) <= 4 or any(not name.endswith(".gif") for name in names):
        raise HTTPException(422, "Select 2-4 GIFs")
    clips = [media_path(directory, name) for name in names]
    try:
        return save_demo(source, "Montage", None, "gif", 10, clips=clips)
    except (ValueError, UnidentifiedImageError) as exc:
        raise HTTPException(422, "Invalid GIF or incompatible dimensions") from exc
