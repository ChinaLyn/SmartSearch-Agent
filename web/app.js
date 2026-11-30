(function () {
  const appEl = document.getElementById("app");

  // Vue CDN 不可用时给出可操作的提示，而不是白屏
  if (!window.Vue) {
    appEl.removeAttribute("v-cloak");
    appEl.innerHTML =
      '<div class="fatal">Vue 3 的 CDN 加载失败。<br />请检查网络，或下载 vue.global.prod.js 放到 web/ 目录，' +
      '并把 index.html 里的 script 地址改成 /static/vue.global.prod.js。</div>';
    return;
  }

  const { createApp, ref, computed, onMounted, onBeforeUnmount } = window.Vue;

  const EXAMPLES = [
    "Spring Boot 3 升级踩了什么坑",
    "ES 倒排索引原理",
    "canal 同步延迟怎么排查",
  ];

  const SOURCE_CATALOG = [
    { key: "web", label: "网页" },
    { key: "picture", label: "图片" },
    { key: "post", label: "站内文章" },
    { key: "user", label: "站内用户" },
  ];

  // 不可用来源的置灰原因，hover 时展示，避免看起来像坏了
  const SOURCE_HINTS = {
    picture: "图片搜索需 PICTURE_ENABLED=true，且当前网络下建议配合代理使用",
    post: "站内文章需在 .env 配置 ES_URL",
    user: "站内用户需配置 MYSQL_DSN，并安装 legacy 依赖",
  };

  const SOURCE_LABELS = { web: "网页", picture: "图片", post: "站内文章", user: "站内用户" };

  // 来源等级：判断「这条能不能拍板」比看分数更直接
  const TIER_LABELS = {
    official: "官方",
    reference: "规范",
    repo: "仓库",
    community: "社区",
    farm: "农场",
    unknown: "未识别",
  };
  const MIX_ORDER = ["official", "reference", "repo", "community", "farm", "unknown"];

  // 与后端 strategy 字段一一对应（讲义 3.1 的几种查询优化手段）
  const STRATEGY_LABELS = {
    rewrite: "改写",
    decompose: "问题分解",
    step_back: "回退原理",
    site_scoped: "站点限定",
    compare: "方案对比",
  };

  const STEP_LABELS = {
    retrieve: "多路召回",
    judge: "质量自评",
    refine: "补救检索",
    rerank: "AI 重排",
    summarize: "生成速览",
  };

  function readHistory() {
    try {
      const raw = localStorage.getItem("ss.history");
      return raw ? JSON.parse(raw) : [];
    } catch (e) {
      return [];
    }
  }

  function formatError(body) {
    const detail = body && body.detail;
    if (typeof detail === "string" && detail) return detail;
    if (Array.isArray(detail)) {
      return detail.map((item) => item.msg || JSON.stringify(item)).join("；");
    }
    return "请求失败，请查看后端日志";
  }

  function emptyResult() {
    return {
      query: "",
      results: [],
      summary: "",
      warnings: [],
      source_mix: {},
      total: 0,
      candidates: 0,
      took_ms: 0,
      cached: false,
      refined: false,
      run_id: "",
      steps: [],
    };
  }

  function escapeHtml(text) {
    return String(text).replace(/[&<>"']/g, function (ch) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[ch];
    });
  }

  // 逐帧解析 SSE：按空行切帧，event/data 各占一行
  async function readStream(body, onEvent) {
    const reader = body.getReader();
    const decoder = new TextDecoder("utf-8");
    let buffer = "";
    for (;;) {
      const chunk = await reader.read();
      if (chunk.done) break;
      buffer += decoder.decode(chunk.value, { stream: true });
      let index = buffer.indexOf("\n\n");
      while (index >= 0) {
        const frame = buffer.slice(0, index);
        buffer = buffer.slice(index + 2);
        let name = "message";
        let payload = "";
        frame.split("\n").forEach(function (line) {
          if (line.indexOf("event: ") === 0) name = line.slice(7).trim();
          else if (line.indexOf("data: ") === 0) payload += line.slice(6);
        });
        if (payload) {
          try {
            onEvent(name, JSON.parse(payload));
          } catch (e) {
            /* 坏帧直接跳过，不影响后续事件 */
          }
        }
        index = buffer.indexOf("\n\n");
      }
    }
  }

  createApp({
    setup() {
      const stage = ref("input");
      const text = ref("");
      const loadingPlan = ref(false);
      const running = ref(false);
      const streamingSummary = ref(false);
      const error = ref("");
      const rerank = ref(true);
      const selfCheck = ref(true);
      const sources = ref(["web"]);
      const history = ref(readHistory());
      const examples = EXAMPLES;

      const health = ref({
        llm_ready: false,
        searxng_ready: false,
        searxng_state: {},
        llm_model: "",
        sources: ["web"],
        features: {},
      });

      const plan = ref({
        intent: "",
        options: [],
        route: [],
        route_reason: "",
        warning: "",
        took_ms: 0,
      });
      const result = ref(emptyResult());
      const summaryText = ref("");
      const run = ref({ runId: "", steps: [] });
      const showDebug = ref(false);
      const debugText = ref("");
      const highlightRef = ref(0);
      const elapsed = ref(0);

      let controller = null;
      let timer = null;
      let healthTimer = null;
      let healthLoaded = false;
      let stepSeq = 0;

      const sourceOptions = computed(() =>
        SOURCE_CATALOG.map((item) => ({
          ...item,
          available: (health.value.sources || []).includes(item.key),
          hint: SOURCE_HINTS[item.key] || "",
        }))
      );

      const selectedQueries = computed(() =>
        (plan.value.options || [])
          .filter((opt) => opt.selected && (opt.query || "").trim())
          .map((opt) => opt.query.trim())
      );

      const webResults = computed(() =>
        (result.value.results || []).filter((item) => item.kind !== "picture")
      );

      const pictures = computed(() =>
        (result.value.results || []).filter((item) => item.kind === "picture")
      );

      // 这批结果里各档来源各多少条：官方 0 / 社区 15 比单看分数更能说明问题。
      // 0 的档也要列出来——「官方 0」本身就是结论，藏起来等于把缺点盖住。
      const mixRows = computed(() => {
        const counts = (result.value.source_mix || {}).counts || {};
        const total = MIX_ORDER.reduce((sum, key) => sum + (counts[key] || 0), 0);
        return MIX_ORDER.map((key) => ({
          key: key,
          label: TIER_LABELS[key],
          count: counts[key] || 0,
          percent: total ? Math.round(((counts[key] || 0) / total) * 100) : 0,
        }));
      });
      const mixLabel = computed(() => (result.value.source_mix || {}).label || "");

      // 同一条源失败 N 次只在页面上留一句；后端已聚合，这里再兜一层历史/缓存结果
      const dedupWarnings = computed(() => {
        const seen = {};
        const rows = [];
        (result.value.warnings || []).forEach((warn) => {
          const key = String(warn).replace(/\d+/g, "#");
          if (seen[key]) return;
          seen[key] = true;
          rows.push(warn);
        });
        return rows;
      });

      const citeAudit = computed(() => {
        const audit = result.value.citation_audit || {};
        return audit.note ? audit : null;
      });

      // 「声称官方」和「主体错位」是两类毛病，但在界面上都只需回答「哪几句」
      const citeClaims = computed(() => {
        const audit = result.value.citation_audit || {};
        const rows = [];
        (audit.official_claims || []).forEach((text) => {
          rows.push("声称官方：" + text);
        });
        (audit.entity_claims || []).forEach((claim) => {
          rows.push("提到" + claim.entity + "（应引 " + claim.expect + "）：" + claim.sentence);
        });
        return rows;
      });

      // 配置能连 ≠ 当下能用：熔断时右上角不能还显示「就绪」
      const searxngPill = computed(() => {
        const state = health.value.searxng_state || {};
        if (state.cooling_down) {
          return { cls: "warn", text: "SearXNG 熔断 " + state.seconds_left + "s" };
        }
        return health.value.searxng_ready
          ? { cls: "ok", text: "SearXNG 就绪" }
          : { cls: "warn", text: "SearXNG 未连接" };
      });

      const hasCitation = computed(() => /\[\d{1,2}\]/.test(summaryText.value));

      // 只把「结果里真实存在的 ref」渲染成可点引用，越界编号直接丢掉
      const summaryHtml = computed(() => {
        const valid = {};
        (result.value.results || []).forEach((item) => {
          if (item.ref) valid[item.ref] = true;
        });
        return escapeHtml(summaryText.value).replace(/\[(\d{1,2})\]/g, function (match, num) {
          if (!valid[Number(num)]) return "";
          return '<sup class="cite" data-ref="' + num + '">[' + num + "]</sup>";
        });
      });

      function onSummaryClick(event) {
        const target = event.target;
        if (!target || !target.closest) return;
        const cite = target.closest("sup.cite");
        if (!cite) return;
        jumpToRef(Number(cite.dataset.ref));
      }

      function jumpToRef(num) {
        highlightRef.value = num;
        const el = document.getElementById("ref-" + num);
        if (el) el.scrollIntoView({ behavior: "smooth", block: "center" });
        setTimeout(function () {
          if (highlightRef.value === num) highlightRef.value = 0;
        }, 2400);
      }

      // ---------------- 轨迹时间线 ----------------
      function stepLabelOf(key) {
        return STEP_LABELS[key] || key;
      }

      function startStep(key, detail) {
        const item = {
          id: "s" + stepSeq++,
          key: key,
          label: stepLabelOf(key),
          detail: detail || "",
          status: "running",
          ms: 0,
          started: Date.now(),
        };
        run.value.steps.push(item);
        return item;
      }

      function finishStep(key, detail, status, ms) {
        for (let i = run.value.steps.length - 1; i >= 0; i -= 1) {
          const step = run.value.steps[i];
          if (step.key === key && step.status === "running") {
            step.status = status || "ok";
            if (detail) step.detail = detail;
            step.ms = typeof ms === "number" && ms > 0 ? ms : Date.now() - step.started;
            return step;
          }
        }
        return null;
      }

      function toolEntry(tool, query, count, ms, failed) {
        run.value.steps.push({
          id: "s" + stepSeq++,
          key: "tool",
          kind: "tool",
          label: (SOURCE_LABELS[tool] || tool) + " · " + shortQuery(query),
          detail: failed ? "失败" : count + " 条",
          status: failed ? "error" : "ok",
          ms: ms,
          started: Date.now(),
        });
      }

      function shortQuery(value) {
        const clean = String(value || "");
        return clean.length > 26 ? clean.slice(0, 26) + "…" : clean;
      }

      function handleEvent(name, data) {
        if (name === "run.started") {
          run.value = { runId: data.run_id || "", steps: [] };
          return;
        }
        if (name === "step.started") {
          const round = data.round ? " #" + data.round : "";
          let detail = "";
          if (data.queries && data.queries.length) detail = data.queries.join(" · ");
          else if (data.count) detail = data.count + " 条候选";
          startStep(data.step, round + (round && detail ? " · " : "") + detail);
          return;
        }
        if (name === "tool.completed") {
          toolEntry(data.tool, data.query, data.count, data.latency_ms, !!data.error);
          return;
        }
        if (name === "step.completed") {
          if (data.step === "retrieve") {
            finishStep("retrieve", "召回 " + data.count + " 条 → 融合 " + data.fused + " 条", "ok", data.latency_ms);
          } else if (data.step === "judge") {
            const label = { sufficient: "候选充足", partial: "存在缺口", poor: "召回不足" }[data.verdict] || data.verdict;
            finishStep("judge", label + (data.reason ? "：" + data.reason : ""), data.verdict === "sufficient" ? "ok" : "degraded", data.latency_ms);
          } else if (data.step === "rerank") {
            finishStep("rerank", "可用 " + data.kept + " 条（页面上只展示前几条）", "ok", data.latency_ms);
          } else if (data.step === "refine") {
            finishStep("refine", "新增 " + data.count + " 条检索式", "ok", data.latency_ms);
          } else if (data.step === "failover") {
            // 兜底是异步补搜，早先漏了这一支，轨迹上会一直转圈
            finishStep(
              "failover",
              data.count ? "博查补齐 " + data.count + " 条" : "兜底未返回结果",
              data.count ? "ok" : "degraded",
              data.latency_ms
            );
          } else if (data.step === "summarize") {
            finishStep("summarize", data.chars + " 字", "ok", data.latency_ms);
            streamingSummary.value = false;
          }
          return;
        }
        if (name === "results.partial") {
          // 召回一结束就先渲染，不等大模型
          result.value.results = data.results || [];
          result.value.total = data.candidates || 0;
          result.value.candidates = data.candidates || 0;
          if (data.counts) result.value.sources = data.counts;
          return;
        }
        if (name === "summary.delta") {
          streamingSummary.value = true;
          summaryText.value += data.text || "";
          return;
        }
        if (name === "run.completed") {
          result.value = data;
          if (data.summary) summaryText.value = data.summary;
          streamingSummary.value = false;
          return;
        }
        if (name === "run.failed") {
          error.value = data.error || "搜索失败";
          return;
        }
      }

      // ---------------- 交互 ----------------
      function remember(value) {
        const clean = (value || "").trim();
        if (!clean) return;
        const next = [clean].concat(history.value.filter((item) => item !== clean)).slice(0, 6);
        history.value = next;
        try {
          localStorage.setItem("ss.history", JSON.stringify(next));
        } catch (e) {
          /* 隐私模式下忽略 */
        }
      }

      function useHistory(value) {
        text.value = value;
        onPlan();
      }

      async function onPlan() {
        const value = text.value.trim();
        if (!value || loadingPlan.value) return;

        error.value = "";
        loadingPlan.value = true;
        try {
          const resp = await fetch("/api/plan", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ text: value }),
          });
          const data = await resp.json().catch(() => ({}));
          if (!resp.ok) throw new Error(formatError(data));

          const list = data.options || [];
          // 默认勾前 3 个方向：单路搜索体现不出 RRF 融合的价值
          const options = list.map((opt, index) => ({
            ...opt,
            selected: index < Math.min(3, list.length),
            editing: false,
          }));
          plan.value = { ...data, options };

          // 路由建议作为默认勾选，用户仍可改
          if (data.route && data.route.length) {
            const usable = (health.value.sources || []).filter((key) => data.route.indexOf(key) >= 0);
            if (usable.length) sources.value = usable;
          }
          stage.value = "options";
        } catch (e) {
          error.value = e.message;
        } finally {
          loadingPlan.value = false;
        }
      }

      function startTimer() {
        elapsed.value = 0;
        const started = Date.now();
        timer = setInterval(function () {
          elapsed.value = ((Date.now() - started) / 1000).toFixed(1);
        }, 100);
      }

      function stopTimer() {
        if (timer) clearInterval(timer);
        timer = null;
      }

      async function onSearch() {
        const queries = selectedQueries.value;
        if (!queries.length || running.value) return;

        const chosen = (plan.value.options || []).filter(
          (opt) => opt.selected && (opt.query || "").trim()
        );
        // 时间/站点是每个方向自己的偏好，只有单选时才带上，避免错误过滤
        const single = queries.length === 1 ? chosen[0] : null;

        error.value = "";
        result.value = { ...emptyResult(), query: queries[0] };
        summaryText.value = "";
        run.value = { runId: "", steps: [] };
        debugText.value = "";
        highlightRef.value = 0;
        stage.value = "results";
        running.value = true;
        streamingSummary.value = false;
        startTimer();

        controller = new AbortController();
        try {
          const resp = await fetch("/api/search/stream", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            signal: controller.signal,
            body: JSON.stringify({
              query: queries[0],
              queries: queries,
              intent: plan.value.intent || "",
              sources: sources.value,
              rerank: rerank.value,
              refine: selfCheck.value,
              summarize: true,
              page_size: 10,
              time_range:
                single && single.time_range && single.time_range !== "any"
                  ? single.time_range
                  : null,
              site: single ? single.site || null : null,
            }),
          });

          if (!resp.ok || !resp.body) {
            const body = await resp.json().catch(() => ({}));
            throw new Error(formatError(body));
          }
          await readStream(resp.body, handleEvent);
          remember(text.value);
        } catch (e) {
          if (e && e.name === "AbortError") {
            error.value = "已停止本次搜索（后台任务已取消）";
          } else {
            error.value = (e && e.message) || "搜索失败";
          }
        } finally {
          running.value = false;
          streamingSummary.value = false;
          stopTimer();
          controller = null;
        }
      }

      function stop() {
        if (controller) controller.abort();
      }

      function reset() {
        if (controller) controller.abort();
        stage.value = "input";
        plan.value = {
          intent: "",
          options: [],
          route: [],
          route_reason: "",
          warning: "",
          took_ms: 0,
        };
        result.value = emptyResult();
        summaryText.value = "";
        run.value = { runId: "", steps: [] };
        debugText.value = "";
        error.value = "";
      }

      // ---------------- 调试抽屉 ----------------
      async function toggleDebug() {
        showDebug.value = !showDebug.value;
        if (showDebug.value && !debugText.value) await loadMetrics();
      }

      async function loadTrace() {
        if (!run.value.runId) {
          debugText.value = "还没有 run_id，先跑一次搜索";
          return;
        }
        try {
          const resp = await fetch("/api/trace/" + run.value.runId);
          const data = await resp.json();
          debugText.value = JSON.stringify(data, null, 2);
        } catch (e) {
          debugText.value = "trace 读取失败：" + e.message;
        }
      }

      async function loadMetrics() {
        try {
          const resp = await fetch("/api/metrics");
          debugText.value = JSON.stringify(await resp.json(), null, 2);
        } catch (e) {
          debugText.value = "指标读取失败：" + e.message;
        }
      }

      // ---------------- 展示辅助 ----------------
      function sourceLabel(key) {
        return SOURCE_LABELS[key] || key;
      }

      function strategyLabel(key) {
        return STRATEGY_LABELS[key] || STRATEGY_LABELS.rewrite;
      }

      function prettyUrl(url) {
        if (!url) return "";
        const clean = url.replace(/^https?:\/\//, "").replace(/\/$/, "");
        return clean.length > 64 ? clean.slice(0, 64) + "…" : clean;
      }

      function scoreClass(score) {
        if (!score) return "";
        if (score >= 85) return "high";
        if (score >= 60) return "mid";
        return "low";
      }

      function tierLabel(key) {
        return TIER_LABELS[key] || "";
      }

      function timeLabel(value) {
        return { year: "近一年", month: "近一月" }[value] || "时间不限";
      }

      // SearXNG 有时给完整 ISO 时间，界面上只保留日期
      function formatDate(value) {
        if (!value) return "";
        const matched = String(value).match(/^(\d{4}-\d{2}-\d{2})/);
        return matched ? matched[1] : String(value).slice(0, 16);
      }

      async function checkHealth() {
        try {
          const resp = await fetch("/api/health");
          const data = await resp.json();
          health.value = data;
          const available = data.sources || [];
          // 只在首次成功时初始化勾选，之后的轮询不能覆盖用户的修改
          if (!healthLoaded) {
            healthLoaded = true;
            sources.value = available.filter((key) => key === "web" || key === "picture");
            if (!sources.value.length && available.length) sources.value = [available[0]];
            if (!data.llm_ready) selfCheck.value = false;
          }
        } catch (e) {
          /* 健康检查失败不阻塞主流程 */
        }
      }

      onMounted(function () {
        checkHealth();
        // 后端刚启动时 SearXNG 探活可能还没就绪，定时重试避免状态胶囊一直显示「未连接」
        healthTimer = setInterval(checkHealth, 20000);
      });
      onBeforeUnmount(function () {
        stopTimer();
        if (healthTimer) clearInterval(healthTimer);
        if (controller) controller.abort();
      });

      return {
        stage,
        text,
        loadingPlan,
        running,
        streamingSummary,
        error,
        rerank,
        selfCheck,
        sources,
        sourceOptions,
        history,
        examples,
        health,
        plan,
        result,
        run,
        showDebug,
        debugText,
        highlightRef,
        elapsed,
        summaryText,
        summaryHtml,
        hasCitation,
        selectedQueries,
        webResults,
        pictures,
        mixRows,
        mixLabel,
        dedupWarnings,
        citeAudit,
        citeClaims,
        searxngPill,
        onPlan,
        onSearch,
        stop,
        reset,
        useHistory,
        jumpToRef,
        onSummaryClick,
        toggleDebug,
        loadTrace,
        loadMetrics,
        sourceLabel,
        strategyLabel,
        prettyUrl,
        scoreClass,
        tierLabel,
        timeLabel,
        formatDate,
      };
    },
  }).mount("#app");
})();