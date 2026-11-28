"""研究运行管理：内存运行注册表、名额控制、后台研究线程与收尾，以及发起、追问、发消息、取消、订阅进度这些业务操作。

不依赖 FastAPI：报错用 ``dra.api.services.errors`` 里的类型，由接口层翻译成 HTTP 状态码。
"""
from __future__ import annotations

import asyncio
import contextvars
import functools
import json
import os
import threading
import time as _time
import unicodedata

from pydantic import ValidationError

from dra import events, llm, mcp_client
from dra.api.services.errors import CapacityFull, Conflict, InvalidRequest, NotFound, Unavailable
from dra.api.services import event_hub as event_hub_service
from dra.api.services import quotas, run_messages, run_records, run_views, task_queue
from dra.api.services import trial as trial_service
from dra.api.services.ids import RUN_ID_RE as _RUN_ID_RE
from dra.api.services.planning import _strip_plan_trace
from dra.api.services.skills import skill_bundle as resolve_skill_bundle
from dra.events import EventType
from dra.library import LibraryError, get_library, library_at, user_library_root
from dra.research_brief import ResearchBrief, render_brief_context
from dra.research_input import ResearchInput
from dra.research_run import (
    ExecutionSnapshot,
    execute_simple,
    prepare_queued_run,
    prepare_simple_run,
    publish_simple_start,
    save_simple_delivery,
    simple_stats,
)
from dra.db import Database
from dra.runstore import RunStore, new_run_id
from dra.site_filter import normalize_blocked_sites


def _positive_env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, str(default))
    try:
        value = int(raw)
    except ValueError as exc:
        raise RuntimeError(f"{name} 必须是正整数，当前为 {raw!r}") from exc
    if value < 1:
        raise RuntimeError(f"{name} 必须是正整数，当前为 {raw!r}")
    return value


_MAX_ACTIVE_RUNS = _positive_env_int("DRA_MAX_ACTIVE_RUNS", 1)


class RunHandle:
    def __init__(self, run_id: str):
        self.run_id = run_id
        self.buffer: list[dict] = []
        self.subscribers: set[asyncio.Queue] = set()
        self.task: asyncio.Task | None = None
        self.done = False
        self.lock = threading.Lock()
        # simple 路径专用：取消用共享 Event 传给研究入口；后台线程真正退出前
        # ``busy`` 保持 True，名额因此不会提前释放（旧行为是 task.cancel 后立即释放）。
        self.cancel_event: threading.Event | None = None
        self.busy = False
        # 完成回调可能早于本任务的 finally 排期执行，所以终态必须随本任务结束立刻可见。
        self.simple_status: str | None = None
        self.simple_error: str | None = None
        self.user_input: ResearchInput | None = None
        self.db: Database | None = None
        # 试用并发上限用（#49）：谁的研究、是不是访客。
        self.user_id: int | None = None
        self.guest = False


class ActiveRunLimitError(CapacityFull, RuntimeError):
    """全站 active run 已达上限；必须在创建 run 和付费调用前拒绝。"""


def _admission(method):
    """同一服务进程的建轮、重试与名额检查共享临界区。"""
    from functools import wraps
    @wraps(method)
    def locked(self, *args, **kwargs):
        with self.admission_lock:
            return method(self, *args, **kwargs)
    return locked


class RunRegistry:
    """内存 run 注册表 + 事件桥：总线 sink（子代理线程会调）→ seq 编号 → buffer/落盘/订阅队列。

    线程模型：publish 可能从任意线程进（events.emit 在 to_thread 里发），
    所以 buffer 用锁、跨线程唤醒订阅者用 loop.call_soon_threadsafe——
    这是「后台线程世界」与「asyncio SSE 世界」之间唯一的桥。
    """

    def __init__(self, store: RunStore, *, max_active_runs: int = _MAX_ACTIVE_RUNS):
        if max_active_runs < 1:
            raise ValueError("max_active_runs 必须 >= 1")
        self.store = store
        self.max_active_runs = max_active_runs
        self.runs: dict[str, RunHandle] = {}
        self.admission_lock = threading.RLock()
        # simple 路径的收尾任务：后台线程退出后释放名额/发 end。持有引用避免被 GC。
        self.loop: asyncio.AbstractEventLoop | None = None   # lifespan 里捕获

    def active_count(self) -> int:
        """以真实研究线程退出为准，取消请求不能提前释放名额。"""
        return sum(handle.busy for handle in self.runs.values())

    def publish(self, run_id: str, evt: dict, *, durable=False) -> None:
        h = self.runs.get(run_id)
        if h is None:
            return
        evt = dict(evt)
        evt.setdefault("ts", _time.time())
        with h.lock:
            if evt.get("event_id") and any(e.get("event_id") == evt["event_id"] for e in h.buffer):
                return
            evt["seq"] = len(h.buffer)
            subs = list(h.subscribers)
            # 落盘必须在锁内、紧跟 seq 赋值——子代理跑在 asyncio.to_thread 派生的真实
            # OS 线程里并发 emit，锁外写文件曾让落盘顺序跟 seq 顺序脱钩（相邻 seq 对调），
            # reduce() 的 seq 去重会把后到的"seq 更小"事件当重复丢弃，回放历史 run 静默
            # 少事件。
            try:
                self.store.append_event(run_id, evt)
            except Exception:  # noqa: BLE001 — 普通观测允许失败，控制事件必须传播
                if durable:
                    raise
            h.buffer.append(evt)
            # 编号、保存、排入 SSE 必须保持同一顺序。若解锁后才推送，另一条
            # 线程会先推 seq+1，客户端去重随后把这条用户消息当旧事件丢掉。
            if self.loop is not None:
                for q in subs:
                    self.loop.call_soon_threadsafe(q.put_nowait, evt)


    @_admission
    def start_simple_research(
        self,
        query: str,
        *,
        config,
        requirements=None,
        brief=None,
        full_llm_io: bool = False,
        followup_context: dict | None = None,
        run_id: str | None = None,
        user_id: int | None = None,
        guest_limit: int | None = None,
    ) -> str:
        """单 Lead 最小闭环：确认后的问题 → 取证 → 作答 → 核查与预算内有界修订。

        ``guest_limit``（访客，#49）：全部访客同时进行的研究上限；同一访客同时只能有 1 个。

        名额在创建 run 之前就检查并在整个后台执行期间持有；取消只置位共享 Event，
        不强杀线程，也不提前释放名额。

        ``requirements`` 来自开跑前确认的 brief（未带时由内核退化为"整问即一条要求"）；
        ``brief`` 有两处用处：把"这次开跑前确认了什么"写进 run 的 meta（事后可回溯），
        以及把目标 / 初步路线 / 未确认前提渲染成任务背景交给研究内核——不然用户确认过的东西
        研究时根本看不到，等于白问。
        """
        active = self.active_count()
        if active >= self.max_active_runs:
            raise ActiveRunLimitError(
                f"当前已有 {active} 个研究运行中；为避免重复付费，同时最多允许 "
                f"{self.max_active_runs} 个。请等待完成或先取消现有研究。"
            )
        if guest_limit is not None:
            # 与上面的全站名额在同一把锁里检查（_admission），两个访客同时启动不会都通过。
            busy = [h for h in self.runs.values() if h.busy and h.guest]
            if any(h.user_id == user_id for h in busy):
                raise ActiveRunLimitError("你已经有一个研究在进行中，请等它结束后再问。")
            if len(busy) >= guest_limit:
                raise ActiveRunLimitError("现在使用的人较多，请稍后再试。")
            if config.source_mode != "web" or config.mcp_servers or config.execution.enabled or config.browser.enabled:
                raise InvalidRequest("试用账号只能用网页搜索")
        run_id = prepare_simple_run(
            self.store, query, config, requirements=requirements, brief=brief,
            full_llm_io=full_llm_io, followup_context=followup_context, run_id=run_id, user_id=user_id,
        )
        h = RunHandle(run_id)
        h.cancel_event = threading.Event()
        h.user_id, h.guest = user_id, guest_limit is not None
        h.busy = True
        self.runs[run_id] = h
        h.user_input = ResearchInput(run_id, lambda event: self.publish(run_id, event, durable=True),
                                     stopped=lambda: h.done or bool(h.cancel_event and h.cancel_event.is_set()))
        sub = events.subscribe(lambda e: self.publish(run_id, e), run_id=run_id)
        job = self._run_simple(
                run_id,
                query,
                config,
                sub,
                requirements=requirements,
                brief_context=render_brief_context(brief) if brief is not None else None,
                # 开跑前确认的那份路线就是运行期列表的初始值——两处共用一个形状，不另起播种逻辑。
                initial_route=(
                    [item.model_dump(mode="json") for item in brief.route]
                    if brief is not None
                    else None
                ),
                full_llm_io=full_llm_io,
            )
        try:
            h.task = asyncio.get_running_loop().create_task(job)
        except Exception:
            job.close()
            events.unsubscribe(sub)
            h.busy = False
            h.done = True
            self.store.finalize(run_id, "failed", None)
            raise
        return run_id

    @_admission
    def start_followup(self, parent_run_id, request_id, text, *, config, run_id=None, user_id=None,
                       counted=None, guest_limit=None):
        """``counted(run_id)``：哪些轮次算数（以数据库登记为准）。启动失败后残留的目录
        不参与“重复提交”与“是否最新一轮”的判断（#39 审查）；不传时按文件全部算。"""
        from dra.research_history import HistoryError, ancestors, prepare_context
        if not isinstance(request_id,str) or not _RUN_ID_RE.fullmatch(request_id):
            raise HistoryError("request_id 须为 1–64 位字母、数字、下划线或连字符")
        if not isinstance(text,str) or not text.strip() or len(text)>6000:
            raise HistoryError("追问须为 1–6000 字符的非空文字")
        chain = ancestors(self.store, parent_run_id)
        cid = chain[0]["run_id"]
        turns = self.store.conversation_turns(cid, counted=counted)
        body = {"parent_run_id":parent_run_id,"text":text}
        for item in turns:
            if item.get("request_id") == request_id:
                if item.get("followup_request") != body:
                    raise HistoryError("同一 request_id 对应不同追问，请勿修改后重试")
                return item["run_id"]
        if turns[-1]["run_id"] != parent_run_id:
            raise HistoryError("研究已有新一轮，请回到最新一轮继续")
        h = self.runs.get(parent_run_id)
        if turns[-1]["status"] in {"running","preparing"} or (h and (h.busy or (h.task and not h.task.done()))):
            raise HistoryError("上一轮仍在运行或保存结果，请结束后继续追问")
        scope = chain[0].get("config_summary", {})
        selection = scope.get("library_selection") or {}
        source_mode = scope.get("source_mode", "web")
        if guest_limit is not None and (source_mode != "web" or selection or scope.get("mcp_server_ids")):
            # A former member can retain private research after demotion. Never restore its
            # private sources over the guest configuration or expose them to a new run.
            raise HistoryError("访客不能追问含私域资料或外部资料服务的历史研究，请新建网页研究")
        if source_mode != "web":
            # 追问沿用父研究的资料范围，在当前用户自己的资料库里核对（#37）。
            if not config.library_root:
                raise LibraryError("本次研究没有指定资料库目录")
            library_at(config.library_root).validate_selection(selection)
        config = config.model_copy(deep=True, update={"source_mode":source_mode,
            "library_selection":selection,"library_rerank":bool(scope.get("library_rerank")),
            "mcp_servers":mcp_client.pin_servers(scope.get("mcp_server_ids") or []),
            "blocked_sites":list(scope.get("blocked_sites") or [])})
        previous_skills = self.store._dir(parent_run_id) / "skills.json"
        if previous_skills.exists():
            try:
                inherited_skills = json.loads(previous_skills.read_text())
            except (OSError, ValueError) as exc:
                raise HistoryError("上一轮技能快照不可读，未启动追问") from exc
            config = config.model_copy(update={"skill_bundle": inherited_skills})
        context = prepare_context(self.store,parent_run_id,text,request_id)
        from dra.simple_research import Requirement
        requirements = [Requirement(id="followup",text=text)]
        requirements.extend(Requirement(id=f"inherited-{i}",text=r["text"],kind=r["kind"])
                            for i,r in enumerate(context["constraints"],1))
        return self.start_simple_research(text,config=config,requirements=requirements,
            full_llm_io=bool(chain[-1].get("config_summary",{}).get("full_llm_io")),followup_context=context,
            run_id=run_id,user_id=user_id,guest_limit=guest_limit)

    def _cancel_requested(self, run_id: str) -> bool:
        h = self.runs.get(run_id)
        return bool(h and h.cancel_event is not None and h.cancel_event.is_set())

    async def _run_simple(
        self,
        run_id: str,
        query: str,
        config,
        sub_handle,
        *,
        requirements=None,
        brief_context: str | None = None,
        initial_route=None,
        full_llm_io: bool = False,
    ) -> None:
        """simple 路径的 Web 侧善终。

        三件事必须一起成立：

        1. **取消真的传进研究内核**：``cancel_event`` 通过
           ``llm.execution_scope`` 绑定到执行上下文，内核里所有
           ``llm.cancellation_requested()`` 检查点才看得到；只建 Event 不传 = 吞掉取消。
           （执行上下文是 contextvars；``run_in_executor`` 不传播它，因此工作线程里
           要重新绑定 run_id 并显式包一层 ``execution_scope``。）
        2. **终态映射诚实**：``failed``/``partial``/``done`` 按真实交付结果写 meta，
           不能一律 done，否则列表与四状态互相矛盾。
        3. **名额持有到后台真正退出**：``asyncio.to_thread`` 不会被 ``task.cancel()``
           停下，所以这里把它当"待收尾的线程"处理——先置取消 Event，再等它自己结束；
           即使本任务被取消（服务关停）也不释放名额，直到线程真实退出或如实记录中断。
        """
        handle = self.runs[run_id]
        cancel_event = handle.cancel_event or threading.Event()
        handle.cancel_event = cancel_event
        worker: asyncio.Future | None = None
        status = "failed"
        publish = functools.partial(self.publish, run_id)

        handle.simple_status = "failed"
        try:
            if handle.user_input is not None:
                handle.user_input.announce()
            publish_simple_start(config, publish)

            execution = functools.partial(
                execute_simple, self.store, run_id, query, config, cancel_event, handle.user_input,
                requirements=requirements, brief_context=brief_context,
                initial_route=initial_route, full_llm_io=full_llm_io,
            )
            context = contextvars.copy_context()
            worker = asyncio.get_running_loop().run_in_executor(None, context.run, execution)
            result = await asyncio.shield(worker)
            status = save_simple_delivery(self.store, run_id, config, result, publish)
        except asyncio.CancelledError:
            # 服务关停/上层取消：先让内核停下（置位共享 Event），**不在这里等线程**：
            # 本任务已被取消，再 await 会立刻抛。真正的收尾由 finally 登记到 worker
            # 完成回调上——只有线程真正结束才释放名额、发 end。
            cancel_event.set()
            status = "cancelled"
            self.publish(run_id, {"type": EventType.CANCELLED.value})
            raise
        except Exception as e:  # noqa: BLE001 — 失败也要善终入档
            status = "failed"
            handle.simple_error = str(e)
            self.publish(run_id, {"type": EventType.ERROR.value, "message": str(e)})
        finally:
            events.unsubscribe(sub_handle)
            handle.simple_status = status  # 终态先可见，回调读到的一定是算好的值
            if worker is None or worker.done():
                # 正常路径（或线程已结束）：按已经算好的 status 收尾
                self._finalize_simple(run_id, status)
            else:
                # 本任务已被取消/异常，而线程还在跑：**不释放名额**，
                # 把收尾挂到 worker 的完成回调上（只认线程真正结束）。
                self._arm_settle_on_worker(run_id, worker)

    def _finalize_simple(self, run_id: str, status: str) -> None:
        """运行善终：写 meta 终态、发 end、释放名额。幂等（回调与 finally 都可能到）。"""
        h = self.runs.get(run_id)
        if h is None or h.done:
            return
        if h.user_input is not None:
            try:
                h.user_input.close(status)
            except llm.LLMPersistenceError:
                status = "failed"
        try:
            self.store.finalize(run_id, status, simple_stats(h.buffer))
        except Exception:  # noqa: BLE001
            pass
        task_queue.complete_attempt_quietly(h.db, run_id, simple_status=status, error=h.simple_error)
        self.publish(run_id, {"type": EventType.END.value})
        h.busy = False
        h.done = True

    def _arm_settle_on_worker(self, run_id: str, worker) -> None:
        """把收尾登记在**真实 worker future** 的完成回调上：只有它 done 才释放名额。

        为什么不用 monitor/waiter：关停时 waiter 也会被取消，而它的 done 只代表
        "等待被取消"，不代表线程结束。这里的前提是上面的 ``asyncio.shield(worker)``——
        shield 让上层取消**没有**落到 worker future 上，因此它仍会在真实线程跑完时
        变成 done，回调才是可信的收尾点。（若不 shield，future 会被取消、立即 done，
        那时"done"就不等于"线程结束"，也就不能用来判定。）
        """
        def _on_worker_done(_future) -> None:
            h = self.runs.get(run_id)
            status = (h.simple_status if h and h.simple_status else "failed")
            self._finalize_simple(run_id, status)

        worker.add_done_callback(_on_worker_done)


def _run_input_snapshot(run_id, store: RunStore, registry: "RunRegistry | None" = None, db: Database | None = None):
    return run_views.run_input_snapshot(db, run_id, store, registry)


# ----- 业务操作：阶段 3-3 起统一入队交由独立 Worker 执行，API 不再自跑研究线程 -----

def _normalise_plan_identity(text: str) -> str:
    return " ".join(unicodedata.normalize("NFC", text).split())


def resolve_research_inputs(
    query: str,
    *,
    brief: dict | None = None,
    skill_selection: str | None = None,
    source_mode: str = "web",
    document_ids: list[str] | None = None,
    library_rerank: bool = False,
    mcp_server_ids: list[str] | None = None,
    blocked_sites: list[str] | None = None,
    user_id: int | None = None,
    trial=None,
):
    """校验请求选项、固定资料库与技能快照，返回 ``(config, requirements, typed_brief)``。"""
    from dra import runtime_config

    if trial is not None:
        trial_service.check_options(
            source_mode=source_mode,
            document_ids=document_ids,
            mcp_server_ids=mcp_server_ids,
        )
    typed_brief = None
    if brief is not None:
        try:
            typed_brief = ResearchBrief.model_validate(_strip_plan_trace(brief))
        except (ValidationError, TypeError, ValueError) as exc:
            raise InvalidRequest(f"brief 非法：{exc}") from exc
        if _normalise_plan_identity(query) != _normalise_plan_identity(typed_brief.original_query):
            raise InvalidRequest("query 与已确认 brief 的 original_query 不一致")
    simple_settings = runtime_config.current()
    skill_bundle = resolve_skill_bundle(skill_selection)
    try:
        if source_mode != "web" and user_id is None:
            raise LibraryError("资料研究需要登录用户的资料库")
        selection = get_library(user_id).pin(document_ids or []) if source_mode != "web" else {}
        external = mcp_client.pin_servers(mcp_server_ids or [])
        if external and source_mode == "library":
            raise mcp_client.MCPError("仅资料模式不允许外部 MCP，请切换网页或混合研究")
        normalized_sites = normalize_blocked_sites(blocked_sites or [])
    except (LibraryError, mcp_client.MCPError, ValueError) as exc:
        raise InvalidRequest(str(exc)) from exc
    config = runtime_config.to_simple_config(
        simple_settings,
        source_mode=source_mode,
        library_selection=selection,
        library_rerank=library_rerank,
        mcp_servers=external,
        skill_bundle=skill_bundle,
        blocked_sites=normalized_sites,
        library_root=str(user_library_root(user_id)) if user_id is not None else None,
    )
    if trial is not None:
        config = trial_service.restrict_config(config, trial)
    requirements = typed_brief.to_run_requirements() if typed_brief is not None else None
    return config, requirements, typed_brief


def start_research(
    registry: RunRegistry,
    query: str,
    *,
    brief: dict | None,
    skill_selection: str | None,
    source_mode: str,
    document_ids: list[str],
    library_rerank: bool,
    mcp_server_ids: list[str],
    blocked_sites: list[str],
    full_llm_io: bool,
    run_id: str | None = None,
    user_id: int | None = None,
    trial=None,
) -> str:
    """保留单进程注册表直调入口供独立单测使用；HTTP 路由走 ``start_owned_research`` 入队。"""
    config, requirements, typed_brief = resolve_research_inputs(
        query,
        brief=brief,
        skill_selection=skill_selection,
        source_mode=source_mode,
        document_ids=document_ids,
        library_rerank=library_rerank,
        mcp_server_ids=mcp_server_ids,
        blocked_sites=blocked_sites,
        user_id=user_id,
        trial=trial,
    )
    return registry.start_simple_research(
        query,
        config=config,
        requirements=requirements,
        brief=typed_brief,
        full_llm_io=full_llm_io,
        run_id=run_id,
        user_id=user_id,
        guest_limit=trial.settings.max_concurrent_guest_runs if trial is not None else None,
    )


# 被取消的请求留下的“等占位写完再撤销”后台任务；保留引用，避免任务在完成前被回收。
_pending_cleanups: set[asyncio.Task] = set()


async def _reserve(db: Database, run_id: str, reserve, *args, runs_root=None):
    """在线程里入队/占位。等待期间若客户端断开或服务关闭被取消，安排后台任务等线程提交后安全撤销（#36）。"""
    reservation = asyncio.ensure_future(asyncio.to_thread(reserve, *args))
    try:
        return await asyncio.shield(reservation)
    except asyncio.CancelledError:
        cleanup = asyncio.ensure_future(_release_after(reservation, db, run_id, runs_root=runs_root))
        _pending_cleanups.add(cleanup)
        cleanup.add_done_callback(_pending_cleanups.discard)
        raise


async def drain_pending_cleanups() -> None:
    """服务正常关闭时调用：等所有“等占位写完再撤销”的后台任务做完（#36 复审）。"""
    while _pending_cleanups:
        await asyncio.gather(*list(_pending_cleanups), return_exceptions=True)


async def _release_after(reservation: asyncio.Future, db: Database, run_id: str, *, runs_root=None) -> None:
    try:
        res = await reservation
    except Exception:  # noqa: BLE001 - 占位本身没写成，没有要撤销的
        return
    if hasattr(res, "created") and not res.created:
        return
    await asyncio.to_thread(run_records.release_quietly, db, run_id, runs_root=runs_root)


def _with_trial(reserve, trial):
    """只有访客才带上试用规则；其他人的占位调用与原来完全相同。"""
    return functools.partial(reserve, trial=trial) if trial is not None else reserve


def _new_run_fingerprint(query: str, options: dict) -> str:
    return task_queue.request_fingerprint({
        "query": query,
        "brief": _strip_plan_trace(options["brief"]) if options.get("brief") is not None else None,
        "skill_selection": options.get("skill_selection"),
        "source_mode": options.get("source_mode", "web"),
        "document_ids": list(options.get("document_ids") or []),
        "library_rerank": bool(options.get("library_rerank")),
        "mcp_server_ids": list(options.get("mcp_server_ids") or []),
        "blocked_sites": list(options.get("blocked_sites") or []),
        "full_llm_io": bool(options.get("full_llm_io")),
    })


async def start_owned_research(
    db: Database,
    registry: RunRegistry | None,
    user_id: int,
    query: str,
    *,
    store: RunStore | None = None,
    trial=None,
    idempotency_key: str | None = None,
    **options,
) -> dict:
    """校验配置快照并原子写入任务队列与初始 ``queued`` 运行目录，返回入队结果（阶段 3-3 #88）。"""
    target_store = store or (registry.store if registry is not None else None)
    full_llm_io = bool(options.get("full_llm_io"))
    base_config, requirements, typed_brief = resolve_research_inputs(
        query,
        brief=options.get("brief"),
        skill_selection=options.get("skill_selection"),
        source_mode=options.get("source_mode", "web"),
        document_ids=options.get("document_ids"),
        library_rerank=bool(options.get("library_rerank")),
        mcp_server_ids=options.get("mcp_server_ids"),
        blocked_sites=options.get("blocked_sites"),
        user_id=user_id,
        trial=trial,
    )
    run_id = new_run_id()
    fp = _new_run_fingerprint(query, options)
    effective_holder: dict = {"config": base_config}

    def build_snapshot(access: quotas.Access) -> str:
        cfg = base_config
        if access.trial is not None:
            trial_service.check_options(
                source_mode=options.get("source_mode", "web"),
                document_ids=options.get("document_ids"),
                mcp_server_ids=options.get("mcp_server_ids"),
            )
            cfg = trial_service.restrict_config(cfg, access.trial)
        effective_holder["config"] = cfg
        return ExecutionSnapshot(
            resolved_config=cfg,
            requirements=requirements or [],
            brief=typed_brief,
            followup_context=None,
            full_llm_io=full_llm_io,
        ).model_dump_json()

    def write_queued_meta(res: task_queue.EnqueueResult, created_at) -> None:
        if target_store is None:
            return
        prepare_queued_run(
            target_store,
            query,
            effective_holder["config"],
            requirements=requirements,
            brief=typed_brief,
            full_llm_io=full_llm_io,
            run_id=res.run_id,
            user_id=user_id,
            conversation_id=res.conversation_id,
            turn_index=res.turn_index,
            attempt_no=1,
            started_at=created_at.timestamp(),
        )

    reserve_fn = functools.partial(
        _with_trial(run_records.reserve_new_run, trial),
        idempotency_key=idempotency_key,
        fingerprint=fp,
        snapshot_factory=build_snapshot,
        on_created=write_queued_meta,
        check_guest_active=True,
    )
    enqueued = await _reserve(
        db,
        run_id,
        reserve_fn,
        db,
        user_id,
        run_id,
        query,
        runs_root=target_store.root if target_store is not None else None,
    )
    # 兼容测试里将 reserve_new_run monkeypatch 为只返回 Access 的替身。
    if not hasattr(enqueued, "run_id"):
        return {"run_id": run_id, "task_id": 0, "status": "queued", "mode": "simple"}
    status = enqueued.status
    if not enqueued.created and target_store is not None:
        detail = run_views.run_detail_view(db, target_store, registry, enqueued.run_id)
        if detail is not None:
            status = detail["meta"]["status"]
    return {
        "run_id": enqueued.run_id,
        "task_id": enqueued.task_id,
        "status": status,
        "mode": "simple",
    }


def _build_followup_execution(
    store: RunStore,
    parent_run_id: str,
    request_id: str,
    text: str,
    *,
    user_id: int,
    trial=None,
):
    from dra import runtime_config
    from dra.research_history import HistoryError, ancestors, prepare_context
    from dra.simple_research import Requirement

    try:
        if not isinstance(request_id, str) or not _RUN_ID_RE.fullmatch(request_id):
            raise HistoryError("request_id 须为 1–64 位字母、数字、下划线或连字符")
        if not isinstance(text, str) or not text.strip() or len(text) > 6000:
            raise HistoryError("追问须为 1–6000 字符的非空文字")
        chain = ancestors(store, parent_run_id)
        scope = chain[0].get("config_summary", {})
        selection = scope.get("library_selection") or {}
        source_mode = scope.get("source_mode", "web")
        if trial is not None and (source_mode != "web" or selection or scope.get("mcp_server_ids")):
            raise HistoryError("访客不能追问含私域资料或外部资料服务的历史研究，请新建网页研究")
        config = runtime_config.to_simple_config(runtime_config.current())
        config = config.model_copy(update={"library_root": str(user_library_root(user_id))})
        if trial is not None:
            config = trial_service.restrict_config(config, trial)
        if source_mode != "web":
            if not config.library_root:
                raise LibraryError("本次研究没有指定资料库目录")
            library_at(config.library_root).validate_selection(selection)
        config = config.model_copy(
            deep=True,
            update={
                "source_mode": source_mode,
                "library_selection": selection,
                "library_rerank": bool(scope.get("library_rerank")),
                "mcp_servers": mcp_client.pin_servers(scope.get("mcp_server_ids") or []),
                "blocked_sites": list(scope.get("blocked_sites") or []),
            },
        )
        previous_skills = store._dir(parent_run_id) / "skills.json"
        if previous_skills.exists():
            try:
                inherited_skills = json.loads(previous_skills.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise HistoryError("上一轮技能快照不可读，未启动追问") from exc
            config = config.model_copy(update={"skill_bundle": inherited_skills})
        context = prepare_context(store, parent_run_id, text, request_id)
        requirements = [Requirement(id="followup", text=text)]
        requirements.extend(
            Requirement(id=f"inherited-{i}", text=r["text"], kind=r["kind"])
            for i, r in enumerate(context["constraints"], 1)
        )
        full_llm_io = bool(chain[-1].get("config_summary", {}).get("full_llm_io"))
        return config, requirements, context, full_llm_io
    except (HistoryError, LibraryError, mcp_client.MCPError) as exc:
        raise Conflict(str(exc)) from exc


async def start_owned_followup(
    db: Database,
    store: RunStore,
    registry: RunRegistry | None,
    user_id: int,
    parent_run_id: str,
    request_id: str,
    text: str,
    *,
    trial=None,
) -> dict:
    """追问原子去重、校验上一轮已结束并入队（#40、#84、#88）。"""
    parent = store.get_meta(parent_run_id)
    if parent is None:
        raise NotFound("run 不存在")
    if not isinstance(request_id, str) or not _RUN_ID_RE.fullmatch(request_id):
        raise Conflict("request_id 须为 1–64 位字母、数字、下划线或连字符")
    if not isinstance(text, str) or not text.strip() or len(text) > 6000:
        raise Conflict("追问须为 1–6000 字符的非空文字")

    owner = await asyncio.to_thread(run_records.run_owner, db, parent_run_id)
    if owner is None:
        raise Conflict(run_records.LEGACY_NOT_IMPORTED)
    if owner != user_id:
        raise NotFound("run 不存在")

    cid = str(parent.get("conversation_id") or parent_run_id)
    counted_ids = await asyncio.to_thread(run_records.registered_conversation_run_ids, db, cid)
    for item in store.conversation_turns(cid, counted=counted_ids.__contains__):
        if item.get("request_id") == request_id:
            if item.get("followup_request") != {"parent_run_id": parent_run_id, "text": text}:
                raise Conflict("同一 request_id 对应不同追问，请勿修改后重试")
            detail = run_views.run_detail_view(db, store, registry, item["run_id"])
            status = detail["meta"]["status"] if detail is not None else item.get("status", "done")
            return {
                "run_id": item["run_id"],
                "conversation_id": cid,
                "turn_index": item.get("turn_index", 1),
                "status": status,
                "parent_run_id": parent_run_id,
            }

    run_id = new_run_id()
    fp = task_queue.request_fingerprint({"parent_run_id": parent_run_id, "text": text})
    built: dict = {}

    def build_snapshot(access: quotas.Access, _counted: set[str]) -> str:
        cfg, reqs, ctx, full_io = _build_followup_execution(
            store,
            parent_run_id,
            request_id,
            text,
            user_id=user_id,
            trial=access.trial,
        )
        built.update(config=cfg, requirements=reqs, context=ctx, full_llm_io=full_io)
        return ExecutionSnapshot(
            resolved_config=cfg,
            requirements=reqs,
            brief=None,
            followup_context=ctx,
            full_llm_io=full_io,
        ).model_dump_json()

    def write_queued_meta(res: task_queue.FollowupEnqueueResult, created_at) -> None:
        ctx = dict(built["context"])
        ctx["conversation_id"] = res.conversation_id
        ctx["turn_index"] = res.turn_index
        prepare_queued_run(
            store,
            text,
            built["config"],
            requirements=built["requirements"],
            full_llm_io=built["full_llm_io"],
            followup_context=ctx,
            run_id=res.run_id,
            user_id=user_id,
            conversation_id=res.conversation_id,
            turn_index=res.turn_index,
            attempt_no=1,
            started_at=created_at.timestamp(),
        )

    parent_unfinished = parent.get("status") in {"running", "preparing"}
    reserve_fn = functools.partial(
        _with_trial(run_records.reserve_followup, trial),
        snapshot_factory=build_snapshot,
        on_created=write_queued_meta,
        check_parent_finished=True,
        parent_meta_unfinished=parent_unfinished,
        check_guest_active=True,
    )
    reservation = await _reserve(
        db,
        run_id,
        reserve_fn,
        db,
        user_id,
        parent_run_id,
        run_id,
        text,
        request_id,
        fp,
        runs_root=store.root,
    )
    status = reservation.status
    if not reservation.created:
        detail = run_views.run_detail_view(db, store, registry, reservation.run_id)
        if detail is not None:
            status = detail["meta"]["status"]
    return {
        "run_id": reservation.run_id or run_id,
        "conversation_id": reservation.conversation_id,
        "turn_index": reservation.turn_index,
        "status": status,
        "parent_run_id": parent_run_id,
    }


def _fallback_snapshot_from_meta(store: RunStore, run_id: str) -> str | None:
    meta = store.get_meta(run_id)
    if not isinstance(meta, dict) or not isinstance(meta.get("resolved_config"), dict):
        return None
    summary = meta.get("config_summary") if isinstance(meta.get("config_summary"), dict) else {}
    followup_ctx = None
    ctx_path = store._dir(run_id) / "followup_context.json"
    if ctx_path.is_file():
        try:
            followup_ctx = json.loads(ctx_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            followup_ctx = None
    try:
        snap = ExecutionSnapshot.model_validate({
            "resolved_config": meta["resolved_config"],
            "requirements": meta.get("initial_requirements") or [],
            "brief": summary.get("research_brief"),
            "followup_context": followup_ctx,
            "full_llm_io": bool(summary.get("full_llm_io")),
        })
    except ValidationError:
        return None
    return snap.model_dump_json()


async def retry_owned_run(
    db: Database,
    store: RunStore,
    user_id: int,
    run_id: str,
    *,
    idempotency_key: str,
) -> dict:
    """对最新一轮 interrupted / failed 的尝试发起重新执行并创建新运行目录（设计 §3.2、§6.1）。"""
    candidate_id = new_run_id()
    fallback_snapshot = await asyncio.to_thread(_fallback_snapshot_from_meta, store, run_id)

    def write_retry_meta(res: task_queue.RetryResult, task, created_at) -> None:
        snap = ExecutionSnapshot.model_validate_json(task.config_snapshot)
        prepare_queued_run(
            store,
            task.query,
            snap.resolved_config,
            requirements=snap.requirements,
            brief=snap.brief,
            full_llm_io=snap.full_llm_io,
            followup_context=snap.followup_context,
            run_id=res.run_id,
            user_id=task.user_id,
            conversation_id=task.conversation_id,
            turn_index=task.turn_index,
            attempt_no=res.attempt_no,
            retry_of_run_id=res.retry_of_run_id,
            started_at=created_at.timestamp(),
        )

    retry_fn = functools.partial(
        task_queue.retry_task,
        idempotency_key=idempotency_key,
        fallback_snapshot=fallback_snapshot,
        on_created=write_retry_meta,
    )
    res = await _reserve(
        db,
        candidate_id,
        retry_fn,
        db,
        user_id,
        run_id,
        candidate_id,
        runs_root=store.root,
    )
    status = res.status
    if not res.created:
        detail = await asyncio.to_thread(run_views.run_detail_view, db, store, None, res.run_id)
        if detail is not None:
            status = detail["meta"]["status"]
    return {
        "run_id": res.run_id,
        "retry_of_run_id": res.retry_of_run_id,
        "attempt_no": res.attempt_no,
        "status": status,
        "quota_charged": res.quota_charged,
    }


def start_followup(store: RunStore, registry: RunRegistry, run_id: str, request_id: str, text: str,
                   *, reserved_run_id: str | None = None, user_id: int | None = None,
                   counted=None, trial=None) -> dict:
    """保留单进程注册表直调追问入口供独立单测使用；HTTP 路由走 ``start_owned_followup`` 入队。"""
    from dra import runtime_config
    from dra.research_history import HistoryError
    if store.get_meta(run_id) is None:
        raise NotFound("run 不存在")
    try:
        config = runtime_config.to_simple_config(runtime_config.current())
        if user_id is not None:
            config = config.model_copy(update={"library_root": str(user_library_root(user_id))})
        if trial is not None:
            config = trial_service.restrict_config(config, trial)
        new_id = registry.start_followup(
            run_id,
            request_id,
            text,
            config=config,
            run_id=reserved_run_id,
            user_id=user_id,
            counted=counted,
            guest_limit=trial.settings.max_concurrent_guest_runs if trial is not None else None,
        )
    except (HistoryError, LibraryError, mcp_client.MCPError) as exc:
        raise Conflict(str(exc)) from exc
    meta = store.get_meta(new_id)
    return {k: meta[k] for k in ("run_id", "conversation_id", "turn_index", "status", "parent_run_id")}


def post_message(
    store: RunStore,
    registry: RunRegistry | None,
    run_id: str,
    message_id: str,
    text: str,
    *,
    db: Database | None = None,
) -> dict:
    """研究进行中补充消息：写入数据库收件箱并唤醒 Worker；历史无库记录运行走只读快照幂等确认。"""
    if registry is not None:
        h = registry.runs.get(run_id)
        if h is not None and h.user_input is not None:
            try:
                return h.user_input.accept(message_id, text)
            except ValueError as exc:
                raise Conflict(str(exc)) from exc
            except llm.LLMPersistenceError as exc:
                raise Unavailable("消息保存失败，未确认接收；请查看运行状态") from exc

    if db is not None:
        try:
            return run_messages.accept(db, run_id, message_id, text)
        except NotFound:
            if store.get_meta(run_id) is None:
                raise

    if store.get_meta(run_id) is None:
        raise NotFound("run 不存在")
    snapshot = _run_input_snapshot(run_id, store, registry, db=db)
    for message in snapshot["messages"]:
        if message["message_id"] == message_id:
            if message["text"] != text:
                raise Conflict("重复消息 ID 对应的正文不同")
            return {"accepted": True, "message": message, "state": "closed"}
    if snapshot.get("error"):
        raise Unavailable("消息记录不完整，暂时无法确认是否已接收")
    raise Conflict("研究正在收尾或已结束，未接收新消息")


def cancel(
    store: RunStore,
    registry: RunRegistry | None,
    run_id: str,
    *,
    db: Database | None = None,
) -> str:
    """请求取消：queued 立即取消并退回次数；running 置为 cancelling 并通知 Worker 安全退出。"""
    if registry is not None and run_id in registry.runs:
        h = registry.runs[run_id]
        if h.done or not h.busy:
            meta = store.get_meta(run_id) or {}
            return meta.get("status", "unknown")
        if h.cancel_event is not None:
            h.cancel_event.set()
        if h.user_input is not None:
            h.user_input.close("cancelled")
        return "cancelling"

    if db is not None:
        result = task_queue.cancel_task(
            db,
            run_id,
            persist_cancelled=lambda: store.finalize(run_id, "cancelled", None),
        )
        if result.status == "succeeded":
            meta = store.get_meta(run_id) or {}
            return meta.get("status", "done")
        return result.status

    raise NotFound("run 不存在")


def follow_events(
    registry: RunRegistry | None,
    run_id: str,
    *,
    db: Database | None = None,
    store: RunStore | None = None,
    event_hub: event_hub_service.EventHub | None = None,
    after_seq: int = -1,
):
    """订阅运行进度流：支持跨进程 ``events.jsonl`` + ``EventHub`` 与 ``after_seq`` 断线续传。"""
    target_store = store or (registry.store if registry is not None else None)
    if target_store is None:
        raise NotFound("run 不存在")
    return event_hub_service.follow_run_events(
        db,
        target_store,
        registry,
        event_hub,
        run_id,
        after_seq=after_seq,
    )

