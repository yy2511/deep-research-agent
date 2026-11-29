"""研究接口：发起研究、追问、实时进度流、运行中发消息、取消。

接口只做参数校验、调用 ``dra.api.services.runs``、组装响应；业务规则在业务层。
"""
from __future__ import annotations

import json
from typing import Literal

from fastapi import APIRouter, Header, HTTPException
from fastapi.responses import PlainTextResponse, StreamingResponse
from pydantic import Field

from dra.api.common import (
    _ROOT,
    _compact_event,
    _require_valid_run_id,
    _StrictPayload,
    service_errors,
)
from dra.api.deps import (
    OWNED_RUN,
    READABLE_RUN,
    CurrentUserDep,
    DatabaseDep,
    EventHubDep,
    ReadyDatabaseDep,
    RegistryDep,
    StoreDep,
)
from dra.api.services import runs as run_service
from dra.api.services import trial as trial_service
from dra.api.services.ids import PUBLIC_ID_PATTERN
from dra.site_filter import MAX_BLOCKED_SITES

router = APIRouter()
# 带研究编号的修改接口（追问、重试、发消息、取消）：只有本人能操作（#31）。
run_router = APIRouter(dependencies=OWNED_RUN)
# 进度流是查看接口：属于自己或属于示例（#47）。
read_router = APIRouter(dependencies=READABLE_RUN)


class ResearchReq(_StrictPayload):
    """现役研究请求；旧 plan 参数不再接受。"""
    query: str
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=64, pattern=PUBLIC_ID_PATTERN)
    skill_selection: str | None = None
    mode: Literal["simple"]
    brief: dict | None = None
    trace_full_llm_io: bool = False
    source_mode: Literal["web", "library", "mixed"] = "web"
    document_ids: list[str] = Field(default_factory=list, max_length=50)
    library_rerank: bool = False
    mcp_server_ids: list[str] = Field(default_factory=list, max_length=4)
    blocked_sites: list[str] = Field(default_factory=list, max_length=MAX_BLOCKED_SITES)


@router.post("/api/research", status_code=202)
async def api_research(req: ResearchReq, user: CurrentUserDep, *, store: StoreDep = None,
                       registry: RegistryDep, db: ReadyDatabaseDep) -> dict:
    if not req.query.strip():
        raise HTTPException(400, "query 不能为空")
    with service_errors():
        # 访客（#49）：试用模型未设置时 503；用完次数或已有未结束任务 429；来源选项不对 400。
        trial = trial_service.for_user(user)
        return await run_service.start_owned_research(
            db, registry, user.id, req.query, store=store, trial=trial,
            idempotency_key=req.idempotency_key, brief=req.brief,
            skill_selection=req.skill_selection, source_mode=req.source_mode,
            document_ids=req.document_ids, library_rerank=req.library_rerank,
            mcp_server_ids=req.mcp_server_ids, blocked_sites=req.blocked_sites,
            full_llm_io=req.trace_full_llm_io,
        )


class FollowupReq(_StrictPayload):
    request_id: str = Field(min_length=1, max_length=64, pattern=PUBLIC_ID_PATTERN)
    text: str = Field(min_length=1, max_length=6000)


@run_router.post("/api/research/{run_id}/followup", status_code=202)
async def api_followup(run_id: str, req: FollowupReq, user: CurrentUserDep, *, store: StoreDep,
                       registry: RegistryDep, db: ReadyDatabaseDep):
    _require_valid_run_id(run_id)
    with service_errors():
        return await run_service.start_owned_followup(
            db, store, registry, user.id, run_id, req.request_id, req.text,
            trial=trial_service.for_user(user))


class RetryReq(_StrictPayload):
    idempotency_key: str = Field(min_length=1, max_length=64, pattern=PUBLIC_ID_PATTERN)


@run_router.post("/api/research/{run_id}/retry", status_code=202)
async def api_retry(run_id: str, req: RetryReq, user: CurrentUserDep, *, store: StoreDep,
                    db: ReadyDatabaseDep) -> dict:
    _require_valid_run_id(run_id)
    with service_errors():
        return await run_service.retry_owned_run(
            db, store, user.id, run_id, idempotency_key=req.idempotency_key,
        )


_FIXTURE = _ROOT / "fixtures" / "demo_run" / "events.jsonl"


def _sse_frame(evt: dict) -> str:
    seq = evt.get("seq")
    payload = json.dumps(evt, ensure_ascii=False)
    if isinstance(seq, int) and seq >= 0:
        return f"id: {seq}\ndata: {payload}\n\n"
    return f"data: {payload}\n\n"


def _resolve_after_seq(after_seq: int, last_event_id: str | None) -> int:
    if after_seq < -1:
        raise HTTPException(400, "after_seq 须为 >= -1 的整数")
    cursor = after_seq
    if last_event_id is not None and last_event_id.strip() != "":
        try:
            parsed = int(last_event_id.strip())
        except ValueError:
            raise HTTPException(400, "Last-Event-ID 须为整数") from None
        if parsed < -1:
            raise HTTPException(400, "Last-Event-ID 须为 >= -1 的整数")
        cursor = max(cursor, parsed)
    return cursor


@read_router.get("/api/research/{run_id}/stream")
async def api_stream(
    run_id: str,
    compact: bool = False,
    after_seq: int = -1,
    last_event_id: str | None = Header(default=None, alias="Last-Event-ID"),
    *,
    store: StoreDep,
    registry: RegistryDep,
    db: DatabaseDep,
    event_hub: EventHubDep = None,
) -> StreamingResponse:
    """SSE：支持跨进程 ``events.jsonl`` + ``EventHub``、``after_seq`` 与 ``Last-Event-ID`` 续传。"""
    _require_valid_run_id(run_id)
    cursor = _resolve_after_seq(after_seq, last_event_id)
    with service_errors():
        events = run_service.follow_events(
            registry, run_id, db=db, store=store, event_hub=event_hub, after_seq=cursor,
        )

    async def gen():
        try:
            async for e in events:
                yield _sse_frame(_compact_event(e) if compact else e)
        finally:
            await events.aclose()  # 浏览器断开时立即退订，不等垃圾回收

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache"})


@router.get("/api/demo/events", response_class=PlainTextResponse)
def api_demo_events() -> str:
    if not _FIXTURE.exists():
        raise HTTPException(404, "demo fixture 缺失：uv run python scripts/gen_dev_fixture.py")
    return _FIXTURE.read_text(encoding="utf-8")


class ResearchMessageReq(_StrictPayload):
    message_id: str = Field(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9_-]+$")
    text: str = Field(min_length=1, max_length=6000)


@run_router.post("/api/research/{run_id}/messages", status_code=202)
def api_research_message(run_id: str, req: ResearchMessageReq, *, store: StoreDep,
                         registry: RegistryDep, db: DatabaseDep = None) -> dict:
    _require_valid_run_id(run_id)
    if not req.text.strip():
        raise HTTPException(422, "消息不能为空")
    with service_errors():
        return run_service.post_message(store, registry, run_id, req.message_id, req.text, db=db)


@run_router.post("/api/research/{run_id}/cancel")
def api_cancel(run_id: str, *, store: StoreDep, registry: RegistryDep,
               db: DatabaseDep = None) -> dict:
    """请求取消：queued 立即取消并退回次数；running 协作式取消等待后台线程结束。"""
    _require_valid_run_id(run_id)
    with service_errors():
        return {"status": run_service.cancel(store, registry, run_id, db=db)}
