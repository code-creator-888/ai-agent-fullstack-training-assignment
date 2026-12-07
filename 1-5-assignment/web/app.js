/* Agent 对话轨迹可视化：无框架、无外部依赖。 */
(() => {
  "use strict";

  const $ = (id) => document.getElementById(id);

  const KIND = {
    llm: { label: "模型", letter: "M", cls: "llm" },
    tool: { label: "工具", letter: "T", cls: "tool" },
    subagent: { label: "子 Agent", letter: "A", cls: "subagent" },
    user: { label: "输入", letter: "U", cls: "user" },
    system: { label: "系统", letter: "S", cls: "system" },
  };

  const STATUS = {
    completed: { label: "已完成", cls: "is-ok" },
    completed_with_errors: { label: "完成 · 有异常", cls: "is-warn" },
    failed: { label: "失败", cls: "is-bad" },
    aborted: { label: "已中止", cls: "is-idle" },
    ok: { label: "成功", cls: "is-ok" },
    warning: { label: "需关注", cls: "is-warn" },
    error: { label: "错误", cls: "is-bad" },
    running: { label: "进行中", cls: "is-warn" },
  };

  const state = {
    traces: [],
    current: null,
    cache: new Map(),
    selectedId: null,
    query: "",
    kinds: new Set(["llm", "tool", "subagent", "user"]),
    errorsOnly: false,
    zoom: 1,
  };

  let searchTimer = null;

  // ---------------------------------------------------------------- utils
  const esc = (value) =>
    String(value ?? "")
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;")
      .replaceAll('"', "&quot;")
      .replaceAll("'", "&#39;");

  const num = (value) => (Number.isFinite(value) ? Number(value) : 0);

  function fmtDuration(ms, precision = 2) {
    const value = num(ms);
    if (value < 1) return "0 ms";
    if (value < 1000) return `${Math.round(value)} ms`;
    if (value < 60000) return `${(value / 1000).toFixed(precision)} s`;
    const minutes = Math.floor(value / 60000);
    const seconds = (value % 60000) / 1000;
    return `${minutes} m ${seconds.toFixed(1)} s`;
  }

  function fmtOffset(ms) {
    const value = num(ms);
    if (value >= 60000) {
      const minutes = Math.floor(value / 60000);
      const seconds = Math.floor((value % 60000) / 1000);
      return `+${minutes}:${String(seconds).padStart(2, "0")}`;
    }
    return `+${(value / 1000).toFixed(value < 10000 ? 2 : 1)}s`;
  }

  function tickLabel(ms) {
    const value = num(ms);
    if (value >= 60000) {
      const minutes = Math.floor(value / 60000);
      const seconds = Math.round((value % 60000) / 1000);
      return `+${minutes}:${String(seconds).padStart(2, "0")}`;
    }
    if (value >= 10000) return `+${Math.round(value / 1000)}s`;
    return `+${(value / 1000).toFixed(1)}s`;
  }

  function fmtNumber(value) {
    const number = Number(value);
    return Number.isFinite(number) ? number.toLocaleString("en-US") : "—";
  }

  function fmtCost(value) {
    if (!Number.isFinite(value)) return "—";
    if (value === 0) return "$0";
    return value < 0.01 ? `$${value.toFixed(6)}` : `$${value.toFixed(4)}`;
  }

  function statusMeta(status) {
    return STATUS[status] || { label: status || "未知", cls: "is-idle" };
  }

  function kindMeta(kind) {
    return KIND[kind] || { label: kind || "其他", letter: "·", cls: "system" };
  }

  function baseTime() {
    const started = state.current?.started_at;
    const parsed = started ? Date.parse(started) : NaN;
    return Number.isFinite(parsed) ? parsed : null;
  }

  function fmtAbsolute(startMs) {
    const base = baseTime();
    if (base === null) return null;
    const date = new Date(base + num(startMs));
    const text = date.toLocaleString("zh-CN", { hour12: false });
    return `${text}.${String(date.getMilliseconds()).padStart(3, "0")}`;
  }

  function totalDuration() {
    if (!state.current) return 0;
    const recorded = num(state.current.duration_ms);
    const spans = state.current.spans || [];
    const end = spans.reduce((max, span) => Math.max(max, num(span.start_ms) + num(span.duration_ms)), 0);
    return Math.max(recorded, end, 1);
  }

  function depthOf(span, byId) {
    let depth = 0;
    let parent = span.parent_id;
    const seen = new Set([span.id]);
    while (parent && byId.has(parent) && depth < 8) {
      if (seen.has(parent)) break;
      seen.add(parent);
      depth += 1;
      parent = byId.get(parent).parent_id;
    }
    return depth;
  }

  function parentOf(span) {
    if (!span.parent_id || !state.current) return null;
    return (state.current.spans || []).find((item) => item.id === span.parent_id) || null;
  }

  function visibleSpans() {
    if (!state.current) return [];
    const query = state.query.trim().toLowerCase();
    return (state.current.spans || []).filter((span) => {
      if (!state.kinds.has(span.kind)) return false;
      if (state.errorsOnly && !["error", "aborted", "warning"].includes(span.status)) return false;
      if (!query) return true;
      const haystack = [span.name, span.summary, span.model, span.output, span.error, span.input]
        .filter(Boolean)
        .join("\n")
        .toLowerCase();
      return haystack.includes(query);
    });
  }

  function toast(message) {
    const node = $("toast");
    node.textContent = message;
    node.hidden = false;
    clearTimeout(toast.timer);
    toast.timer = setTimeout(() => {
      node.hidden = true;
    }, 3200);
  }

  // ---------------------------------------------------------------- data
  async function apiGet(path) {
    const response = await fetch(path, { headers: { Accept: "application/json" } });
    const payload = await response.json().catch(() => null);
    if (!response.ok || !payload?.ok) {
      throw new Error(payload?.error?.message || `请求失败（${response.status}）`);
    }
    return payload.data;
  }

  async function loadList() {
    state.traces = await apiGet("/api/traces");
    renderList();
  }

  async function selectTrace(id) {
    if (!id) return;
    try {
      let trace = state.cache.get(id);
      if (!trace) {
        trace = await apiGet(`/api/traces/${encodeURIComponent(id)}`);
        state.cache.set(id, trace);
      }
      state.current = trace;
      state.selectedId = null;
      document.body.classList.remove("has-selection");
      if (!state.traces.some((item) => item.id === id)) {
        state.traces.unshift(summaryOf(trace));
      }
      history.replaceState(null, "", `#${encodeURIComponent(id)}`);
      renderList();
      renderAll();
      $("btn-export").disabled = false;
    } catch (error) {
      toast(error.message);
    }
  }

  function summaryOf(trace) {
    return {
      id: trace.trace_id,
      title: trace.title,
      agent: trace.agent,
      workspace: trace.workspace,
      source: trace.source,
      started_at: trace.started_at,
      duration_ms: trace.duration_ms,
      status: trace.status,
      warnings: (trace.warnings || []).length,
      stats: trace.stats,
    };
  }

  // ---------------------------------------------------------------- list
  function renderList() {
    const container = $("trace-list");
    $("sample-count").textContent = state.traces.length ? `${state.traces.length} 个会话` : "";
    if (!state.traces.length) {
      container.innerHTML = '<div class="sidebar-empty">样本目录为空。点击右上角「导入轨迹」加载 JSONL / JSON。</div>';
      return;
    }

    const groups = new Map();
    for (const trace of state.traces) {
      const key = trace.workspace || "本地样本";
      if (!groups.has(key)) groups.set(key, []);
      groups.get(key).push(trace);
    }

    container.innerHTML = [...groups.entries()]
      .map(
        ([workspace, traces]) => `
        <div class="ws-group">
          <div class="ws-label"><span class="ws-folder" aria-hidden="true">▸</span>${esc(workspace)}</div>
          ${traces
            .map((trace) => {
              const status = statusMeta(trace.status);
              const dot = status.cls === "is-bad" ? "bad" : status.cls === "is-warn" ? "warn" : "";
              const active = trace.id === state.current?.trace_id ? " is-active" : "";
              return `
                <button class="trace-item${active}" type="button" data-trace-id="${esc(trace.id)}">
                  <span class="ti-title">${esc(trace.title)}</span>
                  <span class="ti-meta">
                    <i class="ti-dot ${dot}"></i>
                    <span>${esc(status.label)}</span>
                    <span class="sep"></span>
                    <span>${fmtDuration(trace.duration_ms, 1)}</span>
                    <span class="sep"></span>
                    <span>${num(trace.stats?.rounds)} 轮</span>
                  </span>
                </button>`;
            })
            .join("")}
        </div>`,
      )
      .join("");
  }

  // ---------------------------------------------------------------- headers
  function renderHeader() {
    const trace = state.current;
    if (!trace) return;
    const agent = trace.agent || {};
    const status = statusMeta(trace.status);
    $("trace-title").textContent = trace.title;
    const badge = $("trace-status");
    badge.hidden = false;
    badge.className = `badge ${status.cls}`;
    badge.textContent = status.label;
    $("hero-title").textContent = trace.title;
    const meta = [
      agent.name,
      agent.version ? `v${agent.version}` : null,
      agent.model,
      trace.workspace,
      trace.source?.kind ? String(trace.source.kind) : null,
    ].filter(Boolean);
    $("hero-sub").textContent = meta.join(" · ");
    document.title = `${trace.title} · Agent Trace`;
    renderWarnings();
  }

  function renderWarnings() {
    const node = $("warning-banner");
    const warnings = state.current?.warnings || [];
    if (!warnings.length) {
      node.hidden = true;
      node.innerHTML = "";
      return;
    }
    node.hidden = false;
    node.innerHTML = `<strong>数据提示（${warnings.length}）</strong><ul>${warnings
      .map((warning) => `<li>${esc(warning)}</li>`)
      .join("")}</ul>`;
  }

  function renderKpis() {
    const trace = state.current;
    const stats = trace.stats || {};
    const tokens = stats.tokens || {};
    const started = trace.started_at ? new Date(trace.started_at) : null;
    const startText = started && !Number.isNaN(started.getTime())
      ? started.toLocaleString("zh-CN", { hour12: false })
      : "开始时间未记录";
    const errorCount = num(stats.errors);
    const aborted = num(stats.aborted);
    const errorText = aborted ? `错误 ${errorCount} · 中止 ${aborted}` : `错误 ${errorCount} 次`;

    const cards = [
      { label: "总运行时长", value: fmtDuration(trace.duration_ms, 1), sub: startText },
      { label: "轮次", value: String(num(stats.rounds)), sub: `${num(stats.user_messages)} 条用户输入` },
      { label: "模型调用", value: String(num(stats.llm_calls)), sub: trace.agent?.model || "模型未记录" },
      { label: "工具调用", value: String(num(stats.tool_calls)), sub: `共 ${num(stats.span_count)} 次调用` },
      { label: "异常", value: String(errorCount + aborted), sub: errorText, alert: errorCount + aborted > 0 },
      {
        label: "Token",
        value: fmtNumber(tokens.total),
        sub: `输入 ${fmtNumber(tokens.input)} · 输出 ${fmtNumber(tokens.output)}`,
      },
      {
        label: "模型成本",
        value: fmtCost(stats.cost),
        sub: stats.cost == null ? "模型未上报" : "由 usage.cost 汇总",
      },
    ];
    $("kpis").innerHTML = cards
      .map(
        (card) => `
        <div class="kpi${card.alert ? " is-alert" : ""}">
          <div class="k-label">${esc(card.label)}</div>
          <div class="k-value">${esc(card.value)}</div>
          <div class="k-sub" title="${esc(card.sub)}">${esc(card.sub)}</div>
        </div>`,
      )
      .join("");
  }

  // ---------------------------------------------------------------- overview lanes
  function renderLanes() {
    const trace = state.current;
    const total = totalDuration();
    const spans = trace.spans || [];
    const rows = [
      { kind: "llm", label: "模型" },
      { kind: "tool", label: "工具" },
      { kind: "subagent", label: "子 Agent" },
      { kind: "user", label: "输入" },
    ];
    $("lanes").innerHTML = rows
      .map(({ kind, label }) => {
        const items = spans.filter((span) => span.kind === kind);
        const bars = items
          .map((span) => {
            const left = (num(span.start_ms) / total) * 100;
            const width = Math.max((num(span.duration_ms) / total) * 100, 0.18);
            const bad = ["error", "aborted"].includes(span.status) ? " is-error" : "";
            return `<span class="lane-bar is-${kind}${bad}" style="left:${left.toFixed(3)}%;width:${width.toFixed(3)}%"
                      data-span-id="${esc(span.id)}" title="${esc(`${span.name} · ${fmtDuration(span.duration_ms)}`)}"></span>`;
          })
          .join("");
        return `
          <div class="lane">
            <div class="lane-label">${esc(label)}</div>
            <div class="lane-track">${bars || '<span class="lane-empty">— 未记录 —</span>'}</div>
          </div>`;
      })
      .join("");
  }

  // ---------------------------------------------------------------- timeline
  function renderRuler() {
    const total = totalDuration();
    const step = niceStep(total);
    const inner = $("timeline-inner");
    inner.style.setProperty("--ticks", String(Math.max(total / step, 1)));
    const ticks = [];
    for (let value = 0; value <= total + step * 0.01; value += step) ticks.push(value);
    $("ruler").innerHTML = `
      <div class="ruler-label">轮次 / 调用</div>
      <div class="ruler-track">
        ${ticks
          .map(
            (value) =>
              `<span class="ruler-tick" style="left:${((value / total) * 100).toFixed(3)}%"><span>${esc(tickLabel(value))}</span></span>`,
          )
          .join("")}
      </div>
      <div class="ruler-tail">相对起点</div>`;
    $("timeline-total").textContent = `共 ${fmtDuration(total)} · ${(state.current.spans || []).length} 次调用`;
  }

  function niceStep(total) {
    const target = 6;
    const raw = Math.max(total / target, 1);
    const power = 10 ** Math.floor(Math.log10(raw));
    for (const factor of [1, 2, 2.5, 5, 10]) {
      const candidate = factor * power;
      if (candidate >= raw) return candidate;
    }
    return 10 * power;
  }

  function barClass(span) {
    if (span.status === "error") return "is-error";
    if (span.status === "aborted") return "is-aborted";
    if (span.status === "warning") return "is-warning";
    if (span.status === "running") return "is-running";
    if (span.kind === "user") return "is-user";
    return `is-${span.kind}`;
  }

  function renderRows() {
    const trace = state.current;
    const spans = visibleSpans();
    const byId = new Map((trace.spans || []).map((span) => [span.id, span]));
    const total = totalDuration();
    const zoom = state.zoom;
    const trackPx = Math.max(320, (window.innerWidth - 264 - 360 - 120) * zoom);

    $("visible-count").textContent = `${spans.length} / ${(trace.spans || []).length} 次调用`;
    $("timeline-empty").hidden = spans.length > 0;
    if (!spans.length) {
      $("rows").innerHTML = "";
      return;
    }

    const byRound = new Map();
    for (const span of spans) {
      const key = num(span.round) || 1;
      if (!byRound.has(key)) byRound.set(key, []);
      byRound.get(key).push(span);
    }

    const html = [];
    for (const round of trace.rounds || []) {
      const items = byRound.get(round.index) || [];
      if (!items.length) continue;
      const roundStart = Math.min(...items.map((span) => num(span.start_ms)));
      const roundEnd = Math.max(...items.map((span) => num(span.start_ms) + num(span.duration_ms)));
      const userText = round.user || "继续执行（工具结果回传）";
      html.push(`
        <div class="round-group" data-round="${round.index}">
          <div class="round-head">
            <div class="round-title">
              <span class="round-index">第 ${round.index} 轮</span>
              <span class="round-user" title="${esc(userText)}">${esc(userText)}</span>
            </div>
            <div class="round-span">
              <span class="round-bar" style="left:${((roundStart / total) * 100).toFixed(3)}%;width:${Math.max(((roundEnd - roundStart) / total) * 100, 0.3).toFixed(3)}%"></span>
            </div>
            <div class="round-meta">${items.length} 次 · ${fmtDuration(roundEnd - roundStart, 1)}</div>
          </div>`);

      for (const span of items) {
        const depth = depthOf(span, byId);
        const left = (num(span.start_ms) / total) * 100;
        const widthPct = (num(span.duration_ms) / total) * 100;
        const widthPx = (widthPct / 100) * trackPx;
        const showLabel = span.kind !== "user" && widthPx >= 46;
        const kind = kindMeta(span.kind);
        const iconError = ["error", "aborted"].includes(span.status) ? " is-error" : "";
        const parentMark = depth ? `<span class="row-parent-mark" aria-label="子调用">↳</span>` : "";
        const selected = span.id === state.selectedId ? " is-selected" : "";
        const durationText = span.kind === "user" ? "输入" : fmtDuration(span.duration_ms);
        html.push(`
          <div class="row${selected}" data-id="${esc(span.id)}" tabindex="0" role="button"
               aria-label="${esc(`${kind.label} ${span.name}，开始 ${fmtOffset(span.start_ms)}，持续 ${durationText}`)}">
            <div class="row-label" style="padding-left:${8 + depth * 16}px">
              <span class="kind-icon kind-${kind.cls}${iconError}">${kind.letter}</span>
              <span class="row-text">
                <span class="row-name">${parentMark}${esc(span.name)}</span>
                <span class="row-summary" title="${esc(span.summary)}">${esc(span.summary || "—")}</span>
              </span>
            </div>
            <div class="row-track">
              <span class="bar ${barClass(span)}" style="left:${left.toFixed(3)}%;width:${span.kind === "user" ? "auto" : `${Math.max(widthPct, 0.05).toFixed(3)}%`}"
                    data-span-id="${esc(span.id)}">${showLabel ? `<span>${esc(fmtDuration(span.duration_ms))}</span>` : ""}</span>
            </div>
            <div class="row-time"><span class="row-duration">${esc(durationText)}</span> · ${esc(fmtOffset(span.start_ms))}</div>
          </div>`);
      }
      html.push("</div>");
    }
    $("rows").innerHTML = html.join("");
  }

  // ---------------------------------------------------------------- detail
  function renderDetail() {
    const body = $("detail-body");
    const empty = $("detail-empty");
    if (!state.current) {
      body.hidden = true;
      empty.hidden = false;
      document.body.classList.remove("has-selection");
      return;
    }
    if (!state.selectedId) {
      empty.hidden = true;
      body.hidden = false;
      document.body.classList.remove("has-selection");
      renderTraceOverview(body);
      return;
    }
    const span = (state.current.spans || []).find((item) => item.id === state.selectedId);
    if (!span) {
      state.selectedId = null;
      renderDetail();
      return;
    }
    empty.hidden = true;
    body.hidden = false;
    document.body.classList.add("has-selection");

    const kind = kindMeta(span.kind);
    const status = statusMeta(span.status);
    const parent = parentOf(span);
    const absoluteStart = fmtAbsolute(span.start_ms);
    const absoluteEnd = fmtAbsolute(num(span.start_ms) + num(span.duration_ms));
    const tokens = span.tokens || null;

    const fields = [
      { label: "类别", value: `${kind.label}${span.model ? ` · ${span.model}` : ""}` },
      { label: "轮次", value: `第 ${num(span.round)} 轮` },
      {
        label: "开始时间",
        value: absoluteStart ? `${absoluteStart}（${fmtOffset(span.start_ms)}）` : `未记录绝对时间（${fmtOffset(span.start_ms)}）`,
        mono: true,
      },
      { label: "结束时间", value: absoluteEnd || "—", mono: true },
      { label: "持续时长", value: fmtDuration(span.duration_ms) },
      {
        label: "父调用",
        html: parent
          ? `<button class="parent-link" type="button" data-parent-id="${esc(parent.id)}">${esc(parent.name)} · ${esc(kindMeta(parent.kind).label)}</button>`
          : "无（顶层调用）",
      },
    ];

    const tokenHtml = tokens
      ? `<div class="token-row">
           <span class="token-pill">输入 <b>${fmtNumber(tokens.input)}</b></span>
           <span class="token-pill">输出 <b>${fmtNumber(tokens.output)}</b></span>
           <span class="token-pill">合计 <b>${fmtNumber(tokens.total)}</b></span>
           <span class="token-pill">成本 <b>${fmtCost(span.cost)}</b></span>
         </div>`
      : span.cost != null
        ? `<div class="token-row"><span class="token-pill">成本 <b>${fmtCost(span.cost)}</b></span></div>`
        : "";

    const toolCalls = span.attributes?.tool_calls;
    const inputText = span.input || (Array.isArray(toolCalls) && toolCalls.length ? JSON.stringify(toolCalls, null, 2) : null);
    const rawAttributes = span.attributes ? JSON.stringify(span.attributes, null, 2) : null;

    body.innerHTML = `
      <div class="detail-head">
        <span class="kind-icon kind-${kind.cls}${["error", "aborted"].includes(span.status) ? " is-error" : ""}">${kind.letter}</span>
        <div>
          <div class="detail-title">${esc(span.name)}</div>
          <div class="detail-sub">${esc(kind.label)} · 第 ${num(span.round)} 轮</div>
        </div>
        <span class="badge ${status.cls}" style="margin-left:auto">${esc(status.label)}</span>
      </div>

      <div class="detail-section">
        <h3>概览</h3>
        <dl class="field-grid">
          ${fields
            .map(
              (field) =>
                `<dt>${esc(field.label)}</dt><dd class="${field.mono ? "mono" : ""}">${field.html ?? esc(field.value)}</dd>`,
            )
            .join("")}
        </dl>
      </div>

      ${tokenHtml ? `<div class="detail-section"><h3>用量</h3>${tokenHtml}</div>` : ""}

      <div class="detail-section">
        <h3>内容摘要</h3>
        <div class="summary-box">${esc(span.summary || "（无摘要）")}</div>
      </div>

      ${inputText ? `<div class="detail-section"><h3>${span.kind === "llm" ? "工具调用" : "输入"}</h3><div class="code-box">${esc(inputText)}</div></div>` : ""}

      ${span.output && span.output !== span.error ? `<div class="detail-section"><h3>输出</h3><div class="code-box">${esc(span.output)}</div></div>` : ""}

      ${span.error ? `<div class="detail-section"><h3>错误信息</h3><div class="error-box">${esc(span.error)}</div></div>` : ""}

      ${rawAttributes ? `<div class="detail-section"><h3>原始属性</h3><details class="raw"><summary>展开 attributes（${Object.keys(span.attributes || {}).length} 项）</summary><div class="code-box">${esc(rawAttributes)}</div></details></div>` : ""}
    `;
    body.scrollTop = 0;
  }

  function renderTraceOverview(body) {
    const trace = state.current;
    const stats = trace.stats || {};
    const tokens = stats.tokens || {};
    const started = trace.started_at ? new Date(trace.started_at) : null;
    const startedText = started && !Number.isNaN(started.getTime())
      ? `${started.toLocaleString("zh-CN", { hour12: false })}.${String(started.getMilliseconds()).padStart(3, "0")}`
      : "未记录";
    const endText = started && !Number.isNaN(started.getTime())
      ? new Date(started.getTime() + num(trace.duration_ms)).toLocaleString("zh-CN", { hour12: false })
      : "—";
    const source = trace.source || {};
    const rows = [
      ["开始", startedText],
      ["结束", endText],
      ["总时长", fmtDuration(trace.duration_ms, 1)],
      ["轮次", `${num(stats.rounds)} 轮`],
      ["模型", [trace.agent?.name, trace.agent?.model].filter(Boolean).join(" · ") || "未记录"],
      ["调用", `${num(stats.llm_calls)} 次模型 · ${num(stats.tool_calls)} 次工具`],
      ["Token", `${fmtNumber(tokens.total)}（输入 ${fmtNumber(tokens.input)} / 输出 ${fmtNumber(tokens.output)}）`],
      ["成本", fmtCost(stats.cost)],
      ["来源", [source.kind, source.file].filter(Boolean).join(" · ") || "本地轨迹"],
    ];
    body.innerHTML = `
      <div class="detail-head">
        <span class="kind-icon kind-llm">◈</span>
        <div>
          <div class="detail-title">对话概览</div>
          <div class="detail-sub">${esc(trace.workspace || "本机工作区")}</div>
        </div>
        <span class="badge ${statusMeta(trace.status).cls}" style="margin-left:auto">${esc(statusMeta(trace.status).label)}</span>
      </div>

      <div class="detail-section">
        <h3>本次对话</h3>
        <dl class="field-grid">
          ${rows
            .map(
              ([label, value]) =>
                `<dt>${esc(label)}</dt><dd class="${["开始", "结束", "总时长"].includes(label) ? "mono" : ""}">${esc(value)}</dd>`,
            )
            .join("")}
        </dl>
      </div>

      <div class="detail-section">
        <h3>怎么读这张轨迹</h3>
        <div class="summary-box">横向是相对会话起点的耗时，每行是一次调用；点击任意行或色块，这里会展开它的开始时间、持续时长、输入输出、Token 与父子关系。工具行缩进在主调用下方，表示它是这次模型请求发起的调用。</div>
      </div>

      <div class="detail-section">
        <h3>包含的必填信息</h3>
        <div class="token-row">
          <span class="token-pill">总运行时长</span>
          <span class="token-pill">轮次</span>
          <span class="token-pill">开始时间</span>
          <span class="token-pill">持续时长</span>
          <span class="token-pill">内容摘要</span>
        </div>
      </div>
    `;
    body.scrollTop = 0;
  }

  function selectSpan(id, scroll = false) {
    state.selectedId = id;
    if (state.current) {
      history.replaceState(
        null,
        "",
        `#${encodeURIComponent(state.current.trace_id)}/${encodeURIComponent(id)}`,
      );
    }
    document.querySelectorAll(".row.is-selected").forEach((node) => node.classList.remove("is-selected"));
    const row = document.querySelector(`.row[data-id="${cssEscape(id)}"]`);
    if (row) {
      row.classList.add("is-selected");
      if (scroll) row.scrollIntoView({ block: "nearest", behavior: "smooth" });
    }
    renderDetail();
  }

  function cssEscape(value) {
    if (window.CSS?.escape) return CSS.escape(value);
    return String(value).replace(/["\\]/g, "\\$&");
  }

  // ---------------------------------------------------------------- filters
  function renderFilters() {
    if (!state.current) return;
    const spans = state.current.spans || [];
    const counts = {};
    for (const span of spans) counts[span.kind] = (counts[span.kind] || 0) + 1;
    const kinds = ["llm", "tool", "subagent", "user"];
    $("kind-filters").innerHTML = kinds
      .map((kind) => {
        const meta = kindMeta(kind);
        const active = state.kinds.has(kind) ? " is-active" : "";
        return `<button class="chip${active}" type="button" data-kind="${kind}" aria-pressed="${state.kinds.has(kind)}">
                  ${esc(meta.label)} <span class="count">${counts[kind] || 0}</span>
                </button>`;
      })
      .join("");
  }

  // ---------------------------------------------------------------- render
  function renderAll() {
    if (!state.current) return;
    renderHeader();
    renderKpis();
    renderFilters();
    renderLanes();
    renderRuler();
    renderRows();
    renderDetail();
    $("range-note")?.remove();
  }

  // ---------------------------------------------------------------- tooltip
  function bindTooltip() {
    const tooltip = $("tooltip");
    const rows = $("rows");
    rows.addEventListener("mousemove", (event) => {
      const target = event.target.closest(".bar[data-span-id], .row[data-id]");
      if (!target || !state.current) {
        tooltip.hidden = true;
        return;
      }
      const id = target.dataset.spanId || target.dataset.id;
      const span = (state.current.spans || []).find((item) => item.id === id);
      if (!span) return;
      const status = statusMeta(span.status);
      tooltip.innerHTML = `
        <strong>${esc(span.name)}</strong>
        <div class="tt-meta">${esc(kindMeta(span.kind).label)} · 第 ${num(span.round)} 轮 · ${esc(status.label)}</div>
        <div class="tt-meta">${esc(fmtOffset(span.start_ms))} · ${esc(fmtDuration(span.duration_ms))}</div>
        <div class="tt-summary">${esc(span.summary || "—")}</div>`;
      tooltip.hidden = false;
      const padding = 14;
      const width = tooltip.offsetWidth;
      const height = tooltip.offsetHeight;
      const left = Math.min(event.clientX + padding, window.innerWidth - width - 10);
      const top = event.clientY + padding + height > window.innerHeight
        ? event.clientY - height - padding
        : event.clientY + padding;
      tooltip.style.left = `${Math.max(8, left)}px`;
      tooltip.style.top = `${Math.max(8, top)}px`;
    });
    rows.addEventListener("mouseleave", () => {
      tooltip.hidden = true;
    });
  }

  // ---------------------------------------------------------------- events
  function bindEvents() {
    $("trace-list").addEventListener("click", (event) => {
      const button = event.target.closest("[data-trace-id]");
      if (button) selectTrace(button.dataset.traceId);
    });

    $("rows").addEventListener("click", (event) => {
      const target = event.target.closest(".bar[data-span-id], .row[data-id]");
      if (!target) return;
      selectSpan(target.dataset.spanId || target.dataset.id, true);
    });

    $("rows").addEventListener("keydown", (event) => {
      if (event.key !== "Enter" && event.key !== " ") return;
      const row = event.target.closest(".row[data-id]");
      if (!row) return;
      event.preventDefault();
      selectSpan(row.dataset.id, true);
    });

    $("lanes").addEventListener("click", (event) => {
      const bar = event.target.closest("[data-span-id]");
      if (bar) selectSpan(bar.dataset.spanId, true);
    });

    $("detail-body").addEventListener("click", (event) => {
      const link = event.target.closest("[data-parent-id]");
      if (link) selectSpan(link.dataset.parentId, true);
    });

    $("kind-filters").addEventListener("click", (event) => {
      const chip = event.target.closest("[data-kind]");
      if (!chip) return;
      const kind = chip.dataset.kind;
      if (state.kinds.has(kind)) state.kinds.delete(kind);
      else state.kinds.add(kind);
      renderFilters();
      renderRows();
    });

    $("btn-errors").addEventListener("click", () => {
      state.errorsOnly = !state.errorsOnly;
      $("btn-errors").classList.toggle("is-active", state.errorsOnly);
      $("btn-errors").setAttribute("aria-pressed", String(state.errorsOnly));
      renderRows();
    });

    $("search").addEventListener("input", (event) => {
      clearTimeout(searchTimer);
      searchTimer = setTimeout(() => {
        state.query = event.target.value;
        renderRows();
      }, 120);
    });

    document.querySelector(".zoom").addEventListener("click", (event) => {
      const button = event.target.closest("[data-zoom]");
      if (!button) return;
      state.zoom = Number(button.dataset.zoom) || 1;
      document.querySelectorAll(".zoom-btn").forEach((node) => node.classList.toggle("is-active", node === button));
      $("timeline-inner").style.width = `${state.zoom * 100}%`;
      renderRuler();
      renderRows();
    });

    $("btn-upload").addEventListener("click", () => $("file-input").click());
    $("file-input").addEventListener("change", async (event) => {
      const file = event.target.files?.[0];
      event.target.value = "";
      if (!file) return;
      try {
        const text = await file.text();
        const response = await fetch("/api/parse", {
          method: "POST",
          headers: { "Content-Type": "text/plain; charset=utf-8", "X-Filename": file.name },
          body: text,
        });
        const payload = await response.json().catch(() => null);
        if (!response.ok || !payload?.ok) {
          throw new Error(payload?.error?.message || "导入失败");
        }
        const trace = payload.data;
        state.cache.set(trace.trace_id, trace);
        state.traces.unshift(summaryOf(trace));
        await selectTrace(trace.trace_id);
        toast(`已导入 ${trace.title}`);
      } catch (error) {
        toast(error.message);
      }
    });

    $("btn-export").addEventListener("click", () => {
      if (!state.current) return;
      const blob = new Blob([JSON.stringify(state.current, null, 2)], { type: "application/json" });
      const link = document.createElement("a");
      const url = URL.createObjectURL(blob);
      link.href = url;
      link.download = `${state.current.trace_id}.trace.json`;
      document.body.appendChild(link);
      link.click();
      link.remove();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    });

    let resizeTimer = null;
    window.addEventListener("resize", () => {
      clearTimeout(resizeTimer);
      resizeTimer = setTimeout(() => {
        if (!state.current) return;
        renderRuler();
        renderRows();
      }, 150);
    });
  }

  // ---------------------------------------------------------------- init
  async function init() {
    bindEvents();
    bindTooltip();
    try {
      await loadList();
    } catch (error) {
      $("trace-list").innerHTML = `<div class="sidebar-empty">读取失败：${esc(error.message)}</div>`;
      toast(error.message);
      return;
    }
    const hash = decodeURIComponent(location.hash.replace(/^#/, ""));
    const [hashId, hashSpan] = hash.split("/");
    const preferred = state.traces.find((trace) => trace.id === hashId)?.id || state.traces[0]?.id;
    if (preferred) {
      await selectTrace(preferred);
      if (hashSpan) selectSpan(hashSpan, true);
    } else {
      $("kpis").innerHTML = "";
      $("lanes").innerHTML = "";
      $("rows").innerHTML = '<div class="empty-state">样本目录里没有轨迹文件。</div>';
    }
  }

  init();
})();
