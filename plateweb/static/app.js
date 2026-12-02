/* BPL1 comparison window controller.
 * All compression decisions come from the Python platecodec core via /api;
 * this file only decodes base64 plate bits, renders canvases and handles
 * row-level interaction and error feedback.
 */
"use strict";

const $ = (id) => document.getElementById(id);

const MODE_LABEL = {
  auto: "auto 逐行择短",
  rle: "rle 行内游程",
  edge: "edge 行间边缘",
  edge_restart: "edge_restart 周期重启",
  raw: "raw 原始位图",
};
const STATUS_LABEL = {
  ok: "正常", recovered: "已恢复", unverified: "未验证(最佳努力)",
  crc_fail: "CRC 失败", corrupt: "损坏", decode_fail: "解码拒绝",
  pix_mismatch: "像素校验不符", truncated: "截断", missing: "缺失",
  sync_error: "同步丢失", hdr_error: "行头非法", lost_chain: "预测链丢失",
};
const BAD_NO_RENDER = new Set([
  "crc_fail", "corrupt", "decode_fail", "pix_mismatch",
  "truncated", "missing", "sync_error", "hdr_error", "lost_chain",
]);

const CHART = { W: 900, H: 150, L: 40, R: 12, T: 12, B: 26 };

const state = {
  samples: [],
  source: null,
  sourceLabel: "",
  mode: "edge_restart",
  interval: 8,
  original: null,        // {w,h,packed:Uint8Array}
  analysis: null,
  primary: null,         // summary + packed + diffs
  variants: [],
  view: null,            // current rendered view
  viewKind: "decoded",
  selectedRow: null,
  hoverRow: null,
  showDiff: true,
  upload: null,           // {imageData,w,h}
};

// ---------------------------------------------------------------- utilities

function b64ToBytes(b64) {
  const bin = atob(b64);
  const out = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
  return out;
}

function bytesToB64(bytes) {
  let s = "";
  const CHUNK = 0x8000;
  for (let i = 0; i < bytes.length; i += CHUNK) {
    s += String.fromCharCode.apply(null, bytes.subarray(i, i + CHUNK));
  }
  return btoa(s);
}

function bitAt(packed, w, x, y) {
  const rb = (w + 7) >> 3;
  const i = y * rb + (x >> 3);
  return (packed[i] >> (7 - (x & 7))) & 1;
}

function escapeHtml(s) {
  return String(s == null ? "" : s).replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[c]));
}

function setRunStatus(text, kind) {
  const el = $("runStatus");
  el.textContent = text || "";
  el.className = "run-status" + (kind ? " " + kind : "");
}

function showErrorBanner(msg) {
  const b = $("errorBanner");
  b.textContent = "内核失败反馈：" + msg;
  b.hidden = false;
}
function clearErrorBanner() {
  $("errorBanner").hidden = true;
  $("errorBanner").textContent = "";
}

// ---------------------------------------------------------------- samples

async function loadSamples() {
  const res = await fetch("/api/samples");
  const data = await res.json();
  state.samples = data.samples;
  const list = $("sampleList");
  list.innerHTML = "";
  const defaultSeed = { lineart: 7, scanned: 11, random: 1, random_sparse: 2 };
  state.samples.forEach((s, idx) => {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "sample-card" + (s.id === "lineart" ? " active" : "");
    btn.dataset.id = s.id;
    btn.innerHTML = `<span class="sc-name">${escapeHtml(s.name)}</span>
      <span class="sc-desc">${escapeHtml(s.desc)}</span>`;
    btn.addEventListener("click", () => {
      document.querySelectorAll(".sample-card").forEach((c) => c.classList.remove("active"));
      btn.classList.add("active");
      const seed = defaultSeed[s.id] ?? 0;
      $("seedInput").value = seed;
      state.source = { kind: "sample", id: s.id, seed };
      state.sourceLabel = s.name;
      runAnalysis();
    });
    list.appendChild(btn);
  });
  // initial selection
  $("seedInput").value = 7;
  state.source = { kind: "sample", id: "lineart", seed: 7 };
  state.sourceLabel = "自制线稿";
  runAnalysis();
}

$("btnReseed").addEventListener("click", () => {
  const card = document.querySelector(".sample-card.active");
  if (card) {
    const seed = Math.floor(Math.random() * 100000);
    $("seedInput").value = seed;
    state.source = { kind: "sample", id: card.dataset.id, seed };
    state.sourceLabel = card.querySelector(".sc-name").textContent;
    runAnalysis();
  }
});
$("seedInput").addEventListener("change", () => {
  const card = document.querySelector(".sample-card.active");
  if (card && state.source && state.source.kind === "sample") {
    state.source.seed = parseInt($("seedInput").value, 10) || 0;
  }
});

// ---------------------------------------------------------------- upload

$("fileInput").addEventListener("change", async (e) => {
  const file = e.target.files && e.target.files[0];
  if (!file) return;
  try {
    const url = URL.createObjectURL(file);
    const img = new Image();
    await new Promise((resolve, reject) => {
      img.onload = resolve;
      img.onerror = reject;
      img.src = url;
    });
    let w = img.naturalWidth, h = img.naturalHeight;
    const cap = 1600;
    const scale = Math.min(1, cap / Math.max(w, h));
    w = Math.max(1, Math.round(w * scale));
    h = Math.max(1, Math.round(h * scale));
    const c = document.createElement("canvas");
    c.width = w; c.height = h;
    const ctx = c.getContext("2d", { willReadFrequently: true });
    ctx.fillStyle = "#fff";
    ctx.fillRect(0, 0, w, h);
    ctx.drawImage(img, 0, 0, w, h);
    const imageData = ctx.getImageData(0, 0, w, h);
    URL.revokeObjectURL(url);
    state.upload = { imageData, w, h, name: file.name };
    document.querySelectorAll(".sample-card").forEach((c) => c.classList.remove("active"));
    applyThresholdToUpload();
    $("uploadInfo").textContent = `已载入 ${file.name}（${w}×${h}），阈值化后可运行编码。`;
  } catch (err) {
    showErrorBanner("图片读取失败：" + err.message);
    setRunStatus("上传图片解码失败：" + err.message, "err");
  }
});

$("thresholdInput").addEventListener("input", () => {
  $("thresholdVal").textContent = $("thresholdInput").value;
  if (state.upload) applyThresholdToUpload();
});
$("invertInput").addEventListener("change", () => {
  if (state.upload) applyThresholdToUpload();
});

function applyThresholdToUpload() {
  const { imageData, w, h } = state.upload;
  const threshold = parseInt($("thresholdInput").value, 10);
  const invert = $("invertInput").checked;
  const rb = (w + 7) >> 3;
  const packed = new Uint8Array(rb * h);
  const d = imageData.data;
  let ink = 0;
  for (let y = 0; y < h; y++) {
    for (let x = 0; x < w; x++) {
      const p = (y * w + x) * 4;
      const lum = (299 * d[p] + 587 * d[p + 1] + 114 * d[p + 2]) / 1000;
      let black = lum < threshold ? 1 : 0;
      if (invert) black = 1 - black;
      if (black) {
        packed[y * rb + (x >> 3)] |= 1 << (7 - (x & 7));
        ink++;
      }
    }
  }
  state.source = { kind: "bits", width: w, height: h, packed_b64: bytesToB64(packed) };
  state.sourceLabel = state.upload.name;
  state.original = { w, h, packed };
  state.view = {
    kind: "original", label: "上传二值图版（阈值化）", w, h, packed,
    diffs: new Array(h).fill(0), statuses: null, corrRows: null,
  };
  state.viewKind = "original";
  $("canvasPlaceholder").classList.add("hidden");
  renderPlate();
  renderChart();
  renderRowDetail();
  setRunStatus(`上传图已二值化：${w}×${h}，墨点 ${ink}（${(100 * ink / (w * h)).toFixed(1)}%）。点击运行编码。`, "ok");
}

// ---------------------------------------------------------------- controls

function syncModeControls() {
  state.mode = $("modeSelect").value;
  state.interval = parseInt($("intervalSelect").value, 10);
  $("intervalField").style.opacity = state.mode === "edge_restart" ? "1" : "0.45";
  $("intervalSelect").disabled = state.mode !== "edge_restart";
}
$("modeSelect").addEventListener("change", () => { syncModeControls(); });
$("intervalSelect").addEventListener("change", () => { syncModeControls(); });
$("diffToggle").addEventListener("change", (e) => {
  state.showDiff = e.target.checked;
  renderPlate();
});
$("corruptEnable").addEventListener("change", () => {
  const on = $("corruptEnable").checked;
  $("faultRow").disabled = !on;
  $("faultKind").disabled = !on;
  $("faultBits").disabled = !on;
  $("faultSeed").disabled = !on;
  $("policySelect").disabled = !on;
  if (!on && state.analysis && state.analysis.corruption) {
    showDecodedView();
    setActiveTab("decoded");
  }
});
["faultRow", "faultKind", "faultBits", "faultSeed", "policySelect"].forEach((id) => {
  $(id).addEventListener("change", () => {});
});

// ---------------------------------------------------------------- run

$("btnRun").addEventListener("click", runAnalysis);
$("btnDownloadBpl").addEventListener("click", downloadBpl);
$("btnDownloadPng").addEventListener("click", downloadPng);

async function runAnalysis() {
  clearErrorBanner();
  if (!state.source) {
    showErrorBanner("请先选择或载入一张图版。");
    return;
  }
  syncModeControls();
  const btn = $("btnRun");
  btn.disabled = true;
  setRunStatus("正在调用 BPL1 内核编码并严格解码…", "busy");

  const body = {
    source: state.source,
    source_label: state.sourceLabel || "",
    mode: state.mode,
    interval: state.interval,
  };
  if ($("corruptEnable").checked) {
    const h = state.original ? state.original.h : 240;
    const y = parseInt($("faultRow").value, 10);
    if (!Number.isInteger(y) || y < 0 || y >= h) {
      btn.disabled = false;
      const msg = `损坏行号 y=${$("faultRow").value} 超出当前图版行范围 [0,${h - 1}]，已拒绝提交。`;
      showErrorBanner(msg);
      setRunStatus(msg, "err");
      return;
    }
    body.corruption = {
      row: y,
      kind: $("faultKind").value,
      bits: parseInt($("faultBits").value, 10) || 1,
      seed: parseInt($("faultSeed").value, 10) || 0,
      policy: $("policySelect").value,
    };
  }

  try {
    const res = await fetch("/api/analyze", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    const data = await res.json();
    if (!res.ok || data.ok === false) {
      const msg = (data.error && data.error.message) || `HTTP ${res.status}`;
      throw new Error(msg);
    }
    applyAnalysis(data);
    const p = data.primary;
    let msg = `完成：${MODE_LABEL[p.mode]}，码流 ${p.size_bytes} B，压缩率 ${(p.ratio_vs_raw * 100).toFixed(1)}%，严格还原差异 ${p.total_diff} 像素。`;
    if (data.corruption) {
      const c = data.corruption;
      msg += ` 损坏实验：失效 ${c.span_rows} 行（y ${c.failure_start}–${c.failure_end}），恢复点 ${c.recovered_at == null ? "无" : "y=" + c.recovered_at}。`;
    }
    setRunStatus(msg, "ok");
  } catch (err) {
    showErrorBanner(err.message);
    setRunStatus("编码/解码失败，反馈已显示在图版结果区：" + err.message, "err");
  } finally {
    btn.disabled = false;
  }
}

function applyAnalysis(data) {
  state.analysis = data;
  state.original = {
    w: data.plate.width, h: data.plate.height,
    packed: b64ToBytes(data.plate.packed_b64),
  };
  const p = data.primary;
  state.primary = {
    ...p,
    packed: b64ToBytes(p.decoded_packed_b64),
    diffs: p.diff_per_row,
  };
  state.variants = data.variants.map((v) => ({
    ...v,
    packed: b64ToBytes(v.decoded_packed_b64),
  }));
  state.selectedRow = null;

  renderStats(state.primary);
  renderChips(state.primary);
  renderCompare();
  renderCorrPanel(data.corruption);
  $("btnDownloadBpl").disabled = false;

  if (data.corruption && $("corruptEnable").checked) {
    showCorruptView();
    setActiveTab("corrupt");
  } else {
    showDecodedView();
    setActiveTab("decoded");
  }
  $("canvasPlaceholder").classList.add("hidden");
  renderPlate();
  renderChart();
  renderRowDetail();
}

// ---------------------------------------------------------------- views

function showDecodedView() {
  if (!state.primary) return;
  state.viewKind = "decoded";
  state.view = {
    kind: "decoded",
    label: `解码图版 · ${MODE_LABEL[state.primary.mode]}（与原始逐像素一致）`,
    w: state.primary.width || state.original.w,
    h: state.primary.height || state.original.h,
    packed: state.primary.packed,
    diffs: state.primary.diffs,
    statuses: null,
    corrRows: null,
  };
  $("viewLabel").textContent = state.view.label;
  markCompareActive(state.primary.mode);
  renderPlate(); renderChart(); renderRowDetail();
}

function showOriginalView() {
  if (!state.original) return;
  state.viewKind = "original";
  state.view = {
    kind: "original", label: "原始二值图版",
    w: state.original.w, h: state.original.h, packed: state.original.packed,
    diffs: new Array(state.original.h).fill(0), statuses: null, corrRows: null,
  };
  $("viewLabel").textContent = state.view.label;
  renderPlate(); renderChart(); renderRowDetail();
}

function showCorruptView() {
  const c = state.analysis && state.analysis.corruption;
  if (!c) return;
  state.viewKind = "corrupt";
  state.view = {
    kind: "corrupt",
    label: `损坏恢复图版 · ${c.policy} / ${c.strategy_mode}` +
      (c.recovered_at == null ? "（未完全恢复）" : `（y=${c.recovered_at} 恢复）`),
    w: c.width, h: c.height,
    packed: b64ToBytes(c.render_packed_b64),
    diffs: c.rows.map((r) => r.diff_vs_original == null ? c.width : r.diff_vs_original),
    statuses: c.statuses,
    corrRows: c.rows,
  };
  $("viewLabel").textContent = state.view.label;
  renderPlate(); renderChart(); renderRowDetail();
}

function showVariant(i) {
  const v = state.variants[i];
  if (!v) return;
  state.mode = v.mode;
  $("modeSelect").value = v.mode;
  syncModeControls();
  state.viewKind = "variant";
  state.view = {
    kind: "variant",
    label: `对照策略：${MODE_LABEL[v.mode]} · ${v.size_bytes} B · 差异 ${v.total_diff}`,
    w: state.original.w, h: state.original.h,
    packed: v.packed,
    diffs: v.diff_per_row,
    statuses: null, corrRows: null,
  };
  $("viewLabel").textContent = state.view.label;
  renderStats(v);
  renderChips(v);
  markCompareActive(v.mode);
  setActiveTab("decoded");
  renderPlate(); renderChart(); renderRowDetail();
}

function setActiveTab(view) {
  document.querySelectorAll(".tab").forEach((t) => {
    t.classList.toggle("active", t.dataset.view === view);
  });
  $("tabCorrupt").hidden = !(state.analysis && state.analysis.corruption);
}
document.querySelectorAll(".tab").forEach((t) => {
  t.addEventListener("click", () => {
    const v = t.dataset.view;
    setActiveTab(v);
    if (v === "decoded") showDecodedView();
    else if (v === "original") showOriginalView();
    else if (v === "corrupt") showCorruptView();
  });
});

// ---------------------------------------------------------------- canvas

function renderPlate() {
  const canvas = $("plateCanvas");
  const view = state.view;
  if (!view) return;
  const { w, h, packed } = view;
  canvas.width = w;
  canvas.height = h;
  const ctx = canvas.getContext("2d");
  const img = ctx.createImageData(w, h);
  const d = img.data;
  const rb = (w + 7) >> 3;
  const orig = state.original ? state.original.packed : null;

  for (let y = 0; y < h; y++) {
    const cr = view.corrRows ? view.corrRows[y] : null;
    const noRender = !!(cr && !cr.has_render && BAD_NO_RENDER.has(cr.status));
    for (let x = 0; x < w; x++) {
      const i = y * rb + (x >> 3);
      const bit = (packed[i] >> (7 - (x & 7))) & 1;
      let R, G, B;
      if (noRender) {
        const stripe = (((x - y) % 8) + 8) % 8 < 2;
        if (stripe) { R = 238; G = 116; B = 104; }
        else { R = 255; G = 228; B = 224; }
      } else {
        R = G = B = bit ? 20 : 255;
        if (state.showDiff && orig && view.kind !== "original") {
          const ob = bitAt(orig, w, x, y);
          if (ob !== bit) { R = 214; G = 32; B = 32; }
        }
      }
      const p = (y * w + x) * 4;
      d[p] = R; d[p + 1] = G; d[p + 2] = B; d[p + 3] = 255;
    }
  }
  ctx.putImageData(img, 0, 0);
  drawRowOverlays(ctx, w, h);
}

function drawRowOverlays(ctx, w, h) {
  if (state.hoverRow != null && state.hoverRow !== state.selectedRow) {
    ctx.fillStyle = "rgba(43,78,246,0.10)";
    ctx.fillRect(0, state.hoverRow, w, 1);
  }
  if (state.selectedRow != null) {
    const y = state.selectedRow;
    ctx.fillStyle = "rgba(43,78,246,0.22)";
    ctx.fillRect(0, y, w, 1);
    ctx.strokeStyle = "#2b4ef6";
    ctx.lineWidth = 1;
    ctx.strokeRect(0.5, y + 0.5, w - 1, 1);
  }
}

$("plateCanvas").addEventListener("mousemove", (e) => {
  const view = state.view;
  if (!view) return;
  const rect = $("plateCanvas").getBoundingClientRect();
  const y = Math.floor((e.clientY - rect.top) / rect.height * view.h);
  if (y !== state.hoverRow && y >= 0 && y < view.h) {
    state.hoverRow = y;
    renderPlate();
  }
});
$("plateCanvas").addEventListener("mouseleave", () => {
  state.hoverRow = null;
  renderPlate();
});
$("plateCanvas").addEventListener("click", (e) => {
  const view = state.view;
  if (!view) return;
  const rect = $("plateCanvas").getBoundingClientRect();
  const y = Math.floor((e.clientY - rect.top) / rect.height * view.h);
  const x = Math.floor((e.clientX - rect.left) / rect.width * view.w);
  if (y >= 0 && y < view.h) selectRow(y, x);
});

// ---------------------------------------------------------------- chart

function chartYForCount(count, maxV, plotH) {
  return CHART.T + plotH - (count / maxV) * plotH;
}

function renderChart() {
  const canvas = $("rowChart");
  const ctx = canvas.getContext("2d");
  const W = CHART.W, H = CHART.H;
  canvas.width = W; canvas.height = H;
  ctx.clearRect(0, 0, W, H);
  ctx.fillStyle = "#fff";
  ctx.fillRect(0, 0, W, H);

  const view = state.view;
  if (!view) {
    ctx.fillStyle = "#93a0b8";
    ctx.font = "13px sans-serif";
    ctx.fillText("运行编码后显示逐行差异", CHART.L + 10, H / 2);
    return;
  }
  const h = view.h, w = view.w;
  const plotW = W - CHART.L - CHART.R;
  const plotH = H - CHART.T - CHART.B;
  const counts = view.diffs || [];
  const maxV = Math.max(1, w);

  // grid + y labels
  ctx.strokeStyle = "#e6ebf5";
  ctx.fillStyle = "#7a879f";
  ctx.font = "10px monospace";
  ctx.lineWidth = 1;
  [0, w / 2, w].forEach((v) => {
    const y = chartYForCount(v, maxV, plotH);
    ctx.beginPath(); ctx.moveTo(CHART.L, y); ctx.lineTo(W - CHART.R, y); ctx.stroke();
    ctx.fillText(String(Math.round(v)), 6, y + 3);
  });

  const slot = plotW / h;
  const barW = Math.max(1, Math.min(6, slot - 0.6));
  for (let y = 0; y < h; y++) {
    const c = counts[y] || 0;
    const x = CHART.L + y * slot + (slot - barW) / 2;
    const yTop = chartYForCount(c, maxV, plotH);
    const bh = CHART.T + plotH - yTop;
    let color = "#3a6bff";
    if (view.statuses) {
      const st = view.statuses[y];
      if (st === "ok" || st === "recovered") color = "#1f9d55";
      else if (st === "unverified") color = "#e68a00";
      else if (BAD_NO_RENDER.has(st) || st === "pix_mismatch") color = "#d92d20";
    }
    ctx.fillStyle = color;
    ctx.fillRect(x, yTop, barW, Math.max(1, bh));
  }

  // x axis labels
  ctx.fillStyle = "#7a879f";
  ctx.font = "10px monospace";
  [0, Math.floor(h / 2), h - 1].forEach((y) => {
    const x = CHART.L + y * slot;
    ctx.fillText("y=" + y, Math.min(x, W - 52), H - 8);
  });

  // selected marker
  if (state.selectedRow != null) {
    const y = state.selectedRow;
    const x = CHART.L + y * slot;
    ctx.strokeStyle = "#1d39c4";
    ctx.lineWidth = 1.5;
    ctx.strokeRect(x - 1, CHART.T - 2, Math.max(3, slot + 1), plotH + 4);
  }

  $("chartHint").textContent = view.kind === "corrupt"
    ? "红=失效/丢失行，橙=未验证最佳努力，绿=恢复/正常；点击柱条定位"
    : "纵轴：与原始图版不一致的像素数（干净往返应全为 0）；点击柱条定位行";
}

$("rowChart").addEventListener("click", (e) => {
  const view = state.view;
  if (!view) return;
  const rect = $("rowChart").getBoundingClientRect();
  const px = (e.clientX - rect.left) * (CHART.W / rect.width);
  const plotW = CHART.W - CHART.L - CHART.R;
  const y = Math.floor(((px - CHART.L) / plotW) * view.h);
  if (y >= 0 && y < view.h) selectRow(y);
});

// ---------------------------------------------------------------- row detail

function rowRunInfo(packed, w, y) {
  const rb = (w + 7) >> 3;
  const start = bitAt(packed, w, 0, y);
  const runs = [];
  let prev = start, n = 1;
  for (let x = 1; x < w; x++) {
    const v = bitAt(packed, w, x, y);
    if (v === prev) n++;
    else { runs.push(n); prev = v; n = 1; }
  }
  runs.push(n);
  const edges = [];
  for (let x = 1; x < w; x++) {
    if (bitAt(packed, w, x, y) !== bitAt(packed, w, x - 1, y)) edges.push(x);
  }
  return { start, runs, edges };
}

function selectRow(y, x) {
  state.selectedRow = y;
  renderPlate();
  renderChart();
  renderRowDetail(x);
  document.querySelectorAll(".corr-row").forEach((el) => {
    el.classList.toggle("sel", Number(el.dataset.y) === y);
  });
  const sel = document.querySelector(`.corr-row[data-y="${y}"]`);
  if (sel) sel.scrollIntoView({ block: "nearest" });
}

function renderRowDetail(clickX) {
  const body = $("rdBody");
  const title = $("rdTitle");
  const y = state.selectedRow;
  const view = state.view;
  if (y == null || !view) {
    title.textContent = "逐行定位";
    body.innerHTML = `<span class="hint">点击差异图或图版中的某一行，查看该行编码与差异位置。</span>`;
    return;
  }
  title.textContent = `第 ${y} 行 / 共 ${view.h} 行`;
  const info = rowRunInfo(view.packed, view.w, y);
  const diffs = view.diffs || [];
  const dc = diffs[y] != null ? diffs[y] : 0;

  let html = `<div class="rd-grid">
    <div><span class="k">起始色：</span>${info.start === 1 ? "黑(1)" : "白(0)"}</div>
    <div><span class="k">游程数：</span>${info.runs.length}</div>
    <div><span class="k">边缘数：</span>${info.edges.length}</div>
    <div><span class="k">差异像素：</span><b style="color:${dc ? "#d92d20" : "#1f9d55"}">${dc}</b></div>`;

  const meta = state.primary && state.primary.rows ? state.primary.rows[y] : null;
  if (view.kind === "decoded" && meta) {
    const cand = meta.candidates || {};
    html += `<div><span class="k">本行模式：</span>${MODE_LABEL[meta.mode] || meta.mode}</div>
      <div><span class="k">重启行：</span>${meta.restart ? "是（重置参考）" : "否"}</div>
      <div><span class="k">载荷/块：</span>${meta.payload_bytes} / ${meta.block_bytes} B（${meta.bits} bit）</div>
      <div><span class="k">候选码长 B：</span>RLE ${cand.rle ?? "—"} · EDGE ${cand.edge ?? "—"} · RAW ${cand.raw ?? "—"}</div>`;
  }

  const cr = view.corrRows ? view.corrRows[y] : null;
  if (cr) {
    const cls = ["ok", "recovered"].includes(cr.status) ? "b-ok"
      : cr.status === "unverified" ? "b-unverified" : "b-bad";
    html += `<div><span class="k">恢复状态：</span><span class="badge ${cls}">${STATUS_LABEL[cr.status] || cr.status}</span></div>
      <div><span class="k">物理层：</span>${escapeHtml(cr.physical)}</div>`;
    if (cr.error) html += `<div style="grid-column:1/-1;color:#b42318">${escapeHtml(cr.error)}</div>`;
  }
  html += `</div>`;

  // differing positions vs original
  if (state.original) {
    const positions = [];
    const w = view.w;
    for (let x = 0; x < w; x++) {
      if (bitAt(view.packed, w, x, y) !== bitAt(state.original.packed, state.original.w, x, y)) {
        positions.push(x);
        if (positions.length >= 80) break;
      }
    }
    if (positions.length) {
      html += `<div class="rd-pos">差异 x 坐标（前 ${positions.length}${positions.length >= 80 ? "+" : ""} 个）：${positions.join(", ")}</div>`;
    } else if (dc === 0) {
      html += `<div class="rd-pos" style="color:#1f9d55">该行与原始图版完全一致。</div>`;
    }
  }
  body.innerHTML = html;
  if (clickX != null) {
    // keep the clicked x visible via title attribute-ish hint
    $("rdSummary").textContent = `点击位置 x=${clickX}`;
  } else {
    $("rdSummary").textContent = "点击图版或差异柱条可切换行；蓝色框为当前定位行。";
  }
}

// ---------------------------------------------------------------- stats / compare / corruption

function renderStats(s) {
  $("stStatus").textContent = "已还原";
  $("stStatus").style.color = "#1f9d55";
  $("stSize").textContent = `${s.size_bytes} B`;
  $("stRaw").textContent = `${s.raw_bitmap_bytes} B`;
  const ratio = s.ratio_vs_raw;
  $("stRatio").textContent = (ratio * 100).toFixed(1) + "%";
  $("stRatio").style.color = ratio > 1 ? "#d92d20" : "#162033";
  $("stBpp").textContent = s.bits_per_pixel;
  $("stFrame").textContent = `${s.frame_header_bytes + s.row_framing_bytes} B`;
  $("stPayload").textContent = `${s.payload_bytes} B`;
  $("stTime").textContent = `${s.encode_ms} / ${s.decode_ms} ms`;
}

function renderChips(s) {
  const counts = s.row_mode_counts || {};
  const chips = $("modeChips");
  chips.innerHTML = Object.entries(counts)
    .map(([m, n]) => `<span class="chip">${MODE_LABEL[m] ? MODE_LABEL[m].split(" ")[0] : m} × ${n}</span>`)
    .join("") + `<span class="chip">重启行 × ${s.restart_rows}</span>`;
}

function renderCompare() {
  const table = $("compareTable");
  const maxSize = Math.max(...state.variants.map((v) => v.size_bytes));
  const raw = state.primary.raw_bitmap_bytes;
  table.innerHTML = "";
  state.variants.forEach((v, i) => {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "compare-row" + (v.size_bytes > raw ? " flag-worse" : "");
    btn.dataset.index = String(i);
    btn.innerHTML = `
      <span class="cr-name">${MODE_LABEL[v.mode]}</span>
      <span class="cr-size">${v.size_bytes} B</span>
      <span class="cr-meta">
        <span>压缩率 ${(v.ratio_vs_raw * 100).toFixed(1)}%</span>
        <span>${v.bits_per_pixel} bpp</span>
        <span>逐行差异 ${v.total_diff}</span>
      </span>
      <span class="cr-bar"><i style="width:${Math.max(2, (v.size_bytes / maxSize) * 100).toFixed(1)}%"></i></span>`;
    btn.addEventListener("click", () => showVariant(i));
    table.appendChild(btn);
  });
  markCompareActive(state.mode);
}

function markCompareActive(mode) {
  document.querySelectorAll(".compare-row").forEach((el) => {
    const v = state.variants[Number(el.dataset.index)];
    el.classList.toggle("active", v && v.mode === mode && state.viewKind !== "corrupt");
  });
}

function renderCorrPanel(c) {
  const box = $("corrStats");
  const list = $("corrRows");
  if (!c) {
    box.innerHTML = `<p class="hint">启用左侧「损坏参考行实验」后，这里给出失效范围、坏行数与额外码长。</p>`;
    list.innerHTML = "";
    return;
  }
  const metric = (k, v, title) =>
    `<div class="corr-stat" title="${escapeHtml(title || "")}"><span class="k">${k}</span><span class="v">${v}</span></div>`;
  box.innerHTML =
    metric("失效范围", c.failure_start == null ? "无" : `y ${c.failure_start}–${c.failure_end}`) +
    metric("失效行数 / 跨度", `${c.bad_rows} / ${c.span_rows}`) +
    metric("恢复点", c.recovered_at == null ? "未恢复" : `y=${c.recovered_at}`) +
    metric("恢复方式", c.policy) +
    metric("失效行码长", `${c.affected_code_bytes} B`) +
    metric("其中丢失块", `${c.lost_block_bytes} B`) +
    metric("未验证行码长", `${c.unverified_block_bytes} B`) +
    metric("重启额外码长", `${c.restart_overhead_bytes} B`) +
    metric("策略", `${c.strategy_mode}${c.restart_interval ? " K=" + c.restart_interval : ""}`) +
    metric("故障", `${c.fault.kind}@y${c.fault.row}`);

  list.innerHTML = c.rows.map((r) => {
    const cls = ["ok", "recovered"].includes(r.status) ? "b-ok"
      : r.status === "unverified" ? "b-unverified" : "b-bad";
    return `<button type="button" class="corr-row" data-y="${r.y}">
      <span>y=${r.y}</span>
      <span><span class="badge ${cls}">${STATUS_LABEL[r.status] || r.status}</span></span>
      <span style="text-align:right;color:${r.diff_vs_original ? "#d92d20" : "#1f9d55"}">Δ${r.diff_vs_original == null ? "?" : r.diff_vs_original}</span>
    </button>`;
  }).join("");
  list.querySelectorAll(".corr-row").forEach((el) => {
    el.addEventListener("click", () => selectRow(Number(el.dataset.y)));
  });
}

// ---------------------------------------------------------------- downloads

function downloadBpl() {
  if (!state.analysis || !state.analysis.primary.encoded_b64) return;
  const bytes = b64ToBytes(state.analysis.primary.encoded_b64);
  const blob = new Blob([bytes], { type: "application/octet-stream" });
  triggerDownload(URL.createObjectURL(blob), `bpl1_${state.mode}.bpl`);
}

function downloadPng() {
  const canvas = $("plateCanvas");
  canvas.toBlob((blob) => {
    if (!blob) { showErrorBanner("PNG 导出失败：画布不可用。"); return; }
    triggerDownload(URL.createObjectURL(blob), `bpl1_${state.mode}_view.png`);
  }, "image/png");
}

function triggerDownload(url, name) {
  const a = document.createElement("a");
  a.href = url; a.download = name;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 2000);
}

// ---------------------------------------------------------------- benchmark modal

$("btnBench").addEventListener("click", openBench);
$("btnBenchRefresh").addEventListener("click", () => openBench(true));
$("btnBenchClose").addEventListener("click", () => { $("benchModal").hidden = true; });
$("benchModal").addEventListener("click", (e) => {
  if (e.target === $("benchModal")) $("benchModal").hidden = true;
});

async function openBench(refresh = false) {
  const modal = $("benchModal");
  const body = $("benchBody");
  modal.hidden = false;
  body.innerHTML = `<p class="hint">正在运行全内容基准（编码 + 严格还原 + 损坏矩阵）…</p>`;
  try {
    const res = await fetch("/api/bench" + (refresh ? "?refresh=1" : ""));
    const data = await res.json();
    if (!data.ok) throw new Error((data.error && data.error.message) || "bench failed");
    renderBench(data.report, data.text);
  } catch (err) {
    body.innerHTML = `<p style="color:#d92d20">基准运行失败：${escapeHtml(err.message)}</p>`;
  }
}

function renderBench(report, text) {
  const modes = ["auto", "rle", "edge", "edge_restart", "raw"];
  let html = `<h3 class="bench-h3">码流字节数（raw 为原始位图图）</h3>
    <table class="bench-table"><thead><tr><th>内容</th><th>raw B</th>` +
    modes.map((m) => `<th>${MODE_LABEL[m].split(" ")[0]}</th>`).join("") +
    `</tr></thead><tbody>`;
  report.content.forEach((row) => {
    const raw = ((row.width + 7) >> 3) * row.height;
    html += `<tr><td>${escapeHtml(row.name)} <span style="color:#93a0b8">${row.id}</span></td><td>${raw}</td>` +
      modes.map((m) => `<td>${row.modes[m].size_bytes}</td>`).join("") + `</tr>`;
  });
  html += `</tbody></table>`;

  html += `<h3 class="bench-h3">压缩率（码流 / 原始位图，含逐行成帧开销）</h3>
    <table class="bench-table"><thead><tr><th>内容</th>` +
    modes.map((m) => `<th>${MODE_LABEL[m].split(" ")[0]}</th>`).join("") +
    `</tr></thead><tbody>`;
  report.content.forEach((row) => {
    html += `<tr><td>${escapeHtml(row.id)}</td>` +
      modes.map((m) => {
        const r = row.modes[m].ratio_vs_raw;
        return `<td style="color:${r > 1 ? "#d92d20" : "#162033"}">${r.toFixed(3)}</td>`;
      }).join("") + `</tr>`;
  });
  html += `</tbody></table>`;

  html += `<h3 class="bench-h3">损坏参考恢复矩阵（单行 1 bit 翻转，故障行 y=H/2 或标注）</h3>
    <table class="bench-table"><thead><tr><th>内容</th><th>策略</th><th>恢复</th><th>故障行</th>
      <th>失效跨度</th><th>坏行</th><th>恢复点</th><th>失效码长 B</th><th>重启额外 B</th></tr></thead><tbody>`;
  report.corruption_matrix.forEach((c) => {
    html += `<tr><td>${escapeHtml(c.content)}</td><td>${c.strategy}${c.interval ? "@K" + c.interval : ""}</td>
      <td>${c.policy}</td><td>${c.fault_row}</td><td>${c.span_rows}</td><td>${c.bad_rows}</td>
      <td>${c.recovered_at == null ? "—" : c.recovered_at}</td><td>${c.affected_code_bytes}</td>
      <td>${c.restart_overhead_bytes}</td></tr>`;
  });
  html += `</tbody></table>`;
  html += `<details><summary class="hint" style="cursor:pointer">文本报告</summary><pre class="bench-text">${escapeHtml(text)}</pre></details>`;
  $("benchBody").innerHTML = html;
}

// ---------------------------------------------------------------- boot

syncModeControls();
$("corruptEnable").dispatchEvent(new Event("change"));
loadSamples();
