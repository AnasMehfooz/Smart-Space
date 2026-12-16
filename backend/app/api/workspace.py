from __future__ import annotations

from fastapi import APIRouter, Depends
from starlette.concurrency import run_in_threadpool

from app.api.deps import get_ctx
from app.schemas import ExclusionIn, ExclusionOut, WorkspaceIn, WorkspaceOut

router = APIRouter(prefix="/workspace", tags=["workspace"])


@router.get("", response_model=WorkspaceOut | None, summary="null or the workspace")
def get_workspace(ctx=Depends(get_ctx)):
    return ctx.workspace.get()


@router.put("", response_model=WorkspaceOut,
            summary="Set the root folder; 409 WORKSPACE_EXISTS for another path unless replace=true")
async def put_workspace(body: WorkspaceIn, ctx=Depends(get_ctx)):
    return await run_in_threadpool(ctx.workspace.set, body.root_path, body.replace)


@router.get("/exclusions", response_model=list[ExclusionOut])
def exclusions(ctx=Depends(get_ctx)):
    return ctx.workspace.exclusions()


@router.post("/exclusions", response_model=ExclusionOut, status_code=201,
             summary="Add a glob (relative to the root); matching files are removed from the index")
async def add_exclusion(body: ExclusionIn, ctx=Depends(get_ctx)):
    return await run_in_threadpool(ctx.workspace.add_exclusion, body.pattern)


@router.delete("/exclusions/{exclusion_id}", status_code=204)
def delete_exclusion(exclusion_id: int, ctx=Depends(get_ctx)):
    ctx.workspace.delete_exclusion(exclusion_id)
