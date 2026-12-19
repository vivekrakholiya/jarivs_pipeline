import http.server
import socketserver
import sys
import os
import json
import re
import glob
import shutil
import hashlib
import subprocess
import urllib.parse
import datetime
import uuid
import base64

import threading
import mimetypes

_PIPE_DIR = os.path.dirname(os.path.abspath(__file__))
if _PIPE_DIR not in sys.path:
    sys.path.insert(0, _PIPE_DIR)
try:
    import studio_config
except Exception:
    studio_config = None

# Set the base directory from command line arguments
PROJECT_DIR = sys.argv[1] if len(sys.argv) > 1 else "."
PORT = int(sys.argv[2]) if len(sys.argv) > 2 and str(sys.argv[2]).isdigit() else 8080

if sys.stdout is None:
    sys.stdout = open(os.devnull, "w")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w")

HTML_UI = r"""
<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <title>Pipeline Review Manager</title>
    <style>
        body { margin: 0; font-family: 'Segoe UI', Tahoma, Geneva, Verdana, sans-serif; background-color: #1e1e1e; color: #eeeeee; display: flex; height: 100vh; overflow: hidden; }
        
        /* Layout Columns + Draggable Splitters */
        #sidebar { width: 230px; min-width: 140px; max-width: 45vw; background-color: #252526; padding: 10px; box-sizing: border-box; overflow: hidden; display: flex; flex-direction: column; flex-shrink: 0; }
        #sidebar-scroll { flex: 1; overflow-y: auto; min-height: 0; padding-right: 2px; }
        #version-list-panel { width: 340px; min-width: 220px; max-width: 50vw; background-color: #1e1e1e; padding: 12px; box-sizing: border-box; overflow: auto; display: flex; flex-direction: column; flex-shrink: 0; }
        #player-panel { flex: 1 1 0; min-width: 320px; background-color: #1e1e1e; padding: 10px 16px 16px 16px; box-sizing: border-box; display: flex; flex-direction: column; overflow: hidden; position: relative; }
        #comments-panel { width: 290px; min-width: 210px; max-width: 40vw; background-color: #20232a; border-left: 1px solid #333; padding: 12px; box-sizing: border-box; display: flex; flex-direction: column; flex-shrink: 0; }
        .splitter { width: 5px; background: #2d3139; cursor: col-resize; flex-shrink: 0; transition: background 0.15s; z-index: 20; }
        .splitter:hover, .splitter.dragging { background: #0284c7; }

        h2, h3 { color: #cccccc; margin-top: 0; font-size: 16px; margin-bottom: 15px;}
        
        /* Tree Styles */
        .seq-block { margin-bottom: 15px; }
        .seq-title-bar { display: flex; justify-content: space-between; align-items: center; background: #333; border-radius: 4px; padding: 5px; }
        .seq-title { font-weight: bold; color: #d7821b; font-size: 14px;}
        .play-cut-btn { background: #094771; color: white; border: none; padding: 2px 6px; border-radius: 3px; cursor: pointer; font-size: 11px; }
        .play-cut-btn:hover { background: #0e639c; }
        
        .shot-list { list-style: none; padding-left: 15px; margin: 5px 0 0 0; }
        .shot-item { cursor: pointer; padding: 4px 8px; color: #5c85d6; border-radius: 3px; font-size: 13px;}
        .shot-item:hover { background-color: #3a3a3a; }
        .active-shot { background-color: #094771; color: white; }
        .special-shot { color: #8a2be2; font-weight: bold; }
        
        /* Version List */
        .version-header { display: flex; justify-content: space-between; align-items: center; margin-bottom: 15px; }
        .version-filter { background: #333; color: white; border: 1px solid #555; border-radius: 3px; padding: 3px 5px; font-size: 12px; outline: none; }
        #version-list-content { flex-grow: 1; overflow-y: auto; padding-right: 5px;}
        .version-item { cursor: pointer; padding: 8px; margin-bottom: 12px; background-color: #252526; border-radius: 6px; border: 1px solid #333; display: flex; align-items: center; gap: 12px; transition: all 0.1s ease-in-out; position: relative;}
        .version-item:hover { background-color: #333; border-color: #555; }
        .active-version { border-color: #0e639c; background-color: #1c2b36; }
        .compare-checkbox { position: absolute; top: 8px; right: 8px; transform: scale(1.2); cursor: pointer; }
        
        .version-thumb { width: 100px; height: 56px; background-color: #111; border-radius: 4px; object-fit: cover; flex-shrink: 0; border: 1px solid #444; }
        .version-info { display: flex; flex-direction: column; overflow: hidden; flex-grow: 1; }
        .version-name { font-size: 13px; font-weight: bold; color: #eee; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; margin-bottom: 4px; padding-right: 20px;}
        .version-label { font-size: 11px; color: #aaa; background: #444; padding: 2px 6px; border-radius: 3px; align-self: flex-start; }
        .version-meta { font-size: 11px; color: #94a3b8; margin-top: 4px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
        .version-search-row { display: flex; gap: 6px; margin-bottom: 10px; align-items: center; }
        .version-search-input { flex: 1; background: #14171d; color: #eee; border: 1px solid #444; border-radius: 4px; padding: 5px 8px; font-size: 12px; outline: none; }
        .version-search-input:focus { border-color: #0284c7; }
        .cut-selected-btn { background: #094771; color: #fff; border: none; border-radius: 4px; padding: 5px 9px; font-size: 11px; font-weight: bold; cursor: pointer; white-space: nowrap; }
        .cut-selected-btn:hover { background: #0e639c; }

        /* Comments Panel */
        #comments-list { flex: 1; overflow-y: auto; display: flex; flex-direction: column; gap: 8px; margin-bottom: 10px; }
        .comment-card { background: #262b35; border: 1px solid #333a47; border-radius: 6px; padding: 8px 10px; font-size: 12px; }
        .comment-head { display: flex; justify-content: space-between; color: #38bdf8; font-weight: bold; font-size: 11px; margin-bottom: 4px; }
        .comment-time { color: #94a3b8; font-weight: normal; }
        .comment-text { color: #e2e8f0; white-space: pre-wrap; word-break: break-word; }
        .comment-att { margin-top: 6px; max-width: 100%; border-radius: 4px; border: 1px solid #444; cursor: pointer; }
        #comment-input { width: 100%; min-height: 60px; background: #14171d; color: #eee; border: 1px solid #444; border-radius: 4px; padding: 6px 8px; font-size: 12px; resize: vertical; box-sizing: border-box; font-family: inherit; }
        .comment-actions { display: flex; justify-content: space-between; align-items: center; margin-top: 6px; gap: 6px; }
        .post-comment-btn { background: #0284c7; color: #fff; border: none; border-radius: 4px; padding: 6px 12px; font-size: 12px; font-weight: bold; cursor: pointer; }
        .post-comment-btn:hover { background: #0369a1; }
        .desig-badge { display: inline-block; font-size: 10px; font-weight: bold; padding: 1px 6px; border-radius: 3px; background: #1e293b; color: #38bdf8; border: 1px solid #334155; margin-left: 5px; }
        .panel-header-row { display: flex; justify-content: space-between; align-items: center; margin-bottom: 10px; gap: 6px; }
        .collapse-btn { background: #2b303b; color: #cbd5e1; border: 1px solid #3b4252; border-radius: 4px; padding: 2px 7px; font-size: 11px; cursor: pointer; }
        .collapse-btn:hover { background: #3b4252; color: #fff; }
        .panel-collapsed { width: 32px !important; min-width: 32px !important; padding: 8px 4px !important; overflow: hidden !important; display: flex !important; flex-direction: column !important; align-items: center !important; }
        .panel-collapsed > *:not(.collapsed-rail) { display: none !important; }
        .collapsed-rail { display: none; flex-direction: column; align-items: center; gap: 12px; width: 100%; height: 100%; }
        .panel-collapsed .collapsed-rail { display: flex !important; }
        .rail-label { writing-mode: vertical-rl; transform: rotate(180deg); font-size: 11px; font-weight: bold; color: #94a3b8; letter-spacing: 0.05em; user-select: none; cursor: pointer; }
        .rail-label:hover { color: #38bdf8; }
        #daily-hud-overlay { position: absolute; left: 14px; bottom: 14px; z-index: 65; background: rgba(15, 18, 24, 0.84); border: 1px solid #334155; border-radius: 6px; padding: 6px 11px; pointer-events: none; display: none; backdrop-filter: blur(4px); font-size: 11.5px; color: #e2e8f0; }
        #daily-hud-overlay .hud-ver { font-weight: bold; color: #fff; margin-bottom: 2px; }
        #daily-hud-overlay .hud-meta { color: #cbd5e1; display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
        #conn-health-hud { position: absolute; top: 12px; right: 12px; z-index: 75; background: rgba(15, 18, 24, 0.88); border: 1px solid #334155; border-radius: 6px; padding: 7px 10px; font-size: 11.5px; color: #e2e8f0; min-width: 175px; backdrop-filter: blur(4px); box-shadow: 0 4px 14px rgba(0,0,0,0.45); }
        .health-head { display: flex; justify-content: space-between; align-items: center; gap: 8px; font-weight: bold; margin-bottom: 3px; }
        .health-close { background: transparent; border: none; color: #94a3b8; cursor: pointer; font-size: 12px; padding: 0 2px; }
        .health-close:hover { color: #fff; }
        .health-row { display: flex; justify-content: space-between; gap: 10px; color: #cbd5e1; font-size: 11px; font-family: Consolas, monospace; }
        #upload-progress-wrap { display: none; margin-top: 6px; background: #14171d; border: 1px solid #334155; border-radius: 4px; padding: 6px 8px; }
        #upload-progress-track { width: 100%; height: 6px; background: #262b35; border-radius: 3px; overflow: hidden; margin-top: 4px; }
        #upload-progress-bar { height: 100%; width: 0%; background: linear-gradient(90deg, #0284c7, #4ade80); transition: width 0.15s; }
        #upload-status-text { font-size: 11px; color: #38bdf8; }

        /* Top Toolbar */
        .toolbar { display: flex; flex-wrap: wrap; gap: 10px; justify-content: space-between; background: #252526; padding: 8px 15px; border-radius: 4px; margin-bottom: 10px; border: 1px solid #333;}
        .tool-group { display: flex; gap: 8px; align-items: center;}
        .tool-btn { background: #3a3a3a; color: #eee; border: 1px solid #555; padding: 4px 10px; border-radius: 3px; cursor: pointer; font-size: 12px;}
        .tool-btn:hover { background: #4a4a4a; }
        .tool-btn.active { background: #d7821b; color: white; border-color: #d7821b; }
        .color-slider { width: 60px; vertical-align: middle; cursor: pointer;}
        .num-input { width: 45px; padding: 2px; background: #1e1e1e; border: 1px solid #555; color: white; border-radius: 3px; text-align: center; margin-left: 2px; }
        .select-input { background: #1e1e1e; border: 1px solid #555; color: white; border-radius: 3px; padding: 2px 5px; font-size: 11px; }
        
        /* Player Styles */
        #player-wrapper { position: relative; flex-grow: 1; display: flex; justify-content: center; align-items: center; background: #111; overflow: hidden; border-radius: 4px; }
        #cache-progress-container { position: absolute; top: 0; left: 0; width: 100%; height: 3px; background: transparent; z-index: 200; display: none; }
        #cache-progress { height: 100%; width: 0%; background: #5ebd60; box-shadow: 0 0 5px #5ebd60; transition: width 0.1s; }
        
        #zoom-container { position: relative; width: 100%; height: 100%; display: flex; justify-content: center; align-items: center; transform-origin: center; transition: transform 0.05s linear; }
        .media-layer { position: absolute; width: 100%; height: 100%; display: flex; justify-content: center; align-items: center; pointer-events: none;}
        .media-layer img, .media-layer video { max-width: 100%; max-height: 100%; object-fit: contain; }
        
        /* Wipe & Multi-Grid Compare (up to 6 versions) */
        .media-grid { display: grid !important; width: 100%; height: 100%; gap: 4px; padding: 4px; box-sizing: border-box; }
        .media-grid-2 { grid-template-columns: 1fr 1fr; grid-template-rows: 1fr; }
        .media-grid-3, .media-grid-4 { grid-template-columns: 1fr 1fr; grid-template-rows: 1fr 1fr; }
        .media-grid-5, .media-grid-6 { grid-template-columns: 1fr 1fr 1fr; grid-template-rows: 1fr 1fr; }
        .media-grid .media-layer { position: relative !important; width: 100% !important; height: 100% !important; left: auto !important; border: 1px solid #2d3340; background: #0d0f13; overflow: hidden; }
        .tile-badge { position: absolute; top: 6px; left: 8px; background: rgba(0,0,0,0.72); color: #f8fafc; font-size: 11px; font-weight: bold; padding: 2px 7px; border-radius: 4px; z-index: 15; pointer-events: none; border: 1px solid #334155; }
        #wipe-slider { position: absolute; bottom: 20px; left: 10%; width: 80%; z-index: 100; cursor: ew-resize; opacity: 0; transition: opacity 0.2s;}
        #player-wrapper:hover #wipe-slider { opacity: 0.8; }
        .wipe-line { position: absolute; width: 2px; height: 100%; background: red; left: 50%; z-index: 99; pointer-events: none; display: none;}
        
        /* Annotations */
        #anno-canvas { position: absolute; top: 0; left: 0; width: 100%; height: 100%; z-index: 50; cursor: crosshair; pointer-events: none;}
        .drawing-active #anno-canvas { pointer-events: auto; }
        #anno-color { width: 24px; height: 24px; padding: 0; border: none; cursor: pointer; background: transparent; border-radius: 3px; overflow: hidden; }

        /* Controls (Redesigned Playbar) */
        .player-controls { display: flex; align-items: center; margin-top: 15px; gap: 15px; background: linear-gradient(180deg, #2a2a2a 0%, #1e1e1e 100%); padding: 8px 15px; border-radius: 4px; border: 1px solid #333; box-shadow: inset 0 1px 0 rgba(255,255,255,0.1); }
        
        .transport-group { display: flex; gap: 4px; }
        .trans-btn { background: linear-gradient(180deg, #444 0%, #2a2a2a 100%); color: #ddd; border: 1px solid #111; padding: 5px 12px; border-radius: 3px; cursor: pointer; font-size: 14px; box-shadow: inset 0 1px 0 rgba(255,255,255,0.1); text-shadow: 0 1px 1px #000; }
        .trans-btn:hover { background: linear-gradient(180deg, #555 0%, #333 100%); }
        .trans-btn:active { background: #1a1a1a; box-shadow: inset 0 2px 4px rgba(0,0,0,0.5); }
        .play-btn-main { background: linear-gradient(180deg, #2b2b2b 0%, #111 100%); color: white; border: 1px solid #000; padding: 5px 18px; border-radius: 3px; cursor: pointer; font-size: 14px; box-shadow: inset 0 1px 0 rgba(255,255,255,0.1); }
        .play-btn-main:hover { background: linear-gradient(180deg, #3b3b3b 0%, #1a1a1a 100%); color: #5ebd60; }
        
        /* Custom Timeline with Green Cache Bar */
        #timeline-container { position: relative; flex-grow: 1; display: flex; align-items: center; padding: 5px 0; background: #000; border-radius: 3px; border: 1px solid #333; height: 12px; margin: 0 10px; }
        #cache-bar { position: absolute; left: 0; top: 0; height: 100%; background: #5ebd60; width: 0%; border-radius: 2px; pointer-events: none; opacity: 0.7;}
        #timeline-slider { width: 100%; margin: 0; cursor: pointer; position: relative; z-index: 2; opacity: 0.8; }
        #timeline-slider:hover { opacity: 1; }
        
        .frame-counter { font-family: monospace; font-size: 13px; color: #aaa; min-width: 90px; text-align: right; }
        .empty-state { color: #666; font-style: italic; }

        /* Playlists & Context Menu */
        .playlist-section { margin-top: 16px; padding-top: 12px; border-top: 1px solid #333; }
        .playlist-header { display: flex; justify-content: space-between; align-items: center; margin-bottom: 8px; }
        .playlist-add-btn { background: #0284c7; color: #fff; border: none; border-radius: 4px; padding: 3px 8px; font-size: 11px; font-weight: bold; cursor: pointer; }
        .playlist-add-btn:hover { background: #0369a1; }
        .playlist-item { display: flex; align-items: center; justify-content: space-between; gap: 4px; padding: 5px 8px; border-radius: 4px; cursor: pointer; font-size: 12.5px; color: #cbd5e1; margin-bottom: 3px; background: #1e222a; border: 1px solid transparent; }
        .playlist-item:hover { background: #2a303b; color: #fff; }
        .playlist-item.active-playlist { background: #094771; border-color: #38bdf8; color: #fff; }
        .playlist-name { flex: 1; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
        .playlist-btns { display: flex; gap: 3px; flex-shrink: 0; }
        .pl-mini-btn { background: #334155; color: #fff; border: none; border-radius: 3px; padding: 2px 6px; font-size: 10px; cursor: pointer; }
        .pl-mini-btn:hover { background: #475569; }
        .pl-mini-btn.del:hover { background: #dc2626; }
        .ctx-menu { position: fixed; z-index: 9999; display: none; min-width: 210px; background: #1e222a; border: 1px solid #334155; border-radius: 6px; box-shadow: 0 8px 24px rgba(0,0,0,0.65); padding: 5px 0; font-size: 12.5px; }
        .ctx-title { padding: 5px 12px; font-size: 10.5px; text-transform: uppercase; color: #94a3b8; font-weight: bold; letter-spacing: 0.05em; }
        .ctx-item { padding: 7px 14px; color: #e2e8f0; cursor: pointer; display: flex; justify-content: space-between; align-items: center; }
        .ctx-item:hover { background: #0284c7; color: #fff; }
        .ctx-item.danger:hover { background: #dc2626; color: #fff; }
        .ctx-sep { height: 1px; background: #334155; margin: 4px 0; }

        /* Live Collaborative Review Room Bar (docked at bottom of Explorer sidebar) */
        #room-bar { display: flex; flex-direction: column; gap: 6px; background: #181c24; border: 1px solid #2d3442; border-radius: 6px; padding: 8px 10px; margin-top: 10px; font-size: 11.5px; flex-shrink: 0; }
        .room-group { display: flex; flex-direction: column; align-items: stretch; gap: 5px; }
        .room-row { display: flex; align-items: center; gap: 5px; }
        .room-input { flex: 1; min-width: 0; background: #101318; color: #f8fafc; border: 1px solid #334155; border-radius: 4px; padding: 4px 6px; font-size: 11.5px; text-transform: uppercase; outline: none; }
        .room-input:focus { border-color: #38bdf8; }
        .room-btn-create { background: #0f766e; color: #fff; border: none; border-radius: 4px; padding: 4px 10px; font-size: 11.5px; font-weight: bold; cursor: pointer; }
        .room-btn-create:hover { background: #0d9488; }
        .room-btn-join { background: #0284c7; color: #fff; border: none; border-radius: 4px; padding: 4px 10px; font-size: 11.5px; font-weight: bold; cursor: pointer; }
        .room-btn-join:hover { background: #0369a1; }
        .room-btn-leave { background: #dc2626; color: #fff; border: none; border-radius: 4px; padding: 4px 10px; font-size: 11.5px; font-weight: bold; cursor: pointer; }
        .room-btn-leave:hover { background: #b91c1c; }
        .room-badge { background: #082f49; color: #38bdf8; border: 1px solid #0284c7; border-radius: 4px; padding: 3px 8px; font-family: Consolas, monospace; font-weight: bold; }
        .room-members { color: #4ade80; font-size: 11.5px; font-weight: 600; }
        #room-missing-banner { display: none; align-items: center; justify-content: space-between; gap: 10px; background: #451a03; border: 1px solid #d97706; color: #fde68a; border-radius: 4px; padding: 7px 12px; margin-bottom: 8px; font-size: 12px; }
        .sync-open-btn { background: #0ea5e9; color: #fff; border: none; border-radius: 4px; padding: 4px 10px; font-size: 11.5px; font-weight: bold; cursor: pointer; }
        .sync-open-btn:hover { background: #0284c7; }
        
        :fullscreen #player-panel { padding: 10px; }
        :-webkit-full-screen #player-panel { padding: 10px; }
        :-ms-fullscreen #player-panel { padding: 10px; }
    </style>
</head>
<body>
    <svg width="0" height="0" style="position:absolute;z-index:-1;">
        <defs>
            <filter id="alpha-only">
                <feColorMatrix type="matrix" values="0 0 0 1 0   0 0 0 1 0   0 0 0 1 0   0 0 0 0 1" />
            </filter>
        </defs>
    </svg>

    <div id="sidebar">
        <div class="collapsed-rail">
            <button class="collapse-btn" onclick="toggleSidePanel('sidebar', 'splitter-1', 'btn-panel-explorer')" title="Expand Project Explorer">»</button>
            <div class="rail-label" onclick="toggleSidePanel('sidebar', 'splitter-1', 'btn-panel-explorer')">Project Explorer</div>
        </div>
        <div class="panel-header-row">
            <h2 style="margin:0;">Project Explorer</h2>
            <div style="display:flex; gap:4px;">
                <button class="collapse-btn" onclick="toggleExpandPanel('sidebar', '36%')" title="Expand / Restore Width">⤢</button>
                <button class="collapse-btn" onclick="toggleSidePanel('sidebar', 'splitter-1', 'btn-panel-explorer')" title="Collapse Project Explorer">«</button>
            </div>
        </div>
        <div id="sidebar-scroll">
            <div id="tree">Loading project data...</div>
            <div class="playlist-section">
                <div class="playlist-header">
                    <span style="font-size:13px; font-weight:bold; color:#38bdf8;">🎬 Playlists</span>
                    <button class="playlist-add-btn" onclick="createPlaylistPrompt()">+ New</button>
                </div>
                <div id="playlists-list"><div class="empty-state" style="font-size:11.5px;">No playlists yet.</div></div>
            </div>
        </div>
        <div id="room-bar">
            <div style="display:flex; justify-content:space-between; align-items:center;">
                <span style="color:#38bdf8; font-weight:bold;">👥 Live Room (Max 5)</span>
                <span id="room-status-msg" style="color:#94a3b8; font-size:10.5px;">Relay</span>
            </div>
            <div class="room-group" id="room-disconnected-ui">
                <button class="room-btn-create" onclick="createReviewRoom()">+ Create Room</button>
                <div class="room-row">
                    <input id="join-room-input" class="room-input" placeholder="Room ID (RV-...)" />
                    <button class="room-btn-join" onclick="joinReviewRoom()">Join</button>
                </div>
            </div>
            <div class="room-group" id="room-connected-ui" style="display:none;">
                <div class="room-row" style="justify-content:space-between;">
                    <span class="room-badge" id="room-id-badge">RV-000000</span>
                    <button class="tool-btn" onclick="copyRoomId()" title="Copy Room ID">📋 Copy</button>
                </div>
                <div class="room-members" id="room-members-lbl" style="word-break:break-word;">👥 1/5</div>
                <button class="room-btn-join" id="btn-share-client-link" style="display:none;" onclick="shareClientRoomLink()" title="Copy browser review link for Client (Admin / Supervisor / Production only)">🔗 Share Client Link</button>
                <button class="room-btn-leave" onclick="leaveReviewRoom()">Disconnect</button>
            </div>
        </div>
    </div>
    <div class="splitter" id="splitter-1"></div>
    
    <div id="version-list-panel">
        <div class="collapsed-rail">
            <button class="collapse-btn" onclick="toggleSidePanel('version-list-panel', 'splitter-2', 'btn-panel-versions')" title="Expand Versions Panel">»</button>
            <div class="rail-label" onclick="toggleSidePanel('version-list-panel', 'splitter-2', 'btn-panel-versions')">Versions</div>
        </div>
        <div class="version-header">
            <h2 id="viewer-title" style="margin:0;">Select a shot</h2>
            <div style="display:flex; gap:4px; align-items:center;">
                <select id="category-filter" class="version-filter" style="display: none;" onchange="filterVersions()">
                    <option value="All">All Types</option>
                    <option value="Flipbook">Flipbook</option>
                    <option value="Nuke">Nuke</option>
                    <option value="Roto">Roto</option>
                    <option value="Plate">Plate</option>
                    <option value="Plate Mov">Plate Mov</option>
                    <option value="Seq Edit">Seq Edit</option>
                    <option value="Ref">Ref</option>
                </select>
                <select id="dept-filter" class="version-filter" style="display: none;" onchange="filterVersions()">
                    <option value="All">All Depts</option>
                    <option value="Comp">Comp</option>
                    <option value="FX">FX</option>
                    <option value="Lighting">Lighting</option>
                    <option value="Animation">Animation</option>
                    <option value="Layout">Layout</option>
                    <option value="Tracking / Matchmove">Tracking / Matchmove</option>
                    <option value="DMP">DMP</option>
                    <option value="Roto">Roto</option>
                </select>
                <button class="collapse-btn" onclick="toggleExpandPanel('version-list-panel', '42%')" title="Expand / Restore Width">⤢</button>
                <button class="collapse-btn" onclick="toggleSidePanel('version-list-panel', 'splitter-2', 'btn-panel-versions')" title="Collapse Versions Panel">«</button>
            </div>
        </div>
        <div class="version-search-row">
            <input id="keyword-filter" type="text" class="version-search-input" placeholder="Filter keyword or user..." oninput="filterVersions()" />
            <button id="toggle-select-all-btn" class="pl-mini-btn" onclick="toggleSelectAllVersions()" title="Select / Deselect all visible versions">☐ Select All</button>
            <button class="cut-selected-btn" onclick="playSelectedCut()" title="Play checked daily versions in Cut">▶ Play Cut</button>
        </div>
        <div id="version-list-content">
            <div class="empty-state">No shot selected.</div>
        </div>
    </div>
    <div class="splitter" id="splitter-2"></div>

    <div id="player-panel">
        <div class="toolbar">
            <div class="tool-group">
                <span id="player-status-title" style="font-size: 12px; color: #38bdf8; font-weight: bold; margin-right: 6px;"></span>
                <span style="font-size: 12px; color: #888;">Comp:</span>
                <button class="tool-btn" id="btn-single" onclick="setCompareMode('single')">Single</button>
                <button class="tool-btn" id="btn-side" onclick="setCompareMode('side')">Grid (up to 6)</button>
                <button class="tool-btn" id="btn-wipe" onclick="setCompareMode('wipe')">Wipe</button>
            </div>
            <div class="tool-group">
                <span style="font-size: 12px; color: #888; margin-left: 5px;">Draw:</span>
                <button class="tool-btn" id="btn-draw" onclick="setDrawMode('draw')">✎</button>
                <button class="tool-btn" id="btn-arrow" onclick="setDrawMode('arrow')">↗</button>
                <input type="color" id="anno-color" value="#ff0000" title="Choose Draw Color">
                <button class="tool-btn" onclick="clearAnnotations()">🗑</button>
            </div>
            <div class="tool-group">
                <span style="font-size: 12px; color: #888; margin-left: 5px;">Color:</span>
                <label style="font-size: 11px;">Exp: <input type="range" class="color-slider" id="exp-slider" min="0" max="3" step="0.1" value="1"></label>
                <label style="font-size: 11px;">Cont: <input type="range" class="color-slider" id="cont-slider" min="0" max="3" step="0.1" value="1"></label>
                <button class="tool-btn" id="btn-alpha" onclick="toggleAlpha()">Alpha</button>
                <button class="tool-btn" onclick="resetColor()">Reset</button>
            </div>
            <div class="tool-group">
                <select id="play-mode" class="select-input" onchange="changePlayMode()">
                    <option value="loop">Loop</option>
                    <option value="pingpong">Zig-Zag</option>
                    <option value="once">Once</option>
                </select>
                <label style="font-size: 11px; color: #888;">Cache: <input type="number" id="cache-limit" class="num-input" value="1000" min="100" max="10000"></label>
                <label style="font-size: 11px; color: #888;">FPS: <input type="number" id="fps-input" class="num-input" value="24" min="1" max="120"></label>
                <button class="tool-btn" onclick="resetView()">[ ] Reset</button>
                <button class="tool-btn active" id="btn-panel-explorer" onclick="toggleSidePanel('sidebar', 'splitter-1', 'btn-panel-explorer')" title="Show/Hide Project Explorer">Explorer</button>
                <button class="tool-btn active" id="btn-panel-versions" onclick="toggleSidePanel('version-list-panel', 'splitter-2', 'btn-panel-versions')" title="Show/Hide Versions">Versions</button>
                <button class="tool-btn" id="btn-comments" onclick="toggleSidePanel('comments-panel', 'splitter-3', 'btn-comments')" title="Show/Hide Notes">💬 Notes</button>
                <button class="tool-btn active" id="btn-health-hud" onclick="toggleHealthHud()" title="Show / Hide Connection Health">📶 Health</button>
                <button class="tool-btn" onclick="toggleFullScreen()">⛶</button>
            </div>
        </div>

        <div id="room-missing-banner">
            <span id="room-missing-text">⚠ Shot is not available on your machine.</span>
            <div style="display:flex; gap:6px; align-items:center;">
                <button class="sync-open-btn" onclick="openSyncManagerFromRoom()">🔄 Open Sync Manager</button>
                <button class="tool-btn" onclick="document.getElementById('room-missing-banner').style.display='none'">✕</button>
            </div>
        </div>
        
        <div id="player-wrapper">
            <div id="cache-progress-container"><div id="cache-progress"></div></div>
            <div id="zoom-container">
                <div id="media-0" class="media-layer"></div>
                <div id="media-1" class="media-layer" style="display: none;"></div>
                <div id="media-2" class="media-layer" style="display: none;"></div>
                <div id="media-3" class="media-layer" style="display: none;"></div>
                <div id="media-4" class="media-layer" style="display: none;"></div>
                <div id="media-5" class="media-layer" style="display: none;"></div>
                <div class="wipe-line" id="wipe-line"></div>
                <canvas id="anno-canvas"></canvas>
            </div>
            <div id="daily-hud-overlay">
                <div class="hud-ver" id="hud-ver-name"></div>
                <div class="hud-meta" id="hud-ver-meta"></div>
            </div>
            <div id="conn-health-hud">
                <div class="health-head">
                    <span id="health-status-lbl" style="color:#94a3b8;">⚪ Local Review</span>
                    <button class="health-close" onclick="toggleHealthHud()" title="Hide Health Overlay">✕</button>
                </div>
                <div class="health-row"><span>Relay Ping:</span><span id="health-ping">-- ms</span></div>
                <div class="health-row"><span>Room:</span><span id="health-room">None</span></div>
                <div class="health-row"><span>Playback:</span><span id="health-fps">24 fps</span></div>
            </div>
            <input type="range" id="wipe-slider" min="0" max="100" value="50" style="display: none;">
        </div>

        <div class="player-controls">
            <div class="transport-group">
                <button class="trans-btn" onclick="seekStart()" title="Go to Start">⏮</button>
                <button class="trans-btn" onclick="stepPrev()" title="Previous Frame">⏴</button>
                <button class="play-btn-main" id="master-play" title="Play / Pause">▶</button>
                <button class="trans-btn" onclick="stepNext()" title="Next Frame">⏵</button>
                <button class="trans-btn" onclick="seekEnd()" title="Go to End">⏭</button>
            </div>
            <div id="timeline-container">
                <div id="cache-bar"></div>
                <input type="range" id="timeline-slider" min="0" max="100" value="0">
            </div>
            <div class="frame-counter" id="master-counter">0 / 0</div>
        </div>
    </div>

    <div class="splitter" id="splitter-3" style="display: none;"></div>
    <div id="comments-panel" class="panel-collapsed">
        <div class="collapsed-rail">
            <button class="collapse-btn" onclick="toggleSidePanel('comments-panel', 'splitter-3', 'btn-comments')" title="Expand Notes Panel">«</button>
            <div class="rail-label" onclick="toggleSidePanel('comments-panel', 'splitter-3', 'btn-comments')">Notes &amp; Annotations</div>
        </div>
        <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:10px; gap:6px;">
            <h2 style="margin:0; font-size:15px;">💬 Notes &amp; Annotations</h2>
            <div style="display:flex; gap:4px;">
                <button class="tool-btn" onclick="refreshComments(true)" title="Sync with Shot Tracker">↻ Sync</button>
                <button class="collapse-btn" onclick="toggleExpandPanel('comments-panel', '38%')" title="Expand / Restore Width">⤢</button>
                <button class="collapse-btn" onclick="toggleSidePanel('comments-panel', 'splitter-3', 'btn-comments')" title="Collapse Notes Panel">»</button>
            </div>
        </div>
        <div id="comments-shot-label" style="font-size:11px; color:#94a3b8; margin-bottom:8px;">Select a shot to view/post notes.</div>
        <div id="comments-list"><div class="empty-state">No notes yet.</div></div>
        <div>
            <textarea id="comment-input" placeholder="Write a review note for Shot Tracker..."></textarea>
            <div id="upload-progress-wrap">
                <div id="upload-status-text">Uploading...</div>
                <div id="upload-progress-track"><div id="upload-progress-bar"></div></div>
            </div>
            <div class="comment-actions">
                <label style="font-size:11px; color:#cbd5e1; display:flex; align-items:center; gap:4px; cursor:pointer;">
                    <input type="checkbox" id="include-drawing-chk" checked> Attach Frame + Drawing
                </label>
                <button class="post-comment-btn" id="post-note-btn" onclick="postCommentToTracker()">Post Note</button>
            </div>
        </div>
    </div>

    <div id="ctx-menu" class="ctx-menu"></div>

    <script>
        let projectData = {};
        
        // Playback State
        let currentPlayInterval = null;
        let isPlaying = false;
        let currentFrameIndex = 0;
        let maxFrames = 0;
        let activeMedias = [];
        let currentFps = 24;
        let playMode = 'loop'; 
        let playDirection = 1;
        let activeSeq = '';
        let activeShot = '';
        
        // Caching Engine
        let imageCache = {};
        let activeCacheSession = 0;
        let maxCacheFrames = 1000;

        // Compare & Cut State
        let compareMode = 'single';
        let selectedVersionsForCompare = [];
        let checkedCutItems = [];
        let isCutMode = false, cutPlaylist = [], cutIndex = 0, cutSegments = [], cutSeqImg = null, lastCutSegIdx = -1;

        // Draggable Splitters
        function initSplitter(splitterId, panelId, reverse = false) {
            const splitter = document.getElementById(splitterId);
            const panel = document.getElementById(panelId);
            if (!splitter || !panel) return;
            let dragging = false, startX = 0, startW = 0;
            splitter.addEventListener('mousedown', (e) => {
                dragging = true;
                startX = e.clientX;
                startW = panel.getBoundingClientRect().width;
                splitter.classList.add('dragging');
                document.body.style.cursor = 'col-resize';
                e.preventDefault();
            });
            window.addEventListener('mousemove', (e) => {
                if (!dragging) return;
                const dx = reverse ? (startX - e.clientX) : (e.clientX - startX);
                panel.style.width = Math.max(140, Math.min(window.innerWidth * 0.6, startW + dx)) + 'px';
            });
            window.addEventListener('mouseup', () => {
                if (!dragging) return;
                dragging = false;
                splitter.classList.remove('dragging');
                document.body.style.cursor = '';
            });
        }
        initSplitter('splitter-1', 'sidebar', false);
        initSplitter('splitter-2', 'version-list-panel', false);
        initSplitter('splitter-3', 'comments-panel', true);

        // Viewport State
        let scale = 1, panX = 0, panY = 0, isPanning = false;
        let startPanX = 0, startPanY = 0;
        
        // Color & Annotation State
        let exposure = 1, contrast = 1, showAlpha = false;
        let canvas = document.getElementById('anno-canvas');
        let ctx = canvas.getContext('2d');
        let isDrawing = false, drawMode = 'none';
        let lastX = 0, lastY = 0, startX = 0, startY = 0;

        function encodePath(filePath) {
            return filePath.split(/[\\/]/).map(p => encodeURIComponent(p)).join('/');
        }

        fetch('/api/data')
            .then(response => response.json())
            .then(data => { projectData = data; renderTree(); })
            .catch(error => { document.getElementById('tree').innerHTML = '<div class="empty-state">Error loading data.</div>'; });

        let playlists = [];
        let activePlaylistId = null;

        function loadPlaylists() {
            fetch('/api/playlists')
                .then(r => r.json())
                .then(res => {
                    playlists = Array.isArray(res.playlists) ? res.playlists : [];
                    renderPlaylists();
                })
                .catch(() => {});
        }

        function savePlaylists() {
            return fetch('/api/playlists', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ playlists })
            }).catch(() => {});
        }

        function createPlaylistPrompt(initialItem = null) {
            const name = prompt("Enter Playlist Name:", "");
            if (!name || !name.trim()) return null;
            const pl = {
                id: 'pl_' + Date.now() + '_' + Math.random().toString(36).slice(2, 6),
                name: name.trim(),
                items: initialItem ? [initialItem] : []
            };
            playlists.push(pl);
            renderPlaylists();
            savePlaylists();
            return pl;
        }

        function deletePlaylist(plId, e) {
            if (e) e.stopPropagation();
            const pl = playlists.find(p => p.id === plId);
            if (!pl) return;
            if (!confirm(`Delete playlist "${pl.name}"?`)) return;
            playlists = playlists.filter(p => p.id !== plId);
            if (activePlaylistId === plId) {
                activePlaylistId = null;
                document.getElementById('viewer-title').innerText = 'Select a shot';
                document.getElementById('version-list-content').innerHTML = '<div class="empty-state">No shot selected.</div>';
            }
            renderPlaylists();
            savePlaylists();
        }

        function addVersionToPlaylist(plId, itemObj) {
            const pl = playlists.find(p => p.id === plId);
            if (!pl) return;
            const k = mediaKey(itemObj.media);
            if (!pl.items.some(x => mediaKey(x.media) === k)) {
                pl.items.push(itemObj);
                renderPlaylists();
                savePlaylists();
            }
        }

        function removeVersionFromPlaylist(plId, key) {
            const pl = playlists.find(p => p.id === plId);
            if (!pl) return;
            pl.items = pl.items.filter(x => mediaKey(x.media) !== key);
            renderPlaylists();
            savePlaylists();
            if (activePlaylistId === plId) openPlaylist(plId);
        }

        function renderPlaylists() {
            const container = document.getElementById('playlists-list');
            if (!container) return;
            if (!playlists.length) {
                container.innerHTML = '<div class="empty-state" style="font-size:11.5px;">No playlists yet. Right-click any version to add.</div>';
                return;
            }
            container.innerHTML = '';
            playlists.forEach(pl => {
                const row = document.createElement('div');
                row.className = 'playlist-item' + (activePlaylistId === pl.id ? ' active-playlist' : '');
                row.onclick = () => openPlaylist(pl.id);

                const nameEl = document.createElement('span');
                nameEl.className = 'playlist-name';
                nameEl.textContent = `${pl.name} (${pl.items.length})`;
                nameEl.title = pl.name;

                const btns = document.createElement('div');
                btns.className = 'playlist-btns';

                const playBtn = document.createElement('button');
                playBtn.className = 'pl-mini-btn';
                playBtn.textContent = '▶';
                playBtn.title = 'Play Playlist in Cut';
                playBtn.onclick = (e) => { e.stopPropagation(); playPlaylist(pl.id); };

                const delBtn = document.createElement('button');
                delBtn.className = 'pl-mini-btn del';
                delBtn.textContent = '✕';
                delBtn.title = 'Delete Playlist';
                delBtn.onclick = (e) => deletePlaylist(pl.id, e);

                btns.appendChild(playBtn);
                btns.appendChild(delBtn);
                row.appendChild(nameEl);
                row.appendChild(btns);
                container.appendChild(row);
            });
        }

        function openPlaylist(plId) {
            const pl = playlists.find(p => p.id === plId);
            if (!pl) return;
            isCutMode = false;
            activePlaylistId = plId;
            document.querySelectorAll('.shot-item').forEach(el => el.classList.remove('active-shot'));
            renderPlaylists();

            document.getElementById('viewer-title').innerText = `🎬 ${pl.name}`;
            document.getElementById('player-status-title').innerText = `Playlist: ${pl.name}`;
            const versionList = document.getElementById('version-list-content');
            versionList.innerHTML = '';
            stopPlayback();
            activeMedias = [];
            selectedVersionsForCompare = [];
            clearUI();

            const filterDropdown = document.getElementById('category-filter');
            const deptDropdown = document.getElementById('dept-filter');
            if (!pl.items.length) {
                filterDropdown.style.display = 'none';
                if (deptDropdown) deptDropdown.style.display = 'none';
                versionList.innerHTML = '<div class="empty-state">Playlist is empty. Right-click any shot version to add it here.</div>';
                return;
            }
            filterDropdown.style.display = 'block';
            filterDropdown.value = 'All';
            if (deptDropdown) { deptDropdown.style.display = 'block'; deptDropdown.value = 'All'; }

            pl.items.forEach(entry => {
                const file = entry.media;
                const label = entry.label || 'Daily';
                const seq = entry.seq || '';
                const shot = entry.shot || '';
                file.seq = seq;
                file.shot = shot;

                const vItem = createVersionCard(file, label, seq, shot, pl.id);
                versionList.appendChild(vItem);
            });
            filterVersions();
            if (selectedVersionsForCompare.length > 0) updatePlayerLayout();
        }

        function playPlaylist(plId) {
            const pl = playlists.find(p => p.id === plId);
            if (!pl || !pl.items.length) {
                alert("Playlist is empty.");
                return;
            }
            launchCutPlaylist(pl.items.map(x => ({ seqName: x.seq || '', shotName: x.shot || '', media: x.media })));
        }

        function hideContextMenu() {
            const m = document.getElementById('ctx-menu');
            if (m) m.style.display = 'none';
        }
        window.addEventListener('click', hideContextMenu);
        window.addEventListener('scroll', hideContextMenu, true);

        function showVersionContextMenu(e, file, label, seq, shot, playlistIdContext = null) {
            e.preventDefault();
            e.stopPropagation();
            const menu = document.getElementById('ctx-menu');
            menu.innerHTML = '';

            const title = document.createElement('div');
            title.className = 'ctx-title';
            title.textContent = 'Add to Playlist';
            menu.appendChild(title);

            const itemPayload = { seq: seq || activeSeq, shot: shot || activeShot, label, media: file };

            if (playlists.length === 0) {
                const empty = document.createElement('div');
                empty.className = 'ctx-item';
                empty.style.color = '#94a3b8';
                empty.textContent = '(No playlists yet)';
                menu.appendChild(empty);
            } else {
                playlists.forEach(pl => {
                    const row = document.createElement('div');
                    row.className = 'ctx-item';
                    const already = pl.items.some(x => mediaKey(x.media) === mediaKey(file));
                    row.innerHTML = `<span>${pl.name}</span><span style="font-size:11px;color:#94a3b8;">${already ? '✓ Added' : '+ Add'}</span>`;
                    row.onclick = () => { addVersionToPlaylist(pl.id, itemPayload); hideContextMenu(); };
                    menu.appendChild(row);
                });
            }

            const sep = document.createElement('div');
            sep.className = 'ctx-sep';
            menu.appendChild(sep);

            const newPl = document.createElement('div');
            newPl.className = 'ctx-item';
            newPl.textContent = '+ Create New Playlist & Add...';
            newPl.onclick = () => { hideContextMenu(); createPlaylistPrompt(itemPayload); };
            menu.appendChild(newPl);

            if (playlistIdContext) {
                const sep2 = document.createElement('div');
                sep2.className = 'ctx-sep';
                menu.appendChild(sep2);
                const rem = document.createElement('div');
                rem.className = 'ctx-item danger';
                rem.textContent = '✕ Remove from this Playlist';
                rem.onclick = () => { hideContextMenu(); removeVersionFromPlaylist(playlistIdContext, mediaKey(file)); };
                menu.appendChild(rem);
            }

            menu.style.display = 'block';
            const mw = menu.offsetWidth || 220;
            const mh = menu.offsetHeight || 160;
            const left = Math.min(e.clientX, window.innerWidth - mw - 10);
            const top = Math.min(e.clientY, window.innerHeight - mh - 10);
            menu.style.left = Math.max(8, left) + 'px';
            menu.style.top = Math.max(8, top) + 'px';
        }

        loadPlaylists();

        new ResizeObserver(() => {
            canvas.width = document.getElementById('zoom-container').clientWidth;
            canvas.height = document.getElementById('zoom-container').clientHeight;
            if (typeof redrawAllStrokes === 'function') redrawAllStrokes();
        }).observe(document.getElementById('player-wrapper'));

        function changePlayMode() {
            playMode = document.getElementById('play-mode').value;
            playDirection = 1; 
        }

        document.getElementById('fps-input').onchange = (e) => {
            let val = parseInt(e.target.value);
            if (val > 0 && val <= 240) {
                currentFps = val;
                if (mediaA && mediaA.type === 'video') calculateMaxFrames();
                if (isPlaying) { stopPlayback(); startPlayback(); }
            }
        };

        document.getElementById('cache-limit').onchange = (e) => {
            let val = parseInt(e.target.value);
            if (val > 0) maxCacheFrames = val;
        };

        function toggleFullScreen() {
            const panel = document.getElementById('player-panel');
            if (!document.fullscreenElement) panel.requestFullscreen();
            else document.exitFullscreen();
        }

        const playerWrapper = document.getElementById('player-wrapper');
        const zoomContainer = document.getElementById('zoom-container');

        playerWrapper.addEventListener('wheel', (e) => {
            e.preventDefault();
            scale += e.deltaY * -0.002;
            scale = Math.min(Math.max(0.1, scale), 15);
            applyTransform(true);
        }, { passive: false });

        playerWrapper.addEventListener('auxclick', (e) => {
            if (e.button === 1) e.preventDefault();
        });

        playerWrapper.addEventListener('mousedown', (e) => {
            if (e.button === 1 || (e.button === 0 && e.altKey)) { 
                e.preventDefault(); isPanning = true;
                startPanX = e.clientX - panX; startPanY = e.clientY - panY;
                playerWrapper.style.cursor = 'grabbing';
            }
        });

        window.addEventListener('mousemove', (e) => {
            if (!isPanning) return;
            panX = e.clientX - startPanX; panY = e.clientY - startPanY;
            applyTransform(true);
        });

        window.addEventListener('mouseup', () => {
            if (isPanning) {
                isPanning = false;
                playerWrapper.style.cursor = 'default';
                scheduleRoomStatePush(true);
            }
        });

        function applyTransform(shouldPush = true) {
            zoomContainer.style.transform = `translate(${panX}px, ${panY}px) scale(${scale})`;
            if (shouldPush) scheduleRoomStatePush(false);
        }
        function resetView() { scale = 1; panX = 0; panY = 0; applyTransform(true); }

        document.getElementById('exp-slider').oninput = (e) => { exposure = e.target.value; updateFilters(); };
        document.getElementById('cont-slider').oninput = (e) => { contrast = e.target.value; updateFilters(); };
        
        function toggleAlpha() {
            showAlpha = !showAlpha;
            document.getElementById('btn-alpha').classList.toggle('active', showAlpha);
            updateFilters();
        }

        function resetColor() {
            exposure = 1; contrast = 1; showAlpha = false;
            document.getElementById('exp-slider').value = 1; document.getElementById('cont-slider').value = 1;
            document.getElementById('btn-alpha').classList.remove('active');
            updateFilters();
        }

        function updateFilters() {
            let filterStr = `brightness(${exposure}) contrast(${contrast})`;
            if (showAlpha) { filterStr += ` url(#alpha-only)`; playerWrapper.style.backgroundColor = '#666'; } 
            else { playerWrapper.style.backgroundColor = '#111'; }
            for (let i = 0; i < 6; i++) {
                const el = document.getElementById(`media-${i}`);
                if (el) el.style.filter = filterStr;
            }
        }

        function renderTree() {
            const treeDiv = document.getElementById('tree');
            treeDiv.innerHTML = '';
            
            for (const [seq, shots] of Object.entries(projectData)) {
                const seqDiv = document.createElement('div');
                seqDiv.className = 'seq-block';
                seqDiv.innerHTML = `<div class="seq-title-bar"><span class="seq-title">Sequence: ${seq}</span><button class="play-cut-btn" onclick="playSequenceCut('${seq}')">[Play Cut]</button></div>`;
                const shotList = document.createElement('ul');
                shotList.className = 'shot-list';

                const shotNames = Object.keys(shots).sort((a,b) => a.localeCompare(b, undefined, {numeric: true}));

                for (const shot of shotNames) {
                    const media = shots[shot];
                    const shotLi = document.createElement('li');
                    shotLi.className = 'shot-item';
                    if (shot === '[Sequence Edits]') shotLi.classList.add('special-shot');
                    shotLi.innerText = shot;
                    shotLi.onclick = () => {
                        isCutMode = false;
                        document.querySelectorAll('.shot-item').forEach(el => el.classList.remove('active-shot'));
                        shotLi.classList.add('active-shot');
                        loadShotVersions(seq, shot, media);
                    };
                    shotList.appendChild(shotLi);
                }
                seqDiv.appendChild(shotList);
                treeDiv.appendChild(seqDiv);
            }
        }

        function extractFrameNumber(filePath) {
            const match = filePath.match(/(\d+)\.[^.]+$/);
            return match ? match[1] : null;
        }

        function mediaKey(m) {
            return m ? (m.path || (m.frames && m.frames[0]) || m.name) : '';
        }

        function detectVersionDept(file, label) {
            const hay = `${file.name || ''} ${file.path || ''} ${(file.frames && file.frames[0]) || ''} ${file.creator_designation || ''} ${label || ''}`.toLowerCase();
            if (/\bcomp\b|_comp_|nuke/.test(hay)) return 'Comp';
            if (/\bfx\b|_fx_/.test(hay)) return 'FX';
            if (/\blight(ing)?\b|_lgt_|_light_/.test(hay)) return 'Lighting';
            if (/\banim(ation)?\b|_anim_/.test(hay)) return 'Animation';
            if (/\blayout\b|_lay_|_layout_/.test(hay)) return 'Layout';
            if (/\b(track(ing)?|matchmove|mm)\b|_mm_|_track_/.test(hay)) return 'Tracking / Matchmove';
            if (/\bdmp\b|_dmp_|matte/.test(hay)) return 'DMP';
            if (/\broto\b|_roto_/.test(hay)) return 'Roto';
            return 'Other';
        }

        function filterVersions() {
            const val = document.getElementById('category-filter').value;
            const deptEl = document.getElementById('dept-filter');
            const deptVal = deptEl ? deptEl.value : 'All';
            const kw = (document.getElementById('keyword-filter').value || '').trim().toLowerCase();
            document.querySelectorAll('.version-item').forEach(el => {
                const labelOk = (val === 'All' || el.getAttribute('data-label') === val);
                const deptOk = (deptVal === 'All' || el.getAttribute('data-dept') === deptVal);
                const searchTxt = (el.getAttribute('data-search') || '').toLowerCase();
                const kwOk = (!kw || searchTxt.includes(kw));
                el.style.display = (labelOk && deptOk && kwOk) ? 'flex' : 'none';
            });
            updateSelectAllBtn();
        }

        function createVersionCard(file, label, seq, shot, playlistIdContext = null) {
            const key = mediaKey(file);
            const vItem = document.createElement('div');
            vItem.className = 'version-item';
            vItem.setAttribute('data-label', label);
            const deptTag = detectVersionDept(file, label);
            vItem.setAttribute('data-dept', deptTag);

            const checkbox = document.createElement('input');
            checkbox.type = 'checkbox';
            checkbox.className = 'compare-checkbox';
            if (checkedCutItems.some(x => mediaKey(x.media) === key)) {
                checkbox.checked = true;
                if (selectedVersionsForCompare.length < 6) selectedVersionsForCompare.push(file);
            }
            checkbox.onclick = (e) => { e.stopPropagation(); handleCompareSelection(checkbox, file, seq, shot); };

            let thumb = '<div class="version-thumb"></div>';
            if (file.type === 'sequence') {
                thumb = `<img src="/${encodePath(file.frames[0])}" class="version-thumb">`;
            } else if (file.type === 'video') {
                thumb = `<video src="/${encodePath(file.path)}#t=0.1" class="version-thumb" preload="metadata"></video>`;
            }

            const creatorStr = file.creator || 'artist';
            const desigStr = file.creator_designation || 'Artist';
            const dateStr = file.created_at || '';
            const shotPrefix = playlistIdContext && shot ? `[${seq}/${shot}] ` : '';
            vItem.setAttribute('data-search', `${shotPrefix}${file.name} ${label} ${creatorStr} ${desigStr} ${dateStr}`);
            vItem.innerHTML = `${thumb}<div class="version-info"><div class="version-name">${shotPrefix}${file.name}</div><div><span class="version-label">${label}</span><span class="desig-badge">${desigStr}</span></div><div class="version-meta">👤 ${creatorStr}${dateStr ? ' • 🕒 ' + dateStr : ''}</div></div>`;
            vItem.appendChild(checkbox);

            vItem.onclick = () => {
                isCutMode = false;
                if (seq) activeSeq = seq;
                if (shot) activeShot = shot;
                if (compareMode !== 'single') {
                    compareMode = 'single';
                    document.querySelectorAll('#btn-single, #btn-side, #btn-wipe').forEach(btn => btn.classList.remove('active'));
                    document.getElementById('btn-single').classList.add('active');
                }
                selectedVersionsForCompare = [file];
                updatePlayerLayout();
                refreshComments();
            };

            vItem._versionEntry = { seq: seq || activeSeq, shot: shot || activeShot, media: file };
            vItem.oncontextmenu = (e) => showVersionContextMenu(e, file, label, seq, shot, playlistIdContext);
            return vItem;
        }

        function updateSelectAllBtn() {
            const btn = document.getElementById('toggle-select-all-btn');
            if (!btn) return;
            const visibleCards = Array.from(document.querySelectorAll('#version-list-content .version-item'))
                .filter(c => c.style.display !== 'none');
            const allChecked = visibleCards.length > 0 && visibleCards.every(c => {
                const cb = c.querySelector('.compare-checkbox');
                return cb && cb.checked;
            });
            btn.textContent = allChecked ? '☑ Deselect All' : '☐ Select All';
        }

        function toggleSelectAllVersions() {
            const visibleCards = Array.from(document.querySelectorAll('#version-list-content .version-item'))
                .filter(c => c.style.display !== 'none');
            const allChecked = visibleCards.length > 0 && visibleCards.every(c => {
                const cb = c.querySelector('.compare-checkbox');
                return cb && cb.checked;
            });
            selectAllVersions(!allChecked);
        }

        function selectAllVersions(selectFlag) {
            const cards = document.querySelectorAll('#version-list-content .version-item');
            cards.forEach(card => {
                if (selectFlag && card.style.display === 'none') return;
                const cb = card.querySelector('.compare-checkbox');
                const entry = card._versionEntry;
                if (!cb || !entry) return;
                const key = mediaKey(entry.media);
                cb.checked = !!selectFlag;
                if (selectFlag) {
                    if (!checkedCutItems.some(x => mediaKey(x.media) === key)) {
                        checkedCutItems.push({ seq: entry.seq, shot: entry.shot, media: entry.media });
                    }
                    if (selectedVersionsForCompare.length < 6 && !selectedVersionsForCompare.some(f => mediaKey(f) === key)) {
                        selectedVersionsForCompare.push(entry.media);
                    }
                } else {
                    checkedCutItems = checkedCutItems.filter(x => mediaKey(x.media) !== key);
                    selectedVersionsForCompare = selectedVersionsForCompare.filter(f => mediaKey(f) !== key);
                }
            });
            if (!selectFlag) {
                checkedCutItems = [];
                selectedVersionsForCompare = [];
            }
            updateSelectAllBtn();
            updateSelectAllBtn();
            if (selectedVersionsForCompare.length >= 2 && compareMode === 'single') setCompareMode('side');
            else updatePlayerLayout();
        }

        function loadShotVersions(seq, shot, media) {
            activePlaylistId = null;
            renderPlaylists();
            activeSeq = seq;
            activeShot = shot;
            document.getElementById('viewer-title').innerText = `${seq} / ${shot}`;
            document.getElementById('player-status-title').innerText = `${seq} / ${shot}`;
            const versionList = document.getElementById('version-list-content');
            versionList.innerHTML = '';
            
            stopPlayback();
            activeMedias = [];
            selectedVersionsForCompare = [];
            clearUI();
            refreshComments();

            let hasMedia = false;

            const addVersions = (mediaArray, label) => {
                if (!mediaArray || mediaArray.length === 0) return;
                hasMedia = true;
                mediaArray.slice().reverse().forEach(file => {
                    file.seq = seq;
                    file.shot = shot;
                    versionList.appendChild(createVersionCard(file, label, seq, shot, null));
                });
            };

            addVersions(media.seq_edit, "Seq Edit");
            addVersions(media.fbook, "Flipbook");
            addVersions(media.render, "Nuke");
            addVersions(media.roto, "Roto");
            addVersions(media.plate, "Plate");
            addVersions(media.plate_mov, "Plate Mov");
            addVersions(media.ref, "Ref");

            const filterDropdown = document.getElementById('category-filter');
            const deptDropdown = document.getElementById('dept-filter');
            if (hasMedia) {
                filterDropdown.style.display = 'block';
                filterDropdown.value = 'All';
                if (deptDropdown) { deptDropdown.style.display = 'block'; deptDropdown.value = 'All'; }
                filterVersions();
                if (selectedVersionsForCompare.length > 0) updatePlayerLayout();
            } else {
                filterDropdown.style.display = 'none';
                if (deptDropdown) deptDropdown.style.display = 'none';
                versionList.innerHTML = '<div class="empty-state">No media found for this shot.</div>';
            }
        }

        function handleCompareSelection(checkbox, file, seq, shot) {
            const key = mediaKey(file);
            if (checkbox.checked) {
                if (selectedVersionsForCompare.length >= 6) {
                    checkbox.checked = false;
                    alert("Compare supports up to 6 versions at once.");
                    return;
                }
                if (!selectedVersionsForCompare.some(f => mediaKey(f) === key)) {
                    selectedVersionsForCompare.push(file);
                }
                if (!checkedCutItems.some(x => mediaKey(x.media) === key)) {
                    checkedCutItems.push({ seq: seq || activeSeq, shot: shot || activeShot, media: file });
                }
            } else {
                selectedVersionsForCompare = selectedVersionsForCompare.filter(f => mediaKey(f) !== key);
                checkedCutItems = checkedCutItems.filter(x => mediaKey(x.media) !== key);
            }
            updateSelectAllBtn();
            if (selectedVersionsForCompare.length >= 2 && compareMode === 'single') setCompareMode('side');
            else updatePlayerLayout();
        }

        function setCompareMode(mode) {
            compareMode = mode;
            document.querySelectorAll('#btn-single, #btn-side, #btn-wipe').forEach(btn => btn.classList.remove('active'));
            document.getElementById(`btn-${mode}`).classList.add('active');
            updatePlayerLayout();
        }

        // BACKGROUND CACHING ENGINE
        function preloadMedia(mediaObj) {
            if (!mediaObj) return;
            
            const pBar = document.getElementById('cache-bar');
            
            if (mediaObj.type === 'video') {
                const vids = document.querySelectorAll('.media-layer video');
                vids.forEach(vid => {
                    vid.preload = "auto";
                    vid.addEventListener('progress', () => {
                        if (vid.buffered.length > 0) {
                            const bufferedEnd = vid.buffered.end(vid.buffered.length - 1);
                            const duration = vid.duration;
                            if (duration > 0) pBar.style.width = (bufferedEnd / duration * 100) + '%';
                        }
                    });
                });
                return;
            }

            activeCacheSession++;
            const currentSession = activeCacheSession;
            let loaded = 0;
            const framesToLoad = Math.min(mediaObj.frames.length, maxCacheFrames);
            const total = framesToLoad;
            
            pBar.style.width = '0%';

            for(let i=0; i<framesToLoad; i++) {
                let framePath = mediaObj.frames[i];
                if (!imageCache[framePath]) {
                    const img = new Image();
                    img.onload = img.onerror = () => {
                        if (currentSession !== activeCacheSession) return;
                        loaded++;
                        pBar.style.width = `${(loaded / total) * 100}%`;
                    };
                    img.src = '/' + encodePath(framePath);
                    imageCache[framePath] = img;
                } else {
                    if (currentSession === activeCacheSession) {
                        loaded++;
                        pBar.style.width = `${(loaded / total) * 100}%`;
                    }
                }
            }
        }

        function updatePlayerLayout() {
            stopPlayback();
            clearUI();
            
            if (selectedVersionsForCompare.length === 0) return;

            activeMedias = selectedVersionsForCompare.slice(0, 6);
            const zoomEl = document.getElementById('zoom-container');
            const wipeSlider = document.getElementById('wipe-slider');
            const wipeLine = document.getElementById('wipe-line');

            zoomEl.className = '';
            wipeSlider.style.display = 'none';
            wipeLine.style.display = 'none';

            for (let i = 0; i < 6; i++) {
                const layer = document.getElementById(`media-${i}`);
                layer.className = 'media-layer';
                layer.style.display = 'none';
                layer.style.clipPath = 'none';
                layer.innerHTML = '';
            }

            if (compareMode === 'side' && activeMedias.length >= 2) {
                const count = activeMedias.length;
                zoomEl.classList.add('media-grid', `media-grid-${count}`);
                for (let i = 0; i < count; i++) {
                    const layer = document.getElementById(`media-${i}`);
                    buildMediaLayer(layer, activeMedias[i], true);
                    layer.style.display = 'flex';
                }
            } else if (compareMode === 'wipe' && activeMedias.length >= 2) {
                const l0 = document.getElementById('media-0');
                const l1 = document.getElementById('media-1');
                buildMediaLayer(l0, activeMedias[0], false);
                buildMediaLayer(l1, activeMedias[1], false);
                l0.style.display = 'flex';
                l1.style.display = 'flex';
                wipeSlider.style.display = 'block';
                wipeLine.style.display = 'block';
                updateWipe(wipeSlider.value);
                wipeSlider.oninput = () => updateWipe(wipeSlider.value);
            } else {
                const l0 = document.getElementById('media-0');
                buildMediaLayer(l0, activeMedias[0], false);
                l0.style.display = 'flex';
            }
            
            calculateMaxFrames();
            updateFilters();
            updateDailyHud();
            
            currentFrameIndex = 0;
            playDirection = 1;
            updateAllFrames(0);
            
            activeMedias.forEach(m => preloadMedia(m));
            scheduleRoomStatePush(true);
        }

        function updateWipe(percent) {
            document.getElementById('media-1').style.clipPath = `inset(0 0 0 ${percent}%)`;
            document.getElementById('wipe-line').style.left = `${percent}%`;
            scheduleRoomStatePush(false);
        }

        function buildMediaLayer(container, mediaObj, showBadge=false) {
            container.innerHTML = '';
            if (!mediaObj) return;

            if (showBadge) {
                const badge = document.createElement('div');
                badge.className = 'tile-badge';
                badge.innerText = mediaObj.name || '';
                container.appendChild(badge);
            }

            if (mediaObj.type === 'video') {
                const vid = document.createElement('video');
                vid.src = '/' + encodePath(mediaObj.path);
                vid.muted = true;

                vid.onerror = function() {
                    if (vid.error && vid.error.code === 4) {
                        container.innerHTML = '<div class="empty-state" style="color:#ff5555; text-align:center; padding:20px; font-weight:bold;">Unsupported Video Format.<br><br><span style="font-size:12px; color:#aaa; font-weight:normal;">Browsers cannot natively play ProRes or DNxHD files.<br>Please render as MP4.</span></div>';
                    }
                };

                vid.addEventListener('loadedmetadata', () => {
                    if (mediaObj === activeMedias[0] || (activeMedias[0] && activeMedias[0].type !== 'video')) {
                        calculateMaxFrames();
                        updateAllFrames(currentFrameIndex);
                    }
                    if (typeof redrawAllStrokes === 'function') redrawAllStrokes();
                });
                container.appendChild(vid);
            } else if (mediaObj.type === 'sequence') {
                const img = document.createElement('img');
                img.addEventListener('load', () => {
                    if (typeof redrawAllStrokes === 'function') redrawAllStrokes();
                });
                img.src = '/' + encodePath(mediaObj.frames[0]);
                container.appendChild(img);
            }
        }

        function calculateMaxFrames() {
            let max = 0;
            const getLen = (m, containerId) => {
                if (!m) return 0;
                if (m.type === 'video') {
                    const vid = document.getElementById(containerId).querySelector('video');
                    return (vid && vid.duration) ? Math.floor(vid.duration * currentFps) : 100;
                }
                return m.frames.length;
            };
            for (let i = 0; i < activeMedias.length; i++) {
                max = Math.max(max, getLen(activeMedias[i], `media-${i}`));
            }
            maxFrames = max;
            document.getElementById('timeline-slider').max = Math.max(0, max - 1);
        }

        function getCutSegmentAt(globalIdx) {
            const g = Math.max(0, Math.min(Math.floor(globalIdx), Math.max(0, maxFrames - 1)));
            for (let i = 0; i < cutSegments.length; i++) {
                const seg = cutSegments[i];
                if (g >= seg.startGlobal && g <= seg.endGlobal) {
                    return { seg, segIdx: i, localIdx: g - seg.startGlobal };
                }
            }
            return cutSegments.length ? { seg: cutSegments[0], segIdx: 0, localIdx: 0 } : null;
        }

        function updateAllFrames(index, fromInterval=false) {
            currentFrameIndex = parseFloat(index);
            document.getElementById('timeline-slider').value = Math.floor(currentFrameIndex);

            if (isCutMode && cutSegments.length > 0) {
                const hit = getCutSegmentAt(currentFrameIndex);
                if (!hit) return;
                const { seg, segIdx, localIdx } = hit;

                if (segIdx !== lastCutSegIdx) {
                    lastCutSegIdx = segIdx;
                    cutIndex = segIdx;
                    activeSeq = seg.seqName || activeSeq;
                    activeShot = seg.shotName || activeShot;
                    activeMedias = [seg.media];
                    document.getElementById('player-status-title').innerText = `[CUT ${segIdx + 1}/${cutSegments.length}] ${seg.shotName} | ${seg.media.name}`;
                    updateDailyHud();
                    refreshComments();

                    cutSegments.forEach((other, oi) => {
                        if (other.vidEl) {
                            other.vidEl.style.display = (oi === segIdx) ? 'block' : 'none';
                            if (oi !== segIdx && !other.vidEl.paused) other.vidEl.pause();
                        }
                    });
                    if (cutSeqImg) {
                        cutSeqImg.style.display = (seg.media.type === 'sequence') ? 'block' : 'none';
                    }
                    if (seg.vidEl && isPlaying && playDirection > 0) {
                        seg.vidEl.playbackRate = currentFps / 24;
                        seg.vidEl.currentTime = localIdx / currentFps;
                        seg.vidEl.play().catch(() => {});
                    }
                }

                if (seg.media.type === 'sequence' && cutSeqImg) {
                    const target = Math.min(localIdx, seg.media.frames.length - 1);
                    const fPath = seg.media.frames[target];
                    const cached = imageCache[fPath];
                    cutSeqImg.src = (cached && cached.complete && cached.naturalWidth > 0) ? cached.src : ('/' + encodePath(fPath));
                } else if (seg.media.type === 'video' && seg.vidEl && seg.vidEl.duration) {
                    if (!isPlaying || !fromInterval || playDirection < 0) {
                        seg.vidEl.currentTime = localIdx / currentFps;
                    } else if (Math.abs(seg.vidEl.currentTime - (localIdx / currentFps)) > 0.25) {
                        seg.vidEl.currentTime = localIdx / currentFps;
                    }
                }

                document.getElementById('master-counter').innerText = `${Math.floor(currentFrameIndex) + 1} / ${maxFrames}`;
                return;
            }
            
            const updateLayer = (container, mediaObj) => {
                if (!mediaObj || !container) return;
                
                if (mediaObj.type === 'sequence') {
                    let target = Math.min(Math.floor(currentFrameIndex), mediaObj.frames.length - 1);
                    const img = container.querySelector('img');
                    if (img) {
                        const fPath = mediaObj.frames[target];
                        const cached = imageCache[fPath];
                        img.src = (cached && cached.complete && cached.naturalWidth > 0) ? cached.src : ('/' + encodePath(fPath));
                    }
                } else if (mediaObj.type === 'video') {
                    const vid = container.querySelector('video');
                    if (vid && vid.duration) {
                        if (!isPlaying || !fromInterval || playDirection < 0) {
                            vid.currentTime = currentFrameIndex / currentFps;
                        } else {
                            if (Math.abs(vid.currentTime - (currentFrameIndex/currentFps)) > 0.2) {
                                vid.currentTime = currentFrameIndex / currentFps;
                            }
                        }
                    }
                }
            };

            for (let i = 0; i < activeMedias.length; i++) {
                updateLayer(document.getElementById(`media-${i}`), activeMedias[i]);
            }

            const primary = activeMedias[0];
            if (primary) {
                let startF = 1, curF = Math.floor(currentFrameIndex) + 1, endF = maxFrames;
                if (primary.type === 'sequence') {
                    startF = extractFrameNumber(primary.frames[0]) || 1;
                    curF = extractFrameNumber(primary.frames[Math.min(Math.floor(currentFrameIndex), primary.frames.length-1)]) || (Math.floor(currentFrameIndex) + 1);
                    endF = extractFrameNumber(primary.frames[primary.frames.length-1]) || primary.frames.length;
                }
                document.getElementById('master-counter').innerText = `${curF} / ${endF}`;
            }
        }

        // --- TRANSPORT CONTROLS ---
        function stepNext() { stopPlayback(); if(currentFrameIndex < maxFrames - 1) updateAllFrames(currentFrameIndex + 1); scheduleRoomStatePush(true); }
        function stepPrev() { stopPlayback(); if(currentFrameIndex > 0) updateAllFrames(currentFrameIndex - 1); scheduleRoomStatePush(true); }
        function seekStart() { stopPlayback(); updateAllFrames(0); scheduleRoomStatePush(true); }
        function seekEnd() { stopPlayback(); updateAllFrames(maxFrames - 1); scheduleRoomStatePush(true); }

        document.getElementById('master-play').onclick = () => {
            if (isPlaying) stopPlayback();
            else startPlayback();
            scheduleRoomStatePush(true);
        };

        document.getElementById('timeline-slider').oninput = (e) => {
            stopPlayback();
            updateAllFrames(e.target.value);
            scheduleRoomStatePush(false);
        };

        let currentPlayRaf = null;
        let lastPlayRafMs = 0;
        let playFrameAccum = 0;

        function startPlayback() {
            if (maxFrames <= 1) return;
            isPlaying = true;
            document.getElementById('master-play').innerText = '⏸';
            if (currentPlayRaf) cancelAnimationFrame(currentPlayRaf);
            if (currentPlayInterval) { clearInterval(currentPlayInterval); currentPlayInterval = null; }
            
            if (currentFrameIndex >= maxFrames - 1 && playDirection > 0) {
                currentFrameIndex = 0; 
            }
            if (currentFrameIndex <= 0 && playDirection < 0) {
                currentFrameIndex = maxFrames - 1;
            }

            if (isCutMode && cutSegments.length > 0) {
                const hit = getCutSegmentAt(currentFrameIndex);
                if (hit && hit.seg.vidEl) {
                    if (playDirection > 0) {
                        hit.seg.vidEl.playbackRate = currentFps / 24;
                        hit.seg.vidEl.currentTime = hit.localIdx / currentFps;
                        hit.seg.vidEl.play().catch(() => {});
                    } else {
                        hit.seg.vidEl.pause();
                    }
                }
            } else {
                const vids = document.querySelectorAll('.media-layer video');
                vids.forEach(v => {
                    if (playDirection > 0) {
                        v.playbackRate = currentFps / 24; 
                        v.currentTime = currentFrameIndex / currentFps;
                        v.play().catch(e => {});
                    } else {
                        v.pause();
                    }
                });
            }

            lastPlayRafMs = performance.now();
            playFrameAccum = 0;

            const tick = (now) => {
                if (!isPlaying) return;
                const dt = Math.min(0.1, (now - lastPlayRafMs) / 1000);
                lastPlayRafMs = now;

                let next = null;
                let isFinished = false;

                if (isCutMode && cutSegments.length > 0) {
                    const hit = getCutSegmentAt(currentFrameIndex);
                    if (hit && hit.seg.vidEl && playDirection > 0 && !hit.seg.vidEl.paused) {
                        next = hit.seg.startGlobal + (hit.seg.vidEl.currentTime * currentFps);
                        if (hit.seg.vidEl.ended || (hit.seg.vidEl.duration > 0 && hit.seg.vidEl.currentTime >= hit.seg.vidEl.duration - 0.04)) {
                            next = hit.seg.endGlobal + 1;
                        }
                        if (next >= maxFrames || next < 0) isFinished = true;
                    }
                } else {
                    const primaryVid = document.getElementById('media-0').querySelector('video');
                    if (primaryVid && playDirection > 0 && !primaryVid.paused) {
                        next = primaryVid.currentTime * currentFps;
                        if (primaryVid.ended || (primaryVid.duration > 0 && primaryVid.currentTime >= primaryVid.duration - 0.05)) isFinished = true;
                    }
                }

                if (next === null) {
                    playFrameAccum += dt * currentFps;
                    if (playFrameAccum < 1) {
                        currentPlayRaf = requestAnimationFrame(tick);
                        return;
                    }
                    const steps = Math.floor(playFrameAccum);
                    playFrameAccum -= steps;
                    next = currentFrameIndex + (steps * playDirection);
                    if (next >= maxFrames || next < 0) isFinished = true;
                }

                if (isFinished) {
                    if (playMode === 'loop') {
                        next = (playDirection > 0) ? 0 : maxFrames - 1;
                        if (!isCutMode) {
                            const vids = document.querySelectorAll('.media-layer video');
                            vids.forEach(v => { v.currentTime = next/currentFps; if(playDirection>0) v.play().catch(e=>{}); });
                        }
                    } else if (playMode === 'pingpong') {
                        playDirection *= -1;
                        next = Math.max(0, Math.min(maxFrames - 1, currentFrameIndex + playDirection));
                        if (!isCutMode) {
                            const vids = document.querySelectorAll('.media-layer video');
                            vids.forEach(v => {
                                if (playDirection > 0) { v.currentTime = next/currentFps; v.play().catch(e=>{}); }
                                else { v.pause(); }
                            });
                        }
                    } else if (playMode === 'once') {
                        stopPlayback();
                        return;
                    }
                }

                if (Math.floor(next) !== Math.floor(currentFrameIndex)) {
                    updateAllFrames(next, true);
                } else {
                    currentFrameIndex = next;
                }
                currentPlayRaf = requestAnimationFrame(tick);
            };
            currentPlayRaf = requestAnimationFrame(tick);
        }

        function stopPlayback() {
            isPlaying = false;
            document.getElementById('master-play').innerText = '▶';
            if (currentPlayRaf) { cancelAnimationFrame(currentPlayRaf); currentPlayRaf = null; }
            if (currentPlayInterval) { clearInterval(currentPlayInterval); currentPlayInterval = null; }
            
            const vids = document.querySelectorAll('.media-layer video');
            vids.forEach(v => v.pause());
        }

        function clearUI() {
            for (let i = 0; i < 6; i++) {
                const el = document.getElementById(`media-${i}`);
                if (el) el.innerHTML = '';
            }
            const hud = document.getElementById('daily-hud-overlay');
            if (hud) hud.style.display = 'none';
            clearAnnotations();
            document.getElementById('cache-bar').style.width = '0%';
        }

        function updateDailyHud() {
            const hud = document.getElementById('daily-hud-overlay');
            if (!hud) return;
            const primary = activeMedias && activeMedias[0];
            if (!primary) {
                hud.style.display = 'none';
                return;
            }
            const verEl = document.getElementById('hud-ver-name');
            const metaEl = document.getElementById('hud-ver-meta');
            verEl.textContent = primary.name || '';
            const cName = primary.creator || 'artist';
            const cDesig = primary.creator_designation || 'Artist';
            const cDate = primary.created_at || '';
            metaEl.innerHTML = `<span>👤 <b>${cName}</b></span><span class="desig-badge" style="margin-left:0;">${cDesig}</span>${cDate ? `<span>🕒 ${cDate}</span>` : ''}`;
            hud.style.display = 'block';
        }

        // --- DRAWING & ANNOTATIONS ---
        function setDrawMode(mode) {
            drawMode = mode;
            document.querySelectorAll('#btn-draw, #btn-arrow').forEach(btn => btn.classList.remove('active'));
            if (mode !== 'none') {
                document.getElementById(`btn-${mode}`).classList.add('active');
                document.getElementById('player-wrapper').classList.add('drawing-active');
            } else {
                document.getElementById('player-wrapper').classList.remove('drawing-active');
            }
        }

        let storedStrokes = [];

        function getMediaContentRect() {
            const cw = canvas.width || zoomContainer.clientWidth || 1;
            const ch = canvas.height || zoomContainer.clientHeight || 1;
            if (compareMode === 'side' && activeMedias && activeMedias.length > 1) {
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

        function redrawAllStrokes() {
            ctx.clearRect(0, 0, canvas.width, canvas.height);
            for (const st of storedStrokes) {
                drawStrokeObj(st);
            }
        }

        function clearAnnotations(fromRemote = false) {
            storedStrokes = [];
            ctx.clearRect(0, 0, canvas.width, canvas.height);
            if (!fromRemote && activeRoomId && !applyingRemoteState) {
                pushRoomUpdate({ clear_strokes: true });
            }
        }
        
        function getCanvasCoords(e) {
            const rect = canvas.getBoundingClientRect();
            return { x: (e.clientX - rect.left) / scale, y: (e.clientY - rect.top) / scale };
        }

        let currentLiveStroke = null;
        let lastLiveStrokePushAt = 0;

        function drawStrokeObj(st) {
            if (!st || !Array.isArray(st.points) || st.points.length === 0) return;
            const mr = getMediaContentRect();
            const ox = mr.x, oy = mr.y, w = mr.w || 1, h = mr.h || 1;
            ctx.lineWidth = 3;
            ctx.strokeStyle = st.color || '#ff0000';
            ctx.lineCap = 'round';
            if (st.type === 'arrow' && st.points.length >= 2) {
                const p0 = st.points[0], p1 = st.points[st.points.length - 1];
                const sx = ox + p0[0] * w, sy = oy + p0[1] * h;
                const ex = ox + p1[0] * w, ey = oy + p1[1] * h;
                const headlen = 15;
                const angle = Math.atan2(ey - sy, ex - sx);
                ctx.beginPath();
                ctx.moveTo(sx, sy); ctx.lineTo(ex, ey);
                ctx.lineTo(ex - headlen * Math.cos(angle - Math.PI / 6), ey - headlen * Math.sin(angle - Math.PI / 6));
                ctx.moveTo(ex, ey);
                ctx.lineTo(ex - headlen * Math.cos(angle + Math.PI / 6), ey - headlen * Math.sin(angle + Math.PI / 6));
                ctx.stroke();
            } else {
                ctx.beginPath();
                st.points.forEach((pt, idx) => {
                    const px = ox + pt[0] * w, py = oy + pt[1] * h;
                    if (idx === 0) ctx.moveTo(px, py);
                    else ctx.lineTo(px, py);
                });
                ctx.stroke();
            }
        }

        canvas.addEventListener('mousedown', (e) => {
            if (drawMode === 'none' || e.button === 1 || e.altKey) return; 
            isDrawing = true;
            const coords = getCanvasCoords(e);
            startX = coords.x; startY = coords.y; lastX = startX; lastY = startY;
            const mr = getMediaContentRect();
            const nx = (startX - mr.x) / (mr.w || 1);
            const ny = (startY - mr.y) / (mr.h || 1);
            currentLiveStroke = {
                type: drawMode,
                color: document.getElementById('anno-color').value,
                points: [[nx, ny]]
            };
        });

        canvas.addEventListener('mousemove', (e) => {
            if (!isDrawing) return;
            const coords = getCanvasCoords(e);
            ctx.lineWidth = 3; 
            ctx.strokeStyle = document.getElementById('anno-color').value;
            ctx.lineCap = 'round';
            
            if (drawMode === 'draw') {
                ctx.beginPath(); ctx.moveTo(lastX, lastY); ctx.lineTo(coords.x, coords.y); ctx.stroke();
                lastX = coords.x; lastY = coords.y;
                if (currentLiveStroke) {
                    const mr = getMediaContentRect();
                    const nx = (coords.x - mr.x) / (mr.w || 1);
                    const ny = (coords.y - mr.y) / (mr.h || 1);
                    currentLiveStroke.points.push([nx, ny]);
                    const now = Date.now();
                    if (activeRoomId && now - lastLiveStrokePushAt > 90 && currentLiveStroke.points.length >= 2) {
                        lastLiveStrokePushAt = now;
                        const chunk = { type: 'draw', color: currentLiveStroke.color, points: currentLiveStroke.points.slice() };
                        storedStrokes.push(chunk);
                        pushRoomUpdate({ stroke: chunk });
                        currentLiveStroke.points = [currentLiveStroke.points[currentLiveStroke.points.length - 1]];
                    }
                }
            }
        });

        canvas.addEventListener('mouseup', (e) => {
            if (!isDrawing) return;
            isDrawing = false;
            const coords = getCanvasCoords(e);
            const mr = getMediaContentRect();
            if (drawMode === 'arrow') {
                const stObj = {
                    type: 'arrow',
                    color: document.getElementById('anno-color').value,
                    points: [
                        [(startX - mr.x) / (mr.w || 1), (startY - mr.y) / (mr.h || 1)],
                        [(coords.x - mr.x) / (mr.w || 1), (coords.y - mr.y) / (mr.h || 1)]
                    ]
                };
                drawStrokeObj(stObj);
                storedStrokes.push(stObj);
                if (activeRoomId) {
                    pushRoomUpdate({ stroke: stObj });
                }
            } else if (drawMode === 'draw' && currentLiveStroke && currentLiveStroke.points.length >= 2) {
                storedStrokes.push({ type: 'draw', color: currentLiveStroke.color, points: currentLiveStroke.points.slice() });
                if (activeRoomId) {
                    pushRoomUpdate({ stroke: currentLiveStroke });
                }
            }
            currentLiveStroke = null;
        });

        // --- LIVE COLLABORATIVE REVIEW ROOM (VIA RELAY) ---
        const roomClientId = 'cli_' + Math.random().toString(36).slice(2, 10);
        let activeRoomId = '';
        let lastRoomSeq = -1;
        let lastAppliedStateSig = '';
        let lastAppliedStrokeCount = 0;
        let applyingRemoteState = false;
        let roomPollAbort = false;
        let roomPushTimer = null;

        function collectLocalRoomState() {
            const packItem = (seqVal, shotVal, m) => ({
                seq: seqVal,
                shot: shotVal,
                key: mediaKey(m),
                name: m.name || '',
                type: m.type || 'sequence',
                path: m.path || '',
                frames: Array.isArray(m.frames) ? m.frames : [],
                creator: m.creator || '',
                creator_designation: m.creator_designation || '',
                created_at: m.created_at || ''
            });
            const items = isCutMode
                ? cutPlaylist.map(x => packItem(x.seqName || activeSeq, x.shotName || activeShot, x.media))
                : selectedVersionsForCompare.map(m => packItem(m.seq || activeSeq, m.shot || activeShot, m));
            const mr = getMediaContentRect();
            return {
                seq: activeSeq,
                shot: activeShot,
                compareMode,
                isCutMode,
                items,
                currentFrameIndex: Math.floor(currentFrameIndex),
                isPlaying,
                playDirection,
                currentFps,
                playMode,
                wipePercent: document.getElementById('wipe-slider') ? Number(document.getElementById('wipe-slider').value) : 50,
                scale,
                panX,
                panY,
                panXNorm: panX / (mr.w || 1),
                panYNorm: panY / (mr.h || 1)
            };
        }

        function scheduleRoomStatePush(immediate = false) {
            if (!activeRoomId || applyingRemoteState) return;
            if (immediate) {
                if (roomPushTimer) { clearTimeout(roomPushTimer); roomPushTimer = null; }
                pushRoomUpdate({ state: collectLocalRoomState() });
                return;
            }
            if (roomPushTimer) clearTimeout(roomPushTimer);
            roomPushTimer = setTimeout(() => {
                roomPushTimer = null;
                pushRoomUpdate({ state: collectLocalRoomState() });
            }, 45);
        }

        function pushRoomUpdate(opts = {}) {
            if (!activeRoomId) return;
            fetch('/api/room/push', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(Object.assign({ room_id: activeRoomId, client_id: roomClientId }, opts))
            }).then(r => r.json()).then(res => {
                if (res && res.seq && res.seq > lastRoomSeq) lastRoomSeq = res.seq;
            }).catch(() => {});
        }

        let canShareClientLink = false;
        let cachedRelayBaseUrl = '';

        fetch('/api/room/share_info')
            .then(r => r.json())
            .then(info => {
                canShareClientLink = !!info.can_share_link;
                cachedRelayBaseUrl = info.relay_url || '';
                const shareBtn = document.getElementById('btn-share-client-link');
                if (shareBtn) shareBtn.style.display = canShareClientLink ? 'block' : 'none';
            })
            .catch(() => {});

        function shareClientRoomLink() {
            if (!canShareClientLink) {
                alert('Only Production, Supervisor, or Admin can share Client Review links.');
                return;
            }
            if (!activeRoomId) return;
            fetch('/api/room/share_info')
                .then(r => r.json())
                .then(info => {
                    const base = (info.relay_url || cachedRelayBaseUrl || '').replace(/\/+$/, '');
                    if (!base) {
                        alert('Relay URL is not configured.');
                        return;
                    }
                    const link = `${base}/review/${activeRoomId}`;
                    navigator.clipboard.writeText(link).then(() => {
                        const st = document.getElementById('room-status-msg');
                        st.textContent = 'Client Link Copied!';
                        setTimeout(() => { if (activeRoomId) st.textContent = 'Live Sync Active (Relay)'; }, 2200);
                    }).catch(() => {
                        prompt('Share this Client Review Link:', link);
                    });
                });
        }

        function updateRoomUi(members = []) {
            const disc = document.getElementById('room-disconnected-ui');
            const conn = document.getElementById('room-connected-ui');
            const badge = document.getElementById('room-id-badge');
            const memLbl = document.getElementById('room-members-lbl');
            const shareBtn = document.getElementById('btn-share-client-link');
            if (activeRoomId) {
                disc.style.display = 'none';
                conn.style.display = 'flex';
                badge.textContent = activeRoomId;
                const names = (members || []).map(m => m.is_host ? `${m.user} (Host)` : m.user).join(', ');
                memLbl.textContent = `👥 ${(members || []).length}/5${names ? ': ' + names : ''}`;
                if (shareBtn) shareBtn.style.display = canShareClientLink ? 'block' : 'none';
            } else {
                disc.style.display = 'flex';
                conn.style.display = 'none';
                if (shareBtn) shareBtn.style.display = 'none';
                document.getElementById('room-missing-banner').style.display = 'none';
            }
        }

        function createReviewRoom() {
            const stMsg = document.getElementById('room-status-msg');
            stMsg.textContent = 'Creating room on Relay...';
            fetch('/api/room/create', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ client_id: roomClientId, state: collectLocalRoomState() })
            })
            .then(r => r.json())
            .then(res => {
                if (!res.ok) {
                    stMsg.textContent = res.error || 'Relay unavailable';
                    alert(res.error || 'Could not create room. Check Relay connection.');
                    return;
                }
                activeRoomId = res.room_id;
                lastRoomSeq = res.seq || 0;
                lastAppliedStrokeCount = 0;
                roomPollAbort = false;
                stMsg.textContent = 'Live Sync Active (Relay)';
                updateRoomUi(res.members || []);
                pollRoomLoop();
            })
            .catch(e => { stMsg.textContent = 'Error'; alert('Relay error: ' + e); });
        }

        function joinReviewRoom() {
            const inp = document.getElementById('join-room-input');
            const rid = (inp.value || '').trim().toUpperCase();
            if (!rid) { alert('Enter a Room ID to join.'); return; }
            const stMsg = document.getElementById('room-status-msg');
            stMsg.textContent = `Joining ${rid}...`;
            fetch('/api/room/join', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ room_id: rid, client_id: roomClientId })
            })
            .then(r => r.json())
            .then(res => {
                if (!res.ok) {
                    stMsg.textContent = res.error || 'Join failed';
                    alert(res.error || 'Could not join room.');
                    return;
                }
                activeRoomId = res.room_id;
                lastRoomSeq = res.seq || 0;
                lastAppliedStrokeCount = 0;
                roomPollAbort = false;
                stMsg.textContent = 'Live Sync Active (Relay)';
                updateRoomUi(res.members || []);
                if (res.state) applyRemoteRoomState(res.state);
                if (Array.isArray(res.strokes)) applyRemoteStrokes(res.strokes);
                pollRoomLoop();
            })
            .catch(e => { stMsg.textContent = 'Error'; alert('Relay error: ' + e); });
        }

        function leaveReviewRoom() {
            if (!activeRoomId) return;
            const rid = activeRoomId;
            activeRoomId = '';
            roomPollAbort = true;
            updateRoomUi([]);
            document.getElementById('room-status-msg').textContent = 'Disconnected';
            fetch('/api/room/leave', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ room_id: rid, client_id: roomClientId })
            }).catch(() => {});
        }

        function copyRoomId() {
            if (!activeRoomId) return;
            navigator.clipboard.writeText(activeRoomId).then(() => {
                const st = document.getElementById('room-status-msg');
                st.textContent = `Copied ${activeRoomId}!`;
                setTimeout(() => { if (activeRoomId) st.textContent = 'Live Sync Active (Relay)'; }, 1800);
            });
        }

        function openSyncManagerFromRoom() {
            fetch('/api/open_sync_manager', { method: 'POST' })
                .then(r => r.json())
                .then(res => {
                    if (res.ok && res.url) window.open(res.url, '_blank');
                    else alert(res.error || 'Could not launch Sync Manager.');
                })
                .catch(e => alert('Error launching Sync Manager: ' + e));
        }

        function findLocalMediaByEntry(seq, shot, key, name) {
            const shotObj = (projectData[seq] || {})[shot];
            if (!shotObj) return null;
            const buckets = ['render', 'fbook', 'roto', 'plate_mov', 'plate', 'ref', 'seq_edit'];
            for (const b of buckets) {
                const arr = shotObj[b] || [];
                for (const m of arr) {
                    if (key && mediaKey(m) === key) return m;
                }
            }
            for (const b of buckets) {
                const arr = shotObj[b] || [];
                for (const m of arr) {
                    if (name && m.name === name) return m;
                }
            }
            return null;
        }

        function applyRemoteStrokes(strokes) {
            if (!Array.isArray(strokes)) return;
            storedStrokes = strokes.slice();
            lastAppliedStrokeCount = strokes.length;
            redrawAllStrokes();
        }

        async function applyRemoteRoomState(st) {
            if (!st || st.updated_by === roomClientId) return;
            applyingRemoteState = true;
            try {
                const items = Array.isArray(st.items) ? st.items : [];
                const resolved = [];
                const missingList = [];
                for (const it of items) {
                    const m = findLocalMediaByEntry(it.seq, it.shot, it.key, it.name);
                    if (m) {
                        m.seq = it.seq;
                        m.shot = it.shot;
                        resolved.push({ seqName: it.seq, shotName: it.shot, media: m });
                    } else if (it.seq && it.shot) {
                        missingList.push(`${it.seq}/${it.shot} (${it.name || 'media'})`);
                    }
                }

                const banner = document.getElementById('room-missing-banner');
                if (missingList.length > 0) {
                    document.getElementById('room-missing-text').textContent =
                        `⚠ Shot not available on your machine: ${missingList.slice(0, 2).join(', ')}${missingList.length > 2 ? '...' : ''}`;
                    banner.style.display = 'flex';
                } else {
                    banner.style.display = 'none';
                }

                const mediaSig = JSON.stringify({
                    isCutMode: !!st.isCutMode,
                    compareMode: st.compareMode || 'single',
                    keys: items.map(x => `${x.seq}/${x.shot}:${x.key}`)
                });

                if (mediaSig !== lastAppliedStateSig && resolved.length > 0) {
                    lastAppliedStateSig = mediaSig;
                    activeSeq = st.seq || resolved[0].seqName;
                    activeShot = st.shot || resolved[0].shotName;
                    if (st.isCutMode) {
                        await launchCutPlaylist(resolved);
                    } else {
                        isCutMode = false;
                        compareMode = st.compareMode || 'single';
                        document.querySelectorAll('#btn-single, #btn-side, #btn-wipe').forEach(btn => btn.classList.remove('active'));
                        const modeBtn = document.getElementById(`btn-${compareMode}`);
                        if (modeBtn) modeBtn.classList.add('active');
                        selectedVersionsForCompare = resolved.map(r => r.media);
                        updatePlayerLayout();
                    }
                }

                if (typeof st.currentFps === 'number' && st.currentFps > 0) {
                    currentFps = st.currentFps;
                    const fpsIn = document.getElementById('fps-input');
                    if (fpsIn) fpsIn.value = currentFps;
                }
                if (st.playMode) {
                    playMode = st.playMode;
                    const pmEl = document.getElementById('play-mode');
                    if (pmEl) pmEl.value = playMode;
                }
                if (typeof st.wipePercent === 'number' && compareMode === 'wipe') {
                    const ws = document.getElementById('wipe-slider');
                    if (ws) ws.value = st.wipePercent;
                    updateWipe(st.wipePercent);
                }
                if (typeof st.scale === 'number') {
                    scale = st.scale;
                    const mr = getMediaContentRect();
                    if (typeof st.panXNorm === 'number' && typeof st.panYNorm === 'number') {
                        panX = st.panXNorm * (mr.w || 1);
                        panY = st.panYNorm * (mr.h || 1);
                    } else {
                        panX = st.panX || 0;
                        panY = st.panY || 0;
                    }
                    applyTransform(false);
                }
                if (typeof st.playDirection === 'number') playDirection = st.playDirection;

                if (typeof st.currentFrameIndex === 'number' && maxFrames > 0) {
                    const driftLimit = st.isPlaying ? Math.max(15, currentFps * 0.75) : 0;
                    if (Math.abs(currentFrameIndex - st.currentFrameIndex) > driftLimit) {
                        updateAllFrames(Math.min(st.currentFrameIndex, maxFrames - 1));
                    }
                }
                if (st.isPlaying && !isPlaying && maxFrames > 1) {
                    startPlayback();
                } else if (!st.isPlaying && isPlaying) {
                    stopPlayback();
                }
            } finally {
                applyingRemoteState = false;
            }
        }

        function toggleHealthHud() {
            const hud = document.getElementById('conn-health-hud');
            const btn = document.getElementById('btn-health-hud');
            if (!hud) return;
            const hidden = hud.style.display === 'none';
            hud.style.display = hidden ? 'block' : 'none';
            if (btn) btn.classList.toggle('active', hidden);
        }

        function updateHealthHud(statusMode, pingMs, memberCount) {
            const st = document.getElementById('health-status-lbl');
            const pg = document.getElementById('health-ping');
            const rm = document.getElementById('health-room');
            const fp = document.getElementById('health-fps');
            if (st) {
                if (statusMode === 'connected') { st.textContent = '🟢 Room Connected'; st.style.color = '#4ade80'; }
                else if (statusMode === 'error') { st.textContent = '🔴 Relay Error'; st.style.color = '#f87171'; }
                else { st.textContent = '⚪ Local Review'; st.style.color = '#94a3b8'; }
            }
            if (pg) pg.textContent = (typeof pingMs === 'number') ? `${pingMs} ms` : '-- ms';
            if (rm) rm.textContent = activeRoomId ? `${activeRoomId} (${memberCount || 1}/5)` : 'None';
            if (fp) fp.textContent = `${currentFps} fps`;
        }

        async function pollRoomLoop() {
            while (activeRoomId && !roomPollAbort) {
                const t0 = performance.now();
                try {
                    const resp = await fetch(`/api/room/poll?room_id=${encodeURIComponent(activeRoomId)}&client_id=${encodeURIComponent(roomClientId)}&since=${lastRoomSeq}`);
                    const rtt = Math.round(performance.now() - t0);
                    const res = await resp.json();
                    if (!activeRoomId || roomPollAbort) break;
                    if (!res.ok) {
                        if (resp.status === 404) {
                            alert(res.error || 'Review room closed.');
                            leaveReviewRoom();
                            break;
                        }
                    } else {
                        if (res.seq > lastRoomSeq) lastRoomSeq = res.seq;
                        const mems = res.members || [];
                        updateRoomUi(mems);
                        updateHealthHud('connected', rtt, mems.length);
                        if (res.state) await applyRemoteRoomState(res.state);
                        if (Array.isArray(res.strokes)) applyRemoteStrokes(res.strokes);
                    }
                } catch (e) {
                    updateHealthHud('error', null, 0);
                    await new Promise(r => setTimeout(r, 800));
                }
            }
            if (!activeRoomId) updateHealthHud('local', null, 0);
        }

        async function launchCutPlaylist(items) {
            if (!items || !items.length) {
                alert("No media found to play in Cut.");
                return;
            }
            stopPlayback();
            clearUI();
            isCutMode = true;
            cutPlaylist = items;
            cutSegments = [];
            lastCutSegIdx = -1;
            compareMode = 'single';
            document.querySelectorAll('#btn-single, #btn-side, #btn-wipe').forEach(btn => btn.classList.remove('active'));
            document.getElementById('btn-single').classList.add('active');
            setDrawMode('none');

            const zoomEl = document.getElementById('zoom-container');
            zoomEl.className = '';
            document.getElementById('wipe-slider').style.display = 'none';
            document.getElementById('wipe-line').style.display = 'none';
            for (let i = 0; i < 6; i++) {
                const l = document.getElementById(`media-${i}`);
                l.className = 'media-layer';
                l.style.display = (i === 0) ? 'flex' : 'none';
                l.style.clipPath = 'none';
                l.innerHTML = '';
            }

            const layer0 = document.getElementById('media-0');
            cutSeqImg = document.createElement('img');
            cutSeqImg.style.display = 'none';
            layer0.appendChild(cutSeqImg);

            // Preload video metadata so unified timeline has exact frame counts
            const metaPromises = items.map(it => new Promise(resolve => {
                if (it.media.type !== 'video') { resolve(null); return; }
                const vid = document.createElement('video');
                vid.src = '/' + encodePath(it.media.path);
                vid.muted = true;
                vid.preload = 'auto';
                vid.style.display = 'none';
                layer0.appendChild(vid);
                const done = () => resolve(vid);
                vid.addEventListener('loadedmetadata', done, { once: true });
                vid.addEventListener('error', done, { once: true });
                setTimeout(done, 2000);
            }));

            const vids = await Promise.all(metaPromises);
            let cursor = 0;
            let allSeqFrames = [];
            items.forEach((it, idx) => {
                const vidEl = vids[idx];
                let len = 1;
                if (it.media.type === 'video') {
                    len = (vidEl && vidEl.duration) ? Math.max(1, Math.floor(vidEl.duration * currentFps)) : 100;
                } else if (it.media.type === 'sequence') {
                    len = Math.max(1, it.media.frames.length);
                    if (len === 1) len = Math.max(12, Math.round(currentFps));
                    allSeqFrames.push(...it.media.frames.slice(0, maxCacheFrames));
                }
                cutSegments.push({
                    seqName: it.seqName || '',
                    shotName: it.shotName || '',
                    media: it.media,
                    vidEl,
                    startGlobal: cursor,
                    endGlobal: cursor + len - 1,
                    len
                });
                cursor += len;
            });

            maxFrames = cursor;
            document.getElementById('timeline-slider').max = Math.max(0, maxFrames - 1);
            updateFilters();

            // Pre-cache all sequence frames across the entire cut
            if (allSeqFrames.length > 0) {
                activeCacheSession++;
                const sess = activeCacheSession;
                const pBar = document.getElementById('cache-bar');
                let loaded = 0;
                const total = Math.min(allSeqFrames.length, maxCacheFrames);
                pBar.style.width = '0%';
                for (let i = 0; i < total; i++) {
                    const fp = allSeqFrames[i];
                    if (!imageCache[fp]) {
                        const im = new Image();
                        im.onload = im.onerror = () => {
                            if (sess !== activeCacheSession) return;
                            loaded++;
                            pBar.style.width = `${(loaded / total) * 100}%`;
                        };
                        im.src = '/' + encodePath(fp);
                        imageCache[fp] = im;
                    } else {
                        loaded++;
                        pBar.style.width = `${(loaded / total) * 100}%`;
                    }
                }
            }

            currentFrameIndex = 0;
            playDirection = 1;
            updateAllFrames(0);
            startPlayback();
            scheduleRoomStatePush(true);
        }

        function playSelectedCut() {
            if (!checkedCutItems || checkedCutItems.length === 0) {
                alert("Check one or more daily versions first to play them in Cut.");
                return;
            }
            launchCutPlaylist(checkedCutItems.map(x => ({ seqName: x.seq, shotName: x.shot, media: x.media })));
        }

        function playSequenceCut(seqName) {
            const seqChecked = checkedCutItems.filter(x => x.seq === seqName);
            let items = [];
            if (seqChecked.length > 0) {
                items = seqChecked.map(x => ({ seqName: x.seq, shotName: x.shot, media: x.media }));
            } else {
                const seqObj = projectData[seqName] || {};
                const shotNames = Object.keys(seqObj).filter(s => s !== '[Sequence Edits]').sort((a,b) => a.localeCompare(b, undefined, {numeric: true}));
                for (const shot of shotNames) {
                    const mediaObj = seqObj[shot];
                    let latest = null;
                    if (mediaObj.render && mediaObj.render.length > 0) latest = mediaObj.render[mediaObj.render.length - 1];
                    else if (mediaObj.fbook && mediaObj.fbook.length > 0) latest = mediaObj.fbook[mediaObj.fbook.length - 1];
                    else if (mediaObj.roto && mediaObj.roto.length > 0) latest = mediaObj.roto[mediaObj.roto.length - 1];
                    else if (mediaObj.plate_mov && mediaObj.plate_mov.length > 0) latest = mediaObj.plate_mov[mediaObj.plate_mov.length - 1];
                    else if (mediaObj.plate && mediaObj.plate.length > 0) latest = mediaObj.plate[mediaObj.plate.length - 1];
                    else if (mediaObj.ref && mediaObj.ref.length > 0) latest = mediaObj.ref[mediaObj.ref.length - 1];
                    if (latest) items.push({ seqName: seqName, shotName: shot, media: latest });
                }
            }
            launchCutPlaylist(items);
        }

        // --- COMMENTS & ANNOTATIONS SYNCED WITH SHOT TRACKER ---
        const _panelPrevWidths = {};
        function toggleSidePanel(panelId, splitterId, btnId) {
            const p = document.getElementById(panelId);
            const s = document.getElementById(splitterId);
            const btn = document.getElementById(btnId);
            if (!p) return;
            const collapsed = p.classList.toggle('panel-collapsed');
            if (s) s.style.display = collapsed ? 'none' : 'block';
            if (btn) btn.classList.toggle('active', !collapsed);
            if (!collapsed && panelId === 'comments-panel') {
                refreshComments();
            }
        }

        function toggleExpandPanel(panelId, expandedWidth) {
            const p = document.getElementById(panelId);
            if (!p) return;
            const wasCollapsed = p.classList.contains('panel-collapsed');
            if (wasCollapsed) {
                p.classList.remove('panel-collapsed');
                if (panelId === 'comments-panel') {
                    const s3 = document.getElementById('splitter-3');
                    const b3 = document.getElementById('btn-comments');
                    if (s3) s3.style.display = 'block';
                    if (b3) b3.classList.add('active');
                    refreshComments();
                }
            }
            if (p.getAttribute('data-expanded') === '1') {
                p.style.width = _panelPrevWidths[panelId] || '';
                p.removeAttribute('data-expanded');
            } else {
                _panelPrevWidths[panelId] = p.style.width || (p.getBoundingClientRect().width + 'px');
                p.style.width = expandedWidth;
                p.setAttribute('data-expanded', '1');
            }
        }

        function refreshComments(force=false) {
            const panel = document.getElementById('comments-panel');
            const lbl = document.getElementById('comments-shot-label');
            const list = document.getElementById('comments-list');
            if (!force && panel && panel.classList.contains('panel-collapsed')) {
                return;
            }
            if (!activeSeq || !activeShot || activeShot === '[Sequence Edits]') {
                lbl.innerText = 'Select a shot to view/post notes.';
                list.innerHTML = '<div class="empty-state">No shot selected.</div>';
                return;
            }
            lbl.innerText = `Shot Tracker Sync: ${activeSeq} / ${activeShot}`;
            fetch(`/api/comments?seq=${encodeURIComponent(activeSeq)}&shot=${encodeURIComponent(activeShot)}`)
                .then(r => r.json())
                .then(data => {
                    const notes = data.comments || [];
                    if (notes.length === 0) {
                        list.innerHTML = '<div class="empty-state">No notes yet in Shot Tracker.</div>';
                        return;
                    }
                    list.innerHTML = '';
                    notes.forEach(n => {
                        const card = document.createElement('div');
                        card.className = 'comment-card';
                        const attHtml = n.attachment
                            ? `<img class="comment-att" src="/api/attachment/${encodeURIComponent(n.attachment)}" onclick="window.open(this.src, '_blank')" title="${n.attachment_caption || 'Annotation'}">`
                            : '';
                        const desigBadge = n.author_designation ? `<span class="desig-badge">${n.author_designation}</span>` : '';
                        card.innerHTML = `
                            <div class="comment-head">
                                <span>${n.author_display || n.author || 'artist'}${desigBadge}</span>
                                <span class="comment-time">${n.timestamp || ''}</span>
                            </div>
                            <div class="comment-text"></div>
                            ${attHtml}
                        `;
                        card.querySelector('.comment-text').textContent = n.text || '';
                        list.appendChild(card);
                    });
                    list.scrollTop = list.scrollHeight;
                })
                .catch(() => {
                    list.innerHTML = '<div class="empty-state">Could not load Shot Tracker notes.</div>';
                });
        }

        function captureAnnotatedFrameDataUrl() {
            try {
                const layer = document.getElementById('media-0');
                const srcEl = layer ? (layer.querySelector('img') || layer.querySelector('video')) : null;
                const w = canvas.width || 640;
                const h = canvas.height || 360;
                const out = document.createElement('canvas');
                out.width = w;
                out.height = h;
                const octx = out.getContext('2d');
                octx.fillStyle = '#111';
                octx.fillRect(0, 0, w, h);
                if (srcEl) {
                    const natW = srcEl.videoWidth || srcEl.naturalWidth || w;
                    const natH = srcEl.videoHeight || srcEl.naturalHeight || h;
                    if (natW > 0 && natH > 0) {
                        const ratio = Math.min(w / natW, h / natH);
                        const dw = natW * ratio, dh = natH * ratio;
                        octx.drawImage(srcEl, (w - dw) / 2, (h - dh) / 2, dw, dh);
                    }
                }
                octx.drawImage(canvas, 0, 0, w, h);
                return out.toDataURL('image/png');
            } catch (e) {
                return '';
            }
        }

        function postCommentToTracker() {
            if (!activeSeq || !activeShot || activeShot === '[Sequence Edits]') {
                alert("Please select a shot first.");
                return;
            }
            const inp = document.getElementById('comment-input');
            const text = (inp.value || '').trim();
            const includeDraw = document.getElementById('include-drawing-chk').checked;
            const frameTxt = document.getElementById('master-counter').innerText || '';
            const verName = (activeMedias[0] && activeMedias[0].name) ? activeMedias[0].name : '';
            const dataUrl = includeDraw ? captureAnnotatedFrameDataUrl() : '';
            if (!text && !dataUrl) {
                alert("Enter a note or enable 'Attach Frame + Drawing'.");
                return;
            }

            const pWrap = document.getElementById('upload-progress-wrap');
            const pBar = document.getElementById('upload-progress-bar');
            const pTxt = document.getElementById('upload-status-text');
            const postBtn = document.getElementById('post-note-btn');

            pWrap.style.display = 'block';
            pBar.style.width = '10%';
            pTxt.style.color = '#38bdf8';
            pTxt.innerText = dataUrl ? 'Uploading annotation image & note...' : 'Syncing note to Shot Tracker...';
            postBtn.disabled = true;

            const payload = JSON.stringify({
                seq: activeSeq,
                shot: activeShot,
                text: text || `[Annotation on ${verName} @ ${frameTxt}]`,
                frame_label: `${verName} (Frame ${frameTxt})`,
                annotation_data_url: dataUrl
            });

            const xhr = new XMLHttpRequest();
            xhr.open('POST', '/api/comments', true);
            xhr.setRequestHeader('Content-Type', 'application/json');
            xhr.upload.onprogress = (ev) => {
                if (ev.lengthComputable) {
                    const pct = Math.min(60, Math.round((ev.loaded / ev.total) * 60));
                    pBar.style.width = pct + '%';
                    if (pct >= 55 && dataUrl) {
                        pTxt.innerText = 'Uploading image & note to Google Drive / Shot Tracker...';
                        pBar.style.width = '78%';
                    }
                }
            };
            xhr.onload = () => {
                postBtn.disabled = false;
                try {
                    const res = JSON.parse(xhr.responseText || '{}');
                    if (xhr.status === 200 && res.ok) {
                        pBar.style.width = '100%';
                        pTxt.style.color = '#4ade80';
                        if (res.cloud_synced) {
                            pTxt.innerText = res.uploaded_image
                                ? '✓ Annotation image & note synced to Google Drive!'
                                : '✓ Note synced to Google Drive & Shot Tracker!';
                        } else {
                            pTxt.innerText = '✓ Saved to Local Shot Tracker!';
                        }
                        inp.value = '';
                        refreshComments();
                        setTimeout(() => { pWrap.style.display = 'none'; }, 2800);
                    } else {
                        pBar.style.width = '100%';
                        pTxt.style.color = '#f87171';
                        pTxt.innerText = '✗ ' + (res.error || 'Failed to sync note.');
                    }
                } catch (e) {
                    pTxt.style.color = '#f87171';
                    pTxt.innerText = '✗ Invalid server response.';
                }
            };
            xhr.onerror = () => {
                postBtn.disabled = false;
                pTxt.style.color = '#f87171';
                pTxt.innerText = '✗ Network error while uploading.';
            };
            xhr.send(payload);
        }
    </script>
</body>
</html>
"""

def _find_ffmpeg():
    pipe_dir = os.path.dirname(os.path.abspath(__file__))
    for pat in (
        os.path.join(pipe_dir, "ffmpeg-*", "bin", "ffmpeg.exe"),
        os.path.join(pipe_dir, "ffmpeg", "bin", "ffmpeg.exe"),
        os.path.join(pipe_dir, "ffmpeg.exe"),
    ):
        matches = glob.glob(pat)
        if matches and os.path.isfile(matches[0]):
            return matches[0]
    return shutil.which("ffmpeg")


FFMPEG_BIN = _find_ffmpeg()


class ReviewHandler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=PROJECT_DIR, **kwargs)

    def _get_hdr_proxy_bytes(self, rel_url_path):
        clean_rel = urllib.parse.unquote(rel_url_path).lstrip("/")
        abs_proj = os.path.abspath(PROJECT_DIR)
        src_path = os.path.abspath(os.path.join(abs_proj, clean_rel))
        if os.path.commonpath([abs_proj, src_path]) != abs_proj or not os.path.isfile(src_path):
            return None, "File not found"
        if not FFMPEG_BIN:
            return None, "ffmpeg not found for EXR/TIFF preview"

        stat = os.stat(src_path)
        cache_dir = os.path.join(abs_proj, ".projectconfig", "_review_proxy")
        os.makedirs(cache_dir, exist_ok=True)
        key = hashlib.sha1(f"{clean_rel}|{stat.st_mtime_ns}|{stat.st_size}".encode("utf-8")).hexdigest()
        proxy_jpg = os.path.join(cache_dir, f"{key}.jpg")

        if not os.path.isfile(proxy_jpg):
            ext = os.path.splitext(src_path)[1].lower()
            kwargs = {"capture_output": True}
            if os.name == "nt":
                kwargs["creationflags"] = 0x08000000
            cmds = []
            if ext == ".exr":
                cmds.append([FFMPEG_BIN, "-y", "-loglevel", "error", "-apply_trc", "iec61966_2_1", "-i", src_path, "-frames:v", "1", "-q:v", "3", proxy_jpg])
            cmds.append([FFMPEG_BIN, "-y", "-loglevel", "error", "-i", src_path, "-frames:v", "1", "-q:v", "3", proxy_jpg])

            ok = False
            for cmd in cmds:
                res = subprocess.run(cmd, **kwargs)
                if res.returncode == 0 and os.path.isfile(proxy_jpg) and os.path.getsize(proxy_jpg) > 0:
                    ok = True
                    break
            if not ok:
                return None, "Failed to transcode EXR/TIFF frame"

        with open(proxy_jpg, "rb") as f:
            return f.read(), ""

    def _serve_hdr_proxy(self, rel_url_path):
        data, err = self._get_hdr_proxy_bytes(rel_url_path)
        if data is None:
            self.send_error(404 if err == "File not found" else 500, err)
            return
        self.send_response(200)
        self.send_header("Content-type", "image/jpeg")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "max-age=3600")
        self.end_headers()
        self.wfile.write(data)

    def _get_cloud_cfg(self):
        scfg_path = os.path.join(PROJECT_DIR, ".projectconfig", "storage_config.json")
        if os.path.isfile(scfg_path) and studio_config is not None:
            try:
                with open(scfg_path, "r", encoding="utf-8") as f:
                    scfg = json.load(f)
                if isinstance(scfg, dict) and scfg.get("mode") in ("gdrive", "gdrive_link"):
                    wurl = (scfg.get("webapp_url") or "").strip()
                    fid = studio_config.extract_gdrive_folder_id(scfg.get("gdrive_folder_link") or scfg.get("gdrive_folder_id") or "")
                    if wurl and fid:
                        return wurl, fid
            except Exception:
                pass
        return "", ""

    def _load_user_designations(self):
        """Returns {username_lower: designation_str} from tracker_users.json (cloud/local)."""
        users_db = {}
        local_users = os.path.join(PROJECT_DIR, ".projectconfig", "tracker_users.json")
        if os.path.isfile(local_users):
            try:
                with open(local_users, "r", encoding="utf-8") as f:
                    raw = json.load(f)
                if isinstance(raw, dict):
                    users_db = raw.get("users") if isinstance(raw.get("users"), dict) else raw
            except Exception:
                pass
        if not users_db:
            wurl, fid = self._get_cloud_cfg()
            if wurl and fid and studio_config is not None:
                try:
                    res = studio_config.studio_cloud_request("read_json", {"file": "tracker_users.json"}, webapp_url=wurl, folder_id=fid, timeout=10)
                    raw = res.get("data")
                    if isinstance(raw, dict):
                        users_db = raw.get("users") if isinstance(raw.get("users"), dict) else raw
                except Exception:
                    pass

        out = {}
        for uname, rec in (users_db or {}).items():
            if not isinstance(rec, dict):
                continue
            role = (rec.get("role") or rec.get("designation") or "").strip()
            is_adm = bool(rec.get("is_admin", False))
            if is_adm and (not role or role.lower() == "admin"):
                desig = "Admin"
            elif is_adm:
                desig = f"{role} • Admin"
            elif role:
                rlow = role.lower()
                if any(k in rlow for k in ("artist", "supervisor", "admin", "lead", "td", "director")):
                    desig = role
                else:
                    desig = f"{role} Artist"
            else:
                desig = "Artist"
            out[str(uname).strip().lower()] = desig
        return out

    @staticmethod
    def _resolve_designation(username, user_map, fallback_dept=""):
        u = (username or "").strip().lower()
        if u and u in user_map:
            return user_map[u]
        if fallback_dept:
            return f"{fallback_dept.upper()} Artist" if fallback_dept.lower() in ("fx", "mm") else f"{fallback_dept.title()} Artist"
        return "Artist"

    def _load_tracker_db(self):
        cfg_dir = os.path.join(PROJECT_DIR, ".projectconfig")
        local_tracker = os.path.join(cfg_dir, "tracker.json")
        wurl, fid = self._get_cloud_cfg()
        if wurl and fid and studio_config is not None:
            try:
                tfile = studio_config.get_project_tracker_filename(os.path.basename(os.path.abspath(PROJECT_DIR)))
                res = studio_config.studio_cloud_request("read_json", {"file": tfile}, webapp_url=wurl, folder_id=fid, timeout=12)
                if not isinstance(res.get("data"), dict) and tfile != "tracker.json":
                    res = studio_config.studio_cloud_request("read_json", {"file": "tracker.json"}, webapp_url=wurl, folder_id=fid, timeout=12)
                if isinstance(res.get("data"), dict):
                    os.makedirs(cfg_dir, exist_ok=True)
                    with open(local_tracker, "w", encoding="utf-8") as tf:
                        json.dump(res["data"], tf, indent=2)
                    return res["data"]
            except Exception:
                pass
        if os.path.isfile(local_tracker):
            try:
                with open(local_tracker, "r", encoding="utf-8") as f:
                    d = json.load(f)
                if isinstance(d, dict):
                    return d
            except Exception:
                pass
        return {}

    def _send_json(self, code, obj):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    _ROOM_BRIDGES = {}
    _ROOM_BRIDGE_LOCK = threading.Lock()

    def _load_users_raw(self):
        local_users = os.path.join(PROJECT_DIR, ".projectconfig", "tracker_users.json")
        users_db = {}
        if os.path.isfile(local_users):
            try:
                with open(local_users, "r", encoding="utf-8") as f:
                    raw = json.load(f)
                if isinstance(raw, dict):
                    users_db = raw.get("users") if isinstance(raw.get("users"), dict) else raw
            except Exception:
                pass
        if not users_db:
            wurl, fid = self._get_cloud_cfg()
            if wurl and fid and studio_config is not None:
                try:
                    res = studio_config.studio_cloud_request("read_json", {"file": "tracker_users.json"}, webapp_url=wurl, folder_id=fid, timeout=10)
                    raw = res.get("data")
                    if isinstance(raw, dict):
                        users_db = raw.get("users") if isinstance(raw.get("users"), dict) else raw
                except Exception:
                    pass
        return users_db if isinstance(users_db, dict) else {}

    def _start_room_media_bridge(self, room_id):
        base = self._get_relay_base_url()
        if not base or not room_id:
            return
        with self._ROOM_BRIDGE_LOCK:
            if room_id in self._ROOM_BRIDGES:
                return
            stop_evt = threading.Event()
            self._ROOM_BRIDGES[room_id] = stop_evt

        def _worker():
            import urllib.request
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({})) if ("127.0.0.1" in base or "localhost" in base) else urllib.request.build_opener()
            while not stop_evt.is_set():
                try:
                    poll_url = f"{base}/relay/review/media_poll?room_id={urllib.parse.quote(room_id)}"
                    with opener.open(poll_url, timeout=20) as resp:
                        if resp.status == 204:
                            continue
                        job = json.loads(resp.read().decode("utf-8"))
                    req_id = job.get("req_id") or ""
                    rel_path = (job.get("path") or "").replace("\\", "/").lstrip("/")
                    abs_proj = os.path.abspath(PROJECT_DIR)
                    src_path = os.path.abspath(os.path.join(abs_proj, rel_path))
                    status = 200
                    ctype = "application/octet-stream"
                    body = b""
                    if os.path.commonpath([abs_proj, src_path]) != abs_proj or not os.path.isfile(src_path):
                        status = 404
                    else:
                        ext = os.path.splitext(src_path)[1].lower()
                        if ext in (".exr", ".tiff", ".tif"):
                            b_jpg, _ = self._get_hdr_proxy_bytes(rel_path)
                            if b_jpg is not None:
                                body = b_jpg
                                ctype = "image/jpeg"
                            else:
                                status = 500
                        else:
                            ctype = mimetypes.guess_type(src_path)[0] or "application/octet-stream"
                            with open(src_path, "rb") as mf:
                                body = mf.read()
                    r_req = urllib.request.Request(
                        f"{base}/relay/review/media_reply",
                        data=body,
                        headers={
                            "X-Room-Id": room_id,
                            "X-Req-Id": req_id,
                            "X-Reply-Status": str(status),
                            "X-Reply-Content-Type": ctype,
                        },
                        method="POST",
                    )
                    opener.open(r_req, timeout=20).close()
                except Exception:
                    if stop_evt.is_set():
                        break
                    import time
                    time.sleep(0.6)

        for _ in range(4):
            threading.Thread(target=_worker, daemon=True).start()

    def _stop_room_media_bridge(self, room_id):
        with self._ROOM_BRIDGE_LOCK:
            evt = self._ROOM_BRIDGES.pop(room_id, None)
        if evt is not None:
            evt.set()

    def _get_relay_base_url(self):
        rurl = (os.environ.get("JARVIS_RELAY_URL") or "").strip().rstrip("/")
        if not rurl and studio_config is not None:
            try:
                rurl = (studio_config.get_relay_url() or "").strip().rstrip("/")
            except Exception:
                pass
        return rurl

    def _proxy_relay_request(self, method, relay_path, body_bytes=None, timeout=10):
        import urllib.request
        import urllib.error
        base = self._get_relay_base_url()
        if not base:
            self._send_json(503, {"ok": False, "error": "Relay URL is not configured. Configure Relay in Jarvis VFX Launcher."})
            return
        url = base + relay_path
        req = urllib.request.Request(url, data=body_bytes, method=method)
        if body_bytes is not None:
            req.add_header("Content-Type", "application/json")
        try:
            if "127.0.0.1" in base or "localhost" in base:
                resp = urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=timeout)
            else:
                resp = urllib.request.urlopen(req, timeout=timeout)
            with resp:
                raw = resp.read()
                self.send_response(resp.status)
                self.send_header("Content-type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
        except urllib.error.HTTPError as e:
            raw = e.read()
            self.send_response(e.code)
            self.send_header("Content-type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
        except Exception as e:
            self._send_json(502, {"ok": False, "error": f"Relay unreachable: {e}"})

    def _proxy_relay_get(self, parsed_path, query):
        sub = parsed_path[len('/api/room'):]
        user = (os.environ.get("VFX_USER") or os.environ.get("USERNAME") or os.environ.get("USER") or "artist").strip()
        q = query + (f"&user={urllib.parse.quote(user)}" if "user=" not in query else "")
        self._proxy_relay_request("GET", f"/relay/review{sub}?{q}", None, timeout=8)

    def do_GET(self):
        parsed = urllib.parse.urlsplit(self.path)
        parsed_path = parsed.path
        if parsed_path == '/':
            self.send_response(200)
            self.send_header("Content-type", "text/html")
            self.end_headers()
            self.wfile.write(HTML_UI.encode('utf-8'))
        elif parsed_path == '/api/room/share_info':
            user = (os.environ.get("VFX_USER") or os.environ.get("USERNAME") or os.environ.get("USER") or "artist").strip()
            users_raw = self._load_users_raw()
            u_rec = next((v for k, v in users_raw.items() if k.lower() == user.lower() and isinstance(v, dict)), {})
            role = (u_rec.get("role") or "").strip().lower()
            is_adm = bool(u_rec.get("is_admin", False))
            can_share = is_adm or any(k in role for k in ("admin", "supervisor", "production", "prod"))
            desig = self._resolve_designation(user, self._load_user_designations())
            self._send_json(200, {
                "ok": True,
                "user": user,
                "designation": desig,
                "can_share_link": can_share,
                "relay_url": self._get_relay_base_url(),
            })
        elif parsed_path.startswith('/api/room/'):
            self._proxy_relay_get(parsed_path, parsed.query)
        elif parsed_path == '/api/data':
            data = self.scan_project()
            self._send_json(200, data)
        elif parsed_path == '/api/playlists':
            pl_file = os.path.join(PROJECT_DIR, ".projectconfig", "playlists.json")
            pls = []
            if os.path.isfile(pl_file):
                try:
                    with open(pl_file, "r", encoding="utf-8") as pf:
                        loaded = json.load(pf)
                    if isinstance(loaded, dict) and isinstance(loaded.get("playlists"), list):
                        pls = loaded["playlists"]
                except Exception:
                    pls = []
            self._send_json(200, {"ok": True, "playlists": pls})
        elif parsed_path == '/api/comments':
            qs = urllib.parse.parse_qs(parsed.query)
            seq = (qs.get("seq") or [""])[0]
            shot = (qs.get("shot") or [""])[0]
            db = self._load_tracker_db()
            user_map = self._load_user_designations()
            rec = (db.get(seq) or {}).get(shot) if isinstance(db.get(seq), dict) else {}
            history = list(rec.get("note_history") or []) if isinstance(rec, dict) else []
            if not history and isinstance(rec, dict) and str(rec.get("notes") or "").strip():
                history = [{"author": "legacy", "author_display": "legacy", "timestamp": rec.get("updated_at", ""), "text": str(rec.get("notes")).strip(), "attachment": ""}]
            enriched = []
            for item in history:
                if isinstance(item, dict):
                    row = dict(item)
                    auth = row.get("author") or row.get("author_display") or ""
                    row["author_designation"] = self._resolve_designation(auth, user_map)
                    enriched.append(row)
            self._send_json(200, {"ok": True, "comments": enriched})
        elif parsed_path.startswith('/api/attachment/'):
            fname = os.path.basename(urllib.parse.unquote(parsed_path[len('/api/attachment/'):]))
            att_dir = os.path.join(PROJECT_DIR, ".projectconfig", "attachments")
            att_path = os.path.join(att_dir, fname)
            if not os.path.isfile(att_path):
                wurl, fid = self._get_cloud_cfg()
                if wurl and fid and studio_config is not None:
                    try:
                        res = studio_config.studio_cloud_request("get_media", {"subfolder": "attachments", "filename": fname}, webapp_url=wurl, folder_id=fid, timeout=15)
                        b64 = res.get("base64_data") or ""
                        if b64:
                            os.makedirs(att_dir, exist_ok=True)
                            with open(att_path, "wb") as af:
                                af.write(base64.b64decode(b64))
                    except Exception:
                        pass
            if not os.path.isfile(att_path):
                self.send_error(404, "Attachment not found")
                return
            with open(att_path, "rb") as af:
                raw = af.read()
            self.send_response(200)
            self.send_header("Content-type", "image/png" if fname.lower().endswith(".png") else "image/jpeg")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
        elif os.path.splitext(parsed_path)[1].lower() in ('.exr', '.tiff', '.tif'):
            self._serve_hdr_proxy(parsed_path)
        else:
            super().do_GET()

    def do_POST(self):
        if self.path == '/api/open_sync_manager':
            import socket
            port = 8083
            running = False
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.3):
                    running = True
            except OSError:
                running = False
            if not running:
                sync_script = os.path.join(_PIPE_DIR, "sync_manager.py")
                if not os.path.isfile(sync_script):
                    self._send_json(404, {"ok": False, "error": "sync_manager.py not found"})
                    return
                kwargs = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
                if os.name == "nt":
                    kwargs["creationflags"] = 0x08000000
                cmd = [sys.executable, "--run-tool", sync_script, PROJECT_DIR] if getattr(sys, "frozen", False) else [sys.executable, sync_script, PROJECT_DIR]
                subprocess.Popen(cmd, **kwargs)
            self._send_json(200, {"ok": True, "url": f"http://127.0.0.1:{port}"})
            return

        if self.path.startswith('/api/room/'):
            sub = self.path[len('/api/room'):]
            length = int(self.headers.get("Content-Length", "0") or "0")
            raw = self.rfile.read(length) if length > 0 else b"{}"
            try:
                obj = json.loads(raw.decode("utf-8") or "{}")
            except Exception:
                obj = {}
            user = (os.environ.get("VFX_USER") or os.environ.get("USERNAME") or os.environ.get("USER") or "artist").strip()
            obj.setdefault("user", user)
            if sub == "/create":
                obj["users"] = self._load_users_raw()
                # Intercept response to start Host Media Bridge for this room_id
                import urllib.request, urllib.error
                base = self._get_relay_base_url()
                if not base:
                    self._send_json(503, {"ok": False, "error": "Relay URL is not configured."})
                    return
                req = urllib.request.Request(base + "/relay/review/create", data=json.dumps(obj).encode("utf-8"), method="POST")
                req.add_header("Content-Type", "application/json")
                try:
                    opener = urllib.request.build_opener(urllib.request.ProxyHandler({})) if ("127.0.0.1" in base or "localhost" in base) else urllib.request.build_opener()
                    with opener.open(req, timeout=10) as resp:
                        rbytes = resp.read()
                        rdata = json.loads(rbytes.decode("utf-8"))
                    if rdata.get("ok") and rdata.get("room_id"):
                        self._start_room_media_bridge(rdata["room_id"])
                    self._send_json(200, rdata)
                except Exception as e:
                    self._send_json(502, {"ok": False, "error": f"Relay unreachable: {e}"})
                return
            if sub == "/leave" and obj.get("room_id"):
                self._stop_room_media_bridge(obj.get("room_id"))
            self._proxy_relay_request("POST", f"/relay/review{sub}", json.dumps(obj).encode("utf-8"), timeout=10)
            return

        if self.path == '/api/playlists':
            try:
                length = int(self.headers.get("Content-Length", "0") or "0")
                payload = json.loads(self.rfile.read(length).decode("utf-8"))
                pls = payload.get("playlists")
                if not isinstance(pls, list):
                    self._send_json(400, {"ok": False, "error": "playlists must be a list"})
                    return
                cfg_dir = os.path.join(PROJECT_DIR, ".projectconfig")
                os.makedirs(cfg_dir, exist_ok=True)
                with open(os.path.join(cfg_dir, "playlists.json"), "w", encoding="utf-8") as pf:
                    json.dump({"playlists": pls}, pf, indent=2)
                self._send_json(200, {"ok": True})
            except Exception as e:
                self._send_json(400, {"ok": False, "error": str(e)})
            return

        if self.path != '/api/comments':
            self.send_error(404, "Not found")
            return
        try:
            length = int(self.headers.get("Content-Length", "0") or "0")
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception as e:
            self._send_json(400, {"ok": False, "error": str(e)})
            return

        seq = (payload.get("seq") or "").strip()
        shot = (payload.get("shot") or "").strip()
        text = (payload.get("text") or "").strip()
        frame_label = (payload.get("frame_label") or "").strip()
        data_url = (payload.get("annotation_data_url") or "").strip()
        if not seq or not shot:
            self._send_json(400, {"ok": False, "error": "Sequence and Shot are required."})
            return

        user = (os.environ.get("VFX_USER") or os.environ.get("USERNAME") or os.environ.get("USER") or "artist").strip()
        now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")

        att_filename = ""
        if data_url.startswith("data:image/") and "," in data_url:
            try:
                raw_bytes = base64.b64decode(data_url.split(",", 1)[1])
                att_filename = f"review_{re.sub(r'[^a-zA-Z0-9_-]', '_', seq)}_{re.sub(r'[^a-zA-Z0-9_-]', '_', shot)}_{uuid.uuid4().hex[:8]}.png"
                att_dir = os.path.join(PROJECT_DIR, ".projectconfig", "attachments")
                os.makedirs(att_dir, exist_ok=True)
                with open(os.path.join(att_dir, att_filename), "wb") as af:
                    af.write(raw_bytes)
                wurl, fid = self._get_cloud_cfg()
                if wurl and fid and studio_config is not None:
                    studio_config.studio_cloud_request(
                        "upload_media",
                        {"subfolder": "attachments", "filename": att_filename, "mime_type": "image/png", "base64_data": base64.b64encode(raw_bytes).decode("ascii")},
                        webapp_url=wurl,
                        folder_id=fid,
                        timeout=20,
                    )
            except Exception:
                att_filename = ""

        db = self._load_tracker_db()
        seq_map = db.setdefault(seq, {})
        rec = seq_map.get(shot) if isinstance(seq_map.get(shot), dict) else {}
        rec.setdefault("status", "Not Started")
        rec.setdefault("frame_start", 1001)
        rec.setdefault("frame_end", 1100)
        rec.setdefault("assigned_to", "")
        rec.setdefault("assignments", [])
        rec.setdefault("due_date", "")
        rec.setdefault("thumbnail", "")
        rec.setdefault("activity_log", [])
        history = rec.get("note_history")
        if not isinstance(history, list):
            history = []
        history.append({
            "id": uuid.uuid4().hex[:10],
            "author": user,
            "author_display": user,
            "target_user": "",
            "mentions": [],
            "timestamp": now_str,
            "text": text,
            "attachment": att_filename,
            "attachment_caption": frame_label if att_filename else "",
        })
        rec["note_history"] = history
        rec["notes"] = text
        rec["updated_at"] = now_str
        rec["updated_by"] = user
        seq_map[shot] = rec

        cfg_dir = os.path.join(PROJECT_DIR, ".projectconfig")
        os.makedirs(cfg_dir, exist_ok=True)
        if studio_config is not None:
            studio_config.hide_path_windows(cfg_dir)
        with open(os.path.join(cfg_dir, "tracker.json"), "w", encoding="utf-8") as tf:
            json.dump(db, tf, indent=2)

        wurl, fid = self._get_cloud_cfg()
        cloud_synced = False
        if wurl and fid and studio_config is not None:
            try:
                studio_config.studio_cloud_request(
                    "patch_shot",
                    {"seq": seq, "shot": shot, "record": rec},
                    webapp_url=wurl,
                    folder_id=fid,
                    timeout=15,
                )
                cloud_synced = True
            except Exception:
                pass

        self._send_json(200, {"ok": True, "cloud_synced": cloud_synced, "uploaded_image": bool(att_filename)})

    @staticmethod
    def _extract_creator_and_time(full_path):
        fname = os.path.splitext(os.path.basename(full_path))[0]
        parent = os.path.basename(os.path.dirname(full_path))
        creator = ""
        dept_hint = ""
        for candidate in (fname, parent):
            m = re.search(r"_(fx|comp|anim|light|roto|mm|track|render|layout|model|rig)_([a-zA-Z0-9]+)_v\d+", candidate, re.IGNORECASE)
            if m:
                dept_hint = m.group(1)
                creator = m.group(2)
                break
            m2 = re.search(r"_([a-zA-Z0-9]+)_v\d+", candidate, re.IGNORECASE)
            if m2:
                creator = m2.group(1)
                break
        if not creator:
            creator = (os.environ.get("VFX_USER") or os.environ.get("USERNAME") or "artist").strip()
        try:
            ts = os.path.getmtime(full_path)
            created_at = datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")
        except Exception:
            created_at = ""
        return creator, dept_hint, created_at

    def get_media_from_dir(self, base_dir, user_map=None):
        media_list = []
        valid_exts = {'.mp4', '.mov', '.jpg', '.jpeg', '.png', '.exr', '.tiff', '.tif'}
        if user_map is None:
            user_map = {}
        
        if os.path.exists(base_dir):
            for root, dirs, files in os.walk(base_dir):
                files_by_ext = {}
                for f in files:
                    ext = os.path.splitext(f)[1].lower()
                    if ext in valid_exts:
                        files_by_ext.setdefault(ext, []).append(f)
                
                for ext in ['.mp4', '.mov']:
                    if ext in files_by_ext:
                        for f in files_by_ext[ext]:
                            full_f = os.path.join(root, f)
                            rel = os.path.relpath(full_f, PROJECT_DIR)
                            folder_name = os.path.basename(root)
                            creator, dept_hint, created_at = self._extract_creator_and_time(full_f)
                            desig = self._resolve_designation(creator, user_map, dept_hint)
                            media_list.append({ "type": "video", "path": rel, "name": f"{folder_name} ({f})", "creator": creator, "creator_designation": desig, "created_at": created_at })
                
                for ext in ['.jpg', '.jpeg', '.png', '.exr', '.tiff', '.tif']:
                    if ext in files_by_ext:
                        frames = sorted(files_by_ext[ext])
                        if frames:
                            rel_frames = [os.path.relpath(os.path.join(root, frm), PROJECT_DIR) for frm in frames]
                            folder_name = os.path.basename(root)
                            creator, dept_hint, created_at = self._extract_creator_and_time(os.path.join(root, frames[0]))
                            desig = self._resolve_designation(creator, user_map, dept_hint)
                            
                            def extract_frame_num(filename):
                                match = re.search(r'(\d+)\.[^.]+$', filename)
                                return match.group(1) if match else None
                                
                            start_f = extract_frame_num(frames[0])
                            end_f = extract_frame_num(frames[-1])
                            
                            ext_label = ext.upper().replace('.', '')
                            if start_f and end_f: name_display = f"{folder_name} ({start_f}-{end_f} {ext_label})"
                            else: name_display = f"{folder_name} ({len(frames)} frames {ext_label})"
                            
                            media_list.append({ "type": "sequence", "ext": ext, "name": name_display, "frames": rel_frames, "creator": creator, "creator_designation": desig, "created_at": created_at })
        
        media_list.sort(key=lambda x: x["name"])
        return media_list

    def scan_project(self):
        project_data = {}
        user_map = self._load_user_designations()
        try:
            for seq in os.listdir(PROJECT_DIR):
                seq_path = os.path.join(PROJECT_DIR, seq)
                if not os.path.isdir(seq_path) or seq.startswith('.'): continue
                
                project_data[seq] = {}
                
                seq_edit_dir = os.path.join(seq_path, "sequence_ref_edit")
                if os.path.exists(seq_edit_dir):
                    seq_edit_media = self.get_media_from_dir(seq_edit_dir, user_map)
                    if seq_edit_media:
                        project_data[seq]["[Sequence Edits]"] = {
                            "seq_edit": seq_edit_media, "fbook": [], "render": [], "roto": [], "plate": [], "plate_mov": [], "ref": []
                        }

                for shot in os.listdir(seq_path):
                    shot_path = os.path.join(seq_path, shot)
                    if not os.path.isdir(shot_path) or shot == "sequence_ref_edit": continue
                    
                    project_data[seq][shot] = {
                        "seq_edit": [], "fbook": [], "render": [], "roto": [], "plate": [], "plate_mov": [], "ref": []
                    }
                    
                    project_data[seq][shot]["fbook"] = self.get_media_from_dir(os.path.join(shot_path, "Houdini", "fbook"), user_map)
                    project_data[seq][shot]["render"] = self.get_media_from_dir(os.path.join(shot_path, "nuke", "render"), user_map)
                    project_data[seq][shot]["roto"] = self.get_media_from_dir(os.path.join(shot_path, "roto"), user_map)
                    project_data[seq][shot]["plate"] = self.get_media_from_dir(os.path.join(shot_path, "plate"), user_map)
                    project_data[seq][shot]["plate_mov"] = self.get_media_from_dir(os.path.join(shot_path, "plate_mov"), user_map)
                    project_data[seq][shot]["ref"] = self.get_media_from_dir(os.path.join(shot_path, "ref"), user_map)
                    
        except Exception as e:
            print(f"Error scanning project: {e}")
            
        return project_data

class ThreadedTCPServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    daemon_threads = True
    allow_reuse_address = True

if __name__ == "__main__":
    with ThreadedTCPServer(("127.0.0.1", PORT), ReviewHandler) as httpd:
        print(f"Serving project at http://127.0.0.1:{PORT}")
        httpd.serve_forever()