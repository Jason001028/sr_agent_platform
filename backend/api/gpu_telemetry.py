"""Public GPU summaries and the authenticated, node-local collector."""
import asyncio
import hmac
import os
import time

from fastapi import APIRouter, FastAPI, Header, HTTPException, Request, Response

from backend.services.gpu_telemetry import GpuTelemetry, NodeSampler, SAMPLE_INTERVAL

router = APIRouter()


class TelemetryCache:
    def __init__(self):
        self.collector = GpuTelemetry()
        self.lock = asyncio.Lock()
        self.sample = None
        self.expires = 0.0

    async def read(self, store, config):
        async with self.lock:
            if time.monotonic() >= self.expires:
                self.sample = await asyncio.to_thread(self.collector.sample, store, config)
                self.expires = time.monotonic() + SAMPLE_INTERVAL
            return self.sample


@router.get("/api/telemetry/gpus")
async def telemetry_gpus(request: Request, response: Response):
    response.headers["Cache-Control"] = "no-store"
    state = request.app.state
    return await state.gpu_telemetry.read(state.store, state.cfg)


def create_node_app():
    """Deploy on GPU nodes with uvicorn --factory. No platform DB is needed."""
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    sampler = NodeSampler()
    token = os.environ.get("SR_GPU_NODE_TOKEN", "")

    @app.get("/api/telemetry/node")
    def telemetry_node(response: Response, authorization: str = Header(default="")):
        if not token or not hmac.compare_digest(authorization.encode(), ("Bearer " + token).encode()):
            raise HTTPException(status_code=401, detail="Unauthorized")
        response.headers["Cache-Control"] = "no-store"
        return sampler.sample()

    return app
