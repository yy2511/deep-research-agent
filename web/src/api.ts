import { notifyUnauthorized } from "./session";

/** 规划失败 422 时后端可在 detail 里附带 trace（llm_call 等），挂在 Error 上供调试 UI。 */
export class ApiError extends Error {
  trace?: { plan_id?: string | null; events?: any[] };
  constructor(message: string, trace?: { plan_id?: string | null; events?: any[] }) {
    super(message);
    this.name = "ApiError";
    this.trace = trace;
  }
}

/** 把后端的 detail（字符串或 {message, trace}）转成 ApiError。 */
function apiError(detail: unknown, fallback: string): ApiError {
  if (detail && typeof detail === "object" && typeof (detail as any).message === "string") {
    return new ApiError((detail as any).message, (detail as any).trace);
  }
  return new ApiError(typeof detail === "string" && detail ? detail : (fallback || "请求失败"));
}

export async function request<T>(url: string, options?: RequestInit): Promise<T> {
  const res = await fetch(url, options);
  if (res.status === 401) notifyUnauthorized();
  if (!res.ok) {
    const body = await res.json().catch(() => ({}));
    throw apiError(body.detail, res.statusText);
  }
  return res.json();
}

/** 规划过程中推送的消息：进入哪一步，或一段思考内容。 */
export type PlannerEvent =
  | { type: "stage"; stage: "gaps" | "plan" }
  | { type: "reasoning"; stage: "gaps" | "plan"; text: string };

/**
 * 边算边推的规划请求：途中的进度交给 onEvent，最后返回结果（与 postJSON 的返回值相同）。
 * 出错时抛出与 postJSON 相同的 ApiError。
 */
export async function postStream<T>(url: string, body: unknown, onEvent: (e: PlannerEvent) => void): Promise<T> {
  const res = await fetch(`${url}?stream=true`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  if (res.status === 401) notifyUnauthorized();
  if (!res.ok || !res.body) {
    const data = await res.json().catch(() => ({}));
    throw apiError(data.detail, res.statusText);
  }
  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  for (;;) {
    const { done, value } = await reader.read();
    if (value) buffer += decoder.decode(value, { stream: true });
    let cut: number;
    while ((cut = buffer.indexOf("\n")) >= 0) {
      const line = buffer.slice(0, cut).trim();
      buffer = buffer.slice(cut + 1);
      if (!line) continue;
      const event = JSON.parse(line);
      if (event.type === "result") return event.data as T;
      if (event.type === "error") throw apiError(event.detail, "规划失败");
      onEvent(event as PlannerEvent);
    }
    if (done) break;
  }
  throw new ApiError("规划连接中断，请重试；你的问题仍保留在输入框中。");
}

export async function postJSON<T>(url: string, body: unknown, signal?: AbortSignal): Promise<T> {
  return request<T>(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
    signal,
  });
}

export async function getJSON<T>(url: string): Promise<T> {
  return request<T>(url);
}

export async function putJSON<T>(url: string, body: unknown): Promise<T> {
  return request<T>(url, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
}

export async function fetchNdjson(url: string): Promise<any[]> {
  const res = await fetch(url);
  if (res.status === 401) notifyUnauthorized();
  if (!res.ok) throw new Error(res.statusText);
  const text = await res.text();
  return text.trim().split("\n").filter(Boolean).map((line) => JSON.parse(line));
}

/** 用 /api/me 判断登录是否失效；失效时发出通知。网络错误交给连接提示处理。 */
export async function probeSession(): Promise<void> {
  try {
    if ((await fetch("/api/me")).status === 401) notifyUnauthorized();
  } catch { /* 网络断开由连接提示处理 */ }
}

export function streamUrl(runId: string, afterSeq = -1): string {
  const base = `/api/research/${runId}/stream?compact=true`;
  return afterSeq >= 0 ? `${base}&after_seq=${afterSeq}` : base;
}

export function openStream(
  runId: string,
  onEvent: (e: any) => void,
  onDrop: () => void,
  opts: { initialAfterSeq?: number; reconnectDelayMs?: number } = {},
): () => void {
  let lastSeq = opts.initialAfterSeq ?? -1;
  const delayMs = opts.reconnectDelayMs ?? 1000;
  let closed = false;
  let gotEnd = false;
  let es: EventSource | null = null;
  let timer: ReturnType<typeof setTimeout> | null = null;

  const connect = () => {
    if (closed || gotEnd) return;
    const current = new EventSource(streamUrl(runId, lastSeq));
    es = current;
    current.onmessage = (msg) => {
      if (closed || es !== current) return;
      const evt = JSON.parse(msg.data);
      if (typeof evt.seq === "number" && evt.seq > lastSeq) {
        lastSeq = evt.seq;
      }
      onEvent(evt);
      if (evt.type === "end") {
        gotEnd = true;
        current.close();
      }
    };
    current.onerror = () => {
      if (closed || gotEnd || es !== current) return;
      current.close();
      es = null;
      onDrop();
      // EventSource 看不到状态码：顺带确认是不是登录失效（失效时回到登录页）。
      void probeSession();
      // 携带已收到的最大 seq 主动重连，即使反向代理剥掉了 Last-Event-ID 也不重复拉旧事件。
      timer = setTimeout(connect, delayMs);
    };
  };

  connect();
  return () => {
    closed = true;
    if (timer !== null) clearTimeout(timer);
    es?.close();
    es = null;
  };
}

export function replay(
  events: any[],
  dispatch: (e: any, atMs: number) => void,
  opts: { mode: "instant" | "paced"; targetMs?: number; onDone?: () => void }
): { stop: () => void } {
  if (opts.mode === "instant") {
    for (const e of events) dispatch(e, e.ts * 1000);
    opts.onDone?.();
    return { stop: () => {} };
  }
  const targetMs = opts.targetMs ?? 45000;
  const timers: ReturnType<typeof setTimeout>[] = [];
  if (events.length > 0) {
    const firstTs = events[0].ts;
    const lastTs = events[events.length - 1].ts;
    const span = lastTs - firstTs;
    dispatch(events[0], events[0].ts * 1000);   // 首事件同步立即派发，不进 setTimeout 队列
    const rest = events.slice(1);
    rest.forEach((e, i) => {
      const delay = span > 0 ? ((e.ts - firstTs) / span) * targetMs : 0;
      timers.push(setTimeout(() => {
        dispatch(e, e.ts * 1000);
        // 最后一条派发完才算"放完"：结果在这之后合并，快放不会一开始就摆出终稿。
        if (i === rest.length - 1) opts.onDone?.();
      }, delay));
    });
    if (rest.length === 0) opts.onDone?.();
  } else {
    opts.onDone?.();
  }
  return { stop: () => timers.forEach(clearTimeout) };
}
