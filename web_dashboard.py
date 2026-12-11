#!/usr/bin/env python3
"""Lightweight zero-dependency web dashboard for data/station.db (no live camera feed).

Features:
  - Overview tab: summary cards, recent visits, BMP280 climate chart, runs, numbers, errors
  - Single Visit Detail view (#visit/<id>): full visit metadata, climate, checked toggle,
    and all photos captured during that visit
  - Photo Gallery tab (#photos): complete collection of visit photos & dataset captures
    with category filters and full-screen lightbox viewer
  - One-click CSV exports and JSON API (/api/summary, /api/visits/<id>, /api/photos)

Run on the Raspberry Pi:
  python3 web_dashboard.py --host 0.0.0.0 --port 8080
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import sqlite3
import sys
import time
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote, unquote, urlparse


TABLES = ("runs", "visits", "visit_photos", "climate", "numbers", "errors")
SHM_LIVE_FRAME = Path("/dev/shm/bird_live.jpg")
SHM_LIVE_HEARTBEAT = Path("/dev/shm/bird_stream_heartbeat")


HTML_PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Bird Station Dashboard</title>
<style>
  :root {
    --bg: #0f172a;
    --panel: #1e293b;
    --panel-2: #162033;
    --border: #334155;
    --text: #e2e8f0;
    --muted: #94a3b8;
    --accent: #38bdf8;
    --ok: #34d399;
    --warn: #fbbf24;
    --err: #f87171;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif;
    background: var(--bg);
    color: var(--text);
    line-height: 1.45;
  }
  header {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    padding: 14px 24px;
    background: #0b1220;
    border-bottom: 1px solid var(--border);
  }
  header h1 { margin: 0; font-size: 1.2rem; }
  .subtitle { color: var(--muted); font-size: 0.84rem; }
  .actions { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
  .tabs {
    display: flex;
    gap: 6px;
    padding: 10px 24px 0;
    background: #0b1220;
    border-bottom: 1px solid var(--border);
  }
  .tab {
    background: transparent;
    color: var(--muted);
    border: 1px solid transparent;
    border-bottom: none;
    border-radius: 8px 8px 0 0;
    padding: 8px 16px;
    font-size: 0.9rem;
    font-weight: 600;
    cursor: pointer;
  }
  .tab:hover { color: var(--text); }
  .tab.active {
    background: var(--bg);
    color: var(--accent);
    border-color: var(--border);
    margin-bottom: -1px;
    padding-bottom: 9px;
  }
  button, .btn {
    background: var(--panel);
    color: var(--text);
    border: 1px solid var(--border);
    border-radius: 6px;
    padding: 6px 12px;
    font-size: 0.82rem;
    text-decoration: none;
    cursor: pointer;
    display: inline-flex;
    align-items: center;
    gap: 6px;
  }
  button:hover, .btn:hover { border-color: var(--accent); color: var(--accent); }
  button.primary { border-color: var(--accent); color: var(--accent); }
  button.active-filter { background: rgba(56, 189, 248, 0.16); border-color: var(--accent); color: var(--accent); }
  main { max-width: 1280px; margin: 0 auto; padding: 20px 24px 56px; }
  .hidden { display: none !important; }
  .cards {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(175px, 1fr));
    gap: 12px;
    margin-bottom: 22px;
  }
  .card {
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 14px 16px;
  }
  .card .label { color: var(--muted); font-size: 0.76rem; text-transform: uppercase; letter-spacing: 0.04em; }
  .card .value { font-size: 1.5rem; font-weight: 700; margin-top: 4px; }
  .card .sub { color: var(--muted); font-size: 0.8rem; margin-top: 2px; }
  section {
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 16px 18px;
    margin-bottom: 20px;
  }
  section h2 {
    margin: 0 0 12px;
    font-size: 1rem;
    display: flex;
    flex-wrap: wrap;
    justify-content: space-between;
    align-items: center;
    gap: 8px;
  }
  .table-wrap { overflow-x: auto; }
  table { width: 100%; border-collapse: collapse; font-size: 0.85rem; }
  th, td {
    text-align: left;
    padding: 8px 10px;
    border-bottom: 1px solid var(--border);
    white-space: nowrap;
  }
  th { color: var(--muted); font-weight: 600; font-size: 0.77rem; text-transform: uppercase; }
  tr.clickable { cursor: pointer; }
  tr:hover td { background: rgba(56, 189, 248, 0.08); }
  .pill {
    display: inline-block;
    padding: 2px 8px;
    border-radius: 999px;
    font-size: 0.74rem;
    font-weight: 600;
  }
  .pill-ok { background: rgba(52, 211, 153, 0.16); color: var(--ok); }
  .pill-warn { background: rgba(251, 191, 36, 0.16); color: var(--warn); }
  .pill-err { background: rgba(248, 113, 113, 0.16); color: var(--err); }
  .pill-info { background: rgba(56, 189, 248, 0.16); color: var(--accent); }
  .thumb {
    width: 72px;
    height: 54px;
    object-fit: cover;
    border-radius: 4px;
    border: 1px solid var(--border);
    vertical-align: middle;
  }
  #chart { width: 100%; height: 150px; display: block; }
  .muted { color: var(--muted); }
  .empty { color: var(--muted); font-style: italic; padding: 12px 0; }

  /* Visit detail layout */
  .visit-toolbar {
    display: flex;
    flex-wrap: wrap;
    justify-content: space-between;
    align-items: center;
    gap: 10px;
    margin-bottom: 16px;
  }
  .meta-grid {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(180px, 1fr));
    gap: 10px;
    margin-bottom: 16px;
  }
  .meta-item {
    background: var(--panel-2);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 10px 12px;
  }
  .meta-item .k { color: var(--muted); font-size: 0.75rem; text-transform: uppercase; }
  .meta-item .v { font-size: 1rem; font-weight: 600; margin-top: 2px; word-break: break-word; }

  /* Photo grid */
  .gallery-toolbar {
    display: flex;
    flex-wrap: wrap;
    justify-content: space-between;
    align-items: center;
    gap: 10px;
    margin-bottom: 14px;
  }
  .filter-group { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
  .photo-grid {
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(220px, 1fr));
    gap: 14px;
  }
  .photo-card {
    background: var(--panel-2);
    border: 1px solid var(--border);
    border-radius: 10px;
    overflow: hidden;
    display: flex;
    flex-direction: column;
    transition: border-color 0.15s;
  }
  .photo-card:hover { border-color: var(--accent); }
  .photo-card img {
    width: 100%;
    aspect-ratio: 4 / 3;
    object-fit: cover;
    display: block;
    cursor: zoom-in;
    background: #0b1220;
  }
  .photo-card .caption {
    padding: 10px 12px;
    font-size: 0.8rem;
    display: flex;
    flex-direction: column;
    gap: 4px;
  }
  .photo-card .row {
    display: flex;
    justify-content: space-between;
    align-items: center;
    gap: 6px;
  }
  .link-btn {
    color: var(--accent);
    background: none;
    border: none;
    padding: 0;
    font-size: 0.8rem;
    cursor: pointer;
    text-decoration: underline;
  }

  /* Live feed layout */
  .live-wrap {
    display: grid;
    grid-template-columns: minmax(0, 2fr) minmax(260px, 1fr);
    gap: 16px;
    align-items: start;
  }
  @media (max-width: 820px) {
    .live-wrap { grid-template-columns: 1fr; }
  }
  .live-frame-box {
    background: #0b1220;
    border: 1px solid var(--border);
    border-radius: 10px;
    overflow: hidden;
    position: relative;
  }
  .live-frame-box img {
    width: 100%;
    display: block;
    aspect-ratio: 4 / 3;
    object-fit: contain;
    background: #0b1220;
  }
  .live-dot {
    display: inline-block;
    width: 9px;
    height: 9px;
    border-radius: 50%;
    background: var(--ok);
    margin-right: 6px;
  }
  .live-dot.stale { background: var(--err); }

  /* Settings UI */
  .setting-row {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 14px;
    padding: 14px 0;
    border-bottom: 1px solid var(--border);
  }
  .setting-row:last-child { border-bottom: none; }
  .setting-info strong { display: block; font-size: 0.95rem; }
  .setting-info span { color: var(--muted); font-size: 0.82rem; }
  .switch {
    position: relative;
    display: inline-block;
    width: 52px;
    height: 28px;
    flex-shrink: 0;
  }
  .switch input { opacity: 0; width: 0; height: 0; }
  .slider {
    position: absolute;
    cursor: pointer;
    inset: 0;
    background: #334155;
    border-radius: 999px;
    transition: 0.2s;
  }
  .slider:before {
    content: "";
    position: absolute;
    height: 22px;
    width: 22px;
    left: 3px;
    bottom: 3px;
    background: #f8fafc;
    border-radius: 50%;
    transition: 0.2s;
  }
  .switch input:checked + .slider { background: var(--ok); }
  .switch input:checked + .slider:before { transform: translateX(24px); }
  input[type="number"] {
    background: var(--panel-2);
    color: var(--text);
    border: 1px solid var(--border);
    border-radius: 6px;
    padding: 6px 10px;
    width: 96px;
    font-size: 0.9rem;
  }
  button.danger {
    border-color: var(--err);
    color: var(--err);
  }
  button.danger:hover {
    background: rgba(248, 113, 113, 0.14);
    border-color: var(--err);
    color: var(--err);
  }

  /* Lightbox modal */
  .lightbox {
    position: fixed;
    inset: 0;
    background: rgba(2, 6, 23, 0.92);
    display: flex;
    flex-direction: column;
    align-items: center;
    justify-content: center;
    padding: 20px;
    z-index: 1000;
  }
  .lightbox img {
    max-width: min(92vw, 1100px);
    max-height: 76vh;
    border-radius: 8px;
    border: 1px solid var(--border);
    box-shadow: 0 20px 60px rgba(0,0,0,0.6);
  }
  .lightbox-bar {
    margin-top: 12px;
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: center;
    gap: 12px;
    color: var(--text);
    font-size: 0.88rem;
  }
</style>
</head>
<body>
<header>
  <div>
    <h1>Bird Station Data Dashboard</h1>
    <div class="subtitle" id="statusLine">Loading data from data/station.db...</div>
  </div>
  <div class="actions">
    <button onclick="refreshCurrentView()">Refresh</button>
    <a class="btn" href="/api/export/runs.csv">runs.csv</a>
    <a class="btn" href="/api/export/visits.csv">visits.csv</a>
    <a class="btn" href="/api/export/climate.csv">climate.csv</a>
    <a class="btn" href="/api/export/numbers.csv">numbers.csv</a>
    <a class="btn" href="/api/export/errors.csv">errors.csv</a>
  </div>
</header>

<nav class="tabs">
  <button class="tab active" id="tabOverview" onclick="navigate('overview')">Overview</button>
  <button class="tab" id="tabLive" onclick="navigate('live')">Live Feed</button>
  <button class="tab" id="tabVisit" onclick="navigate('visit')">Visit Detail</button>
  <button class="tab" id="tabPhotos" onclick="navigate('photos')">All Photos <span id="photoBadge" class="muted"></span></button>
  <button class="tab" id="tabSettings" onclick="navigate('settings')">Settings</button>
</nav>

<main>
  <!-- OVERVIEW TAB -->
  <div id="viewOverview">
    <div class="cards" id="cards"></div>

    <section>
      <h2>
        <span>Recent Bird Visits</span>
        <span class="subtitle">Click any visit row to inspect full details &amp; all related photos</span>
      </h2>
      <div class="table-wrap" id="visitsWrap"></div>
    </section>

    <section>
      <h2>
        <span>Climate (1× BMP280 — Temperature &amp; Pressure)</span>
        <span class="subtitle">rh_in / t_out / rh_out are NULL (single BMP280)</span>
      </h2>
      <svg id="chart" viewBox="0 0 800 150" preserveAspectRatio="none"></svg>
      <div class="table-wrap" id="climateWrap"></div>
    </section>

    <section>
      <h2><span>Runs (Numbers Board)</span></h2>
      <div class="table-wrap" id="runsWrap"></div>
    </section>

    <section>
      <h2><span>Minute Performance Numbers</span></h2>
      <div class="table-wrap" id="numbersWrap"></div>
    </section>

    <section>
      <h2><span>Errors Log</span></h2>
      <div class="table-wrap" id="errorsWrap"></div>
    </section>
  </div>

  <!-- LIVE FEED TAB -->
  <div id="viewLive" class="hidden">
    <section>
      <h2>
        <span><span id="liveDot" class="live-dot"></span>Live Camera Feed (30 FPS)</span>
        <div class="filter-group">
          <label class="btn" style="gap:10px; padding:4px 12px;">
            <span>Record Visits &amp; Photos</span>
            <span class="switch">
              <input type="checkbox" id="liveToggleRecord" onchange="toggleRecordFromLive()">
              <span class="slider"></span>
            </span>
          </label>
          <button id="btnLivePause" onclick="toggleLivePause()">Pause</button>
          <a class="btn" href="/api/live/frame.jpg" download="latest_frame.jpg">Save Snapshot</a>
        </div>
      </h2>
      <div class="live-wrap">
        <div class="live-frame-box">
          <img id="liveImg" src="" alt="Live camera feed">
        </div>
        <div class="meta-grid" style="grid-template-columns: 1fr;" id="liveMeta">
          <div class="empty">Connecting to station live feed...</div>
        </div>
      </div>
    </section>
  </div>

  <!-- SINGLE VISIT DETAIL TAB -->
  <div id="viewVisit" class="hidden">
    <section>
      <div class="visit-toolbar">
        <div class="filter-group">
          <button onclick="navigate('overview')">← Back to Overview</button>
          <button id="btnPrevVisit" onclick="openRelativeVisit('prev')">‹ Older Visit</button>
          <button id="btnNextVisit" onclick="openRelativeVisit('next')">Newer Visit ›</button>
        </div>
        <div class="filter-group" id="visitActions"></div>
      </div>
      <h2 id="visitTitle">Select a visit</h2>
      <div class="meta-grid" id="visitMeta"></div>
    </section>

    <section>
      <h2>
        <span id="visitPhotosHeading">Photos from this Visit</span>
        <span class="subtitle">Click any photo to view full resolution</span>
      </h2>
      <div class="photo-grid" id="visitPhotosGrid"></div>
    </section>
  </div>

  <!-- ALL PHOTOS GALLERY TAB -->
  <div id="viewPhotos" class="hidden">
    <section>
      <div class="gallery-toolbar">
        <div class="filter-group">
          <button class="active-filter" id="filterAll" onclick="setPhotoFilter('all')">All Photos</button>
          <button id="filterVisit" onclick="setPhotoFilter('visit')">Visit Photos</button>
          <button id="filterCapture" onclick="setPhotoFilter('capture')">Dataset Captures</button>
        </div>
        <div class="subtitle" id="galleryCount">Loading photos...</div>
      </div>
      <div class="photo-grid" id="allPhotosGrid"></div>
    </section>
  </div>

  <!-- SETTINGS TAB -->
  <div id="viewSettings" class="hidden">
    <section>
      <h2>
        <span>Station Settings</span>
        <span class="subtitle" id="settingsSavedMsg">Changes apply immediately without restarting station.py</span>
      </h2>

      <div class="setting-row">
        <div class="setting-info">
          <strong>Record visits &amp; save photos</strong>
          <span>When OFF, no visits are logged and no visit pictures are saved (live feed and BMP280 climate still work). When ON, bird visits and their photos are saved.</span>
        </div>
        <label class="switch">
          <input type="checkbox" id="optRecordVisits" onchange="saveSettings()">
          <span class="slider"></span>
        </label>
      </div>

      <div class="setting-row">
        <div class="setting-info">
          <strong>Max photos per visit</strong>
          <span>Limit how many JPEG frames are saved per visit when photo saving is ON (1–30).</span>
        </div>
        <input type="number" id="optMaxPhotos" min="1" max="30" value="5" onchange="saveSettings()">
      </div>

      <div class="setting-row">
        <div class="setting-info">
          <strong>Bird confidence threshold</strong>
          <span>Minimum classifier score required to count a frame as a bird (0.05–0.99).</span>
        </div>
        <input type="number" id="optThreshold" min="0.05" max="0.99" step="0.05" value="0.60" onchange="saveSettings()">
      </div>

      <div class="setting-row">
        <div class="setting-info">
          <strong>Clear all saved visit photos</strong>
          <span>Deletes all JPEG files in <code>data/visits/</code> and clears their photo links in SQLite (keeps visit records &amp; climate data).</span>
        </div>
        <button class="danger" onclick="clearAllPhotos()">Delete All Visit Photos</button>
      </div>
    </section>
  </div>
</main>

<!-- FULL-RESOLUTION LIGHTBOX -->
<div id="lightbox" class="lightbox hidden" onclick="if(event.target===this) closeLightbox()">
  <img id="lbImg" src="" alt="Full resolution photo">
  <div class="lightbox-bar">
    <button onclick="stepLightbox(-1)">‹ Prev</button>
    <span id="lbCaption"></span>
    <a id="lbDownload" class="btn" href="#" download>Download</a>
    <button id="lbVisitBtn" class="hidden" onclick="openLightboxVisit()">Open Visit</button>
    <button onclick="stepLightbox(1)">Next ›</button>
    <button onclick="closeLightbox()">Close (Esc)</button>
  </div>
</div>

<script>
const esc = (v) => String(v ?? '-').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const fmt = (v, d=1) => (v === null || v === undefined) ? '-' : (typeof v === 'number' ? v.toFixed(d) : esc(v));
const shortTs = (s) => s ? String(s).replace('T', ' ').slice(0, 19) : '-';

let currentTab = 'overview';
let currentVisitId = null;
let currentVisitNav = {prev_id: null, next_id: null};
let lastSummary = null;
let allPhotosCache = [];
let photoFilter = 'all';
let lightboxList = [];
let lightboxIdx = 0;
let liveTimer = null;
let livePaused = false;

function renderTable(headers, rows, rowAttrsFn=null) {
  if (!rows.length) return '<div class="empty">No rows recorded yet.</div>';
  return '<table><thead><tr>' +
    headers.map(h => `<th>${h}</th>`).join('') +
    '</tr></thead><tbody>' +
    rows.map((r, idx) => `<tr ${rowAttrsFn ? rowAttrsFn(idx) : ''}>` + r.map(c => `<td>${c}</td>`).join('') + '</tr>').join('') +
    '</tbody></table>';
}

function renderChart(climateRows) {
  const svg = document.getElementById('chart');
  const pts = climateRows.slice().reverse().filter(r => r.t_in !== null);
  if (pts.length < 2) {
    svg.innerHTML = '<text x="16" y="80" fill="#94a3b8" font-size="14">Need at least 2 BMP280 readings for temperature chart.</text>';
    return;
  }
  const vals = pts.map(p => p.t_in);
  const min = Math.min(...vals) - 0.5;
  const max = Math.max(...vals) + 0.5;
  const span = Math.max(0.5, max - min);
  const w = 800, h = 150, pad = 24;
  const coords = pts.map((p, i) => {
    const x = pad + (i / (pts.length - 1)) * (w - pad * 2);
    const y = h - pad - ((p.t_in - min) / span) * (h - pad * 2);
    return `${x.toFixed(1)},${y.toFixed(1)}`;
  }).join(' ');
  svg.innerHTML = `
    <line x1="${pad}" y1="${pad}" x2="${w-pad}" y2="${pad}" stroke="#334155" stroke-dasharray="4 4"/>
    <line x1="${pad}" y1="${h-pad}" x2="${w-pad}" y2="${h-pad}" stroke="#334155" stroke-dasharray="4 4"/>
    <polyline fill="none" stroke="#38bdf8" stroke-width="2.5" points="${coords}"/>
    <text x="${pad}" y="16" fill="#94a3b8" font-size="12">Max: ${Math.max(...vals).toFixed(2)} °C</text>
    <text x="${pad}" y="${h-6}" fill="#94a3b8" font-size="12">Min: ${Math.min(...vals).toFixed(2)} °C (${pts.length} samples)</text>
  `;
}

function setActiveTab(tab) {
  currentTab = tab;
  document.getElementById('viewOverview').classList.toggle('hidden', tab !== 'overview');
  document.getElementById('viewLive').classList.toggle('hidden', tab !== 'live');
  document.getElementById('viewVisit').classList.toggle('hidden', tab !== 'visit');
  document.getElementById('viewPhotos').classList.toggle('hidden', tab !== 'photos');
  document.getElementById('viewSettings').classList.toggle('hidden', tab !== 'settings');
  document.getElementById('tabOverview').classList.toggle('active', tab === 'overview');
  document.getElementById('tabLive').classList.toggle('active', tab === 'live');
  document.getElementById('tabVisit').classList.toggle('active', tab === 'visit');
  document.getElementById('tabPhotos').classList.toggle('active', tab === 'photos');
  document.getElementById('tabSettings').classList.toggle('active', tab === 'settings');
  if (tab === 'live') {
    startLiveLoop();
  } else {
    stopLiveLoop();
  }
}

function navigate(tab, visitId=null) {
  if (tab === 'visit') {
    const targetId = visitId ?? currentVisitId ?? (lastSummary && lastSummary.visits[0] ? lastSummary.visits[0].id : null);
    if (targetId !== null) {
      location.hash = `visit/${targetId}`;
      return;
    }
    setActiveTab('visit');
    document.getElementById('visitTitle').textContent = 'No visits recorded yet';
    document.getElementById('visitMeta').innerHTML = '';
    document.getElementById('visitPhotosGrid').innerHTML = '<div class="empty">No visits yet.</div>';
    return;
  }
  location.hash = tab;
}

function handleHash() {
  const raw = (location.hash || '#overview').replace(/^#/, '');
  if (raw.startsWith('visit/')) {
    const id = parseInt(raw.slice(6), 10);
    if (!isNaN(id)) {
      currentVisitId = id;
      setActiveTab('visit');
      loadVisitDetail(id);
      return;
    }
  }
  if (raw === 'live') {
    setActiveTab('live');
    return;
  }
  if (raw === 'photos') {
    setActiveTab('photos');
    loadAllPhotos();
    return;
  }
  if (raw === 'settings') {
    setActiveTab('settings');
    loadSettings();
    return;
  }
  setActiveTab('overview');
  loadSummary();
}

function openVisit(id, ev=null) {
  if (ev) ev.stopPropagation();
  navigate('visit', id);
}

function openRelativeVisit(dir) {
  const id = dir === 'prev' ? currentVisitNav.prev_id : currentVisitNav.next_id;
  if (id) navigate('visit', id);
}

async function toggleChecked(visitId, current, ev=null) {
  if (ev) ev.stopPropagation();
  await fetch(`/api/visits/${visitId}/check`, {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({checked: current ? 0 : 1})
  });
  refreshCurrentView();
}

async function deleteVisit(visitId, ev=null) {
  if (ev) ev.stopPropagation();
  if (!confirm(`Delete Visit #${visitId} and all its related photos?`)) return;
  const res = await fetch(`/api/visits/${visitId}/delete`, {method: 'POST'});
  const out = await res.json();
  if (!out.ok) {
    alert('Failed to delete visit: ' + (out.error || 'unknown error'));
    return;
  }
  if (currentTab === 'visit' && currentVisitId === visitId) {
    currentVisitId = null;
    navigate('overview');
  } else {
    refreshCurrentView();
  }
}

async function loadSummary() {
  try {
    const res = await fetch('/api/summary');
    const data = await res.json();
    lastSummary = data;
    const lc = data.latest_climate || {};
    const ln = data.latest_numbers || {};
    const totals = data.totals || {};

    document.getElementById('statusLine').textContent =
      `DB: ${data.db_path} • Live sync active • Updated ${new Date().toLocaleTimeString()}`;
    document.getElementById('photoBadge').textContent = `(${totals.total_photos ?? 0})`;

    document.getElementById('cards').innerHTML = [
      {label: 'BMP280 Temp', value: lc.t_in != null ? `${lc.t_in.toFixed(2)} °C` : '-', sub: lc.pressure_hpa != null ? `${lc.pressure_hpa.toFixed(1)} hPa` : 'No reading yet'},
      {label: 'Total Visits', value: totals.visits ?? 0, sub: `${totals.runs ?? 0} run(s)`},
      {label: 'Saved Photos', value: totals.total_photos ?? 0, sub: `${totals.visit_photos ?? 0} visit • ${totals.capture_photos ?? 0} dataset`},
      {label: 'Frames / Motion', value: `${totals.frames ?? 0} / ${totals.motion ?? 0}`, sub: `${totals.classified ?? 0} classified`},
      {label: 'Pi Health', value: ln.soc_temp_c != null ? `${ln.soc_temp_c.toFixed(1)} °C` : '-', sub: `CPU ${fmt(ln.cpu_pct,1)}% • Free ${fmt(ln.free_mb,0)} MB • ${esc(ln.throttled)}`},
      {label: 'Errors', value: totals.errors ?? 0, sub: totals.errors ? 'Check Errors Log below' : 'All healthy'}
    ].map(c => `<div class="card"><div class="label">${c.label}</div><div class="value">${c.value}</div><div class="sub">${c.sub}</div></div>`).join('');

    document.getElementById('visitsWrap').innerHTML = renderTable(
      ['ID', 'Run', 'Snapshot', 'Start', 'End', 'Frames', 'Photos', 'Best Score', 'Species', 't_in (°C)', 'Checked', 'Action'],
      data.visits.map(v => {
        const imgHtml = v.image_url
          ? `<img class="thumb" src="${v.image_url}" alt="visit ${v.id}">`
          : '<span class="muted">-</span>';
        const pill = v.checked ? '<span class="pill pill-ok">Checked</span>' : '<span class="pill pill-warn">Unchecked</span>';
        return [
          `#${v.id}`, v.run_id, imgHtml, shortTs(v.start), shortTs(v.end),
          v.frames, `<span class="pill pill-info">${v.photo_count}</span>`,
          fmt(v.best_score, 3), esc(v.species), fmt(v.t_in, 2), pill,
          `<button class="primary" onclick="openVisit(${v.id}, event)">View</button> <button onclick="toggleChecked(${v.id}, ${v.checked}, event)">${v.checked ? 'Uncheck' : 'Check'}</button> <button class="danger" onclick="deleteVisit(${v.id}, event)">Delete</button>`
        ];
      }),
      (idx) => `class="clickable" onclick="openVisit(${data.visits[idx].id})"`
    );

    renderChart(data.climate);
    document.getElementById('climateWrap').innerHTML = renderTable(
      ['ID', 'Run', 'Timestamp', 't_in (°C)', 'pressure (hPa)', 'rh_in', 't_out', 'rh_out'],
      data.climate.slice(0, 20).map(c => [
        c.id, c.run_id, shortTs(c.timestamp), fmt(c.t_in, 2), fmt(c.pressure_hpa, 2),
        fmt(c.rh_in, 1), fmt(c.t_out, 2), fmt(c.rh_out, 1)
      ])
    );

    document.getElementById('runsWrap').innerHTML = renderTable(
      ['Run', 'Started', 'Mode', 'Model', 'Commit', 'Frames', 'Motion', 'Classified', 'Visits', 'Climate', 'Errors', 'Cls Avg/Max ms'],
      data.runs.map(r => [
        r.id, shortTs(r.started_at), esc(r.mode), esc(r.model_file), esc(r.code_version),
        r.frames, r.motion, r.classified, r.visits, r.climate_rows, r.errors,
        `${fmt(r.cls_avg_ms,1)} / ${fmt(r.cls_max_ms,1)}`
      ])
    );

    document.getElementById('numbersWrap').innerHTML = renderTable(
      ['Time', 'Run', 'Frames', 'Motion', 'Cls', 'Visits', 'Err', 'Acq avg/max', 'Gate avg/max', 'Cls avg/max', 'Clim avg/max', 'CPU%', 'SoC°C', 'Throttled', 'Free MB'],
      data.numbers.map(n => [
        shortTs(n.timestamp), n.run_id, n.frames, n.motion, n.classified, n.visits, n.errors,
        `${fmt(n.acquire_avg_ms)}/${fmt(n.acquire_max_ms)}`,
        `${fmt(n.gate_avg_ms)}/${fmt(n.gate_max_ms)}`,
        `${fmt(n.classify_avg_ms)}/${fmt(n.classify_max_ms)}`,
        `${fmt(n.climate_avg_ms)}/${fmt(n.climate_max_ms)}`,
        fmt(n.cpu_pct,1), fmt(n.soc_temp_c,1), esc(n.throttled), fmt(n.free_mb,0)
      ])
    );

    document.getElementById('errorsWrap').innerHTML = renderTable(
      ['ID', 'Run', 'Time', 'State', 'Message'],
      data.errors.map(e => [
        e.id, e.run_id, shortTs(e.time), `<span class="pill pill-err">${esc(e.state)}</span>`, esc(e.message)
      ])
    );
  } catch (err) {
    document.getElementById('statusLine').textContent = 'Error loading data: ' + err;
  }
}

async function loadVisitDetail(visitId) {
  try {
    const res = await fetch(`/api/visits/${visitId}`);
    if (!res.ok) {
      document.getElementById('visitTitle').textContent = `Visit #${visitId} not found`;
      document.getElementById('visitMeta').innerHTML = '';
      document.getElementById('visitPhotosGrid').innerHTML = '<div class="empty">No data for this visit ID.</div>';
      return;
    }
    const data = await res.json();
    const v = data.visit;
    const run = data.run || {};
    const clim = data.nearest_climate || {};
    currentVisitNav = {prev_id: data.prev_id, next_id: data.next_id};
    document.getElementById('btnPrevVisit').disabled = !data.prev_id;
    document.getElementById('btnNextVisit').disabled = !data.next_id;

    document.getElementById('visitTitle').innerHTML =
      `<span>Visit #${v.id} — ${esc(v.species)}</span>` +
      (v.checked ? '<span class="pill pill-ok">Checked</span>' : '<span class="pill pill-warn">Unchecked</span>');

    document.getElementById('visitActions').innerHTML =
      `<button class="primary" onclick="toggleChecked(${v.id}, ${v.checked})">${v.checked ? 'Mark Unchecked' : 'Mark Checked'}</button>` +
      `<a class="btn" href="/api/visits/${v.id}" target="_blank">View JSON</a>` +
      `<button class="danger" onclick="deleteVisit(${v.id})">Delete Visit</button>`;

    const metaItems = [
      ['Start Time', shortTs(v.start)],
      ['End Time', shortTs(v.end)],
      ['Duration', data.duration_s != null ? `${data.duration_s.toFixed(1)} s` : '-'],
      ['Best Score', fmt(v.best_score, 4)],
      ['Bird Frames', v.frames],
      ['Species', esc(v.species)],
      ['BMP280 t_in', v.t_in != null ? `${v.t_in.toFixed(2)} °C` : '-'],
      ['BMP280 Pressure', clim.pressure_hpa != null ? `${clim.pressure_hpa.toFixed(2)} hPa` : '-'],
      ['rh_in / t_out / rh_out', `${fmt(v.rh_in,1)} / ${fmt(v.t_out,1)} / ${fmt(v.rh_out,1)}`],
      ['Run / Mode', `#${v.run_id} (${esc(run.mode)})`],
      ['Model', esc(run.model_file)],
      ['Code Version', esc(run.code_version)]
    ];
    document.getElementById('visitMeta').innerHTML = metaItems
      .map(([k, val]) => `<div class="meta-item"><div class="k">${k}</div><div class="v">${val}</div></div>`)
      .join('');

    const photos = data.photos || [];
    document.getElementById('visitPhotosHeading').textContent = `Photos from Visit #${v.id} (${photos.length})`;
    if (!photos.length) {
      document.getElementById('visitPhotosGrid').innerHTML = '<div class="empty">No photos saved for this visit.</div>';
      return;
    }
    window._visitPhotosList = photos;
    document.getElementById('visitPhotosGrid').innerHTML = photos.map((p, idx) => `
      <div class="photo-card">
        <img src="${p.url}" alt="${esc(p.filename)}" onclick="openLightbox(window._visitPhotosList, ${idx})">
        <div class="caption">
          <div class="row">
            <strong>${esc(p.species)} (${fmt(p.score, 3)})</strong>
            ${p.is_best ? '<span class="pill pill-ok">BEST</span>' : '<span class="pill pill-info">Frame</span>'}
          </div>
          <div class="muted">${shortTs(p.timestamp)}</div>
          <div class="row">
            <span class="muted">${esc(p.filename)}</span>
            <a class="link-btn" href="${p.url}" download>Download</a>
          </div>
        </div>
      </div>
    `).join('');
  } catch (err) {
    document.getElementById('visitTitle').textContent = 'Error loading visit: ' + err;
  }
}

async function loadAllPhotos() {
  try {
    const res = await fetch('/api/photos');
    const data = await res.json();
    allPhotosCache = data.photos || [];
    document.getElementById('photoBadge').textContent = `(${allPhotosCache.length})`;
    renderPhotoGallery();
  } catch (err) {
    document.getElementById('galleryCount').textContent = 'Error loading photos: ' + err;
  }
}

function setPhotoFilter(f) {
  photoFilter = f;
  document.getElementById('filterAll').classList.toggle('active-filter', f === 'all');
  document.getElementById('filterVisit').classList.toggle('active-filter', f === 'visit');
  document.getElementById('filterCapture').classList.toggle('active-filter', f === 'capture');
  renderPhotoGallery();
}

function renderPhotoGallery() {
  const filtered = allPhotosCache.filter(p => photoFilter === 'all' || p.category === photoFilter);
  window._galleryPhotosList = filtered;
  document.getElementById('galleryCount').textContent = `Showing ${filtered.length} of ${allPhotosCache.length} photo(s)`;
  if (!filtered.length) {
    document.getElementById('allPhotosGrid').innerHTML = '<div class="empty">No photos in this category yet.</div>';
    return;
  }
  document.getElementById('allPhotosGrid').innerHTML = filtered.map((p, idx) => {
    const badge = p.category === 'visit'
      ? (p.is_best ? '<span class="pill pill-ok">Visit • Best</span>' : '<span class="pill pill-info">Visit</span>')
      : `<span class="pill pill-warn">${esc(p.label || 'Dataset')}</span>`;
    const visitLink = p.visit_id
      ? `<button class="link-btn" onclick="openVisit(${p.visit_id})">Visit #${p.visit_id}</button>`
      : `<span class="muted">${esc(p.group || '')}</span>`;
    return `
      <div class="photo-card">
        <img src="${p.url}" alt="${esc(p.filename)}" loading="lazy" onclick="openLightbox(window._galleryPhotosList, ${idx})">
        <div class="caption">
          <div class="row">
            ${badge}
            ${p.score != null ? `<strong>${fmt(p.score, 3)}</strong>` : ''}
          </div>
          <div class="row">
            ${visitLink}
            <a class="link-btn" href="${p.url}" download>Download</a>
          </div>
          <div class="muted">${shortTs(p.timestamp)}</div>
        </div>
      </div>
    `;
  }).join('');
}

function openLightbox(list, idx) {
  lightboxList = list || [];
  lightboxIdx = idx;
  renderLightbox();
  document.getElementById('lightbox').classList.remove('hidden');
}

function renderLightbox() {
  const p = lightboxList[lightboxIdx];
  if (!p) return;
  document.getElementById('lbImg').src = p.url;
  document.getElementById('lbDownload').href = p.url;
  const parts = [p.filename];
  if (p.visit_id) parts.push(`Visit #${p.visit_id}`);
  if (p.species) parts.push(p.species);
  if (p.score != null) parts.push(`score ${p.score.toFixed(3)}`);
  if (p.timestamp) parts.push(shortTs(p.timestamp));
  document.getElementById('lbCaption').textContent = parts.join(' • ');
  document.getElementById('lbVisitBtn').classList.toggle('hidden', !p.visit_id);
}

function stepLightbox(delta) {
  if (!lightboxList.length) return;
  lightboxIdx = (lightboxIdx + delta + lightboxList.length) % lightboxList.length;
  renderLightbox();
}

function openLightboxVisit() {
  const p = lightboxList[lightboxIdx];
  if (p && p.visit_id) {
    closeLightbox();
    openVisit(p.visit_id);
  }
}

function closeLightbox() {
  document.getElementById('lightbox').classList.add('hidden');
}

document.addEventListener('keydown', (e) => {
  if (document.getElementById('lightbox').classList.contains('hidden')) return;
  if (e.key === 'Escape') closeLightbox();
  if (e.key === 'ArrowLeft') stepLightbox(-1);
  if (e.key === 'ArrowRight') stepLightbox(1);
});

function toggleLivePause() {
  livePaused = !livePaused;
  document.getElementById('btnLivePause').textContent = livePaused ? 'Resume' : 'Pause';
  const img = document.getElementById('liveImg');
  if (livePaused) {
    img.src = `/api/live/frame.jpg?t=${Date.now()}`;
  } else if (currentTab === 'live') {
    img.src = `/api/live/stream.mjpg?t=${Date.now()}`;
    tickLiveStatus();
  }
}

async function toggleRecordFromLive() {
  const checked = document.getElementById('liveToggleRecord').checked;
  await fetch('/api/settings', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({record_visits: checked})
  });
  tickLiveStatus();
}

function startLiveLoop() {
  stopLiveLoop();
  livePaused = false;
  document.getElementById('btnLivePause').textContent = 'Pause';
  document.getElementById('liveImg').src = `/api/live/stream.mjpg?t=${Date.now()}`;
  tickLiveStatus();
  liveTimer = setInterval(() => {
    if (currentTab === 'live') tickLiveStatus();
  }, 1000);
}

function stopLiveLoop() {
  if (liveTimer) {
    clearInterval(liveTimer);
    liveTimer = null;
  }
  const img = document.getElementById('liveImg');
  if (img) img.removeAttribute('src');
}

async function tickLiveStatus() {
  try {
    const [statusRes, settingsRes] = await Promise.all([
      fetch('/api/live/status'),
      fetch('/api/settings')
    ]);
    const s = await statusRes.json();
    const cfg = await settingsRes.json();
    const rec = !!cfg.record_visits;
    document.getElementById('liveToggleRecord').checked = rec;

    const fresh = s.age_s !== null && s.age_s !== undefined && s.age_s < 5.0;
    document.getElementById('liveDot').classList.toggle('stale', !fresh);
    const items = [
      ['Feed Status', fresh ? `<span class="pill pill-ok">LIVE 30 FPS</span> (${s.age_s.toFixed(1)}s ago)` : '<span class="pill pill-err">OFFLINE</span> (is bird-station running?)'],
      ['Recording Visits &amp; Photos', rec ? '<span class="pill pill-ok">ON</span> (saving visits + photos)' : '<span class="pill pill-warn">OFF</span> (monitor only — not saving)'],
      ['State / Mode', `${esc(s.state)} • ${esc(s.mode)} (run #${esc(s.run_id)})`],
      ['Motion Gate', s.motion ? `<span class="pill pill-warn">MOTION</span> (${((s.motion_ratio||0)*100).toFixed(1)}%)` : `Idle (${((s.motion_ratio||0)*100).toFixed(1)}%)`],
      ['Active Visit', s.visit_active ? `<span class="pill pill-ok">BIRD PRESENT</span> (${s.visit_frames} frames)` : 'No active visit'],
      ['Last Classification', s.last_label ? `${esc(s.last_label)} (bird=${fmt(s.last_bird_score, 3)})` : 'Waiting for motion'],
      ['BMP280 Climate', s.t_in != null ? `${s.t_in.toFixed(2)} °C • ${fmt(s.pressure_hpa, 1)} hPa` : '-']
    ];
    document.getElementById('liveMeta').innerHTML = items
      .map(([k, v]) => `<div class="meta-item"><div class="k">${k}</div><div class="v">${v}</div></div>`)
      .join('');
  } catch (err) {
    document.getElementById('liveMeta').innerHTML = `<div class="empty">Live feed status unavailable: ${esc(err)}</div>`;
  }
}

async function loadSettings() {
  try {
    const res = await fetch('/api/settings');
    const s = await res.json();
    document.getElementById('optRecordVisits').checked = !!s.record_visits;
    document.getElementById('optMaxPhotos').value = s.max_photos_per_visit ?? 5;
    document.getElementById('optThreshold').value = (s.bird_threshold ?? 0.6).toFixed(2);
  } catch (err) {
    document.getElementById('settingsSavedMsg').textContent = 'Error loading settings: ' + err;
  }
}

async function saveSettings() {
  const payload = {
    record_visits: document.getElementById('optRecordVisits').checked,
    max_photos_per_visit: parseInt(document.getElementById('optMaxPhotos').value, 10) || 5,
    bird_threshold: parseFloat(document.getElementById('optThreshold').value) || 0.6
  };
  const msg = document.getElementById('settingsSavedMsg');
  msg.textContent = 'Saving...';
  try {
    const res = await fetch('/api/settings', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(payload)
    });
    const out = await res.json();
    msg.textContent = out.ok
      ? `Saved at ${new Date().toLocaleTimeString()} (Record visits & photos: ${out.settings.record_visits ? 'ON' : 'OFF'})`
      : 'Save failed: ' + (out.error || 'unknown error');
  } catch (err) {
    msg.textContent = 'Save failed: ' + err;
  }
}

async function clearAllPhotos() {
  if (!confirm('Delete all saved visit photos from disk?')) return;
  const msg = document.getElementById('settingsSavedMsg');
  try {
    const res = await fetch('/api/photos/clear', {method: 'POST'});
    const out = await res.json();
    msg.textContent = out.ok
      ? `Deleted ${out.deleted_files} photo file(s).`
      : 'Delete failed: ' + (out.error || 'unknown error');
    loadSummary();
  } catch (err) {
    msg.textContent = 'Delete failed: ' + err;
  }
}

function refreshCurrentView() {
  if (currentTab === 'live') {
    tickLiveStatus();
  } else if (currentTab === 'settings') {
    loadSettings();
  } else if (currentTab === 'visit' && currentVisitId !== null) {
    loadVisitDetail(currentVisitId);
  } else if (currentTab === 'photos') {
    loadAllPhotos();
  } else {
    loadSummary();
  }
}

window.addEventListener('hashchange', handleHash);
handleHash();

// Real-time Server-Sent Events: server only pushes when DB, settings, or live status actually changes
let sseSource = null;
function connectRealtimeEvents() {
  if (sseSource) sseSource.close();
  sseSource = new EventSource('/api/events');
  sseSource.addEventListener('db_changed', () => {
    if (currentTab === 'overview') loadSummary();
    else if (currentTab === 'visit' && currentVisitId !== null) loadVisitDetail(currentVisitId);
    else if (currentTab === 'photos') loadAllPhotos();
    else if (currentTab === 'settings') loadSettings();
  });
  sseSource.addEventListener('live_changed', () => {
    if (currentTab === 'live') tickLiveStatus();
  });
  sseSource.onerror = () => {
    // Browser auto-reconnects; fallback poll keeps UI fresh if disconnected
  };
}
connectRealtimeEvents();
setInterval(() => {
  if (!sseSource || sseSource.readyState !== EventSource.OPEN) {
    if (currentTab === 'overview') loadSummary();
  }
}, 10000);
</script>
</body>
</html>
"""


def parse_iso_seconds(start_iso: str, end_iso: str) -> float | None:
    try:
        t0 = datetime.fromisoformat(start_iso.replace("Z", "+00:00"))
        t1 = datetime.fromisoformat(end_iso.replace("Z", "+00:00"))
        return max(0.0, (t1 - t0).total_seconds())
    except Exception:
        return None


class DashboardServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address, handler_cls, db_path: Path, base_dir: Path) -> None:
        super().__init__(server_address, handler_cls)
        self.db_path = db_path
        self.base_dir = base_dir


class DashboardHandler(BaseHTTPRequestHandler):
    server: DashboardServer

    def log_message(self, format: str, *args) -> None:
        sys.stdout.write(f"[web] {self.address_string()} - {format % args}\n")
        sys.stdout.flush()

    def _connect_db(self, readonly: bool = True) -> sqlite3.Connection:
        if readonly:
            conn = sqlite3.connect(f"file:{self.server.db_path}?mode=ro", uri=True, timeout=3.0)
        else:
            conn = sqlite3.connect(str(self.server.db_path), timeout=3.0)
        conn.row_factory = sqlite3.Row
        return conn

    def _has_table(self, conn: sqlite3.Connection, table_name: str) -> bool:
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table_name,)
        ).fetchone()
        return row is not None

    def _media_url_for(self, img_path_str: str | None) -> str | None:
        if not img_path_str:
            return None
        p = Path(img_path_str)
        if not p.is_absolute():
            p = (self.server.base_dir / p).resolve()
        else:
            p = p.resolve()
        data_root = (self.server.base_dir / "data").resolve()
        try:
            rel = p.relative_to(data_root)
            return "/media/" + quote(rel.as_posix())
        except ValueError:
            return f"/visits-img/{quote(Path(img_path_str).name)}"

    def _collect_all_photos(self, conn: sqlite3.Connection | None) -> list[dict]:
        """Combine visit photos (from DB + data/visits) and dataset captures (data/captures)."""
        photos: list[dict] = []
        seen_paths: set[Path] = set()
        data_root = (self.server.base_dir / "data").resolve()

        # 1. Indexed visit photos from DB
        if conn is not None:
            if self._has_table(conn, "visit_photos"):
                for r in conn.execute(
                    """
                    SELECT vp.id, vp.visit_id, vp.timestamp, vp.score, vp.species, vp.image, vp.is_best
                    FROM visit_photos vp
                    ORDER BY vp.id DESC
                    """
                ).fetchall():
                    p = (self.server.base_dir / r["image"]).resolve() if not Path(r["image"]).is_absolute() else Path(r["image"]).resolve()
                    if not p.is_file():
                        continue
                    seen_paths.add(p)
                    photos.append(
                        {
                            "category": "visit",
                            "visit_id": r["visit_id"],
                            "timestamp": r["timestamp"],
                            "score": r["score"],
                            "species": r["species"],
                            "is_best": bool(r["is_best"]),
                            "filename": p.name,
                            "url": self._media_url_for(str(p)),
                            "mtime": p.stat().st_mtime,
                        }
                    )

            # Fallback for older visits that only stored visits.image
            for r in conn.execute(
                "SELECT id, start, best_score, species, image FROM visits WHERE image IS NOT NULL ORDER BY id DESC"
            ).fetchall():
                p = (self.server.base_dir / r["image"]).resolve() if not Path(r["image"]).is_absolute() else Path(r["image"]).resolve()
                if not p.is_file() or p in seen_paths:
                    continue
                seen_paths.add(p)
                photos.append(
                    {
                        "category": "visit",
                        "visit_id": r["id"],
                        "timestamp": r["start"],
                        "score": r["best_score"],
                        "species": r["species"],
                        "is_best": True,
                        "filename": p.name,
                        "url": self._media_url_for(str(p)),
                        "mtime": p.stat().st_mtime,
                    }
                )

        # 2. Any extra JPEGs inside data/visits
        visits_dir = data_root / "visits"
        if visits_dir.is_dir():
            for p in sorted(visits_dir.glob("*.jpg"), key=lambda x: x.stat().st_mtime, reverse=True):
                rp = p.resolve()
                if rp in seen_paths:
                    continue
                seen_paths.add(rp)
                ts = datetime.fromtimestamp(rp.stat().st_mtime, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                photos.append(
                    {
                        "category": "visit",
                        "visit_id": None,
                        "timestamp": ts,
                        "score": None,
                        "species": None,
                        "is_best": False,
                        "filename": rp.name,
                        "url": self._media_url_for(str(rp)),
                        "mtime": rp.stat().st_mtime,
                    }
                )

        # 3. Dataset capture photos inside data/captures/**/*.(jpg|jpeg|png)
        captures_dir = data_root / "captures"
        if captures_dir.is_dir():
            for p in captures_dir.rglob("*"):
                if not p.is_file() or p.suffix.lower() not in {".jpg", ".jpeg", ".png"}:
                    continue
                rp = p.resolve()
                if rp in seen_paths:
                    continue
                seen_paths.add(rp)
                group = rp.parent.name
                label = "no_bird" if "no_bird" in group.lower() else ("bird" if "bird" in group.lower() else "capture")
                ts = datetime.fromtimestamp(rp.stat().st_mtime, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                photos.append(
                    {
                        "category": "capture",
                        "visit_id": None,
                        "group": group,
                        "label": label,
                        "timestamp": ts,
                        "score": None,
                        "species": None,
                        "is_best": False,
                        "filename": rp.name,
                        "url": self._media_url_for(str(rp)),
                        "mtime": rp.stat().st_mtime,
                    }
                )

        photos.sort(key=lambda item: (item.get("timestamp") or "", item.get("mtime", 0.0)), reverse=True)
        for item in photos:
            item.pop("mtime", None)
        return photos

    def _send_bytes(self, content: bytes, content_type: str, status: int = 200, extra_headers: dict[str, str] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(content)

    def _send_json(self, payload: object, status: int = 200) -> None:
        self._send_bytes(json.dumps(payload).encode("utf-8"), "application/json; charset=utf-8", status=status)

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path

        if path == "/" or path == "/index.html":
            self._send_bytes(HTML_PAGE.encode("utf-8"), "text/html; charset=utf-8")
            return

        if path == "/api/summary":
            self._handle_summary()
            return

        if path == "/api/events":
            self._handle_events()
            return

        if path == "/api/photos":
            self._handle_photos()
            return

        if path == "/api/live/stream.mjpg":
            self._handle_live_mjpeg()
            return

        if path == "/api/live/frame.jpg":
            self._handle_live_frame()
            return

        if path == "/api/live/status":
            self._handle_live_status()
            return

        if path == "/api/settings":
            self._handle_get_settings()
            return

        parts = [p for p in path.split("/") if p]
        if len(parts) == 3 and parts[0] == "api" and parts[1] == "visits":
            try:
                self._handle_visit_detail(int(parts[2]))
                return
            except ValueError:
                self._send_json({"error": "Invalid visit ID"}, status=400)
                return

        if path.startswith("/api/export/") and path.endswith(".csv"):
            table = path[len("/api/export/") : -len(".csv")]
            self._handle_export_csv(table)
            return

        if path.startswith("/media/"):
            rel = unquote(path[len("/media/") :])
            self._handle_media(rel)
            return

        if path.startswith("/visits-img/"):
            filename = Path(unquote(path[len("/visits-img/") :])).name
            self._handle_media(f"visits/{filename}")
            return

        self._send_bytes(b"Not found", "text/plain; charset=utf-8", status=HTTPStatus.NOT_FOUND)

    def do_DELETE(self) -> None:
        parsed = urlparse(self.path)
        parts = [p for p in parsed.path.split("/") if p]
        if len(parts) == 3 and parts[0] == "api" and parts[1] == "visits":
            try:
                self._handle_delete_visit(int(parts[2]))
                return
            except ValueError:
                self._send_json({"ok": False, "error": "Invalid visit ID"}, status=400)
                return
        self._send_json({"ok": False, "error": "Not found"}, status=404)

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path == "/api/settings":
            self._handle_post_settings()
            return
        if parsed.path == "/api/photos/clear":
            self._handle_clear_photos()
            return
        parts = [p for p in parsed.path.split("/") if p]
        if len(parts) == 4 and parts[0] == "api" and parts[1] == "visits" and parts[3] == "delete":
            try:
                self._handle_delete_visit(int(parts[2]))
                return
            except ValueError:
                self._send_json({"ok": False, "error": "Invalid visit ID"}, status=400)
                return
        if len(parts) == 4 and parts[0] == "api" and parts[1] == "visits" and parts[3] == "check":
            try:
                visit_id = int(parts[2])
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length) or b"{}")
                checked = 1 if body.get("checked") else 0
                conn = self._connect_db(readonly=False)
                try:
                    conn.execute("UPDATE visits SET checked = ? WHERE id = ?", (checked, visit_id))
                    conn.commit()
                finally:
                    conn.close()
                self._send_json({"ok": True, "id": visit_id, "checked": checked})
            except Exception as exc:
                self._send_json({"ok": False, "error": str(exc)}, status=400)
            return
        self._send_json({"ok": False, "error": "Not found"}, status=404)

    def _file_sig(self, p: Path) -> tuple[int, int]:
        try:
            st = p.stat()
            return (st.st_mtime_ns, st.st_size)
        except OSError:
            return (0, 0)

    def _handle_events(self) -> None:
        """Lightweight SSE stream that pushes only when DB, settings, or live_status changes."""
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store, no-cache")
        self.send_header("Connection", "keep-alive")
        self.end_headers()

        db_p = self.server.db_path
        wal_p = Path(str(db_p) + "-wal")
        settings_p = self._settings_file()
        live_p = (self.server.base_dir / "data" / "live_status.json").resolve()

        def db_sig() -> tuple:
            return (self._file_sig(db_p), self._file_sig(wal_p), self._file_sig(settings_p))

        last_db = db_sig()
        last_live = self._file_sig(live_p)
        last_ping = time.monotonic()

        try:
            self.wfile.write(b"event: connected\ndata: {}\n\n")
            self.wfile.flush()
            while True:
                time.sleep(0.5)
                cur_db = db_sig()
                if cur_db != last_db:
                    last_db = cur_db
                    self.wfile.write(b"event: db_changed\ndata: {}\n\n")
                    self.wfile.flush()
                    last_ping = time.monotonic()

                cur_live = self._file_sig(live_p)
                if cur_live != last_live:
                    last_live = cur_live
                    self.wfile.write(b"event: live_changed\ndata: {}\n\n")
                    self.wfile.flush()
                    last_ping = time.monotonic()

                if time.monotonic() - last_ping >= 15.0:
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
                    last_ping = time.monotonic()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    def _handle_summary(self) -> None:
        if not self.server.db_path.exists():
            all_photos = self._collect_all_photos(None)
            self._send_json(
                {
                    "db_path": str(self.server.db_path),
                    "totals": {
                        "runs": 0,
                        "visits": 0,
                        "frames": 0,
                        "motion": 0,
                        "classified": 0,
                        "errors": 0,
                        "total_photos": len(all_photos),
                        "visit_photos": sum(1 for p in all_photos if p["category"] == "visit"),
                        "capture_photos": sum(1 for p in all_photos if p["category"] == "capture"),
                    },
                    "latest_climate": None,
                    "latest_numbers": None,
                    "runs": [],
                    "visits": [],
                    "climate": [],
                    "numbers": [],
                    "errors": [],
                }
            )
            return

        conn = self._connect_db(readonly=True)
        try:
            has_vp = self._has_table(conn, "visit_photos")
            runs = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT
                        r.id, r.started_at, r.mode, r.model_file, r.code_version,
                        COALESCE(SUM(n.frames), 0) AS frames,
                        COALESCE(SUM(n.motion), 0) AS motion,
                        COALESCE(SUM(n.classified), 0) AS classified,
                        (SELECT COUNT(*) FROM visits v WHERE v.run_id = r.id) AS visits,
                        (SELECT COUNT(*) FROM climate c WHERE c.run_id = r.id) AS climate_rows,
                        (SELECT COUNT(*) FROM errors e WHERE e.run_id = r.id) AS errors,
                        AVG(n.classify_avg_ms) AS cls_avg_ms,
                        MAX(n.classify_max_ms) AS cls_max_ms
                    FROM runs r
                    LEFT JOIN numbers n ON n.run_id = r.id
                    GROUP BY r.id
                    ORDER BY r.id DESC
                    LIMIT 25
                    """
                ).fetchall()
            ]
            visits = []
            for row in conn.execute("SELECT * FROM visits ORDER BY id DESC LIMIT 30").fetchall():
                d = dict(row)
                d["image_url"] = self._media_url_for(d.get("image"))
                if has_vp:
                    cnt = conn.execute(
                        "SELECT COUNT(*) FROM visit_photos WHERE visit_id = ?", (d["id"],)
                    ).fetchone()[0]
                    d["photo_count"] = cnt if cnt > 0 else (1 if d.get("image") else 0)
                else:
                    d["photo_count"] = 1 if d.get("image") else 0
                visits.append(d)

            climate = [
                dict(r)
                for r in conn.execute("SELECT * FROM climate ORDER BY id DESC LIMIT 60").fetchall()
            ]
            numbers = [
                dict(r)
                for r in conn.execute("SELECT * FROM numbers ORDER BY id DESC LIMIT 30").fetchall()
            ]
            errors = [
                dict(r)
                for r in conn.execute("SELECT * FROM errors ORDER BY id DESC LIMIT 30").fetchall()
            ]
            totals_row = conn.execute(
                """
                SELECT
                    (SELECT COUNT(*) FROM runs) AS runs,
                    (SELECT COUNT(*) FROM visits) AS visits,
                    COALESCE((SELECT SUM(frames) FROM numbers), 0) AS frames,
                    COALESCE((SELECT SUM(motion) FROM numbers), 0) AS motion,
                    COALESCE((SELECT SUM(classified) FROM numbers), 0) AS classified,
                    (SELECT COUNT(*) FROM errors) AS errors
                """
            ).fetchone()
            all_photos = self._collect_all_photos(conn)
            totals = dict(totals_row) if totals_row else {}
            totals["total_photos"] = len(all_photos)
            totals["visit_photos"] = sum(1 for p in all_photos if p["category"] == "visit")
            totals["capture_photos"] = sum(1 for p in all_photos if p["category"] == "capture")

            self._send_json(
                {
                    "db_path": str(self.server.db_path),
                    "totals": totals,
                    "latest_climate": climate[0] if climate else None,
                    "latest_numbers": numbers[0] if numbers else None,
                    "runs": runs,
                    "visits": visits,
                    "climate": climate,
                    "numbers": numbers,
                    "errors": errors,
                }
            )
        finally:
            conn.close()

    def _handle_visit_detail(self, visit_id: int) -> None:
        if not self.server.db_path.exists():
            self._send_json({"error": "Database not found"}, status=404)
            return
        conn = self._connect_db(readonly=True)
        try:
            row = conn.execute("SELECT * FROM visits WHERE id = ?", (visit_id,)).fetchone()
            if row is None:
                self._send_json({"error": "Visit not found"}, status=404)
                return
            visit = dict(row)
            visit["image_url"] = self._media_url_for(visit.get("image"))

            run_row = conn.execute("SELECT * FROM runs WHERE id = ?", (visit["run_id"],)).fetchone()
            clim_row = conn.execute(
                """
                SELECT * FROM climate
                WHERE run_id = ? AND timestamp <= ?
                ORDER BY id DESC LIMIT 1
                """,
                (visit["run_id"], visit["end"]),
            ).fetchone()

            prev_row = conn.execute(
                "SELECT id FROM visits WHERE id < ? ORDER BY id DESC LIMIT 1", (visit_id,)
            ).fetchone()
            next_row = conn.execute(
                "SELECT id FROM visits WHERE id > ? ORDER BY id ASC LIMIT 1", (visit_id,)
            ).fetchone()

            photos: list[dict] = []
            if self._has_table(conn, "visit_photos"):
                for p in conn.execute(
                    """
                    SELECT id, visit_id, timestamp, score, species, image, is_best
                    FROM visit_photos
                    WHERE visit_id = ?
                    ORDER BY id ASC
                    """,
                    (visit_id,),
                ).fetchall():
                    photos.append(
                        {
                            "id": p["id"],
                            "visit_id": p["visit_id"],
                            "timestamp": p["timestamp"],
                            "score": p["score"],
                            "species": p["species"],
                            "is_best": bool(p["is_best"]),
                            "filename": Path(p["image"]).name,
                            "url": self._media_url_for(p["image"]),
                        }
                    )

            if not photos and visit.get("image"):
                photos.append(
                    {
                        "id": None,
                        "visit_id": visit["id"],
                        "timestamp": visit["start"],
                        "score": visit["best_score"],
                        "species": visit["species"],
                        "is_best": True,
                        "filename": Path(visit["image"]).name,
                        "url": self._media_url_for(visit["image"]),
                    }
                )

            self._send_json(
                {
                    "visit": visit,
                    "duration_s": parse_iso_seconds(visit["start"], visit["end"]),
                    "run": dict(run_row) if run_row else None,
                    "nearest_climate": dict(clim_row) if clim_row else None,
                    "prev_id": prev_row["id"] if prev_row else None,
                    "next_id": next_row["id"] if next_row else None,
                    "photos": photos,
                }
            )
        finally:
            conn.close()

    def _handle_photos(self) -> None:
        conn = self._connect_db(readonly=True) if self.server.db_path.exists() else None
        try:
            photos = self._collect_all_photos(conn)
            self._send_json({"count": len(photos), "photos": photos})
        finally:
            if conn is not None:
                conn.close()

    def _latest_frame_path(self) -> Path | None:
        if SHM_LIVE_FRAME.is_file():
            return SHM_LIVE_FRAME
        fallback = (self.server.base_dir / "data" / "latest.jpg").resolve()
        if fallback.is_file():
            return fallback
        return None

    def _handle_live_frame(self) -> None:
        p = self._latest_frame_path()
        if p is None:
            self._send_bytes(b"No live frame yet (is station.py running?)", "text/plain; charset=utf-8", status=404)
            return
        self._send_bytes(p.read_bytes(), "image/jpeg")

    def _handle_live_mjpeg(self) -> None:
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
        self.send_header("Pragma", "no-cache")
        self.end_headers()

        last_mtime_ns = -1
        last_hb = 0.0
        try:
            while True:
                now = time.monotonic()
                if now - last_hb >= 1.0:
                    try:
                        SHM_LIVE_HEARTBEAT.touch()
                    except OSError:
                        pass
                    last_hb = now

                p = self._latest_frame_path()
                if p is not None:
                    try:
                        st = p.stat()
                        if st.st_mtime_ns != last_mtime_ns and st.st_size > 0:
                            data = p.read_bytes()
                            if data:
                                last_mtime_ns = st.st_mtime_ns
                                header = (
                                    b"--frame\r\n"
                                    b"Content-Type: image/jpeg\r\n"
                                    + f"Content-Length: {len(data)}\r\n\r\n".encode("ascii")
                                )
                                self.wfile.write(header + data + b"\r\n")
                                self.wfile.flush()
                    except OSError:
                        pass
                time.sleep(0.015)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    def _handle_live_status(self) -> None:
        status_p = (self.server.base_dir / "data" / "live_status.json").resolve()
        frame_p = self._latest_frame_path()
        payload: dict = {}
        if status_p.is_file():
            try:
                payload = json.loads(status_p.read_text(encoding="utf-8"))
            except Exception:
                payload = {}
        if frame_p is not None:
            age_s = max(0.0, datetime.now(tz=timezone.utc).timestamp() - frame_p.stat().st_mtime)
            payload["age_s"] = round(age_s, 2)
        else:
            payload["age_s"] = None
        self._send_json(payload)

    def _settings_file(self) -> Path:
        return (self.server.base_dir / "data" / "settings.json").resolve()

    def _read_settings(self) -> dict:
        defaults = {
            "record_visits": False,
            "max_photos_per_visit": 5,
            "bird_threshold": 0.60,
        }
        p = self._settings_file()
        if p.is_file():
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                if "record_visits" in data:
                    defaults["record_visits"] = bool(data["record_visits"])
                elif "save_visit_photos" in data:
                    defaults["record_visits"] = bool(data["save_visit_photos"])
                if "max_photos_per_visit" in data:
                    defaults["max_photos_per_visit"] = int(data["max_photos_per_visit"])
                if "bird_threshold" in data:
                    defaults["bird_threshold"] = float(data["bird_threshold"])
            except Exception:
                pass
        return defaults

    def _handle_get_settings(self) -> None:
        self._send_json(self._read_settings())

    def _handle_post_settings(self) -> None:
        try:
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length) or b"{}")
            cur = self._read_settings()
            if "record_visits" in body:
                cur["record_visits"] = bool(body["record_visits"])
            elif "save_visit_photos" in body:
                cur["record_visits"] = bool(body["save_visit_photos"])
            if "max_photos_per_visit" in body:
                cur["max_photos_per_visit"] = max(1, min(30, int(body["max_photos_per_visit"])))
            if "bird_threshold" in body:
                cur["bird_threshold"] = round(max(0.05, min(0.99, float(body["bird_threshold"]))), 2)
            p = self._settings_file()
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_suffix(".tmp.json")
            tmp.write_text(json.dumps(cur, indent=2), encoding="utf-8")
            tmp.replace(p)
            self._send_json({"ok": True, "settings": cur})
        except Exception as exc:
            self._send_json({"ok": False, "error": str(exc)}, status=400)

    def _handle_delete_visit(self, visit_id: int) -> None:
        if not self.server.db_path.exists():
            self._send_json({"ok": False, "error": "Database not found"}, status=404)
            return

        visits_root = (self.server.base_dir / "data" / "visits").resolve()
        photo_paths: set[Path] = set()
        conn = self._connect_db(readonly=False)
        try:
            row = conn.execute("SELECT id, image FROM visits WHERE id = ?", (visit_id,)).fetchone()
            if row is None:
                self._send_json({"ok": False, "error": "Visit not found"}, status=404)
                return

            if row["image"]:
                p = Path(row["image"])
                photo_paths.add(p.resolve() if p.is_absolute() else (self.server.base_dir / p).resolve())

            if self._has_table(conn, "visit_photos"):
                for pr in conn.execute(
                    "SELECT image FROM visit_photos WHERE visit_id = ?", (visit_id,)
                ).fetchall():
                    if pr["image"]:
                        p = Path(pr["image"])
                        photo_paths.add(
                            p.resolve() if p.is_absolute() else (self.server.base_dir / p).resolve()
                        )
                conn.execute("DELETE FROM visit_photos WHERE visit_id = ?", (visit_id,))

            conn.execute("DELETE FROM visits WHERE id = ?", (visit_id,))
            conn.commit()
        finally:
            conn.close()

        deleted_files = 0
        for p in photo_paths:
            if str(p).startswith(str(visits_root)) and p.is_file():
                p.unlink(missing_ok=True)
                deleted_files += 1

        self._send_json({"ok": True, "id": visit_id, "deleted_files": deleted_files})

    def _handle_clear_photos(self) -> None:
        deleted = 0
        visits_dir = (self.server.base_dir / "data" / "visits").resolve()
        if visits_dir.is_dir():
            for p in visits_dir.glob("*"):
                if p.is_file() and p.suffix.lower() in {".jpg", ".jpeg", ".png"}:
                    p.unlink(missing_ok=True)
                    deleted += 1
        if self.server.db_path.exists():
            conn = self._connect_db(readonly=False)
            try:
                if self._has_table(conn, "visit_photos"):
                    conn.execute("DELETE FROM visit_photos")
                conn.execute("UPDATE visits SET image = NULL")
                conn.commit()
            finally:
                conn.close()
        self._send_json({"ok": True, "deleted_files": deleted})

    def _handle_export_csv(self, table: str) -> None:
        if table not in TABLES:
            self._send_bytes(b"Invalid table", "text/plain; charset=utf-8", status=400)
            return
        if not self.server.db_path.exists():
            self._send_bytes(b"Database not found", "text/plain; charset=utf-8", status=404)
            return
        conn = self._connect_db(readonly=True)
        try:
            if not self._has_table(conn, table):
                self._send_bytes(b"Table not found", "text/plain; charset=utf-8", status=404)
                return
            cur = conn.execute(f"SELECT * FROM {table} ORDER BY id ASC")
            cols = [d[0] for d in cur.description]
            buf = io.StringIO()
            writer = csv.writer(buf)
            writer.writerow(cols)
            for row in cur.fetchall():
                writer.writerow([row[c] for c in cols])
            self._send_bytes(
                buf.getvalue().encode("utf-8"),
                "text/csv; charset=utf-8",
                extra_headers={"Content-Disposition": f'attachment; filename="{table}.csv"'},
            )
        finally:
            conn.close()

    def _handle_media(self, rel_path: str) -> None:
        allowed_roots = [
            (self.server.base_dir / "data" / "visits").resolve(),
            (self.server.base_dir / "data" / "captures").resolve(),
        ]
        target = (self.server.base_dir / "data" / rel_path).resolve()
        if not any(str(target).startswith(str(root)) for root in allowed_roots) or not target.is_file():
            self._send_bytes(b"Image not found", "text/plain; charset=utf-8", status=404)
            return
        ctype = "image/png" if target.suffix.lower() == ".png" else "image/jpeg"
        self._send_bytes(target.read_bytes(), ctype)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Bird Station Web Dashboard (no live feed)")
    p.add_argument("--host", default="0.0.0.0")
    p.add_argument("--port", type=int, default=8080)
    p.add_argument("--db", default="data/station.db")
    args = p.parse_args(argv)

    base_dir = Path.cwd()
    db_path = (base_dir / args.db).resolve() if not Path(args.db).is_absolute() else Path(args.db)

    server = DashboardServer((args.host, args.port), DashboardHandler, db_path=db_path, base_dir=base_dir)
    print(f"Bird Station Dashboard running on http://{args.host}:{args.port} (DB: {db_path})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
