from __future__ import annotations


from fastapi import APIRouter, Body, Depends, Request
from starlette.concurrency import run_in_threadpool

from app.api.deps import get_ctx, sse_response
from app.logging_setup import get_logger
from app.schemas import (ActivateIn, ActivateOut, DownloadQueuedOut, ModelOut)

router = APIRouter(prefix="/models", tags=["models"])
log = get_logger("api.models")


@router.get("/catalog", response_model=list[ModelOut])
def catalog(ctx=Depends(get_ctx)):
    return ctx.models.catalog_view()


@router.get("/downloads/events", summary="SSE: queued, progress, completed, failed, cancelled")
async def download_events(request: Request, ctx=Depends(get_ctx)):
    async def gen():
        for mid, snap in ctx.downloads.progress_snapshot().items():
            yield ("progress" if snap.get("state") == "downloading" else "queued"), snap
        async for item in ctx.bus.subscribe("downloads"):
            yield item

    return sse_response(gen(), request)


@router.post("/{model_id}/download", response_model=DownloadQueuedOut, status_code=202)
def download(model_id: str, ctx=Depends(get_ctx)):
    return {"download_id": ctx.downloads.enqueue(model_id), "model_id": model_id}


@router.post("/{model_id}/cancel")
def cancel(model_id: str, ctx=Depends(get_ctx)):
    return {"cancelled": ctx.downloads.cancel(model_id)}


@router.post("/{model_id}/activate", response_model=ActivateOut,
             summary="Activate for its role; embedding changes need confirm_reindex (else 409 REINDEX_REQUIRED)")
async def activate(model_id: str, body: ActivateIn | None = Body(default=None), ctx=Depends(get_ctx)):
    confirm = bool(body and body.confirm_reindex)
    return await run_in_threadpool(ctx.models.activate, model_id, confirm)


