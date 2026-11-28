"""领取、运行并结算研究尝试。心跳线程独立于同步工具和模型调用。"""
from __future__ import annotations

from dataclasses import dataclass
import functools
import logging
import math
import os
import threading
import time
from uuid import uuid4

import psycopg
from pydantic import BaseModel, Field

from dra import events
from dra.api.services import quotas, task_queue
from dra.api.services.db_errors import database_errors
from dra.api.services.errors import Unavailable
from dra.events import EventType
from dra.llm import LLMPersistenceError
from dra.research_brief import ResearchBrief, render_brief_context
from dra.research_run import (
    execute_simple,
    prepare_simple_run,
    publish_simple_start,
    save_simple_delivery,
    simple_stats,
    simple_status,
)
from dra.simple_research import Requirement, SimpleConfig
from dra.worker.event_writer import EventWriter
from dra.worker.research_input import WorkerResearchInput

log = logging.getLogger(__name__)

_EVENT_FLUSH_INTERVAL = 0.1
_POLL_INTERVAL = 0.5
_REAP_INTERVAL = 15


class ExecutionSnapshot(BaseModel):
    resolved_config: SimpleConfig
    requirements: list[Requirement] = Field(default_factory=list)
    brief: ResearchBrief | None = None
    followup_context: dict | None = None
    full_llm_io: bool = False


@dataclass(frozen=True)
class WorkerSettings:
    concurrency: int = 2
    heartbeat_interval: float = 10
    heartbeat_timeout: float = 60
    shutdown_grace: float = 120

    @classmethod
    def from_env(cls):
        return cls(
            concurrency=int(os.getenv("DRA_WORKER_CONCURRENCY", "2")),
            heartbeat_interval=float(os.getenv("DRA_HEARTBEAT_INTERVAL_S", "10")),
            heartbeat_timeout=float(os.getenv("DRA_HEARTBEAT_TIMEOUT_S", "60")),
            shutdown_grace=float(os.getenv("DRA_WORKER_SHUTDOWN_GRACE_S", "120")),
        )

    def __post_init__(self):
        if self.concurrency < 1:
            raise ValueError("DRA_WORKER_CONCURRENCY 必须大于 0")
        if not math.isfinite(self.heartbeat_interval) or self.heartbeat_interval <= 0:
            raise ValueError("DRA_HEARTBEAT_INTERVAL_S 必须是有限正数")
        if not math.isfinite(self.heartbeat_timeout) or self.heartbeat_timeout <= 0:
            raise ValueError("DRA_HEARTBEAT_TIMEOUT_S 必须是有限正数")
        if not math.isfinite(self.shutdown_grace) or self.shutdown_grace < 0:
            raise ValueError("DRA_WORKER_SHUTDOWN_GRACE_S 必须是有限非负数")


class ActiveRun:
    def __init__(self, db, store, task):
        self.task = task
        self.cancel = threading.Event()
        self.abandoned = threading.Event()
        self.prepared = threading.Event()
        self.writer = EventWriter(db, store, task)
        self.inbox = WorkerResearchInput(db, task, self.writer.publish)
        self.thread: threading.Thread | None = None

    def abandon(self):
        self.abandoned.set()
        self.cancel.set()


class Worker:
    def __init__(self, db, store, settings: WorkerSettings):
        self.db = db
        self.store = store
        self.settings = settings
        self.id = f"{os.getpid()}:{uuid4().hex}"
        self._active: dict[str, ActiveRun] = {}
        self._active_lock = threading.Lock()
        self._wake = threading.Event()
        self._stopped = threading.Event()
        self._draining_at: float | None = None

    def request_stop(self):
        if self._draining_at is None:
            self._draining_at = time.monotonic()

    def _runs(self):
        with self._active_lock:
            return list(self._active.values())

    def run(self) -> bool:
        """阻塞运行。返回 False 表示优雅等待到期，还有尝试交给心跳巡检收束。"""
        self.db.check_ready()
        heartbeat = threading.Thread(target=self._heartbeats, name="dra-worker-heartbeat", daemon=True)
        heartbeat.start()
        listener = None
        if self.db.engine.dialect.name == "postgresql":
            listener = threading.Thread(target=self._listen, name="dra-worker-listen", daemon=True)
            listener.start()
        try:
            return self._loop()
        finally:
            self._stopped.set()
            # 超时停机不再等待数据库 I/O 或阻塞研究线程。
            active = self._runs()
            for run in active:
                run.abandon()
            if not active:
                heartbeat.join()
                if listener is not None:
                    listener.join()

    def _loop(self):
        next_poll = next_reap = time.monotonic()
        woken = True
        while True:
            self._wake.clear()
            with self._active_lock:
                self._active = {
                    run_id: run for run_id, run in self._active.items() if run.thread.is_alive()
                }
            now = time.monotonic()
            if self._draining_at is not None:
                if not self._active:
                    return True
                if now >= self._draining_at + self.settings.shutdown_grace:
                    return False
            try:
                if now >= next_reap:
                    self._reap()
                    next_reap = now + _REAP_INTERVAL
                if woken or now >= next_poll:
                    self._read_controls()
                    self._claim_available()
                    next_poll = now + _POLL_INTERVAL
                for run in self._runs():
                    if run.prepared.is_set() and not run.abandoned.is_set():
                        self._flush(run)
            except Unavailable:
                log.warning("数据库暂不可用，Worker 下次轮询重试")
            interval = _EVENT_FLUSH_INTERVAL if self._active else _POLL_INTERVAL
            woken = self._wake.wait(interval)

    def _claim_available(self):
        while self._draining_at is None and len(self._active) < self.settings.concurrency:
            task = task_queue.claim_next_task(self.db, self.id, require_snapshot=True)
            if task is None:
                return
            run = ActiveRun(self.db, self.store, task)
            run.thread = threading.Thread(target=self._execute, args=(run,), name=f"dra-run-{task.run_id}",
                                          daemon=True)
            with self._active_lock:
                self._active[task.run_id] = run
                run.thread.start()

    def _listen(self):
        args, kwargs = self.db.engine.dialect.create_connect_args(self.db.engine.url)
        kwargs.setdefault("connect_timeout", 2)
        while not self._stopped.is_set():
            try:
                with psycopg.connect(*args, **kwargs, autocommit=True) as connection:
                    connection.execute("LISTEN dra_tasks")
                    self._wake.set()
                    while not self._stopped.is_set():
                        for _ in connection.notifies(timeout=_POLL_INTERVAL):
                            self._wake.set()
                            if self._stopped.is_set():
                                break
            except psycopg.Error:
                log.warning("Worker 通知连接中断，继续按数据库状态轮询")
                self._stopped.wait(_POLL_INTERVAL)

    def _heartbeats(self):
        while not self._stopped.wait(self.settings.heartbeat_interval):
            for run in self._runs():
                if run.abandoned.is_set() or self._stopped.is_set():
                    continue
                try:
                    control = task_queue.heartbeat(self.db, run.task.run_id, self.id)
                except Unavailable:
                    log.warning("研究 %s 心跳写入失败，下个心跳周期重试", run.task.run_id)
                    continue
                if not control.alive:
                    run.abandon()
                elif control.status == "cancelling":
                    run.cancel.set()

    def _read_controls(self):
        for run in self._runs():
            if run.abandoned.is_set():
                continue
            control = task_queue.read_worker_control(self.db, run.task.run_id, self.id)
            if not control.alive:
                run.abandon()
            else:
                if control.status == "cancelling":
                    run.cancel.set()
                if run.prepared.is_set():
                    try:
                        run.inbox.sync(control.input_revision)
                    except LLMPersistenceError:
                        # 文件写入与巡检可能并发；让研究线程协作退出并按实际租约结算。
                        run.cancel.set()
                        log.warning("研究 %s 插话事件同步中断", run.task.run_id)

    def _flush(self, run):
        try:
            run.writer.flush()
        except LLMPersistenceError:
            run.abandon()

    def _reap(self):
        def mark_interrupted(run_id):
            meta = self.store.get_meta(run_id)
            if meta is not None:
                self.store.finalize(run_id, "interrupted", meta.get("stats"))

        task_queue.reap_interrupted(self.db, timeout_s=self.settings.heartbeat_timeout, worker_only=True,
                                    persist_result=mark_interrupted)

    def _execute(self, run):
        try:
            self._execute_claimed(run)
        finally:
            self._wake.set()

    def _execute_claimed(self, run):
        task = run.task
        run_id = task.run_id
        status, error = "failed", None
        try:
            snapshot = ExecutionSnapshot.model_validate_json(task.config_snapshot)
            config, brief = snapshot.resolved_config, snapshot.brief
            with database_errors(), self.db.session() as session:
                quotas.begin_write(session)
                if task_queue.lock_worker_attempt(session, task) is None:
                    run.abandon()
                    return
                prepare_simple_run(
                    self.store, task.query, config, run_id=run_id, user_id=task.user_id,
                    requirements=snapshot.requirements, brief=brief, full_llm_io=snapshot.full_llm_io,
                    followup_context=snapshot.followup_context, worker_id=task.worker_id,
                    conversation_id=task.conversation_id, started_at=task.started_at.timestamp(),
                )
            sink = events.subscribe(run.writer.publish, run_id=run_id)
            try:
                run.inbox.announce()
                run.prepared.set()
                control = task_queue.read_worker_control(self.db, run_id, self.id)
                if not control.alive:
                    run.abandon()
                    return
                if control.status == "cancelling":
                    run.cancel.set()
                if run.cancel.is_set():
                    status = "cancelled"
                    run.writer.publish({"type": EventType.CANCELLED.value}, durable=True)
                else:
                    publish_simple_start(config, run.writer.publish)
                    result = execute_simple(
                        self.store, run_id, task.query, config, run.cancel, run.inbox,
                        requirements=snapshot.requirements,
                        brief_context=render_brief_context(brief) if brief is not None else None,
                        initial_route=[item.model_dump(mode="json") for item in brief.route] if brief is not None else None,
                        full_llm_io=snapshot.full_llm_io,
                    )
                    if not run.abandoned.is_set():
                        status = save_simple_delivery(self.store, run_id, config, result, run.writer.publish)
            finally:
                events.unsubscribe(sink)
        except Exception as exc:
            # 上游异常可能含凭据，落库与进度事件只使用类型名。
            error = f"研究执行失败（{type(exc).__name__}）"
            log.warning("研究 %s：%s", run_id, error)
            payload = self.store.read_simple_result(run_id)
            if payload is not None:
                status = simple_status(payload)
            if status != "failed":
                error = None

        if not run.abandoned.is_set():
            self._settle(run, status, error)

    def _settle(self, run, status, error):
        run_id = run.task.run_id
        if run.prepared.is_set():
            try:
                run.inbox.close(status)
            except (LLMPersistenceError, Unavailable):
                log.warning("研究 %s 未能发布收件箱关闭事件", run_id)
            if error:
                run.writer.publish({"type": EventType.ERROR.value, "message": error})
            run.writer.end()

        outcome = status if status in ("failed", "cancelled") else "succeeded"
        stats = simple_stats(run.writer.stats_events) if run.prepared.is_set() else None
        while not run.abandoned.is_set():
            try:
                task_queue.complete_attempt(
                    self.db, run_id, outcome=outcome, delivery_status=status, error=error,
                    worker_id=self.id, last_event_seq=run.writer.seq,
                    persist_result=functools.partial(self.store.finalize, run_id, status, stats),
                )
                return
            except Unavailable:
                log.warning("研究 %s 结算暂不可用，保留名额并重试", run_id)
                run.abandoned.wait(_POLL_INTERVAL)
