import http.server
import socketserver
import sys
import os
import re
import json
import shutil

PROJECT_DIR = os.path.abspath(sys.argv[1] if len(sys.argv) > 1 else ".")
PORT = int(sys.argv[2]) if len(sys.argv) > 2 and str(sys.argv[2]).isdigit() else 8081

if sys.stdout is None:
    sys.stdout = open(os.devnull, "w")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w")

HTML_UI = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Jarvis Pipe — Cache &amp; Storage Manager</title>
<script src="https://cdn.jsdelivr.net/npm/chart.js"></script>
<style>
  :root {
    --bg: #0b0f17;
    --panel: #121722;
    --card: #161d2b;
    --border: #263145;
    --text: #e2e8f0;
    --muted: #94a3b8;
    --accent: #38bdf8;
    --accent-dark: #0284c7;
    --green: #4ade80;
    --amber: #f59e0b;
    --red: #f87171;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    font-family: 'Segoe UI', system-ui, -apple-system, sans-serif;
    background: var(--bg);
    color: var(--text);
    display: flex;
    height: 100vh;
    overflow: hidden;
    font-size: 13px;
  }

  /* Sidebar */
  #sidebar {
    width: 280px;
    min-width: 220px;
    background: var(--panel);
    border-right: 1px solid var(--border);
    display: flex;
    flex-direction: column;
    overflow: hidden;
  }
  .sb-header {
    padding: 14px 16px;
    border-bottom: 1px solid var(--border);
    display: flex;
    align-items: center;
    justify-content: space-between;
  }
  .sb-title {
    font-size: 14px;
    font-weight: 700;
    color: var(--accent);
    letter-spacing: 0.3px;
  }
  .sb-sub {
    font-size: 11px;
    color: var(--muted);
    margin-top: 2px;
  }
  #sidebar-tree {
    flex: 1;
    overflow-y: auto;
    padding: 10px 10px 16px;
  }
  .sb-seq {
    margin-bottom: 6px;
    border-radius: 6px;
    background: rgba(255,255,255,0.02);
    border: 1px solid rgba(38,49,69,0.7);
    overflow: hidden;
  }
  .sb-seq-hdr {
    display: flex;
    align-items: center;
    gap: 6px;
    padding: 7px 10px;
    cursor: pointer;
    user-select: none;
    font-weight: 600;
    color: #f8fafc;
  }
  .sb-seq-hdr:hover { background: #1c2538; }
  .sb-seq-hdr.active { background: #133150; color: var(--accent); }
  .sb-arrow {
    font-size: 10px;
    color: var(--muted);
    width: 12px;
    text-align: center;
    transition: transform 0.15s;
  }
  .sb-size {
    margin-left: auto;
    font-family: Consolas, monospace;
    font-size: 11px;
    color: var(--amber);
    font-weight: 700;
  }
  .sb-shots {
    border-top: 1px solid rgba(38,49,69,0.6);
    padding: 4px 6px 6px 22px;
  }
  .sb-shot {
    display: flex;
    align-items: center;
    padding: 4px 8px;
    border-radius: 4px;
    cursor: pointer;
    color: #cbd5e1;
    font-size: 12px;
  }
  .sb-shot:hover { background: #1e293b; color: #fff; }
  .sb-shot.active { background: #0c4a6e; color: #e0f2fe; font-weight: 600; }
  .sb-shot .sb-size { color: var(--green); font-weight: 600; }

  /* Main Area */
  #main {
    flex: 1;
    display: flex;
    flex-direction: column;
    overflow: hidden;
    padding: 16px 20px;
    gap: 14px;
  }

  /* Top Dashboard Row */
  .dash-top {
    display: grid;
    grid-template-columns: 240px 1fr;
    gap: 14px;
    height: 230px;
    flex-shrink: 0;
  }
  .card {
    background: var(--card);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 14px 16px;
  }
  .stat-card {
    display: flex;
    flex-direction: column;
    justify-content: space-between;
  }
  .stat-title { font-size: 11px; text-transform: uppercase; letter-spacing: 0.7px; color: var(--muted); font-weight: 700; }
  .stat-big { font-size: 32px; font-weight: 800; color: var(--green); line-height: 1.1; margin: 4px 0; }
  .stat-meta {
    display: grid;
    grid-template-columns: 1fr 1fr;
    gap: 8px;
    border-top: 1px solid var(--border);
    padding-top: 10px;
  }
  .mini-stat-val { font-size: 15px; font-weight: 700; color: #f8fafc; }
  .mini-stat-lbl { font-size: 11px; color: var(--muted); }

  .chart-card {
    display: flex;
    flex-direction: column;
    min-width: 0;
  }
  .chart-hdr {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    margin-bottom: 8px;
    flex-wrap: wrap;
  }
  .chart-tabs {
    display: inline-flex;
    background: var(--bg);
    border: 1px solid var(--border);
    border-radius: 7px;
    padding: 2px;
    gap: 2px;
  }
  .chart-tab {
    background: transparent;
    border: none;
    color: var(--muted);
    padding: 4px 11px;
    border-radius: 5px;
    font-size: 12px;
    font-weight: 600;
    cursor: pointer;
  }
  .chart-tab:hover { color: #fff; }
  .chart-tab.active { background: var(--accent-dark); color: #fff; }
  .chart-body {
    flex: 1;
    display: flex;
    align-items: center;
    gap: 16px;
    min-height: 0;
  }
  .chart-canvas-wrap {
    position: relative;
    width: 170px;
    height: 170px;
    flex-shrink: 0;
  }
  .chart-legend {
    flex: 1;
    max-height: 170px;
    overflow-y: auto;
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(175px, 1fr));
    gap: 6px 12px;
    padding-right: 4px;
  }
  .legend-item {
    display: flex;
    align-items: center;
    gap: 7px;
    font-size: 12px;
    color: #cbd5e1;
    white-space: nowrap;
    overflow: hidden;
  }
  .legend-dot { width: 10px; height: 10px; border-radius: 50%; flex-shrink: 0; }
  .legend-name { overflow: hidden; text-overflow: ellipsis; }
  .legend-val { margin-left: auto; font-family: Consolas, monospace; font-size: 11px; color: var(--muted); }

  /* Filter & Action Bar */
  .toolbar {
    background: var(--card);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 10px 14px;
    display: flex;
    flex-direction: column;
    gap: 10px;
    flex-shrink: 0;
  }
  .filter-row, .action-row {
    display: flex;
    align-items: center;
    gap: 8px;
    flex-wrap: wrap;
  }
  .ctl {
    background: var(--bg);
    color: #f8fafc;
    border: 1px solid #334155;
    border-radius: 6px;
    padding: 6px 10px;
    font-size: 12px;
    outline: none;
  }
  .ctl:focus { border-color: var(--accent); }
  .ctl-search { flex: 1; min-width: 180px; }
  .btn {
    background: #1e293b;
    color: #e2e8f0;
    border: 1px solid #334155;
    border-radius: 6px;
    padding: 6px 11px;
    font-size: 12px;
    font-weight: 600;
    cursor: pointer;
    display: inline-flex;
    align-items: center;
    gap: 5px;
  }
  .btn:hover { background: #2c3b54; color: #fff; border-color: #475569; }
  .btn-primary { background: var(--accent-dark); border-color: var(--accent); color: #fff; }
  .btn-primary:hover { background: #0369a1; }
  .btn-danger { background: #991b1b; border-color: #dc2626; color: #fff; }
  .btn-danger:hover { background: #dc2626; }
  .btn-danger:disabled { opacity: 0.45; cursor: not-allowed; }
  .sel-pill {
    font-size: 12px;
    color: var(--accent);
    background: rgba(56,189,248,0.1);
    border: 1px solid rgba(56,189,248,0.3);
    border-radius: 999px;
    padding: 4px 10px;
    font-weight: 600;
  }

  /* Main Expandable Tree Table */
  .tree-panel {
    flex: 1;
    background: var(--card);
    border: 1px solid var(--border);
    border-radius: 10px;
    overflow-y: auto;
    padding: 10px 12px;
  }
  .seq-group {
    border: 1px solid var(--border);
    border-radius: 8px;
    margin-bottom: 10px;
    background: #101622;
    overflow: hidden;
  }
  .seq-row {
    display: flex;
    align-items: center;
    gap: 10px;
    padding: 10px 12px;
    background: #151e2e;
    cursor: pointer;
    user-select: none;
    border-bottom: 1px solid transparent;
  }
  .seq-row.open { border-bottom-color: var(--border); }
  .seq-row:hover { background: #1a263a; }
  .seq-name { font-size: 14px; font-weight: 700; color: #f8fafc; }
  .count-pill {
    font-size: 11px;
    color: var(--muted);
    background: rgba(148,163,184,0.12);
    padding: 2px 8px;
    border-radius: 999px;
  }
  .row-size {
    margin-left: auto;
    font-family: Consolas, monospace;
    font-weight: 700;
    font-size: 12px;
  }

  .shot-group {
    border-bottom: 1px solid rgba(38,49,69,0.55);
  }
  .shot-group:last-child { border-bottom: none; }
  .shot-row {
    display: flex;
    align-items: center;
    gap: 9px;
    padding: 8px 12px 8px 28px;
    background: #121927;
    cursor: pointer;
    user-select: none;
  }
  .shot-row:hover { background: #182336; }
  .shot-name { font-size: 13px; font-weight: 600; color: #e2e8f0; }

  .cache-rows {
    background: #0d121c;
    padding: 4px 0;
  }
  .cache-row {
    display: grid;
    grid-template-columns: 32px 118px 92px 100px 1fr 96px;
    align-items: center;
    gap: 10px;
    padding: 7px 12px 7px 48px;
    border-top: 1px solid rgba(38,49,69,0.35);
    font-size: 12px;
  }
  .cache-row:first-child { border-top: none; }
  .cache-row:hover { background: #162033; }
  .badge {
    padding: 2px 8px;
    border-radius: 999px;
    font-size: 11px;
    font-weight: 700;
    color: #fff;
    display: inline-block;
    text-align: center;
    white-space: nowrap;
  }
  .dept-tag {
    font-size: 11px;
    font-weight: 600;
    color: #93c5fd;
    background: rgba(59,130,246,0.14);
    border: 1px solid rgba(59,130,246,0.3);
    padding: 2px 7px;
    border-radius: 5px;
    text-align: center;
    white-space: nowrap;
  }
  .user-tag {
    color: #cbd5e1;
    font-size: 12px;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }
  .folder-path {
    font-family: Consolas, monospace;
    color: #cbd5e1;
    font-size: 12px;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }
  .size-col {
    text-align: right;
    font-family: Consolas, monospace;
    font-weight: 700;
    color: var(--green);
  }
  .empty-state {
    text-align: center;
    color: var(--muted);
    padding: 48px 16px;
    font-size: 14px;
  }
  input[type="checkbox"] {
    width: 15px;
    height: 15px;
    accent-color: var(--accent);
    cursor: pointer;
  }
</style>
</head>
<body>
  <aside id="sidebar">
    <div class="sb-header">
      <div>
        <div class="sb-title">Jarvis Cache Manager</div>
        <div class="sb-sub" id="proj-name-lbl">Scanning project...</div>
      </div>
      <button class="btn" style="padding:4px 8px;" title="Rescan Disk" onclick="loadData()">↻</button>
    </div>
    <div style="padding:8px 10px 0; display:flex; gap:6px;">
      <button class="btn" style="flex:1; justify-content:center; padding:4px 6px; font-size:11px;" onclick="clearScopeFilter()">All Shots</button>
      <button class="btn" id="btn-toggle-side-expand" style="flex:1; justify-content:center; padding:4px 6px; font-size:11px;" onclick="toggleAllSidebar()">▸ Collapse</button>
    </div>
    <div id="sidebar-tree"><div class="empty-state">Scanning project storage...</div></div>
  </aside>

  <main id="main">
    <section class="dash-top">
      <div class="card stat-card">
        <div>
          <div class="stat-title">Filtered Storage</div>
          <div class="stat-big" id="total-size">0.00 GB</div>
        </div>
        <div class="stat-meta">
          <div>
            <div class="mini-stat-val" id="stat-folders">0</div>
            <div class="mini-stat-lbl">Cache Folders</div>
          </div>
          <div>
            <div class="mini-stat-val" id="stat-shots">0</div>
            <div class="mini-stat-lbl">Shots</div>
          </div>
        </div>
      </div>

      <div class="card chart-card">
        <div class="chart-hdr">
          <div style="display:flex; align-items:center; gap:8px;">
            <span class="stat-title">Storage Breakdown</span>
            <div class="chart-tabs">
              <button class="chart-tab active" data-mode="department" onclick="setChartMode('department')">Department</button>
              <button class="chart-tab" data-mode="sequence" onclick="setChartMode('sequence')">Sequence</button>
              <button class="chart-tab" data-mode="shot" onclick="setChartMode('shot')">Shot</button>
            </div>
          </div>
          <select id="chart-seq-select" class="ctl" style="display:none; padding:4px 8px;" onchange="renderChartFromCurrent()">
          </select>
        </div>
        <div class="chart-body">
          <div class="chart-canvas-wrap">
            <canvas id="cacheChart"></canvas>
          </div>
          <div class="chart-legend" id="chart-legend"></div>
        </div>
      </div>
    </section>

    <section class="toolbar">
      <div class="filter-row">
        <select id="cat-filter" class="ctl" onchange="applyFilter()">
          <option value="All">All Categories</option>
          <option value="Sim Caches">Houdini Sim Caches</option>
          <option value="Houdini Renders">Houdini Renders</option>
          <option value="Nuke Renders">Nuke Renders</option>
          <option value="Maya Caches">Maya Caches</option>
          <option value="Maya Renders">Maya Renders</option>
          <option value="Blender Caches">Blender Caches</option>
          <option value="Blender Renders">Blender Renders</option>
          <option value="Alembic">Alembic (.abc)</option>
          <option value="USD">USD (.usd)</option>
          <option value="Roto">Roto</option>
          <option value="Plates">Plates &amp; Plate Movs</option>
          <option value="Textures">Textures</option>
          <option value="Custom">Custom / Other</option>
        </select>

        <select id="dept-filter" class="ctl" onchange="applyFilter()">
          <option value="All">All Departments</option>
        </select>

        <select id="user-filter" class="ctl" onchange="applyFilter()">
          <option value="All">All Users</option>
        </select>

        <input type="text" id="keyword-filter" class="ctl ctl-search" placeholder="Search keyword, folder, shot, user..." oninput="applyFilter()">

        <button class="btn" onclick="resetFilters()">Reset</button>
      </div>

      <div class="action-row">
        <button class="btn" id="btn-toggle-select" onclick="toggleSelectAllVisible()">☑ Select All</button>
        <button class="btn" id="btn-toggle-expand" onclick="toggleExpandAllMain()">▸ Collapse All</button>
        <span class="sel-pill" id="selected-summary">Selected: 0 (0.00 GB)</span>
        <div style="flex:1;"></div>
        <button class="btn btn-danger" id="btn-delete" onclick="deleteSelected()" disabled>🗑 Delete Selected</button>
      </div>
    </section>

    <section class="tree-panel" id="main-tree">
      <div class="empty-state">Scanning project storage...</div>
    </section>
  </main>

<script>
  let allCacheData = [];
  let currentFiltered = [];
  let chartInstance = null;
  let chartMode = 'department'; // 'department' | 'sequence' | 'shot'
  let scopeSeq = null;
  let scopeShot = null;
  const selectedPaths = new Set();
  const collapsedMainSeq = new Set();
  const collapsedMainShot = new Set();
  const collapsedSideSeq = new Set();

  const catColors = {
    "Sim Caches": "#f97316",
    "Houdini Renders": "#ef4444",
    "Nuke Renders": "#8b5cf6",
    "Maya Caches": "#06b6d4",
    "Maya Renders": "#0ea5e9",
    "Blender Caches": "#eab308",
    "Blender Renders": "#f59e0b",
    "Alembic": "#d97706",
    "USD": "#22c55e",
    "Roto": "#ec4899",
    "Plates": "#3b82f6",
    "Textures": "#a855f7",
    "Custom": "#64748b"
  };

  const chartPalette = [
    "#38bdf8", "#f97316", "#a855f7", "#22c55e", "#ef4444",
    "#eab308", "#06b6d4", "#ec4899", "#6366f1", "#14b8a6",
    "#f43f5e", "#84cc16"
  ];

  function fmtSize(mb) {
    if (mb >= 1024) return (mb / 1024).toFixed(2) + ' GB';
    return mb.toFixed(1) + ' MB';
  }

  function escHtml(s) {
    return String(s || '').replace(/[&<>"']/g, m => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[m]));
  }

  function loadData() {
    document.getElementById('main-tree').innerHTML = '<div class="empty-state">Scanning project storage...</div>';
    fetch('/api/cache')
      .then(res => res.json())
      .then(payload => {
        if (Array.isArray(payload)) {
          allCacheData = payload;
        } else {
          allCacheData = payload.items || [];
          if (payload.project_name) {
            document.getElementById('proj-name-lbl').textContent = payload.project_name;
          }
        }
        populateDynamicFilters();
        applyFilter();
      })
      .catch(err => {
        document.getElementById('main-tree').innerHTML = `<div class="empty-state" style="color:#f87171;">Failed to scan storage: ${escHtml(err)}</div>`;
      });
  }

  function populateDynamicFilters() {
    const deptSel = document.getElementById('dept-filter');
    const userSel = document.getElementById('user-filter');
    const prevDept = deptSel.value;
    const prevUser = userSel.value;

    const depts = [...new Set(allCacheData.map(i => i.department || 'General'))].sort();
    const users = [...new Set(allCacheData.map(i => i.user || 'Unknown'))].sort((a,b) => a.toLowerCase().localeCompare(b.toLowerCase()));

    deptSel.innerHTML = '<option value="All">All Departments</option>' + depts.map(d => `<option value="${escHtml(d)}">${escHtml(d)}</option>`).join('');
    userSel.innerHTML = '<option value="All">All Users</option>' + users.map(u => `<option value="${escHtml(u)}">👤 ${escHtml(u)}</option>`).join('');

    if (depts.includes(prevDept)) deptSel.value = prevDept;
    if (users.includes(prevUser)) userSel.value = prevUser;
  }

  function resetFilters() {
    document.getElementById('cat-filter').value = 'All';
    document.getElementById('dept-filter').value = 'All';
    document.getElementById('user-filter').value = 'All';
    document.getElementById('keyword-filter').value = '';
    scopeSeq = null;
    scopeShot = null;
    applyFilter();
  }

  function clearScopeFilter() {
    scopeSeq = null;
    scopeShot = null;
    applyFilter();
  }

  function itemKey(it) {
    const p = it.rel_path || it.path || '';
    return (it.is_root ? 'ROOT::' : 'DIR::') + p;
  }

  function applyFilter() {
    const catVal = document.getElementById('cat-filter').value;
    const deptVal = document.getElementById('dept-filter').value;
    const userVal = document.getElementById('user-filter').value;
    const kw = (document.getElementById('keyword-filter').value || '').trim().toLowerCase();

    currentFiltered = allCacheData.filter(item => {
      if (catVal !== 'All' && item.category !== catVal) return false;
      if (deptVal !== 'All' && (item.department || 'General') !== deptVal) return false;
      if (userVal !== 'All' && (item.user || 'Unknown') !== userVal) return false;
      if (scopeSeq && item.seq !== scopeSeq) return false;
      if (scopeShot && item.shot !== scopeShot) return false;
      if (kw) {
        const hay = `${item.seq} ${item.shot} ${item.category} ${item.department} ${item.user} ${item.folder_name} ${item.rel_path}`.toLowerCase();
        if (!hay.includes(kw)) return false;
      }
      return true;
    });

    // Drop selections that are no longer visible in currentFiltered
    const visibleKeys = new Set(currentFiltered.map(i => itemKey(i)));
    for (const p of [...selectedPaths]) {
      if (!visibleKeys.has(p)) selectedPaths.delete(p);
    }

    renderSidebar(allCacheData);
    renderMainTree(currentFiltered);
    updateStatsAndSelection();
    syncChartSeqDropdown();
    renderChartFromCurrent();
  }

  function buildHierarchy(items) {
    const tree = {};
    items.forEach(item => {
      if (!tree[item.seq]) tree[item.seq] = { totalMB: 0, shots: {} };
      tree[item.seq].totalMB += item.size_mb;
      if (!tree[item.seq].shots[item.shot]) tree[item.seq].shots[item.shot] = { totalMB: 0, items: [] };
      tree[item.seq].shots[item.shot].totalMB += item.size_mb;
      tree[item.seq].shots[item.shot].items.push(item);
    });
    return tree;
  }

  function renderSidebar(items) {
    const el = document.getElementById('sidebar-tree');
    if (!items.length) {
      el.innerHTML = '<div class="empty-state">No cache folders found.</div>';
      return;
    }
    const tree = buildHierarchy(items);
    let html = '';
    for (const seq of Object.keys(tree).sort()) {
      const sObj = tree[seq];
      const isCol = collapsedSideSeq.has(seq);
      const isActSeq = (scopeSeq === seq && !scopeShot);
      html += `<div class="sb-seq">
        <div class="sb-seq-hdr ${isActSeq ? 'active' : ''}" onclick="onSidebarSeqClick('${escHtml(seq)}', event)">
          <span class="sb-arrow" onclick="toggleSideSeq('${escHtml(seq)}', event)">${isCol ? '▸' : '▾'}</span>
          <span>📁 ${escHtml(seq)}</span>
          <span class="sb-size">${fmtSize(sObj.totalMB)}</span>
        </div>`;
      if (!isCol) {
        html += `<div class="sb-shots">`;
        for (const shot of Object.keys(sObj.shots).sort()) {
          const shObj = sObj.shots[shot];
          const isActShot = (scopeSeq === seq && scopeShot === shot);
          html += `<div class="sb-shot ${isActShot ? 'active' : ''}" onclick="onSidebarShotClick('${escHtml(seq)}','${escHtml(shot)}')">
            <span>🎞 ${escHtml(shot)}</span>
            <span class="sb-size">${fmtSize(shObj.totalMB)}</span>
          </div>`;
        }
        html += `</div>`;
      }
      html += `</div>`;
    }
    el.innerHTML = html;
    const sbBtn = document.getElementById('btn-toggle-side-expand');
    if (sbBtn) {
      sbBtn.textContent = collapsedSideSeq.size > 0 ? '▾ Expand' : '▸ Collapse';
    }
  }

  function toggleSideSeq(seq, ev) {
    ev.stopPropagation();
    if (collapsedSideSeq.has(seq)) collapsedSideSeq.delete(seq);
    else collapsedSideSeq.add(seq);
    renderSidebar(allCacheData);
  }
  function toggleAllSidebar(expand) {
    if (typeof expand !== 'boolean') {
      expand = collapsedSideSeq.size > 0;
    }
    collapsedSideSeq.clear();
    if (!expand) {
      const seqs = new Set(allCacheData.map(i => i.seq));
      seqs.forEach(s => collapsedSideSeq.add(s));
    }
    renderSidebar(allCacheData);
  }
  function onSidebarSeqClick(seq, ev) {
    if (scopeSeq === seq && !scopeShot) {
      scopeSeq = null;
    } else {
      scopeSeq = seq;
      scopeShot = null;
    }
    applyFilter();
  }
  function onSidebarShotClick(seq, shot) {
    if (scopeSeq === seq && scopeShot === shot) {
      scopeSeq = null; scopeShot = null;
    } else {
      scopeSeq = seq; scopeShot = shot;
    }
    applyFilter();
  }

  function renderMainTree(items) {
    const el = document.getElementById('main-tree');
    if (!items.length) {
      el.innerHTML = '<div class="empty-state">No cache data matches the current filters.</div>';
      return;
    }
    const tree = buildHierarchy(items);
    let html = '';
    for (const seq of Object.keys(tree).sort()) {
      const sObj = tree[seq];
      const seqOpen = !collapsedMainSeq.has(seq);
      const seqDeletable = [];
      Object.values(sObj.shots).forEach(sh => sh.items.forEach(it => seqDeletable.push(itemKey(it))));
      const seqAllChecked = seqDeletable.length > 0 && seqDeletable.every(p => selectedPaths.has(p));

      html += `<div class="seq-group">
        <div class="seq-row ${seqOpen ? 'open' : ''}" onclick="toggleMainSeq('${escHtml(seq)}')">
          <input type="checkbox" ${seqAllChecked ? 'checked' : ''} ${seqDeletable.length === 0 ? 'disabled' : ''}
                 onclick="toggleSeqCheck('${escHtml(seq)}', this.checked, event)">
          <span class="sb-arrow">${seqOpen ? '▾' : '▸'}</span>
          <span class="seq-name">📁 ${escHtml(seq)}</span>
          <span class="count-pill">${Object.keys(sObj.shots).length} shot(s)</span>
          <span class="row-size" style="color:var(--amber);">${fmtSize(sObj.totalMB)}</span>
        </div>`;

      if (seqOpen) {
        for (const shot of Object.keys(sObj.shots).sort()) {
          const shObj = sObj.shots[shot];
          const shotKey = `${seq}::${shot}`;
          const shotOpen = !collapsedMainShot.has(shotKey);
          const shDeletable = shObj.items.map(it => itemKey(it));
          const shAllChecked = shDeletable.length > 0 && shDeletable.every(p => selectedPaths.has(p));

          html += `<div class="shot-group">
            <div class="shot-row" onclick="toggleMainShot('${escHtml(shotKey)}')">
              <input type="checkbox" ${shAllChecked ? 'checked' : ''} ${shDeletable.length === 0 ? 'disabled' : ''}
                     onclick="toggleShotCheck('${escHtml(seq)}','${escHtml(shot)}', this.checked, event)">
              <span class="sb-arrow">${shotOpen ? '▾' : '▸'}</span>
              <span class="shot-name">🎞 ${escHtml(shot)}</span>
              <span class="count-pill">${shObj.items.length} folder(s)</span>
              <span class="row-size" style="color:var(--green);">${fmtSize(shObj.totalMB)}</span>
            </div>`;

          if (shotOpen) {
            html += `<div class="cache-rows">`;
            shObj.items.sort((a, b) => b.size_mb - a.size_mb).forEach(it => {
              const col = catColors[it.category] || '#475569';
              const ik = itemKey(it);
              const checked = selectedPaths.has(ik);
              const chk = `<input type="checkbox" ${checked ? 'checked' : ''} data-key="${escHtml(ik)}" onchange="toggleItemCheck(this.dataset.key, this.checked)">`;
              html += `<div class="cache-row">
                <div>${chk}</div>
                <div><span class="badge" style="background:${col};">${escHtml(it.category)}</span></div>
                <div><span class="dept-tag">${escHtml(it.department || 'General')}</span></div>
                <div class="user-tag" title="${escHtml(it.user || 'Unknown')}">👤 ${escHtml(it.user || 'Unknown')}</div>
                <div class="folder-path" title="${escHtml(it.rel_path)}">${escHtml(it.folder_name)}</div>
                <div class="size-col">${fmtSize(it.size_mb)}</div>
              </div>`;
            });
            html += `</div>`;
          }
          html += `</div>`;
        }
      }
      html += `</div>`;
    }
    el.innerHTML = html;
    const expBtn = document.getElementById('btn-toggle-expand');
    if (expBtn) {
      const anyCollapsed = collapsedMainSeq.size > 0 || collapsedMainShot.size > 0;
      expBtn.textContent = anyCollapsed ? '▾ Expand All' : '▸ Collapse All';
    }
  }

  function toggleMainSeq(seq) {
    if (collapsedMainSeq.has(seq)) collapsedMainSeq.delete(seq);
    else collapsedMainSeq.add(seq);
    renderMainTree(currentFiltered);
  }
  function toggleMainShot(key) {
    if (collapsedMainShot.has(key)) collapsedMainShot.delete(key);
    else collapsedMainShot.add(key);
    renderMainTree(currentFiltered);
  }
  function expandAllMain(expand) {
    collapsedMainSeq.clear();
    collapsedMainShot.clear();
    if (!expand) {
      currentFiltered.forEach(i => {
        collapsedMainSeq.add(i.seq);
        collapsedMainShot.add(`${i.seq}::${i.shot}`);
      });
    }
    renderMainTree(currentFiltered);
  }
  function toggleExpandAllMain() {
    const anyCollapsed = collapsedMainSeq.size > 0 || collapsedMainShot.size > 0;
    expandAllMain(anyCollapsed);
  }

  function toggleItemCheck(key, checked) {
    if (checked) selectedPaths.add(key);
    else selectedPaths.delete(key);
    renderMainTree(currentFiltered);
    updateStatsAndSelection();
  }
  function toggleSeqCheck(seq, checked, ev) {
    ev.stopPropagation();
    currentFiltered.forEach(i => {
      if (i.seq === seq) {
        const k = itemKey(i);
        if (checked) selectedPaths.add(k);
        else selectedPaths.delete(k);
      }
    });
    renderMainTree(currentFiltered);
    updateStatsAndSelection();
  }
  function toggleShotCheck(seq, shot, checked, ev) {
    ev.stopPropagation();
    currentFiltered.forEach(i => {
      if (i.seq === seq && i.shot === shot) {
        const k = itemKey(i);
        if (checked) selectedPaths.add(k);
        else selectedPaths.delete(k);
      }
    });
    renderMainTree(currentFiltered);
    updateStatsAndSelection();
  }
  function selectAllVisible() {
    currentFiltered.forEach(i => selectedPaths.add(itemKey(i)));
    renderMainTree(currentFiltered);
    updateStatsAndSelection();
  }
  function unselectAllVisible() {
    selectedPaths.clear();
    renderMainTree(currentFiltered);
    updateStatsAndSelection();
  }
  function toggleSelectAllVisible() {
    const allSelected = currentFiltered.length > 0 && currentFiltered.every(i => selectedPaths.has(itemKey(i)));
    if (allSelected) unselectAllVisible();
    else selectAllVisible();
  }

  function updateStatsAndSelection() {
    let totalMB = 0;
    const shotsSet = new Set();
    let selMB = 0;
    let selCount = 0;
    currentFiltered.forEach(i => {
      totalMB += i.size_mb;
      shotsSet.add(`${i.seq}/${i.shot}`);
      if (selectedPaths.has(itemKey(i))) {
        selMB += i.size_mb;
        selCount += 1;
      }
    });

    const totalGB = totalMB / 1024;
    const szEl = document.getElementById('total-size');
    szEl.textContent = totalGB.toFixed(2) + ' GB';
    if (totalGB > 50) szEl.style.color = '#f87171';
    else if (totalGB > 10) szEl.style.color = '#f59e0b';
    else szEl.style.color = '#4ade80';

    document.getElementById('stat-folders').textContent = currentFiltered.length;
    document.getElementById('stat-shots').textContent = shotsSet.size;
    document.getElementById('selected-summary').textContent = `Selected: ${selCount} (${fmtSize(selMB)})`;
    document.getElementById('btn-delete').disabled = (selCount === 0);
    const selBtn = document.getElementById('btn-toggle-select');
    if (selBtn) {
      const allSel = currentFiltered.length > 0 && selCount === currentFiltered.length;
      selBtn.textContent = allSel ? '☐ Unselect All' : '☑ Select All';
    }
  }

  function setChartMode(mode) {
    chartMode = mode;
    document.querySelectorAll('.chart-tab').forEach(b => b.classList.toggle('active', b.dataset.mode === mode));
    syncChartSeqDropdown();
    renderChartFromCurrent();
  }

  function syncChartSeqDropdown() {
    const sel = document.getElementById('chart-seq-select');
    if (chartMode !== 'shot') {
      sel.style.display = 'none';
      return;
    }
    const seqs = [...new Set(currentFiltered.map(i => i.seq))].sort();
    const prev = sel.value;
    sel.innerHTML = seqs.map(s => `<option value="${escHtml(s)}">Seq: ${escHtml(s)}</option>`).join('');
    if (scopeSeq && seqs.includes(scopeSeq)) sel.value = scopeSeq;
    else if (seqs.includes(prev)) sel.value = prev;
    sel.style.display = seqs.length ? 'inline-block' : 'none';
  }

  function renderChartFromCurrent() {
    const buckets = {};
    if (chartMode === 'department') {
      currentFiltered.forEach(i => {
        const k = i.department || 'General';
        buckets[k] = (buckets[k] || 0) + i.size_mb;
      });
    } else if (chartMode === 'sequence') {
      currentFiltered.forEach(i => {
        buckets[i.seq] = (buckets[i.seq] || 0) + i.size_mb;
      });
    } else {
      const targetSeq = document.getElementById('chart-seq-select').value;
      currentFiltered.forEach(i => {
        if (!targetSeq || i.seq === targetSeq) {
          buckets[i.shot] = (buckets[i.shot] || 0) + i.size_mb;
        }
      });
    }

    const entries = Object.entries(buckets).sort((a, b) => b[1] - a[1]);
    const labels = entries.map(e => e[0]);
    const values = entries.map(e => Number(e[1].toFixed(2)));
    const total = values.reduce((a, b) => a + b, 0) || 1;
    const colors = labels.map((_, idx) => chartPalette[idx % chartPalette.length]);

    const ctx = document.getElementById('cacheChart').getContext('2d');
    if (chartInstance) chartInstance.destroy();
    chartInstance = new Chart(ctx, {
      type: 'doughnut',
      data: {
        labels,
        datasets: [{
          data: values,
          backgroundColor: colors,
          borderColor: '#161d2b',
          borderWidth: 2,
          hoverOffset: 6
        }]
      },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        cutout: '62%',
        plugins: {
          legend: { display: false },
          tooltip: {
            callbacks: {
              label: (c) => {
                const v = c.parsed || 0;
                const pct = ((v / total) * 100).toFixed(1);
                return ` ${c.label}: ${fmtSize(v)} (${pct}%)`;
              }
            }
          }
        }
      }
    });

    const legEl = document.getElementById('chart-legend');
    if (!entries.length) {
      legEl.innerHTML = '<div style="color:#64748b; font-size:12px;">No storage data for chart.</div>';
      return;
    }
    legEl.innerHTML = entries.map(([name, val], idx) => {
      const pct = ((val / total) * 100).toFixed(1);
      return `<div class="legend-item">
        <span class="legend-dot" style="background:${colors[idx]};"></span>
        <span class="legend-name" title="${escHtml(name)}">${escHtml(name)}</span>
        <span class="legend-val">${fmtSize(val)} (${pct}%)</span>
      </div>`;
    }).join('');
  }

  function deleteSelected() {
    const selected = [...selectedPaths];
    if (!selected.length) return;
    if (!confirm(`WARNING: You are about to delete ${selected.length} item(s).\n\nAre you sure you want to proceed?`)) return;
    if (!confirm(`FINAL WARNING: This CANNOT be undone. Selected cache folders/files will be permanently deleted.\n\nClick OK to delete.`)) return;

    const entries = selected.map(k => {
      if (k.startsWith('ROOT::')) return { path: k.slice(6), loose_only: true };
      if (k.startsWith('DIR::')) return { path: k.slice(5), loose_only: false };
      return { path: k, loose_only: false };
    });

    fetch('/api/delete', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ entries })
    })
      .then(res => res.json())
      .then(data => {
        alert(data.message || 'Deleted.');
        selectedPaths.clear();
        loadData();
      })
      .catch(err => alert('Delete failed: ' + err));
  }

  loadData();
</script>
</body>
</html>
"""

NON_USER_TOKENS = {
    "fx", "comp", "anim", "animation", "light", "lighting", "roto", "mm",
    "matchmove", "track", "render", "renders", "layout", "model", "modelling",
    "rig", "rigging", "prep", "paint", "dmp", "cfx", "crowd", "lookdev", "tex",
    "texture", "textures", "mov", "mp4", "exr", "jpg", "jpeg", "png", "tif",
    "tiff", "plate", "plate_mov", "fbook", "flipbook", "final", "wip", "test",
    "vfx", "out", "output", "main", "master", "edit", "seq", "shot", "ref",
    "proxy", "houdini", "nuke", "blender", "maya", "geo", "sim", "cache",
    "caches", "flip", "vellum", "alembic", "abc", "usd", "ncache", "bifrost",
    "xgen", "images", "playblast", "movies", "preview", "bake", "bakes",
    "fluid", "smoke",
}

USER_ANCHOR_DIRS = {
    "fbook", "flipbook", "render", "renders", "mov", "exr", "playblast",
}


def _is_ignored_file(fname):
    low = (fname or "").strip().lower()
    return (
        not low
        or low.startswith(".")
        or low in {".ds_store", "thumbs.db", "desktop.ini", "project_info.json"}
    )


def load_known_users():
    users = set()
    local_u = os.path.join(PROJECT_DIR, ".projectconfig", "tracker_users.json")
    if os.path.isfile(local_u):
        try:
            with open(local_u, "r", encoding="utf-8") as f:
                raw = json.load(f)
            umap = raw.get("users") if isinstance(raw, dict) and isinstance(raw.get("users"), dict) else raw
            if isinstance(umap, dict):
                for k in umap.keys():
                    if k:
                        users.add(str(k).strip().lower())
        except Exception:
            pass
    return users


def detect_department(cat_name, rel_path):
    low = (rel_path or "").replace("\\", "/").lower()
    if any(k in low for k in ("/roto/", "_roto_", "/roto")):
        return "Roto"
    if any(k in low for k in ("/prep/", "_prep_", "_paint_", "cleanup")):
        return "Prep / Paint"
    if any(k in low for k in ("/comp/", "_comp_", "/nuke/")):
        return "Comp"
    if any(k in low for k in ("/lighting/", "/light/", "_lgt_", "_light_")):
        return "Lighting"
    if any(k in low for k in ("/anim/", "/animation/", "_anim_")):
        return "Animation"
    if any(k in low for k in ("/cfx/", "/cloth/", "/hair/", "/groom/", "/xgen/", "_cfx_")):
        return "CFX"
    if any(k in low for k in ("/fx/", "_fx_", "/sim/", "/flip/", "/vellum/", "/fluid/", "/smoke/", "/bifrost/", "/geo/")):
        return "FX"
    if any(k in low for k in ("/dmp/", "_dmp_")):
        return "DMP"
    if cat_name == "Sim Caches":
        return "FX"
    if cat_name == "Nuke Renders":
        return "Comp"
    if cat_name == "Houdini Renders":
        return "FX"
    if cat_name in ("Maya Caches", "Maya Renders"):
        return "Animation" if "anim" in low else ("Lighting" if "images" in low or "render" in low else "Maya")
    if cat_name in ("Blender Caches", "Blender Renders"):
        return "FX" if any(k in low for k in ("sim", "fluid", "smoke", "bake")) else "Blender"
    if cat_name == "Plates":
        return "Plates"
    if cat_name == "Textures":
        return "Textures"
    if cat_name == "Roto":
        return "Roto"
    if cat_name in ("Alembic", "USD"):
        return "Layout / Asset"
    return "General"


def detect_user(rel_path, known_users):
    parts = [p for p in (rel_path or "").replace("\\", "/").split("/") if p]
    sub = parts[2:] if len(parts) > 2 else parts

    # 1. Segment right after a known anchor directory (e.g. Houdini/fbook/vivek/fx/v003)
    for i, seg in enumerate(sub):
        if seg.lower() in USER_ANCHOR_DIRS and i + 1 < len(sub):
            nxt = sub[i + 1].strip()
            if nxt and nxt.lower() not in NON_USER_TOKENS and not re.match(r"^v\d+$", nxt, re.I) and not nxt.isdigit():
                return nxt

    # 2. Any segment matching a known Studio/Tracker username
    if known_users:
        for seg in sub:
            if seg.lower() in known_users and seg.lower() not in NON_USER_TOKENS:
                return seg
        for seg in sub:
            for tok in re.split(r"[^a-zA-Z0-9]+", seg):
                if tok and tok.lower() in known_users and tok.lower() not in NON_USER_TOKENS:
                    return tok

    # 3. _<user>_v### token inside folder name
    for seg in reversed(sub):
        m = re.search(r"_([a-zA-Z][a-zA-Z0-9]+)_v\d+", seg, re.I)
        if m and m.group(1).lower() not in NON_USER_TOKENS:
            return m.group(1)

    return "Unknown"


def find_ci_subdir(parent, names):
    """Finds existing child directories matching any name in `names` (case-insensitive)."""
    found = []
    if not os.path.isdir(parent):
        return found
    wanted = {n.lower() for n in names}
    try:
        for entry in os.listdir(parent):
            if entry.lower() in wanted:
                full = os.path.join(parent, entry)
                if os.path.isdir(full):
                    found.append((entry, full))
    except Exception:
        pass
    return found


class CacheHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def do_GET(self):
        if self.path == '/' or self.path.startswith('/?'):
            self.send_response(200)
            self.send_header("Content-type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(HTML_UI.encode('utf-8'))
        elif self.path == '/api/cache':
            self.send_response(200)
            self.send_header("Content-type", "application/json; charset=utf-8")
            self.end_headers()
            payload = {
                "project_name": os.path.basename(PROJECT_DIR),
                "items": self.scan_all_data(),
            }
            self.wfile.write(json.dumps(payload).encode('utf-8'))
        else:
            super().do_GET()

    def do_POST(self):
        if self.path == '/api/delete':
            content_length = int(self.headers.get('Content-Length', 0))
            post_data = self.rfile.read(content_length)
            body = json.loads(post_data or b'{}')
            entries = body.get('entries')
            if not isinstance(entries, list):
                entries = [{"path": p, "loose_only": False} for p in (body.get('paths') or [])]

            deleted_count = 0
            root_abs = os.path.abspath(PROJECT_DIR)
            for ent in entries:
                if not isinstance(ent, dict):
                    continue
                rel_p = str(ent.get('path') or '').strip()
                loose_only = bool(ent.get('loose_only', False))
                if not rel_p:
                    continue
                full_path = os.path.abspath(os.path.join(root_abs, rel_p))
                # Strict path-traversal guard: must be strictly inside PROJECT_DIR
                try:
                    if os.path.commonpath([root_abs, full_path]) != root_abs or full_path == root_abs:
                        continue
                except Exception:
                    continue
                if not os.path.isdir(full_path):
                    continue
                if loose_only:
                    removed_any = False
                    try:
                        for fn in os.listdir(full_path):
                            if _is_ignored_file(fn):
                                continue
                            fp = os.path.join(full_path, fn)
                            if os.path.isfile(fp) or os.path.islink(fp):
                                try:
                                    os.remove(fp)
                                    removed_any = True
                                except Exception as e:
                                    print(f"Failed to delete file {fp}: {e}")
                    except Exception as e:
                        print(f"Failed to list {full_path}: {e}")
                    if removed_any:
                        deleted_count += 1
                else:
                    try:
                        shutil.rmtree(full_path)
                        deleted_count += 1
                    except Exception as e:
                        print(f"Failed to delete {full_path}: {e}")

            self.send_response(200)
            self.send_header("Content-type", "application/json; charset=utf-8")
            self.end_headers()
            self.wfile.write(json.dumps({"message": f"Successfully deleted {deleted_count} item(s)."}).encode('utf-8'))

    def _scan_target_dir(self, seq, shot, cat_name, target_dir, sub_prefix, known_users, cache_data, seen_dirs, seen_root_keys, dept_override=None):
        if not os.path.isdir(target_dir):
            return
        loose_files_size = 0
        try:
            entries = sorted(os.listdir(target_dir))
        except Exception:
            return

        for item in entries:
            if item.startswith("."):
                continue
            item_path = os.path.join(target_dir, item)
            if os.path.isdir(item_path):
                rel_norm = os.path.relpath(item_path, PROJECT_DIR).replace("\\", "/")
                if rel_norm.lower() in seen_dirs:
                    continue
                size_bytes = self.get_dir_size(item_path, None)
                if size_bytes > 0:
                    seen_dirs.add(rel_norm.lower())
                    cache_data.append({
                        "seq": seq,
                        "shot": shot,
                        "category": cat_name,
                        "department": dept_override or detect_department(cat_name, rel_norm),
                        "user": detect_user(rel_norm, known_users),
                        "folder_name": f"{sub_prefix}/{item}",
                        "rel_path": rel_norm,
                        "path": os.path.relpath(item_path, PROJECT_DIR),
                        "size_mb": size_bytes / (1024 * 1024),
                        "is_root": False,
                    })
            elif (os.path.isfile(item_path) or os.path.islink(item_path)) and not _is_ignored_file(item):
                try:
                    loose_files_size += os.path.getsize(item_path)
                except Exception:
                    pass

        if loose_files_size > 0:
            rel_norm = os.path.relpath(target_dir, PROJECT_DIR).replace("\\", "/")
            rkey = f"root:{rel_norm.lower()}"
            if rkey not in seen_root_keys:
                seen_root_keys.add(rkey)
                cache_data.append({
                    "seq": seq,
                    "shot": shot,
                    "category": cat_name,
                    "department": dept_override or detect_department(cat_name, rel_norm),
                    "user": detect_user(rel_norm, known_users),
                    "folder_name": f"{sub_prefix} (root files)",
                    "rel_path": rel_norm,
                    "path": os.path.relpath(target_dir, PROJECT_DIR),
                    "size_mb": loose_files_size / (1024 * 1024),
                    "is_root": True,
                })

    def scan_all_data(self):
        cache_data = []
        known_users = load_known_users()
        seen_dirs = set()
        seen_root_keys = set()

        # Known pipeline categories (scan all files inside via exts=None so no plate/cache format is missed)
        categories = [
            ("Sim Caches", ["Houdini"], ["geo", "sim", "cache", "caches", "flip", "vellum"]),
            ("Houdini Renders", ["Houdini"], ["fbook", "render", "renders"]),
            ("Nuke Renders", ["nuke"], ["render", "renders", "mov", "exr"]),
            ("Maya Caches", ["maya"], ["cache", "caches", "ncache", "bifrost", "xgen", "alembic", "abc", "usd", "sim", "geo"]),
            ("Maya Renders", ["maya"], ["images", "render", "renders", "playblast", "movies", "preview"]),
            ("Blender Caches", ["blender"], ["cache", "caches", "sim", "bake", "bakes", "fluid", "smoke", "alembic", "usd", "geo"]),
            ("Blender Renders", ["blender"], ["render", "renders", "output", "preview", "playblast", "mov"]),
            ("Alembic", [], ["alembic"]),
            ("USD", [], ["usd"]),
            ("Roto", [], ["roto"]),
            ("Plates", [], ["plate", "plates", "plate_mov", "footage"]),
            ("Textures", [], ["texture", "textures"]),
        ]
        dcc_sub_custom_cat = {
            "houdini": "Sim Caches",
            "nuke": "Nuke Renders",
            "maya": "Maya Caches",
            "blender": "Blender Caches",
        }
        known_shot_top = {
            "houdini", "nuke", "maya", "blender",
            "alembic", "usd", "roto", "plate", "plates", "plate_mov", "footage", "texture", "textures",
        }

        try:
            for seq in sorted(os.listdir(PROJECT_DIR)):
                seq_path = os.path.join(PROJECT_DIR, seq)
                if not os.path.isdir(seq_path) or seq.startswith("."):
                    continue

                before_seq_count = len(cache_data)
                has_shot_subdirs = False

                for shot in sorted(os.listdir(seq_path)):
                    shot_path = os.path.join(seq_path, shot)
                    if not os.path.isdir(shot_path) or shot.startswith("."):
                        continue

                    # Sequence-level edit / custom reference folders (e.g. sequence_ref_edit, seq_edit)
                    if "edit" in shot.lower():
                        self._scan_target_dir(
                            seq, "(Sequence Edit)", "Custom", shot_path, shot,
                            known_users, cache_data, seen_dirs, seen_root_keys, dept_override="Edit",
                        )
                        continue

                    has_shot_subdirs = True

                    # 1. Scan all known category folders inside the shot
                    for cat_name, sub_names, folder_names in categories:
                        if sub_names:
                            base_dirs = [p for _, p in find_ci_subdir(shot_path, sub_names)]
                        else:
                            base_dirs = [shot_path]

                        for base_path in base_dirs:
                            for folder_label, target_dir in find_ci_subdir(base_path, folder_names):
                                sub_prefix = f"{os.path.basename(base_path)}/{folder_label}" if sub_names else folder_label
                                self._scan_target_dir(
                                    seq, shot, cat_name, target_dir, sub_prefix,
                                    known_users, cache_data, seen_dirs, seen_root_keys,
                                )

                    # 2. Scan custom subfolders created inside DCC dirs (Houdini/<custom>, nuke/<custom>, maya/<custom>, blender/<custom>)
                    for dcc_label, dcc_dir in find_ci_subdir(shot_path, ["Houdini", "nuke", "maya", "blender"]):
                        dcc_cat = dcc_sub_custom_cat.get(dcc_label.lower(), "Custom")
                        loose_dcc_size = 0
                        try:
                            dcc_entries = sorted(os.listdir(dcc_dir))
                        except Exception:
                            dcc_entries = []
                        for sub_item in dcc_entries:
                            if sub_item.startswith("."):
                                continue
                            sub_path = os.path.join(dcc_dir, sub_item)
                            if os.path.isdir(sub_path):
                                rel_sub = os.path.relpath(sub_path, PROJECT_DIR).replace("\\", "/").lower()
                                # If not already scanned as a known category root dir (or its children), scan its contents
                                already_root = (f"root:{rel_sub}" in seen_root_keys) or any(
                                    k.startswith(rel_sub + "/") for k in seen_dirs
                                )
                                if not already_root and rel_sub not in seen_dirs:
                                    self._scan_target_dir(
                                        seq, shot, dcc_cat, sub_path, f"{dcc_label}/{sub_item}",
                                        known_users, cache_data, seen_dirs, seen_root_keys,
                                    )
                            elif (os.path.isfile(sub_path) or os.path.islink(sub_path)) and not _is_ignored_file(sub_item):
                                try:
                                    loose_dcc_size += os.path.getsize(sub_path)
                                except Exception:
                                    pass
                        if loose_dcc_size > 0:
                            rel_dcc = os.path.relpath(dcc_dir, PROJECT_DIR).replace("\\", "/")
                            rkey = f"root:{rel_dcc.lower()}"
                            if rkey not in seen_root_keys:
                                seen_root_keys.add(rkey)
                                cache_data.append({
                                    "seq": seq,
                                    "shot": shot,
                                    "category": dcc_cat,
                                    "department": detect_department(dcc_cat, rel_dcc),
                                    "user": detect_user(rel_dcc, known_users),
                                    "folder_name": f"{dcc_label} (root files)",
                                    "rel_path": rel_dcc,
                                    "path": os.path.relpath(dcc_dir, PROJECT_DIR),
                                    "size_mb": loose_dcc_size / (1024 * 1024),
                                    "is_root": True,
                                })

                    # 3. Scan any other custom / remaining folders directly inside shot_path (cam, ref, mic, custom_folder, etc.)
                    loose_shot_size = 0
                    try:
                        shot_entries = sorted(os.listdir(shot_path))
                    except Exception:
                        shot_entries = []
                    for entry in shot_entries:
                        if entry.startswith(".") or entry.lower() in known_shot_top:
                            continue
                        ent_path = os.path.join(shot_path, entry)
                        if os.path.isdir(ent_path):
                            c_cat = "Plates" if "plate" in entry.lower() else ("Textures" if "tex" in entry.lower() else "Custom")
                            self._scan_target_dir(
                                seq, shot, c_cat, ent_path, entry,
                                known_users, cache_data, seen_dirs, seen_root_keys,
                            )
                        elif (os.path.isfile(ent_path) or os.path.islink(ent_path)) and not _is_ignored_file(entry):
                            try:
                                loose_shot_size += os.path.getsize(ent_path)
                            except Exception:
                                pass
                    if loose_shot_size > 0:
                        rel_shot = os.path.relpath(shot_path, PROJECT_DIR).replace("\\", "/")
                        rkey = f"root:{rel_shot.lower()}"
                        if rkey not in seen_root_keys:
                            seen_root_keys.add(rkey)
                            cache_data.append({
                                "seq": seq,
                                "shot": shot,
                                "category": "Custom",
                                "department": "General",
                                "user": detect_user(rel_shot, known_users),
                                "folder_name": "(shot root files)",
                                "rel_path": rel_shot,
                                "path": os.path.relpath(shot_path, PROJECT_DIR),
                                "size_mb": loose_shot_size / (1024 * 1024),
                                "is_root": True,
                            })

                # 4. Scan loose files directly inside seq_path (if any), and handle custom top-level project folders
                loose_seq_size = 0
                try:
                    for fn in os.listdir(seq_path):
                        if _is_ignored_file(fn):
                            continue
                        fp = os.path.join(seq_path, fn)
                        if os.path.isfile(fp) or os.path.islink(fp):
                            try:
                                loose_seq_size += os.path.getsize(fp)
                            except Exception:
                                pass
                except Exception:
                    pass

                # If this top-level folder produced nothing via shot scanning (e.g., custom_assets/props/chair.usd), scan it directly
                if len(cache_data) == before_seq_count:
                    self._scan_target_dir(
                        seq, "(Project Folder)", "Custom", seq_path, seq,
                        known_users, cache_data, seen_dirs, seen_root_keys, dept_override="Custom",
                    )
                elif loose_seq_size > 0:
                    rel_seq = os.path.relpath(seq_path, PROJECT_DIR).replace("\\", "/")
                    rkey = f"root:{rel_seq.lower()}"
                    if rkey not in seen_root_keys:
                        seen_root_keys.add(rkey)
                        cache_data.append({
                            "seq": seq,
                            "shot": "(Sequence Root)",
                            "category": "Custom",
                            "department": "General",
                            "user": detect_user(rel_seq, known_users),
                            "folder_name": f"{seq} (root files)",
                            "rel_path": rel_seq,
                            "path": os.path.relpath(seq_path, PROJECT_DIR),
                            "size_mb": loose_seq_size / (1024 * 1024),
                            "is_root": True,
                        })
        except Exception as e:
            print(f"Error scanning data: {e}")
        return cache_data

    def get_dir_size(self, start_path, exts=None):
        total_size = 0
        for dirpath, _, filenames in os.walk(start_path):
            for f in filenames:
                if _is_ignored_file(f):
                    continue
                if exts is None or f.lower().endswith(exts):
                    fp = os.path.join(dirpath, f)
                    if not os.path.islink(fp):
                        try:
                            total_size += os.path.getsize(fp)
                        except Exception:
                            pass
        return total_size


class ThreadedTCPServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    daemon_threads = True
    allow_reuse_address = True


if __name__ == "__main__":
    with ThreadedTCPServer(("127.0.0.1", PORT), CacheHandler) as httpd:
        print(f"Serving Storage Manager at http://127.0.0.1:{PORT}")
        httpd.serve_forever()
