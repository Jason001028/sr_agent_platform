"""Preview routes must run even when both Tile workers own disconnected jobs."""
import asyncio
import io
from threading import Event

import numpy as np
from PIL import Image
import tifffile

from backend.tests.test_image_tiles import PendingRequest, image_api


def test_cancelled_tile_workers_do_not_hold_image_open_preview_slot(image_api, monkeypatch):
    data, client, manager = image_api
    source = data / "preview-isolation.tif"
    tifffile.imwrite(source, np.arange(1024 * 1024, dtype=np.uint16).reshape((1024, 1024)), rowsperstrip=8)
    asset = manager.asset(source)
    entered = [Event(), Event()]
    release = Event()

    def hold_tile(index):
        entered[index].set()
        assert release.wait(5)
        return None

    monkeypatch.setattr(manager.tiles, "render", hold_tile)

    async def occupy_both_workers():
        requests = [PendingRequest(), PendingRequest()]
        jobs = [asyncio.create_task(manager.tiles.serve(request, (i,), priority=0))
                for i, request in enumerate(requests)]
        for item in entered:
            assert await asyncio.to_thread(item.wait, 5)
        for request in requests:
            request.disconnected.set()
        responses = await asyncio.gather(*jobs)
        assert [response.status_code for response in responses] == [499, 499]
        assert len(manager.tiles.running) == 2

    async def running_tiles():
        return len(manager.tiles.running)

    try:
        client.portal.call(occupy_both_workers)
        response = client.get(f"/api/image-open/assets/{asset['id']}/preview?div=4")
        assert response.status_code == 200, response.text
        assert response.headers["content-type"] == "image/jpeg"
        with Image.open(io.BytesIO(response.content)) as preview:
            assert preview.size == (256, 256)
        # The response was generated before either blocked Tile released its worker.
        assert client.portal.call(running_tiles) == 2
    finally:
        release.set()
