"""运行列表、对话链与详情视图投影（阶段 3-3 #88，设计 §4.1、§6.1）。

合并数据库 ``research_tasks / run_attempts / run_messages`` 权威平台状态与 ``RunStore`` 磁盘元数据：
- 列表与详情展示权威 ``status``（``queued / running / cancelling / interrupted / failed / cancelled / done / partial``）、
  ``attempt_no``、``retry_of_run_id``、``can_retry`` 与 ``free_retry_available``；
- 某轮次存在多次尝试时，对话主链仅展示 ``current_run_id``，详情接口附带完整 ``attempts`` 历史列表；
- ``research_input`` 优先从 ``run_messages`` + ``run_attempts.input_state`` 组装，旧运行回退读 ``events.jsonl``。
"""
from __future__ import annotations

import json
from collections.abc import Callable

from sqlalchemy import func, select

from dra.api.services.db_errors import database_errors
from dra.api.services.event_hub import reaper
from dra.api.services.run_messages import message_payload
from dra.db import Database
from dra.db_tables import Conversation, ResearchTask, RunAttempt, RunMessage, Showcase
from dra.research_input import replay_input
from dra.runstore import IncompatibleEventSchemaError, RunStore, replay_compatibility


def _effective_status(attempt: RunAttempt, task: ResearchTask, meta: dict | None) -> tuple[str, bool]:
    """返回 ``(展示状态, 是否旧版无快照纯归属占位)``。"""
    meta_status = (meta or {}).get("status")
    is_legacy_placeholder = (
        task.config_snapshot is None
        and attempt.worker_id is None
        and attempt.status == "queued"
        and meta_status not in (None, "queued")
    )
    if is_legacy_placeholder:
        return meta_status or "done", True
    if attempt.status == "succeeded":
        return attempt.delivery_status or meta_status or "done", False
    return attempt.status, False


def _attempt_summary(attempt: RunAttempt, task: ResearchTask, meta: dict | None = None) -> dict:
    eff_status, is_legacy = _effective_status(attempt, task, meta)
    return {
        "run_id": attempt.run_id,
        "attempt_no": attempt.attempt_no,
        "status": eff_status,
        "platform_status": eff_status if is_legacy else attempt.status,
        "delivery_status": attempt.delivery_status,
        "retry_of_run_id": attempt.retry_of_run_id,
        "created_at": attempt.created_at.timestamp() if attempt.created_at else None,
        "started_at": attempt.started_at.timestamp() if attempt.started_at else None,
        "finished_at": attempt.finished_at.timestamp() if attempt.finished_at else None,
        "error": attempt.error,
        "is_current": task.current_run_id == attempt.run_id,
    }


def _load_projections(db: Database | None, run_ids: set[str]) -> dict[str, dict]:
    if db is None or not run_ids:
        return {}
    with database_errors(), db.session() as session:
        rows = session.execute(
            select(RunAttempt, ResearchTask)
            .join(ResearchTask, ResearchTask.id == RunAttempt.task_id)
            .where(RunAttempt.run_id.in_(run_ids))
        ).all()
        if not rows:
            return {}
        conv_ids = {task.conversation_id for _, task in rows}
        max_turns = dict(
            session.execute(
                select(ResearchTask.conversation_id, func.max(ResearchTask.turn_index))
                .where(ResearchTask.conversation_id.in_(conv_ids))
                .group_by(ResearchTask.conversation_id)
            ).all()
        )
        showcased = set(
            session.scalars(
                select(Showcase.conversation_id).where(Showcase.conversation_id.in_(conv_ids))
            )
        )
        out: dict[str, dict] = {}
        for attempt, task in rows:
            out[attempt.run_id] = {
                "attempt": attempt,
                "task": task,
                "max_turn": max_turns.get(task.conversation_id, task.turn_index),
                "showcased": task.conversation_id in showcased,
            }
        return out


def _enrich_meta(meta: dict, proj: dict | None) -> dict:
    if proj is None:
        return meta
    attempt: RunAttempt = proj["attempt"]
    task: ResearchTask = proj["task"]
    eff_status, is_legacy = _effective_status(attempt, task, meta)
    has_snapshot = bool(task.config_snapshot) or isinstance(meta.get("resolved_config"), dict)
    is_current = task.current_run_id == attempt.run_id
    is_latest_turn = task.turn_index == proj["max_turn"]
    can_retry = (
        not is_legacy
        and attempt.status in ("interrupted", "failed")
        and is_current
        and is_latest_turn
        and has_snapshot
        and not proj["showcased"]
    )
    free_retry = can_retry and attempt.status == "interrupted" and task.free_interrupted_retries_used < 1

    enriched = {
        **meta,
        "conversation_id": meta.get("conversation_id") or task.conversation_id,
        "turn_index": meta.get("turn_index") or task.turn_index,
        "status": eff_status,
        "platform_status": eff_status if is_legacy else attempt.status,
        "attempt_no": attempt.attempt_no,
        "retry_of_run_id": attempt.retry_of_run_id,
        "can_retry": can_retry,
        "free_retry_available": free_retry,
        "is_current_attempt": is_current,
    }
    if attempt.error and not enriched.get("error"):
        enriched["error"] = attempt.error
    if attempt.finished_at and enriched.get("finished_at") is None and not is_legacy:
        enriched["finished_at"] = attempt.finished_at.timestamp()
    if attempt.started_at and attempt.worker_id:
        enriched["started_at"] = attempt.started_at.timestamp()
    return enriched


def list_runs_view(
    db: Database | None,
    store: RunStore,
    visible: Callable[[str], bool],
) -> list[dict]:
    reaper.maybe_reap(db, store)
    metas = [m for m in store.list_runs() if visible(m["run_id"])]
    projs = _load_projections(db, {m["run_id"] for m in metas})
    enriched = [_enrich_meta(m, projs.get(m["run_id"])) for m in metas]
    return sorted(enriched, key=lambda m: m.get("started_at") or 0, reverse=True)


def list_conversations_view(
    db: Database | None,
    store: RunStore,
    visible: Callable[[str], bool],
) -> list[dict]:
    reaper.maybe_reap(db, store)
    metas = [m for m in store.list_runs() if visible(m["run_id"])]
    projs = _load_projections(db, {m["run_id"] for m in metas})
    groups: dict[str, list[dict]] = {}
    for meta in metas:
        proj = projs.get(meta["run_id"])
        enriched = _enrich_meta(meta, proj)
        # 同一轮有多次尝试时，对话主链只展示 current_run_id，旧尝试从详情 attempts 查看。
        if proj is not None and not enriched["is_current_attempt"]:
            continue
        cid = enriched.get("conversation_id", enriched["run_id"])
        groups.setdefault(cid, []).append(enriched)

    result = []
    for cid, turns in groups.items():
        ordered = sorted(turns, key=lambda m: (m.get("turn_index", 1), m.get("started_at") or 0))
        result.append({
            **ordered[-1],
            "conversation_id": cid,
            "query": ordered[0]["query"],
            "latest_run_id": ordered[-1]["run_id"],
            "turn_count": len(ordered),
        })
    return sorted(result, key=lambda m: m.get("started_at") or 0, reverse=True)


def conversation_detail_turns(
    db: Database | None,
    store: RunStore,
    conversation_id: str,
    registered: Callable[[str], bool],
) -> list[dict]:
    reaper.maybe_reap(db, store)
    raw_turns = store.conversation_turns(conversation_id, counted=registered)
    projs = _load_projections(db, {m["run_id"] for m in raw_turns})
    turns = []
    for meta in raw_turns:
        proj = projs.get(meta["run_id"])
        enriched = _enrich_meta(meta, proj)
        if proj is not None and not enriched["is_current_attempt"]:
            continue
        turns.append(enriched)
    return sorted(turns, key=lambda m: (m.get("turn_index", 1), m.get("started_at") or 0))


def run_detail_view(
    db: Database | None,
    store: RunStore,
    registry,
    run_id: str,
) -> dict | None:
    reaper.maybe_reap(db, store)
    meta = store.get_meta(run_id)
    if meta is None:
        return None
    compatible, error = replay_compatibility(meta)
    base_meta = {
        **meta,
        "replay_compatible": compatible,
        "replay_error": error,
    }
    projs = _load_projections(db, {run_id})
    proj = projs.get(run_id)
    enriched_meta = _enrich_meta(base_meta, proj)

    attempts_list: list[dict] = []
    if db is not None and proj is not None:
        task: ResearchTask = proj["task"]
        with database_errors(), db.session() as session:
            sibling_attempts = list(
                session.scalars(
                    select(RunAttempt)
                    .where(RunAttempt.task_id == task.id)
                    .order_by(RunAttempt.attempt_no.asc())
                )
            )
        attempts_list = [
            _attempt_summary(a, task, meta if a.run_id == run_id else store.get_meta(a.run_id))
            for a in sibling_attempts
        ]
        enriched_meta["attempts"] = attempts_list

    return {
        "research_input": run_input_snapshot(db, run_id, store, registry),
        "meta": enriched_meta,
        "attempts": attempts_list,
        "report_md": store.read_report(run_id),
        "executed_tool_calls": store.executed_tool_calls(run_id),
    }


def run_input_snapshot(db: Database | None, run_id: str, store: RunStore, registry=None) -> dict:
    """优先从数据库 ``run_messages`` + ``run_attempts`` 组装收件箱快照；旧运行回退读 ``events.jsonl``。"""
    if registry is not None:
        h = registry.runs.get(run_id)
        if h is not None and h.user_input is not None:
            return h.user_input.snapshot()

    if db is not None:
        with database_errors(), db.session() as session:
            row = session.execute(
                select(RunAttempt, ResearchTask.config_snapshot)
                .join(ResearchTask, ResearchTask.id == RunAttempt.task_id)
                .where(RunAttempt.run_id == run_id)
            ).first()
            if row is not None:
                attempt, config_snapshot = row[0], row[1]
                # 阶段 3 新运行（含排队中、运行中、已结束）直接以数据库收件箱为权威真相。
                if config_snapshot is not None or attempt.worker_id is not None or attempt.input_revision > 0:
                    messages = list(
                        session.scalars(
                            select(RunMessage)
                            .where(RunMessage.attempt_id == attempt.id)
                            .order_by(RunMessage.revision.asc())
                        )
                    )
                    return {
                        "state": attempt.input_state,
                        "revision": attempt.input_revision,
                        "messages": [message_payload(m) for m in messages],
                    }

    return replay_disk_input(run_id, store)


def replay_disk_input(run_id: str, store: RunStore) -> dict:
    try:
        text = store.read_events_text(run_id) or ""
    except IncompatibleEventSchemaError:
        return replay_input([])
    except (OSError, UnicodeError):
        return {**replay_input([]), "error": "用户消息记录暂时无法读取"}
    rows = []
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except ValueError:
            return {**replay_input(rows), "error": "部分事件记录损坏，仅展示此前保存的用户消息"}
        if isinstance(event, dict):
            rows.append(event)
    return replay_input(rows)
