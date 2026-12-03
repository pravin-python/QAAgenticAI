from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional

from src.config import AppSettings, get_settings
from src.db.repository import KnowledgeRepository


_HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>__TITLE__ — QAAgenticAI Knowledge Graph</title>
<style>
  :root {
    --bg: #0b0f17;
    --panel: #111827;
    --border: #1f2937;
    --text: #e5e7eb;
    --muted: #9ca3af;
    --accent: #38bdf8;
    --green: #34d399;
    --amber: #fbbf24;
    --rose: #fb7185;
  }
  * { box-sizing: border-box; }
  html, body {
    margin: 0; padding: 0; height: 100%; width: 100%;
    background: var(--bg); color: var(--text);
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Inter, sans-serif;
    overflow: hidden;
  }
  #app { display: flex; height: 100vh; width: 100vw; }
  #sidebar-left {
    width: 280px; background: var(--panel); border-right: 1px solid var(--border);
    display: flex; flex-direction: column; padding: 14px; gap: 12px; overflow-y: auto;
    z-index: 2;
  }
  #canvas-wrap { flex: 1; position: relative; overflow: hidden; }
  canvas { display: block; width: 100%; height: 100%; cursor: grab; }
  canvas:active { cursor: grabbing; }
  #sidebar-right {
    width: 340px; background: var(--panel); border-left: 1px solid var(--border);
    padding: 14px; overflow-y: auto; z-index: 2;
  }
  h1 { font-size: 16px; margin: 0; color: #fff; letter-spacing: 0.2px; }
  h2 { font-size: 12px; text-transform: uppercase; letter-spacing: 0.8px; color: var(--muted); margin: 8px 0 6px; }
  .meta { font-size: 12px; color: var(--muted); line-height: 1.5; }
  .stats-grid { display: grid; grid-template-columns: repeat(3, 1fr); gap: 6px; }
  .stat {
    background: #0f172a; border: 1px solid var(--border); border-radius: 8px;
    padding: 8px 6px; text-align: center;
  }
  .stat .num { font-size: 16px; font-weight: 700; color: var(--accent); }
  .stat .lbl { font-size: 10px; color: var(--muted); text-transform: uppercase; }
  input[type="text"], select {
    width: 100%; padding: 8px 10px; border-radius: 8px;
    border: 1px solid var(--border); background: #0f172a; color: var(--text);
    font-size: 13px; outline: none;
  }
  input[type="text"]:focus { border-color: var(--accent); }
  .btn-row { display: flex; gap: 6px; flex-wrap: wrap; }
  button {
    background: #1e293b; color: var(--text); border: 1px solid var(--border);
    border-radius: 7px; padding: 6px 10px; font-size: 12px; cursor: pointer;
  }
  button:hover { border-color: var(--accent); color: #fff; }
  button.active { background: #0284c7; border-color: #38bdf8; color: #fff; }
  .filter-list { display: flex; flex-direction: column; gap: 5px; font-size: 12px; }
  .filter-item { display: flex; align-items: center; gap: 7px; cursor: pointer; }
  .dot { width: 10px; height: 10px; border-radius: 50%; display: inline-block; flex-shrink: 0; }
  .pill {
    display: inline-block; padding: 2px 7px; border-radius: 999px; font-size: 11px;
    background: #1e293b; border: 1px solid var(--border); margin-right: 4px; margin-bottom: 4px;
  }
  .pill.EXTRACTED { border-color: var(--green); color: var(--green); }
  .pill.INFERRED { border-color: var(--accent); color: var(--accent); }
  .pill.AMBIGUOUS { border-color: var(--amber); color: var(--amber); }
  .pill.ORACLE_CONFIRMED { border-color: #a78bfa; color: #a78bfa; }
  .code-box {
    background: #0f172a; border: 1px solid var(--border); border-radius: 8px;
    padding: 8px; font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
    font-size: 11px; word-break: break-all; color: #cbd5e1;
  }
  .rel-list { list-style: none; padding: 0; margin: 4px 0 12px; display: flex; flex-direction: column; gap: 5px; }
  .rel-item {
    background: #0f172a; border: 1px solid var(--border); border-radius: 7px;
    padding: 6px 8px; font-size: 12px; cursor: pointer;
  }
  .rel-item:hover { border-color: var(--accent); }
  .rel-sub { font-size: 10px; color: var(--muted); margin-top: 2px; word-break: break-all; }
  #hud {
    position: absolute; bottom: 12px; left: 12px; background: rgba(17, 24, 39, 0.88);
    border: 1px solid var(--border); border-radius: 8px; padding: 6px 10px;
    font-size: 11px; color: var(--muted); pointer-events: none;
  }
  #search-results {
    max-height: 180px; overflow-y: auto; display: flex; flex-direction: column; gap: 4px;
  }
</style>
</head>
<body>
<div id="app">
  <div id="sidebar-left">
    <div>
      <h1>__TITLE__</h1>
      <div class="meta">Snapshot <code>#__SNAPSHOT__</code> · Commit <code>__COMMIT__</code></div>
    </div>
    <div class="stats-grid">
      <div class="stat"><div class="num" id="stat-nodes">0</div><div class="lbl">Nodes</div></div>
      <div class="stat"><div class="num" id="stat-edges">0</div><div class="lbl">Edges</div></div>
      <div class="stat"><div class="num" id="stat-comms">0</div><div class="lbl">Modules</div></div>
    </div>

    <div>
      <h2>Search Symbol / File</h2>
      <input id="search-input" type="text" placeholder="e.g. send_request, User, models.py..." />
      <div id="search-results"></div>
    </div>

    <div class="btn-row">
      <button id="btn-reset">Reset View</button>
      <button id="btn-freeze">Pause Physics</button>
      <button id="btn-ambig" class="active">Show Ambiguous</button>
    </div>

    <div>
      <h2>Node Kinds</h2>
      <div id="kind-filters" class="filter-list"></div>
    </div>

    <div>
      <h2>Edge Kinds</h2>
      <div id="edge-filters" class="filter-list"></div>
    </div>

    <div>
      <h2>Top Communities</h2>
      <select id="comm-filter"><option value="">All communities</option></select>
    </div>
  </div>

  <div id="canvas-wrap">
    <canvas id="graph-canvas"></canvas>
    <div id="hud">Scroll to zoom · Drag canvas to pan · Drag node to pin · Click node to inspect</div>
  </div>

  <div id="sidebar-right">
    <h2>Node Inspector</h2>
    <div id="inspector">
      <div class="meta">Click any node in the graph (or search on the left) to inspect its file span, community, incoming callers, and outgoing callees.</div>
    </div>
  </div>
</div>

<script>
const GRAPH_DATA = __GRAPH_JSON__;

const KIND_COLORS = {
  file: "#64748b",
  class: "#38bdf8",
  php_class: "#38bdf8",
  php_interface: "#818cf8",
  function: "#34d399",
  method: "#a7f3d0",
  php_method: "#a7f3d0",
  mg_module: "#f472b6",
  mg_event: "#fbbf24",
  mg_route: "#fb7185",
  mg_layout_handle: "#c084fc",
  mg_template: "#fb923c",
  js_module: "#facc15"
};
const PALETTE = ["#38bdf8","#34d399","#f472b6","#fbbf24","#a78bfa","#fb7185","#2dd4bf","#60a5fa","#fb923c","#a3e635"];

function hashColor(str) {
  let h = 0;
  for (let i = 0; i < (str || "").length; i++) h = ((h << 5) - h + str.charCodeAt(i)) | 0;
  return PALETTE[Math.abs(h) % PALETTE.length];
}

const rawNodes = GRAPH_DATA.nodes || [];
const rawEdges = GRAPH_DATA.edges || [];

const nodeMap = new Map();
const communities = new Map();
const kindSet = new Set();
const edgeKindSet = new Set();

rawNodes.forEach((n, idx) => {
  const angle = (idx / Math.max(1, rawNodes.length)) * Math.PI * 2;
  const radius = 120 + (idx % 7) * 55;
  const node = {
    ...n,
    x: Math.cos(angle) * radius + (Math.random() - 0.5) * 40,
    y: Math.sin(angle) * radius + (Math.random() - 0.5) * 40,
    vx: 0, vy: 0,
    degree: 0,
    inEdges: [],
    outEdges: [],
    color: KIND_COLORS[n.node_kind] || hashColor(n.community_id || n.node_kind)
  };
  nodeMap.set(n.id, node);
  kindSet.add(n.node_kind || "other");
  if (n.community_id) communities.set(n.community_id, (communities.get(n.community_id) || 0) + 1);
});

const edges = [];
rawEdges.forEach(e => {
  const s = nodeMap.get(e.src);
  const d = nodeMap.get(e.dst);
  if (!s || !d) return;
  const edge = { ...e, s, d };
  edges.push(edge);
  s.degree++; d.degree++;
  s.outEdges.push(edge);
  d.inEdges.push(edge);
  edgeKindSet.add(e.edge_kind || "link");
});

const nodes = Array.from(nodeMap.values());
document.getElementById("stat-nodes").textContent = nodes.length;
document.getElementById("stat-edges").textContent = edges.length;
document.getElementById("stat-comms").textContent = communities.size;

const activeKinds = new Set(kindSet);
const activeEdgeKinds = new Set(edgeKindSet);
let showAmbiguous = true;
let selectedCommunity = "";
let selectedNode = null;
let hoverNode = null;
let physicsRunning = true;

// Build filter UI
const kindContainer = document.getElementById("kind-filters");
Array.from(kindSet).sort().forEach(k => {
  const lbl = document.createElement("label");
  lbl.className = "filter-item";
  const count = nodes.filter(n => n.node_kind === k).length;
  lbl.innerHTML = `<input type="checkbox" checked data-kind="${k}" /><span class="dot" style="background:${KIND_COLORS[k] || hashColor(k)}"></span><span>${k} (${count})</span>`;
  lbl.querySelector("input").addEventListener("change", ev => {
    if (ev.target.checked) activeKinds.add(k); else activeKinds.delete(k);
  });
  kindContainer.appendChild(lbl);
});

const edgeContainer = document.getElementById("edge-filters");
Array.from(edgeKindSet).sort().forEach(k => {
  const lbl = document.createElement("label");
  lbl.className = "filter-item";
  const count = edges.filter(e => e.edge_kind === k).length;
  lbl.innerHTML = `<input type="checkbox" checked data-ekind="${k}" /><span>${k} (${count})</span>`;
  lbl.querySelector("input").addEventListener("change", ev => {
    if (ev.target.checked) activeEdgeKinds.add(k); else activeEdgeKinds.delete(k);
  });
  edgeContainer.appendChild(lbl);
});

const commSelect = document.getElementById("comm-filter");
Array.from(communities.entries()).sort((a, b) => b[1] - a[1]).forEach(([cid, cnt]) => {
  const opt = document.createElement("option");
  opt.value = cid;
  opt.textContent = `${cid} (${cnt})`;
  commSelect.appendChild(opt);
});
commSelect.addEventListener("change", () => { selectedCommunity = commSelect.value; });

// Canvas + Camera
const canvas = document.getElementById("graph-canvas");
const ctx = canvas.getContext("2d");
let width = 800, height = 600;
let camX = 0, camY = 0, camZoom = 0.85;

function resize() {
  const rect = canvas.parentElement.getBoundingClientRect();
  const dpr = window.devicePixelRatio || 1;
  width = rect.width; height = rect.height;
  canvas.width = width * dpr; canvas.height = height * dpr;
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
}
window.addEventListener("resize", resize);
resize();

function screenToWorld(sx, sy) {
  return { x: (sx - width / 2) / camZoom + camX, y: (sy - height / 2) / camZoom + camY };
}
function worldToScreen(wx, wy) {
  return { x: (wx - camX) * camZoom + width / 2, y: (wy - camY) * camZoom + height / 2 };
}
function nodeRadius(n) {
  return Math.max(4.5, Math.min(16, 4.5 + Math.sqrt(n.degree) * 1.9));
}
function isNodeVisible(n) {
  if (!activeKinds.has(n.node_kind)) return false;
  if (selectedCommunity && n.community_id !== selectedCommunity) return false;
  return true;
}
function isEdgeVisible(e) {
  if (!activeEdgeKinds.has(e.edge_kind)) return false;
  if (!showAmbiguous && e.provenance_tag === "AMBIGUOUS") return false;
  return isNodeVisible(e.s) && isNodeVisible(e.d);
}

// Inspector UI
function selectNode(n, center = false) {
  selectedNode = n;
  if (center && n) { camX = n.x; camY = n.y; if (camZoom < 1.2) camZoom = 1.35; }
  const box = document.getElementById("inspector");
  if (!n) {
    box.innerHTML = `<div class="meta">Click any node in the graph to inspect details.</div>`;
    return;
  }
  const span = n.source_path ? `${n.source_path}:${n.line_start || 1}-${n.line_end || n.line_start || 1}@${GRAPH_DATA.commit_short}` : "n/a";
  const inHtml = n.inEdges.slice(0, 30).map(e => `
    <li class="rel-item" data-nid="${e.s.id}">
      <div><strong>${escapeHtml(e.s.name)}</strong> <span class="pill ${e.provenance_tag || ''}">${escapeHtml(e.edge_kind)}</span></div>
      <div class="rel-sub">${escapeHtml(e.evidence_span || e.s.source_path || '')}</div>
    </li>`).join("") || `<li class="meta">None</li>`;
  const outHtml = n.outEdges.slice(0, 30).map(e => `
    <li class="rel-item" data-nid="${e.d.id}">
      <div><strong>${escapeHtml(e.d.name)}</strong> <span class="pill ${e.provenance_tag || ''}">${escapeHtml(e.edge_kind)}</span></div>
      <div class="rel-sub">${escapeHtml(e.evidence_span || e.d.source_path || '')}</div>
    </li>`).join("") || `<li class="meta">None</li>`;

  box.innerHTML = `
    <div style="font-size:15px;font-weight:700;color:#fff;margin-bottom:6px;word-break:break-word;">${escapeHtml(n.name)}</div>
    <div style="margin-bottom:8px;">
      <span class="pill">${escapeHtml(n.node_kind)}</span>
      <span class="pill">module: ${escapeHtml(n.community_id || 'none')}</span>
      <span class="pill">deg: ${n.degree}</span>
    </div>
    <h2>Source Span</h2>
    <div class="code-box">${escapeHtml(span)}</div>
    <h2>Incoming (${n.inEdges.length})</h2>
    <ul class="rel-list">${inHtml}</ul>
    <h2>Outgoing (${n.outEdges.length})</h2>
    <ul class="rel-list">${outHtml}</ul>
  `;
  box.querySelectorAll(".rel-item[data-nid]").forEach(el => {
    el.addEventListener("click", () => {
      const target = nodeMap.get(el.getAttribute("data-nid"));
      if (target) selectNode(target, true);
    });
  });
}

function escapeHtml(s) {
  return String(s || "").replace(/[&<>"']/g, m => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[m]));
}

// Search
const searchInput = document.getElementById("search-input");
const searchResults = document.getElementById("search-results");
searchInput.addEventListener("input", () => {
  const q = searchInput.value.trim().toLowerCase();
  searchResults.innerHTML = "";
  if (!q) return;
  const hits = nodes.filter(n =>
    (n.name || "").toLowerCase().includes(q) ||
    (n.source_path || "").toLowerCase().includes(q) ||
    (n.community_id || "").toLowerCase().includes(q)
  ).slice(0, 18);
  hits.forEach(n => {
    const div = document.createElement("div");
    div.className = "rel-item";
    div.innerHTML = `<div><strong>${escapeHtml(n.name)}</strong> <span class="pill">${escapeHtml(n.node_kind)}</span></div><div class="rel-sub">${escapeHtml(n.source_path || '')}</div>`;
    div.addEventListener("click", () => selectNode(n, true));
    searchResults.appendChild(div);
  });
});

// Controls
document.getElementById("btn-reset").addEventListener("click", () => { camX = 0; camY = 0; camZoom = 0.85; selectedNode = null; selectNode(null); });
const btnFreeze = document.getElementById("btn-freeze");
btnFreeze.addEventListener("click", () => {
  physicsRunning = !physicsRunning;
  btnFreeze.textContent = physicsRunning ? "Pause Physics" : "Resume Physics";
  btnFreeze.classList.toggle("active", !physicsRunning);
});
const btnAmbig = document.getElementById("btn-ambig");
btnAmbig.addEventListener("click", () => {
  showAmbiguous = !showAmbiguous;
  btnAmbig.classList.toggle("active", showAmbiguous);
});

// Mouse interactions
let draggingNode = null;
let panning = false;
let lastMX = 0, lastMY = 0;
let moved = false;

function hitTest(sx, sy) {
  const w = screenToWorld(sx, sy);
  for (let i = nodes.length - 1; i >= 0; i--) {
    const n = nodes[i];
    if (!isNodeVisible(n)) continue;
    const r = nodeRadius(n) + 4 / camZoom;
    const dx = w.x - n.x, dy = w.y - n.y;
    if (dx * dx + dy * dy <= r * r) return n;
  }
  return null;
}

canvas.addEventListener("mousedown", e => {
  const rect = canvas.getBoundingClientRect();
  const sx = e.clientX - rect.left, sy = e.clientY - rect.top;
  lastMX = sx; lastMY = sy; moved = false;
  const hit = hitTest(sx, sy);
  if (hit) draggingNode = hit; else panning = true;
});

window.addEventListener("mousemove", e => {
  const rect = canvas.getBoundingClientRect();
  const sx = e.clientX - rect.left, sy = e.clientY - rect.top;
  if (draggingNode) {
    const w = screenToWorld(sx, sy);
    draggingNode.x = w.x; draggingNode.y = w.y;
    draggingNode.vx = 0; draggingNode.vy = 0;
    moved = true;
  } else if (panning) {
    camX -= (sx - lastMX) / camZoom;
    camY -= (sy - lastMY) / camZoom;
    lastMX = sx; lastMY = sy; moved = true;
  } else {
    hoverNode = hitTest(sx, sy);
    canvas.style.cursor = hoverNode ? "pointer" : "grab";
  }
});

window.addEventListener("mouseup", e => {
  if (draggingNode && !moved) selectNode(draggingNode, false);
  else if (panning && !moved) {
    const rect = canvas.getBoundingClientRect();
    const hit = hitTest(e.clientX - rect.left, e.clientY - rect.top);
    if (!hit) selectNode(null, false);
  }
  draggingNode = null; panning = false;
});

canvas.addEventListener("wheel", e => {
  e.preventDefault();
  const rect = canvas.getBoundingClientRect();
  const sx = e.clientX - rect.left, sy = e.clientY - rect.top;
  const before = screenToWorld(sx, sy);
  const factor = e.deltaY < 0 ? 1.12 : 0.89;
  camZoom = Math.max(0.12, Math.min(5.0, camZoom * factor));
  const after = screenToWorld(sx, sy);
  camX += before.x - after.x;
  camY += before.y - after.y;
}, { passive: false });

// Lightweight Force Layout + Render Loop
let ticks = 0;
function stepPhysics() {
  if (!physicsRunning || ticks > 500) return;
  ticks++;
  const nLen = nodes.length;
  const repulse = nLen > 400 ? 1400 : 2400;
  // Center gravity + pairwise repulsion (capped window for large graphs)
  for (let i = 0; i < nLen; i++) {
    const a = nodes[i];
    if (a === draggingNode) continue;
    a.vx += -a.x * 0.0022;
    a.vy += -a.y * 0.0022;
    const stride = nLen > 450 ? 2 : 1;
    for (let j = i + 1; j < nLen; j += stride) {
      const b = nodes[j];
      let dx = a.x - b.x, dy = a.y - b.y;
      let d2 = dx * dx + dy * dy + 25;
      if (d2 > 180000) continue;
      const f = repulse / d2;
      const fx = (dx / Math.sqrt(d2)) * f;
      const fy = (dy / Math.sqrt(d2)) * f;
      a.vx += fx; a.vy += fy;
      if (b !== draggingNode) { b.vx -= fx; b.vy -= fy; }
    }
  }
  // Edge springs
  for (let i = 0; i < edges.length; i++) {
    const e = edges[i];
    let dx = e.d.x - e.s.x, dy = e.d.y - e.s.y;
    let dist = Math.sqrt(dx * dx + dy * dy) || 1;
    const target = e.edge_kind === "contains" ? 48 : 85;
    const k = e.edge_kind === "contains" ? 0.024 : 0.012;
    const f = (dist - target) * k;
    const fx = (dx / dist) * f, fy = (dy / dist) * f;
    if (e.s !== draggingNode) { e.s.vx += fx; e.s.vy += fy; }
    if (e.d !== draggingNode) { e.d.vx -= fx; e.d.vy -= fy; }
  }
  const damp = 0.84;
  for (let i = 0; i < nLen; i++) {
    const n = nodes[i];
    if (n === draggingNode) continue;
    n.vx = Math.max(-18, Math.min(18, n.vx * damp));
    n.vy = Math.max(-18, Math.min(18, n.vy * damp));
    n.x += n.vx; n.y += n.vy;
  }
}

function draw() {
  stepPhysics();
  ctx.clearRect(0, 0, width, height);

  const highlightSet = new Set();
  if (selectedNode) {
    highlightSet.add(selectedNode.id);
    selectedNode.inEdges.forEach(e => highlightSet.add(e.s.id));
    selectedNode.outEdges.forEach(e => highlightSet.add(e.d.id));
  }

  // Draw edges
  for (let i = 0; i < edges.length; i++) {
    const e = edges[i];
    if (!isEdgeVisible(e)) continue;
    const isHi = selectedNode && (e.s === selectedNode || e.d === selectedNode);
    const p1 = worldToScreen(e.s.x, e.s.y);
    const p2 = worldToScreen(e.d.x, e.d.y);
    ctx.beginPath();
    ctx.moveTo(p1.x, p1.y);
    ctx.lineTo(p2.x, p2.y);
    if (isHi) {
      ctx.strokeStyle = e.s === selectedNode ? "rgba(56,189,248,0.85)" : "rgba(52,211,153,0.85)";
      ctx.lineWidth = 1.8;
    } else if (selectedNode) {
      ctx.strokeStyle = "rgba(148,163,184,0.06)";
      ctx.lineWidth = 0.7;
    } else {
      ctx.strokeStyle = e.provenance_tag === "AMBIGUOUS" ? "rgba(251,191,36,0.16)" : "rgba(148,163,184,0.25)";
      ctx.lineWidth = 0.9;
    }
    ctx.stroke();
  }

  // Draw nodes
  for (let i = 0; i < nodes.length; i++) {
    const n = nodes[i];
    if (!isNodeVisible(n)) continue;
    const p = worldToScreen(n.x, n.y);
    if (p.x < -40 || p.x > width + 40 || p.y < -40 || p.y > height + 40) continue;
    const r = nodeRadius(n) * Math.max(0.55, Math.min(1.4, camZoom));
    const dim = selectedNode && !highlightSet.has(n.id);

    ctx.beginPath();
    ctx.arc(p.x, p.y, r, 0, Math.PI * 2);
    ctx.fillStyle = dim ? "rgba(100,116,139,0.22)" : n.color;
    ctx.fill();

    if (n === selectedNode || n === hoverNode) {
      ctx.lineWidth = 2.2;
      ctx.strokeStyle = "#ffffff";
      ctx.stroke();
    }

    if (camZoom >= 0.95 || n === selectedNode || n === hoverNode || (highlightSet.has(n.id) && selectedNode)) {
      ctx.font = `${n === selectedNode ? "600 " : ""}11px ui-sans-serif, system-ui, sans-serif`;
      ctx.fillStyle = dim ? "rgba(229,231,235,0.18)" : "#e5e7eb";
      ctx.fillText(n.name, p.x + r + 4, p.y + 3);
    }
  }
  requestAnimationFrame(draw);
}
requestAnimationFrame(draw);
</script>
</body>
</html>
"""


def render_graph_html(
    project_id: str,
    snapshot_id: int,
    commit_sha: str,
    nodes: List[Dict[str, Any]],
    edges: List[Dict[str, Any]],
    output_path: Path,
) -> Path:
    """
    Generate a self-contained, zero-CDN interactive HTML5 Canvas Knowledge Graph
    (similar to Graphify's interactive viewer) from `kg_nodes` and `kg_edges`.
    """
    payload = {
        "project_id": project_id,
        "snapshot_id": snapshot_id,
        "commit_sha": commit_sha,
        "commit_short": (commit_sha or "unknown")[:10],
        "nodes": [
            {
                "id": n["node_id"],
                "name": n.get("name") or n["node_id"],
                "node_kind": n.get("node_kind") or "symbol",
                "community_id": n.get("community_id") or "",
                "source_path": n.get("source_path") or "",
                "line_start": n.get("line_start"),
                "line_end": n.get("line_end"),
            }
            for n in nodes
        ],
        "edges": [
            {
                "src": e["src_node_id"],
                "dst": e["dst_node_id"],
                "edge_kind": e.get("edge_kind") or "calls",
                "provenance_tag": e.get("provenance_tag") or "EXTRACTED",
                "evidence_span": e.get("evidence_span") or "",
            }
            for e in edges
        ],
    }

    safe_json = json.dumps(payload, ensure_ascii=False).replace("</script>", "<\\/script>")
    html = (
        _HTML_TEMPLATE
        .replace("__TITLE__", f"{project_id}")
        .replace("__SNAPSHOT__", str(snapshot_id))
        .replace("__COMMIT__", (commit_sha or "unknown")[:10])
        .replace("__GRAPH_JSON__", safe_json)
    )
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(html, encoding="utf-8")
    return output_path


def export_project_graph_html(
    project_id: str,
    output_path: Optional[Path] = None,
    settings: Optional[AppSettings] = None,
) -> Dict[str, Any]:
    """Read the active snapshot's `kg_nodes` & `kg_edges` from PostgreSQL and write `graph.html`."""
    settings = settings or get_settings()
    repo_db = KnowledgeRepository(settings.database_url)
    with repo_db.connect() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM projects WHERE project_id = %s", (project_id,))
            proj = cur.fetchone()
            if not proj or not proj.get("active_snapshot_id"):
                raise ValueError(f"No active snapshot found for project '{project_id}'.")
            snap_id = int(proj["active_snapshot_id"])
            cur.execute(
                """
                SELECT version_label FROM sources
                WHERE project_id = %s AND source_type = 'github_repo'
                ORDER BY ingested_at DESC LIMIT 1
                """,
                (project_id,),
            )
            src_row = cur.fetchone()
            commit_sha = src_row["version_label"] if src_row else "unknown"
        nodes, edges = repo_db.get_snapshot_kg_state(conn, project_id, snap_id)

    wiki_dir = Path(proj["wiki_path"]) if proj.get("wiki_path") else (settings.wiki_dir / project_id)
    target = output_path or (wiki_dir / "graph.html")
    written = render_graph_html(
        project_id=project_id,
        snapshot_id=snap_id,
        commit_sha=commit_sha,
        nodes=nodes,
        edges=edges,
        output_path=target,
    )
    return {
        "project_id": project_id,
        "snapshot_id": snap_id,
        "nodes": len(nodes),
        "edges": len(edges),
        "graph_html": str(written),
    }
