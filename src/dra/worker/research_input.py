"""研究引擎在模型请求边界领取消息，并以同一尝试行锁完成交稿封口。"""
import threading

from sqlalchemy import or_, select
from dra.api.services.run_messages import message_payload
from dra.db_tables import RunMessage
from dra.events import EventType
from dra.llm import LLMPersistenceError


class WorkerResearchInput:
    def __init__(self, lease, publish):
        self.lease = lease
        self.publish = publish
        self.pending = threading.Event()
        # 本地锁确保接受事件先于投递事件写入。数据库行锁只覆盖收件箱状态的变更。
        self._lock = threading.Lock()
        self._announced_revision = 0
        self._closing_announced = False
        self._closed = False
        self._failure = None

    def _transact(self, operation, *, retry=True):
        if self._failure is not None:
            raise self._failure
        return self.lease.transact(operation, retry=retry)

    def _rows(self, session, *conditions, after=0):
        stmt = select(RunMessage).where(
            RunMessage.attempt_id == self.lease.task.attempt_id, RunMessage.revision > after,
            *conditions,
        ).order_by(RunMessage.revision)
        return list(session.scalars(stmt))

    def _emit(self, kind, *, event_id, **fields):
        try:
            self.publish({"type": EventType.RESEARCH_INPUT.value, "kind": kind,
                          "event_id": event_id, **fields}, durable=True)
        except OSError as exc:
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
            state = self._transact(lambda _, attempt: attempt.input_state)
            self._emit("state", state=state, event_id="input:initial")

    def sync(self, revision):
        """通知和心跳共用的唤醒入口。数据库中的 queued 消息才是准入依据。"""
        # 引擎可能正在等待数据库恢复，主循环继续处理其他运行和停机。
        if not self._lock.acquire(blocking=False):
            return
        try:
            if self._closed or revision <= self._announced_revision:
                return
            rows = self._transact(
                lambda session, _: self._rows(session, after=self._announced_revision), retry=False)
            if any(row.status == "queued" for row in rows):
                self.pending.set()
            self._accepted(rows)
        finally:
            self._lock.release()

    def begin_request(self, call_id, *, close=False):
        def assign(session, attempt):
            if attempt.status == "cancelling":
                return [], [], attempt.input_state, attempt.input_revision
            fresh = self._rows(session, after=self._announced_revision)
            # 连接在 COMMIT 响应前断开时，用同一 call_id 取回已分配的消息。
            rows = self._rows(session, or_(RunMessage.status == "queued",
                                          (RunMessage.status == "included") & (RunMessage.call_id == call_id)))
            for row in rows:
                row.status = "included"
                row.call_id = call_id
            if close and attempt.input_state == "open":
                attempt.input_state = "closing"
            return fresh, rows, attempt.input_state, attempt.input_revision

        with self._lock:
            fresh, rows, state, revision = self._transact(assign)
            self._accepted(fresh)
            messages = [message_payload(row) for row in rows]
            closing = state == "closing"
            if messages or (closing and not self._closing_announced):
                self._emit("included", messages=messages, state=state, call_id=call_id,
                           revision=revision, event_id=f"input:request:{call_id}")
                self._closing_announced = closing
            self.pending.clear()
            return messages, revision

    def seal(self, revision):
        def seal_current(_, attempt):
            if attempt.input_state == "closed" or attempt.input_revision != revision:
                return False
            attempt.input_state = "closing"
            return True

        with self._lock:
            sealed = self._transact(seal_current)
            if sealed:
                self._announce_closing()
            return sealed

    def stop_receiving(self):
        def stop(_, attempt):
            if attempt.input_state == "open":
                attempt.input_state = "closing"
            return attempt.input_state

        with self._lock:
            if self._transact(stop) == "closing":
                self._announce_closing()

    def _announce_closing(self):
        if not self._closing_announced:
            self._emit("state", state="closing", event_id="input:closing")
            self._closing_announced = True

    def close(self, reason):
        def close_inbox(session, attempt):
            fresh = self._rows(session, after=self._announced_revision)
            for row in self._rows(session, RunMessage.status == "queued"):
                row.status = "undelivered"
                row.reason = reason
            rows = self._rows(session, RunMessage.status == "undelivered")
            attempt.input_state = "closed"
            return fresh, rows

        with self._lock:
            if self._closed:
                return
            fresh, rows = self._transact(close_inbox)
            self._accepted(fresh)
            self._emit("closed", state="closed", reason=reason, messages=[message_payload(row) for row in rows],
                       event_id="input:closed")
            self.pending.clear()
            self._closed = True
