"""阶段 3-3：API 纯入队切流、/retry 重新执行与跨进程 EventHub SSE 验收测试（#88）。"""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import json
import threading
import time

from fastapi.testclient import TestClient
import pytest

from dra import research, runtime_config, web
from dra.api.deps import SESSION_COOKIE
from dra.api.services import auth, quotas, task_queue
from dra.api.services.auth import ExternalProfile
from dra.api.services.event_hub import EventHub, ReapThrottle
from dra.db_tables import DailyCounter, RunAttempt, UserQuotaPolicy, utcnow
from dra.runstore import PlanAttemptStore, RunStore
from dra.worker.service import Worker, WorkerSettings
from sqlalchemy import select
from test_budget_wrapup import QUERY, Script, _FINISH_SEQUENCE, _doc, _turn

pytestmark = pytest.mark.real_auth

PASSWORD = "correct horse battery"


def _parse_sse(raw_lines) -> list[tuple[str | None, dict]]:
    """解析 SSE 帧列表，返回 ``[(event_id_header, data_dict), ...]``。"""
    frames: list[tuple[str | None, dict]] = []
    current_id: str | None = None
    current_data: str | None = None
    for line in raw_lines:
        if line.startswith("id: "):
            current_id = line[4:].strip()
        elif line.startswith("data: "):
            current_data = line[6:]
        elif line.strip() == "":
            if current_data is not None:
                obj = json.loads(current_data)
                frames.append((current_id, obj))
                current_id = None
                current_data = None
                if obj.get("type") == "end":
                    break
    return frames


def _live_asgi_sse(path: str, token: str, *, on_frame) -> list[tuple[str | None, dict]]:
    """直连 ASGI 实时逐帧消费 StreamingResponse（不缓冲整段 body），on_frame 返回 True 时模拟客户端断流。"""
    collected: list[tuple[str | None, dict]] = []

    async def _run() -> None:
        msg_q: asyncio.Queue[dict] = asyncio.Queue()
        disconnect = asyncio.Event()
        raw_path, _, query_string = path.partition("?")
        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": raw_path,
            "raw_path": raw_path.encode("utf-8"),
            "query_string": query_string.encode("utf-8"),
            "headers": [
                (b"host", b"testserver"),
                (b"cookie", f"{SESSION_COOKIE}={token}".encode("utf-8")),
            ],
            "client": ("127.0.0.1", 50000),
            "server": ("testserver", 80),
        }
        sent_request = False

        async def receive() -> dict:
            nonlocal sent_request
            if not sent_request:
                sent_request = True
                return {"type": "http.request", "body": b"", "more_body": False}
            await disconnect.wait()
            return {"type": "http.disconnect"}

        async def send(message: dict) -> None:
            await msg_q.put(message)

        app_task = asyncio.create_task(web.app(scope, receive, send))
        buf = ""
        try:
            while True:
                msg = await asyncio.wait_for(msg_q.get(), timeout=10.0)
                if msg["type"] == "http.response.start":
                    assert msg["status"] == 200
                elif msg["type"] == "http.response.body":
                    buf += msg.get("body", b"").decode("utf-8")
                    while "\n\n" in buf:
                        block, buf = buf.split("\n\n", 1)
                        fid: str | None = None
                        fdata: str | None = None
                        for line in block.splitlines():
                            if line.startswith("id: "):
                                fid = line[4:].strip()
                            elif line.startswith("data: "):
                                fdata = line[6:]
                        if fdata is not None:
                            evt = json.loads(fdata)
                            collected.append((fid, evt))
                            if on_frame(fid, evt):
                                disconnect.set()
                                await asyncio.wait_for(app_task, timeout=5.0)
                                return
                    if not msg.get("more_body", False):
                        break
        finally:
            disconnect.set()
            if not app_task.done():
                await asyncio.wait_for(app_task, timeout=5.0)

    asyncio.run(_run())
    return collected


@pytest.fixture
def stage3_env(tmp_path, monkeypatch, database):
    store = RunStore(tmp_path / "runs")
    hub = EventHub()
    monkeypatch.setattr(web.app.state, "store", store)
    monkeypatch.setattr(web.app.state, "plan_store", PlanAttemptStore(tmp_path / "plans"))
    monkeypatch.setattr(web.app.state, "event_hub", hub)

    trial_cfg = runtime_config.TrialSettings(
        provider="deepseek",
        model="deepseek-chat",
        per_user_daily_runs=3,
        global_daily_runs=10,
        max_concurrent_guest_runs=1,
    )
    settings = runtime_config._code_defaults().model_copy(update={"trial": trial_cfg})
    monkeypatch.setattr(runtime_config, "current", lambda: settings)

    def set_quota(user_id: int, daily_runs: int):
        with database.session() as session:
            row = session.get(UserQuotaPolicy, user_id)
            if row is None:
                row = UserQuotaPolicy(user_id=user_id, mode="limited")
                session.add(row)
            row.mode = "limited"
            row.daily_runs_limit = daily_runs
            row.daily_briefs_limit = 10
            row.version = (row.version or 0) + 1

    def make_member(email: str, *, role: str = "user", daily_runs: int | None = None):
        user = auth.create_user(database, email, PASSWORD, role=role)
        if role == "user" and daily_runs is not None:
            set_quota(user.id, daily_runs)
        token = auth.login(database, email, PASSWORD).token
        client = TestClient(web.app, cookies={SESSION_COOKIE: token})
        client._session_token = token
        return user, client

    def make_guest(login_name: str):
        res = auth.login_external(
            database, ExternalProfile(provider="github", subject=login_name, login=login_name)
        )
        client = TestClient(web.app, cookies={SESSION_COOKIE: res.token})
        client._session_token = res.token
        return res.user, client

    return {
        "db": database,
        "store": store,
        "hub": hub,
        "set_quota": set_quota,
        "make_member": make_member,
        "make_guest": make_guest,
    }


def _counter(db, scope: str) -> int:
    with db.session() as session:
        return sum(
            session.scalars(select(DailyCounter.count).where(DailyCounter.scope == scope, DailyCounter.kind == quotas.RUN))
        )


def test_api_enqueues_without_in_process_execution_and_queued_cancel_refunds(stage3_env):
    db, store = stage3_env["db"], stage3_env["store"]
    user, client = stage3_env["make_member"]("alice@example.com", daily_runs=2)
    guest, guest_client = stage3_env["make_guest"]("guest-1")

    with client:
        # 连续提交 2 个研究：即便没有启动 Worker，也都成功入队返回 202，不再报 429 满员。
        r1 = client.post("/api/research", json={"query": "第一个排队问题", "mode": "simple", "idempotency_key": "k1"})
        r2 = client.post("/api/research", json={"query": "第二个排队问题", "mode": "simple", "idempotency_key": "k2"})
        assert r1.status_code == 202 and r2.status_code == 202
        b1, b2 = r1.json(), r2.json()
        assert b1["status"] == b2["status"] == "queued"
        assert b1["task_id"] > 0 and b2["task_id"] > b1["task_id"]
        assert web.app.state.registry.active_count() == 0
        assert _counter(db, f"user:{user.id}") == 2

        # 排队期发补充消息明确返回 409。
        msg_resp = client.post(
            f"/api/research/{b1['run_id']}/messages",
            json={"message_id": "m1", "text": "排队期不能发"},
        )
        assert msg_resp.status_code == 409 and "排队" in msg_resp.json()["detail"]

        # /healthz 如实反映 queued_runs。
        health = client.get("/healthz").json()
        assert health["queued_runs"] == 2 and health["active_runs"] == 0

        # 访客允许入队 1 条，未结束前发第 2 条返回 429。
        g1 = guest_client.post("/api/research", json={"query": "访客问题1", "mode": "simple"})
        assert g1.status_code == 202
        g2 = guest_client.post("/api/research", json={"query": "访客问题2", "mode": "simple"})
        assert g2.status_code == 429 and "排队或进行中" in g2.json()["detail"]

        # 在 queued 期取消：立即变为 cancelled，原路退回当日次数，SSE 流收到 cancelled + end 收束。
        cancel_resp = client.post(f"/api/research/{b1['run_id']}/cancel")
        assert cancel_resp.status_code == 200 and cancel_resp.json() == {"status": "cancelled"}
        assert _counter(db, f"user:{user.id}") == 1
        assert store.get_meta(b1["run_id"])["status"] == "cancelled"
        assert client.get(f"/api/runs/{b1['run_id']}").json()["meta"]["status"] == "cancelled"

        with client.stream("GET", f"/api/research/{b1['run_id']}/stream") as stream_resp:
            frames = _parse_sse(stream_resp.iter_lines())
        assert [f[1]["type"] for f in frames] == ["cancelled", "end"]


def test_sse_queued_to_running_resume_across_api_restart_and_pool_release(stage3_env, monkeypatch):
    db, store = stage3_env["db"], stage3_env["store"]
    _, client = stage3_env["make_member"]("streamer@example.com", role="admin")

    first_turn_entered = threading.Event()
    allow_finish = threading.Event()
    original = research.run_minimal_research

    def controlled_run(query, requirements=None, **kwargs):
        calls = 0

        def model_call(messages, **kw):
            nonlocal calls
            calls += 1
            if calls == 1:
                first_turn_entered.set()
                assert allow_finish.wait(10)
                return _turn(("search_sources", {"query": "sse resume"}))
            if calls == 2:
                return _turn(("read_source", {"source_ref": "s1"}))
            if calls == 3:
                return _turn(("save_evidence", {"cards": [{"claim": "支持续传", "source_ref": "s1", "excerpt_no": 1}]}))
            return _turn(("finish_research", {"draft": "跨进程续传验证通过 [c1]。"}))

        return original(
            query,
            requirements,
            model_call=model_call,
            search_fn=lambda _q: [_doc()],
            **kwargs,
        )

    monkeypatch.setattr(research, "run_minimal_research", controlled_run)

    with client:
        enq = client.post("/api/research", json={"query": QUERY, "mode": "simple"}).json()
        run_id = enq["run_id"]

        # Worker 启动前连接 SSE：先收到 queued 合成帧，且挂起等待期间不占用连接池。
        early_frames: list[tuple[str | None, dict]] = []
        saw_queued = threading.Event()
        checked_out_during_wait: list[int] = []

        def watch_first_part():
            def on_frame(fid: str | None, evt: dict) -> bool:
                early_frames.append((fid, evt))
                if evt.get("phase") == "queued":
                    saw_queued.set()
                    return False
                return isinstance(evt.get("seq"), int) and evt["seq"] >= 1

            _live_asgi_sse(f"/api/research/{run_id}/stream", client._session_token, on_frame=on_frame)

        worker = Worker(db, store, WorkerSettings(concurrency=1, heartbeat_interval=0.05))
        with ThreadPoolExecutor(max_workers=2) as pool:
            sse_future = pool.submit(watch_first_part)
            assert saw_queued.wait(5)
            time.sleep(0.02)
            checked_out_during_wait.append(db.engine.pool.checkedout())
            assert checked_out_during_wait == [0]

            worker_future = pool.submit(worker.run)
            try:
                assert first_turn_entered.wait(10)
                sse_future.result(timeout=10)
                last_seen_seq = max(evt["seq"] for _, evt in early_frames if isinstance(evt.get("seq"), int))
                assert last_seen_seq >= 1

                # 模拟 API 实例重启：关闭原 EventHub 并挂上全新 EventHub，Worker 全程不中断。
                web.app.state.event_hub.stop()
                fresh_hub = EventHub()
                fresh_hub.start(db)
                monkeypatch.setattr(web.app.state, "event_hub", fresh_hub)

                allow_finish.set()
                with client.stream(
                    "GET",
                    f"/api/research/{run_id}/stream?after_seq=0",
                    headers={"Last-Event-ID": str(last_seen_seq)},
                ) as resumed_resp:
                    resumed_frames = _parse_sse(resumed_resp.iter_lines())
            finally:
                allow_finish.set()
                worker.request_stop()
                fresh_hub_ref = getattr(web.app.state, "event_hub", None)
                if fresh_hub_ref is not None:
                    fresh_hub_ref.stop()
            assert worker_future.result(timeout=10)

        persisted = [
            json.loads(line)
            for line in client.get(f"/api/runs/{run_id}/events").text.splitlines()
            if line.strip()
        ]
        resumed_seqs = [evt["seq"] for _, evt in resumed_frames if "seq" in evt]
        assert resumed_seqs[0] == last_seen_seq + 1
        assert list(range(last_seen_seq + 1)) + resumed_seqs == [e["seq"] for e in persisted]
        # 所有带 seq 的帧都附带了匹配的 SSE id 头。
        assert all(fid == str(evt["seq"]) for fid, evt in resumed_frames if "seq" in evt)
        assert resumed_frames[-1][1]["type"] == "end"


def test_interrupted_detection_sse_synthesis_and_retry_quota_chain(stage3_env, monkeypatch):
    db, store = stage3_env["db"], stage3_env["store"]
    user, client = stage3_env["make_member"]("retry-user@example.com", daily_runs=1)

    with client:
        # 1. 提交首问（消耗唯一 1 次今日额度）。
        first = client.post("/api/research", json={"query": "需要重试的问题", "mode": "simple"}).json()
        r1 = first["run_id"]
        assert _counter(db, f"user:{user.id}") == 1

        # 模拟 Worker 领取并保存了 1 张证据卡和 1 条进度事件后进程猝死（心跳超时）。
        old_ts = utcnow() - timedelta(seconds=120)
        claimed1 = task_queue.claim_next_task(db, "crashed-worker-1", require_snapshot=True, now=old_ts)
        assert claimed1 is not None and claimed1.run_id == r1
        meta1 = store.get_meta(r1)
        meta1.update(status="running", worker_id="crashed-worker-1")
        store._write_meta(r1, meta1)
        (store._dir(r1) / "run.json").write_text(
            json.dumps({"cards": [{"card_id": "c1", "claim": "中断前已存的卡片"}], "sources": []}),
            encoding="utf-8",
        )
        store.append_event(r1, {"seq": 0, "type": "research_status", "mode": "simple", "phase": "starting", "run_id": r1, "ts": 1.0})
        with db.session() as session:
            attempt1 = session.get(RunAttempt, claimed1.attempt_id)
            attempt1.last_event_seq = 0

        # 2. 即使没有任何存活 Worker，访问 SSE / 详情也会触发幂等回收并合成 interrupted + end 收束帧。
        with client.stream("GET", f"/api/research/{r1}/stream") as stream_resp:
            frames = _parse_sse(stream_resp.iter_lines())
        assert [f[1]["type"] for f in frames] == ["research_status", "error", "end"]
        assert frames[1][1]["code"] == "interrupted"

        detail1 = client.get(f"/api/runs/{r1}").json()
        assert detail1["meta"]["status"] == "interrupted"
        assert detail1["meta"]["can_retry"] is True
        assert detail1["meta"]["free_retry_available"] is True
        assert client.get(f"/api/runs/{r1}/materials").json()["cards"][0]["card_id"] == "c1"

        # 3. 首次对 interrupted 点“重新执行”：即便今日额度已用尽（1/1），首次重试免费放行！
        retry1 = client.post(f"/api/research/{r1}/retry", json={"idempotency_key": "retry-1"})
        assert retry1.status_code == 202, retry1.text
        b_retry1 = retry1.json()
        r2 = b_retry1["run_id"]
        assert (b_retry1["retry_of_run_id"], b_retry1["attempt_no"], b_retry1["quota_charged"]) == (r1, 2, False)
        assert _counter(db, f"user:{user.id}") == 1

        # 同一幂等键重发返回同一新尝试；旧尝试 r1 不再允许重复 retry。
        assert client.post(f"/api/research/{r1}/retry", json={"idempotency_key": "retry-1"}).json()["run_id"] == r2
        assert client.post(f"/api/research/{r1}/retry", json={"idempotency_key": "retry-other"}).status_code == 409

        # 对话主链展示最新 current_run_id (r2)，而详情附带完整 attempts 列表，旧 r1 证据卡仍可查看。
        convs = client.get("/api/conversations").json()
        assert len(convs) == 1 and convs[0]["latest_run_id"] == r2 and convs[0]["turn_count"] == 1
        conv_detail = client.get(f"/api/conversations/{r1}").json()
        assert [t["run_id"] for t in conv_detail["turns"]] == [r2]

        detail2 = client.get(f"/api/runs/{r2}").json()
        assert [(a["run_id"], a["attempt_no"], a["is_current"]) for a in detail2["attempts"]] == [
            (r1, 1, False),
            (r2, 2, True),
        ]
        assert client.get(f"/api/runs/{r1}/materials").json()["cards"][0]["card_id"] == "c1"

        # 4. 若第 2 次尝试再次 interrupted，免费机会已用完，再次重试需扣额度（当前额度已满返 429）。
        claimed2 = task_queue.claim_next_task(db, "crashed-worker-2", require_snapshot=True, now=old_ts)
        assert claimed2 is not None and claimed2.run_id == r2
        ReapThrottle(min_interval_s=0).maybe_reap(db, store, force=True)
        detail2_after = client.get(f"/api/runs/{r2}").json()
        assert detail2_after["meta"]["status"] == "interrupted"
        assert detail2_after["meta"]["can_retry"] is True
        assert detail2_after["meta"]["free_retry_available"] is False

        retry2_blocked = client.post(f"/api/research/{r2}/retry", json={"idempotency_key": "retry-2"})
        assert retry2_blocked.status_code == 429

        # 管理员提额到每日 2 次后，第 2 次重试扣减 1 次额度并由真实 Worker 跑通交付。
        stage3_env["set_quota"](user.id, 2)
        retry2 = client.post(f"/api/research/{r2}/retry", json={"idempotency_key": "retry-2"})
        assert retry2.status_code == 202 and retry2.json()["quota_charged"] is True
        r3 = retry2.json()["run_id"]
        assert _counter(db, f"user:{user.id}") == 2

        original = research.run_minimal_research
        script = Script(_FINISH_SEQUENCE)
        monkeypatch.setattr(
            research,
            "run_minimal_research",
            lambda *a, **k: original(*a, **k, model_call=script, search_fn=lambda _q: [_doc()], ref_resolver=script),
        )
        worker = Worker(db, store, WorkerSettings(concurrency=1, heartbeat_interval=0.05))
        with ThreadPoolExecutor(max_workers=1) as pool:
            fut = pool.submit(worker.run)
            try:
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline:
                    d3 = client.get(f"/api/runs/{r3}").json()
                    if d3["meta"]["status"] == "done":
                        break
                    time.sleep(0.05)
                else:
                    pytest.fail("重试任务未在 10 秒内由 Worker 完成")
            finally:
                worker.request_stop()
            assert fut.result(timeout=10)

        final_d3 = client.get(f"/api/runs/{r3}").json()
        assert final_d3["meta"]["status"] == "done"
        assert final_d3["meta"]["platform_status"] == "succeeded"
        assert len(final_d3["attempts"]) == 3


@pytest.mark.postgres
def test_postgres_event_hub_wakes_sse_stream_immediately_without_polling(stage3_env, monkeypatch):
    """PostgreSQL 下将轮询兜底调大到 30 秒，验证真实 LISTEN/NOTIFY 在百毫秒内推送增量事件。"""
    from dra.worker.event_writer import EventWriter
    from dra.worker.lease import WorkerLease

    db, store, hub = stage3_env["db"], stage3_env["store"], stage3_env["hub"]
    _, client = stage3_env["make_member"]("pg-sse@example.com", role="admin")

    with client:
        assert hub.listening
        monkeypatch.setattr(hub, "poll_interval", lambda: 30.0)
        enq = client.post("/api/research", json={"query": "PG 通知实时推送", "mode": "simple"}).json()
        run_id = enq["run_id"]
        claimed = task_queue.claim_next_task(db, "pg-worker", require_snapshot=True)
        assert claimed is not None

        lease = WorkerLease(db, claimed)
        writer = EventWriter(lease, store)

        def persist_done() -> int:
            writer.end(None)
            store.finalize(run_id, "done", {})
            return writer.seq

        def push_events():
            time.sleep(0.1)
            writer.publish({"type": "research_status", "mode": "simple", "phase": "starting"}, durable=True)
            time.sleep(0.05)
            writer.seal()
            task_queue.complete_attempt(
                db,
                run_id,
                outcome="succeeded",
                delivery_status="done",
                worker_id="pg-worker",
                persist_result=persist_done,
            )

        started = time.monotonic()
        with ThreadPoolExecutor(max_workers=1) as pool:
            pusher = pool.submit(push_events)
            with client.stream("GET", f"/api/research/{run_id}/stream") as resp:
                frames = _parse_sse(resp.iter_lines())
            pusher.result(timeout=5)
        elapsed = time.monotonic() - started
        assert elapsed < 3.0, f"应当由 PG LISTEN/NOTIFY 毫秒级唤醒而非等待 30s 轮询（实际耗时 {elapsed:.2f}s）"
        assert [f[1]["type"] for f in frames] == ["research_status", "end"]
