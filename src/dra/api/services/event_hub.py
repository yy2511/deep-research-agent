"""跨进程进度事件广播与有界 SSE 流读取（阶段 3-3 #88，ADR 0010）。

设计约束：
- ``events.jsonl`` 仅由领单 Worker 追加写入，API 只按 ``run_attempts.last_event_seq`` 有界只读消费；
- PostgreSQL 下由进程级单条专用 ``LISTEN dra_events`` 连接唤醒本地 ``asyncio.Event``；
- SQLite 或专用连接闪断重连期间自动退化为短轮询，每个 SSE 请求挂起等待期间不占用数据库连接池（ADR 0006 规则 5）。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
import time
from collections.abc import AsyncIterator, Callable

import psycopg
from sqlalchemy import select

from dra.api.services import task_queue
from dra.api.services.db_errors import database_errors
from dra.api.services.errors import InvalidRequest, NotFound, Unavailable
from dra.db import Database
from dra.db_tables import ResearchTask, RunAttempt, TERMINAL_TASK_STATUSES
from dra.events import EventType
from dra.runstore import IncompatibleEventSchemaError, RunStore

log = logging.getLogger(__name__)

_PG_FALLBACK_POLL_S = 2.0
_SQLITE_POLL_S = 0.05
_LISTEN_TIMEOUT_S = 0.25
_REAP_THROTTLE_S = 30.0


def _heartbeat_timeout_s() -> float:
    try:
        value = float(os.getenv("DRA_HEARTBEAT_TIMEOUT_S", "60"))
        return value if value > 0 else 60.0
    except ValueError:
        return 60.0


class ReapThrottle:
    """API 侧低频幂等巡检节流器：即使所有 Worker 都失联，打开页面或健康检查也能推进 interrupted。"""

    def __init__(self, min_interval_s: float = _REAP_THROTTLE_S) -> None:
        self.min_interval_s = min_interval_s
        self._lock = threading.Lock()
        self._next_at = 0.0

    def maybe_reap(self, db: Database | None, store: RunStore, *, force: bool = False) -> list[str]:
        if db is None:
            return []
        now_mono = time.monotonic()
        with self._lock:
            if not force and now_mono < self._next_at:
                return []
            self._next_at = now_mono + self.min_interval_s

        def mark_interrupted(run_id: str) -> None:
            meta = store.get_meta(run_id)
            if meta is not None:
                store.finalize(run_id, "interrupted", meta.get("stats"))

        try:
            return task_queue.reap_interrupted(
                db,
                timeout_s=_heartbeat_timeout_s(),
                worker_only=True,
                persist_result=mark_interrupted,
            )
        except Unavailable:
            return []


reaper = ReapThrottle()


class EventHub:
    """API 进程级事件通知中心：单条 PG LISTEN 连接扇出唤醒所有订阅某 run_id 的协程。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._subscribers: dict[str, set[tuple[asyncio.AbstractEventLoop, asyncio.Event]]] = {}
        self._stopped = threading.Event()
        self._connected = threading.Event()
        self._thread: threading.Thread | None = None
        self._is_pg = False

    @property
    def listening(self) -> bool:
        return self._is_pg and self._connected.is_set() and not self._stopped.is_set()

    def poll_interval(self) -> float:
        return _PG_FALLBACK_POLL_S if self.listening else _SQLITE_POLL_S

    def start(self, db: Database) -> None:
        self.stop()
        self._stopped.clear()
        self._connected.clear()
        self._is_pg = db.engine.dialect.name == "postgresql"
        if not self._is_pg:
            return
        first_attempt = threading.Event()
        self._thread = threading.Thread(
            target=self._listen_loop,
            args=(db, first_attempt),
            name="dra-api-event-listen",
            daemon=True,
        )
        self._thread.start()
        first_attempt.wait(timeout=2.0)

    def stop(self) -> None:
        self._stopped.set()
        self._connected.clear()
        self.wake_all()
        thread = self._thread
        self._thread = None
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=3.0)

    def subscribe(
        self, run_id: str, loop: asyncio.AbstractEventLoop
    ) -> tuple[asyncio.Event, Callable[[], None]]:
        signal = asyncio.Event()
        entry = (loop, signal)
        with self._lock:
            bucket = self._subscribers.setdefault(run_id, set())
            bucket.add(entry)

        def unsubscribe() -> None:
            with self._lock:
                current = self._subscribers.get(run_id)
                if current is not None:
                    current.discard(entry)
                    if not current:
                        self._subscribers.pop(run_id, None)

        return signal, unsubscribe

    def wake(self, run_id: str) -> None:
        with self._lock:
            targets = list(self._subscribers.get(run_id, ()))
        for loop, signal in targets:
            try:
                loop.call_soon_threadsafe(signal.set)
            except RuntimeError:
                pass

    def wake_all(self) -> None:
        with self._lock:
            targets = [entry for bucket in self._subscribers.values() for entry in bucket]
        for loop, signal in targets:
            try:
                loop.call_soon_threadsafe(signal.set)
            except RuntimeError:
                pass

    def _listen_loop(self, db: Database, first_attempt: threading.Event | None = None) -> None:
        args, kwargs = db.engine.dialect.create_connect_args(db.engine.url)
        kwargs.setdefault("connect_timeout", 2)
        while not self._stopped.is_set():
            try:
                with psycopg.connect(*args, **kwargs, autocommit=True) as conn:
                    conn.execute("LISTEN dra_events")
                    self._connected.set()
                    if first_attempt is not None:
                        first_attempt.set()
                    # 连接建立或重连成功后全量唤醒一次，补齐断连窗口内推进过的游标。
                    self.wake_all()
                    while not self._stopped.is_set():
                        for notice in conn.notifies(timeout=_LISTEN_TIMEOUT_S):
                            run_id = (notice.payload or "").split(":", 1)[0]
                            if run_id:
                                self.wake(run_id)
                            else:
                                self.wake_all()
                            if self._stopped.is_set():
                                break
            except psycopg.Error:
                self._connected.clear()
                if first_attempt is not None:
                    first_attempt.set()
                if not self._stopped.is_set():
                    log.warning("EventHub 监听连接中断，暂用轮询兜底并尝试重连")
                    self._stopped.wait(0.5)
            finally:
                self._connected.clear()


def _read_bounded_events(
    store: RunStore,
    run_id: str,
    *,
    after_seq: int,
    max_seq: int | None,
) -> tuple[list[dict], bool]:
    """从 events.jsonl 读取 ``after_seq < seq <= max_seq`` 的完整事件，返回 ``(新增事件列表, 文件有界范围内是否已有 end)``。"""
    path = store._dir(run_id) / "events.jsonl"
    if not path.is_file():
        return [], False
    meta = store.get_meta(run_id)
    if meta is not None:
        compatible, error = _check_compatibility(meta)
        if not compatible:
            raise IncompatibleEventSchemaError(error or "旧协议事件不可回放")
    if max_seq is not None and max_seq < 0:
        return [], False

    batch: list[dict] = []
    saw_end = False
    with path.open("r", encoding="utf-8") as handle:
        for raw_line in handle:
            if not raw_line.endswith("\n") and max_seq is not None:
                # Worker 必先写完整换行再推进 last_event_seq；无换行的尾部半行直接忽略。
                break
            line = raw_line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except ValueError:
                # 仅在未设上界的历史异常文件尾部可能遇到半行，不越过损坏处。
                break
            if not isinstance(event, dict):
                continue
            seq = event.get("seq")
            if not isinstance(seq, int):
                continue
            if max_seq is not None and seq > max_seq:
                break
            if event.get("type") == EventType.END.value:
                saw_end = True
            if seq > after_seq:
                batch.append(event)
    return batch, saw_end


def _check_compatibility(meta: dict) -> tuple[bool, str | None]:
    from dra.runstore import replay_compatibility

    return replay_compatibility(meta)


def _load_attempt_snapshot(db: Database | None, store: RunStore, run_id: str) -> dict | None:
    meta = store.get_meta(run_id)
    if db is None:
        if meta is None:
            return None
        return {
            "has_attempt": False,
            "status": meta.get("status") or "done",
            "last_event_seq": None,
            "error": meta.get("error"),
            "bounded": False,
        }

    with database_errors(), db.session() as session:
        row = session.execute(
            select(RunAttempt, ResearchTask.config_snapshot)
            .join(ResearchTask, ResearchTask.id == RunAttempt.task_id)
            .where(RunAttempt.run_id == run_id)
        ).first()
        if row is None:
            if meta is None:
                return None
            return {
                "has_attempt": False,
                "status": meta.get("status") or "done",
                "last_event_seq": None,
                "error": meta.get("error"),
                "bounded": False,
            }
        attempt, config_snapshot = row[0], row[1]
        status = attempt.status
        heartbeat_at = attempt.heartbeat_at
        worker_id = attempt.worker_id
        last_event_seq = attempt.last_event_seq
        error = attempt.error

    # 若当前尝试仍在跑但心跳已超时，立即执行一次幂等回收，避免前端流式连接死等。
    if (
        status in ("running", "cancelling")
        and worker_id is not None
        and worker_id != task_queue.IN_PROCESS_WORKER
        and heartbeat_at is not None
    ):
        now_utc = task_queue._now(None)
        if (now_utc - heartbeat_at).total_seconds() >= _heartbeat_timeout_s():
            reaper.maybe_reap(db, store, force=True)
            with database_errors(), db.session() as session:
                refreshed = session.scalar(select(RunAttempt).where(RunAttempt.run_id == run_id))
                if refreshed is not None:
                    status = refreshed.status
                    last_event_seq = refreshed.last_event_seq
                    error = refreshed.error

    # 兼容阶段 1/2 测试夹具或 0007 迁移旧记录（无快照、无 worker_id，仅登记归属）。
    is_legacy_placeholder = (
        config_snapshot is None
        and worker_id is None
        and status == "queued"
        and meta is not None
        and meta.get("status") not in (None, "queued")
    )
    if is_legacy_placeholder:
        return {
            "has_attempt": True,
            "status": meta.get("status") or "done",
            "last_event_seq": None,
            "error": meta.get("error"),
            "bounded": False,
        }

    bounded = worker_id is not None or config_snapshot is not None
    return {
        "has_attempt": True,
        "status": status,
        "last_event_seq": last_event_seq if bounded else None,
        "error": error,
        "bounded": bounded,
    }


def follow_run_events(
    db: Database | None,
    store: RunStore,
    registry,
    event_hub: EventHub | None,
    run_id: str,
    *,
    after_seq: int = -1,
    poll_interval_s: float | None = None,
) -> AsyncIterator[dict]:
    """跨进程订阅运行进度事件：先在流开始前核验存在性与协议版本，再异步推送至 end 收束。"""
    if after_seq < -1:
        raise InvalidRequest("after_seq 须为 >= -1 的整数")

    # 兼容直接向内存 RunRegistry 注入句柄的纯单测（库中无记录且无落盘文件时走内存桥）。
    if registry is not None and run_id in registry.runs:
        handle = registry.runs[run_id]
        if db is None or _has_db_attempt(db, run_id) is False:
            return _follow_in_memory(handle, after_seq=after_seq)

    initial = _load_attempt_snapshot(db, store, run_id)
    if initial is None:
        raise NotFound("run 不存在")
    meta = store.get_meta(run_id)
    if meta is not None:
        compatible, error = _check_compatibility(meta)
        if not compatible:
            raise Conflict_or_Incompatible(error)

    hub = event_hub or EventHub()
    return _stream_from_disk_and_hub(
        db,
        store,
        hub,
        run_id,
        after_seq=after_seq,
        poll_interval_s=poll_interval_s,
    )


def Conflict_or_Incompatible(error: str | None):
    from dra.api.services.errors import Conflict

    return Conflict(error or "旧协议事件不可回放")


def _has_db_attempt(db: Database, run_id: str) -> bool:
    with database_errors(), db.session() as session:
        return session.scalar(select(RunAttempt.id).where(RunAttempt.run_id == run_id)) is not None


async def _follow_in_memory(handle, *, after_seq: int = -1) -> AsyncIterator[dict]:
    q: asyncio.Queue = asyncio.Queue()
    with handle.lock:
        backlog = list(handle.buffer)
        handle.subscribers.add(q)
    try:
        last = after_seq
        for evt in backlog:
            seq = evt.get("seq", -1)
            if seq <= last:
                continue
            if evt["type"] == EventType.END.value and (not handle.done or evt is not backlog[-1]):
                continue
            yield evt
            last = seq
            if evt["type"] == EventType.END.value:
                return
        if handle.done and backlog and backlog[-1]["type"] == EventType.END.value:
            yield {"type": EventType.END.value, "run_id": handle.run_id}
            return
        while True:
            evt = await q.get()
            seq = evt.get("seq", -1)
            if seq <= last:
                continue
            yield evt
            last = seq
            if evt["type"] == EventType.END.value:
                return
    finally:
        with handle.lock:
            handle.subscribers.discard(q)


def _step_read(
    db: Database | None,
    store: RunStore,
    run_id: str,
    cursor: int,
) -> tuple[dict | None, list[dict], bool]:
    snap = _load_attempt_snapshot(db, store, run_id)
    if snap is None:
        return None, [], False
    if snap["status"] == "queued":
        return snap, [], False
    batch, saw_end = _read_bounded_events(
        store,
        run_id,
        after_seq=cursor,
        max_seq=snap["last_event_seq"],
    )
    return snap, batch, saw_end


async def _stream_from_disk_and_hub(
    db: Database | None,
    store: RunStore,
    hub: EventHub,
    run_id: str,
    *,
    after_seq: int,
    poll_interval_s: float | None,
) -> AsyncIterator[dict]:
    loop = asyncio.get_running_loop()
    signal, unsubscribe = hub.subscribe(run_id, loop)
    cursor = after_seq
    sent_queued = False
    try:
        while True:
            signal.clear()
            try:
                snap, batch, saw_end = await asyncio.to_thread(_step_read, db, store, run_id, cursor)
            except Unavailable:
                await asyncio.sleep(poll_interval_s or _SQLITE_POLL_S)
                continue

            if snap is None:
                yield {"type": EventType.END.value, "run_id": run_id}
                return

            status = snap["status"]
            if status == "queued":
                if not sent_queued and cursor < 0:
                    sent_queued = True
                    yield {
                        "type": EventType.RESEARCH_STATUS.value,
                        "mode": "simple",
                        "phase": "queued",
                        "run_id": run_id,
                    }
            else:
                for evt in batch:
                    yield evt
                    cursor = evt["seq"]
                    if evt.get("type") == EventType.END.value:
                        return

                is_terminal = status in TERMINAL_TASK_STATUSES or status in ("done", "partial")
                if is_terminal:
                    if not saw_end:
                        if status == "interrupted":
                            yield {
                                "type": EventType.ERROR.value,
                                "code": "interrupted",
                                "status": "interrupted",
                                "message": snap["error"] or "后台研究进程意外中断，已保存的证据卡仍可查看",
                                "run_id": run_id,
                            }
                        elif status == "cancelled":
                            yield {"type": EventType.CANCELLED.value, "run_id": run_id}
                        elif status == "failed":
                            yield {
                                "type": EventType.ERROR.value,
                                "message": snap["error"] or "研究执行失败",
                                "run_id": run_id,
                            }
                    yield {"type": EventType.END.value, "run_id": run_id}
                    return

            timeout = poll_interval_s if poll_interval_s is not None else hub.poll_interval()
            try:
                await asyncio.wait_for(signal.wait(), timeout=timeout)
            except TimeoutError:
                pass
    finally:
        unsubscribe()
