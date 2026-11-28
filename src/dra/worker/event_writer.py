"""同一次执行由领单 Worker 编号和追加文件，再发布已完整写入的游标。"""
import logging
import threading
import time

from sqlalchemy import update

from dra.api.services.db_errors import database_errors
from dra.api.services.errors import Unavailable
from dra.db_tables import RunAttempt
from dra.events import EventType
from dra.queue_notifications import notify

log = logging.getLogger(__name__)


class EventWriter:
    def __init__(self, lease, store):
        self.lease = lease
        self.store = store
        self.task = lease.task
        self._lock = threading.Lock()
        self.seq = -1
        self._committed_seq = -1
        self._event_ids = set()
        self.stats_events = []
        self._sealed = False
        self._ended = False
        self._write_error = None

    def _append(self, event):
        self.lease.check()
        if self._write_error is not None:
            raise self._write_error
        event_id = event.get("event_id")
        if event_id and event_id in self._event_ids:
            return
        row = {"ts": time.time(), **event, "run_id": self.task.run_id, "seq": self.seq + 1}
        try:
            self.store.append_event(self.task.run_id, row)
        except OSError as exc:
            # 写入失败时末行可能不完整。游标停在之前成功写入的序号。
            self._write_error = exc
            raise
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
                try:
                    self._flush_locked()
                except Unavailable:
                    log.warning("研究 %s 事件已落盘，游标待数据库恢复后提交", self.task.run_id)

    def flush(self):
        with self._lock:
            if not self._sealed:
                self._flush_locked()

    def _flush_locked(self):
        self.lease.check()
        if self.seq == self._committed_seq:
            return
        with database_errors(), self.lease.db.session() as session:
            saved = session.scalar(update(RunAttempt).where(
                RunAttempt.id == self.task.attempt_id,
                RunAttempt.worker_id == self.task.worker_id,
                RunAttempt.status.in_(("running", "cancelling")),
            ).values(last_event_seq=self.seq).returning(RunAttempt.id))
            if saved is None:
                self.lease.abandon()
                self.lease.check()
            notify(session, "dra_events", f"{self.task.run_id}:{self.seq}")
        self._committed_seq = self.seq

    def seal(self):
        """停掉普通发布和游标推进，结算事务取得尝试行锁后再追加末帧。"""
        with self._lock:
            self._sealed = True

    def end(self, error):
        """seal() 后由结算事务调用，数据库重试时只保留一条末帧。"""
        if not self._ended:
            if error is not None:
                self._append({"type": EventType.ERROR.value, "message": error})
            self._append({"type": EventType.END.value})
            self._ended = True
