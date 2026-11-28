"""独立 Worker 入口。"""
import logging
import os
import signal

from dra.db import Database, DatabaseConfigError, DatabaseNotReady
from dra.execution_pool import shutdown_pools
from dra.paths import RUNS_DIR
from dra.runstore import RunStore
from dra.worker.service import Worker, WorkerSettings


def main() -> int:
    logging.basicConfig(level=logging.INFO)
    log = logging.getLogger(__name__)
    try:
        settings = WorkerSettings.from_env()
        db = Database.from_env()
    except (ValueError, DatabaseConfigError) as exc:
        log.error("Worker 无法启动：%s", exc)
        return 1
    store = RunStore(RUNS_DIR)
    worker = Worker(db, store, settings)

    def request_stop(_signum, _frame):
        worker.request_stop()

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)
    try:
        if not worker.run():
            log.warning("Worker 排空超时，剩余尝试由心跳巡检标为 interrupted")
            # 研究内的第三方库可能持有非 daemon 线程；到期必须结束本进程，停止续租。
            os._exit(0)
    except DatabaseNotReady as exc:
        log.error("Worker 无法启动：%s", exc)
        return 1
    finally:
        try:
            shutdown_pools(store.root)
        finally:
            db.dispose()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
