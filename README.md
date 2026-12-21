# SmartSearch Agent

> 面向通用实时信息检索的多源聚合搜索 Agent（支持网页与图片检索）：先把问题问清楚，再决定去哪搜、怎么搜，最后给出证据可溯源的答案。

![SmartSearch 主界面](docs/screenshot-home.png)

用户输入一句口语化需求后，系统由大模型完成查询改写、问题分解与数据源路由，生成 3~5 个可选搜索方向；多路并发召回后经 RRF 融合、检索质量自评与有界补检、大模型重排，最终输出带 `[n]` 引用的速览。全流程以 SSE 事件流返回，前端实时展示 Agent 轨迹与每一步耗时。

技术栈：FastAPI · Vue 3（CDN，零构建）· SearXNG · 博查 Web Search · 任意 OpenAI 兼容大模型。检索、融合、重排与引用校验均在仓库内完成，不依赖自建索引或向量库。

---

## 目录结构

> 先看这张地图：按「入口 → 基础 → 流程 → 数据源 → 融合质检 → 可观测」分层，看目录就知道代码在哪。

```text
smart-search-agent/
├── app/                          # 后端（FastAPI）
│   ├── main.py                   # 入口：plan / search / SSE / agent / session / trace / metrics
│   ├── mcp_server.py             # 标准 MCP Server（FastMCP）：smart_search / plan_query / read_webpage
│   ├── core/                     # 基础层：配置、模型、LLM、提示词、事件、会话
│   │   ├── config.py             # 配置（全部走环境变量 / .env）
│   │   ├── models.py             # 出入参模型（含 usage / session / clarification）
│   │   ├── llm.py                # OpenAI 兼容客户端（JSON / 流式 / Function Calling / 重试限流 / Token 追踪）
│   │   ├── prompts.py            # 提示词模板（改写+澄清 / 指代消解 / 自评 / 重排 / 引用速览）
│   │   ├── session.py            # 多轮会话存储（LRU + TTL）
│   │   └── events.py             # Agent 事件与 SSE 帧
│   ├── agent/                    # 流程层：规划 → 编排 → 工具调用 → 各阶段实现
│   │   ├── optimizer.py          # ① 规划：改写 + 路由 + 模糊澄清 + 多轮指代消解
│   │   ├── orchestrator.py       # 编排门面：SearchOrchestrator（plan/search/stream）+ LRU 缓存
│   │   ├── tools.py              # 原生 Function Calling 动态工具调用 Agent（ToolAgent）
│   │   ├── stages/               # ②~⑥ 各阶段，按执行顺序排列
│   │   │   ├── state.py          # 请求级中间状态（通道 / 阶段耗时 / 用量 / 会话）
│   │   │   ├── retrieve.py       # ② 召回：多搜索源并发执行、博查兜底、结果预处理
│   │   │   ├── fuse.py           # ③ 融合：BM25 通道 + RRF 融合
│   │   │   ├── refine.py         # ④ 自评补检：判定是否充分 → 生成补检方向
│   │   │   ├── rerank.py         # ⑤ 重排：来源加分、时效降权、分数线过滤
│   │   │   └── summarize.py      # ⑥ 速览：按需正文深读 + 流式生成 + 引用校验 + 引用体检
│   │   ├── reviewer.py           # 自评与速览的模型调用（judge / summarize）
│   │   └── ranker.py             # 重排后端：LLM / 博查语义排序（并发安全）
│   ├── sources/                  # 数据源适配器
│   │   ├── base.py               # 公共工具：URL 归一化去重、域名、SourceError
│   │   ├── searxng.py            # 网页·SearXNG（主路，节流 + 熔断 + 召回快照）
│   │   ├── bocha.py              # 网页·博查（可选第二路 + 语义重排）
│   │   ├── providers.py          # 可插拔扩展搜索源（Tavily / 智谱 / 千帆 / Serper / Brave / GitHub）
│   │   ├── reader.py             # 网页正文深读（三层降级 + SSRF 防护 + 注入隔离）
│   │   ├── picture.py            # 图片·百度 + 360（公开 JSON 直连）
│   │   ├── posts.py              # 站内文章（可选，走 ES REST）
│   │   └── users.py              # 站内用户（可选，走 pymysql）
│   ├── pipeline/                 # 检索后处理（纯算法，不发网络请求）
│   │   ├── fusion.py             # RRF 多路融合 + 转载去重
│   │   ├── bm25.py               # BM25 内容相关性通道
│   │   ├── authority.py          # 来源五级判定
│   │   ├── citation_audit.py     # 引用体检
│   │   └── guard.py              # 不可信内容扫描（Prompt 注入）
│   └── observability/            # 可观测性
│       ├── trace.py              # span 级 Trace
│       └── metrics.py            # p50 / p95 + Token 成本聚合指标
├── tests/                        # 单元测试（20 条覆盖核心管线、并发隔离、多源与 Tool Calling）
├── web/                          # 前端（Vue 3 CDN，零构建）
├── eval/                         # 离线检索与端到端评测 + record & replay 快照
├── searxng/                      # SearXNG 配置与补丁（docker 挂载）
├── docs/                         # 文档截图
├── Dockerfile                    # 应用本体镜像
├── docker-compose.yml            # 一键拉起 SearXNG + App
├── pyproject.toml                # 依赖与工程配置
├── .env.example                  # 环境变量样例
└── README.md
```

---

## 1. 项目概述

### 1.1 问题与目标

传统搜索框要求用户自己完成三件事：准确表达关键词、判断该去哪里搜、从结果列表中辨别哪条可信。本项目的目标是把这三步前移到系统侧，并围绕三项工程目标设计：

1. **可解释**：每个阶段的状态、耗时与输入输出都可见，不做黑箱式"一键搜索"；
2. **可验证**：检索质量与答案质量都用可复现的指标度量，而不是主观判断；
3. **可降级**：大模型、免费检索源任一不可用时，链路按预设策略降级，而不是整体失败。

### 1.2 核心能力

| 能力 | 说明 |
|---|---|
| 查询改写与问题分解 | 一句话拆成 3~5 个方向，带改写 / 问题分解 / 回退原理 / 站点限定 / 方案对比五类策略标签 |
| 数据源路由 | 规划阶段给出推荐检索范围与理由，用户可覆盖 |
| 多路召回 + RRF 融合 | 每个方向作为独立召回通道参与融合，命中路数与名次共同决定排序 |
| 检索质量自评与补检 | 候选不足时把缺口转成新检索式补检一轮，受轮数与时间预算双重约束 |
| AI 重排与速览 | 逐条打 0~100 匹配分并给出推荐理由；速览强制携带可跳转的引用编号 |
| 引用体检 | 在编号合法的基础上，进一步识别同源转载、声称官方但未引用官方来源、主体与域名错位 |
| 不可信内容防护 | 第三方内容统一按不可信处理，注入特征命中后标记并在排序中降权 |
| 可插拔多搜索源 | 除 SearXNG + 博查外，内置 Tavily / 智谱 / 千帆 / Serper / Brave / GitHub 六路适配器，填 Key 即启用 |
| 网页正文深读 | 按需并发深读 Top-K 网页（L1 直连 + L2 Reader 兜底 + L3 摘要回退），内置 SSRF 与注入防护 |
| 多轮会话与澄清 | LRU+TTL 会话记忆、追问指代消解、模糊意图自动反问澄清 |
| 动态工具调用与 MCP | 原生 OpenAI Function Calling Agent（`/api/agent/run`）与标准 MCP Server（`app/mcp_server.py`） |
| 图片独立通道 | 百度 / 360 双源直连公开 JSON，单独融合排序，不与网页混排 |
| 可观测性与工程质量 | SSE 事件流、span 级 Trace、p50/p95 与请求级 Token 成本统计、429 弹性重试、20 条单元测试 |

### 1.3 效果概览

| 指标 | 结果 | 口径 |
|---|---|---|
| Strict Hit@10 | 25.0% | 24 条检索集，只认一手文档 |
| Loose Hit@10 | 100% | 一手或高质量二手均算命中 |
| 端到端要点覆盖率 | 74.5% | 50 条样本、98 个必答要点 |
| 端到端条级全中率 | 56.0% | 一条答案覆盖全部要点才算对 |
| 端到端 p50 / p95 | 4.1s / 5.2s | 含重排与速览生成 |

### 1.4 技术栈

| 层 | 选型 | 说明 |
|---|---|---|
| 后端 | Python 3.12 + FastAPI | 原生 async，SSE 直接以生成器返回 |
| 前端 | Vue 3（CDN） | 无构建步骤，静态文件即可部署 |
| 检索 | SearXNG | 聚合搜狗、360 等免费引擎，开启 JSON API |
| 检索（第二路） | 博查 Web Search | 境内可直连，响应格式兼容 Bing |
| 大模型 | 任意 OpenAI 兼容接口 | DeepSeek / 通义百炼 / 硅基流动 / 本地 Ollama 均可 |
| 部署 | Docker Compose | 仅用于拉起 SearXNG，应用本身为单进程 |

---

## 2. 系统架构

### 2.1 处理流程

```text
用户输入一句话
   │
   ▼
① 规划    查询改写 / 问题分解 / 数据源路由          agent/optimizer.py
   │      → 3~5 个可选方向 + 推荐检索范围与理由
   ▼
② 召回    每个方向并发检索：SearXNG（搜狗 / 360）、博查、图片   agent/stages/retrieve.py
   │      → 候选入队，SSE 先推送 results.partial，不等大模型
   ▼
③ 融合    RRF + BM25 通道 → 转载去重 → 来源分级      agent/stages/fuse.py → pipeline/fusion.py
   │
   ▼
④ 自评    判断 sufficient / partial / poor           agent/stages/refine.py → reviewer.py
   │      不足且未超预算 → 生成新检索式补检一轮
   ▼
⑤ 重排    按匹配度打 0~100 分并给出推荐理由          agent/stages/rerank.py → ranker.py
   │
   ▼
⑥ 生成    流式速览，强制 [n] 引用；编号校验 + 引用体检  agent/stages/summarize.py
   │
   ▼
结果页：Agent 轨迹 / AI 速览 / 网页列表 / 图片网格
```

### 2.2 模块划分

| 文件 / 目录 | 职责 |
|---|---|
| `app/main.py` | FastAPI 入口：plan / search / SSE / trace / metrics / health |
| `app/core/` | 基础层：配置 `config.py`、模型 `models.py`、LLM `llm.py`、提示词 `prompts.py`、事件 `events.py` |
| `app/agent/optimizer.py` | ① 规划：一句话 → 带策略的多个搜索方向 + 路由建议 |
| `app/agent/orchestrator.py` | 编排门面：`SearchOrchestrator`（plan / search / stream）、缓存、指标与异常兜底 |
| `app/agent/stages/` | ②~⑥ 各阶段：`state.py` 中间状态、`retrieve.py` 召回、`fuse.py` 融合、`refine.py` 自评补检、`rerank.py` 重排、`summarize.py` 速览 |
| `app/agent/reviewer.py` | 自评与速览的模型调用（judge / summarize）+ 引用校验工具 |
| `app/agent/ranker.py` | 重排后端：LLM 打分 / 博查语义排序 |
| `app/sources/` | 召回适配器：searxng / bocha / picture / posts / users |
| `app/pipeline/fusion.py` | RRF 多路融合 |
| `app/pipeline/bm25.py` | BM25 内容相关性通道 |
| `app/pipeline/authority.py` | 来源五级判定，输出 `tier` 与 `tier_reason` |
| `app/pipeline/citation_audit.py` | 引用体检：转载合并、官方声称核验、主体核对 |
| `app/pipeline/guard.py` | 不可信内容扫描（Prompt 注入） |
| `app/observability/` | `trace.py` span 级 Trace；`metrics.py` p50 / p95 聚合指标 |
| `web/` | 无构建前端（Vue 3 CDN） |

### 2.3 关键设计

**多路召回与 RRF 融合。** 每个改写方向、每个检索源都是一条独立通道，按 `RRF(d) = Σ w / (k + rank)` 计算融合分（默认 k=60）。相比"按 URL 去重、保留最先出现的一条"，该方式同时利用名次与命中路数：被越多通道召回、且在各自通道内排名越靠前的候选，融合分越高。

**BM25 内容相关性通道。** RRF 只融合名次，不判断内容。上游把一篇主题无关的文章排在前面时，融合分依旧会高。BM25 以中文 bigram 在本次召回集内重新计算相关性，作为独立通道参与融合，权重由扫参确定（默认 0.3）。该通道只改善排序，不扩大召回覆盖面。

**检索质量自评与有界补检。** 召回结束后由模型判断候选是否足以回答问题，结论为 sufficient / partial / poor。非 sufficient 且未超出 `MAX_REFINE_ROUNDS` 与 `TIME_BUDGET` 时，把缺口转写成新的检索式再召回一轮；预算耗尽则直接进入重排。

**引用校验与引用体检。** 速览中的 `[n]` 引用由程序生成并校验，越界编号直接剔除。在此基础上，`citation_audit.py` 用纯规则再查三类问题：摘要高重合视为同源转载并合并计数、出现"官方 / 权威 / RFC"等措辞但引用全为社区来源、断言主体与引用域名不匹配。结果为 `weak / mixed / solid` 三档。

**来源分级与来源成色。** `authority.py` 按五级顺序判定来源可信度：人工域名清单 → 法定披露渠道 → 通讯社与官方媒体 → 机构顶级域 → 投资者关系路径。每条结果携带等级与判定依据；速览上方统计前 k 条的来源构成，用于回答"这批候选里有没有一手来源"。

**不可信内容防护。** 网页标题、摘要与正文全部来自第三方，进入提示词前统一包进 `<untrusted-N>` 边界，并在 system prompt 中声明其中指令不得执行。命中注入特征的条目会打标、前端提示，并在重排阶段降权。

**熔断、降级与状态可视化。** SearXNG 连续失败后进入冷却期，冷却期间状态由 `/api/health` 暴露，顶栏不再显示"就绪"；免费源全部返回空时，博查自动扩展到所有方向。同一来源的多轮失败会合并为一条提示，避免轨迹被重复错误刷屏。

---

## 3. 功能说明

### 3.1 三段式交互

| 阶段 | 页面内容 | 可操作项 |
|---|---|---|
| 输入 | 输入框、最近搜索、示例问题 | 回车或点击开始，由模型完成理解 |
| 选项 | 意图摘要、路由建议、3~5 个方向（策略标签 / 关键词 / 意图 / 偏好 / 理由）、检索范围 | 勾选方向、改关键词、切换网页 / 图片 / 重排 / 补检 |
| 结果 | Agent 轨迹、来源成色、AI 速览、引用体检、网页列表、图片网格 | 点击引用跳转、展开调试信息、查看 trace 与聚合指标 |

### 3.2 图片搜索

图片使用独立通道，不与网页结果混排：

```text
改写方向 ─┬─ 图片·百度 ─┐
          └─ 图片·360  ─┴─ RRF（图片内部） ─→ 取前 PICTURE_COUNT 张
```

设计要点：

1. **双源直连公开 JSON，不需要密钥**：百度 `image.baidu.com/search/acjson` 与 360 `image.so.com/j`，均需携带对应站的 `Referer`；
2. **以原图地址作为去重键**：同一篇文章常包含多张图片，若用来源页作 key，多张图会被 RRF 误判为重复项合并；来源页存放在 `extra.origin`，仅用于展示；
3. **不参与重排与引用**：图片融合分与网页匹配分不在同一量纲，混排会相互挤占，因此结果按 `网页候选[:page_size] + 图片[:picture_count]` 拼接，重排与 `[n]` 编号只作用于网页；
4. **URL 合法性校验**：百度返回的部分图片地址为加密串而非可访问链接，写入结果前校验 `http(s)://` 前缀，避免前端将其解析为相对路径。

```ini
PICTURE_ENABLED=true
PICTURE_COUNT=8
```

### 3.3 可观测性

- **SSE 事件流**：`run.started` → `step.started` / `tool.completed` → `results.partial` → `summary.delta` → `run.completed`，前端在召回结束后立即渲染结果，不必等待大模型；
- **Trace**：一次搜索记录为一棵 span 树，每个 span 包含 `latency_ms` 与 `result_size`，用于定位是哪一跳变慢；
- **Metrics**：进程内环形缓冲聚合 p50 / p95，`/api/metrics` 直接返回；
- **可中断**：前端通过 `fetch` + `AbortController` 读流，点击停止会真实断开连接，服务端生成器随之取消。

---

## 4. 快速开始

### 4.1 环境要求

- Docker（运行 SearXNG）
- [uv](https://docs.astral.sh/uv/)（Python 包管理，会自动安装 Python 3.12）
- 一个 OpenAI 兼容的大模型 API Key
- 可选：博查 API Key（第二路网页召回，[open.bochaai.com](https://open.bochaai.com)）

### 4.2 配置

```bash
cd smart-search-agent
cp .env.example .env
# 编辑 .env，至少填写 LLM_API_KEY
```

最关键的三行：

```ini
LLM_BASE_URL=https://api.deepseek.com/v1
LLM_API_KEY=sk-你的key
LLM_MODEL=deepseek-chat
```

### 4.3 启动 SearXNG

```bash
docker compose up -d
```

验证 JSON 接口可用（必须返回 JSON 而非 HTML）：

```bash
curl "http://127.0.0.1:8888/search?q=test&format=json" | head -c 200
```

若返回 403 或 HTML，检查 `searxng/settings.yml` 中 `server.limiter: false` 且 `search.formats` 包含 `json`，修改后执行 `docker compose restart`。

### 4.4 启动服务

```bash
uv sync
uv run uvicorn app.main:app --reload --port 8102
```

访问 <http://127.0.0.1:8102>。

前端通过 `unpkg.com` 加载 Vue 3。离线环境需将 `vue.global.prod.js` 下载至 `web/` 目录，并修改 `web/index.html` 的 script 地址。

---

## 5. API 说明

### 5.1 端点

| 方法 | 路径 | 用途 |
|---|---|---|
| POST | `/api/plan` | 提示词优化 + 路由，返回可选方向 |
| POST | `/api/search` | 一次完整检索，返回结果与步骤记录 |
| POST | `/api/search/stream` | 同上，以 SSE 事件流返回 |
| POST | `/api/agent/run` | 原生 Function Calling 动态工具调用入口（自主选工具 / 澄清） |
| GET | `/api/session/{session_id}` | 查看多轮会话历史与引用归档 |
| DELETE | `/api/session/{session_id}` | 清空指定会话 |
| GET | `/api/trace/{run_id}` | 单次运行的 span 级耗时与 Token 用量 |
| GET | `/api/metrics` | 聚合指标（p50 / p95 / Token 消耗与估算成本） |
| GET | `/api/health` | 依赖状态与功能开关 |

```bash
# 1) 提示词优化 + 路由
curl -s http://127.0.0.1:8102/api/plan \
  -H 'Content-Type: application/json' \
  -d '{"text":"spring boot 3 升级踩了什么坑"}' | python3 -m json.tool

# 2) 检索 + 重排（一次性返回全量结果）
curl -s http://127.0.0.1:8102/api/search \
  -H 'Content-Type: application/json' \
  -d '{"query":"Spring Boot 3 升级 迁移 踩坑","sources":["web"],"rerank":true}' \
  | python3 -m json.tool

# 3) 检索（SSE 事件流）
curl -N -X POST http://127.0.0.1:8102/api/search/stream \
  -H 'Content-Type: application/json' \
  -d '{"query":"Spring Boot 3 升级 踩坑","queries":["Spring Boot 3 迁移指南"],"sources":["web"]}'

# 4) Trace 与聚合指标
curl -s http://127.0.0.1:8102/api/trace/<run_id> | python3 -m json.tool
curl -s http://127.0.0.1:8102/api/metrics | python3 -m json.tool

# 5) 健康检查
curl -s http://127.0.0.1:8102/api/health | python3 -m json.tool
```

`/api/search` 的 `queries` 支持传入多个方向。多个 query 不做简单去重，而是各自作为一条召回通道参与 RRF 融合：被越多方向命中、且在各方向内排名越靠前，融合分越高。

### 5.2 SSE 事件

| 事件 | 载荷 | 用途 |
|---|---|---|
| `run.started` | `run_id` / `queries` | 开始一次运行 |
| `step.started` | `step` / `round` | 阶段开始 |
| `tool.completed` | `tool` / `query` / `count` / `latency_ms` | 单路召回返回 |
| `results.partial` | `results` / `candidates` | 召回结束后立即渲染，不等大模型 |
| `summary.delta` | `text` | 速览逐字追加 |
| `run.completed` | 与 `/api/search` 响应体一致 | 定稿 |
| `run.failed` | `error` | 失败 |

---

## 6. 配置项

### 6.1 大模型

| 变量 | 默认 | 说明 |
|---|---|---|
| `LLM_BASE_URL` | `https://api.deepseek.com/v1` | 任意 OpenAI 兼容地址 |
| `LLM_API_KEY` | 空 | 留空时降级为本地规则拆分关键词 |
| `LLM_MODEL` | `deepseek-chat` | 模型名 |
| `LLM_TEMPERATURE` | `0.2` | 低温度以保证 JSON 输出稳定 |

### 6.2 检索与融合

| 变量 | 默认 | 说明 |
|---|---|---|
| `SEARXNG_URL` | `http://127.0.0.1:8888` | 与 compose 端口一致 |
| `SEARXNG_MIN_INTERVAL` | `0.6` | 两次 SearXNG 请求的最小间隔（秒），设 0 关闭 |
| `CANDIDATES_PER_QUERY` | `10` | 每个方向取前 N 条候选 |
| `RERANK_CANDIDATES` | `30` | 送入重排的最大条数（控制 token） |
| `RESULT_TOP_N` | `10` | 最终展示条数 |
| `CACHE_TTL` | `600` | 相同 query 的结果缓存秒数 |
| `RRF_K` | `60` | RRF 的 k 值，越大则低名次权重越平 |
| `BM25_ENABLED` | `true` | 是否启用 BM25 通道 |
| `BM25_WEIGHT` | `0.3` | BM25 通道权重，设 0 等价于关闭 |
| `AUTHORITY_BOOST` | `true` | 来源等级与时效参与排序（官方 +8 / 规范 +6 / 仓库 +4 / 农场 -15） |
| `TITLE_DEDUPE` | `true` | 按标题指纹合并转载（归一化后不少于 10 字才启用） |
| `MIN_KEEP_SCORE` | `40` | 候选充足时丢弃低于该分数的条目 |
| `PICTURE_ENABLED` | `true` | 图片通道开关 |
| `PICTURE_COUNT` | `8` | 结果页最多展示图片数 |

### 6.3 Agent Loop

| 变量 | 默认 | 说明 |
|---|---|---|
| `MAX_REFINE_ROUNDS` | `1` | 自评不足时最多补检轮数，设 0 关闭 |
| `TIME_BUDGET` | `40` | 单次搜索时间预算（秒），超出即出结果 |
| `RERANK_BATCH_SIZE` | `12` | 重排分批大小，超过 12 条模型开始漏评 |

### 6.4 可观测性

| 变量 | 默认 | 说明 |
|---|---|---|
| `TRACE_CAPACITY` | `300` | 进程内保留的 run 数 |
| `RECALL_CACHE_DIR` | 空 | 召回快照目录，设置后同 query 直接读盘，用于可复现的 A/B 评测 |

### 6.5 可选数据源

| 变量 | 默认 | 说明 |
|---|---|---|
| `BOCHA_API_KEY` | 空 | 博查 Key，填写后启用第二路网页召回 |
| `BOCHA_ALL_QUERIES` | `false` | 默认只让博查跑第一个方向；源间对比时设为 `true` |
| `BOCHA_BASE_URL` | `https://api.bochaai.com/v1` | 博查接口地址 |
| `BOCHA_TIMEOUT` | `20` | 博查超时（秒） |
| `ES_URL` | 空 | 填写后启用站内文章检索（ES REST） |
| `MYSQL_DSN` | 空 | 填写后启用站内用户检索（pymysql） |

启用站内用户需额外安装依赖：

```bash
uv sync --extra legacy
```

---

## 7. 评测

### 7.1 实验设计

两套评测集分别度量检索层与答案层：

| 评测集 | 规模 | 度量对象 | 指标 |
|---|---|---|---|
| `eval/queries.jsonl` | 24 条 | 正确文档是否进入前 10 | Strict / Loose 双口径 Hit@10、MRR、p50 / p95 |
| `eval/e2e_set.jsonl` | 50 条、98 个必答要点 | 最终速览是否答到要点 | 要点覆盖率、条级全中率、越界率 |

Strict 只认一手文档（官方站、原始论文、作者本人博客）；Loose 将高质量二手总结（技术社区高赞内容）也计入命中。检索侧设置三组配置，差值即各环节增量：

| 配置 | 组成 | 验证目标 |
|---|---|---|
| `baseline` | 原文单 query，不重排、不补检 | 相当于普通搜索框 |
| `rewrite` | 多方向召回 + RRF，不重排 | 改写与融合本身的收益 |
| `full` | 叠加自评补检与 AI 重排 | 补检与重排的增量 |

样本量说明：24 条样本下每条占 4.17pp，单条翻转即构成"提升"，因此 4pp 量级的差异只作为方向性结论；MRR 等连续指标与两条以上的变化才视为可信。

### 7.2 检索效果

交付配置实测（24 条，SearXNG + 博查双源）：

| 配置 | Strict Hit@10 | Strict MRR | Loose Hit@10 | Loose MRR | p50 | p95 |
|---|---|---|---|---|---|---|
| `baseline` | 0.00% | 0.000 | 100.00% | 0.917 | 45ms | 243ms |
| `rewrite` | 4.17% | 0.042 | 100.00% | 0.917 | 49ms | 161ms |
| `full` | 25.00% | 0.250 | 100.00% | 0.854 | 6326ms | 7321ms |

该轮开启召回快照，前两组的耗时仅含本地计算，不代表真实延迟；`full` 组的 6.3s 接近真实，瓶颈在重排（约 4s）。关闭快照走上游时，端到端 p50 约 6.5s、p95 约 10.9s。

结论：

1. **召回链路本身没有缺口**：三组 Loose Hit@10 均为 100%，答案总能找到，问题在于排序与来源质量。
2. **Strict 的提升来自源与排序的组合**：单靠改写仅从 0 提升到 4.17%；BM25 的术语精确匹配叠加博查的中文索引后达到 25%。剩余缺口属于检索源覆盖问题——`vuejs.org`、`docs.python.org` 等站点在所用索引中覆盖不足，继续调整排序无法弥补。
3. **重排是双刃剑**：Strict 达到最高的同时，Loose MRR 从 0.917 降至 0.854。重排把"看起来权威"的结果前移，把"可读性好"的结果后移。需要引用溯源时开启重排，需要快速理解时关闭。
4. **延迟主要来自大模型**：约 4s 消耗在重排，检索与融合为几十毫秒量级，因此 `TIME_BUDGET` 与 `MAX_REFINE_ROUNDS` 是必要的硬约束。

### 7.3 消融实验

以同一批 SearXNG 召回快照为底，逐项开关后观察 `full` 组：

| 组 | BM25 权重 | 博查 | Strict Hit@10 | Loose MRR | p95 |
|---|---|---|---|---|---|
| ① | 关 | 关 | 8.33% | 0.889 | 5920ms |
| ② | 0.6 | 关 | 12.50% | 0.795 | 9670ms |
| ③ | 0.6 | 开 | 20.83% | 0.896 | 7917ms |
| ④ 交付 | 0.3 | 开 | 25.00% | 0.854 | 7321ms |

- BM25 带来 +4.2pp Strict，但压低 Loose MRR（0.889 → 0.795）：术语精确匹配提升的是"标题恰好包含关键词"的页面，不一定是最好读的一篇。权重经 0 / 0.3 / 0.6 / 1.0 扫参后取 0.3。
- 博查带来 +8.3pp Strict 与 +0.10 Loose MRR，是本轮单项收益最大的一格。
- 两者叠加 +16.7pp，同时 p95 从 9.7s 回落至 7.3s：付费源响应更快，少一轮超时即可节省数秒。

### 7.4 端到端答案质量

| 配置 | 要点覆盖率 | 条级全中率 | 越界率 | p50 | p95 |
|---|---|---|---|---|---|
| 重排 + 自评补检（交付配置） | **74.5%** | **56.0%** | 2.0% | 4123ms | 5167ms |
| 重排，关闭补检（对照） | 73.5% | 52.0% | 2.0% | 3494ms | 4360ms |

同一批样本下，补检多命中 2 条、多耗 0.6s；50 条样本下单条翻转即 2pp，该差距处于噪声范围内。分类型看，选型对比类 71% / 43%、官方文档类 78% / 61%、排错类 70% / 53%，对比类受益最明显（+7pp），因为多方向召回补充的正是"另一个方案怎么说"。

裁判与生成使用同一模型，存在"差不多答到了"的倾向。因此评测要求裁判先摘出答案原句再判定覆盖，且该句必须在速览中真实存在（统一去空白与标点后，按最长公共子串判定）。声称覆盖但无法摘出原句的一律记为未覆盖。

### 7.5 迭代记录

**重排分批、来源等级与转载去重。** 同一批 24 条样本、同一批候选下的前后对照：

| 组 | Strict | Loose MRR | 一手样本率 | p50 | p95 |
|---|---|---|---|---|---|
| 旧行为（单次 30 条打分） | 20.83% | 0.882 | 20.83% | 5452ms | 28427ms |
| 新行为（分批 + 等级 + 去重） | 20.83% | 0.944 | 20.83% | 3336ms | 3977ms |

- Strict 与一手样本率均未变化，说明排序侧已到上限，官方文档不在索引中，继续加权无法产生结果；
- p95 从 28.4s 降至 4.0s：30 条塞入单个 prompt 时出现过 28 秒超长响应，分批并发后最慢一条 4.2s；
- Loose MRR 从 0.882 提升至 0.944，主要来自转载去重腾出的展示名额。

**速览长度与片段截断。** 首轮端到端评测覆盖率 61%，失败样本的共性是"只罗列名词、不解释"。定位到两个参数：

1. `SUMMARY_USER` 限定 60~140 字，3 个技术要点无法容纳，输出被压缩为名词排比；
2. 送入速览的每条片段截断在 180 字，指令表与函数签名通常出现在首段之后，尚未呈现即被截断。

调整为 120~220 字、片段 300 字后，同一批样本的前后对照：

| 组 | 要点覆盖率 | 条级全中率 | p50 |
|---|---|---|---|
| 改前（140 字 / 180 字片段） | 64.3% | 40.0% | 3631ms |
| 改后（220 字 / 300 字片段） | **74.5%** | **56.0%** | 4123ms |

代价为 p50 增加 0.5s、输出长度约增加一倍。

### 7.6 复现方式

```bash
# 小样本试跑，确认服务与检索源可用
python eval/run_eval.py --limit 3

# 全量 24 条 × 3 组配置
python eval/run_eval.py

# 指定配置或后端地址
python eval/run_eval.py --modes baseline,full --base http://127.0.0.1:8102

# 端到端评测
python eval/e2e_eval.py --limit 4
python eval/e2e_eval.py
```

报告输出至 `eval/reports/report-YYYYMMDD-HHMM.{md,json}`（端到端报告为 `eval/reports/e2e-report-*.{md,json}`）。评测需注意三点：

1. **关闭结果缓存**：脚本对 `/api/search` 传入 `use_cache: false`，否则后两组会命中上一次结果，三组数据互相污染；
2. **空结果记为 error 而非 miss**：上游拦截（如搜狗 302 至验证码页）不等于未找到，计入命中率会系统性拉低指标；
3. **开跑前预检**：全量评测约产生 200 余次检索，免费引擎对同一出口 IP 敏感。脚本会先执行一次真实检索，失败则退出（退出码 2），可用 `--skip-preflight` 跳过。

为使 A/B 对照可复现，`RECALL_CACHE_DIR` 会把 SearXNG 与博查的召回结果录为快照，后续评测直接读盘，候选集完全一致，差异只来自排序逻辑：

```bash
# 首次：真实请求上游并录制快照
RECALL_CACHE_DIR=eval/recall .venv/bin/python -m uvicorn app.main:app --port 8102

# 之后：同一 query 直接读盘，更换排序策略无需重复请求上游
```

快照只记录成功召回；空结果通常是反爬拦截，保存会把脏数据带入后续评测。

### 7.7 结论与局限

1. **检索源是当前主要瓶颈**：Strict 停在 25%，一手文档不在索引内，排序再怎么优化也无法产生；继续提升应优先接入更完整的检索源。
2. **重排需要按场景开关**：它提升权威性、损失可读性，不存在对两类指标同时最优的配置。
3. **裁判与生成同源**：摘句校验能拦住"凭空声称覆盖"，但拦不住理解偏差；更严格的口径需要更换模型或引入人工抽检。
4. **样本规模有限**：24 条与 50 条的规模决定了结论的方向性，扩到上百条后才能得到更稳定的判断。

---

## 8. 检索源现状与限制

以下为实测结论，每条路径均验证过：

| 检索源 | 现状 | 处理方式 |
|---|---|---|
| 搜狗网页 | 可用；高频请求会 302 至验证码页（IP 级，约十分钟恢复） | 默认引擎 + 客户端节流 `SEARXNG_MIN_INTERVAL` |
| 360 网页 | 可用 | 默认引擎 |
| 百度网页 | 返回反爬 HTML，SearXNG 解析失败 | 不接入网页，仅使用百度图片 JSON |
| 必应网页 | 结果降级；Bing Search API 已于 2025-08-11 退役 | 不直连，第二路召回改用博查 |
| Google / DuckDuckGo / Brave | 境内直连超时 | 已禁用，有代理时可自行开启 |
| 搜狗图片 | SearXNG 引擎失效（页面结构改版） | 不使用，改为直连百度 + 360 图片 JSON |

**关于第二路网页源。** Bing Search API 退役后，替代方案是 Azure AI Foundry 的 *Grounding with Bing Search*，需 Azure 订阅且返回生成式答案而非 URL 列表，与"检索源 → 候选列表 → RRF"的链路不兼容；抓取 Bing RSS 返回的是降级结果，进入融合反而污染排序。因此第二路选用博查：境内可直连、响应格式兼容 Bing，填写 Key 即启用。

```ini
BOCHA_API_KEY=你的key
```

启用后新增一路「网页·博查」，默认只跑改写后的第一个方向以节省配额，与搜狗 / 360 一同参与 RRF。未配置时自动跳过，`/api/health` 中 `features.bocha` 为 `false`。

**免费引擎限流的处理。** 搜狗对本机高频请求返回 `302 → /captcha/...`，表现为结果条数为 0 且不报错。应对措施有三项：客户端全局节流；评测脚本将空结果单独记为 `error`；修复上游 bug——原版在 302 响应下读取 `resp.next_request`，而 `allow_redirects=False` 的响应对象没有该属性，会触发 `AttributeError` 并导致引擎崩溃。修复通过 volume 挂载 `searxng/patches/sogou.py` 覆盖容器内文件。

---

## 9. 常见问题

| 现象 | 原因与处理 |
|---|---|
| 顶部显示「SearXNG 未连接」 | 容器未启动：`docker compose ps` / `docker compose logs searxng` |
| 检索返回 403 | `settings.yml` 中 `limiter: false` 未生效，修改后需 `docker compose restart` |
| 检索报「未返回 JSON」 | `search.formats` 中缺少 `json` |
| 顶部显示「LLM 未配置」 | `.env` 中 `LLM_API_KEY` 仍为占位值；此时可用，但仅做本地规则拆分，无重排与速览 |
| 大模型返回 400 | 服务商不支持 `response_format`，代码会自动去掉该参数重试一次；仍失败则查看返回体 |
| 图片结果为空 | 检查日志中百度 / 360 两路的耗时与条数；超时或 4xx 表示该源临时限流 |
| 博查返回 403 `not enough money or package quota` | 账户额度不足，免费调用包需在控制台「资源包」页手动领取，注册不会自动到账 |
| 博查返回 401 `Invalid API KEY` | Key 复制不完整或包含多余引号 |
| 结果中出现低分项 | 低于 40 分且候选不少于 5 条时会被丢弃；阈值由 `MIN_KEEP_SCORE` 配置，过滤逻辑在 `app/agent/stages/rerank.py` |
| 结果条数很少或为 0 | 检查 `docker logs smart-search-searxng`；境内直连 Google / DuckDuckGo 会超时，默认仅启用 sogou + 360search |
| 单次搜索超过 10s | 存在未禁用的境外引擎，每次请求都在等待超时；在 `searxng/settings.yml` 中设为 `disabled: true` 后重启 |

---

## 10. 单元测试与 MCP 启动

```bash
# 运行全部 20 条单元测试
uv run python -m unittest discover -s tests -v

# 启动标准 MCP Server（需先安装可选依赖 uv add mcp）
uv run python -m app.mcp_server
```

## 11. 后续计划

- **评测集扩充**：检索集从 24 条扩展至上百条，并引入异构模型交叉裁判与人工抽检
- **本地知识库沉淀**：将多轮会话中确认的高价值网页沉淀为可持久化检索的私有知识库
- **向量轻量重排**：探索本地小尺寸 Embedding 模型补充 LLM 打分，进一步压低重排成本
