"""独立 Worker 入口。"""
import logging
import os
import signal
import threading

from dra.db import Database, DatabaseConfigError, DatabaseNotReady
from dra.execution_pool import shutdown_pools
from dra.paths import RUNS_DIR
from dra.runstore import RunStore
from dra.worker.service import Worker, WorkerSettings

_SHUTDOWN_CLEANUP_TIMEOUT = 3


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

    def cleanup():
        try:
            shutdown_pools(store.root, wait_for_active=drained)
        finally:
            db.dispose()

    drained = True
    try:
        drained = worker.run()
    except DatabaseNotReady as exc:
        log.error("Worker 无法启动：%s", exc)
        return 1
    finally:
        if drained:
            cleanup()
    if not drained:
        log.warning("Worker 排空超时，剩余尝试由心跳巡检标为 interrupted")
        thread = threading.Thread(target=cleanup, name="dra-worker-cleanup", daemon=True)
        thread.start()
        thread.join(timeout=_SHUTDOWN_CLEANUP_TIMEOUT)
        # 第三方非 daemon 线程或卡住的沙箱清理不能延长进程退出。
        os._exit(0)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
