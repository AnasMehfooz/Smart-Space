"""Share and Receive on the main API (127.0.0.1 + token only). The other device talks to the share server
(app/share_server.py), never to these routes."""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, Query, Request, Response
from starlette.concurrency import run_in_threadpool

from app.api.deps import Paging, get_ctx, sse_response
from app.schemas import Page, ShareDecisionIn, ShareFilesIn, ShareNetworkOut, ShareSessionIn, ShareSessionOut, ShareTransferOut

router = APIRouter(prefix="/share", tags=["share"])


def _out(ctx, sess) -> dict:
    return ctx.share.session_out(sess, ctx.share.port)


@router.get("/network", response_model=ShareNetworkOut,
            summary="The PC's Wi-Fi address(es), the share port, and whether sharing is possible")
async def network(ctx=Depends(get_ctx)):
    return await run_in_threadpool(ctx.share.network)


@router.post("/sessions", response_model=ShareSessionOut, status_code=201,
             summary="Start a share (send: file_ids) or a receive; starts the share server")
async def create_session(body: ShareSessionIn, ctx=Depends(get_ctx)):
    sess = await ctx.share.open_session(body.mode, body.direction, body.file_ids, body.network, body.hold)
    return _out(ctx, sess)


@router.get("/sessions/{session_id}", response_model=ShareSessionOut)
def get_session(session_id: str, ctx=Depends(get_ctx)):
    return _out(ctx, ctx.share.get(session_id))


@router.post("/sessions/{session_id}/keepalive", status_code=204, response_class=Response,
             summary="The app still shows this share (hold: true). Send at least every 30 s; it ends 90 s after the last")
def keepalive(session_id: str, ctx=Depends(get_ctx)):
    ctx.share.keepalive(session_id)


@router.post("/sessions/{session_id}/files", response_model=ShareSessionOut, summary="Add files (send only)")
def add_files(session_id: str, body: ShareFilesIn, ctx=Depends(get_ctx)):
    return _out(ctx, ctx.share.add_files(session_id, body.file_ids))


@router.delete("/sessions/{session_id}/files/{file_id}", response_model=ShareSessionOut,
               summary="Remove one file before it is downloaded (send only)")
def remove_file(session_id: str, file_id: int, ctx=Depends(get_ctx)):
    return _out(ctx, ctx.share.remove_file(session_id, file_id))


@router.post("/sessions/{session_id}/peers/{peer_id}/allow", status_code=204, response_class=Response,
             summary="Send: the device may download. Receive: accept the device's pending offer")
def allow(session_id: str, peer_id: str, body: ShareDecisionIn | None = None, ctx=Depends(get_ctx)):
    """Optional body {offer_id} (from the `offer` event): accept exactly that offer; 409 OFFER_CHANGED if it was
    already answered. Without it, the device's one waiting offer is accepted (a device can't replace it)."""
    ctx.share.allow(session_id, peer_id, body.offer_id if body else None)


@router.post("/sessions/{session_id}/peers/{peer_id}/deny", status_code=204, response_class=Response,
             summary="The device's page shows \"The PC said no.\"")
def deny(session_id: str, peer_id: str, body: ShareDecisionIn | None = None, ctx=Depends(get_ctx)):
    ctx.share.deny(session_id, peer_id, body.offer_id if body else None)


@router.delete("/sessions/{session_id}", status_code=204, response_class=Response,
               summary="Done / Cancel: ends running transfers, deletes unfinished uploads, stops the share server "
                       "after the last session")
async def close_session(session_id: str, ctx=Depends(get_ctx)):
    await ctx.share.close_session(session_id)


@router.get("/transfers", response_model=Page[ShareTransferOut], summary="History, newest first")
def transfers(paging: Paging = Depends(), direction: Literal["send", "receive"] | None = Query(None),
              mode: Literal["lan", "anywhere"] | None = Query(None), ctx=Depends(get_ctx)):
    return ctx.share.transfers(paging.limit, paging.offset, direction, mode)


@router.delete("/transfers", status_code=204, response_class=Response,
               summary="Clear the history (never touches files; running transfers stay)")
def clear_transfers(ctx=Depends(get_ctx)):
    ctx.share.clear_transfers()


@router.get("/events", summary="SSE: peer_joined, offer, peer_connection, peer_offline, transfer_started, "
                               "transfer_progress, transfer_paused, "
                               "transfer_done, transfer_failed, code_locked, anywhere_down, link_ready, session_expired, "
                               "session_closed")
async def events(request: Request, ctx=Depends(get_ctx)):
    async def gen():
        async for item in ctx.bus.subscribe("share"):
            yield item

    return sse_response(gen(), request)
