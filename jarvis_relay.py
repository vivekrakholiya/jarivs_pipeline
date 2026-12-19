import os
import time
import json
import uuid
import queue
import hashlib
import threading
import urllib.parse
import http.server
import socketserver

PORT = int(os.environ.get("PORT", "10000"))
POLL_TIMEOUT = 25.0       # Seconds an Admin/Node poll waits before returning 204
REQUEST_TIMEOUT = 35.0    # Max seconds a client waits before timing out cleanly
NODE_STALE_SEC = 35.0     # Drop offline Admin quickly if no poll received in 35s

LOCK = threading.RLock()

# {namespace: {node_key: {"studio_id", "project", "role", "admin_user", "hostname", "last_seen", "queue": Queue}}}
NODES = {}

# {req_id: {"event": Event, "status": 200, "content_type": "application/json", "compressed": "", "body": b""}}
PENDING_REPLIES = {}

# Live Collaborative PipeReview Rooms (max 5 participants per room)
MAX_ROOM_MEMBERS = 5
ROOM_MEMBER_STALE_SEC = 25.0
ROOM_EXPIRE_EMPTY_SEC = 180.0
REVIEW_ROOMS = {}


def _cleanup_review_rooms_locked():
    now = time.time()
    for rid in list(REVIEW_ROOMS.keys()):
        rm = REVIEW_ROOMS[rid]
        members = rm["members"]
        for cid in list(members.keys()):
            if now - members[cid]["last_seen"] > ROOM_MEMBER_STALE_SEC:
                del members[cid]
                rm["seq"] += 1
        if members:
            rm["last_active"] = now
        elif now - rm.get("last_active", now) > ROOM_EXPIRE_EMPTY_SEC:
            del REVIEW_ROOMS[rid]


def _room_members_snapshot(rm):
        return [
        {"client_id": m["client_id"], "user": m["user"], "is_host": m["client_id"] == rm["host_client_id"]}
        for m in rm["members"].values()
    ]


CLIENT_REVIEW_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>Jarvis Pipe — Client Review Room</title>
<style>
  * { box-sizing: border-box; }
  html, body { margin: 0; padding: 0; height: 100%; background: #12151b; color: #e2e8f0; font-family: 'Segoe UI', system-ui, sans-serif; overflow: hidden; }
  #login-screen { display: flex; align-items: center; justify-content: center; height: 100vh; background: radial-gradient(circle at top, #1b2434, #0f1218); }
  .login-card { width: 380px; background: #181c24; border: 1px solid #2d3442; border-radius: 10px; padding: 26px; box-shadow: 0 18px 40px rgba(0,0,0,0.6); }
  .login-card h2 { margin: 0 0 6px; color: #38bdf8; font-size: 19px; }
  .login-card p { margin: 0 0 16px; color: #94a3b8; font-size: 12.5px; }
  .field { margin-bottom: 12px; }
  .field label { display: block; font-size: 12px; color: #cbd5e1; margin-bottom: 4px; }
  .field input { width: 100%; background: #101318; color: #fff; border: 1px solid #334155; border-radius: 6px; padding: 9px 10px; font-size: 13px; outline: none; }
  .field input:focus { border-color: #38bdf8; }
  .btn-primary { width: 100%; background: #0284c7; color: #fff; border: none; border-radius: 6px; padding: 10px; font-size: 13.5px; font-weight: bold; cursor: pointer; margin-top: 4px; }
  .btn-primary:hover { background: #0369a1; }
  #login-err { color: #f87171; font-size: 12px; margin-top: 10px; min-height: 16px; }

  #review-app { display: none; flex-direction: column; height: 100vh; }
  .topbar { display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap; background: #181c24; border-bottom: 1px solid #2d3442; padding: 8px 14px; font-size: 12px; }
  .pill { background: #082f49; color: #38bdf8; border: 1px solid #0284c7; border-radius: 4px; padding: 3px 8px; font-weight: bold; font-family: Consolas, monospace; }
  .members { color: #4ade80; font-weight: 600; }
  .tool-btn { background: #2b303b; color: #e2e8f0; border: 1px solid #3b4252; border-radius: 4px; padding: 4px 10px; cursor: pointer; font-size: 12px; }
  .tool-btn:hover { background: #3b4252; }
  .tool-btn.active { background: #d7821b; color: #fff; border-color: #d7821b; }
  .btn-disc { background: #dc2626; color: #fff; border: none; border-radius: 4px; padding: 5px 11px; font-weight: bold; cursor: pointer; font-size: 12px; }
  .btn-disc:hover { background: #b91c1c; }

  #dl-bar-wrap { display: none; background: #161b24; border-bottom: 1px solid #2d3442; padding: 6px 14px; }
  #dl-status { font-size: 11.5px; color: #38bdf8; margin-bottom: 4px; }
  #dl-track { width: 100%; height: 6px; background: #262b35; border-radius: 3px; overflow: hidden; }
  #dl-fill { height: 100%; width: 0%; background: linear-gradient(90deg, #0284c7, #4ade80); transition: width 0.1s; }

  #viewport { position: relative; flex: 1; background: #0d0f13; overflow: hidden; display: flex; align-items: center; justify-content: center; }
  #zoom-wrap { position: relative; width: 100%; height: 100%; display: flex; align-items: center; justify-content: center; transform-origin: center; }
  .media-grid { display: grid !important; width: 100%; height: 100%; gap: 4px; padding: 4px; }
  .media-grid-2 { grid-template-columns: 1fr 1fr; grid-template-rows: 1fr; }
  .media-grid-3, .media-grid-4 { grid-template-columns: 1fr 1fr; grid-template-rows: 1fr 1fr; }
  .media-grid-5, .media-grid-6 { grid-template-columns: 1fr 1fr 1fr; grid-template-rows: 1fr 1fr; }
  .media-layer { position: absolute; width: 100%; height: 100%; display: none; align-items: center; justify-content: center; pointer-events: none; }
  .media-grid .media-layer { position: relative !important; width: 100% !important; height: 100% !important; border: 1px solid #2d3340; background: #0d0f13; overflow: hidden; }
  .media-layer img, .media-layer video { max-width: 100%; max-height: 100%; object-fit: contain; }
  .tile-badge { position: absolute; top: 6px; left: 8px; background: rgba(0,0,0,0.75); color: #f8fafc; font-size: 11px; font-weight: bold; padding: 2px 7px; border-radius: 4px; z-index: 15; }
  .wipe-line { position: absolute; width: 2px; height: 100%; background: #ef4444; left: 50%; z-index: 90; display: none; pointer-events: none; }
  #anno-canvas { position: absolute; top: 0; left: 0; width: 100%; height: 100%; z-index: 50; pointer-events: none; cursor: crosshair; }
  .drawing-active #anno-canvas { pointer-events: auto; }
  #hud { position: absolute; left: 14px; bottom: 14px; z-index: 65; background: rgba(15,18,24,0.85); border: 1px solid #334155; border-radius: 6px; padding: 6px 11px; font-size: 11.5px; display: none; pointer-events: none; }
  #conn-health-hud { position: absolute; top: 12px; right: 12px; z-index: 75; background: rgba(15,18,24,0.88); border: 1px solid #334155; border-radius: 6px; padding: 7px 10px; font-size: 11.5px; color: #e2e8f0; min-width: 175px; backdrop-filter: blur(4px); box-shadow: 0 4px 14px rgba(0,0,0,0.45); }
  .health-head { display: flex; justify-content: space-between; align-items: center; gap: 8px; font-weight: bold; margin-bottom: 3px; }
  .health-close { background: transparent; border: none; color: #94a3b8; cursor: pointer; font-size: 12px; padding: 0 2px; }
  .health-close:hover { color: #fff; }
  .health-row { display: flex; justify-content: space-between; gap: 10px; color: #cbd5e1; font-size: 11px; font-family: Consolas, monospace; }

  .playbar { display: flex; align-items: center; gap: 12px; background: #181c24; border-top: 1px solid #2d3442; padding: 8px 14px; }
  #timeline { flex: 1; cursor: pointer; }
  #counter { font-family: monospace; font-size: 12.5px; color: #cbd5e1; min-width: 85px; text-align: right; }
</style>
</head>
<body>
<div id="login-screen">
  <div class="login-card">
    <h2>🎬 Jarvis Pipe — Client Review</h2>
    <p>Sign in with your Shot Tracking username &amp; password to join Room <b id="login-room-lbl"></b>.</p>
    <div class="field"><label>Username</label><input id="u-inp" autocomplete="username" placeholder="Enter username..." /></div>
    <div class="field"><label>Password / PIN</label><input id="p-inp" type="password" autocomplete="current-password" placeholder="Enter password..." /></div>
    <button class="btn-primary" onclick="doClientLogin()">Sign In &amp; Join Review</button>
    <div id="login-err"></div>
  </div>
</div>

<div id="review-app">
  <div class="topbar">
    <div style="display:flex; align-items:center; gap:8px; flex-wrap:wrap;">
      <span class="pill" id="room-pill">RV-000000</span>
      <span id="shot-title" style="font-weight:bold; color:#f8fafc;">Waiting for host...</span>
      <span class="members" id="members-lbl">👥 1/5</span>
    </div>
    <div style="display:flex; align-items:center; gap:6px; flex-wrap:wrap;">
      <span style="color:#94a3b8;">Draw:</span>
      <button class="tool-btn" id="btn-draw" onclick="setDrawMode(drawMode==='draw'?'none':'draw')">✎</button>
      <button class="tool-btn" id="btn-arrow" onclick="setDrawMode(drawMode==='arrow'?'none':'arrow')">↗</button>
      <input type="color" id="anno-color" value="#ff0000" style="width:24px;height:24px;border:none;background:transparent;cursor:pointer;" />
      <button class="tool-btn" onclick="clearAnnotations(false)">🗑</button>
      <button class="tool-btn" id="btn-reset-view" onclick="resetClientView()" title="Reset Zoom &amp; Pan (Scroll to Zoom, Middle-Click Drag to Pan)">🔍 100%</button>
      <span id="cache-badge" style="color:#94a3b8; font-size:11px;">RAM Cache: 0 items</span>
      <button class="tool-btn active" id="btn-health-hud" onclick="toggleHealthHud()" title="Show / Hide Connection Health">📶 Health</button>
      <button class="btn-disc" onclick="disconnectClient()">Disconnect</button>
    </div>
  </div>

  <div id="dl-bar-wrap">
    <div id="dl-status">Downloading shot media...</div>
    <div id="dl-track"><div id="dl-fill"></div></div>
  </div>

  <div id="viewport">
    <div id="zoom-wrap">
      <div id="media-0" class="media-layer"></div>
      <div id="media-1" class="media-layer"></div>
      <div id="media-2" class="media-layer"></div>
      <div id="media-3" class="media-layer"></div>
      <div id="media-4" class="media-layer"></div>
      <div id="media-5" class="media-layer"></div>
      <div class="wipe-line" id="wipe-line"></div>
      <canvas id="anno-canvas"></canvas>
    </div>
    <div id="hud"></div>
    <div id="conn-health-hud">
      <div class="health-head">
        <span id="health-status-lbl" style="color:#4ade80;">🟢 Connected</span>
        <button class="health-close" onclick="toggleHealthHud()" title="Hide Health Overlay">✕</button>
      </div>
      <div class="health-row"><span>Relay Ping:</span><span id="health-ping">-- ms</span></div>
      <div class="health-row"><span>Room:</span><span id="health-room">--</span></div>
      <div class="health-row"><span>Playback:</span><span id="health-fps">24 fps</span></div>
    </div>
  </div>

  <div class="playbar">
    <button class="tool-btn" id="play-btn" onclick="toggleLocalPlay()">▶</button>
    <input id="timeline" type="range" min="0" max="0" value="0" oninput="onClientScrub(this.value)" />
    <span id="counter">0 / 0</span>
  </div>
</div>

<script>
const roomId = (location.pathname.split('/').filter(Boolean).pop() || new URLSearchParams(location.search).get('room') || '').toUpperCase();
document.getElementById('login-room-lbl').textContent = roomId;

let clientId = '', clientUser = '', lastSeq = -1, pollAbort = false;
let currentState = null, activeItems = [], cutSegments = [], maxFrames = 0, curFrame = 0;
let isPlaying = false, playTimer = null, fps = 24, playDir = 1, playMode = 'loop', compareMode = 'single';
let scale = 1, panX = 0, panY = 0, isPanning = false, startPanX = 0, startPanY = 0;
let drawMode = 'none', isDrawing = false, startX = 0, startY = 0, lastX = 0, lastY = 0;
let lastStrokeCount = 0, lastStateSig = '', applyingRemote = false;
let storedStrokes = [], viewPushTimer = null, pendingRemotePanNorm = null;

// In-memory ONLY blob + pre-decoded Image cache (wiped automatically on disconnect or tab/browser close)
const blobCache = new Map();
const decodedImgCache = new Map();
const createdObjectUrls = [];

function wipeClientCache() {
  for (const url of createdObjectUrls) {
    try { URL.revokeObjectURL(url); } catch (e) {}
  }
  createdObjectUrls.length = 0;
  blobCache.clear();
  decodedImgCache.clear();
}

window.addEventListener('beforeunload', () => {
  wipeClientCache();
  if (roomId && clientId && navigator.sendBeacon) {
    navigator.sendBeacon('/relay/review/leave', JSON.stringify({ room_id: roomId, client_id: clientId }));
  }
});

async function doClientLogin() {
  const u = document.getElementById('u-inp').value.trim();
  const p = document.getElementById('p-inp').value;
  const errEl = document.getElementById('login-err');
  errEl.textContent = '';
  try {
    const r = await fetch('/relay/review/client_login', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ room_id: roomId, username: u, password: p })
    });
    const res = await r.json();
    if (!res.ok) { errEl.textContent = res.error || 'Login failed.'; return; }
    clientId = res.client_id;
    clientUser = res.user;
    lastSeq = res.seq || 0;
    document.getElementById('login-screen').style.display = 'none';
    document.getElementById('review-app').style.display = 'flex';
    document.getElementById('room-pill').textContent = roomId;
    updateMembers(res.members || []);
    resizeCanvas();
    if (res.state) await applyRemoteState(res.state);
    if (Array.isArray(res.strokes)) applyRemoteStrokes(res.strokes);
    pollLoop();
  } catch (e) {
    errEl.textContent = 'Connection error: ' + e;
  }
}

document.getElementById('p-inp').addEventListener('keydown', (e) => { if (e.key === 'Enter') doClientLogin(); });

function disconnectClient() {
  pollAbort = true;
  if (playTimer) clearInterval(playTimer);
  const rid = roomId, cid = clientId;
  clientId = '';
  wipeClientCache();
  fetch('/relay/review/leave', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ room_id: rid, client_id: cid })
  }).catch(() => {});
  document.getElementById('review-app').style.display = 'none';
  document.getElementById('login-screen').style.display = 'flex';
  document.getElementById('login-err').textContent = 'Disconnected. Local session cache cleared.';
}

function updateMembers(members) {
  const names = (members || []).map(m => m.is_host ? `${m.user} (Host)` : m.user).join(', ');
  document.getElementById('members-lbl').textContent = `👥 ${(members || []).length}/5${names ? ': ' + names : ''}`;
}

async function fetchMediaBlobUrl(relPath, isImage = false) {
  if (blobCache.has(relPath)) return blobCache.get(relPath);
  const url = `/relay/review/media?room_id=${encodeURIComponent(roomId)}&client_id=${encodeURIComponent(clientId)}&path=${encodeURIComponent(relPath)}`;
  const resp = await fetch(url, { cache: 'no-store' });
  if (!resp.ok) throw new Error('Failed to download ' + relPath);
  const blob = await resp.blob();
  const objUrl = URL.createObjectURL(blob);
  createdObjectUrls.push(objUrl);
  blobCache.set(relPath, objUrl);
  if (isImage) {
    const im = new Image();
    im.src = objUrl;
    try { await im.decode(); } catch (e) {}
    decodedImgCache.set(relPath, im);
  }
  document.getElementById('cache-badge').textContent = `RAM Cache: ${blobCache.size} files`;
  return objUrl;
}

async function ensureItemsDownloaded(items) {
  const wrap = document.getElementById('dl-bar-wrap');
  const fill = document.getElementById('dl-fill');
  const st = document.getElementById('dl-status');
  const tasks = [];
  for (const it of items) {
    if (it.type === 'video' && it.path && !blobCache.has(it.path)) tasks.push({ path: it.path, isImg: false });
    else if (it.type === 'sequence' && Array.isArray(it.frames)) {
      for (const fp of it.frames) if (!blobCache.has(fp)) tasks.push({ path: fp, isImg: true });
    }
  }
  if (tasks.length === 0) { wrap.style.display = 'none'; return; }
  wrap.style.display = 'block';
  let done = 0;
  const total = tasks.length;
  st.textContent = `Downloading review media (0 / ${total})...`;
  fill.style.width = '0%';

  const workers = Array.from({ length: Math.min(6, total) }, async () => {
    while (tasks.length > 0 && !pollAbort) {
      const t = tasks.shift();
      try { await fetchMediaBlobUrl(t.path, t.isImg); } catch (e) {}
      done++;
      const pct = Math.round((done / total) * 100);
      fill.style.width = pct + '%';
      st.textContent = `Downloading review media (${done} / ${total} • ${pct}%)...`;
    }
  });
  await Promise.all(workers);
  st.textContent = '✓ Media ready in session RAM cache';
  setTimeout(() => { wrap.style.display = 'none'; }, 1000);
}

async function applyRemoteState(st) {
  if (!st || st.updated_by === clientId) return;
  applyingRemote = true;
  try {
    currentState = st;
    const items = Array.isArray(st.items) ? st.items : [];
    const sig = JSON.stringify({ isCut: !!st.isCutMode, cmp: st.compareMode, keys: items.map(x => `${x.seq}/${x.shot}:${x.key}`) });
    if (sig !== lastStateSig && items.length > 0) {
      lastStateSig = sig;
      activeItems = items;
      document.getElementById('shot-title').textContent = `${st.seq || ''} / ${st.shot || ''} ${st.isCutMode ? '(Cut)' : ''}`;
      await ensureItemsDownloaded(items);
      await buildClientViewport(items, !!st.isCutMode, st.compareMode || 'single');
    }
    if (typeof st.currentFps === 'number' && st.currentFps > 0) fps = st.currentFps;
    if (st.playMode) playMode = st.playMode;
    if (typeof st.playDirection === 'number') playDir = st.playDirection;
    if (typeof st.wipePercent === 'number' && compareMode === 'wipe') {
      document.getElementById('media-1').style.clipPath = `inset(0 0 0 ${st.wipePercent}%)`;
      document.getElementById('wipe-line').style.left = `${st.wipePercent}%`;
    }
    if (typeof st.scale === 'number') {
      scale = st.scale;
      const mr = getMediaContentRect();
      if (typeof st.panXNorm === 'number' && typeof st.panYNorm === 'number') {
        pendingRemotePanNorm = { x: st.panXNorm, y: st.panYNorm };
        panX = st.panXNorm * (mr.w || 1);
        panY = st.panYNorm * (mr.h || 1);
      } else {
        pendingRemotePanNorm = null;
        panX = st.panX || 0;
        panY = st.panY || 0;
      }
      applyClientTransform(false);
    }
    if (typeof st.currentFrameIndex === 'number' && maxFrames > 0) {
      const driftLimit = st.isPlaying ? Math.max(15, fps * 0.75) : 0;
      if (Math.abs(curFrame - st.currentFrameIndex) > driftLimit) {
        renderFrame(Math.min(st.currentFrameIndex, maxFrames - 1));
      }
    }
    if (st.isPlaying && !isPlaying && maxFrames > 1) startPlay();
    else if (!st.isPlaying && isPlaying) stopPlay();
  } finally {
    applyingRemote = false;
  }
}

async function buildClientViewport(items, isCut, cmpMode) {
  stopPlay();
  compareMode = cmpMode;
  const zw = document.getElementById('zoom-wrap');
  zw.className = '';
  document.getElementById('wipe-line').style.display = 'none';
  for (let i = 0; i < 6; i++) {
    const l = document.getElementById(`media-${i}`);
    l.style.display = 'none'; l.style.clipPath = 'none'; l.innerHTML = '';
  }

  cutSegments = [];
  lastCutSegRef = null;
  lastRenderedFrame = -1;
  if (isCut) {
    const l0 = document.getElementById('media-0');
    l0.style.display = 'flex';
    const cnv = document.createElement('canvas');
    cnv.id = 'cut-img'; cnv.style.cssText = 'width:100%;height:100%;display:none;';
    l0.appendChild(cnv);
    let cursor = 0;
    for (const it of items) {
      let vidEl = null, len = 1;
      if (it.type === 'video' && it.path) {
        vidEl = document.createElement('video');
        vidEl.src = blobCache.get(it.path) || '';
        vidEl.muted = true; vidEl.style.display = 'none';
        l0.appendChild(vidEl);
        await new Promise(res => { vidEl.addEventListener('loadedmetadata', res, { once: true }); setTimeout(res, 1500); });
        len = (vidEl.duration) ? Math.max(1, Math.floor(vidEl.duration * fps)) : 100;
      } else if (it.type === 'sequence' && Array.isArray(it.frames)) {
        len = Math.max(1, it.frames.length);
      }
      cutSegments.push({ item: it, vidEl, start: cursor, end: cursor + len - 1, len });
      cursor += len;
    }
    maxFrames = cursor;
  } else {
    const count = (cmpMode === 'side' && items.length >= 2) ? Math.min(6, items.length) : (cmpMode === 'wipe' && items.length >= 2 ? 2 : 1);
    if (cmpMode === 'side' && count >= 2) zw.classList.add('media-grid', `media-grid-${count}`);
    if (cmpMode === 'wipe' && count >= 2) document.getElementById('wipe-line').style.display = 'block';
    let maxLen = 0;
    for (let i = 0; i < count; i++) {
      const it = items[i], l = document.getElementById(`media-${i}`);
      l.style.display = 'flex';
      if (cmpMode === 'side' && count >= 2) {
        const b = document.createElement('div'); b.className = 'tile-badge'; b.textContent = it.name || ''; l.appendChild(b);
      }
      if (it.type === 'video' && it.path) {
        const v = document.createElement('video'); v.src = blobCache.get(it.path) || ''; v.muted = true; l.appendChild(v);
        await new Promise(res => { v.addEventListener('loadedmetadata', res, { once: true }); setTimeout(res, 1500); });
        maxLen = Math.max(maxLen, v.duration ? Math.floor(v.duration * fps) : 100);
      } else if (it.type === 'sequence' && Array.isArray(it.frames)) {
        const cnv = document.createElement('canvas');
        cnv.style.cssText = 'width:100%;height:100%;display:block;';
        l.appendChild(cnv);
        maxLen = Math.max(maxLen, it.frames.length);
      }
    }
    maxFrames = maxLen;
  }

  document.getElementById('timeline').max = Math.max(0, maxFrames - 1);
  const hud = document.getElementById('hud');
  if (items[0]) {
    hud.innerHTML = `<b>${items[0].name || ''}</b><br>👤 ${items[0].creator || 'artist'} (${items[0].creator_designation || 'Artist'}) ${items[0].created_at ? '• 🕒 ' + items[0].created_at : ''}`;
    hud.style.display = 'block';
  }
  renderFrame(0);
  redrawAllStrokes();
}

function drawAspectFitCanvas(cnv, img) {
  if (!cnv || !img || !img.naturalWidth) return;
  const prevNatW = Number(cnv.dataset.natW || 0);
  const prevNatH = Number(cnv.dataset.natH || 0);
  cnv.dataset.natW = String(img.naturalWidth);
  cnv.dataset.natH = String(img.naturalHeight);
  const cw = cnv.clientWidth || cnv.parentElement.clientWidth || 640;
  const ch = cnv.clientHeight || cnv.parentElement.clientHeight || 360;
  if (cnv.width !== cw || cnv.height !== ch) { cnv.width = cw; cnv.height = ch; }
  const c2 = cnv.getContext('2d');
  c2.fillStyle = '#0d0f13';
  c2.fillRect(0, 0, cw, ch);
  const ratio = Math.min(cw / img.naturalWidth, ch / img.naturalHeight);
  const dw = img.naturalWidth * ratio, dh = img.naturalHeight * ratio;
  c2.drawImage(img, (cw - dw) / 2, (ch - dh) / 2, dw, dh);
  if (prevNatW !== img.naturalWidth || prevNatH !== img.naturalHeight) {
    if (pendingRemotePanNorm) {
      const mr = getMediaContentRect();
      panX = pendingRemotePanNorm.x * (mr.w || 1);
      panY = pendingRemotePanNorm.y * (mr.h || 1);
      applyClientTransform(false);
    }
    redrawAllStrokes();
  }
}

let lastCutSegRef = null;
let lastRenderedFrame = -1;
function renderFrame(idx, fromPlayLoop = false) {
  const nextInt = Math.max(0, Math.min(Math.floor(idx), Math.max(0, maxFrames - 1)));
  if (fromPlayLoop && nextInt === lastRenderedFrame && isPlaying) {
    return;
  }
  curFrame = nextInt;
  lastRenderedFrame = nextInt;
  document.getElementById('timeline').value = curFrame;
  document.getElementById('counter').textContent = `${curFrame + 1} / ${maxFrames}`;

  if (cutSegments.length > 0) {
    const seg = cutSegments.find(s => curFrame >= s.start && curFrame <= s.end) || cutSegments[0];
    const localIdx = curFrame - seg.start;
    const cimg = document.getElementById('cut-img');
    if (lastCutSegRef !== seg) {
      lastCutSegRef = seg;
      cutSegments.forEach(s => {
        if (s.vidEl) {
          s.vidEl.style.display = (s === seg) ? 'block' : 'none';
          if (s !== seg && !s.vidEl.paused) s.vidEl.pause();
        }
      });
      if (cimg) cimg.style.display = (seg.item.type === 'sequence') ? 'block' : 'none';
      if (seg.vidEl && isPlaying && playDir > 0) {
        seg.vidEl.playbackRate = fps / 24;
        seg.vidEl.currentTime = localIdx / fps;
        seg.vidEl.play().catch(() => {});
      }
    }
    if (seg.item.type === 'sequence' && cimg) {
      const fp = seg.item.frames[Math.min(localIdx, seg.item.frames.length - 1)];
      if (decodedImgCache.has(fp)) drawAspectFitCanvas(cimg, decodedImgCache.get(fp));
      else if (blobCache.has(fp)) { const im = new Image(); im.onload = () => drawAspectFitCanvas(cimg, im); im.src = blobCache.get(fp); }
    } else if (seg.vidEl && (!isPlaying || playDir < 0 || (!fromPlayLoop && Math.abs(seg.vidEl.currentTime - (localIdx / fps)) > 0.75))) {
      seg.vidEl.currentTime = localIdx / fps;
    }
    return;
  }

  activeItems.slice(0, 6).forEach((it, i) => {
    const l = document.getElementById(`media-${i}`);
    if (!l || l.style.display === 'none') return;
    if (it.type === 'sequence' && Array.isArray(it.frames)) {
      const cnv = l.querySelector('canvas');
      const fp = it.frames[Math.min(curFrame, it.frames.length - 1)];
      if (cnv && decodedImgCache.has(fp)) drawAspectFitCanvas(cnv, decodedImgCache.get(fp));
    } else if (it.type === 'video') {
      const v = l.querySelector('video');
      if (v && (!isPlaying || playDir < 0 || (!fromPlayLoop && Math.abs(v.currentTime - (curFrame / fps)) > 0.75))) {
        v.currentTime = curFrame / fps;
      }
    }
  });
}

let rafId = null, lastTickMs = 0, frameAccum = 0;
function startPlay() {
  if (maxFrames <= 1) return;
  isPlaying = true;
  document.getElementById('play-btn').textContent = '⏸';
  if (rafId) cancelAnimationFrame(rafId);

  if (cutSegments.length > 0) {
    const seg = cutSegments.find(s => curFrame >= s.start && curFrame <= s.end) || cutSegments[0];
    if (seg && seg.vidEl && playDir > 0) {
      seg.vidEl.playbackRate = fps / 24;
      seg.vidEl.currentTime = (curFrame - seg.start) / fps;
      seg.vidEl.play().catch(() => {});
    }
  } else {
    document.querySelectorAll('#review-app .media-layer video').forEach(v => {
      if (v.parentElement && v.parentElement.style.display !== 'none' && playDir > 0) {
        v.playbackRate = fps / 24;
        v.currentTime = curFrame / fps;
        v.play().catch(() => {});
      }
    });
  }

  lastTickMs = performance.now();
  frameAccum = 0;
  const tick = (now) => {
    if (!isPlaying) return;
    const dt = Math.min(0.1, (now - lastTickMs) / 1000);
    lastTickMs = now;

    if (cutSegments.length > 0) {
      const seg = cutSegments.find(s => curFrame >= s.start && curFrame <= s.end) || cutSegments[0];
      if (seg && seg.vidEl && playDir > 0 && !seg.vidEl.paused) {
        let nxt = seg.start + Math.floor(seg.vidEl.currentTime * fps);
        if (seg.vidEl.ended || (seg.vidEl.duration > 0 && seg.vidEl.currentTime >= seg.vidEl.duration - 0.04)) nxt = seg.end + 1;
        if (nxt >= maxFrames) nxt = 0;
        renderFrame(nxt, true);
        rafId = requestAnimationFrame(tick);
        return;
      }
    } else {
      const v0 = document.querySelector('#media-0 video');
      if (v0 && playDir > 0 && !v0.paused) {
        let nxt = Math.floor(v0.currentTime * fps);
        if (v0.ended || nxt >= maxFrames) { v0.currentTime = 0; nxt = 0; v0.play().catch(() => {}); }
        renderFrame(nxt, true);
        rafId = requestAnimationFrame(tick);
        return;
      }
    }

    frameAccum += dt * fps;
    if (frameAccum >= 1) {
      const steps = Math.floor(frameAccum);
      frameAccum -= steps;
      let nxt = curFrame + steps * playDir;
      if (nxt >= maxFrames || nxt < 0) nxt = 0;
      renderFrame(nxt, true);
    }
    rafId = requestAnimationFrame(tick);
  };
  rafId = requestAnimationFrame(tick);
}

function stopPlay() {
  isPlaying = false;
  document.getElementById('play-btn').textContent = '▶';
  if (rafId) { cancelAnimationFrame(rafId); rafId = null; }
  if (playTimer) { clearInterval(playTimer); playTimer = null; }
  document.querySelectorAll('#review-app .media-layer video').forEach(v => v.pause());
}
function toggleLocalPlay() {
  if (isPlaying) stopPlay(); else startPlay();
  pushState({ isPlaying });
}
function onClientScrub(val) {
  stopPlay(); renderFrame(Number(val));
  pushState({ currentFrameIndex: curFrame, isPlaying: false });
}

function pushState(patch) {
  if (!roomId || !clientId || applyingRemote) return;
  const st = Object.assign({}, currentState || {}, patch, { updated_by: clientId });
  fetch('/relay/review/push', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ room_id: roomId, client_id: clientId, user: clientUser, state: st })
  }).catch(() => {});
}

// Zoom, Pan & Two-Way View Sync
const viewportEl = document.getElementById('viewport');
const zoomWrapEl = document.getElementById('zoom-wrap');

function getMediaContentRect() {
  const cw = canvas.width || zoomWrapEl.clientWidth || window.innerWidth || 1;
  const ch = canvas.height || zoomWrapEl.clientHeight || window.innerHeight || 1;
  if (compareMode === 'side' && activeItems && activeItems.length > 1) {
    return { x: 0, y: 0, w: cw, h: ch };
  }
  const l0 = document.getElementById('media-0');
  if (l0) {
    let natW = 0, natH = 0;
    const vids = l0.querySelectorAll('video');
    for (const v of vids) {
      if (v.style.display !== 'none' && v.videoWidth > 0 && v.videoHeight > 0) {
        natW = v.videoWidth; natH = v.videoHeight; break;
      }
    }
    if (!natW) {
      const cnvs = l0.querySelectorAll('canvas');
      for (const c of cnvs) {
        const nw = Number(c.dataset.natW || 0), nh = Number(c.dataset.natH || 0);
        if (c.style.display !== 'none' && nw > 0 && nh > 0) {
          natW = nw; natH = nh; break;
        }
      }
    }
    if (!natW) {
      const imgs = l0.querySelectorAll('img');
      for (const im of imgs) {
        if (im.style.display !== 'none' && im.naturalWidth > 0 && im.naturalHeight > 0) {
          natW = im.naturalWidth; natH = im.naturalHeight; break;
        }
      }
    }
    if (natW > 0 && natH > 0) {
      const ratio = Math.min(cw / natW, ch / natH);
      const dw = natW * ratio;
      const dh = natH * ratio;
      return { x: (cw - dw) / 2, y: (ch - dh) / 2, w: dw, h: dh };
    }
  }
  return { x: 0, y: 0, w: cw, h: ch };
}

function updateZoomButtonLabel() {
  const btn = document.getElementById('btn-reset-view');
  if (btn) btn.textContent = `🔍 ${Math.round(scale * 100)}%`;
}

function pushViewPatch() {
  if (!roomId || !clientId || applyingRemote) return;
  const mr = getMediaContentRect();
  const patch = {
    scale,
    panX,
    panY,
    panXNorm: panX / (mr.w || 1),
    panYNorm: panY / (mr.h || 1)
  };
  if (currentState) Object.assign(currentState, patch);
  fetch('/relay/review/push', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ room_id: roomId, client_id: clientId, user: clientUser, state_patch: patch })
  }).then(r => r.json()).then(res => {
    if (res && res.seq && res.seq > lastSeq) lastSeq = res.seq;
  }).catch(() => {});
}

function scheduleClientViewPush(immediate = false) {
  if (!roomId || !clientId || applyingRemote) return;
  if (immediate) {
    if (viewPushTimer) { clearTimeout(viewPushTimer); viewPushTimer = null; }
    pushViewPatch();
    return;
  }
  if (viewPushTimer) clearTimeout(viewPushTimer);
  viewPushTimer = setTimeout(() => {
    viewPushTimer = null;
    pushViewPatch();
  }, 45);
}

function applyClientTransform(shouldPush = true) {
  zoomWrapEl.style.transform = `translate(${panX}px, ${panY}px) scale(${scale})`;
  updateZoomButtonLabel();
  if (shouldPush) {
    pendingRemotePanNorm = null;
    scheduleClientViewPush(false);
  }
}

function resetClientView() {
  scale = 1; panX = 0; panY = 0;
  pendingRemotePanNorm = null;
  applyClientTransform(true);
  scheduleClientViewPush(true);
}

viewportEl.addEventListener('wheel', (e) => {
  e.preventDefault();
  scale += e.deltaY * -0.002;
  scale = Math.min(Math.max(0.1, scale), 15);
  applyClientTransform(true);
}, { passive: false });

viewportEl.addEventListener('auxclick', (e) => {
  if (e.button === 1) e.preventDefault();
});

viewportEl.addEventListener('mousedown', (e) => {
  if (e.button === 1 || (e.button === 0 && e.altKey)) {
    e.preventDefault();
    isPanning = true;
    startPanX = e.clientX - panX;
    startPanY = e.clientY - panY;
    viewportEl.style.cursor = 'grabbing';
  }
});

window.addEventListener('mousemove', (e) => {
  if (!isPanning) return;
  panX = e.clientX - startPanX;
  panY = e.clientY - startPanY;
  applyClientTransform(true);
});

window.addEventListener('mouseup', () => {
  if (isPanning) {
    isPanning = false;
    viewportEl.style.cursor = 'default';
    scheduleClientViewPush(true);
  }
});

// Drawing & Annotations
const canvas = document.getElementById('anno-canvas');
const ctx = canvas.getContext('2d');
function resizeCanvas() {
  const zw = document.getElementById('zoom-wrap');
  canvas.width = zw.clientWidth || window.innerWidth;
  canvas.height = zw.clientHeight || window.innerHeight;
  if (maxFrames > 0) renderFrame(curFrame, false);
  redrawAllStrokes();
}
window.addEventListener('resize', resizeCanvas);

function setDrawMode(m) {
  drawMode = m;
  document.getElementById('btn-draw').classList.toggle('active', m === 'draw');
  document.getElementById('btn-arrow').classList.toggle('active', m === 'arrow');
  document.getElementById('viewport').classList.toggle('drawing-active', m !== 'none');
}
function redrawAllStrokes() {
  ctx.clearRect(0, 0, canvas.width, canvas.height);
  for (const st of storedStrokes) drawStrokeObj(st);
}
function clearAnnotations(fromRemote) {
  storedStrokes = [];
  ctx.clearRect(0, 0, canvas.width, canvas.height);
  if (!fromRemote && clientId) {
    fetch('/relay/review/push', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ room_id: roomId, client_id: clientId, user: clientUser, clear_strokes: true }) }).catch(() => {});
  }
}
function drawStrokeObj(st) {
  if (!st || !Array.isArray(st.points) || !st.points.length) return;
  const mr = getMediaContentRect();
  const ox = mr.x, oy = mr.y, w = mr.w || 1, h = mr.h || 1;
  const sw = Number(st.width) || 3;
  ctx.lineWidth = sw; ctx.strokeStyle = st.color || '#ff0000'; ctx.lineCap = 'round';
  if (st.type === 'arrow' && st.points.length >= 2) {
    const p0 = st.points[0], p1 = st.points[st.points.length - 1];
    const sx = ox + p0[0]*w, sy = oy + p0[1]*h, ex = ox + p1[0]*w, ey = oy + p1[1]*h, hl = Math.max(12, sw * 4.5), ang = Math.atan2(ey-sy, ex-sx);
    ctx.beginPath(); ctx.moveTo(sx,sy); ctx.lineTo(ex,ey);
    ctx.lineTo(ex-hl*Math.cos(ang-Math.PI/6), ey-hl*Math.sin(ang-Math.PI/6));
    ctx.moveTo(ex,ey); ctx.lineTo(ex-hl*Math.cos(ang+Math.PI/6), ey-hl*Math.sin(ang+Math.PI/6));
    ctx.stroke();
  } else {
    ctx.beginPath();
    st.points.forEach((pt, idx) => {
      const px = ox + pt[0]*w, py = oy + pt[1]*h;
      if (idx === 0) ctx.moveTo(px, py); else ctx.lineTo(px, py);
    });
    ctx.stroke();
  }
}
function applyRemoteStrokes(strokes) {
  if (!Array.isArray(strokes)) return;
  storedStrokes = strokes.slice();
  lastStrokeCount = strokes.length;
  redrawAllStrokes();
}
let livePts = [];
let lastLivePushAt = 0;
canvas.addEventListener('mousedown', (e) => {
  if (drawMode === 'none' || e.button === 1 || e.altKey) return;
  isDrawing = true;
  const r = canvas.getBoundingClientRect();
  startX = (e.clientX - r.left) / scale; startY = (e.clientY - r.top) / scale;
  lastX = startX; lastY = startY;
  const mr = getMediaContentRect();
  livePts = [[(startX - mr.x) / (mr.w||1), (startY - mr.y) / (mr.h||1)]];
});
canvas.addEventListener('mousemove', (e) => {
  if (!isDrawing || drawMode !== 'draw') return;
  const r = canvas.getBoundingClientRect();
  const x = (e.clientX - r.left) / scale, y = (e.clientY - r.top) / scale;
  const col = document.getElementById('anno-color').value;
  ctx.lineWidth = 3; ctx.strokeStyle = col; ctx.lineCap = 'round';
  ctx.beginPath(); ctx.moveTo(lastX, lastY); ctx.lineTo(x, y); ctx.stroke();
  lastX = x; lastY = y;
  const mr = getMediaContentRect();
  livePts.push([(x - mr.x) / (mr.w||1), (y - mr.y) / (mr.h||1)]);
  const now = Date.now();
  if (clientId && now - lastLivePushAt > 90 && livePts.length >= 2) {
    lastLivePushAt = now;
    const chunk = { type: 'draw', color: col, points: livePts.slice() };
    storedStrokes.push(chunk);
    fetch('/relay/review/push', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ room_id: roomId, client_id: clientId, user: clientUser, stroke: chunk }) }).catch(() => {});
    livePts = [livePts[livePts.length - 1]];
  }
});
canvas.addEventListener('mouseup', (e) => {
  if (!isDrawing) return;
  isDrawing = false;
  const r = canvas.getBoundingClientRect();
  const x = (e.clientX - r.left) / scale, y = (e.clientY - r.top) / scale;
  const col = document.getElementById('anno-color').value;
  const mr = getMediaContentRect();
  if (drawMode === 'arrow') {
    const st = { type: 'arrow', color: col, points: [[(startX - mr.x)/(mr.w||1), (startY - mr.y)/(mr.h||1)], [(x - mr.x)/(mr.w||1), (y - mr.y)/(mr.h||1)]] };
    drawStrokeObj(st);
    storedStrokes.push(st);
    fetch('/relay/review/push', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ room_id: roomId, client_id: clientId, user: clientUser, stroke: st }) }).catch(() => {});
  } else if (drawMode === 'draw' && livePts.length >= 2) {
    const st = { type: 'draw', color: col, points: livePts.slice() };
    storedStrokes.push(st);
    fetch('/relay/review/push', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ room_id: roomId, client_id: clientId, user: clientUser, stroke: st }) }).catch(() => {});
  }
  livePts = [];
});

function toggleHealthHud() {
  const hud = document.getElementById('conn-health-hud');
  const btn = document.getElementById('btn-health-hud');
  if (!hud) return;
  const hidden = hud.style.display === 'none';
  hud.style.display = hidden ? 'block' : 'none';
  if (btn) btn.classList.toggle('active', hidden);
}

function updateHealthHud(online, pingMs, memberCount) {
  const st = document.getElementById('health-status-lbl');
  const pg = document.getElementById('health-ping');
  const rm = document.getElementById('health-room');
  const fp = document.getElementById('health-fps');
  if (st) {
    st.textContent = online ? '🟢 Connected' : '🔴 Reconnecting';
    st.style.color = online ? '#4ade80' : '#f87171';
  }
  if (pg && typeof pingMs === 'number') pg.textContent = `${pingMs} ms`;
  if (rm) rm.textContent = `${roomId} (${memberCount}/5)`;
  if (fp) fp.textContent = `${fps} fps`;
}

async function pollLoop() {
  while (clientId && !pollAbort) {
    const t0 = performance.now();
    try {
      const r = await fetch(`/relay/review/poll?room_id=${encodeURIComponent(roomId)}&client_id=${encodeURIComponent(clientId)}&since=${lastSeq}&user=${encodeURIComponent(clientUser)}`);
      const rtt = Math.round(performance.now() - t0);
      const res = await r.json();
      if (!clientId || pollAbort) break;
      if (!res.ok) { if (r.status === 404) { disconnectClient(); break; } }
      else {
        if (res.seq > lastSeq) lastSeq = res.seq;
        const mems = res.members || [];
        updateMembers(mems);
        updateHealthHud(true, rtt, mems.length);
        if (res.state) await applyRemoteState(res.state);
        if (Array.isArray(res.strokes)) applyRemoteStrokes(res.strokes);
      }
    } catch (e) {
      updateHealthHud(false, null, 0);
      await new Promise(r => setTimeout(r, 800));
    }
  }
}
</script>
</body>
</html>"""


def make_namespace(studio_id, project):
    st = (studio_id or "default").strip().lower()
    pr = (project or "").strip().lower()
    return f"{st}::{pr}"


def cleanup_stale_nodes():
    now = time.time()
    with LOCK:
        for ns in list(NODES.keys()):
            for nkey in list(NODES[ns].keys()):
                if now - NODES[ns][nkey]["last_seen"] > NODE_STALE_SEC:
                    del NODES[ns][nkey]
            if not NODES[ns]:
                del NODES[ns]


def get_or_register_node(studio_id, project, admin_user, hostname, role="admin"):
    ns = make_namespace(studio_id, project)
    nkey = f"{role.strip().lower()}:{admin_user.strip().lower()}@{hostname.strip()}"
    with LOCK:
        ns_map = NODES.setdefault(ns, {})
        entry = ns_map.get(nkey)
        if not entry:
            entry = {
                "admin_key": nkey,
                "studio_id": (studio_id or "default").strip().lower(),
                "project": project.strip(),
                "role": role.strip().lower(),
                "admin_user": admin_user.strip(),
                "hostname": hostname.strip(),
                "last_seen": time.time(),
                "queue": queue.Queue(maxsize=256),
            }
            ns_map[nkey] = entry
        else:
            entry["last_seen"] = time.time()
        return entry


class JarvisRelayHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):
        pass

    def _send_bytes(self, code, body, content_type="application/json", extra_headers=None):
        try:
            self.send_response(code)
            if code != 204:
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "keep-alive")
            if extra_headers:
                for k, v in extra_headers.items():
                    if v is not None and v != "":
                        self.send_header(k, str(v))
            self.end_headers()
            if code != 204 and body:
                self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def _send_json(self, obj, code=200):
        self._send_bytes(code, json.dumps(obj).encode("utf-8"), "application/json")

    def _read_body(self):
        try:
            n = int(self.headers.get("Content-Length", "0") or "0")
            return self.rfile.read(n) if n > 0 else b""
        except (BrokenPipeError, ConnectionResetError, OSError):
            return b""

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        # 1. Health check for Render
        if path in ("/", "/health"):
            cleanup_stale_nodes()
            with LOCK:
                total_nodes = sum(len(v) for v in NODES.values())
                studios = len({ns.split("::", 1)[0] for ns in NODES.keys()})
            self._send_json({
                "ok": True,
                "service": "jarvis_relay",
                "online_admins": total_nodes,
                "online_studios": studios,
            })
            return

        # 2. List online Admins (or Render Managers) for a studio + project
        if path == "/relay/admins":
            cleanup_stale_nodes()
            studio_id = (qs.get("studio_id", [self.headers.get("X-Studio-Id") or "default"])[0] or "default").strip()
            project = (qs.get("project", [""])[0] or "").strip()
            role_filter = (qs.get("role", ["admin"])[0] or "admin").strip().lower()
            ns = make_namespace(studio_id, project)
            out = []
            with LOCK:
                for a in NODES.get(ns, {}).values():
                    if role_filter != "all" and a["role"] != role_filter:
                        continue
                    out.append({
                        "admin_key": a["admin_key"],
                        "admin_user": a["admin_user"],
                        "hostname": a["hostname"],
                        "project": a["project"],
                        "role": a["role"],
                        "online": True,
                        "source": "Cloud Relay",
                    })
            self._send_json({"ok": True, "admins": out})
            return

        # 3. Admin / Render Manager long-poll
        if path == "/relay/admin/poll":
            studio_id = (qs.get("studio_id", [self.headers.get("X-Studio-Id") or "default"])[0] or "default").strip()
            project = (qs.get("project", [""])[0] or "").strip()
            admin_user = (qs.get("admin_user", [""])[0] or "").strip()
            hostname = (qs.get("hostname", [""])[0] or "").strip()
            role = (qs.get("role", ["admin"])[0] or "admin").strip().lower()

            if not project or not admin_user or not hostname:
                self._send_json({"ok": False, "error": "Missing project, admin_user, or hostname"}, 400)
                return

            entry = get_or_register_node(studio_id, project, admin_user, hostname, role=role)
            try:
                job = entry["queue"].get(timeout=POLL_TIMEOUT)
            except queue.Empty:
                entry["last_seen"] = time.time()
                self._send_bytes(204, b"")
                return

            entry["last_seen"] = time.time()
            self._send_bytes(
                200,
                job["body"],
                job.get("content_type", "application/octet-stream"),
                extra_headers={
                    "X-Req-Id": job["req_id"],
                    "X-Relay-Method": job["method"],
                    "X-Relay-Path": job["path"],
                    "X-Jarvis-User": job["jarvis_user"],
                    "X-Jarvis-Project": job["jarvis_project"],
                    "X-Jarvis-Machine": job["jarvis_machine"],
                    "X-Studio-Id": job["studio_id"],
                    "X-Client-IP": job["client_ip"],
                    "X-Compressed": job.get("compressed", ""),
                    "X-Accept-Compressed": job.get("accept_compressed", ""),
                },
            )
            return

        # 4. Serve Client Review Web App at /review/<ROOM_ID>
        if path == "/review" or path.startswith("/review/"):
            self._send_bytes(200, CLIENT_REVIEW_HTML.encode("utf-8"), "text/html; charset=utf-8")
            return

        # 5. Host web_viewer.py polls for client media requests in this room
        if path == "/relay/review/media_poll":
            room_id = (qs.get("room_id", [""])[0] or "").strip().upper()
            with LOCK:
                rm = REVIEW_ROOMS.get(room_id)
            if not rm:
                self._send_json({"ok": False, "error": "Room not found."}, 404)
                return
            try:
                job = rm["media_queue"].get(timeout=15.0)
            except queue.Empty:
                self._send_bytes(204, b"")
                return
            self._send_json({"ok": True, "req_id": job["req_id"], "path": job["path"]})
            return

        # 6. Client browser requests a frame/video over Relay (no disk caching)
        if path == "/relay/review/media":
            room_id = (qs.get("room_id", [""])[0] or "").strip().upper()
            rel_path = (qs.get("path", [""])[0] or "").strip()
            with LOCK:
                rm = REVIEW_ROOMS.get(room_id)
            if not rm:
                self._send_json({"ok": False, "error": "Room not found."}, 404)
                return
            req_id = uuid.uuid4().hex
            evt = threading.Event()
            slot = {"event": evt, "status": 504, "content_type": "application/octet-stream", "body": b""}
            with LOCK:
                rm["media_replies"][req_id] = slot
            try:
                rm["media_queue"].put({"req_id": req_id, "path": rel_path}, timeout=5.0)
            except queue.Full:
                with LOCK:
                    rm["media_replies"].pop(req_id, None)
                self._send_json({"ok": False, "error": "Host media queue busy."}, 503)
                return
            got = evt.wait(timeout=25.0)
            with LOCK:
                rm["media_replies"].pop(req_id, None)
            if not got:
                self._send_json({"ok": False, "error": "Host timed out serving media."}, 504)
                return
            self._send_bytes(
                slot["status"],
                slot["body"],
                slot["content_type"],
                extra_headers={"Pragma": "no-cache", "Expires": "0"},
            )
            return

        # 7. Poll live PipeReview collaborative room (long-poll with instant wakeup)
        if path == "/relay/review/poll":
            room_id = (qs.get("room_id", [""])[0] or "").strip().upper()
            client_id = (qs.get("client_id", [""])[0] or "").strip()
            user = (qs.get("user", ["artist"])[0] or "artist").strip()
            try:
                since = int(qs.get("since", ["-1"])[0] or "-1")
            except ValueError:
                since = -1

            with LOCK:
                _cleanup_review_rooms_locked()
                rm = REVIEW_ROOMS.get(room_id)
                if not rm:
                    self._send_json({"ok": False, "error": "Room not found or expired."}, 404)
                    return
                if client_id:
                    if client_id in rm["members"]:
                        rm["members"][client_id]["last_seen"] = time.time()
                    elif len(rm["members"]) < MAX_ROOM_MEMBERS:
                        rm["members"][client_id] = {"client_id": client_id, "user": user, "last_seen": time.time()}
                        rm["seq"] += 1
                        rm["cond"].notify_all()
                rm["last_active"] = time.time()
                if rm["seq"] <= since:
                    rm["cond"].wait(timeout=1.5)
                    if client_id and client_id in rm["members"]:
                        rm["members"][client_id]["last_seen"] = time.time()
                snap = {
                    "ok": True,
                    "room_id": room_id,
                    "seq": rm["seq"],
                    "state": rm["state"],
                    "strokes": rm["strokes"],
                    "members": _room_members_snapshot(rm),
                    "max_members": MAX_ROOM_MEMBERS,
                }
            self._send_json(snap)
            return

        self._send_json({"ok": False, "error": "Not found"}, 404)

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        # 1. Admin / Render Manager posts back the response
        if path == "/relay/admin/reply":
            req_id = (self.headers.get("X-Req-Id") or "").strip()
            status = int(self.headers.get("X-Reply-Status", "200") or "200")
            ctype = self.headers.get("X-Reply-Content-Type") or "application/octet-stream"
            compressed = (self.headers.get("X-Compressed") or "").strip()
            body = self._read_body()

            with LOCK:
                slot = PENDING_REPLIES.get(req_id)

            if not slot:
                self._send_json({"ok": False, "error": "Request expired or unknown"}, 404)
                return

            slot["status"] = status
            slot["content_type"] = ctype
            slot["compressed"] = compressed
            slot["body"] = body
            slot["event"].set()
            self._send_json({"ok": True})
            return

        # 2. Artist / Blade forwards any /sync/* or /render/* request through the Relay
        if path == "/relay/forward":
            cleanup_stale_nodes()
            studio_id = (self.headers.get("X-Studio-Id") or "default").strip()
            project = (self.headers.get("X-Jarvis-Project") or "").strip()
            target_admin = (self.headers.get("X-Relay-Target") or "").strip().lower()
            method = (self.headers.get("X-Relay-Method") or "GET").strip().upper()
            sync_path = (self.headers.get("X-Relay-Path") or "/sync/ping").strip()
            body = self._read_body()

            ns = make_namespace(studio_id, project)
            with LOCK:
                ns_map = NODES.get(ns, {})
                target_entry = None
                if target_admin and target_admin in ns_map:
                    target_entry = ns_map[target_admin]
                elif ns_map:
                    target_entry = next(iter(ns_map.values()))

            if not target_entry:
                self._send_json({"ok": False, "error": f"No online Admin found for project '{project}'."}, 503)
                return

            req_id = uuid.uuid4().hex
            evt = threading.Event()
            slot = {"event": evt, "status": 504, "content_type": "application/json", "compressed": "", "body": b""}

            with LOCK:
                PENDING_REPLIES[req_id] = slot

            client_ip = (self.headers.get("X-Forwarded-For") or self.client_address[0]).split(",")[0].strip()
            job = {
                "req_id": req_id,
                "method": method,
                "path": sync_path,
                "content_type": self.headers.get("Content-Type") or "application/octet-stream",
                "body": body,
                "jarvis_user": (self.headers.get("X-Jarvis-User") or "").strip(),
                "jarvis_project": project,
                "jarvis_machine": (self.headers.get("X-Jarvis-Machine") or client_ip).strip(),
                "studio_id": studio_id,
                "client_ip": client_ip,
                "compressed": (self.headers.get("X-Compressed") or "").strip(),
                "accept_compressed": (self.headers.get("X-Accept-Compressed") or "").strip(),
            }

            try:
                target_entry["queue"].put(job, timeout=5.0)
            except queue.Full:
                with LOCK:
                    PENDING_REPLIES.pop(req_id, None)
                self._send_json({"ok": False, "error": "Admin relay queue is busy. Try again."}, 503)
                return

            got_reply = evt.wait(timeout=REQUEST_TIMEOUT)
            with LOCK:
                PENDING_REPLIES.pop(req_id, None)

            if not got_reply:
                self._send_json({"ok": False, "error": "Admin machine timed out responding."}, 504)
                return

            self._send_bytes(
                slot["status"],
                slot["body"],
                slot["content_type"],
                extra_headers={"X-Compressed": slot.get("compressed", "")},
            )
            return

        # 3. Live PipeReview Room endpoints (Create / Join / Leave / Push)
        if path == "/relay/review/create":
            try:
                data = json.loads(self._read_body().decode("utf-8") or "{}")
            except Exception:
                data = {}
            user = (data.get("user") or "artist").strip()
            client_id = (data.get("client_id") or uuid.uuid4().hex[:10]).strip()
            with LOCK:
                _cleanup_review_rooms_locked()
                room_id = "RV-" + uuid.uuid4().hex[:6].upper()
                while room_id in REVIEW_ROOMS:
                    room_id = "RV-" + uuid.uuid4().hex[:6].upper()
                rm = {
                    "id": room_id,
                    "host_client_id": client_id,
                    "seq": 1,
                    "state": data.get("state") if isinstance(data.get("state"), dict) else {},
                    "strokes": [],
                    "users": data.get("users") if isinstance(data.get("users"), dict) else {},
                    "media_queue": queue.Queue(maxsize=512),
                    "media_replies": {},
                    "members": {
                        client_id: {"client_id": client_id, "user": user, "last_seen": time.time()}
                    },
                    "last_active": time.time(),
                    "cond": threading.Condition(LOCK),
                }
                REVIEW_ROOMS[room_id] = rm
                snap = {
                    "ok": True,
                    "room_id": room_id,
                    "client_id": client_id,
                    "seq": rm["seq"],
                    "members": _room_members_snapshot(rm),
                    "max_members": MAX_ROOM_MEMBERS,
                }
            self._send_json(snap)
            return

        if path == "/relay/review/client_login":
            try:
                data = json.loads(self._read_body().decode("utf-8") or "{}")
            except Exception:
                data = {}
            room_id = (data.get("room_id") or "").strip().upper()
            uname = (data.get("username") or "").strip()
            pwd = data.get("password") or ""
            if not uname:
                self._send_json({"ok": False, "error": "Username is required."}, 400)
                return
            with LOCK:
                _cleanup_review_rooms_locked()
                rm = REVIEW_ROOMS.get(room_id)
                if not rm:
                    self._send_json({"ok": False, "error": f"Room '{room_id}' not found or expired."}, 404)
                    return
                users_map = rm.get("users") or {}
                if users_map:
                    matched_k = next((k for k in users_map.keys() if k.lower() == uname.lower()), None)
                    if not matched_k:
                        self._send_json({"ok": False, "error": f"Invalid username '{uname}'."}, 401)
                        return
                    u_rec = users_map[matched_k] if isinstance(users_map[matched_k], dict) else {}
                    if u_rec.get("removed"):
                        self._send_json({"ok": False, "error": "Account has been removed by Admin."}, 403)
                        return
                    stored_hash = (u_rec.get("pin_hash") or "").strip()
                    if stored_hash:
                        in_hash = hashlib.sha256(pwd.encode("utf-8")).hexdigest() if pwd else ""
                        if in_hash != stored_hash:
                            self._send_json({"ok": False, "error": "Incorrect password / PIN."}, 401)
                            return
                    uname = matched_k
                if len(rm["members"]) >= MAX_ROOM_MEMBERS:
                    self._send_json({"ok": False, "error": f"Room '{room_id}' is full (max {MAX_ROOM_MEMBERS} participants)."}, 403)
                    return
                client_id = "web_" + uuid.uuid4().hex[:10]
                rm["members"][client_id] = {"client_id": client_id, "user": uname, "last_seen": time.time()}
                rm["last_active"] = time.time()
                rm["seq"] += 1
                rm["cond"].notify_all()
                snap = {
                    "ok": True,
                    "room_id": room_id,
                    "client_id": client_id,
                    "user": uname,
                    "seq": rm["seq"],
                    "state": rm["state"],
                    "strokes": rm["strokes"],
                    "members": _room_members_snapshot(rm),
                }
            self._send_json(snap)
            return

        if path == "/relay/review/media_reply":
            room_id = (self.headers.get("X-Room-Id") or "").strip().upper()
            req_id = (self.headers.get("X-Req-Id") or "").strip()
            status = int(self.headers.get("X-Reply-Status", "200") or "200")
            ctype = self.headers.get("X-Reply-Content-Type") or "application/octet-stream"
            body = self._read_body()
            with LOCK:
                rm = REVIEW_ROOMS.get(room_id)
                slot = rm["media_replies"].get(req_id) if rm else None
            if not slot:
                self._send_json({"ok": False, "error": "Media request expired"}, 404)
                return
            slot["status"] = status
            slot["content_type"] = ctype
            slot["body"] = body
            slot["event"].set()
            self._send_json({"ok": True})
            return

        if path == "/relay/review/join":
            try:
                data = json.loads(self._read_body().decode("utf-8") or "{}")
            except Exception:
                data = {}
            room_id = (data.get("room_id") or "").strip().upper()
            user = (data.get("user") or "artist").strip()
            client_id = (data.get("client_id") or uuid.uuid4().hex[:10]).strip()
            with LOCK:
                _cleanup_review_rooms_locked()
                rm = REVIEW_ROOMS.get(room_id)
                if not rm:
                    self._send_json({"ok": False, "error": f"Room '{room_id}' not found or expired."}, 404)
                    return
                if client_id not in rm["members"] and len(rm["members"]) >= MAX_ROOM_MEMBERS:
                    self._send_json({"ok": False, "error": f"Room '{room_id}' is full (max {MAX_ROOM_MEMBERS} participants)."}, 403)
                    return
                rm["members"][client_id] = {"client_id": client_id, "user": user, "last_seen": time.time()}
                rm["last_active"] = time.time()
                rm["seq"] += 1
                rm["cond"].notify_all()
                snap = {
                    "ok": True,
                    "room_id": room_id,
                    "client_id": client_id,
                    "seq": rm["seq"],
                    "state": rm["state"],
                    "strokes": rm["strokes"],
                    "members": _room_members_snapshot(rm),
                    "max_members": MAX_ROOM_MEMBERS,
                }
            self._send_json(snap)
            return

        if path == "/relay/review/leave":
            try:
                data = json.loads(self._read_body().decode("utf-8") or "{}")
            except Exception:
                data = {}
            room_id = (data.get("room_id") or "").strip().upper()
            client_id = (data.get("client_id") or "").strip()
            with LOCK:
                rm = REVIEW_ROOMS.get(room_id)
                if rm and client_id in rm["members"]:
                    del rm["members"][client_id]
                    rm["seq"] += 1
                    rm["cond"].notify_all()
            self._send_json({"ok": True})
            return

        if path == "/relay/review/push":
            try:
                data = json.loads(self._read_body().decode("utf-8") or "{}")
            except Exception:
                data = {}
            room_id = (data.get("room_id") or "").strip().upper()
            client_id = (data.get("client_id") or "").strip()
            user = (data.get("user") or "artist").strip()
            with LOCK:
                rm = REVIEW_ROOMS.get(room_id)
                if not rm:
                    self._send_json({"ok": False, "error": "Room not found or expired."}, 404)
                    return
                if client_id:
                    if client_id in rm["members"] or len(rm["members"]) < MAX_ROOM_MEMBERS:
                        rm["members"][client_id] = {"client_id": client_id, "user": user, "last_seen": time.time()}
                rm["last_active"] = time.time()
                if isinstance(data.get("state"), dict):
                    st = dict(data["state"])
                    st["updated_by"] = client_id
                    st["updated_user"] = user
                    rm["state"] = st
                if isinstance(data.get("state_patch"), dict):
                    base = dict(rm.get("state") or {})
                    base.update(data["state_patch"])
                    base["updated_by"] = client_id
                    base["updated_user"] = user
                    rm["state"] = base
                if data.get("clear_strokes"):
                    rm["strokes"] = []
                if isinstance(data.get("stroke"), dict):
                    rm["strokes"].append(data["stroke"])
                    if len(rm["strokes"]) > 500:
                        rm["strokes"] = rm["strokes"][-500:]
                rm["seq"] += 1
                rm["cond"].notify_all()
                seq_out = rm["seq"]
            self._send_json({"ok": True, "seq": seq_out})
            return

        self._send_json({"ok": False, "error": "Not found"}, 404)


class ThreadedRelayServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    daemon_threads = True
    allow_reuse_address = True


if __name__ == "__main__":
    with ThreadedRelayServer(("0.0.0.0", PORT), JarvisRelayHandler) as httpd:
        print(f"Jarvis Relay Server (Keep-Alive + Multi-Studio) running on 0.0.0.0:{PORT}")
        httpd.serve_forever()