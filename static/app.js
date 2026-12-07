/* eslint-disable no-console */
(function () {
  "use strict";

  const $ = (sel) => document.querySelector(sel);

  const COLORS = {
    new: "#1d6f83",
    legacy: "#b4552d",
    tail: "#e9a583",
    ecn: "#71b9c9",
    onset: "#18212b",
    grid: "#e8edf1",
    axis: "#7d8b99",
  };

  const state = {
    result: null,
    mode: "ecn",
  };

  // ---------------------------------------------------------------- helpers
  const fmt = (n, digits = 0) => {
    if (n === null || n === undefined) return "–";
    const v = Number(n);
    if (!Number.isFinite(v)) return "–";
    return v.toLocaleString("zh-CN", {
      minimumFractionDigits: digits,
      maximumFractionDigits: digits,
    });
  };

  const fmtMs = (ms) => (ms === null || ms === undefined ? "–" : `${fmt(ms, 1)} ms`);

  function escapeHtml(s) {
    return String(s)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  // ---------------------------------------------------------------- inputs
  const inputs = {
    egress: $("#egress"),
    buffer: $("#buffer"),
    threshold: $("#threshold"),
    echo: $("#echo"),
  };
  const ranges = {
    egress: $("#egressRange"),
    buffer: $("#bufferRange"),
    threshold: $("#thresholdRange"),
    echo: $("#echoRange"),
  };

  function syncPair(key) {
    const input = inputs[key];
    const range = ranges[key];
    input.addEventListener("input", () => {
      range.value = input.value;
      clampThreshold();
    });
    range.addEventListener("input", () => {
      input.value = range.value;
      clampThreshold();
    });
  }

  function clampThreshold() {
    const buf = Number(inputs.buffer.value) || 0;
    if (buf > 0) {
      inputs.threshold.max = String(buf);
      if (Number(inputs.threshold.value) > buf) inputs.threshold.value = String(buf);
      ranges.threshold.max = String(Math.max(1, Math.min(100, buf)));
    }
  }

  ["egress", "buffer", "threshold", "echo"].forEach(syncPair);

  function readParams() {
    return {
      egress_rate_pps: Number(inputs.egress.value),
      buffer_packets: Number(inputs.buffer.value),
      threshold_packets: Number(inputs.threshold.value),
      echo_delay_ms: Number(inputs.echo.value),
    };
  }

  function showError(msg) {
    const box = $("#error");
    if (!msg) {
      box.classList.remove("show");
      box.textContent = "";
      return;
    }
    box.classList.add("show");
    box.textContent = msg;
  }

  // ------------------------------------------------------------------ fetch
  async function loadDefaults() {
    try {
      const res = await fetch("/api/defaults");
      if (!res.ok) return;
      const data = await res.json();
      const net = data.network || {};
      inputs.egress.value = net.egress_rate_pps;
      ranges.egress.value = Math.min(3000, net.egress_rate_pps);
      inputs.buffer.value = net.buffer_packets;
      ranges.buffer.value = Math.min(100, net.buffer_packets);
      inputs.threshold.value = net.threshold_packets;
      ranges.threshold.value = net.threshold_packets;
      inputs.echo.value = net.echo_delay_ms;
      ranges.echo.value = net.echo_delay_ms;
      clampThreshold();
      renderChips(data.flows || []);
    } catch (err) {
      console.warn("defaults unavailable", err);
    }
  }

  function renderChips(flows) {
    const box = $("#flowChips");
    if (!box) return;
    box.innerHTML = flows
      .map(
        (f) => `
        <div class="chip">
          <span class="dot ${f.ecn_capable ? "new" : "legacy"}"></span>
          <span class="name">${escapeHtml(f.name)}</span>
          <span class="meta">${f.ecn_capable ? "ECN ✓" : "ECN ✗"} · ${fmt(f.initial_rate_pps)} pps · ${fmt(f.packet_count)} 包</span>
        </div>`
      )
      .join("");

    if (!flows.length) {
      box.innerHTML = `<div class="chip"><span class="meta">无法读取样例流定义</span></div>`;
    }
  }

  async function run() {
    const params = readParams();
    const bad = Object.entries(params).find(
      ([, v]) => !Number.isFinite(v)
    );
    if (bad) {
      showError("参数必须是有效数字");
      return;
    }
    if (params.threshold_packets > params.buffer_packets) {
      showError("拥塞门限不能超过缓冲上限");
      return;
    }
    showError(null);
    const btn = $("#run");
    btn.disabled = true;
    btn.textContent = "运行中…";
    try {
      const res = await fetch("/api/simulate", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(params),
      });
      const data = await res.json();
      if (!res.ok) {
        showError(data.error || `运行失败（HTTP ${res.status}）`);
        return;
      }
      state.result = data.result;
      render();
    } catch (err) {
      showError(`无法连接本地服务：${err.message}`);
    } finally {
      btn.disabled = false;
      btn.textContent = "运行两轮对照";
    }
  }

  // ---------------------------------------------------------------- render
  function render() {
    const r = state.result;
    $("#emptyState").hidden = true;
    $("#output").hidden = false;

    const cfg = r.ecn.config;
    $("#runStamp").textContent =
      `出口 ${fmt(cfg.egress_rate_pps)} pps · 缓冲 ${fmt(cfg.buffer_packets)} 包 · ` +
      `门限 ${fmt(cfg.threshold_packets)} 包 · 回显 ${fmt(cfg.echo_delay_ms)} ms`;
    $("#paramSummary").textContent =
      `两轮共用同一发包计划；仿真时长 尾丢 ${fmtMs(r.tail_drop.duration_ms)} / ` +
      `ECN ${fmtMs(r.ecn.duration_ms)}。`;

    const warnings = [];
    for (const run of [r.tail_drop, r.ecn]) {
      if (run.truncated) {
        warnings.push(
          `<span class="pill warn">${run.mode_label}：仿真达到时长上限，结果被截断</span>`
        );
      }
      if (run.rate_floor_hit) {
        warnings.push(
          `<span class="pill warn">${run.mode_label}：速率已触底（回显过密）</span>`
        );
      }
    }
    $("#warnings").innerHTML = warnings.length
      ? warnings.join("")
      : `<span>规则校验：${ruleCheck(r)}</span>`;

    renderTimeline(r);
    renderQueueChart(r);
    renderRateChart(r);
    renderModeTabs(r);
  }

  function ruleCheck(r) {
    const checks = [];
    for (const run of [r.tail_drop, r.ecn]) {
      const inv = run.invariants || {};
      const ok = Object.values(inv).every(Boolean);
      checks.push(`${run.mode_label} ${ok ? "✓" : "✗"}`);
    }
    const ecnCapable = r.ecn.flows.find((f) => f.ecn_capable);
    if (ecnCapable && ecnCapable.echoes_valid > 0) {
      checks.push(`回显降速 ${ecnCapable.echoes_valid} 次`);
    }
    return checks.join(" · ");
  }

  // -------------------------------------------------------------- timeline
  function renderTimeline(r) {
    const box = $("#timeline");
    const maxDur = Math.max(r.tail_drop.duration_ms, r.ecn.duration_ms, 1);
    box.innerHTML = [r.tail_drop, r.ecn]
      .map((run) => {
        const kind = run.mode === "ecn" ? "ecn" : "tail";
        const fill = Math.max(2, (run.duration_ms / maxDur) * 100);
        const onset = run.first_threshold_ms;
        const onsetPct = onset === null ? null : (onset / maxDur) * 100;
        const label =
          run.mode === "ecn"
            ? run.first_ecn_decision_kind === "mark"
              ? "首个门限决策：打标"
              : "首个门限决策：丢弃旧设备包"
            : "无 ECN 决策";
        const val = `${fmtMs(run.duration_ms)}` +
          (onset !== null ? ` · 首达门限 ${fmtMs(onset)}` : " · 未达门限");
        return `
          <div class="tl ${kind}">
            <span class="tag ${kind}">${run.mode === "ecn" ? "ECN" : "尾丢"}</span>
            <div class="bar" title="${escapeHtml(label)}">
              <div class="fill" style="left:0;width:${fill}%"></div>
              ${onsetPct === null ? "" : `<div class="onset" style="left:${onsetPct}%"></div>`}
            </div>
            <span class="val">${val}</span>
          </div>`;
      })
      .join("");

    $("#timeline").dataset.label = "timeline";
  }

  // ------------------------------------------------------------ SVG charts
  function chartFrame(w, h, pad) {
    const innerW = w - pad.left - pad.right;
    const innerH = h - pad.top - pad.bottom;
    return { innerW, innerH };
  }

  function axis(svg, { w, h, pad, yMax, xMax, yLabel, xLabel }) {
    const { innerW, innerH } = chartFrame(w, h, pad);
    const parts = [];
    const yTicks = niceTicks(yMax, 5);
    for (const t of yTicks) {
      const y = pad.top + innerH - (t / yMax) * innerH;
      parts.push(
        `<line x1="${pad.left}" y1="${y}" x2="${w - pad.right}" y2="${y}" stroke="${COLORS.grid}" stroke-width="1" />`
      );
      parts.push(
        `<text x="${pad.left - 7}" y="${y + 3.5}" text-anchor="end" font-size="10" fill="${COLORS.axis}" font-family="var(--mono)">${escapeHtml(
          String(t)
        )}</text>`
      );
    }
    const xTicks = niceTicks(xMax, 6);
    for (const t of xTicks) {
      const x = pad.left + (t / xMax) * innerW;
      parts.push(
        `<line x1="${x}" y1="${pad.top}" x2="${x}" y2="${pad.top + innerH}" stroke="${COLORS.grid}" stroke-width="1" />`
      );
      parts.push(
        `<text x="${x}" y="${pad.top + innerH + 15}" text-anchor="middle" font-size="10" fill="${COLORS.axis}" font-family="var(--mono)">${escapeHtml(
          String(t)
        )}</text>`
      );
    }
    const x0 = pad.left;
    const y0 = pad.top + innerH;
    const x1 = w - pad.right;
    const y1 = pad.top;
    parts.push(`<line x1="${x0}" y1="${y0}" x2="${x1}" y2="${y0}" stroke="${COLORS.axis}" stroke-width="1" />`);
    parts.push(`<line x1="${x0}" y1="${pad.top}" x2="${x0}" y2="${y0}" stroke="${COLORS.axis}" stroke-width="1" />`);
    parts.push(
      `<text x="${(x0 + x1) / 2}" y="${h - 4}" text-anchor="middle" font-size="10" fill="${COLORS.axis}">${escapeHtml(
        xLabel
      )}</text>`
    );
    parts.push(
      `<text x="${x0 - 6}" y="${pad.top - 8}" text-anchor="start" font-size="10" fill="${COLORS.axis}">${escapeHtml(
        yLabel
      )}</text>`
    );
    return parts.join("");
  }

  function niceTicks(max, count) {
    if (max <= 0) return [0];
    const raw = max / count;
    const mag = Math.pow(10, Math.floor(Math.log10(raw)));
    const norm = raw / mag;
    let step;
    if (norm <= 1) step = 1;
    else if (norm <= 2) step = 2;
    else if (norm <= 5) step = 5;
    else step = 10;
    step *= mag;
    const ticks = [];
    for (let v = 0; v <= max + 1e-9; v += step) ticks.push(round4(v));
    if (ticks[ticks.length - 1] < max) ticks.push(round4(max));
    return ticks;
  }

  const round4 = (v) => Math.round(v * 10000) / 10000;

  function stepPath(series, xMax, yMax, pad, w, h) {
    if (!series.length) return "";
    const innerW = w - pad.left - pad.right;
    const innerH = h - pad.top - pad.bottom;
    const X = (t) => pad.left + (Math.min(t, xMax) / xMax) * innerW;
    const Y = (v) => pad.top + innerH - (Math.max(0, v) / yMax) * innerH;
    let d = `M ${X(series[0][0])} ${Y(series[0][1])}`;
    for (let i = 1; i < series.length; i++) {
      const [t, v] = series[i];
      d += ` L ${X(t)} ${Y(v)}`;
    }
    // extend to the end so a flat final segment is visible
    d += ` L ${X(xMax)} ${Y(series[series.length - 1][1])}`;
    return d;
  }

  function renderQueueChart(r) {
    const svg = $("#queueChart");
    const w = Math.max(320, svg.clientWidth || 760);
    const h = 200;
    const pad = { left: 38, right: 14, top: 14, bottom: 24 };
    const maxDur = Math.max(r.tail_drop.duration_ms, r.ecn.duration_ms, 1);
    const yMax = Math.max(r.tail_drop.peak_queue, r.ecn.peak_queue, 1);
    const cfg = r.ecn.config;
    const bits = [];

    bits.push(axis(svg, { w, h, pad, yMax, xMax: maxDur, yLabel: "包", xLabel: "时间 (ms)" }));

    // threshold / buffer guide lines
    const innerH = h - pad.top - pad.bottom;
    const yLine = (v) => pad.top + innerH - (v / yMax) * innerH;
    if (cfg.threshold_packets <= yMax) {
      bits.push(
        `<line x1="${pad.left}" y1="${yLine(cfg.threshold_packets)}" x2="${w - pad.right}" y2="${yLine(
          cfg.threshold_packets
        )}" stroke="${COLORS.mark}" stroke-width="1" stroke-dasharray="4 3" />`
      );
      bits.push(
        `<text x="${w - pad.right}" y="${yLine(cfg.threshold_packets) - 4}" text-anchor="end" font-size="9.5" fill="${COLORS.mark}" font-family="var(--mono)">门限 ${cfg.threshold_packets}</text>`
      );
    }
    bits.push(
      `<line x1="${pad.left}" y1="${yLine(cfg.buffer_packets)}" x2="${w - pad.right}" y2="${yLine(
        cfg.buffer_packets
      )}" stroke="${COLORS.axis}" stroke-width="1" stroke-dasharray="2 3" />`
    );
    bits.push(
      `<text x="${w - pad.right}" y="${yLine(cfg.buffer_packets) - 4}" text-anchor="end" font-size="9.5" fill="${COLORS.axis}" font-family="var(--mono)">缓冲 ${cfg.buffer_packets}</text>`
    );

    // congestion onset markers (tail drop and ecn)
    for (const run of [r.tail_drop, r.ecn]) {
      if (run.first_threshold_ms === null) continue;
      const x = pad.left + (run.first_threshold_ms / maxDur) * (w - pad.left - pad.right);
      bits.push(
        `<line x1="${x}" y1="${pad.top}" x2="${x}" y2="${pad.top + innerH}" stroke="${COLORS.onset}" stroke-width="1.2" opacity="0.75" />`
      );
    }

    const tailPath = stepPath(r.tail_drop.queue_series, maxDur, yMax, pad, w, h);
    const ecnPath = stepPath(r.ecn.queue_series, maxDur, yMax, pad, w, h);
    bits.push(
      `<path d="${tailPath}" fill="none" stroke="${COLORS.tail}" stroke-width="1.6" stroke-linejoin="round" />`
    );
    bits.push(
      `<path d="${ecnPath}" fill="none" stroke="${COLORS.ecn}" stroke-width="1.6" stroke-linejoin="round" />`
    );

    svg.setAttribute("viewBox", `0 0 ${w} ${h}`);
    svg.innerHTML = bits.join("");
    $("#queueSub").textContent =
      `峰值 尾丢 ${r.tail_drop.peak_queue} 包 / ECN ${r.ecn.peak_queue} 包`;
    $("#queueLegend").innerHTML = `
      <span class="lg"><i style="background:${COLORS.tail}"></i>尾丢</span>
      <span class="lg"><i style="background:${COLORS.ecn}"></i>ECN</span>
      <span class="lg"><i style="background:${COLORS.mark}"></i>拥塞门限</span>
      <span class="lg"><i style="background:${COLORS.axis}"></i>缓冲上限</span>
      <span class="lg"><i style="background:${COLORS.onset}"></i>首达门限时点</span>`;
  }

  function renderRateChart(r) {
    const svg = $("#rateChart");
    const w = Math.max(320, svg.clientWidth || 760);
    const h = 200;
    const pad = { left: 44, right: 14, top: 14, bottom: 24 };
    const maxDur = Math.max(r.tail_drop.duration_ms, r.ecn.duration_ms, 1);
    const allRates = [];
    for (const run of [r.tail_drop, r.ecn]) {
      for (const key of Object.keys(run.rate_series)) {
        run.rate_series[key].forEach(([, v]) => allRates.push(v));
      }
    }
    const yMax = Math.max(...allRates, 1);
    const bits = [];
    bits.push(axis(svg, { w, h, pad, yMax, xMax: maxDur, yLabel: "包/秒", xLabel: "时间 (ms)" }));

    const innerH = h - pad.top - pad.bottom;

    // reduction markers (ECN new flow): red dashed vertical lines
    const ecnNew = r.ecn.flows.find((f) => f.ecn_capable);
    if (ecnNew) {
      for (const red of ecnNew.rate_reductions) {
        const x = pad.left + (red.time_ms / maxDur) * (w - pad.left - pad.right);
        bits.push(
          `<line x1="${x}" y1="${pad.top}" x2="${x}" y2="${pad.top + innerH}" stroke="${COLORS.mark}" stroke-width="1" stroke-dasharray="3 3" opacity="0.85" />`
        );
        const label = `${fmt(red.old_rate_pps)}→${fmt(red.new_rate_pps)}`;
        bits.push(
          `<text x="${x + 3}" y="${pad.top + 11}" font-size="9.5" fill="${COLORS.mark}" font-family="var(--mono)">${escapeHtml(label)}</text>`
        );
      }
    }

    const drawSeries = (points, color, width, dash) => {
      const d = stepPath(points, maxDur, yMax, pad, w, h);
      bits.push(
        `<path d="${d}" fill="none" stroke="${color}" stroke-width="${width}" stroke-dasharray="${dash || "none"}" stroke-linejoin="round" />`
      );
    };

    // tail drop rate lines are flat (no feedback) - draw as thin baselines
    const tailNew = r.tail_drop.flows.find((f) => f.ecn_capable);
    const tailLegacy = r.tail_drop.flows.find((f) => !f.ecn_capable);
    const ecnLegacy = r.ecn.flows.find((f) => !f.ecn_capable);
    if (tailNew) drawSeries(r.tail_drop.rate_series[tailNew.id], COLORS.tail, 1.3, "5 3");
    if (tailLegacy) drawSeries(r.tail_drop.rate_series[tailLegacy.id], "#c98a12", 1.3, "5 3");
    if (ecnLegacy) drawSeries(r.ecn.rate_series[ecnLegacy.id], COLORS.legacy, 1.6);
    if (ecnNew) drawSeries(r.ecn.rate_series[ecnNew.id], COLORS.new, 2);

    svg.setAttribute("viewBox", `0 0 ${w} ${h}`);
    svg.innerHTML = bits.join("");
    $("#rateSub").textContent =
      `实线：ECN 轮次 · 虚线：尾丢轮次 · 竖线：降速时点`;
    $("#rateLegend").innerHTML = `
      <span class="lg"><i style="background:${COLORS.new}"></i>ECN · 新设备</span>
      <span class="lg"><i style="background:${COLORS.legacy}"></i>ECN · 旧设备</span>
      <span class="lg"><i style="background:${COLORS.tail}"></i>尾丢 · 新设备（虚线）</span>
      <span class="lg"><i style="background:#c98a12"></i>尾丢 · 旧设备（虚线）</span>`;
  }

  // ------------------------------------------------------------- mode tabs
  function renderModeTabs(r) {
    const tabs = Array.from($("#modeTabs").querySelectorAll("button"));
    tabs.forEach((btn) => {
      btn.setAttribute("aria-pressed", btn.dataset.mode === state.mode ? "true" : "false");
      btn.onclick = () => {
        state.mode = btn.dataset.mode;
        renderModeTabs(r);
        renderFlowTable(r);
      };
    });
    renderFlowTable(r);
  }

  function renderFlowTable(r) {
    const run = r[state.mode];
    const cfg = r.ecn.config;
    const isEcn = run.mode === "ecn";
    const cols = isEcn
      ? ["出队", "打标送达", "门限丢弃", "队满丢弃", "回显 / 已采纳", "末速率", "降速记录"]
      : ["出队", "门限丢弃", "队满丢弃", "末速率"];

    const head = `
      <thead><tr>
        <th>流</th>
        <th>发包</th>
        ${cols.map((c) => `<th class="num">${c}</th>`).join("")}
      </tr></thead>`;

    const rows = run.flows
      .map((f) => {
        const dot = f.ecn_capable ? "new" : "legacy";
        const base = `
          <td><div class="flowcell"><span class="dot ${dot}"></span>${escapeHtml(f.name)}</div></td>
          <td class="num">${fmt(f.sent)}</td>
          <td class="num">${fmt(f.delivered)}</td>`;
        if (isEcn) {
          const reductions = f.rate_reductions.length
            ? f.rate_reductions
                .map(
                  (x) =>
                    `<span class="reduction" title="包 ${x.seq} 送达 ${fmtMs(
                      x.delivered_at_ms
                    )} + 回显时延 ${fmt(cfg.echo_delay_ms)} ms = ${fmtMs(
                      x.time_ms
                    )} 降速">${fmtMs(x.time_ms)} <b>${fmt(x.old_rate_pps)}→${fmt(
                      x.new_rate_pps
                    )}</b></span>`
                )
                .join("")
            : `<span class="muted">无</span>`;
          return `<tr>${base}
            <td class="num">${fmt(f.marked_delivered)}</td>
            <td class="num ${f.dropped_threshold ? "neg" : ""}">${fmt(f.dropped_threshold)}</td>
            <td class="num ${f.dropped_full ? "neg" : ""}">${fmt(f.dropped_full)}</td>
            <td class="num">${fmt(f.echo_generated)} / ${fmt(f.echoes_valid)}${f.echoes_ignored ? ` <span class="muted">(忽略 ${fmt(f.echoes_ignored)})</span>` : ""}</td>
            <td class="num">${fmt(f.final_rate_pps)}</td>
            <td class="ratechange">${reductions}</td>
          </tr>`;
        }
        return `<tr>${base}
          <td class="num">${fmt(f.dropped_threshold)}</td>
          <td class="num ${f.dropped_full ? "neg" : ""}">${fmt(f.dropped_full)}</td>
          <td class="num">${fmt(f.final_rate_pps)}</td>
        </tr>`;
      })
      .join("");

    $("#flowTable").innerHTML = head + `<tbody>${rows}</tbody>`;

    // episodes
    const eps = run.episodes;
    const sub = eps.length
      ? `${eps.length} 段（队列占用达到门限为开始，回落到门限以下为结束）`
      : "本轮没有达到拥塞门限";
    $("#episodeSub").textContent = sub;
    if (!eps.length) {
      $("#episodes").innerHTML = `<div class="empty" style="padding:18px">本轮队列未达到拥塞门限。</div>`;
    } else {
      $("#episodes").innerHTML = eps
        .map((ep) => {
          const marks = isEcn
            ? `打标 ${fmt(ep.marks)} · 门限丢弃 ${fmt(ep.threshold_drops)}`
            : `无操作`;
          const full = ep.full_drops ? ` · 队满丢弃 ${fmt(ep.full_drops)}` : "";
          return `
            <div class="episode">
              <span class="no">${String(ep.index).padStart(2, "0")}</span>
              <div>
                <div class="head">${fmtMs(ep.start_ms)} → ${fmtMs(ep.end_ms)} · 峰值 ${ep.peak_queue} 包</div>
                <div class="detail">${marks}${full}${ep.full_drops && !isEcn ? "" : ""}</div>
              </div>
            </div>`;
        })
        .join("");
    }
  }

  // --------------------------------------------------------------- startup
  $("#run").addEventListener("click", run);
  window.addEventListener("resize", () => {
    if (state.result) {
      renderQueueChart(state.result);
      renderRateChart(state.result);
    }
  });

  loadDefaults().then(() => {
    // First paint with default parameters so the page is useful on open.
    run();
  });
})();
