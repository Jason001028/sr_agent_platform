"""Viewer 「恢复现场」 API. The Agent only inspects; a real user confirms here."""
from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from backend.api.paths import scene_id_abs
from backend.pathguard import PathDeniedError
from backend.services import repair_restore as restore, scene_search


class SourceRequest(BaseModel):
    scene_id: str
    revision: str | None = None


def repair_restore_router(resolve):
    router = APIRouter(prefix="/api/repair-restore")

    def scene_of(req: SourceRequest) -> Path:
        source = resolve(req.scene_id)
        scene = Path(source).parent
        body = scene_search.body_path(scene)
        if body is None or Path(source).resolve() != body.resolve():
            raise restore.RestoreError("请打开已完成局部超分的正式本体")
        return scene

    def handle(call, *args):
        try:
            return call(*args)
        except (BlockingIOError, FileExistsError) as exc:
            raise HTTPException(409, "场景正在执行修复或恢复，请稍后重试") from exc
        except restore.RestoreError as exc:
            raise HTTPException(409, str(exc)) from exc
        except PathDeniedError as exc:
            raise HTTPException(404, "当前影像无法访问") from exc
        except OSError as exc:
            raise HTTPException(409, "读写影像失败，请核对磁盘空间和权限") from exc
        except (RuntimeError, ValueError) as exc:
            raise HTTPException(422, str(exc)) from exc

    @router.post("/eligibility")
    async def eligibility(req: SourceRequest, request: Request):
        def run():
            return restore.inspect_scene(scene_of(req))

        return await request.app.state.heavy_work.read(handle, run)

    @router.post("/apply")
    async def apply(req: SourceRequest, request: Request):
        def run():
            scene = scene_of(req)
            result = restore.restore_scene(scene, expected_revision=req.revision)
            return {**result, "scene_id": scene_id_abs(scene / result["body"])}

        return await request.app.state.heavy_work.run(handle, run)

    return router
