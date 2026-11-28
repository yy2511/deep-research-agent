"""阶段 3-2：离线研究、跨进程控制与 PostgreSQL 通知。"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import timedelta
import json
import os
import signal
import subprocess
import sys
import threading
import time

import psycopg
import pytest

from dra import llm, research
from dra.api.services import auth, run_messages, task_queue
from dra.api.services.errors import Conflict, Unavailable
from dra.db_tables import RunAttempt, utcnow
from dra.runstore import RunStore
from dra.simple_research import SimpleConfig
from dra.worker.research_input import WorkerResearchInput
from dra.worker.event_writer import EventWriter
from dra.worker.lease import LeaseLost, WorkerLease
from dra.worker.service import ActiveRun, Worker, WorkerSettings
from test_budget_wrapup import _turn


def _enqueue(db, user, run_id, *, snapshot=True, now=None):
    config = SimpleConfig(max_llm_calls=4, max_tool_calls=5)
    return task_queue.enqueue_new_task(
        db, user.id, run_id, "面扫比较",
        config_snapshot=json.dumps({"resolved_config": config.model_dump(mode="json")}) if snapshot else None,
        now=now,
    )


def _attempt(db, task):
    with db.session() as session:
        return session.get(RunAttempt, task.attempt_id)


def _wait(check, timeout=12):
    stop = time.monotonic() + timeout
    while time.monotonic() < stop:
        if value := check():
            return value
        time.sleep(0.02)
    pytest.fail("等待 Worker 状态超时")


@pytest.fixture
def member(database):
    return auth.create_user(database, "worker@example.com", "correct horse battery", role="admin")


def test_worker_consumes_input_before_finishing_despite_cursor_disconnect(database, member, tmp_path, monkeypatch):
    store = RunStore(tmp_path / "runs")
    legacy = _enqueue(database, member, "web-reservation", snapshot=False)
    task = _enqueue(database, member, "worker-run")
    model_entered, release = threading.Event(), threading.Event()
    cursor_interrupted = threading.Event()
    calls = []
    engine = research.run_minimal_research

    original_flush = EventWriter._flush_locked

    def flush(writer):
        if "input:accepted:1" in writer._event_ids and not cursor_interrupted.is_set():
            cursor_interrupted.set()
            raise Unavailable("模拟事件落盘后游标提交短断")
        return original_flush(writer)

    monkeypatch.setattr(EventWriter, "_flush_locked", flush)

    def model(messages, **_):
        calls.append(messages)
        if len(calls) == 1:
            model_entered.set()
            assert release.wait(10)
            return _turn(("finish_research", {"draft": "旧答案"}))
        assert any("只查齿科" in m.get("content", "") for m in messages)
        return _turn(("finish_research", {"draft": "齿科材料暂缺，无法给出确定结论。"}))

    monkeypatch.setattr(research, "run_minimal_research", lambda *a, **k: engine(*a, **k, model_call=model))
    worker = Worker(database, store, WorkerSettings(heartbeat_interval=0.05))
    with ThreadPoolExecutor(max_workers=1) as pool:
        running = pool.submit(worker.run)
        try:
            assert model_entered.wait(10)
            started = _attempt(database, task)
            assert started.status == "running"
            _wait(lambda: _attempt(database, task).heartbeat_at > started.heartbeat_at)
            assert _attempt(database, legacy).status == "queued"
            assert store.mark_orphans() == 0

            accepted = run_messages.accept(database, task.run_id, "user-1", "只查齿科")
            assert accepted == run_messages.accept(database, task.run_id, "user-1", "只查齿科")
            with pytest.raises(Conflict, match="正文不同"):
                run_messages.accept(database, task.run_id, "user-1", "只查牙科")
            assert cursor_interrupted.wait(5)
            release.set()
            _wait(lambda: _attempt(database, task).status == "succeeded")
        finally:
            release.set()
            worker.request_stop()
        assert running.result(timeout=10)

    final = _attempt(database, task)
    assert len(calls) == 2
    assert (final.delivery_status, final.input_state, final.input_revision) == ("partial", "closed", 1)
    assert store.get_meta(task.run_id)["status"] == "partial"
    assert "齿科" in store.read_simple_result(task.run_id)["markdown"]
    rows = [json.loads(line) for line in store.read_events_text(task.run_id).splitlines()]
    assert [row["seq"] for row in rows] == list(range(final.last_event_seq + 1))
    assert {row["run_id"] for row in rows} == {task.run_id}
    assert rows[-1]["type"] == "end"
    inbox = [row for row in rows if row["type"] == "research_input"]
    assert [row["kind"] for row in inbox if row["kind"] in ("accepted", "included")] == ["accepted", "included"]
    assert run_messages.accept(database, task.run_id, "user-1", "只查齿科")["message"]["status"] == "included"
    with pytest.raises(Conflict, match="已结束"):
        run_messages.accept(database, task.run_id, "late", "太晚了")


def test_seal_first_rejects_new_message(database, member):
    task = _enqueue(database, member, "seal-first")
    claimed = task_queue.claim_next_task(database, "worker")
    inbox = WorkerResearchInput(WorkerLease(database, claimed), lambda *_a, **_k: None)
    assert inbox.seal(0)
    with pytest.raises(Conflict, match="收尾"):
        run_messages.accept(database, task.run_id, "late", "已经封口")
    assert _attempt(database, task).input_revision == 0


def test_begin_request_recovers_assigned_message_if_commit_reply_is_lost(database, member, monkeypatch):
    task = _enqueue(database, member, "commit-reply-lost")
    claimed = task_queue.claim_next_task(database, "worker")
    run_messages.accept(database, task.run_id, "user-1", "提交响应丢失后仍须投递")
    events = []
    inbox = WorkerResearchInput(WorkerLease(database, claimed), lambda event, **_: events.append(event))
    original_session = database.session
    lost_reply = False

    @contextmanager
    def disconnect_once():
        nonlocal lost_reply
        with original_session() as session:
            yield session
        if not lost_reply:
            lost_reply = True
            raise Unavailable("模拟事务提交成功但响应丢失")

    monkeypatch.setattr(database, "session", disconnect_once)
    messages, revision = inbox.begin_request("call-1")
    assert lost_reply and revision == 1
    assert [(row["text"], row["call_id"]) for row in messages] == [("提交响应丢失后仍须投递", "call-1")]
    assert [evt["kind"] for evt in events] == ["accepted", "included"]


def test_partial_input_event_write_keeps_cursor_on_last_complete_record(database, member, tmp_path, monkeypatch):
    task = _enqueue(database, member, "input-disk-error")
    claimed = task_queue.claim_next_task(database, "worker")
    store = RunStore(tmp_path / "runs")
    store.create_run("部分写入测试", None, {}, run_id=task.run_id)
    lease = WorkerLease(database, claimed)
    writer = EventWriter(lease, store)
    inbox = WorkerResearchInput(lease, writer.publish)
    inbox.announce()
    run_messages.accept(database, task.run_id, "user-1", "待落盘")

    def fail_mid_write(run_id, _event):
        with (store._dir(run_id) / "events.jsonl").open("a") as stream:
            stream.write('{"seq":')
        raise OSError("模拟磁盘写失败")

    monkeypatch.setattr(store, "append_event", fail_mid_write)
    with pytest.raises(llm.LLMPersistenceError, match="保存失败"):
        inbox.sync(1)
    with pytest.raises(llm.LLMPersistenceError, match="保存失败"):
        inbox.begin_request("call-1")
    assert not lease.abandoned.is_set()
    assert _attempt(database, task).last_event_seq == writer.seq == 0


def test_control_discards_lease_lost_during_inbox_sync(database, member, tmp_path, monkeypatch):
    store = RunStore(tmp_path / "runs")
    task = _enqueue(database, member, "lost-between-control-and-sync")
    worker = Worker(database, store, WorkerSettings())
    claimed = task_queue.claim_next_task(database, worker.id)
    run = ActiveRun(database, store, claimed)
    store.create_run("失联测试", None, {}, run_id=task.run_id)
    run.prepared.set()
    worker._active[task.run_id] = run
    run_messages.accept(database, task.run_id, "user-1", "未读消息")
    original_read = task_queue.read_worker_control

    def reap_after_read(*args):
        result = original_read(*args)
        assert result.alive
        assert task_queue.reap_interrupted(database, now=utcnow() + timedelta(minutes=2)) == [task.run_id]
        return result

    monkeypatch.setattr(task_queue, "read_worker_control", reap_after_read)
    worker._read_controls()
    assert run.lease.abandoned.is_set() and run.lease.cancel.is_set()
    assert not (store._dir(task.run_id) / "events.jsonl").exists()
    with pytest.raises(LeaseLost):
        run.lease.persist(lambda: pytest.fail("旧 Worker 仍在写交付"))


def test_reaper_fences_delivery_and_end_even_before_local_control_sync(database, member, tmp_path):
    store = RunStore(tmp_path / "runs")
    task = _enqueue(database, member, "lost-before-finish")
    worker = Worker(database, store, WorkerSettings())
    claimed = task_queue.claim_next_task(database, worker.id)
    run = ActiveRun(database, store, claimed)
    store.create_run("末帧测试", None, {}, run_id=task.run_id)
    run.inbox.close("finished")
    run.prepared.set()
    assert task_queue.reap_interrupted(database, now=utcnow() + timedelta(minutes=2)) == [task.run_id]
    assert not run.lease.abandoned.is_set()
    worker._settle(run, "done", None)
    assert _attempt(database, task).status == "interrupted"
    assert [json.loads(line)["type"] for line in store.read_events_text(task.run_id).splitlines()] == ["research_input"]


@pytest.mark.parametrize("boundary", ["before_request", "during_finish"])
def test_engine_observes_cancel_at_inbox_boundary_without_worker_poll(
        database, member, tmp_path, monkeypatch, boundary):
    store = RunStore(tmp_path / "runs")
    task = _enqueue(database, member, "cancel-at-model-boundary")
    worker = Worker(database, store, WorkerSettings())
    claimed = task_queue.claim_next_task(database, worker.id)
    run = ActiveRun(database, store, claimed)
    engine = research.run_minimal_research
    calls = []

    def model(*_a, **_k):
        calls.append(True)
        assert task_queue.cancel_task(database, task.run_id).status == "cancelling"
        return _turn(("finish_research", {"draft": "已取消"}))

    if boundary == "before_request":
        begin = run.inbox.begin_request

        def cancel_then_begin(*args, **kwargs):
            assert task_queue.cancel_task(database, task.run_id).status == "cancelling"
            return begin(*args, **kwargs)

        monkeypatch.setattr(run.inbox, "begin_request", cancel_then_begin)
    monkeypatch.setattr(research, "run_minimal_research", lambda *a, **k: engine(*a, **k, model_call=model))
    worker._execute_claimed(run)
    assert len(calls) == (1 if boundary == "during_finish" else 0)
    assert _attempt(database, task).status == "cancelled"
    assert "有新的用户消息到达" not in store.read_events_text(task.run_id)


def test_missing_control_record_and_legacy_message_limit(database, member):
    missing = task_queue.read_worker_control(database, "missing", "worker")
    assert not missing.alive
    task = _enqueue(database, member, "message-limit")
    task_queue.claim_next_task(database, "worker")
    for index in range(10):
        run_messages.accept(database, task.run_id, f"message-{index}", "字" * 6000)
    with pytest.raises(Conflict, match="60000"):
        run_messages.accept(database, task.run_id, "too-much", "字")


def test_cancel_waits_for_research_exit_and_drain_leaves_queue(database, member, tmp_path, monkeypatch):
    store = RunStore(tmp_path / "runs")
    first = _enqueue(database, member, "cancel-me")
    second = _enqueue(database, member, "queued")
    started, cancelled, release = threading.Event(), threading.Event(), threading.Event()
    engine = research.run_minimal_research

    def model(*_a, **_k):
        started.set()
        if llm.current_cancel_event().wait(10):
            cancelled.set()
        assert release.wait(10)
        return _turn(("finish_research", {"draft": "取消后不交稿"}))

    monkeypatch.setattr(research, "run_minimal_research", lambda *a, **k: engine(*a, **k, model_call=model))
    worker = Worker(database, store, WorkerSettings(concurrency=1, heartbeat_interval=0.05))
    with ThreadPoolExecutor(max_workers=1) as pool:
        running = pool.submit(worker.run)
        try:
            assert started.wait(10)
            run_messages.accept(database, first.run_id, "queued-message", "未送达的补充")
            assert task_queue.cancel_task(database, first.run_id).status == "cancelling"
            assert cancelled.wait(10)
            assert _attempt(database, first).status == "cancelling"
            assert _attempt(database, second).status == "queued"
            worker.request_stop()
        finally:
            release.set()
            worker.request_stop()
        assert running.result(timeout=10)

    assert _attempt(database, first).status == "cancelled"
    assert _attempt(database, second).status == "queued"
    assert run_messages.accept(database, first.run_id, "queued-message", "未送达的补充")["message"]["status"] == "undelivered"
    rows = [json.loads(line) for line in store.read_events_text(first.run_id).splitlines()]
    assert any(row.get("kind") == "closed" and row["messages"][0]["status"] == "undelivered" for row in rows)


def test_startup_reaps_stale_worker_only(database, member, tmp_path):
    store = RunStore(tmp_path / "runs")
    old = utcnow() - timedelta(minutes=2)
    web = _enqueue(database, member, "web", snapshot=False, now=old)
    task_queue.mark_running_in_process(database, web.run_id, now=old)
    task = _enqueue(database, member, "lost-worker", now=old)
    task_queue.claim_next_task(database, "dead-worker", now=old)
    store.create_run("保留已落盘材料", None, {}, run_id=task.run_id, identity={"worker_id": "dead-worker"})
    run_messages.accept(database, task.run_id, "u1", "失联前收到的补充")
    worker = Worker(database, store, WorkerSettings())
    with ThreadPoolExecutor(max_workers=1) as pool:
        running = pool.submit(worker.run)
        try:
            _wait(lambda: store.get_meta(task.run_id)["status"] == "interrupted")
        finally:
            worker.request_stop()
        assert running.result(timeout=10)
    assert _attempt(database, web).status == "running"
    assert _attempt(database, task).status == "interrupted"
    assert run_messages.accept(database, task.run_id, "u1", "失联前收到的补充")["message"]["status"] == "undelivered"


def test_worker_cli_stops_at_grace_deadline(database, member, tmp_path):
    task = _enqueue(database, member, "stuck-research")
    root = tmp_path / "worker-data"
    env = {
        **os.environ,
        "DRA_DATA_DIR": str(root),
        "DRA_WORKER_SHUTDOWN_GRACE_S": "0.15",
        "DRA_HEARTBEAT_INTERVAL_S": "0.05",
        "DRA_TEST_WORKER_DATABASE": database.engine.url.render_as_string(hide_password=False),
    }
    script = """
import os
from pathlib import Path
import runpy
import threading
from dra import research
from dra import execution_pool
from dra.db import Database
Database.from_env = classmethod(lambda cls: cls.from_url(os.environ["DRA_TEST_WORKER_DATABASE"], allow_sqlite=True))
def block(*args, checkpoint_dir, **kwargs):
    (Path(checkpoint_dir) / "stub-started").touch()
    threading.Event().wait()
research.run_minimal_research = block
def cleanup(root, *, wait_for_active):
    assert not wait_for_active
    (root / "cleanup-started").touch()
    threading.Event().wait()
execution_pool.shutdown_pools = cleanup
runpy.run_module("dra.worker", run_name="__main__")
"""
    with subprocess.Popen([sys.executable, "-c", script], env=env) as child:
        try:
            _wait(lambda: (root / "runs" / task.run_id / "stub-started").is_file(), timeout=20)
            child.send_signal(signal.SIGTERM)
            assert child.wait(timeout=10) == 0
            assert (root / "runs" / "cleanup-started").is_file()
        finally:
            if child.poll() is None:
                child.kill()
    assert _attempt(database, task).status == "running"
    _wait(lambda: utcnow() - _attempt(database, task).heartbeat_at > timedelta(seconds=0.05))
    worker = Worker(database, RunStore(root / "runs"), WorkerSettings(heartbeat_timeout=0.05))
    with ThreadPoolExecutor(max_workers=1) as pool:
        running = pool.submit(worker.run)
        try:
            _wait(lambda: _attempt(database, task).status == "interrupted")
        finally:
            worker.request_stop()
        assert running.result(timeout=10)


@pytest.mark.postgres
def test_postgres_commits_control_and_event_notifications(database, member, tmp_path):
    args, kwargs = database.engine.dialect.create_connect_args(database.engine.url)
    with psycopg.connect(*args, **kwargs, autocommit=True) as listener:
        listener.execute("LISTEN dra_tasks")
        listener.execute("LISTEN dra_events")

        def receive(channel, payload):
            notice, = listener.notifies(timeout=5, stop_after=1)
            assert (notice.channel, notice.payload) == (channel, payload)

        task = _enqueue(database, member, "notify-test")
        receive("dra_tasks", "queued")
        claimed = task_queue.claim_next_task(database, "worker")
        run_messages.accept(database, task.run_id, "msg", "同步消息")
        receive("dra_tasks", f"msg:{task.run_id}")

        store = RunStore(tmp_path / "runs")
        store.create_run("进度", None, {}, run_id=task.run_id)
        writer = EventWriter(WorkerLease(database, claimed), store)
        writer.publish({"type": "research_status"})
        assert _attempt(database, task).last_event_seq == -1
        writer.flush()
        receive("dra_events", f"{task.run_id}:0")
        assert _attempt(database, task).last_event_seq == 0
        assert json.loads(store.read_events_text(task.run_id))["seq"] == 0
        task_queue.cancel_task(database, task.run_id)
        receive("dra_tasks", f"cancel:{task.run_id}")
