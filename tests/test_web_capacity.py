"""Web active-run 容量护栏：在创建 run 和付费调用前拒绝重复启动。"""

import asyncio
from unittest.mock import ANY, MagicMock

import pytest
from fastapi import HTTPException

from dra import runtime_config, web
from dra.runstore import RunStore
from dra.simple_research import SimpleConfig
from dra.api.routers import research as research_api
from dra.api.services import runs as run_service


def _active_handle(run_id: str = "active") -> run_service.RunHandle:
    handle = run_service.RunHandle(run_id)
    handle.busy = True
    return handle


def test_registry_rejects_over_capacity_before_persisting(tmp_path):
    store = RunStore(tmp_path)
    registry = run_service.RunRegistry(store, max_active_runs=1)
    registry.runs["active"] = _active_handle()

    with pytest.raises(run_service.ActiveRunLimitError, match="避免重复付费"):
        registry.start_simple_research("第二个问题", config=SimpleConfig())

    assert store.list_runs() == []


def test_finished_or_cancelled_handle_releases_capacity(tmp_path):
    registry = run_service.RunRegistry(RunStore(tmp_path), max_active_runs=1)
    handle = _active_handle()
    registry.runs[handle.run_id] = handle
    assert registry.active_count() == 1

    handle.busy = False
    assert registry.active_count() == 0


def test_registry_requires_positive_capacity(tmp_path):
    with pytest.raises(ValueError, match="max_active_runs"):
        run_service.RunRegistry(RunStore(tmp_path), max_active_runs=0)


def test_api_returns_429_when_guest_already_has_active_run(tmp_path, monkeypatch, database):
    from dra.api.services import auth, trial as trial_service
    from dra.api.services.auth import ExternalProfile, UserInfo
    from dra.db_tables import Conversation, ResearchTask, RunAttempt
    from sqlalchemy import func, select

    store = RunStore(tmp_path / "runs")
    trial_cfg = runtime_config.TrialSettings(provider="deepseek", model="deepseek-chat", per_user_daily_runs=3)
    settings = runtime_config._code_defaults().model_copy(update={"trial": trial_cfg})
    monkeypatch.setattr(runtime_config, "current", lambda: settings)

    login = auth.login_external(database, ExternalProfile(provider="github", subject="g1", login="g1"))
    guest_info = UserInfo(id=login.user.id, email=login.user.email, role="guest")

    first = asyncio.run(
        research_api.api_research(
            research_api.ResearchReq(query="第一个问题", mode="simple"),
            guest_info,
            store=store,
            registry=web.app.state.registry,
            db=database,
        )
    )
    assert first["status"] == "queued"

    with pytest.raises(HTTPException) as caught:
        asyncio.run(
            research_api.api_research(
                research_api.ResearchReq(query="第二个问题", mode="simple"),
                guest_info,
                store=store,
                registry=web.app.state.registry,
                db=database,
            )
        )

    assert caught.value.status_code == 429
    assert "排队或进行中" in caught.value.detail
    with database.session() as session:
        for table in (Conversation, ResearchTask, RunAttempt):
            assert session.scalar(select(func.count()).select_from(table)) == 1


def test_api_research_forwards_debug_full_io_flag(tmp_path, monkeypatch, database, logged_in_user):
    from dra.db_tables import ResearchTask
    from dra.research_run import ExecutionSnapshot
    from sqlalchemy import select

    store = RunStore(tmp_path / "runs")
    monkeypatch.setattr(runtime_config, "current", runtime_config._code_defaults)

    result = asyncio.run(research_api.api_research(research_api.ResearchReq(
        query="新问题", trace_full_llm_io=True,
        mode="simple",
    ), logged_in_user, store=store, registry=web.app.state.registry, db=database))

    assert result["status"] == "queued" and result["mode"] == "simple"
    with database.session() as session:
        task = session.scalar(select(ResearchTask).where(ResearchTask.id == result["task_id"]))
        snap = ExecutionSnapshot.model_validate_json(task.config_snapshot)
    assert snap.full_llm_io is True
    assert store.get_meta(result["run_id"])["config_summary"]["full_llm_io"] is True
