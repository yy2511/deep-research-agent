"""活跃尝试的数据库所有权与进程内停止信号。"""
import logging
import threading

from dra.api.services import quotas, task_queue
from dra.api.services.db_errors import database_errors
from dra.api.services.errors import Unavailable
from dra.llm import LLMPersistenceError

log = logging.getLogger(__name__)
RETRY_INTERVAL = 0.5


class LeaseLost(LLMPersistenceError):
    """Worker 已失去写入这次尝试的资格。"""


class WorkerLease:
    def __init__(self, db, task):
        self.db = db
        self.task = task
        self.cancel = threading.Event()
        self.abandoned = threading.Event()

    def abandon(self):
        self.abandoned.set()
        self.cancel.set()

    def check(self):
        if self.abandoned.is_set():
            raise LeaseLost("研究已中断，当前 Worker 不再拥有该尝试")

    def transact(self, operation, *, retry=True):
        while True:
            self.check()
            try:
                with database_errors(), self.db.session() as session:
                    quotas.begin_write(session)
                    attempt = task_queue.lock_worker_attempt(session, self.task)
                    if attempt is None:
                        self.abandon()
                    self.check()
                    if attempt.status == "cancelling":
                        self.cancel.set()
                    return operation(session, attempt)
            except Unavailable:
                if not retry:
                    raise
                log.warning("研究 %s 暂时无法访问数据库，稍后重试", self.task.run_id)
                self.abandoned.wait(RETRY_INTERVAL)

    def persist(self, write):
        self.transact(lambda _session, _attempt: write())
