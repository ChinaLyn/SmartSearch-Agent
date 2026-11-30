# SmartSearch Agent

把「人找网页」变成「AI 先把问题问清楚，再去找网页」的智能搜索。

用户输入一句口语化的需求 → 大模型改写提示词、给出 3~5 个搜索方向并判断该走哪些数据源 → 用户勾选/编辑 → 多路并发召回 → RRF 融合 → 检索质量自评（不够就自动补检一轮）→ 大模型按匹配度重排 → 带引用的 AI 速览。

全程以 SSE 事件流返回，前端有一条实时刷新的 **Agent 轨迹**，能看到每一步在做什么、花了多少毫秒。

> 由旧项目 `yuso`（Vue3 + Spring Boot + Elastic Stack 聚合搜索）改造而来。
> 改造原因：旧栈偏「多数据源聚合」，本需求的重点是「语义理解 + 结果质量」，Python 生态更顺手，且不再需要 MySQL/ES 作为主链路。

---

## 效果

三个界面状态：

1. **输入**：一个输入框 + 最近搜索；
2. **选项**：AI 把一句话拆成 3~5 个搜索方向，每个方向带**策略标签**（改写 / 问题分解 / 回退原理 / 站点限定 / 方案对比）、优化后的关键词、意图、偏好（官方文档 / 教程 / 时间范围 / 指定站点），可勾选、可改词；顶部还有一行**路由建议**（这次该搜网页还是站内文章，以及理由）；
3. **结果**：
   - **Agent 轨迹**：多路召回 → 融合 → 质量自评 →（补救检索）→ AI 重排 → 生成速览，每步带状态与耗时，可展开看 span 级 trace；
   - **AI 速览**：带 `[n]` 引用，点一下跳到对应结果并高亮；越界引用由程序自动剔除；
   - **结果列表**：序号、标题、域名、原始引擎（via sogou）、被几路召回命中、摘要、0~100 匹配分、一句 AI 推荐理由；
   - 命中提示注入特征的页面会打黄条提示，并已按不可信内容降权处理。
   - **图片区**：网页结果下方一组 3 列网格，右上角标引擎（百度 / 360），底部标来源域与尺寸，点图直接开原图。

---

## 搜图

图片走**独立通道**，不与网页混排：

```
改写方向 ─┬─ 图片·百度 ─┐
          └─ 图片·360  ─┴─ RRF（图片内部） ─→ 单独取前 PICTURE_COUNT 张
```

- **双源直连公开 JSON，不需要 key**
  - 百度 `https://image.baidu.com/search/acjson`（需 `Referer: https://image.baidu.com/`）
  - 360 `https://image.so.com/j`（需 `Referer: https://image.so.com/`）
- **同一张图被两路命中会合并加分**：`ResultItem.url` 存的是**原图地址**（每张图唯一），而不是来源页 —— 一篇文章里往往有好几张图，用来源页当 key 会让它们互相当成重复项被 RRF 合并掉；来源页放在 `extra.origin`，只用于展示。
- **图片不进重排、不进引用**：图片的融合分和网页的匹配分不在同一量纲，混在一起排会让图片挤掉网页、或反过来。所以 `orchestrator` 里是 `results = 候选[:page_size] + 图片[:picture_count]`，重排和 `[n]` 引用编号都只作用在网页上。
- 前端：`<a href="pic.extra.original">` 点击开原图，hover 的 tooltip 里带来源页地址。

配置：

```ini
PICTURE_ENABLED=true
PICTURE_COUNT=8
```

只搜图、不跑网页检索：

```bash
curl -s http://127.0.0.1:8102/api/search \
  -H 'Content-Type: application/json' \
  -d '{"query":"Vue 3 响应式原理","sources":["picture"],"rerank":false,"summarize":false}' \
  | python3 -c "import json,sys; d=json.load(sys.stdin); print(len(d['results']),'张')"
```

> 为什么不走 SearXNG 的图片引擎：`sogou images` 靠正则 `window.__INITIAL_STATE__` 取数，搜狗改版后该变量只剩路由信息，引擎返回 0 条；`bing images` 结果与 query 无关。直连百度/360 反而更稳。
>
> 另一个坑：百度的 `fromURL` / `objURL` 是加密串（形如 `ippr_z2C$qAzdH3F...`），不是可访问链接。若不做 `http(s)://` 前缀校验，它会变成相对路径打到本地后端，点开就是 404。

---

## 检索源：现状与限制

这一节是**实测结论**，不是推测。每条路都跑过。

### 结论速查

| 想接的源 | 现状 | 本项目怎么处理 |
|---|---|---|
| 搜狗网页 | 可用；但高频请求会 `302` 到验证码页（IP 级，十分钟量级恢复） | 默认引擎 + 客户端节流 `SEARXNG_MIN_INTERVAL` |
| 360 网页 | 可用 | 默认引擎 |
| 百度网页 | 返回反爬 HTML，SearXNG 侧 `parsing error` | 不做网页，只做**百度图片**（JSON 直连） |
| 必应网页 | 结果降级；且 Bing Search API 已于 **2025-08-11 退役** | 不直连；第二路召回改用博查（响应兼容 Bing 格式） |
| Google / DuckDuckGo / Brave | 境内直连超时 | 已 `disabled`；有代理可自行打开 |
| 搜狗图片 | SearXNG 引擎已失效 | 不用，直连百度 + 360 图片 JSON |
| **Safari** | **Safari 是浏览器，不是搜索引擎**，没有自己的索引，默认走 Google | 没有可接入的对象 |

### 为什么「加个 bing 源」不是加一行配置

1. **Bing Search API 于 2025-08-11 退役**。替代品是 Azure AI Foundry 的 *Grounding with Bing Search*，需要 Azure 订阅，且返回的是「带引用的生成式答案」而不是原始 URL 列表，对不上「搜索源 → 候选列表 → RRF」这条链路。
2. **抓 RSS 也没用**。`https://cn.bing.com/search?q=...&format=rss` 能返回 200，但对本机出口 IP 是**降级结果**：实测搜「React 19 新特性」返回的全是 React 入门教程。降级结果进 RRF 会污染融合分，比没有更糟。
3. **Google Custom Search JSON API 对新客户已关闭**，存量用户须在 2027-01-01 前迁移。

所以本项目给的是第二条路：**博查（Bocha）**——境内可直连、响应格式兼容 Bing 的搜索 API，填 key 即启用：

```ini
BOCHA_API_KEY=你的key      # 注册：https://open.bochaai.com （有免费额度）
```

启用后 `_build_jobs` 会多一路「网页·博查」，只跑改写后的第一个方向（省配额），与搜狗/360 一起进 RRF。没配 key 时自动跳过，`/api/health` 里显示 `features.bocha=false`。

### 免费引擎被限流时会发生什么

搜狗对本机高频请求返回 `302 → https://www.sogou.com/captcha/...`。表现是**结果条数为 0，不报错**。本项目做了三件事：

1. `app/sources/searxng.py` 全局节流：两次请求至少间隔 `SEARXNG_MIN_INTERVAL`（默认 0.6s），跨请求生效；
2. 评测脚本把「检索源返回 0 条」单独记为 `error`，而不是静默算作未命中 —— 否则限流会把指标拉低，让人误以为是算法退化；
3. 修了上游一个 bug：`searxng/patches/sogou.py` 通过 volume 挂载覆盖容器内文件。原版在 302 时直接读 `resp.next_request`，而 `allow_redirects=False` 的响应对象没有这个属性，`AttributeError` 会让整个 sogou 引擎 `unexpected crash`。

---

## 链路设计（对应 AI 知识讲义）

| 讲义概念 | 本项目落地 | 在哪看 |
|---|---|---|
| 3.1 查询改写 / 问题分解 | `agent/optimizer.py` 生成带 `strategy` 的多个方向 | 选项页策略标签 |
| 3.2 路由（Routing） | `plan` 阶段输出 `route` + 理由 | 选项页「AI 建议检索」 |
| 3.3 多路召回 + RRF 融合 | `app/fusion.py`，`RRF(d)=Σ w/(k+rank)`，k=60 | 结果「命中 N 路」 |
| 3.3 CRAG 式自评 | `agent/reviewer.py` 判断 sufficient / partial / poor | 轨迹「质量自评」 |
| 3.3 纠错检索 | 自评不过时把缺口变成新检索式再搜一轮（受 `MAX_REFINE_ROUNDS` 与时间预算约束） | 轨迹「补救检索」 |
| 3.6 Citation | 速览强制带 `[n]`，程序校验编号是否存在 | 速览引用与跳转 |
| 3.6 引用体检 | `app/citation_audit.py`：编号合法之后，再查「同源转载」「声称官方却无官方引用」「机构名与引用域名错位」 | 速览下方「引用体检」 |
| 3.6 网页 Prompt 注入 | 候选包 `<untrusted-N>` + `app/guard.py` 特征扫描 | 结果黄色警示条 |
| 4.4 Agent Loop | 显式循环 + 停止条件（轮数 / 时间预算 / 自评结论） | 轨迹条数 |
| 6.3 Agent UI 事件模型 | `run.started / step.started / tool.completed / results.partial / summary.delta / run.completed` | `/api/search/stream` |
| 7.2 Trace | `app/trace.py`，每个 span 记 latency_ms / result_size | 页面「调试 → 查看本次 trace」 |
| 7.2 Metrics | `app/metrics.py`，重点看 p50 / p95 | `/api/metrics` |
| — 来源分级 | `app/authority.py`：5 级判定（清单 → 法定披露 → 通稿源头 → 机构域名 → IR 路径），每条结果带 `tier` + `tier_reason` | 结果卡片上的等级徽标（hover 看依据） |
| — 结果集成色 | 统计前 k 条的来源构成，回答「这批里有没有一手来源」 | 速览上方的「来源成色」条 |
| — 熔断与兜底 | SearXNG 连续失败即冷却；免费源全空时博查自动跑满所有方向 | 轨迹里的 `failover` 步骤 |
| — 源故障可视 | 同一源失败跨轮合并成一句；`/api/health` 暴露 `searxng_state`，熔断时顶栏不再显示「就绪」 | 警告条 / 顶栏状态胶囊 |

---

### 「官方」是怎么判的

五级判定，越靠前越可信：

| 顺序 | 规则 | 为什么可信 | 例子 |
|---|---|---|---|
| 1 | 人工域名清单 | 最精确，可单独修某一条 | `vuejs.org`、`spring.io`、`imf.org` |
| 2 | 法定披露渠道 | 披露是法律义务，比公司官网自述更硬 | 巨潮资讯、上交所、SEC EDGAR |
| 3 | 通讯社 / 官方媒体 | 新闻场景里它们就是通稿源头 | 新华社、路透、美联社 |
| 4 | 机构顶级域 | 注册时就要资质，伪造不了（只能证明「是政府/高校的站」，不证明「这条是它发的」） | `.gov.cn`、`.edu.cn`、`.ac.uk` |
| 5 | 投资者关系路径 | 覆盖域名表列不完的公司 | `ir.` 子域、`/investors`、`/annual-reports` |

命中后每条结果会带一个 `tier_reason`，前端徽标 hover 能直接看到依据：「机构域名（.gov.cn，未核验发布方）」「交易所/监管法定披露」「公司投资者关系页（企业自述）」。

**为什么不做到「真认证」**：whois 在 GDPR 之后大面积脱敏、HTTPS 证书的组织字段免费证书根本没有、页面自称「官网」谁都能写。这三样投入产出比都差。

**边界**：域名只能回答「这是谁的站」，回答不了「这句话对不对」。`nvidia.com` 对「CUDA 怎么写」是官方，对「AI 芯片市场份额」就不是——所以 `citation_audit` 还要在断言层再查一遍「声称官方却引用二手」。

---

### 为什么编号校验不够：一次实测

同一条查询（Redlock 争议）的速览里，程序侧实际看到的漏洞有两类：

| 速览原文 | 只查编号 | 加引用体检 |
|---|---|---|
| 「宣称互斥、避免死锁和容错特性 [4][7][8]」 | 通过 | [4] 华为云译文、[7] CSDN、[8] 火伴网，三段摘要重合 57%~61% —— 3 个角标，实际只有 2 份独立证据 |
| 「Vue 3.4 起 defineModel 正式转正，是官方推荐的双向绑定写法 [2][6]」 | 通过 | 句子声称「官方推荐」，但 [2][6] 都是社区博客，一手依据（vuejs.org）压根不在候选里 |
| 「最新一期 LPR 与上月持平 [1][2][3][4][5]」（金融查询实测） | 通过 | 5 个角标指向 1 个独立来源，4 处是转载 |

第一种把「多方印证」变成假象，第二种让「官方」这个词失去依据。两者编号都合法，所以 `check_citations` 抓不到。

`app/citation_audit.py` 用纯规则做四件事，不增加一次模型调用：

1. 摘要 shingle 重合度 ≥ 45% 视为转载/翻译，用并查集把互转的引用并成一组，组数才是「独立来源」数；
2. 句子出现「官方 / 权威 / 规范 / RFC / W3C」等词，但引用全在社区/农场 → 记为「声称官方但未引用官方来源」；
3. 断言主体核对：句子点名「央行 / 国家统计局 / 证监会」等机构，引用的域名却不是它家（如「央行公布 LPR [1]」引的是地方站转载）→ 记为「提到 X 但未引用其官方发布」；
4. 按引用等级给整段一个 `weak / mixed / solid`，显示在速览下方；点「哪几句 →」能看被点名的原句。

第 3 条和第 2 条是两回事：第 2 条查「有没有官方依据」，第 3 条查「引用的是不是这句话的主语」。

这条能力只在「结果本身缺一手来源」时才看得出价值 —— 所以它经常输出 `weak`。这不是误报，是在说真话。

---

## 与博查（Bocha）架构的对标

博查的链路是：`Intent Recognition → Multimodal Indexing（Vector/Text/Graph/AI Agents 四类索引）→ Keyword/Vector Search → BM25/RRF Ranking → Semantic Ranking → Multimodal Results → LLMs`。

本项目逐格对齐，**但要先说清一个本质差异**：博查是**有索引的搜索引擎**（自建爬虫 + 向量库 + 图谱），本项目是**没有索引的搜索编排器**。图里最贵的两块（Hybrid Search 的向量库、bocha-semantic-reranker）正是他们卖的 API —— 配一个 key 就直接调用到，不需要重造。所以「达到他们水平」在本项目里的定义是：**架构同构，且每一格都能被指标验证**。

| 博查的环节 | 本项目对应 | 状态 |
|---|---|---|
| Intent Recognition / Router | `agent/optimizer.py`：intent + route + 3~5 个带策略的方向 | ✅ 对齐（只路由数据源，未路由索引类型） |
| Multimodal Indexing | 无自建索引。图片靠百度/360 双源，网页靠 SearXNG + 博查 | ❌ 本质差距 |
| Keyword / Vector Search | keyword 有（上游搜索引擎给的）；**vector 没有** | ⚠️ 半格 |
| BM25 / RRF Ranking | `app/bm25.py` 一路 BM25（中文 bigram）+ `app/fusion.py` 的 RRF | ✅ 对齐 |
| Semantic Ranking | `agent/ranker.py`：通用 LLM 打 0~100 分 + 推荐理由 | ⚠️ 效果接近，单次调用成本高于专用 reranker |
| Multimodal Results | 网页列表 + 图片网格，各自独立排序 | ✅ 对齐 |

BM25 一路为什么值得单列：RRF 只融合「名次」，不看内容。上游把一篇讲别的框架的文章排在前面，融合分照样高。BM25 用词频/逆文档频率再算一遍相关性，作为独立通道（`BM25_WEIGHT` 控制权重）参与融合，于是「标题里真出现了 `REQUIRES_NEW`」的结果多拿一票。它只作用于**本次召回集**，所以改善的是排序，不是召回覆盖面。

---

## 快速开始

### 前置

- Docker（跑 SearXNG）
- [uv](https://docs.astral.sh/uv/)（Python 包管理，会自动装 Python 3.12）
- 一个 OpenAI 兼容的大模型 API Key（DeepSeek / 通义百炼 / 硅基流动 / 本地 Ollama 都行）

### 1. 配置

```bash
cd smart-search-agent
cp .env.example .env
# 编辑 .env，至少填 LLM_API_KEY
```

`.env` 里最关键的三行：

```ini
LLM_BASE_URL=https://api.deepseek.com/v1
LLM_API_KEY=sk-你的key
LLM_MODEL=deepseek-chat
```

### 2. 启动 SearXNG

```bash
docker compose up -d
```

验证 JSON 接口是否可用（必须返回 JSON 而不是 HTML）：

```bash
curl "http://127.0.0.1:8888/search?q=test&format=json" | head -c 200
```

如果返回 403 或 HTML，检查 `searxng/settings.yml`：
- `server.limiter: false`
- `search.formats` 包含 `json`

改完执行 `docker compose restart`。

### 3. 启动服务

```bash
uv sync
uv run uvicorn app.main:app --reload --port 8102
```

打开 <http://127.0.0.1:8102>。

> 前端用的是 Vue 3 CDN（`unpkg.com`），首次访问需要联网。离线场景请把
> `vue.global.prod.js` 下载到 `web/` 目录，并修改 `web/index.html` 的 script 地址。

---

## 目录结构

```
smart-search-agent/
├── app/
│   ├── main.py                  # FastAPI 入口：plan / search / SSE / trace / metrics
│   ├── config.py                # 配置（全部走环境变量）
│   ├── models.py                # 出入参模型
│   ├── llm.py                   # OpenAI 兼容客户端（含流式），无厂商 SDK
│   ├── prompts.py               # 四段提示词（改写+路由 / 自评 / 重排 / 引用速览）
│   ├── events.py                # Agent 事件与 SSE 帧
│   ├── fusion.py                # RRF 多路融合
│   ├── guard.py                 # 不可信内容扫描（Prompt 注入）
│   ├── trace.py                 # span 级 Trace
│   ├── metrics.py               # p50 / p95 等聚合指标 + run 归档
│   ├── agent/
│   │   ├── optimizer.py         # 一句话 → 3~5 个带策略的方向 + 路由
│   │   ├── reviewer.py          # 自评（CRAG）+ 引用式流式速览
│   │   ├── ranker.py            # 结果重排：打分 + 推荐理由
│   │   └── orchestrator.py      # Agent Loop：召回/融合/自评/补救/重排/速览
│   └── sources/
│       ├── searxng.py           # 网页检索（主链路，含全局节流）
│       ├── bocha.py             # 博查 Web Search（可选，兼容 Bing 格式）
│       ├── picture.py           # 百度 + 360 图片（公开 JSON 直连）
│       ├── posts.py             # 站内文章（可选，走 ES REST）
│       └── users.py             # 站内用户（可选，走 pymysql）
├── searxng/
│   ├── settings.yml             # 开启 JSON API + 引擎取舍
│   └── patches/sogou.py         # 修上游 302 崩溃（volume 挂载覆盖）
├── eval/
│   ├── queries.jsonl            # 24 条标注样本（域名级 + strict/loose 双口径）
│   └── run_eval.py              # 三组配置对比，输出 Markdown + JSON 报告
├── web/                         # 无构建前端（Vue 3 CDN）
└── docker-compose.yml
```

---

## 接口

```bash
# 1) 提示词优化 + 路由
curl -s http://127.0.0.1:8102/api/plan \
  -H 'Content-Type: application/json' \
  -d '{"text":"spring boot 3 升级踩了什么坑"}' | python3 -m json.tool

# 2) 检索 + 重排（一次性拿全结果，含 steps / run_id）
curl -s http://127.0.0.1:8102/api/search \
  -H 'Content-Type: application/json' \
  -d '{"query":"Spring Boot 3 升级 迁移 踩坑","sources":["web"],"rerank":true}' \
  | python3 -m json.tool

# 3) 检索（SSE 事件流，推荐给前端用）
curl -N -X POST http://127.0.0.1:8102/api/search/stream \
  -H 'Content-Type: application/json' \
  -d '{"query":"Spring Boot 3 升级 踩坑","queries":["Spring Boot 3 迁移指南"],"sources":["web"]}'

# 4) 看看这一跳慢在哪
curl -s http://127.0.0.1:8102/api/trace/<run_id> | python3 -m json.tool
curl -s http://127.0.0.1:8102/api/metrics | python3 -m json.tool

# 5) 健康检查（会顺带诊断 SearXNG 的 JSON 开关）
curl -s http://127.0.0.1:8102/api/health | python3 -m json.tool
```

`/api/search` 的 `queries` 支持传多个（前端勾选多个方向时）。多个 query 不再简单去重，而是各自作为一条召回通道做 RRF 融合：一条结果被越多方向命中、且在每个方向里排得越靠前，融合分越高。

### SSE 事件

| 事件 | 载荷 | 用途 |
|---|---|---|
| `run.started` | `run_id` / `queries` | 开新一次轨迹 |
| `step.started` | `step` / `round` | 某阶段开始 |
| `tool.completed` | `tool` / `query` / `count` / `latency_ms` | 某一路召回返回 |
| `results.partial` | `results` / `candidates` | **召回一结束就渲染，不等大模型** |
| `summary.delta` | `text` | 速览逐字追加 |
| `run.completed` | 与 `/api/search` 响应体一致 | 定稿 |
| `run.failed` | `error` | 失败 |

前端用 `fetch` + `AbortController` 读流，点「停止」会真的断开请求，服务端生成器随之被取消，不会出现「按钮藏了但后台还在烧 token」。

---

## 配置项

| 变量 | 默认 | 说明 |
|---|---|---|
| `LLM_BASE_URL` | `https://api.deepseek.com/v1` | 任何 OpenAI 兼容地址 |
| `LLM_API_KEY` | 空 | 空则自动降级为「本地规则拆分关键词」 |
| `LLM_MODEL` | `deepseek-chat` | 模型名 |
| `LLM_TEMPERATURE` | `0.2` | 建议低温度，保证 JSON 稳定 |
| `SEARXNG_URL` | `http://127.0.0.1:8888` | 与 docker-compose 端口一致 |
| `SEARXNG_MIN_INTERVAL` | `0.6` | 两次 SearXNG 请求的最小间隔（秒），防搜狗反爬；设 0 关闭 |
| `RECALL_CACHE_DIR` | 空 | 召回快照目录（record & replay），searxng 与博查都会录。设了之后同 query 直接读盘，用于可复现的 A/B 测评 |
| `CANDIDATES_PER_QUERY` | `10` | 每个 query 取前 N 条候选 |
| `RERANK_CANDIDATES` | `30` | 最多送多少条给 LLM 打分（控制 token） |
| `RESULT_TOP_N` | `10` | 最终展示条数 |
| `CACHE_TTL` | `600` | 相同 query 的结果缓存秒数 |
| `RRF_K` | `60` | RRF 融合的 k 值，越大则低名次权重越平 |
| `BM25_ENABLED` | `true` | 开一路 BM25 内容相关性通道，与 RRF 一起融合 |
| `BM25_WEIGHT` | `0.3` | BM25 通道在融合里的权重，设 0 等价于关闭（扫参结果，见下文消融节） |
| `MAX_REFINE_ROUNDS` | `1` | 自评不过时最多补检几轮（需配 Key，设 0 关闭） |
| `TIME_BUDGET` | `40` | 单次搜索时间预算（秒），超了就不再补检，直接出结果 |
| `MIN_KEEP_SCORE` | `40` | 低于这个分的候选在候选充足时丢弃（开 `AUTHORITY_BOOST` 后会按成色自适应放宽） |
| `AUTHORITY_BOOST` | `true` | 来源等级（官方 +8 / 规范 +6 / 仓库 +4 / 农场 -15）与时效参与最终排序 |
| `TITLE_DEDUPE` | `true` | 按标题指纹合并转载（归一化后 ≥10 字才启用，避免通用标题误合并） |
| `RERANK_BATCH_SIZE` | `12` | 重排分批大小。超过 12 条模型开始漏评，所以分批并发；调大等于「一次塞满」 |
| `TRACE_CAPACITY` | `300` | 进程内保留多少个 run 的 trace |
| `PICTURE_ENABLED` | `true` | 图片搜索开关。百度 + 360 双源直连，不需要 key |
| `PICTURE_COUNT` | `8` | 结果页最多展示几张图 |
| `BOCHA_API_KEY` | 空 | 博查 Web Search 的 key（<https://open.bochaai.com>，有免费额度，但要在「资源包」页**手动领取**）。填了才启用第二路网页召回 |
| `BOCHA_ALL_QUERIES` | `false` | 默认只让博查跑第一个方向省配额；做源间对比时设 `true`，让每个方向都有同等质量的召回 |
| `BOCHA_BASE_URL` | `https://api.bochaai.com/v1` | 博查接口地址 |
| `BOCHA_TIMEOUT` | `20` | 博查超时（秒） |
| `ES_URL` | 空 | 填了才启用「站内文章」 |
| `MYSQL_DSN` | 空 | 填了才启用「站内用户」 |

### 旧项目能力对照

| 旧项目 | 新项目 | 是否默认启用 |
|---|---|---|
| `SearchFacade` 并发聚合 | `agent/orchestrator.py` 并发 + 去重 + 重排 | ✅ |
| `PictureDataSource`（JSoup 爬 Bing 图片） | `sources/picture.py`（百度 + 360 图片 JSON 双源） | ✅ |
| `PostDataSource` + ES 检索 | `sources/posts.py`（直连 ES REST，不引 SDK） | 配 `ES_URL` 后启用 |
| `UserDataSource` + MySQL | `sources/users.py`（pymysql） | 配 `MYSQL_DSN` 后启用 |

启用站内用户需要额外装依赖：

```bash
uv sync --extra legacy
```

---

## 评测：把「感觉更准」换成数字（讲义 3.4）

```bash
# 先小样本试跑，确认服务通、索引没被限流
python eval/run_eval.py --limit 3

# 全量 24 条 × 3 组配置
python eval/run_eval.py

# 只看某一组，或换个后端地址
python eval/run_eval.py --modes baseline,full --base http://127.0.0.1:8102
```

报告落在 `eval/report-YYYYMMDD-HHMM.md`，同时输出同名 `.json` 方便二次分析。

### 三组配置分别证明了什么

| 配置 | 做了什么 | 想验证 |
|---|---|---|
| `baseline` | 原文单 query，不重排、不补检 | 相当于普通搜索框 |
| `rewrite` | 改写后多个方向 + RRF 融合，仍不重排 | 多方向召回本身有没有用 |
| `full` | 再加自评补检 + AI 重排 | 补检与重排各值多少 |

三组共用同一批样本与同一套指标，差值就是各环节的增量。

### 为什么是 Strict + Loose 双口径

- **Strict**：只认一手文档 —— 官方站、原始论文、作者本人博客。
- **Loose**：一手或「靠谱二手」—— 技术社区的高赞总结也算（`accept_hosts`）。

只报一个数会得出错误结论。交付配置实测（2026-11-27，24 条，SearXNG + 博查双源）：

```
| 配置     | Strict Hit@10 | Strict MRR | Loose Hit@10 | Loose MRR | p50    | p95    |
| baseline | 0.00%         | 0.000      | 100.00%      | 0.917     | 45ms   | 243ms  |
| rewrite  | 4.17%         | 0.042      | 100.00%      | 0.917     | 49ms   | 161ms  |
| full     | 25.00%        | 0.250      | 100.00%      | 0.854     | 6326ms | 7321ms |
```

> 此组开着召回快照（`RECALL_CACHE_DIR`），前两组的耗时只剩本地计算，不代表真实延迟；
> `full` 组的 6.3s 接近真实，因为瓶颈全在重排（约 4s），检索本身只占几十毫秒。
> 关掉快照走上游时，端到端 p50 约 6.5s、p95 约 10.9s（搜狗/360 双活那轮的数据）。

四个能直接读出结论的现象：

1. **Loose 三组都是 100%** —— 答案总找得到，说明检索链路没坏在「召回失败」上。
2. **Strict 从 0 → 4.17% → 25%** —— 单靠改写只能把官方文档挤进前十一次；真正拉高它的是
   BM25（术语精确匹配）+ 博查（中文索引质量高于免费引擎）的组合。即便这样也只有 25%：
   `vuejs.org`、`docs.python.org` 这批站点在所用索引里覆盖不足，**这是检索源问题，不是排序问题**。
   只看 Loose 会误以为「已经不用再改」。
3. **重排是双刃剑** —— `full` 的 Strict 最高（25%），但 Loose MRR 从 0.917 掉到 0.854：
   它把「看着权威」的顶上去，把「读起来顺」的往后压。要引用就开重排，要快速看懂就不开。
4. **代价全在 LLM 上** —— 6.3s 里约 4s 是重排，`rewrite`（只有检索+融合）是几十毫秒。
   所以 `TIME_BUDGET` 和 `MAX_REFINE_ROUNDS` 是硬约束。

### 消融：BM25 与博查各值多少

用同一批 SearXNG 召回快照做底（`rewrite` 组零上游、可反复复现），逐项开关后看 `full` 组：

| 组 | BM25 权重 | 博查 | Strict Hit@10 | Loose MRR | p95 |
|---|---|---|---|---|---|
| ① | 关 | 关 | 8.33% | 0.889 | 5920ms |
| ② | 0.6 | 关 | 12.50% | 0.795 | 9670ms |
| ③ | 0.6 | 开 | 20.83% | 0.896 | 7917ms |
| ④ 交付 | 0.3 | 开 | 25.00% | 0.854 | 7321ms |

- **BM25 贡献 +4.2pp Strict**（①→②），但它会压低 Loose MRR（0.889→0.795）：术语精确匹配
  顶上来的是「标题里恰好有这个词」的页面，不一定是最好读的那篇。权重扫参（0 / 0.3 / 0.6 / 1.0）
  后取 0.3：Loose MRR 0.917，0.6 降到 0.896，1.0 不再提升，所以默认值不是拍脑袋的。
- **博查贡献 +8.3pp Strict、+0.10 Loose MRR**（②→③），是这轮单项收益最大的一格。
- **两者叠加 +16.7pp**（①→④），且 p95 从 9.7s 回落到 7.3s —— 付费源快而稳，
  少一轮超时就是省几秒。

> **噪声边界**：24 条样本下每条占 4.17pp，翻转一条就等于「提升」。所以 4.2pp 这一级的差异
> 只能当方向看，不能当结论；可信的是 MRR 这类连续指标，以及「±2 条以上」的变化。
> 想要更硬的结论，得把 `eval/dataset.jsonl` 扩到上百条 —— 这是下一件该做的事。
>
> 四组对应的原始报告：`report-20261127-1321` / `1320` / `1318` / `1430`。

### 标注怎么维护

`eval/queries.jsonl` 一行一条，24 条覆盖 official / troubleshoot / compare 三类：

```json
{"id": "q01", "query": "Spring Boot 3 从 2.x 升级要改哪些配置", "category": "troubleshoot",
 "expect_hosts": ["spring.io", "docs.spring.io", "github.com"],
 "accept_hosts": ["cnblogs.com", "juejin.cn", "segmentfault.com", "blog.csdn.net"],
 "notes": "官方迁移指南 + GitHub wiki 算 strict；靠谱二手总结算 loose"}
```

用**域名**而不是完整 URL 标注：换一篇 CSDN 文章也算命中，否则标注成本高到没人愿意维护；域名级已足够区分「找到官方文档」和「只找到二手博客」。要更细时把 `expect_hosts` 换成 `expect_urls` 即可。

### 两个坑

1. **必须关缓存**。脚本给 `/api/search` 传 `use_cache: false`。不关的话第二、三组会命中上一次的结果，出现 1~2ms 的假延迟，三组数字互相污染。
2. **空结果记为 error，不算 miss**。上游把请求拦了（比如搜狗 302 到验证码页）不是「没找到」，混进命中率会把均值拉低。看到 error 先排查检索源，别改算法。

### 为什么开跑前要先预检

一次全量评测 ≈ 24 样本 × 3 配置 × 3 个方向 ≈ **200 多次检索**。免费引擎（搜狗 / 360）对同一出口 IP 极敏感，打到这个量级**基本必然被封**；而封禁时的表现是**接口不报错、只返回 0 条**，于是报告会「看着有数字、其实全错」。

所以 `run_eval.py` 开跑前先打一发真检索：拿不到结果直接退出（退出码 2），要强行跑得显式加 `--skip-preflight`。报告总览表里带「有效/总」列，有失败样本时会在表下打 ✗ 警告 —— 因为不同配置的有效样本数不一致时，**数字不可横向比较**。

### 让测评可复现：召回快照

真正的解法是不在测评时依赖上游：

```bash
# 1) 第一次：真实打一次上游，同时把每个 query 的召回存成 fixture
RECALL_CACHE_DIR=eval/recall .venv/bin/python -m uvicorn app.main:app --port 8102

# 2) 之后：同 query 直接读盘，换排序算法重跑完全零上游请求
```

好处：调 BM25 权重、改 `RRF_K`、试新重排策略时，A/B 对比的是**同一批候选**，结论不再被「搜狗今天心情好不好」左右。快照只记成功召回（空结果往往是反爬拦截，存下来会把脏数据带进以后的测评）。

> 配额与限流的根本解法仍是配 `BOCHA_API_KEY`：付费源不会因为你跑评测就封 IP。

### 改前 / 改后：同一批快照下的对照

只有 searxng 录快照还不够：付费源每次返回的候选并不完全一样，两轮跑出来的差异分不清是代码还是上游抖动。现在 `RECALL_CACHE_DIR` 同时覆盖博查（文件名带 `bocha-` 前缀），评分调用也改成 `temperature=0`，A/B 才算可控。

```bash
# A 组：旧行为（关掉本次新增的三项）
AUTHORITY_BOOST=false TITLE_DEDUPE=false RERANK_BATCH_SIZE=99 \
  BOCHA_ALL_QUERIES=true RECALL_CACHE_DIR=eval/recall \
  .venv/bin/python -m uvicorn app.main:app --port 8102

# B 组：新行为（默认配置），并和 A 的报告对比
.venv/bin/python eval/run_eval.py --modes full --skip-preflight \
  --compare eval/report-20261127-2225-A.json
```

同一批 24 条 × 同一批候选的结果：

| 组 | Strict | Loose MRR | 一手样本率 | p50 | p95 |
|---|---|---|---|---|---|
| A 旧行为（单次 30 条打分） | 20.83% | 0.882 | 20.83% | 5452ms | 28427ms |
| B 新行为（分批 + 等级 + 去重） | 20.83% | 0.944 | 20.83% | 3336ms | 3977ms |

怎么读这张表：

- **Strict 没变**，一手样本率也没变 —— 说明档在我们这一侧已经到头，官方文档不在索引里，再怎么加权也变不出来。这条结论直接指向「该接哪路源」，而不是继续调排序。
- **p95 从 28.4s 降到 4.0s**：30 条塞一个 prompt 时有过两次 28 秒超长响应，分批并发后最慢一条 4.2s。长尾比均值更影响体感。
- **Loose MRR 0.882 → 0.944**：命中位置整体前移，主要来自转载去重腾出的名额。
- 样本仍是 24 条，单条翻转 = 4.17pp；Strict 那一列不动才算真结论，±1 条以内都不当收益。

---

## 端到端评测：答案有没有答到点上

`run_eval.py` 的 Hit@10 只回答「对的文档有没有进前 10」。用户看到的是一段速览，中间还隔着摘录、生成、引用三道工序，每一道都会掉分。所以另起一套口径量最终答案：

```bash
.venv/bin/python eval/e2e_eval.py --limit 4     # 先试跑
.venv/bin/python eval/e2e_eval.py               # 50 条 × 2 组配置
```

样本 `eval/e2e_set.jsonl`：50 条 query（官方文档 28 / 排错 15 / 选型对比 7），每条标 3 个要点、合计 98 个「必答」，由 LLM 裁判逐条判速览里有没有。指标三个：

- **要点覆盖率**：命中要点 / 必答要点；
- **条级全中率**：一条的全部要点都答到才算对，更接近用户体感；
- **越界率**：速览里出现与引用资料矛盾的表述。

### 裁判不能直接信：摘句硬校验

裁判和生成是同一个模型，天然倾向「差不多答到了」。所以要求裁判先摘答案原句、再判覆盖，且这句必须在速览里真实存在（比对前统一去空白与标点，允许「…」拼接与个别改写，靠最长公共子串判定）。声称覆盖却摘不出原句的，一律按未覆盖记，并在报告里单列。

第一版要求逐字命中，结果误伤了 10 处裁判的改写引用；改成「连续重合 ≥15 字或占原句 ≥60%」后归零。**约束太松指标虚高，太紧指标虚低**，这一步得自己校准一遍。

### 50 条实测（2026-11-27）

| 配置 | 要点覆盖率 | 条级全中率 | 越界率 | p50 | p95 |
|---|---|---|---|---|---|
| 重排 + 自评补检（交付配置） | **74.5%** | **56.0%** | 2.0% | 4123ms | 5167ms |
| 重排，关闭补检（对照） | 73.5% | 52.0% | 2.0% | 3494ms | 4360ms |

同一批样本下，补检只赢 2 条、多花 0.6s —— **50 条样本上单条翻转 = 2pp，这个差距在噪声内**。分类型看：选型对比类 71% / 43%，官方文档类 78% / 61%，排错类 70% / 53%；对比类受益最明显（+7pp），因为多方向召回补的正是「另一个方案怎么说」。

### 评测抓到的真问题：速览只罗列名词

第一轮跑出 61%，逐条看失败样本发现不是检索的问题：

> 问「Cache-Control 常用指令」，速览写「常用指令包括 no-cache、no-store、max-age、public、private 等」——名词排了一遍，一个也没解释。问「useActionState」，速览直接写「资料未给出完整 API 签名」。

根因有两个，都在速览这一环：

1. `SUMMARY_USER` 限定 **60~140 字**，3 个技术要点根本装不下，只能压成名词排比；
2. 喂给速览的每条片段截断在 **180 字**，指令表、函数签名、原因列表通常在第一段之后，还没出现就被切掉了。

改成 120~220 字、片段放到 300 字，并明确要求「有几个并列要点就逐个答到，不要只把名词排一遍」。同一批样本、同一套裁判下前后对照：

| 组 | 要点覆盖率 | 条级全中率 | p50 |
|---|---|---|---|
| 改前（140 字 / 180 字片段） | 64.3% | 40.0% | 3631ms |
| 改后（220 字 / 300 字片段） | **74.5%** | **56.0%** | 4123ms |

代价是 p50 +0.5s、输出变长约 2 倍。

### 这套指标量不到的部分

- **裁判同源**：同一模型判自己写的答案，摘句校验只能拦住「凭空说覆盖」，拦不住「理解偏差」。要更硬的口径得换模型或做人工抽检。
- **要点是标的，不是唯一解**：覆盖率 74.5% 不等于「26% 答错」，有些要点只是在速览里换了位置和措辞。
- **检索层的缺口它管不了**：Python 3.12 那条 0/2，是因为前 10 条全是 CSDN 转述、没有 python.org，速览再好也答不出 PEP 695。这属于检索源与排序的问题，得回到 `run_eval` 的 Strict 口径去看。



---

## 常见问题

| 现象 | 原因与处理 |
|---|---|
| 顶部显示「SearXNG 未连接」 | 容器没起来：`docker compose ps` / `docker compose logs searxng` |
| 检索报 403 | `settings.yml` 里 `limiter: false` 没生效，改完要 `docker compose restart` |
| 检索报「未返回 JSON」 | `search.formats` 里没有 `json` |
| 顶部显示「LLM 未配置」 | `.env` 里 `LLM_API_KEY` 还是占位值；此时仍可用，但只做本地规则拆分，没有重排和速览 |
| 大模型返回 400 | 换了不支持 `response_format` 的服务商？代码会自动去掉该参数重试一次；仍失败则看返回体 |
| 图片结果是空的 | 看后端日志里「图片·百度 / 图片·360」两路的耗时与条数。超时或 4xx 说明该源临时限流；`PICTURE_ENABLED=false` 会让图片通道整体关闭 |
| 博查报 403 `You do not have enough money or package quota` | **不是 key 写错**，是账户没有额度。博查的免费调用包要在控制台「资源包」页**手动领取**，注册不会自动到账 |
| 博查报 401 `Invalid API KEY` | key 没复制完整，或前后带了引号 |
| 结果里出现低分项 | 低于 40 分且候选≥5 条时会被自动丢弃；若想全部保留，把 `orchestrator.py` 里的 `score >= 40` 调低 |
| 结果条数很少或为 0 | 先看 `docker logs smart-search-searxng`：境内直连 Google / DuckDuckGo 会超时，本项目默认只启用 sogou + 360search。可执行 `curl "http://127.0.0.1:8888/search?q=test&format=json&engines=sogou"` 逐个排查引擎 |
| 单次搜索要 10s 以上 | 有境外引擎没禁用，每次都在等超时。在 `searxng/settings.yml` 的 `engines` 里把不可达的设为 `disabled: true`，然后 `docker compose restart` |

---

## 后续可扩展

- **向量重排**：网页摘要 embedding + 余弦相似度，作为 LLM 打分的补充（现在完全依赖 LLM 打分，一条 5 秒量级）
- ~~**评测集**~~：已实现，见 [`eval/`](eval/)。检索侧 24 条双口径 + 端到端 50 条要点覆盖，两套口径互补；下一步是接人工抽检校准裁判
- **接入第二路网页源**：博查适配层已写好，填 `BOCHA_API_KEY` 即用；也可换 Serper / Tavily / Exa，`sources/` 下新增一个文件即可
- **多轮追问**：输入太模糊时返回「澄清式选项」，而不是硬拆搜索词
- **结果沉淀**：把选中的网页存成知识库，供后续问答引用（讲义 5.3 Memory）
- **抓正文**：现在只用搜索摘要打分。抓正文能提高打分准确率，但要把抓取结果一律当 untrusted，且注意反爬与版权