import { beforeEach, describe, expect, it, vi } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import { openStream, streamUrl } from "./api";
import { ConversationWorkspace } from "./components/ConversationWorkspace";
import { activityState } from "./components/conversationHelpers";
import { initialView, planOpen, reduce } from "./reducer";
import {
  apiStub, installBrowserStubs, jsxRuntimeStub, loadAppHandlers, reactStub,
} from "./testHarness";

describe("阶段 3-4：SSE 断点续传与状态分流", () => {
  it("streamUrl 仅在已收到有效 seq 时拼接 after_seq", () => {
    expect(streamUrl("run-1")).toBe("/api/research/run-1/stream?compact=true");
    expect(streamUrl("run-1", -1)).toBe("/api/research/run-1/stream?compact=true");
    expect(streamUrl("run-1", 0)).toBe("/api/research/run-1/stream?compact=true&after_seq=0");
    expect(streamUrl("run-1", 12)).toBe("/api/research/run-1/stream?compact=true&after_seq=12");
  });

  it("openStream 意外掉线后自动携带最新 seq 重连，收到 end 后停止重连", () => {
    vi.useFakeTimers();
    const instances: {
      url: string;
      closed: boolean;
      onmessage: ((msg: { data: string }) => void) | null;
      onerror: (() => void) | null;
      close: () => void;
    }[] = [];

    class FakeEventSource {
      url: string;
      closed = false;
      onmessage: ((msg: { data: string }) => void) | null = null;
      onerror: (() => void) | null = null;
      constructor(url: string) {
        this.url = url;
        instances.push(this);
      }
      close() {
        this.closed = true;
      }
    }

    const prevES = (globalThis as any).EventSource;
    const prevFetch = (globalThis as any).fetch;
    (globalThis as any).EventSource = FakeEventSource;
    (globalThis as any).fetch = async () => ({ status: 200 });

    try {
      const received: any[] = [];
      let drops = 0;
      const stop = openStream("run-42", (e) => received.push(e), () => { drops += 1; }, { reconnectDelayMs: 50 });

      expect(instances).toHaveLength(1);
      expect(instances[0].url).toBe("/api/research/run-42/stream?compact=true");

      // 先收到无 seq 的 queued 合成帧，再收到 seq=0 与 seq=3
      instances[0].onmessage!({ data: JSON.stringify({ type: "research_status", mode: "simple", phase: "queued" }) });
      instances[0].onmessage!({ data: JSON.stringify({ type: "research_status", mode: "simple", phase: "starting", seq: 0, ts: 10 }) });
      instances[0].onmessage!({ data: JSON.stringify({ type: "lead_message", msg_id: "m1", text: "进展", seq: 3, ts: 11 }) });

      // 模拟网络闪断 / API 容器滚动重启
      instances[0].onerror!();
      expect(drops).toBe(1);
      expect(instances[0].closed).toBe(true);

      vi.advanceTimersByTime(50);
      expect(instances).toHaveLength(2);
      expect(instances[1].url).toBe("/api/research/run-42/stream?compact=true&after_seq=3");

      // 重连后收到后续事件与 end，不再触发重连
      instances[1].onmessage!({ data: JSON.stringify({ type: "end", seq: 4, ts: 12 }) });
      expect(instances[1].closed).toBe(true);
      instances[1].onerror?.();
      vi.advanceTimersByTime(200);
      expect(instances).toHaveLength(2);
      expect(received.map((e) => e.type)).toEqual(["research_status", "research_status", "lead_message", "end"]);

      stop();
    } finally {
      vi.useRealTimers();
      (globalThis as any).EventSource = prevES;
      (globalThis as any).fetch = prevFetch;
    }
  });

  it("planOpen 将 queued、running、cancelling 均归为实时流连接", () => {
    expect(planOpen("r1", { status: "queued" })).toEqual({ kind: "live", runId: "r1" });
    expect(planOpen("r2", { status: "running" })).toEqual({ kind: "live", runId: "r2" });
    expect(planOpen("r3", { status: "cancelling" })).toEqual({ kind: "live", runId: "r3" });
    expect(planOpen("r4", { status: "interrupted", replay_compatible: true })).toEqual({
      kind: "replay",
      runId: "r4",
      mode: "instant",
    });
  });

  it("无 ts 的合成控制帧不会污染耗时，从 queued 进入 starting 重置研究计时起点", () => {
    let v = reduce(initialView(), { type: "research_status", mode: "simple", phase: "queued" }, Number.NaN);
    expect(Number.isFinite(v.startedAtMs)).toBe(true);
    expect(activityState(v)?.text).toContain("排队中 · 前方任务完成后自动开始");

    // Worker 在 t=50s 真正领单开始执行：计时起点重置到 50_000ms
    v = reduce(v, { type: "research_status", mode: "simple", phase: "starting", seq: 0 }, 50_000);
    expect(v.startedAtMs).toBe(50_000);

    // 合成的 interrupted 帧与 end 帧
    v = reduce(v, { type: "error", code: "interrupted", message: "后台研究进程意外中断，已保存的证据卡仍可查看" }, 80_000);
    v = reduce(v, { type: "end" }, 80_000);
    expect(v.banner?.kind).toBe("interrupted");
    expect(v.endedAtMs).toBe(80_000);
  });
});

describe("阶段 3-4：排队态、中断态、免费/计费重试与历史尝试展示", () => {
  it("queued 期间隐藏运行期补充输入框并展示排队等待说明", () => {
    const v = reduce(initialView(), { type: "research_status", mode: "simple", phase: "queued" }, 1000);
    const html = renderToStaticMarkup(<ConversationWorkspace view={v} runId="r-queued" canSend={false} />);
    expect(html).toContain("排队中 · 前方任务完成后自动开始");
    expect(html).not.toContain("补充要求，或调整研究方向");
  });

  it("interrupted 最新一轮首次中断展示免费重新执行与保留证据按钮，二次中断展示计费提示", () => {
    let base = reduce(initialView(), { type: "error", code: "interrupted" }, 5000);
    base = reduce(base, { type: "end" }, 5000);
    base.simple = {
      mode: "simple",
      phase: "research",
      cards: [{ card_id: "c1", claim: "中断前存下的关键证据", quote: "原文引述", source_ref: "s1" }],
      sources: [],
    };

    const freeHtml = renderToStaticMarkup(
      <ConversationWorkspace
        view={{
          ...base,
          runMeta: {
            status: "interrupted",
            query: "固态电池进展",
            can_retry: true,
            free_retry_available: true,
            attempt_no: 1,
            is_current_attempt: true,
          },
        }}
        runId="r-int-1"
      />,
    );
    expect(freeHtml).toContain("后台研究进程意外中断，已保存的证据卡仍可查看");
    expect(freeHtml).toContain("免费重新执行");
    expect(freeHtml).toContain("查看 1 条证据");
    expect(freeHtml).toContain("已中断");

    const paidHtml = renderToStaticMarkup(
      <ConversationWorkspace
        view={{
          ...base,
          runMeta: {
            status: "interrupted",
            query: "固态电池进展",
            can_retry: true,
            free_retry_available: false,
            attempt_no: 2,
            is_current_attempt: true,
            attempts: [
              { run_id: "r-int-1", attempt_no: 1, status: "interrupted", is_current: false },
              { run_id: "r-int-2", attempt_no: 2, status: "interrupted", is_current: true },
            ],
          },
        }}
        runId="r-int-2"
      />,
    );
    expect(paidHtml).toContain("重新执行（消耗 1 次今日额度）");
    expect(paidHtml).toContain("第 2 次尝试");
    expect(paidHtml).toContain('aria-label="当前查看尝试"');
    expect(paidHtml).toContain("第 1 次尝试 · 已中断");
  });

  it("查看已被新重试替代的旧尝试时提示历史尝试并提供回到最新尝试入口，不误开重新执行或追问", () => {
    let base = reduce(initialView(), { type: "error", code: "interrupted" }, 5000);
    base = reduce(base, { type: "end" }, 5000);
    const html = renderToStaticMarkup(
      <ConversationWorkspace
        view={{
          ...base,
          runMeta: {
            status: "interrupted",
            query: "固态电池进展",
            can_retry: false,
            free_retry_available: false,
            attempt_no: 1,
            is_current_attempt: false,
            attempts: [
              { run_id: "r-old", attempt_no: 1, status: "interrupted", is_current: false },
              { run_id: "r-new", attempt_no: 2, status: "done", is_current: true },
            ],
          },
        }}
        runId="r-old"
      />,
    );
    expect(html).toContain("正在看第 1 次历史尝试");
    expect(html).toContain("回到最新尝试");
    expect(html).not.toContain("免费重新执行");
    expect(html).toMatch(/textarea[^>]*disabled/);
  });
});

describe("阶段 3-4：App 提交与重新执行的 idempotency_key 生命周期", () => {
  let handlers: Record<string, any>;
  let appFactory: () => Record<string, any>;

  beforeEach(() => {
    installBrowserStubs();
    (globalThis as any).__state = [];
    (globalThis as any).__routes = new Map<string, any>();
    (globalThis as any).__streams = [];
    (globalThis as any).__replays = [];
    (globalThis as any).__posts = new Map<string, any>();
    (globalThis as any).__postBodies = [];
    (globalThis as any).__reactStub = reactStub();
    (globalThis as any).__apiStub = apiStub();
    (globalThis as any).__jsxRuntime = jsxRuntimeStub();
    appFactory = loadAppHandlers();
    handlers = appFactory();
    ((globalThis as any).__posts as Map<string, any>).set("/api/skills/prepare", () => ({ skill_selection: "s" }));
  });

  it("开始研究失败原地重试复用同一 idempotency_key，新开提问生成新 key", async () => {
    const brief = {
      original_query: "问题一",
      objective: "目标",
      requirements: [{ id: "g", text: "问题一", kind: "goal" as const }],
      route: [],
      assumptions: [],
      needs_confirmation: true,
    };
    const posts = (globalThis as any).__posts as Map<string, any>;
    const routes = (globalThis as any).__routes as Map<string, any>;
    routes.set("/api/runs/r-ok", { meta: { status: "queued", query: "问题一" } });
    routes.set("/api/runs/r-ok-2", { meta: { status: "queued", query: "问题二" } });

    posts.set("/api/brief", () => ({ kind: "plan", brief }));
    let calls = 0;
    posts.set("/api/research", () => {
      calls += 1;
      if (calls === 1) throw new Error("网络超时");
      return { run_id: calls === 2 ? "r-ok" : "r-ok-2" };
    });

    await handlers.handleSimpleSubmit("问题一");
    handlers = appFactory();
    await handlers.startSimpleResearch(brief);
    handlers = appFactory();
    await handlers.startSimpleResearch(brief);

    const sent = ((globalThis as any).__postBodies as { url: string; body: any }[])
      .filter((x) => x.url === "/api/research");
    expect(sent).toHaveLength(2);
    expect(typeof sent[0].body.idempotency_key).toBe("string");
    expect(sent[0].body.idempotency_key.length).toBeGreaterThan(10);
    // 同一确认计划因网络失败原地重按：复用同一个幂等键
    expect(sent[1].body.idempotency_key).toBe(sent[0].body.idempotency_key);

    // 新开提问：必须换新的幂等键
    handlers = appFactory();
    handlers.startNewResearch();
    posts.set("/api/brief", () => ({
      kind: "plan",
      brief: { ...brief, original_query: "问题二", needs_confirmation: false },
    }));
    handlers = appFactory();
    await handlers.handleSimpleSubmit("问题二");

    const allSent = ((globalThis as any).__postBodies as { url: string; body: any }[])
      .filter((x) => x.url === "/api/research");
    expect(allSent).toHaveLength(3);
    expect(allSent[2].body.idempotency_key).not.toBe(sent[0].body.idempotency_key);
  });

  it("handleRetryRun 携带 idempotency_key，失败重试复用同一 key，成功后切到新尝试实时流", async () => {
    const posts = (globalThis as any).__posts as Map<string, any>;
    const routes = (globalThis as any).__routes as Map<string, any>;
    routes.set("/api/runs/r-attempt-2", { meta: { status: "queued", attempt_no: 2 } });

    let attempts = 0;
    posts.set("/api/research/r-attempt-1/retry", () => {
      attempts += 1;
      if (attempts === 1) throw new Error("网关超时");
      return { run_id: "r-attempt-2", attempt_no: 2, status: "queued", quota_charged: false };
    });

    await expect(handlers.handleRetryRun("r-attempt-1")).rejects.toThrow("网关超时");
    handlers = appFactory();
    await handlers.handleRetryRun("r-attempt-1");

    const retryCalls = ((globalThis as any).__postBodies as { url: string; body: any }[])
      .filter((x) => x.url === "/api/research/r-attempt-1/retry");
    expect(retryCalls).toHaveLength(2);
    expect(retryCalls[0].body.idempotency_key).toBeTruthy();
    expect(retryCalls[1].body.idempotency_key).toBe(retryCalls[0].body.idempotency_key);

    const streams = (globalThis as any).__streams as { id: string }[];
    expect(streams.at(-1)?.id).toBe("r-attempt-2");
  });
});
