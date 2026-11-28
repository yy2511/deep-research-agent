"""同一次执行由领单 Worker 编号和追加文件，再发布已完整写入的游标。"""
import threading
import time

from sqlalchemy import update

from dra.api.services.db_errors import database_errors
from dra.db_tables import RunAttempt
from dra.events import EventType
from dra.llm import LLMPersistenceError
from dra.queue_notifications import notify


class EventWriter:
    def __init__(self, db, store, task):
        self.db = db
        self.store = store
        self.task = task
        self._lock = threading.Lock()
        self.seq = -1
        self._committed_seq = -1
        self._event_ids = set()
        self.stats_events = []
        self._sealed = False

    def _append(self, event):
        event_id = event.get("event_id")
        if event_id and event_id in self._event_ids:
            return
        row = {"ts": time.time(), **event, "run_id": self.task.run_id, "seq": self.seq + 1}
        self.store.append_event(self.task.run_id, row)
        self.seq += 1
        if event_id:
            self._event_ids.add(event_id)
        if row["type"] in (EventType.RESEARCH_STATUS.value, "llm_usage"):
            self.stats_events.append(row)

    def publish(self, event, *, durable=False):
        with self._lock:
            if self._sealed:
                return
            self._append(event)
            if durable:
                self._flush_locked()

    def flush(self):
        with self._lock:
            if not self._sealed:
                self._flush_locked()

    def _flush_locked(self):
        if self.seq == self._committed_seq:
            return
        with database_errors(), self.db.session() as session:
            saved = session.scalar(update(RunAttempt).where(
                RunAttempt.id == self.task.attempt_id,
                RunAttempt.worker_id == self.task.worker_id,
                RunAttempt.status.in_(("running", "cancelling")),
            ).values(last_event_seq=self.seq).returning(RunAttempt.id))
            if saved is None:
                raise LLMPersistenceError("研究已中断，当前 Worker 不再拥有进度文件")
            notify(session, "dra_events", f"{self.task.run_id}:{self.seq}")
        self._committed_seq = self.seq

    def end(self):
        """末帧序号与终态由同一个数据库事务发布。"""
        with self._lock:
            self._append({"type": EventType.END.value})
            self._sealed = True
