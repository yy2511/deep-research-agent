"""容器健康检查接口。"""
from __future__ import annotations

import asyncio
import tempfile

from fastapi import APIRouter, HTTPException

from dra.api.deps import DatabaseDep, RegistryDep, StoreDep
from dra.api.services import task_queue
from dra.api.services.event_hub import reaper
from dra.paths import DATA_DIR, PLANS_DIR, RUNS_DIR

router = APIRouter()


def _first_unwritable_data_dir() -> str | None:
    """真实写入并清理探针；只返回逻辑名称，不向响应暴露服务器路径。"""
    for name, directory in (
        ("data", DATA_DIR),
        ("runs", RUNS_DIR),
        ("plans", PLANS_DIR),
    ):
        try:
            with tempfile.NamedTemporaryFile(
                mode="w+b",
                prefix=".dra-health-",
                dir=directory,
            ) as probe:
                probe.write(b"ok")
                probe.flush()
        except OSError:
            return name
    return None


@router.get("/healthz")
async def healthz(*, store: StoreDep, registry: RegistryDep, db: DatabaseDep) -> dict:
    """容器内部健康检查：不读取配置，不调用模型、搜索或研究编排。"""
    failed_dir = await asyncio.to_thread(_first_unwritable_data_dir)
    if failed_dir is not None:
        raise HTTPException(
            status_code=503,
            detail=f"{failed_dir} data directory is not writable",
        )
    try:
        if db is None:
            raise RuntimeError("database not initialised")
        def _probe_db():
            db.ping()
            reaper.maybe_reap(db, store)
            return task_queue.queue_counts(db)

        counts = await asyncio.to_thread(_probe_db)
    except Exception:
        raise HTTPException(status_code=503, detail="database is unavailable") from None
    return {
        "status": "ok",
        "queued_runs": counts["queued_runs"],
        "active_runs": counts["active_runs"] + registry.active_count(),
        "max_active_runs": registry.max_active_runs,
    }
