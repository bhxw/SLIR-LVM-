/* TrustLogic 控制台前端逻辑：原生 JS，零 npm / 零外部 CDN 依赖 */
(function () {
  "use strict";

  // ------------------------------------------------------------------ 基础
  const $ = (sel, root) => (root || document).querySelector(sel);
  const $$ = (sel, root) => Array.from((root || document).querySelectorAll(sel));
  const state = {
    online: false,
    mode: "unknown",
    modeLabel: "未知",
    ws: null,
    wsRetry: 0,
    history: { t: [], pitch: [], servo: [], reject: [] },
    maxPoints: 120,
    jobs: {},
    activeJob: null,
    versions: [],
    confirmResolve: null,
  };

  // 能力位定义（与冻结规范 compiler/constants.py 一致）
  const CAP_READ_BITS = [
    [0, "俯仰角 pitch()"], [1, "横滚角 roll()"], [2, "加速度 acc()"],
    [3, "角速度 gyro()"], [4, "光照 lux()"], [5, "运行时间 uptime_ms()"],
    [16, "按键0 btn0()"], [17, "急停键 btn1()"], [18, "MPU 正常 mpu_ok()"],
    [19, "MPU 过期 mpu_stale()"], [20, "光照有效 lux_ok()"],
  ];
  const CAP_WRITE_BITS = [
    [0, "舵机1 servo1"], [1, "舵机2 servo2"], [2, "LED 常亮 led_on"],
    [3, "LED 闪烁 led_blink"], [4, "告警等级 alarm"], [6, "阈值参数 param_id"],
    [7, "阈值数值 param_value"], [8, "事件发射 emit"],
  ];

  function decodeCaps(read, write) {
    const out = [];
    CAP_READ_BITS.forEach(([bit, name]) => { if ((read >>> bit) & 1) out.push("读：" + name); });
    CAP_WRITE_BITS.forEach(([bit, name]) => { if ((write >>> bit) & 1) out.push("写：" + name); });
    return out;
  }

  // ------------------------------------------------------------------ 网络
  async function api(path, options) {
    const opts = Object.assign({ headers: { "Content-Type": "application/json" } }, options || {});
    let resp;
    try {
      resp = await fetch(path, opts);
    } catch (err) {
      setOnline(false);
      throw new Error("服务未连接：无法访问 " + path);
    }
    if (!resp.ok) {
      let detail = "";
      try { const data = await resp.json(); detail = data.detail || JSON.stringify(data); } catch (e) { detail = ""; }
      throw new Error("请求失败 " + resp.status + (detail ? "：" + detail : ""));
    }
    setOnline(true);
    const text = await resp.text();
    if (!text) return {};
    try { return JSON.parse(text); } catch (e) { return { raw: text }; }
  }

  function setOnline(ok) {
    state.online = ok;
    const banner = $("#offline-banner");
    if (ok) {
      banner.classList.add("hidden");
    } else {
      banner.classList.remove("hidden");
      $("#ws-badge").textContent = "实时通道 · 断开";
      $("#ws-badge").className = "badge badge-danger";
    }
  }

  function toast(message, isError) {
    const box = $("#job-progress");
    if (!box) return;
    const line = document.createElement("div");
    line.className = "line" + (isError ? " err" : "");
    line.textContent = message;
    box.appendChild(line);
    box.scrollTop = box.scrollHeight;
  }

  // ------------------------------------------------------------------ WebSocket
  function connectWS() {
    if (state.ws && (state.ws.readyState === WebSocket.OPEN || state.ws.readyState === WebSocket.CONNECTING)) return;
    const proto = location.protocol === "https:" ? "wss" : "ws";
    const url = proto + "://" + location.host + "/ws/hub";
    let ws;
    try { ws = new WebSocket(url); } catch (e) { return; }
    state.ws = ws;
    ws.onopen = () => {
      state.wsRetry = 0;
      $("#ws-badge").textContent = "实时通道 · 已连接";
      $("#ws-badge").className = "badge badge-ok";
      try { ws.send(JSON.stringify({ type: "ping" })); } catch (e) {}
    };
    ws.onmessage = (ev) => {
      let msg;
      try { msg = JSON.parse(ev.data); } catch (e) { return; }
      handleWsMessage(msg);
    };
    ws.onclose = () => {
      $("#ws-badge").textContent = "实时通道 · 重连中";
      $("#ws-badge").className = "badge badge-warn";
      const delay = Math.min(8000, 800 * Math.pow(1.6, state.wsRetry++));
      setTimeout(connectWS, delay);
    };
    ws.onerror = () => { try { ws.close(); } catch (e) {} };
  }

  function handleWsMessage(msg) {
    if (!msg || !msg.type) return;
    if (msg.type === "hello") {
      applyMode(msg.mode, msg.mode_label_zh);
    } else if (msg.type === "telemetry") {
      applyTelemetry(msg.nodes);
    } else if (msg.type === "job_progress") {
      if (msg.job_id === state.activeJob) toast("[" + (msg.event.stage || "阶段") + "] " + (msg.event.message || ""));
    } else if (msg.type === "job_update") {
      if (msg.job && msg.job.job_id === state.activeJob) renderJobProgress(msg.job);
    } else if (msg.type === "job_done") {
      if (msg.job_id === state.activeJob) pollJob(msg.job_id);
    } else if (msg.type === "deployment_event") {
      const stage = (msg.stage || msg.type) + " · " + (msg.reason_zh || "");
      toast("[下发] " + stage);
      if (["CONFIRMED", "ROLLED_BACK"].indexOf(msg.stage) >= 0) loadVersions();
    } else if (msg.type === "transport_changed") {
      applyMode(msg.mode, msg.label);
    } else if (msg.type === "attack_demo") {
      $("#attack-log").innerHTML = "<code>" + escapeHtml((msg.kind || "") + " → " +
        (msg.blocked ? "已拦截" : "未拦截") + "：" + (msg.reason_zh || "")) + "</code>";
    }
  }

  function applyMode(mode, label) {
    state.mode = mode || "unknown";
    state.modeLabel = label || (mode === "hardware" ? "真机桥接模式" : "仿真模式");
    const badge = $("#mode-badge");
    if (mode === "hardware") {
      badge.textContent = "真机在线";
      badge.className = "badge badge-ok";
    } else if (mode === "simulated") {
      badge.textContent = "仿真模式";
      badge.className = "badge badge-warn";
    } else {
      badge.textContent = "模式未知";
      badge.className = "badge badge-muted";
    }
    $("#footer-mode").textContent = "当前连接模式：" + state.modeLabel +
      (mode === "simulated" ? "（未接入真机桥，页面数据来自 PC 仿真节点）" : "");
  }

  // ------------------------------------------------------------------ 健康/遥测
  async function loadHealth() {
    try {
      const h = await api("/api/v1/health");
      applyMode(h.mode, h.mode_label_zh);
      const safety = $("#safety-badge");
      const anyFault = Object.values(h.nodes || {}).some((n) => n && n.fault_cnt > 0);
      safety.textContent = "Safety Kernel · " + (anyFault ? "有故障记录" : "运行中");
      safety.className = "badge " + (anyFault ? "badge-warn" : "badge-ok");
      if (h.registry) {
        const n = h.registry.total_versions || 0;
        $("#stat-reject").title = "版本库共 " + n + " 条版本记录";
      }
    } catch (err) {
      setOnline(false);
    }
  }

  async function loadTelemetry() {
    try {
      const data = await api("/api/v1/telemetry");
      applyTelemetry(data.nodes);
      if (data.user_reports) applyUserReports(data.user_reports);
    } catch (err) {
      setOnline(false);
    }
  }

  function applyUserReports(ur) {
    const a = ur["1"];
    const b = ur["2"];
    const elA = $("#stat-user-report-a");
    const elB = $("#stat-user-report-b");
    if (elA) elA.textContent = a && a.value !== undefined ? String(a.value) : "--";
    if (elB) elB.textContent = b && b.value !== undefined ? String(b.value) : "--";
  }

  function applyTelemetry(nodes) {
    if (!nodes) return;
    const a = nodes["1"] || {};
    const b = nodes["2"] || {};
    updateNodeBadge("#node-a", "A", a);
    updateNodeBadge("#node-b", "B", b);
    $("#stat-seq-a").textContent = a.online ? (a.active_seq ?? "--") : "--";
    $("#stat-seq-b").textContent = b.online ? (b.active_seq ?? "--") : "--";
    if (a.online) {
      const pitchDeg = (a.mpu_pitch_cdeg || 0) / 100;
      const rollDeg = (a.mpu_roll_cdeg || 0) / 100;
      $("#stat-pitch").textContent = pitchDeg.toFixed(2);
      $("#stat-roll").textContent = rollDeg.toFixed(2);
      $("#stat-servo").textContent = ((a.out_servo1_cdeg || 0) / 100).toFixed(2);
      $("#stat-reject").textContent = a.safety_reject_cnt ?? 0;
    }
    const now = Date.now();
    state.history.t.push(now);
    state.history.pitch.push(a.online ? (a.mpu_pitch_cdeg || 0) : null);
    state.history.servo.push(a.online ? (a.out_servo1_cdeg || 0) : null);
    state.history.reject.push(a.online ? (a.safety_reject_cnt || 0) : null);
    while (state.history.t.length > state.maxPoints) {
      ["t", "pitch", "servo", "reject"].forEach((k) => state.history[k].shift());
    }
    drawChart("#chart-pitch", state.history.pitch, "#4ea8ff", "pitch");
    drawChart("#chart-servo", state.history.servo, "#21d4a8", "servo1");
    renderTelemetryTable(nodes);
    $("#dash-updated").textContent = "最近更新：" + new Date().toLocaleTimeString();
  }

  function updateNodeBadge(sel, name, node) {
    const el = $(sel);
    if (!el) return;
    if (node && node.online) {
      el.textContent = name + " 节点 · seq " + (node.active_seq ?? 0) + (node.state ? " · " + node.state : "");
      el.className = "badge badge-ok";
      el.title = "active_seq=" + (node.active_seq ?? 0) + " confirmed_seq=" + (node.confirmed_seq ?? 0);
    } else {
      el.textContent = name + " 节点 · 离线";
      el.className = "badge badge-muted";
    }
  }

  function renderTelemetryTable(nodes) {
    const tbody = $("#telemetry-table tbody");
    const rows = ["1", "2"].map((key) => {
      const n = nodes[key] || {};
      if (!n.online) {
        return "<tr><td>" + (key === "1" ? "A" : "B") + "</td><td colspan='7' class='empty'>离线/无遥测</td></tr>";
      }
      return "<tr>" +
        "<td>" + (key === "1" ? "A" : "B") + "</td>" +
        "<td>" + escapeHtml(n.state_name || "-") + "</td>" +
        "<td>" + (n.active_seq ?? "-") + "</td>" +
        "<td>" + (n.confirmed_seq ?? "-") + "</td>" +
        "<td>" + (n.vm_fault_cnt ?? 0) + "</td>" +
        "<td>" + (n.safety_reject_cnt ?? 0) + "</td>" +
        "<td>" + (n.rollback_cnt ?? 0) + "</td>" +
        "<td>" + (n.last_err ?? 0) + "</td></tr>";
    });
    tbody.innerHTML = rows.join("");
  }

  // ------------------------------------------------------------------ Canvas 曲线
  function drawChart(sel, values, color, label) {
    const canvas = $(sel);
    if (!canvas) return;
    const dpr = window.devicePixelRatio || 1;
    const cssWidth = canvas.clientWidth || 720;
    const cssHeight = canvas.clientHeight || 240;
    if (canvas.width !== Math.round(cssWidth * dpr) || canvas.height !== Math.round(cssHeight * dpr)) {
      canvas.width = Math.round(cssWidth * dpr);
      canvas.height = Math.round(cssHeight * dpr);
    }
    const ctx = canvas.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, cssWidth, cssHeight);
    const padL = 46, padR = 12, padT = 14, padB = 22;
    const w = cssWidth - padL - padR, h = cssHeight - padT - padB;
    const nums = values.filter((v) => typeof v === "number");
    let min = 0, max = 1;
    if (nums.length) {
      min = Math.min.apply(null, nums);
      max = Math.max.apply(null, nums);
      if (min === max) { min -= 100; max += 100; }
      const span = max - min;
      min -= span * 0.08; max += span * 0.08;
    }
    // 网格
    ctx.strokeStyle = getCssVar("--border");
    ctx.lineWidth = 1;
    ctx.fillStyle = getCssVar("--text-dim");
    ctx.font = "11px " + getCssVar("--mono");
    for (let i = 0; i <= 4; i++) {
      const y = padT + (h * i) / 4;
      ctx.beginPath(); ctx.moveTo(padL, y); ctx.lineTo(padL + w, y); ctx.stroke();
      const val = max - ((max - min) * i) / 4;
      ctx.fillText(String(Math.round(val)), 6, y + 4);
    }
    // 曲线
    ctx.beginPath();
    let started = false;
    values.forEach((v, i) => {
      if (typeof v !== "number") { started = false; return; }
      const x = padL + (w * i) / Math.max(1, values.length - 1);
      const y = padT + h - ((v - min) / (max - min)) * h;
      if (!started) { ctx.moveTo(x, y); started = true; } else { ctx.lineTo(x, y); }
    });
    ctx.strokeStyle = color; ctx.lineWidth = 2; ctx.stroke();
    // 渐变填充
    const grad = ctx.createLinearGradient(0, padT, 0, padT + h);
    grad.addColorStop(0, hexToRgba(color, 0.28));
    grad.addColorStop(1, hexToRgba(color, 0.02));
    ctx.fillStyle = grad;
    const lastVals = values.map((v, i) => [v, i]);
    ctx.beginPath();
    let firstX = null, lastX = null;
    lastVals.forEach(([v, i]) => {
      if (typeof v !== "number") return;
      const x = padL + (w * i) / Math.max(1, values.length - 1);
      const y = padT + h - ((v - min) / (max - min)) * h;
      if (firstX === null) { firstX = x; ctx.moveTo(x, padT + h); ctx.lineTo(x, y); }
      else { ctx.lineTo(x, y); }
      lastX = x;
    });
    if (firstX !== null && lastX !== null) {
      ctx.lineTo(lastX, padT + h);
      ctx.lineTo(firstX, padT + h);
      ctx.closePath(); ctx.fill();
    }
    // 标题
    ctx.fillStyle = getCssVar("--text-dim");
    ctx.font = "11px " + getCssVar("--mono");
    ctx.fillText(label + " · 最近 " + (values.length) + " 点", padL + 4, padT + 12);
  }

  function getCssVar(name) {
    return getComputedStyle(document.documentElement).getPropertyValue(name).trim() || "#888";
  }
  function hexToRgba(hex, alpha) {
    const m = /^#([0-9a-f]{6})$/i.exec(hex);
    if (!m) return "rgba(100,150,255," + alpha + ")";
    const n = parseInt(m[1], 16);
    return "rgba(" + ((n >> 16) & 255) + "," + ((n >> 8) & 255) + "," + (n & 255) + "," + alpha + ")";
  }
  function escapeHtml(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, (c) => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
    })[c]);
  }

  // ------------------------------------------------------------------ 生成
  async function generateScene() {
    const instruction = $("#instruction").value.trim();
    if (!instruction) { toast("请先输入自然语言需求", true); return; }
    const payload = {
      instruction: instruction,
      level: $("#level").value,
      provider: $("#provider").value,
      strategy: $("#strategy").value,
      target_node: parseInt($("#target-node").value, 10),
      auto_deploy: $("#auto-deploy").checked,
      speak_feedback: $("#speak-feedback") ? $("#speak-feedback").checked : false,
      mode: "auto_trial",
    };
    $("#job-progress").innerHTML = "";
    $("#btn-generate").disabled = true;
    setResultStatus("生成中…", "badge-warn");
    try {
      const data = await api("/api/v1/scenes/generate", { method: "POST", body: JSON.stringify(payload) });
      state.activeJob = data.job_id;
      toast("已提交任务 " + data.job_id + "，正在生成…");
      pollJob(data.job_id);
    } catch (err) {
      toast(err.message, true);
      setResultStatus("提交失败", "badge-danger");
      $("#btn-generate").disabled = false;
    }
  }

  async function pollJob(jobId, tries) {
    tries = tries || 0;
    try {
      const job = await api("/api/v1/jobs/" + jobId);
      renderJobProgress(job);
      if (job.status === "running" || job.status === "queued") {
        if (tries < 600) setTimeout(() => pollJob(jobId, tries + 1), 900);
        return;
      }
      $("#btn-generate").disabled = false;
      renderResult(job);
      loadVersions();
      if (job.status === "completed") setResultStatus("生成成功", "badge-ok");
      else if (job.status === "failed") setResultStatus("生成失败", "badge-danger");
    } catch (err) {
      $("#btn-generate").disabled = false;
      toast(err.message, true);
      setResultStatus("查询失败", "badge-danger");
    }
  }

  function renderJobProgress(job) {
    if (!job || !job.progress) return;
    const box = $("#job-progress");
    box.innerHTML = job.progress.map((p) =>
      '<div class="line"><span class="stage">' + escapeHtml(p.stage || "…") + "</span>" +
      escapeHtml(p.message || "") + "</div>").join("");
    box.scrollTop = box.scrollHeight;
  }

  function setResultStatus(text, cls) {
    const el = $("#result-status");
    el.textContent = text;
    el.className = "badge " + (cls || "badge-muted");
  }

  function renderResult(job) {
    const r = job.result || {};
    const p = job.params || {};
    const attempts = r.attempts || [];
    const lastSeq = r.monotonic_seq ?? (attempts.length ? attempts[attempts.length - 1].monotonic_seq : "—");
    $("#res-semver").textContent = r.monotonic_seq ? "v1.0." + r.monotonic_seq : "--";
    $("#res-seq").textContent = lastSeq ?? "--";
    $("#res-size").textContent = r.package_len ? r.package_len + " B" : "—";
    $("#res-body").textContent = r.body_len ? r.body_len + " B" : "—";
    $("#res-attempts").textContent = r.total_attempts ?? attempts.length;
    $("#res-firstpass").textContent = r.first_pass_semantic ? "是（零重试）" :
      (r.first_pass_compile ? "首轮编译通过" : "首轮不通过");
    $("#res-tokens").textContent = (r.total_tokens_in ?? 0) + " / " + (r.total_tokens_out ?? 0);
    $("#res-cost").textContent = (typeof r.cost_usd === "number" ? "$" + r.cost_usd.toFixed(6) : "—") +
      " / ¥" + (typeof r.cost_cny === "number" ? r.cost_cny.toFixed(6) : "—");
    $("#res-latency").textContent = (r.latency_ms_total ?? 0) + " ms";
    $("#res-model").textContent = (p.model || r.model || "—");
    // 能力徽章
    const caps = decodeCaps(r.caps_read || 0, r.caps_write || 0);
    $("#res-caps").innerHTML = caps.length
      ? caps.map((c) => '<span class="cap-badge">' + escapeHtml(c) + "</span>").join("")
      : '<span class="tiny">无外部读写能力（纯常量逻辑）</span>';
    // 中文摘要
    $("#res-summary").textContent = r.summary_zh || (r.reason_zh || "（无摘要）");
    // SLIR
    $("#res-slir").innerHTML = "<code>" + escapeHtml(r.slir_text || "（无 SLIR 文本）") + "</code>";
    // 反汇编
    $("#res-disasm").innerHTML = "<code>" + escapeHtml(r.disasm || "（无字节码）") + "</code>";
    // 下发结果
    if (r.deploy) {
      toast("[下发] " + (r.deploy.stage || "") + "：" + (r.deploy.reason_zh || ""));
    }
    if (job.error) toast("错误：" + job.error, true);
    // C 变体（L0/L1）
    if ((r.level === "L0" || r.level === "L1") && r.hook_c_path) {
      toast("C 源码：" + r.hook_c_path + (r.bin_path ? "；App bin：" + r.bin_path : "；编译链接不可用"));
    }
  }

  // ------------------------------------------------------------------ 版本
  async function loadVersions() {
    try {
      const data = await api("/api/v1/versions?limit=100");
      state.versions = data.versions || [];
      renderVersions();
    } catch (err) {
      $("#versions-table tbody").innerHTML = '<tr><td colspan="9" class="empty">' + escapeHtml(err.message) + "</td></tr>";
    }
  }

  const STATUS_LABEL = {
    confirmed: ["已确认", "badge-ok"],
    trial: ["试运行", "badge-warn"],
    rolled_back: ["已回滚", "badge-danger"],
    rollback_reissue: ["回滚重发", "badge-info"],
    drafted: ["草稿", "badge-muted"],
    draft: ["草稿", "badge-muted"],
    rejected: ["已拒绝", "badge-muted"],
    failed: ["失败", "badge-danger"],
    staged: ["已就绪", "badge-info"],
    uploading: ["上传中", "badge-info"],
  };

  function renderVersions() {
    const tbody = $("#versions-table tbody");
    if (!state.versions.length) {
      tbody.innerHTML = '<tr><td colspan="9" class="empty">版本库为空：请先在编程台生成一个场景</td></tr>';
      return;
    }
    tbody.innerHTML = state.versions.map((v) => {
      const st = STATUS_LABEL[v.status] || [v.status || "未知", "badge-muted"];
      const caps = decodeCaps(v.caps_read || 0, v.caps_write || 0);
      const time = v.created_at ? new Date(v.created_at * 1000).toLocaleString() : "-";
      return "<tr>" +
        "<td><b>" + (v.monotonic_seq ?? "-") + "</b></td>" +
        "<td>" + escapeHtml(v.semver || "-") + (v.parent_seq ? "<br><span class='tiny'>parent " + v.parent_seq + "</span>" : "") + "</td>" +
        "<td>" + escapeHtml(v.level || "-") + "</td>" +
        "<td title='" + escapeHtml(v.instruction || "") + "'>" + escapeHtml((v.instruction || "").slice(0, 26)) + "</td>" +
        "<td>" + (v.size_bytes ?? 0) + " B</td>" +
        "<td class='tiny'>" + escapeHtml(caps.slice(0, 3).join("；")) + (caps.length > 3 ? " …" : "") + "</td>" +
        "<td><span class='badge " + st[1] + "'>" + st[0] + "</span></td>" +
        "<td class='tiny'>" + escapeHtml(time) + "</td>" +
        "<td><button class='btn btn-ghost' data-action='redeploy' data-vid='" + v.id + "'>下发此版本</button> " +
        "<button class='btn btn-outline' data-action='rollback' data-vid='" + v.id + "'>回滚到此逻辑</button></td>" +
        "</tr>";
    }).join("");
    $$("#versions-table button[data-action]").forEach((btn) => {
      btn.addEventListener("click", () => onVersionAction(btn.dataset.action, parseInt(btn.dataset.vid, 10)));
    });
  }

  function onVersionAction(action, vid) {
    const v = state.versions.find((x) => x.id === vid);
    const seq = v ? v.monotonic_seq : "?";
    if (action === "redeploy") {
      confirmAction("下发此版本", "将以【更大新序号】重新签名并灰度下发 seq=" + seq + " 的逻辑，确认继续？",
        async () => {
          const res = await api("/api/v1/versions/" + vid + "/redeploy", { method: "POST", body: "{}" });
          toast("[下发] " + (res.stage || "") + "：" + (res.reason_zh || ""));
          loadVersions();
        });
    } else {
      confirmAction("回滚到此逻辑", "将重建 seq=" + seq + " 的逻辑并以更大新序号下发（序号不回退），确认继续？",
        async () => {
          const res = await api("/api/v1/nodes/" + (v ? v.node : 1) + "/rollback",
            { method: "POST", body: JSON.stringify({ target_version_id: vid }) });
          toast("[回滚] " + (res.stage || "") + "：" + (res.reason_zh || ""));
          loadVersions();
        });
    }
  }

  async function rollbackPrevious() {
    confirmAction("立即回滚上一版本",
      "将对 A 节点触发板端本地回滚：切回上一已确认槽（序号不回退）。此操作会立即改变节点运行逻辑，确认继续？",
      async () => {
        const res = await api("/api/v1/nodes/1/rollback", { method: "POST", body: JSON.stringify({ target_version_id: null }) });
        toast("[回滚] " + (res.reason_zh || res.stage || "已触发"));
        loadVersions();
      });
  }

  // ------------------------------------------------------------------ 确认弹窗
  function confirmAction(title, body, onOk) {
    $("#modal-title").textContent = title;
    $("#modal-body").textContent = body;
    $("#modal").classList.remove("hidden");
    state.confirmResolve = onOk;
  }
  function closeModal() {
    $("#modal").classList.add("hidden");
    state.confirmResolve = null;
  }

  // ------------------------------------------------------------------ 攻击演示
  async function runAttack(kind) {
    const box = $("#atk-" + kind);
    box.textContent = "执行中…";
    box.className = "attack-result";
    $("#attack-log").innerHTML = "<code>[" + new Date().toLocaleTimeString() + "] 发起 " + kind + " …\n</code>";
    try {
      const res = await api("/api/v1/safety/attack_demo", { method: "POST", body: JSON.stringify({ kind: kind, node: 1 }) });
      box.textContent = (res.blocked ? "✔ 已拦截" : "✘ 未拦截") + " · " + (res.stage || "") +
        "\n" + (res.reason_zh || "") + "\n耗时 " + (res.elapsed_ms ?? "-") + " ms";
      box.className = "attack-result " + (res.blocked ? "blocked" : "failed");
      $("#attack-log").innerHTML += "<code>" + escapeHtml(
        (res.blocked ? "拦截成功" : "未拦截") + "：" + (res.reason_zh || "") + "\n" +
        JSON.stringify(res.detail || {}, null, 1)) + "</code>";
      loadVersions();
    } catch (err) {
      box.textContent = "失败：" + err.message;
      box.className = "attack-result failed";
      $("#attack-log").innerHTML += "<code>" + escapeHtml(err.message) + "</code>";
    }
  }

  // ------------------------------------------------------------------ 指标中心
  async function loadMetrics() {
    const root = $("#metrics-root");
    root.innerHTML = '<div class="empty">读取 artifacts/metrics …</div>';
    try {
      const data = await api("/api/v1/metrics");
      const files = data.files || [];
      if (!files.length) {
        root.innerHTML = '<div class="empty">artifacts/metrics 目录暂无 JSON 文件</div>';
        return;
      }
      root.innerHTML = files.map(renderMetricFile).join("");
    } catch (err) {
      root.innerHTML = '<div class="empty">读取失败：' + escapeHtml(err.message) + "</div>";
    }
  }

  function renderMetricFile(file) {
    let body = "";
    const data = file.data;
    if (data && typeof data === "object" && !Array.isArray(data)) {
      const rows = flattenMetrics(data);
      body = "<table class='metric-table'><thead><tr><th>指标</th><th>数值</th></tr></thead><tbody>" +
        rows.map(([k, v]) => "<tr><td>" + escapeHtml(k) + "</td><td>" + escapeHtml(v) + "</td></tr>").join("") +
        "</tbody></table>" +
        "<details><summary class='tiny'>查看原始 JSON</summary><pre class='metric-json'><code>" +
        escapeHtml(JSON.stringify(data, null, 2)) + "</code></pre></details>";
    } else {
      body = "<pre class='metric-json'><code>" + escapeHtml(JSON.stringify(data, null, 2)) + "</code></pre>";
    }
    return "<div class='metric-file'><h3>" + escapeHtml(file.file || "unknown.json") + "</h3>" +
      "<div class='metric-meta'>来源：<code>" + escapeHtml(file.path || "") + "</code> · 修改时间 " +
      escapeHtml(file.modified_at || "-") + " · " + (file.size_bytes || 0) + " 字节</div>" + body + "</div>";
  }

  function flattenMetrics(obj, prefix, out) {
    prefix = prefix || "";
    out = out || [];
    Object.keys(obj).forEach((key) => {
      const value = obj[key];
      const name = prefix ? prefix + "." + key : key;
      if (value && typeof value === "object" && !Array.isArray(value)) {
        flattenMetrics(value, name, out);
      } else if (Array.isArray(value)) {
        out.push([name, value.length > 8 ? "[" + value.length + " 项] " + JSON.stringify(value.slice(0, 8)) : JSON.stringify(value)]);
      } else {
        out.push([name, String(value)]);
      }
    });
    return out;
  }

  // ------------------------------------------------------------------ Tab / 初始化
  function switchTab(name) {
    $$(".nav-item").forEach((b) => b.classList.toggle("active", b.dataset.tab === name));
    $$(".tab-panel").forEach((p) => p.classList.toggle("active", p.id === "tab-" + name));
    if (name === "versions") loadVersions();
    if (name === "metrics") loadMetrics();
    if (name === "dashboard") loadTelemetry();
    try { localStorage.setItem("tl-tab", name); } catch (e) {}
  }

  function initTheme() {
    let theme = "dark";
    try { theme = localStorage.getItem("tl-theme") || "dark"; } catch (e) {}
    document.documentElement.setAttribute("data-theme", theme);
    $("#theme-toggle").addEventListener("click", () => {
      const next = document.documentElement.getAttribute("data-theme") === "dark" ? "light" : "dark";
      document.documentElement.setAttribute("data-theme", next);
      try { localStorage.setItem("tl-theme", next); } catch (e) {}
      drawChart("#chart-pitch", state.history.pitch, "#4ea8ff", "pitch");
      drawChart("#chart-servo", state.history.servo, "#21d4a8", "servo1");
    });
  }

  function init() {
    initTheme();
    $$(".nav-item").forEach((btn) => btn.addEventListener("click", () => {
      switchTab(btn.dataset.tab);
      try { history.replaceState(null, "", "#" + btn.dataset.tab); } catch (e) {}
    }));
    try {
      const hashTab = (location.hash || "").replace(/^#/, "");
      const last = (hashTab && $("#tab-" + hashTab)) ? hashTab : localStorage.getItem("tl-tab");
      if (last && $("#tab-" + last)) switchTab(last);
    } catch (e) {}

    $("#btn-generate").addEventListener("click", generateScene);
    $("#dash-refresh").addEventListener("click", () => { loadHealth(); loadTelemetry(); });
    $("#btn-versions-refresh").addEventListener("click", loadVersions);
    $("#btn-rollback-prev").addEventListener("click", rollbackPrevious);
    $("#btn-metrics-refresh").addEventListener("click", loadMetrics);
    $("#modal-cancel").addEventListener("click", closeModal);
    $("#modal-ok").addEventListener("click", async () => {
      const fn = state.confirmResolve;
      closeModal();
      if (fn) { try { await fn(); } catch (err) { toast(err.message, true); } }
    });
    $("#modal").addEventListener("click", (ev) => { if (ev.target.id === "modal") closeModal(); });
    $$("#examples .chip").forEach((chip) => chip.addEventListener("click", () => {
      $("#instruction").value = chip.dataset.text || chip.textContent;
    }));
    $$("button[data-attack]").forEach((btn) => btn.addEventListener("click", () => runAttack(btn.dataset.attack)));

    // 初始加载
    loadHealth();
    loadTelemetry();
    loadVersions();
    connectWS();
    setInterval(loadTelemetry, 1500);
    setInterval(loadHealth, 10000);
    setInterval(loadVersions, 15000);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
