"""独立 Worker 入口。"""
import logging
import os
import signal
import threading

from dra import execution
from dra.db import Database, DatabaseConfigError, DatabaseNotReady
from dra.execution_pool import get_pool, shutdown_pools
from dra.paths import RUNS_DIR
from dra.runstore import RunStore
from dra.worker.service import Worker, WorkerSettings

_SHUTDOWN_CLEANUP_TIMEOUT = 3


def prepare_worker_execution(runs_root, log=None):
    config = execution.ExecutionConfig.from_env()
    if config.enabled:
        try:
            execution.reap_orphans(runs_root, config)
            get_pool(runs_root, config)
        except Exception:
            if log is not None:
                log.warning("执行工作区清理失败：已暂停新执行，普通研究仍可用")
    return config


def cleanup_worker_execution(runs_root, config: execution.ExecutionConfig, *, drained: bool, log=None) -> None:
    try:
        shutdown_pools(runs_root, wait_for_active=drained)
        if drained and config.enabled:
            execution.reap_orphans(runs_root, config)
    except Exception:
        if log is not None:
            log.warning("执行工作区清理未确认，将在下次启动重试")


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
    execution_config = prepare_worker_execution(store.root, log)
    worker = Worker(db, store, settings)

    def request_stop(_signum, _frame):
        worker.request_stop()

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)

    def cleanup():
        try:
            cleanup_worker_execution(store.root, execution_config, drained=drained, log=log)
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
