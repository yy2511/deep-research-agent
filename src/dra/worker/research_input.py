"""研究引擎在模型请求边界领取消息，并以同一尝试行锁完成交稿封口。"""
from contextlib import contextmanager
import threading

from sqlalchemy import select

from dra.api.services import quotas, task_queue
from dra.api.services.db_errors import database_errors
from dra.api.services.errors import Unavailable
from dra.api.services.run_messages import message_payload
from dra.db_tables import RunMessage
from dra.events import EventType
from dra.llm import LLMPersistenceError


class WorkerResearchInput:
    def __init__(self, db, task, publish):
        self.db = db
        self.task = task
        self.publish = publish
        self.pending = threading.Event()
        # 本地锁确保接受事件先于投递事件写入。数据库行锁只覆盖收件箱状态的变更。
        self._lock = threading.Lock()
        self._announced_revision = 0
        self._closed = False
        self._failure = None

    @contextmanager
    def _inbox(self):
        if self._failure is not None:
            raise self._failure
        with database_errors(), self.db.session() as session:
            quotas.begin_write(session)
            attempt = task_queue.lock_worker_attempt(session, self.task)
            if attempt is None:
                raise LLMPersistenceError("研究已中断，当前 Worker 不再拥有收件箱")
            yield session, attempt

    def _rows(self, session, *, after=0, status=None):
        stmt = select(RunMessage).where(
            RunMessage.attempt_id == self.task.attempt_id, RunMessage.revision > after,
        ).order_by(RunMessage.revision)
        if status is not None:
            stmt = stmt.where(RunMessage.status == status)
        return list(session.scalars(stmt))

    def _emit(self, kind, *, event_id, **fields):
        try:
            self.publish({"type": EventType.RESEARCH_INPUT.value, "kind": kind,
                          "event_id": event_id, **fields}, durable=True)
        except (OSError, Unavailable) as exc:
            self._failure = LLMPersistenceError("用户消息事件保存失败，无法继续交稿")
            raise self._failure from exc

    def _accepted(self, rows):
        for row in rows:
            message = message_payload(row)
            message["status"] = "queued"
            message.pop("reason", None)
            message.pop("call_id", None)
            self._emit("accepted", message=message, state="open", event_id=f"input:accepted:{row.revision}")
            self._announced_revision = row.revision

    def announce(self):
        with self._lock:
            with self._inbox() as (_, attempt):
                state = attempt.input_state
            self._emit("state", state=state, event_id="input:initial")

    def sync(self, revision):
        """通知和心跳共用的唤醒入口。数据库中的 queued 消息才是准入依据。"""
        with self._lock:
            if self._closed or revision <= self._announced_revision:
                return
            with self._inbox() as (session, _):
                rows = self._rows(session, after=self._announced_revision)
            if any(row.status == "queued" for row in rows):
                self.pending.set()
            self._accepted(rows)

    def begin_request(self, call_id, *, close=False):
        with self._lock:
            with self._inbox() as (session, attempt):
                previous_state = attempt.input_state
                fresh = self._rows(session, after=self._announced_revision)
                rows = self._rows(session, status="queued")
                for row in rows:
                    row.status = "included"
                    row.call_id = call_id
                if close and previous_state == "open":
                    attempt.input_state = "closing"
                state, revision = attempt.input_state, attempt.input_revision
            self._accepted(fresh)
            messages = [message_payload(row) for row in rows]
            if messages or state != previous_state:
                self._emit("included", messages=messages, state=state, call_id=call_id,
                           revision=revision, event_id=f"input:request:{call_id}")
            self.pending.clear()
            return messages, revision

    def seal(self, revision):
        with self._lock:
            with self._inbox() as (_, attempt):
                if attempt.input_state == "closed" or attempt.input_revision != revision:
                    return False
                changed = attempt.input_state == "open"
                attempt.input_state = "closing"
            if changed:
                self._emit("state", state="closing", event_id="input:closing")
            return True

    def stop_receiving(self):
        with self._lock:
            with self._inbox() as (_, attempt):
                changed = attempt.input_state == "open"
                if changed:
                    attempt.input_state = "closing"
            if changed:
                self._emit("state", state="closing", event_id="input:closing")

    def close(self, reason):
        with self._lock:
            if self._closed:
                return
            with self._inbox() as (session, attempt):
                fresh = self._rows(session, after=self._announced_revision)
                for row in self._rows(session, status="queued"):
                    row.status = "undelivered"
                    row.reason = reason
                rows = self._rows(session, status="undelivered")
                attempt.input_state = "closed"
            self._accepted(fresh)
            self._emit("closed", state="closed", reason=reason, messages=[message_payload(row) for row in rows],
                       event_id="input:closed")
            self.pending.clear()
            self._closed = True
