"""The production collector: receives batches from both SDKs and stores their events."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from .batch import WriteKeys, receive_batch
from .config import Config
from .store import Store

log = logging.getLogger("collector")

READY_TIMEOUT = 2.0
"""Seconds /readyz waits on storage before answering 503, so a hung database can't hang it."""


def create_app(config: Config, store: Store) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        await store.open()
        log.info("collector started for apps %s", ", ".join(sorted(set(config.write_keys.values()))))
        yield
        # Runs after uvicorn has stopped accepting and in-flight requests have finished.
        await store.close()
        log.info("collector stopped")

    app = FastAPI(
        title="inkling collector", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None
    )
    # The browser SDK posts cross-origin from the app it runs in. The write key isn't a secret
    # (it ships in the page), so "*" is a reasonable default; listing origins narrows it.
    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(config.allowed_origins),
        allow_methods=["GET", "POST"],
        allow_headers=["Content-Type", "X-Write-Key"],
        expose_headers=["Retry-After"],
    )

    keys = WriteKeys(config.write_keys)

    @app.post("/v1/batch")
    async def batch(request: Request) -> JSONResponse:
        """Receive a batch from an SDK. See web-analytics-sdk/schema/README.md."""
        return await receive_batch(request, keys=keys, store=store, known_events=config.known_events)

    @app.get("/healthz")
    async def health() -> dict[str, bool]:
        """The process is up and serving requests."""
        return {"ok": True}

    @app.get("/readyz", response_model=None)
    async def ready() -> dict[str, bool] | JSONResponse:
        """Storage works, so batches can be accepted."""
        try:
            ok = await asyncio.wait_for(store.ready(), READY_TIMEOUT)
        except Exception as error:
            # Only the type: a driver's message can include connection details.
            log.warning("readiness check failed: %s", type(error).__name__)
            ok = False
        if not ok:
            return JSONResponse({"error": "not_ready", "detail": "storage isn't reachable"}, status_code=503)
        return {"ok": True}

    return app
