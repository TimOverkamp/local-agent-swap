"""OpenAI-compatible HTTP front: model listing, status and an unbuffered /v1/* forwarder."""

import asyncio
import json
import time
from contextlib import asynccontextmanager

import anyio
import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

from .config import Config
from .manager import Manager, Measure, ProxyError

HOP_BY_HOP = {"connection", "keep-alive", "transfer-encoding", "te", "upgrade",
              "proxy-authenticate", "proxy-authorization", "trailer", "host", "content-length"}


class _UpstreamResponse(StreamingResponse):
    """Streams the upstream body and always releases the request slot, even on disconnect."""

    def __init__(self, upstream: httpx.Response, on_close):
        super().__init__(
            upstream.aiter_raw(),
            status_code=upstream.status_code,
            headers={k: v for k, v in upstream.headers.items()
                     if k.lower() not in HOP_BY_HOP - {"content-length"}},
        )
        self.upstream, self.on_close = upstream, on_close

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            self.on_close()
            with anyio.CancelScope(shield=True):  # closing aborts generation upstream
                await self.upstream.aclose()


def _error(e: ProxyError) -> JSONResponse:
    return JSONResponse(e.body(), status_code=e.status, headers=e.headers)


def create_app(config: Config, measure: Measure | None = None) -> FastAPI:
    manager = Manager(config, measure)
    created = int(time.time())

    @asynccontextmanager
    async def lifespan(app):
        ttl = asyncio.create_task(manager.ttl_loop())
        try:
            yield
        finally:
            ttl.cancel()
            await manager.aclose()

    app = FastAPI(title="local-agent-swap", lifespan=lifespan, docs_url=None, redoc_url=None)
    app.state.manager = manager

    @app.get("/health")
    async def health():
        return {"status": "ok"}

    @app.get("/status")
    async def status():
        return await manager.status()

    @app.get("/v1/models")
    async def models():
        return {"object": "list", "data": [
            {"id": mid, "object": "model", "created": created, "owned_by": "local-agent-swap"}
            for mid in config.models
        ]}

    @app.api_route("/v1/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
    async def forward(path: str, request: Request):
        body = await request.body()
        try:
            data = json.loads(body) if body else None
        except ValueError:
            data = None
        # shortcut: model is read from JSON bodies only; multipart endpoints (audio) need a
        # form parser here if they are ever needed.
        if not isinstance(data, dict) or not isinstance(data.get("model"), str):
            return _error(ProxyError(400, "request body must be JSON with a 'model' field",
                                     "invalid_request_error", "model_required"))
        try:
            model_id, base = await manager.acquire(data["model"])
        except ProxyError as e:
            return _error(e)

        try:
            if upstream_model := config.models[model_id].upstream_model:
                body = json.dumps({**data, "model": upstream_model}).encode()
            req = manager.client.build_request(
                request.method,
                f"{base}/v1/{path}",
                params=request.query_params,
                headers={k: v for k, v in request.headers.items() if k.lower() not in HOP_BY_HOP},
                content=body,
            )
            upstream = await manager.client.send(req, stream=True)
        except BaseException as e:
            manager.release()
            if isinstance(e, httpx.HTTPError):
                return _error(ProxyError(502, f"upstream '{model_id}' failed: {e}",
                                         "server_error", "upstream_error"))
            raise
        return _UpstreamResponse(upstream, manager.release)

    return app
