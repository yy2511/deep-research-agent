# 后端学习笔记

本文件有两个作用：
1. **给新会话的 AI 看**：顶部的《已点亮的后端基石地图》记录已经聊透并掌握的后端与计算机底层概念。新会话带学时直接把它们当作已知积木，不再从零重复科普，把时间花在新机制和更深层的边界上。
2. **给自己复习与面试复盘用**：下半部分按真实合并的 PR 记录“业务痛点 → 真实代码位置 → 如果不这么做会出什么线上事故 → 生产演进边界”。

---

## 已点亮的后端基石地图

| 领域 | 已掌握的核心概念与物理实质 | 项目真实代码锚点 |
| --- | --- | --- |
| **工程与发布（CI / Docker）** | PR 阶段 CI（双数据库 SQLite + PostgreSQL 16 全量回归、Docker 沙箱隔离测试、前端构建）为什么合并进 `main` 后还要复跑；应用 Docker 镜像（代码+运行环境打包入库 GHCR）与系统安装镜像、国内镜像源的区别 | [container-image.yml](../../.github/workflows/container-image.yml) |
| **数据库事务与并发控制** | 事务（原子操作，要么全成要么回滚）与行级锁（`SELECT ... FOR UPDATE`）：运行中插话与模型交稿抢状态时，靠锁住同一行 `RunAttempt` 保证串行互斥；数据库不仅存持久状态，还可充当跨进程可靠协调桥梁 | [run_messages.py](../../src/dra/api/services/run_messages.py)、[lease.py](../../src/dra/worker/lease.py) |
| **脏读与跨进程有界只读** | 数据库脏读（读到别人未 `COMMIT` 的半成品数据，PG 默认隔离级别已拦截）与文件半行脏读（单写者追加 `events.jsonl` 时，读者只读到数据库已提交的 `last_event_seq` 行号为止，绝不碰末尾未写完的半行 JSON） | [event_writer.py](../../src/dra/worker/event_writer.py)、[event_hub.py](../../src/dra/api/services/event_hub.py) |
| **异步任务队列与进程解耦** | 单体进程内开线程的痛点（满员拒单、发版重启中断长任务） vs 拆分为“API 纯入队（`HTTP 202 Accepted`）+ 数据库任务表 + 独立 Worker 进程（单进程可配多并发工位 `DRA_WORKER_CONCURRENCY`）”；排队期撤单退额度与平台 `interrupted` 首次免费重跑的责任划分 | [task_queue.py](../../src/dra/api/services/task_queue.py)、[runs.py](../../src/dra/api/services/runs.py)、[service.py](../../src/dra/worker/service.py) |
| **连接池、进程/线程与句柄 `fd`** | 连接池在 API 侧既不是进程也不是线程，而是内存队列数组（存放已握手的 TCP Socket 对象，供工作线程毫秒级借还）；但在 PostgreSQL 侧每条连接对应 1 个独立后台 OS 进程，因此 SSE 空闲等待时绝不能占用连接池。句柄 / 文件描述符（`fd`）是操作系统内核发给用户态程序代指底层文件或网络连接的整数号码牌 | [db.py](../../src/dra/db.py)、[event_hub.py](../../src/dra/api/services/event_hub.py) |
| **数据库访问分层（ORM / 驱动）** | PostgreSQL 是真正的数据库服务；`psycopg` 是懂 PG 协议格式的跑腿驱动；`SQLAlchemy` 是 Python 侧的 ORM 翻译官（把 Python 操作翻译成 SQLite/PG 方言 SQL）兼连接池管家 | [db.py](../../src/dra/db.py)、[db_tables.py](../../src/dra/db_tables.py) |
| **网络四层接力、TCP 与 SSE 续传** | HTTP（信件内容）→ TCP（切片编号、写端口号区分进程、ACK 超时重传、乱序重排；“连接”实质是收发双方内核内存表登记的握手状态）→ IP（跨城路由找服务器大楼）→ 物理网卡光纤；SSE 长连接通过 `id: <seq>` 与重连请求头 `Last-Event-ID`（或查询参数 `?after_seq=`）实现断网或重启 API 后的无损续传 | [research.py](../../src/dra/api/routers/research.py)、[event_hub.py](../../src/dra/api/services/event_hub.py)、[api.ts](../../web/src/api.ts) |
| **HTTP 请求头与幂等防重（Idempotency）** | URL 参数相当于信封正面收件地址，HTTP Header（如 `Last-Event-ID`）相当于信封背面的投递控制批注；前端按“一次真实提交意图”生成 UUID `idempotency_key` 配合数据库唯一约束，同时保证**副作用只发生一次**（手抖连点或超时重发只建一单、只扣一次费）与**重复请求返回同一结果** | [task_queue.py](../../src/dra/api/services/task_queue.py)、[App.tsx](../../web/src/App.tsx) |
| **Worker 活性检测铁三角（心跳 + 超时 + 租约）** | 独立后台心跳线程（每 10s 报平安，与耗时数分钟的模型/工具主线程并行不卡顿，避免长任务被误杀）+ 60s 失联巡检判 `interrupted`（仅真死机/断网才触发）+ 落盘前核对 `worker_id` 租约防假死复活脑裂 | [service.py](../../src/dra/worker/service.py)、[lease.py](../../src/dra/worker/lease.py) |
| **反向代理、默认端口与自动 HTTPS（Caddy / Nginx）** | 浏览器见 `http://` 默认敲 `80`、见 `https://` 默认敲 `443`；Caddy 与 Nginx 同属站在服务器 `80/443` 大门口的反向代理总管（区别是 Caddy 内置向 Let's Encrypt 自动免费领证与 90 天到期前静默续签），负责拆 HTTPS 加密、按域名给同机多个网站分流，再转拨本机内线 `127.0.0.1:8765` 给 `uvicorn`，让后端容器不直接暴露在公网 | [Caddyfile.dra](../../deploy/Caddyfile.dra)、[compose.production.yaml](../../deploy/compose.production.yaml) |
| **双容器同镜像、探针隔离与金丝雀受控发布** | 同一份不可变镜像（相同 Python 环境与代码）靠不同开机命令拆出 `web`（有内线端口）与 `worker`（0 端口封闭后厨，须禁用继承自 `Dockerfile` 的 8765 HTTP 查房探针）；上线先在隔离端口 `18766` 放「金丝雀」试跑双容器，正式切换失败时自动退回上一版，停机给足 `125s` 排空期防 `SIGKILL` 强杀 | [container_release.py](../../deploy/container_release.py)、[compose.production.yaml](../../deploy/compose.production.yaml) |

---

## 按 PR 归档记录

### 2026-11-28 · 阶段 3-2：独立 Worker、心跳与跨进程控制

- **PR 与版本**：[PR #87](https://github.com/yy2511/deep-research-agent/pull/87)（合并提交 `fea3fa92d0cf39f1c7f70c56aaed4b536fe00473`）
- **核心代码**：[service.py](../../src/dra/worker/service.py)（`Worker` 主循环、`_heartbeats`、`_settle`）、[lease.py](../../src/dra/worker/lease.py)（`WorkerLease.transact`）、[research_input.py](../../src/dra/worker/research_input.py)（`WorkerResearchInput`）、[event_writer.py](../../src/dra/worker/event_writer.py)（`EventWriter`）
- **解决的问题与事故因果**：
  1. **单写者原则防文件写坏**：API 与 Worker 拆成两个独立进程后，若两边同时往 `events.jsonl` 追加进度会导致 `seq` 撞号甚至两行 JSON 字节交错损坏。改为 API 只写数据库 `run_messages` 表，仅领单 Worker 独占写入 `events.jsonl`。
  2. **行锁互斥防“边交稿边收插话”竞态**：API 接收用户运行中插话与 Worker 最终关闭收件箱交稿时，都在数据库事务内先对同一行 `RunAttempt` 加排他锁（`FOR UPDATE`）。谁先拿到锁谁生效，彻底杜绝“报告已定稿结束、插话却显示已接收但没人看”的幽灵状态。
  3. **租约校验防“脑裂双写”**：Worker 因网络卡顿超时被判 `interrupted` 后若缓过来继续写报告，会污染状态；`WorkerLease` 每次写盘前核对数据库里当前尝试的 `worker_id` 仍是自己，失去租约立即停手退出。
- **生产适用边界**：单台或多台 Worker 共享同一个 PostgreSQL 队列与共享运行目录时直接可用（通过 `FOR UPDATE SKIP LOCKED` 抢单）。若未来拆分为无共享磁盘的多机集群，需将 `runs/` 文件产物迁往对象存储（S3/MinIO）并把事件流迁入数据库或消息流组件。
- **验收状态**：费曼复述校准通过 + 交叉代码审查闭环。

### 2026-11-29 · 阶段 3-3：API 入队切流、重新执行接口与跨进程 SSE 进度流

- **PR 与版本**：[PR #89](https://github.com/yy2511/deep-research-agent/pull/89)（分支审查提交 `4083cc6`，合并提交 `65a7ab47e70dd19f780a56a29911c3823e97a09f`）
- **核心代码**：[runs.py](../../src/dra/api/services/runs.py)（`start_owned_research`、`start_owned_followup`、`retry_owned_run`）、[event_hub.py](../../src/dra/api/services/event_hub.py)（`EventHub`、`follow_run_events`、`_read_bounded_events`）、[research.py](../../src/dra/api/routers/research.py)（`api_stream`、`/retry`）、[run_views.py](../../src/dra/api/services/run_views.py)
- **解决的问题与事故因果**：
  1. **同步跑线程切为异步入队（`HTTP 202`）**：移除 Web 进程内跑研究线程与单进程满员报 `429` 的旧逻辑，改为事务内写入脱敏 `ExecutionSnapshot` 与 `queued` 初始目录后立即返回 `202`；排队期点取消可原路退回当日额度。
  2. **进程级单连接 `EventHub` 保护连接池**：若 50 个打开 SSE 进度页的用户各自高频轮询或长占数据库连接，会瞬间耗尽 API 连接池并拖垮 PostgreSQL（每条连接在 PG 侧对应一个独立 OS 进程）。`EventHub` 让整个 API 进程仅用 1 条专用连接执行 `LISTEN dra_events`，SSE 协程平时挂起在内存 `asyncio.Event` 上（池连接占用为 `0`），收到 `NOTIFY` 后毫秒级借还连接读取最新游标。
  3. **有界只读 + `Last-Event-ID` 断点续传**：API 仅读取 `seq <= attempt.last_event_seq` 的已完整落盘行，防住半行脏读；每帧附带 `id: <seq>`，客户端断网重连或 API 滚动重启时凭 `Last-Event-ID` 从下一条无缝续播。
  4. **`/retry` 与责任区分计费**：Worker 失联超时标为 `interrupted` 后，新接口创建 `attempt_no + 1` 的新运行目录保留旧证据卡，且同一任务首次因平台 `interrupted` 重跑免扣用户额度。
- **生产适用边界**：单/多实例 Web API + PostgreSQL `LISTEN/NOTIFY` 在中低规模（单库千级并发连接以内、同机或共享存储）延迟极低且免运维额外中间件；若未来水平扩展至无共享文件系统的多节点 API/Worker，可将通知与增量事件流升级至 Redis Streams / Kafka。
- **验收状态**：费曼复述校准 + 底层原理深挖（连接池、脏读、TCP、ORM）通过。

### 2026-11-29 · 阶段 3-4：前端排队、中断与重新执行界面及 SSE 断点续传

- **PR 与版本**：[PR #91](https://github.com/yy2511/deep-research-agent/pull/91)（合并提交 `232bdc4`）
- **核心代码**：[App.tsx](../../web/src/App.tsx)、[api.ts](../../web/src/api.ts)（`openStream` 按 `lastSeq` 自动附带 `?after_seq=` 续接）、[RunStatus.tsx](../../web/src/components/RunStatus.tsx)、[ConversationWorkspace.tsx](../../web/src/components/ConversationWorkspace.tsx)
- **解决的问题与事故因果**：
  1. **动作级 UUID `idempotency_key` 防连点/超时重发双跑**：前端每次发起新研究或点击重新执行时生成绑定本次意图的 UUID；网络超时重发复用同一 UUID（命中后端唯一约束原样返回同一 `run_id`），用户改词或新开一轮才换新 UUID。
  2. **SSE 断流按 `after_seq` 增量续传**：客户端记录已消费的最大 `seq`，闪断重连时不清空已有时间线、不重拉全量历史，只补齐断连期间错过的增量事件。
  3. **平台中断与普通报错解耦展示**：区分 `queued`（可无损撤单退额度）、`cancelling` 与 `interrupted`（保留已落盘证据卡并明确提示首次免费重新执行），支持切换回看同一轮次的多次历史 `attempts`。
- **生产适用边界**：浏览器端流式重连采用指数退避上限与终态收敛帧兜底；跨标签页或多端打开同一研究均通过后端数据库权威状态与 `events.jsonl` 序号对齐。
- **验收状态**：HTTP 请求头 vs URL 参数、幂等性双面含义及 Worker 独立心跳线程防误判机制答疑校准通过。

### 2026-11-29 · 阶段 3-5：生产双容器编排、受控发布脚本与线上实测上线

- **PR 与版本**：[PR #94](https://github.com/yy2511/deep-research-agent/pull/94)（合并提交 `92a2217bd608117ecf04d75638b38e19a2058baa`，线上部署摘要 `sha256:4bf9f467feb9743b70fa8f65575999d127a57d5840ac316b07aaa87e570978aa`）
- **核心代码**：[compose.production.yaml](../../deploy/compose.production.yaml)、[container_release.py](../../deploy/container_release.py)、[Caddyfile.dra](../../deploy/Caddyfile.dra)、[container-image.yml](../../.github/workflows/container-image.yml)
- **解决的问题与事故因果**：
  1. **同镜像职责拆分与 `HEALTHCHECK` 误判防御**：`worker` 复用同一镜像但运行 `python -m dra.worker` 且不监听任何端口；若不显式设置 `healthcheck: disable: true`，会继承 `Dockerfile` 对 `8765` 端口的探针而被 Docker 误判为 `unhealthy` 阻断发布。
  2. **停机排空时长对齐防 `SIGKILL` 拔电源**：`stop_grace_period: 125s` 与 `container_release.py` 的 `down --timeout 125` 对齐 Worker 的 `120s` 优雅排空期 + `3s` 清理余量，避免旧固定 `30s` 超时强杀收尾中的研究任务。
  3. **金丝雀探路与原子自动回滚**：`verify` 先在 `127.0.0.1:18766` 隔离拉起双容器测 HTTP 与容器存活（不惊动 `8765` 线上用户）；`activate` 若发现 `worker` 秒退、重启增长或 OOM，当场拆掉新容器并自动恢复上一版。
- **生产适用边界**：在 `1.9 GiB` 内存单机（`kc-edge-01`）实测 `web` 占 `131.3 MiB`、`worker` 占 `119.1 MiB`、`postgres:16` 占 `41.8 MiB`，整机仍余 `607 MiB` 可用内存；后续若研究并发量继续增长，可先调高机器内存或将 Worker 拆至独立计算节点并改为对象存储共享产物。
- **验收状态**：Caddy / Nginx 反向代理、`80/443` 默认端口与 `127.0.0.1` 本机回环、Let's Encrypt 90 天自动 HTTPS 证书及金丝雀发布原理拆解通过，并完成线上受控切换实测。
