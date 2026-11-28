"""Web 与 Worker 共用研究执行、运行目录与交付事件。"""
from __future__ import annotations

from pydantic import BaseModel, Field

from dra import events, llm, research
from dra.events import EventType
from dra.research_brief import ResearchBrief
from dra.simple_research import Requirement, SimpleConfig


class ExecutionSnapshot(BaseModel):
    resolved_config: SimpleConfig
    requirements: list[Requirement] = Field(default_factory=list)
    brief: ResearchBrief | None = None
    followup_context: dict | None = None
    full_llm_io: bool = False


def prepare_queued_run(
    store,
    query: str,
    config: SimpleConfig,
    *,
    requirements=None,
    brief: ResearchBrief | None = None,
    full_llm_io: bool = False,
    followup_context: dict | None = None,
    run_id: str,
    user_id: int | None = None,
    conversation_id: str | None = None,
    turn_index: int = 1,
    attempt_no: int = 1,
    retry_of_run_id: str | None = None,
    started_at: float | None = None,
) -> str:
    """入队时初始化运行目录与 ``status='queued'`` 的 ``meta.json``，保证排队期列表/详情/追问技能可读。"""
    from dra.durable import atomic_json

    identity: dict = {
        "status": "queued",
        "resolved_config": config.model_dump(mode="json"),
        "initial_requirements": [r.model_dump(mode="json") for r in requirements or []],
        "conversation_id": conversation_id or run_id,
        "turn_index": turn_index,
        "attempt_no": attempt_no,
        "retry_of_run_id": retry_of_run_id,
    }
    if started_at is not None:
        identity["started_at"] = started_at
    if user_id is not None:
        identity["user_id"] = user_id
    if followup_context is not None:
        identity.update({
            k: followup_context[k]
            for k in ("conversation_id", "parent_run_id", "turn_index", "request_id")
            if k in followup_context
        })
        identity["followup_request"] = {
            "parent_run_id": followup_context["parent_run_id"],
            "text": query,
        }
    config_summary = {
        "mode": "simple",
        "subagent": f"{config.adapter.model}@{config.adapter.provider}",
        "source_mode": config.source_mode,
        "library_selection": config.library_selection,
        "library_rerank": config.library_rerank,
        "mcp_server_ids": [s.id for s in config.mcp_servers],
        "blocked_sites": config.blocked_sites,
        "budget": simple_allowed_budget(config),
        "full_llm_io": full_llm_io,
        "research_brief": brief.model_dump(mode="json") if brief is not None else None,
    }
    store.create_run(query, None, config_summary, identity=identity, run_id=run_id)
    try:
        if config.skill_bundle:
            atomic_json(store._dir(run_id) / "skills.json", config.skill_bundle)
        if followup_context is not None:
            atomic_json(store._dir(run_id) / "followup_context.json", followup_context)
    except Exception:
        store.finalize(run_id, "failed", None)
        raise
    return run_id


def prepare_simple_run(store, query, config, *, requirements=None, brief=None, full_llm_io=False,
                       followup_context=None, run_id=None, user_id=None,
                       worker_id=None, conversation_id=None, started_at=None):
    identity = {"resolved_config": config.model_dump(mode="json"),
                "initial_requirements": [r.model_dump(mode="json") for r in requirements or []]}
    if user_id is not None:
        # 便于排查；归属以数据库为准（#30）。
        identity["user_id"] = user_id
    if followup_context is not None:
        identity.update({k: followup_context[k] for k in ("conversation_id","parent_run_id","turn_index","request_id")})
        identity.update(status="preparing", followup_request={"parent_run_id":followup_context["parent_run_id"],"text":query})
    if worker_id is not None:
        identity.update(worker_id=worker_id, conversation_id=conversation_id, started_at=started_at)
    config_summary = {
        "mode": "simple",
        "subagent": f"{config.adapter.model}@{config.adapter.provider}",
        "source_mode": config.source_mode,
        "library_selection": config.library_selection,
        "library_rerank": config.library_rerank,
        "mcp_server_ids": [s.id for s in config.mcp_servers],
        "blocked_sites": config.blocked_sites,
        "budget": simple_allowed_budget(config),
        "full_llm_io": full_llm_io,
        "research_brief": brief.model_dump(mode="json") if brief is not None else None,
    }
    meta = store.get_meta(run_id) if worker_id is not None else None
    if meta is None:
        run_id = store.create_run(query, None, config_summary, identity=identity, run_id=run_id)
    else:
        store._write_meta(run_id, {**meta, **identity, "config_summary": config_summary,
                                   "status": identity.get("status", "running")})
    if followup_context is not None:
        from dra.durable import atomic_json
        try:
            atomic_json(store._dir(run_id) / "followup_context.json", followup_context)
        except Exception:
            store.finalize(run_id, "failed", None)
            raise
        meta = store.get_meta(run_id)
        meta["status"] = "running"
        store._write_meta(run_id, meta)
    return run_id


def execute_simple(store, run_id, query, config, cancel_event, user_input, *,
                   requirements=None, brief_context=None, initial_route=None, full_llm_io=False,
                   guard_delivery=None):
    previous_run_id = events.get_run_id()
    events.set_run_id(run_id)
    token = llm.set_trace_full_io(full_llm_io)
    try:
        delivery_options = {"guard_delivery": guard_delivery} if guard_delivery is not None else {}
        with llm.execution_scope(cancel_event=cancel_event):
            return research.run_minimal_research(
                query, requirements, config=config, brief_context=brief_context,
                initial_route=initial_route, run_id=run_id, checkpoint_dir=store._dir(run_id),
                user_input=user_input, **delivery_options,
            )
    finally:
        llm.reset_trace_full_io(token)
        events.set_run_id(previous_run_id)


def publish_simple_start(config, publish):
    publish({"type": EventType.RESEARCH_STATUS.value, "mode": "simple",
             "phase": "starting", "allowed": simple_allowed_budget(config)}, durable=True)


def save_simple_delivery(store, run_id, config, result, publish, *, guard_delivery=None):
    payload = result.model_dump(mode="json")
    if guard_delivery is None:
        store.save_simple_result(run_id, payload)
    else:
        guard_delivery(lambda: store.save_simple_result(run_id, payload))
    status = simple_status(payload)
    publish(
        {
            "type": EventType.RESEARCH_STATUS.value,
            "mode": "simple",
            "phase": "finished",
            "tool_calls": store.executed_tool_calls(run_id),
            "model_calls": len(payload.get("calls") or []),
            "sources": len([s for s in payload.get("sources") or []
                            if s.get("snapshot_kind") == "full"]),
            "cards": len(payload.get("cards") or []),
            "allowed": simple_allowed_budget(config),
            "stop_reason": payload.get("stop_reason"),
            "delivery": payload.get("delivery_status"),
            "coverage": payload.get("research_coverage"),
            "coverage_reasons": payload.get("coverage_reasons"),
            "requirements": payload.get("requirements"),
            "effective_query": payload.get("effective_query"),
            "scope_history": payload.get("scope_history", []),
            "plan_sync_status": payload.get("plan_sync_status"),
            "gaps": payload.get("gaps"),
            "warnings": payload.get("warnings"),
            "artifacts": payload.get("artifacts", []),
            "artifact_errors": payload.get("artifact_errors", []),
            "execution_summary": payload.get("execution_summary", {}),
        },
        durable=True,
    )
    if status == "cancelled":
        publish({"type": EventType.CANCELLED.value})
    md = payload.get("markdown") or ""
    if md:
        saved = store._dir(run_id) / "report.md"
        publish(
            {"type": EventType.REPORT_MD.value, "markdown": md, "saved_path": str(saved)},
        )
    return status


def simple_status(payload: dict) -> str:
    """simple 四状态 → 运行列表状态。

    不能一律 ``done``：交付失败却是"完成"会让列表/刷新与四状态互相矛盾。
    """
    if payload.get("stop_reason") == "cancelled":
        return "cancelled"
    delivery = payload.get("delivery_status")
    if delivery == "failed":
        return "failed"
    if delivery == "limited":
        return "partial"
    return "done"


def simple_allowed_budget(config) -> dict:
    """展示给用户的真实上限（来自 simple 配置，不用旧 Worker/Writer 旋钮充数）。"""
    return {
        "max_llm_calls": config.max_llm_calls,
        "max_tool_calls": config.max_tool_calls,
        "wall_timeout_s": config.wall_timeout_s,
        "reserve_wrapup_calls": config.reserve_wrapup_calls if config.max_llm_calls is not None else 0,
    }


def simple_stats(buffer: list[dict]) -> dict:
    """给运行列表用的最小统计：只数 simple 自己的事件，不冒充 Worker 指标。"""
    from dra.llm_observation import aggregate_usage

    tools = model_calls = sources = cards = 0
    for evt in buffer:
        if evt.get("type") != EventType.RESEARCH_STATUS.value:
            continue
        tools = evt.get("tool_calls", tools)
        model_calls = evt.get("model_calls", model_calls)
        sources = evt.get("sources", sources)
        cards = evt.get("cards", cards)
    return {
        "mode": "simple",
        "tool_calls": tools,
        "model_calls": model_calls,
        "sources": sources,
        "cards": cards,
        "workers": 0,
        "cache": aggregate_usage(buffer),
    }
