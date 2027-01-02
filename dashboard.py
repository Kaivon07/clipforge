#!/usr/bin/env python3
"""
ClipForge Local Studio Dashboard — Zero-dependency, SupoClip-inspired local UI for reviewing
rendered 9:16 clips, 3-frame QA lightboxes, queue management, live YouTube Analytics + IG Insights,
and guided setup checklists.

Runs strictly on 127.0.0.1 by default:
  clipforge dashboard [--port 8765] [--no-browser]
"""

import argparse
import hmac
import ipaddress
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import webbrowser
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from dotenv import load_dotenv

PKG_DIR = Path(__file__).resolve().parent
VALID_PLATFORMS = {"youtube", "instagram"}


def _base_dir() -> Path:
    env_dir = os.getenv("CLIPFORGE_BASE_DIR", "").strip()
    if env_dir:
        return Path(env_dir).resolve()
    cur = Path.cwd().resolve()
    if (cur / ".env").exists() or (cur / "creators.json").exists():
        return cur
    if not (PKG_DIR / "presets").exists():
        return cur
    return PKG_DIR


def _safe_child(root: Path, name: str) -> Path | None:
    if not name or "/" in name or "\\" in name or ".." in name:
        return None
    root_res = root.resolve()
    cand = (root_res / name).resolve()
    if cand.parent != root_res or not cand.is_file():
        return None
    return cand


def _resolve_preset_status(base_dir: Path) -> tuple[str, bool]:
    creators_path = base_dir / "creators.json"
    if creators_path.exists():
        try:
            niche = str(json.loads(creators_path.read_text(encoding="utf-8")).get("niche") or "").strip()
            if niche:
                return niche, True
        except Exception:
            pass
    env_path = base_dir / ".env"
    if env_path.exists():
        preset_env = os.getenv("CLIPFORGE_PRESET", "").strip()
        if preset_env:
            return preset_env, True
    return "not configured", False


def _collect_state(base_dir: Path) -> dict:
    load_dotenv(base_dir / ".env", override=True)
    clips_dir = base_dir / "clips"
    verify_dir = clips_dir / "_verify"
    queue_path = base_dir / "queue.json"
    hist_path = base_dir / "post_history.json"
    stats_cache_path = base_dir / "build" / "stats_cache.json"

    queue_items = json.loads(queue_path.read_text(encoding="utf-8")) if queue_path.exists() else []
    hist_items = json.loads(hist_path.read_text(encoding="utf-8")) if hist_path.exists() else []

    by_video: dict[str, dict] = {}
    for q in queue_items:
        vp = Path(q.get("video_path") or "").name
        if vp:
            by_video[vp] = {
                "status": q.get("status", "pending"),
                "id": q.get("id"),
                "scheduled_date": q.get("scheduled_date", ""),
            }

    clips = []
    if clips_dir.exists():
        for p in sorted(clips_dir.glob("*.mp4"), key=lambda x: x.stat().st_mtime, reverse=True):
            st = p.stat()
            stem = p.stem
            frames = []
            sheet_fp = verify_dir / f"{stem}_sheet.jpg"
            if sheet_fp.exists():
                frames.append(f"/verify/{sheet_fp.name}")
            for idx in range(1, 10):
                fp = verify_dir / f"{stem}_f{idx}.jpg"
                if fp.exists():
                    frames.append(f"/verify/{fp.name}")
            qinfo = by_video.get(p.name, {})
            clips.append({
                "filename": p.name,
                "stem": stem,
                "video_path": str(p.resolve()),
                "media_url": f"/media/{p.name}",
                "size_mb": round(st.st_size / (1024 * 1024), 2),
                "modified_at": datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M"),
                "verify_frames": frames,
                "queue_status": qinfo.get("status", "unqueued"),
                "queue_id": qinfo.get("id", ""),
            })

    stats_cached = None
    if stats_cache_path.exists():
        try:
            stats_cached = json.loads(stats_cache_path.read_text(encoding="utf-8"))
        except Exception:
            stats_cached = None

    creators_db_path = base_dir / "creators_db.json"
    creators_db = []
    if creators_db_path.exists():
        try:
            cdb = json.loads(creators_db_path.read_text(encoding="utf-8"))
            creators_db = sorted(
                (cdb.get("creators") or {}).values(),
                key=lambda x: (float(x.get("avg_yt_views") or 0) + float(x.get("avg_ig_views") or 0), float(x.get("discovery_score") or 0)),
                reverse=True,
            )[:12]
        except Exception:
            creators_db = []

    fb_path = base_dir / "clip_feedback.json"
    clip_feedback = {}
    if fb_path.exists():
        try:
            for row in json.loads(fb_path.read_text(encoding="utf-8")):
                st = row.get("stem")
                if st:
                    clip_feedback[st] = row
        except Exception:
            clip_feedback = {}

    yt_secret = base_dir / os.getenv("YOUTUBE_CLIENT_SECRET", "secrets/client_secret.json")
    yt_token = base_dir / os.getenv("YOUTUBE_TOKEN_FILE", "secrets/youtube_token.json")
    ig_ver = os.getenv("IG_GRAPH_VERSION", "v27.0").strip()
    m_ver = re.match(r"v(\d+)", ig_ver)
    ig_ver_ok = not (m_ver and int(m_ver.group(1)) < 22)
    preset_label, preset_configured = _resolve_preset_status(base_dir)

    checks = {
        "env_exists": (base_dir / ".env").exists(),
        "preset": preset_label,
        "preset_configured": preset_configured,
        "youtube_secret": yt_secret.exists(),
        "youtube_token": yt_token.exists(),
        "youtube_privacy": os.getenv("YOUTUBE_PRIVACY", "private").strip(),
        "instagram_ready": bool(os.getenv("IG_USER_ID", "").strip() and os.getenv("IG_ACCESS_TOKEN", "").strip()),
        "ig_graph_version": ig_ver,
        "ig_graph_version_ok": ig_ver_ok,
        "netlify_ready": bool(
            os.getenv("NETLIFY_AUTH_TOKEN", "").strip()
            and os.getenv("NETLIFY_SITE_ID", "").strip()
            and os.getenv("NETLIFY_PUBLIC_BASE_URL", "").strip()
        ),
        "privacy_site_built": (base_dir / "build" / "privacy_site" / "index.html").exists(),
        "host_ffmpeg": bool(shutil.which("ffmpeg") and shutil.which("ffprobe")),
        "host_deno": bool(shutil.which("deno")),
    }

    return {
        "workspace": str(base_dir),
        "clips": clips,
        "queue": queue_items,
        "history": hist_items,
        "checks": checks,
        "stats_cache": stats_cached,
        "creators_db": creators_db,
        "clip_feedback": clip_feedback,
    }


HTML_PAGE = r"""<!doctype html>
<html lang="en" class="dark">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width,initial-scale=1" />
  <meta name="cf-token" content="__CF_CSRF_TOKEN__" />
  <title>ClipForge Studio</title>
  <style>
    :root {
      --bg: #fafaf9; --sidebar: #f4f4f5; --surface: #ffffff; --surface-2: #f5f5f4;
      --border: #e7e5e4; --text: #1c1917; --muted: #78716c;
      --brand: #ea580c; --brand-hover: #c2410c; --brand-soft: rgba(234,88,12,0.12);
      --ok: #16a34a; --ok-soft: rgba(22,163,74,0.12);
      --warn: #d97706; --warn-soft: rgba(217,119,6,0.12);
      --err: #dc2626; --err-soft: rgba(220,38,38,0.12);
      --shadow: 0 1px 3px rgba(0,0,0,0.06), 0 8px 24px rgba(0,0,0,0.04);
      --radius: 14px;
    }
    html.dark {
      --bg: #0c0d10; --sidebar: #111318; --surface: #171a21; --surface-2: #1e222b;
      --border: #272c38; --text: #f5f5f4; --muted: #9ca3af;
      --brand: #f97316; --brand-hover: #ea580c; --brand-soft: rgba(249,115,22,0.14);
      --ok: #22c55e; --ok-soft: rgba(34,197,94,0.14);
      --warn: #fbbf24; --warn-soft: rgba(251,191,36,0.14);
      --err: #f87171; --err-soft: rgba(248,113,113,0.14);
      --shadow: 0 1px 2px rgba(0,0,0,0.4), 0 12px 28px rgba(0,0,0,0.35);
    }
    * { box-sizing: border-box; }
    body {
      margin: 0; background: var(--bg); color: var(--text);
      font-family: "Inter", -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      -webkit-font-smoothing: antialiased;
    }
    .shell { display: grid; grid-template-columns: 256px 1fr; min-height: 100vh; }

    .sidebar {
      background: var(--sidebar); border-right: 1px solid var(--border);
      padding: 1.25rem 1rem; display: flex; flex-direction: column; gap: 1.25rem;
      position: sticky; top: 0; height: 100vh;
    }
    @media (max-width: 900px) { .shell { grid-template-columns: 1fr; } .sidebar { display: none; } }
    .logo { display: flex; align-items: center; gap: .7rem; padding: .25rem .4rem; font-weight: 700; font-size: 1.08rem; letter-spacing: -0.02em; }
    .logo-mark {
      width: 34px; height: 34px; border-radius: 10px; background: linear-gradient(135deg, var(--brand), #fb923c);
      display: grid; place-items: center; color: #fff; font-weight: 800; box-shadow: 0 4px 12px var(--brand-soft);
    }
    .nav { display: flex; flex-direction: column; gap: .3rem; }
    .nav-btn {
      width: 100%; display: flex; align-items: center; justify-content: space-between;
      border: 0; background: transparent; color: var(--muted); padding: .65rem .8rem;
      border-radius: 10px; font-weight: 600; font-size: .88rem; cursor: pointer; transition: .15s ease;
    }
    .nav-btn:hover { background: var(--surface-2); color: var(--text); }
    .nav-btn.active { background: var(--brand-soft); color: var(--brand); }
    .nav-left { display: flex; align-items: center; gap: .65rem; }
    .nav-count { font-size: .75rem; padding: .1rem .45rem; border-radius: 999px; background: var(--surface); border: 1px solid var(--border); color: var(--muted); }
    .sidebar-foot { margin-top: auto; background: var(--surface); border: 1px solid var(--border); border-radius: 12px; padding: .85rem; display: flex; flex-direction: column; gap: .55rem; }
    .progress-track { height: 6px; border-radius: 999px; background: var(--surface-2); overflow: hidden; }
    .progress-fill { height: 100%; background: linear-gradient(90deg, var(--brand), #22c55e); border-radius: 999px; transition: width .25s ease; }

    .main-col { display: flex; flex-direction: column; min-width: 0; }
    .topbar {
      position: sticky; top: 0; z-index: 20; background: color-mix(in srgb, var(--bg) 86%, transparent);
      backdrop-filter: blur(12px); border-bottom: 1px solid var(--border);
      padding: .9rem 1.75rem; display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: .9rem;
    }
    .page-title { font-size: 1.05rem; font-weight: 700; letter-spacing: -0.01em; }
    .pills { display: flex; flex-wrap: wrap; gap: .45rem; align-items: center; }
    .pill {
      display: inline-flex; align-items: center; gap: .38rem; font-size: .75rem; font-weight: 600;
      padding: .25rem .65rem; border-radius: 999px; border: 1px solid var(--border); background: var(--surface); color: var(--muted);
    }
    .pill .dot { width: 7px; height: 7px; border-radius: 999px; background: currentColor; }
    .pill.ok { color: var(--ok); background: var(--ok-soft); border-color: color-mix(in srgb, var(--ok) 35%, transparent); }
    .pill.warn { color: var(--warn); background: var(--warn-soft); border-color: color-mix(in srgb, var(--warn) 35%, transparent); }
    .pill.neutral { color: var(--text); background: var(--surface-2); }

    .actions { display: flex; gap: .5rem; align-items: center; flex-wrap: wrap; }
    button {
      display: inline-flex; align-items: center; gap: .4rem; font: inherit; font-weight: 600; font-size: .84rem;
      border: 0; border-radius: 10px; padding: .52rem .9rem; cursor: pointer; transition: .15s ease;
    }
    button.primary { background: var(--brand); color: #fff; box-shadow: 0 2px 10px var(--brand-soft); }
    button.primary:hover { background: var(--brand-hover); }
    button.ghost { background: var(--surface); color: var(--text); border: 1px solid var(--border); }
    button.ghost:hover { background: var(--surface-2); }
    button.danger { background: var(--err-soft); color: var(--err); border: 1px solid color-mix(in srgb, var(--err) 35%, transparent); }
    button:disabled { opacity: .48; cursor: not-allowed; }

    .content { max-width: 1240px; width: 100%; margin: 0 auto; padding: 1.5rem 1.75rem 2.5rem; }
    .mobile-tabs { display: none; gap: .4rem; margin-bottom: 1rem; flex-wrap: wrap; }
    @media (max-width: 900px) { .mobile-tabs { display: flex; } }

    .hero-empty {
      background: var(--surface); border: 1px solid var(--border); border-radius: var(--radius);
      padding: 2rem; box-shadow: var(--shadow); display: grid; grid-template-columns: 1.3fr 1fr; gap: 1.5rem; align-items: center;
    }
    @media (max-width: 820px) { .hero-empty { grid-template-columns: 1fr; } }
    .hero-empty h2 { margin: 0 0 .45rem; font-size: 1.25rem; letter-spacing: -0.02em; }
    .muted { color: var(--muted); font-size: .86rem; line-height: 1.5; }
    .code-box {
      background: var(--surface-2); border: 1px solid var(--border); border-radius: 10px;
      padding: .75rem .9rem; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: .8rem;
      display: flex; align-items: center; justify-content: space-between; gap: .6rem; overflow-x: auto;
    }

    .grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(300px, 1fr)); gap: 1.15rem; }
    .card {
      background: var(--surface); border: 1px solid var(--border); border-radius: var(--radius);
      padding: 1rem; box-shadow: var(--shadow); display: flex; flex-direction: column; gap: .8rem; transition: transform .15s ease, border-color .15s ease;
    }
    .card:hover { border-color: color-mix(in srgb, var(--brand) 45%, var(--border)); }
    .video-wrap { position: relative; border-radius: 10px; overflow: hidden; background: #000; aspect-ratio: 9 / 16; max-height: 410px; width: 100%; }
    video { width: 100%; height: 100%; object-fit: contain; display: block; }
    .frames { display: grid; grid-template-columns: repeat(3, 1fr); gap: .4rem; }
    .frame-btn { padding: 0; border: 1px solid var(--border); border-radius: 8px; overflow: hidden; background: var(--surface-2); cursor: pointer; position: relative; }
    .frame-btn img { width: 100%; display: block; aspect-ratio: 9/16; object-fit: cover; }
    .frame-tag { position: absolute; bottom: 4px; left: 4px; font-size: .66rem; font-weight: 700; padding: .1rem .35rem; border-radius: 4px; background: rgba(0,0,0,.72); color: #fff; }

    .kpis { display: grid; grid-template-columns: repeat(auto-fit, minmax(190px, 1fr)); gap: .95rem; margin-bottom: 1.25rem; }
    .kpi { background: var(--surface); border: 1px solid var(--border); border-radius: var(--radius); padding: 1rem 1.1rem; box-shadow: var(--shadow); }
    .kpi .val { font-size: 1.65rem; font-weight: 800; letter-spacing: -0.03em; margin-top: .25rem; }
    .bar-track { height: 7px; border-radius: 999px; background: var(--surface-2); overflow: hidden; margin-top: .35rem; }
    .bar-fill { height: 100%; border-radius: 999px; background: linear-gradient(90deg, var(--brand), #fb923c); }

    .step-card {
      background: var(--surface); border: 1px solid var(--border); border-radius: var(--radius);
      padding: 1rem 1.15rem; box-shadow: var(--shadow); display: flex; flex-direction: column; gap: .55rem;
    }
    .row { display: flex; align-items: center; justify-content: space-between; gap: .6rem; flex-wrap: wrap; }
    input, textarea {
      width: 100%; background: var(--surface-2); border: 1px solid var(--border); color: var(--text);
      border-radius: 9px; padding: .58rem .75rem; font: inherit; font-size: .88rem;
    }
    label { display: block; font-size: .78rem; font-weight: 600; color: var(--muted); margin-bottom: .25rem; }
    .modal-bg { position: fixed; inset: 0; background: rgba(0,0,0,.72); backdrop-filter: blur(4px); display: none; align-items: center; justify-content: center; padding: 1rem; z-index: 60; }
    .modal-bg.open { display: flex; }
    .modal {
      background: var(--surface); border: 1px solid var(--border); border-radius: 16px;
      max-width: 560px; width: 100%; padding: 1.3rem; display: flex; flex-direction: column; gap: .85rem; max-height: 92vh; overflow-y: auto; box-shadow: var(--shadow);
    }
    pre { background: var(--surface-2); border: 1px solid var(--border); border-radius: 10px; padding: .85rem; font-size: .8rem; overflow-x: auto; white-space: pre-wrap; margin: 0; }
    .hidden { display: none !important; }
    a { color: var(--brand); text-decoration: none; font-weight: 600; }
    a:hover { text-decoration: underline; }
  </style>
</head>
<body>
  <div class="shell">
    <aside class="sidebar">
      <div class="logo">
        <div class="logo-mark">CF</div>
        <div>
          <div>ClipForge</div>
          <div id="preset-sub" class="muted" style="font-size:.73rem;font-weight:500;">preset: checking...</div>
        </div>
      </div>

      <nav class="nav" id="sidebar-nav">
        <button class="nav-btn active" data-tab="clips"><span class="nav-left"><span>Clips Gallery</span></span><span class="nav-count" id="cnt-clips">0</span></button>
        <button class="nav-btn" data-tab="queue"><span class="nav-left"><span>Queue &amp; History</span></span><span class="nav-count" id="cnt-queue">0</span></button>
        <button class="nav-btn" data-tab="stats"><span class="nav-left"><span>Stats &amp; Playbook</span></span><span class="nav-count" id="cnt-stats">Live</span></button>
        <button class="nav-btn" data-tab="setup"><span class="nav-left"><span>Setup Checklist</span></span><span class="nav-count" id="cnt-setup">0/6</span></button>
      </nav>

      <div class="sidebar-foot">
        <div class="row"><strong style="font-size:.82rem;">Studio Readiness</strong><span id="setup-pct" class="muted" style="font-size:.76rem;">0/6</span></div>
        <div class="progress-track"><div id="setup-bar" class="progress-fill" style="width:0%"></div></div>
        <div id="ws-label" class="muted" style="font-size:.72rem;word-break:break-all;"></div>
      </div>
    </aside>

    <div class="main-col">
      <header class="topbar">
        <div class="page-title" id="topbar-title">Clips Gallery</div>
        <div class="pills" id="header-pills"></div>
        <div class="actions">
          <button class="ghost" id="btn-theme" title="Toggle light/dark">Theme</button>
          <button class="ghost" id="btn-refresh">Refresh</button>
          <button class="ghost" id="btn-dry-run">Dry Run</button>
          <button class="primary" id="btn-publish-next">Publish Next</button>
        </div>
      </header>

      <main class="content">
        <div class="mobile-tabs" id="mobile-nav">
          <button class="ghost" data-tab="clips">Clips</button>
          <button class="ghost" data-tab="queue">Queue</button>
          <button class="ghost" data-tab="stats">Stats</button>
          <button class="ghost" data-tab="setup">Setup</button>
        </div>
        <section id="tab-clips"></section>
        <section id="tab-queue" class="hidden"></section>
        <section id="tab-stats" class="hidden"></section>
        <section id="tab-setup" class="hidden"></section>
      </main>
    </div>
  </div>

  <div id="queue-modal" class="modal-bg">
    <form id="queue-form" class="modal">
      <div class="row">
        <strong style="font-size:1.05rem;">Add Clip to Queue</strong>
        <button type="button" class="ghost" id="btn-close-modal">Close</button>
      </div>
      <input type="hidden" id="f-video-path" />
      <div><label>Clip ID</label><input id="f-id" required /></div>
      <div><label>Target Platforms (youtube, instagram — instagram is always public)</label><input id="f-platforms" value="youtube" required /></div>
      <div><label>Scheduled Date (optional YYYY-MM-DD)</label><input id="f-date" placeholder="Leave blank for immediate" /></div>
      <div>
        <div class="row"><label style="margin:0;">YouTube Title (&lt; 55 chars recommended)</label><span id="yt-len" class="muted" style="font-size:.75rem;">0 / 55</span></div>
        <input id="f-yt-title" style="margin-top:.25rem;" />
      </div>
      <div><label>YouTube Description</label><textarea id="f-yt-desc" rows="2"></textarea></div>
      <div><label>Instagram Caption</label><textarea id="f-ig-cap" rows="2"></textarea></div>
      <div class="row">
        <div style="flex:1;"><label>Creator</label><input id="f-creator" /></div>
        <div style="flex:1;"><label>Topic / Game</label><input id="f-topic" /></div>
      </div>
      <div class="row">
        <div style="flex:1;"><label>Duration (sec)</label><input id="f-dur" type="number" step="0.1" /></div>
        <div style="flex:1;"><label>Hook Text (hook1)</label><input id="f-hook1" /></div>
      </div>
      <div style="border-top:1px solid var(--border);padding-top:.5rem;margin-top:.25rem;">
        <label style="display:flex;align-items:center;gap:.4rem;cursor:pointer;">
          <input type="checkbox" id="f-perm-verified" style="width:auto;" />
          Reuse permission verified (required in strict mode if creator lacks DB evidence)
        </label>
        <div class="row" style="margin-top:.35rem;">
          <div style="flex:1;"><label>Granted By</label><input id="f-granted-by" placeholder="e.g. Creator name" /></div>
          <div style="flex:1;"><label>Expires (YYYY-MM-DD)</label><input id="f-expires-at" placeholder="optional" /></div>
        </div>
        <div style="margin-top:.35rem;"><label>Permission Reference URL / Notes</label><input id="f-ref-url" placeholder="https://... or DM/license ref" /></div>
      </div>
      <div id="form-error" class="muted" style="color:var(--err);"></div>
      <button class="primary" type="submit">Add to Queue</button>
    </form>
  </div>

  <div id="lightbox-modal" class="modal-bg">
    <div class="modal" style="max-width:440px;">
      <div class="row">
        <strong id="lb-title">QA Frame</strong>
        <button type="button" class="ghost" id="btn-close-lb">Close</button>
      </div>
      <img id="lb-img" alt="QA Preview" style="width:100%;border-radius:10px;border:1px solid var(--border);" />
    </div>
  </div>

  <div id="log-modal" class="modal-bg">
    <div class="modal">
      <div class="row">
        <strong id="log-title">Command Output</strong>
        <button type="button" class="ghost" id="btn-close-log">Close</button>
      </div>
      <pre id="log-body"></pre>
    </div>
  </div>

  <script>
    let STATE = null;
    let ACTIVE_TAB = "clips";
    const TAB_TITLES = { clips: "Clips Gallery", queue: "Queue & History", stats: "Stats & Playbook", setup: "Setup Checklist" };

    function el(tag, attrs = {}, children = []) {
      const node = document.createElement(tag);
      for (const [k, v] of Object.entries(attrs)) {
        if (k === "class") node.className = v;
        else if (k === "text") node.textContent = v;
        else node.setAttribute(k, v);
      }
      for (const c of children) node.appendChild(typeof c === "string" ? document.createTextNode(c) : c);
      return node;
    }

    function codeCopyRow(cmdText) {
      const copyBtn = el("button", { class: "ghost", type: "button", style: "padding:.28rem .6rem;font-size:.74rem;", text: "Copy" });
      copyBtn.addEventListener("click", async () => {
        try { await navigator.clipboard.writeText(cmdText); copyBtn.textContent = "Copied"; setTimeout(() => copyBtn.textContent = "Copy", 1200); } catch (_) {}
      });
      return el("div", { class: "code-box" }, [el("span", { text: cmdText }), copyBtn]);
    }

    function showTab(name) {
      ACTIVE_TAB = name;
      document.getElementById("topbar-title").textContent = TAB_TITLES[name] || "ClipForge Studio";
      document.querySelectorAll("[data-tab]").forEach(t => t.classList.toggle("active", t.dataset.tab === name));
      ["clips", "queue", "stats", "setup"].forEach(n => {
        document.getElementById("tab-" + n).classList.toggle("hidden", n !== name);
      });
    }

    document.querySelectorAll("[data-tab]").forEach(btn => {
      btn.addEventListener("click", () => showTab(btn.dataset.tab));
    });

    function showLog(title, body) {
      document.getElementById("log-title").textContent = title;
      document.getElementById("log-body").textContent = body;
      document.getElementById("log-modal").classList.add("open");
    }

    async function api(url, opts = {}) {
      const token = document.querySelector('meta[name="cf-token"]').getAttribute("content") || "";
      const headers = Object.assign({}, opts.headers || {}, { "X-ClipForge-Token": token });
      const res = await fetch(url, Object.assign({}, opts, { headers }));
      const data = await res.json();
      if (!res.ok) throw new Error(data.error || ("HTTP " + res.status));
      return data;
    }

    function makePill(label, tone) {
      return el("span", { class: "pill " + tone }, [el("span", { class: "dot" }), el("span", { text: label })]);
    }

    function computeSetupRows(c) {
      return [
        ["Workspace Config (.env)", c.env_exists, "clipforge init", "Creates .env and preset creators.json"],
        ["OAuth Privacy Site", c.privacy_site_built, "clipforge init --brand \"YourChannel\" --email \"you@domain.com\"", "Generates build/privacy_site/ for Google OAuth"],
        ["YouTube OAuth & Analytics", c.youtube_secret && c.youtube_token, "clipforge auth --reauth", "Save Google Desktop JSON to secrets/client_secret.json first"],
        ["Instagram Graph (" + c.ig_graph_version + ")", c.instagram_ready && c.ig_graph_version_ok, "IG_GRAPH_VERSION=v27.0", "Set IG_USER_ID and IG_ACCESS_TOKEN in .env"],
        ["Netlify Public Staging", c.netlify_ready, "NETLIFY_AUTH_TOKEN / SITE_ID / PUBLIC_BASE_URL", "Deploy build/privacy_site/ once to production"],
        ["Media Worker (FFmpeg + Deno)", c.host_ffmpeg && c.host_deno, "docker compose up -d", "Install ffmpeg>=5.1 + deno locally or run Docker worker"],
      ];
    }

    function renderHeader() {
      const c = STATE.checks;
      document.getElementById("preset-sub").textContent = "preset: " + c.preset;
      document.getElementById("ws-label").textContent = STATE.workspace;

      const pills = document.getElementById("header-pills");
      pills.textContent = "";
      pills.appendChild(makePill("Preset: " + c.preset, c.preset_configured ? "ok" : "neutral"));
      pills.appendChild(makePill("YouTube", (c.youtube_secret && c.youtube_token) ? "ok" : "warn"));
      pills.appendChild(makePill("Instagram " + c.ig_graph_version, (c.instagram_ready && c.ig_graph_version_ok) ? "ok" : "warn"));
      pills.appendChild(makePill("Netlify", c.netlify_ready ? "ok" : "warn"));

      const setupRows = computeSetupRows(c);
      const done = setupRows.filter(r => r[1]).length;
      document.getElementById("cnt-clips").textContent = String(STATE.clips.length);
      document.getElementById("cnt-queue").textContent = String(STATE.queue.length);
      document.getElementById("cnt-setup").textContent = done + "/" + setupRows.length;
      document.getElementById("setup-pct").textContent = done + "/" + setupRows.length + " ready";
      document.getElementById("setup-bar").style.width = Math.round((done / setupRows.length) * 100) + "%";
    }

    function renderClips() {
      const host = document.getElementById("tab-clips");
      host.textContent = "";
      if (!STATE.clips.length) {
        const goSetup = el("button", { class: "primary", text: "Open Setup Checklist" });
        goSetup.addEventListener("click", () => showTab("setup"));
        host.appendChild(el("div", { class: "hero-empty" }, [
          el("div", {}, [
            el("h2", { text: "No rendered clips in clips/ yet" }),
            el("div", { class: "muted", text: "Scout an official creator VOD, extract transcript & audio peaks, and render a 1080x1920 60fps clip with burned word captions. Rendered MP4s and 3-frame QA strips will appear here automatically." }),
            el("div", { style: "margin-top:1rem;display:flex;gap:.6rem;flex-wrap:wrap;" }, [goSetup]),
          ]),
          el("div", { style: "display:flex;flex-direction:column;gap:.55rem;" }, [
            el("strong", { style: "font-size:.84rem;", text: "Quick Commands" }),
            codeCopyRow("clipforge scout"),
            codeCopyRow("clipforge render --src assets/raw.mp4 --start 4 --dur 20 --hook1 \"WAIT FOR IT\" --out clips/demo.mp4"),
          ]),
        ]));
        return;
      }

      const grid = el("div", { class: "grid" });
      for (const clip of STATE.clips) {
        const frames = el("div", { class: "frames" });
        const labels = ["Start", "Mid", "End"];
        clip.verify_frames.forEach((src, i) => {
          const fb = el("button", { class: "frame-btn", type: "button" }, [
            el("img", { src, alt: "QA frame" }),
            el("span", { class: "frame-tag", text: labels[i] || ("F" + (i + 1)) }),
          ]);
          fb.addEventListener("click", () => {
            document.getElementById("lb-title").textContent = clip.filename + " — " + (labels[i] || "Frame");
            document.getElementById("lb-img").src = src;
            document.getElementById("lightbox-modal").classList.add("open");
          });
          frames.appendChild(fb);
        });

        const fb = (STATE.clip_feedback || {})[clip.stem];
        const statusLabel = clip.queue_status !== "unqueued" ? clip.queue_status : (fb ? fb.verdict : "unqueued");
        const tone = (statusLabel === "posted" || statusLabel === "approved") ? "ok" : (statusLabel === "rejected" ? "err" : (statusLabel === "pending" ? "warn" : "neutral"));
        const qBtn = el("button", { class: clip.queue_status === "unqueued" ? "primary" : "ghost", text: clip.queue_status === "unqueued" ? "Queue Clip" : "Queued (" + clip.queue_status + ")" });
        if (clip.queue_status !== "unqueued") qBtn.disabled = true;
        qBtn.addEventListener("click", () => {
          document.getElementById("f-video-path").value = clip.video_path;
          document.getElementById("f-id").value = clip.stem;
          document.getElementById("form-error").textContent = "";
          document.getElementById("queue-modal").classList.add("open");
        });
        const rjBtn = el("button", { class: "danger", text: fb && fb.verdict === "rejected" ? "Rejected" : "Reject" });
        if (clip.queue_status !== "unqueued") rjBtn.classList.add("hidden");
        rjBtn.addEventListener("click", async () => {
          const guessedCreator = (clip.filename || "").split("_")[0] || "";
          const reason = prompt("Why reject this clip? (helps avoid giveaways, dead intros, bad crop)", "weak hook / filler");
          if (reason === null) return;
          await api("/api/feedback", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ stem: clip.stem, filename: clip.filename, creator: guessedCreator, verdict: "rejected", reason }) });
          await refresh();
        });

        grid.appendChild(el("div", { class: "card" }, [
          el("div", { class: "row" }, [
            el("strong", { style: "font-size:.92rem;word-break:break-all;", text: clip.filename }),
            makePill(statusLabel, tone),
          ]),
          el("div", { class: "video-wrap" }, [el("video", { controls: "", preload: "metadata", playsinline: "", src: clip.media_url })]),
          clip.verify_frames.length ? frames : el("div", { class: "muted", text: "No QA frames found in clips/_verify/." }),
          el("div", { class: "row" }, [
            el("span", { class: "muted", text: clip.size_mb + " MB · " + clip.modified_at }),
            el("div", { class: "actions" }, [rjBtn, qBtn]),
          ]),
        ]));
      }
      host.appendChild(grid);
    }

    function renderQueue() {
      const host = document.getElementById("tab-queue");
      host.textContent = "";
      host.appendChild(el("h3", { style: "margin:0 0 .85rem;", text: "Pending & Scheduled Queue (" + STATE.queue.length + ")" }));
      if (!STATE.queue.length) {
        host.appendChild(el("div", { class: "card muted", text: "queue.json is empty. Render a clip and click Queue Clip, or run `clipforge queue-add`." }));
      } else {
        const list = el("div", { class: "grid" });
        for (const item of STATE.queue) {
          const st = item.status || "pending";
          const card = el("div", { class: "card" }, [
            el("div", { class: "row" }, [
              el("strong", { text: item.id || "(no id)" }),
              makePill(st, st === "posted" ? "ok" : "warn"),
            ]),
            el("div", { class: "muted", text: "YT: " + (item.youtube_title || "-") }),
            el("div", { class: "muted", text: "Schedule: " + (item.scheduled_date || "immediate") + " · Platforms: " + (item.target_platforms || ["youtube","instagram"]).join(", ") }),
          ]);
          if (item.last_error) card.appendChild(el("div", { class: "muted", style: "color:var(--err);", text: "Error: " + item.last_error }));
          const safeHref = (u) => { try { const p = new URL(String(u || "")); return p.protocol === "https:" && /(^|\.)(youtube\.com|youtu\.be|instagram\.com)$/i.test(p.hostname) && !p.username && !p.password ? p.href : ""; } catch { return ""; } };
          const ytUrl = safeHref(item.results && item.results.youtube && item.results.youtube.url);
          const igUrl = safeHref(item.results && item.results.instagram && item.results.instagram.permalink);
          if (ytUrl || igUrl) {
            const links = el("div", { class: "row" });
            if (ytUrl) links.appendChild(el("a", { href: ytUrl, target: "_blank", rel: "noopener noreferrer", text: "Open YouTube Short ↗" }));
            if (igUrl) links.appendChild(el("a", { href: igUrl, target: "_blank", rel: "noopener noreferrer", text: "Open Instagram Reel ↗" }));
            card.appendChild(links);
          }
          if (st === "pending") {
            const delBtn = el("button", { class: "danger", text: "Remove" });
            delBtn.addEventListener("click", async () => {
              await api("/api/queue/" + encodeURIComponent(item.id), { method: "DELETE" });
              await refresh();
            });
            card.appendChild(el("div", { class: "row" }, [delBtn]));
          }
          list.appendChild(card);
        }
        host.appendChild(list);
      }

      host.appendChild(el("h3", { style: "margin:1.75rem 0 .85rem;", text: "Post History (" + STATE.history.length + ")" }));
      if (!STATE.history.length) {
        host.appendChild(el("div", { class: "card muted", text: "No completed uploads logged yet." }));
      } else {
        const hGrid = el("div", { class: "grid" });
        for (const h of [...STATE.history].reverse().slice(0, 12)) {
          hGrid.appendChild(el("div", { class: "card" }, [
            el("strong", { text: h.id || "-" }),
            el("div", { class: "muted", text: (h.creator || "Unknown") + " · " + (h.topic || h.game || "") + (h.duration_sec ? " · " + h.duration_sec + "s" : "") }),
            el("div", { class: "muted", text: h.timestamp || "" }),
          ]));
        }
        host.appendChild(hGrid);
      }
    }

    function renderStats() {
      const host = document.getElementById("tab-stats");
      host.textContent = "";
      const topRow = el("div", { class: "row", style: "margin-bottom:1.1rem;" }, [
        el("div", {}, [
          el("strong", { style: "font-size:1rem;", text: "Retention & Engagement Intelligence" }),
          el("div", { class: "muted", text: "Pulls 30-day YouTube Analytics v2 + Instagram Insights and computes empirical lift baselines." }),
        ]),
      ]);
      const fetchBtn = el("button", { class: "primary", text: "Fetch Live Stats" });
      fetchBtn.addEventListener("click", async () => {
        fetchBtn.disabled = true;
        fetchBtn.textContent = "Fetching...";
        try {
          await api("/api/stats/refresh", { method: "POST" });
          await refresh();
        } catch (err) {
          showLog("Stats Error", err.message);
        } finally {
          fetchBtn.disabled = false;
          fetchBtn.textContent = "Fetch Live Stats";
        }
      });
      topRow.appendChild(fetchBtn);
      host.appendChild(topRow);

      const s = STATE.stats_cache;
      if (!s) {
        host.appendChild(el("div", { class: "card muted", text: "No live snapshot cached yet. Connect YouTube + Instagram, then click Fetch Live Stats." }));
        return;
      }

      const pb = s.adaptation_playbook || {};
      const base = pb.channel_baselines || {};
      host.appendChild(el("div", { class: "kpis" }, [
        el("div", { class: "kpi" }, [el("div", { class: "muted", text: "YT Avg Views" }), el("div", { class: "val", text: String(s.yt_avg_views_recent ?? "-") })]),
        el("div", { class: "kpi" }, [el("div", { class: "muted", text: "YT Median Retention" }), el("div", { class: "val", text: base.median_yt_retention_pct != null ? base.median_yt_retention_pct + "%" : "-" })]),
        el("div", { class: "kpi" }, [el("div", { class: "muted", text: "IG Avg Views" }), el("div", { class: "val", text: String(s.ig_avg_views_recent ?? "-") })]),
        el("div", { class: "kpi" }, [el("div", { class: "muted", text: "Target Cut Length" }), el("div", { class: "val", text: pb.target_duration_sec || "-" })]),
      ]));

      const card = el("div", { class: "card" }, [
        el("div", { class: "row" }, [
          el("strong", { text: "Adaptation Playbook" }),
          el("div", { class: "pills" }, [
            makePill("YT Analytics", s.yt_analytics_enabled ? "ok" : "warn"),
            makePill("IG Insights", s.ig_insights_enabled ? "ok" : "warn"),
          ]),
        ]),
      ]);
      for (const tr of (s.trends_detected || [])) card.appendChild(el("div", { text: "• " + tr }));
      for (const ad of (pb.adaptation_rules_for_next_clip || [])) card.appendChild(el("div", { class: "muted", text: "→ " + ad }));
      host.appendChild(card);

      if ((s.duration_bucket_performance || []).length) {
        const bWrap = el("div", { class: "card", style: "margin-top:1rem;" }, [el("strong", { text: "Duration Bucket Comparison" })]);
        const maxSc = Math.max(1, ...s.duration_bucket_performance.map(x => x.weighted_composite_score || 0));
        for (const d of s.duration_bucket_performance) {
          const pct = Math.min(100, Math.round(((d.weighted_composite_score || 0) / maxSc) * 100));
          bWrap.appendChild(el("div", {}, [
            el("div", { class: "row muted" }, [
              el("span", { text: d.duration_bucket + " (n=" + d.clips + ", " + d.confidence + " confidence)" }),
              el("span", { text: "score " + d.weighted_composite_score + " · ret " + (d.avg_yt_retention_pct ?? "-") + "%" }),
            ]),
            el("div", { class: "bar-track" }, [el("div", { class: "bar-fill", style: "width:" + pct + "%" })]),
          ]));
        }
        host.appendChild(bWrap);
      }

      if ((s.game_performance || []).length) {
        const gWrap = el("div", { class: "card", style: "margin-top:1rem;" }, [el("strong", { text: "Topic / Game & IG vs YT Split" })]);
        for (const g of s.game_performance.slice(0, 8)) {
          const label = g.game || g.topic || "General";
          gWrap.appendChild(el("div", { class: "row muted" }, [
            el("span", { text: label + " (n=" + g.clips + ") · winner: " + (g.winning_platform || "-") }),
            el("span", { text: "YT avg " + (g.avg_yt_views ?? 0) + " · IG avg " + (g.avg_ig_views ?? "-") + " · saves+shares " + (g.total_saves_plus_shares ?? 0) }),
          ]));
        }
        host.appendChild(gWrap);
      }

      if ((STATE.creators_db || []).length) {
        const cWrap = el("div", { class: "card", style: "margin-top:1rem;" }, [el("strong", { text: "Creator Discovery DB (" + STATE.creators_db.length + " tracked)" })]);
        for (const c of STATE.creators_db) {
          const rightSide = [el("span", { text: "perm: " + (c.permission_status || "official_feed") + " · score " + (c.discovery_score ?? "-") })];
          if (c.permission_status === "unverified_discovery") {
            const apBtn = el("button", { class: "ghost", type: "button", style: "padding:.22rem .55rem;font-size:.74rem;", text: "Mark Discovery Only (No Reuse Rights)" });
            apBtn.addEventListener("click", async () => {
              await api("/api/creator/approve", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ creator: c.creator, status: "official_feed" }) });
              await refresh();
            });
            rightSide.push(apBtn);
          }
          if (c.permission_status !== "blocked") {
            const permBtn = el("button", { class: "ghost", type: "button", style: "padding:.22rem .55rem;font-size:.74rem;", text: "Record Reuse Permission" });
            permBtn.addEventListener("click", async () => {
              const granted_by = prompt("Who granted permission for " + c.creator + "?");
              if (!granted_by) return;
              const reference_url = prompt("Reference URL (written consent / license / clipping policy):") || "";
              const platforms = prompt("Platforms covered (e.g. youtube,instagram or all):", "youtube,instagram") || "youtube,instagram";
              const expires_at = prompt("Expiry date ISO (optional, e.g. 2027-06-30):") || "";
              await api("/api/creator/approve", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ creator: c.creator, status: "creator_approved", evidence: { granted_by, reference_url, platforms, expires_at } }) });
              await refresh();
            });
            rightSide.push(permBtn);
          }
          cWrap.appendChild(el("div", { class: "row muted" }, [
            el("span", { text: c.creator + " [" + (c.tier || "watchlist") + "]" }),
            el("div", { class: "actions" }, rightSide),
          ]));
        }
        host.appendChild(cWrap);
      }
    }

    function renderSetup() {
      const host = document.getElementById("tab-setup");
      host.textContent = "";
      const rows = computeSetupRows(STATE.checks);
      const grid = el("div", { class: "grid" });
      rows.forEach(([title, ok, cmd, desc], idx) => {
        grid.appendChild(el("div", { class: "step-card" }, [
          el("div", { class: "row" }, [
            el("strong", { text: (idx + 1) + ". " + title }),
            makePill(ok ? "Ready" : "Action Needed", ok ? "ok" : "warn"),
          ]),
          el("div", { class: "muted", text: desc }),
          codeCopyRow(cmd),
        ]));
      });
      host.appendChild(grid);
    }

    async function refresh() {
      STATE = await api("/api/state");
      renderHeader();
      renderClips();
      renderQueue();
      renderStats();
      renderSetup();
    }

    document.getElementById("btn-theme").addEventListener("click", () => {
      document.documentElement.classList.toggle("dark");
    });
    document.getElementById("btn-refresh").addEventListener("click", refresh);
    document.getElementById("btn-close-modal").addEventListener("click", () => document.getElementById("queue-modal").classList.remove("open"));
    document.getElementById("btn-close-log").addEventListener("click", () => document.getElementById("log-modal").classList.remove("open"));
    document.getElementById("btn-close-lb").addEventListener("click", () => document.getElementById("lightbox-modal").classList.remove("open"));
    document.getElementById("f-yt-title").addEventListener("input", (e) => {
      document.getElementById("yt-len").textContent = e.target.value.length + " / 55";
    });

    document.getElementById("queue-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      document.getElementById("form-error").textContent = "";
      try {
        await api("/api/queue", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            id: document.getElementById("f-id").value,
            video_path: document.getElementById("f-video-path").value,
            target_platforms: document.getElementById("f-platforms").value,
            scheduled_date: document.getElementById("f-date").value,
            youtube_title: document.getElementById("f-yt-title").value,
            youtube_description: document.getElementById("f-yt-desc").value,
            instagram_caption: document.getElementById("f-ig-cap").value,
            creator: document.getElementById("f-creator").value,
            topic: document.getElementById("f-topic").value,
            duration_sec: document.getElementById("f-dur").value,
            hook1: document.getElementById("f-hook1").value,
            permission_verified: document.getElementById("f-perm-verified").checked,
            granted_by: document.getElementById("f-granted-by").value,
            reference_url: document.getElementById("f-ref-url").value,
            expires_at: document.getElementById("f-expires-at").value,
          }),
        });
        document.getElementById("queue-form").reset();
        document.getElementById("yt-len").textContent = "0 / 55";
        document.getElementById("queue-modal").classList.remove("open");
        await refresh();
      } catch (err) {
        document.getElementById("form-error").textContent = err.message;
      }
    });

    document.getElementById("btn-dry-run").addEventListener("click", async () => {
      const res = await api("/api/publish", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ dry_run: true }) });
      showLog("Publish Dry Run", res.output);
    });

    const pubBtn = document.getElementById("btn-publish-next");
    pubBtn.addEventListener("click", async () => {
      const pending = (STATE && Array.isArray(STATE.queue)) ? STATE.queue.filter(q => (q.status || "pending") === "pending") : [];
      const nxt = pending[0];
      if (!nxt) {
        showLog("Publish", "No pending clips in queue.json.");
        return;
      }
      const msg = `Publish this exact pending clip?\n\nID: ${nxt.id}\nTitle: ${nxt.youtube_title || "(none)"}\nCreator: ${nxt.creator || "(unset)"}\nPlatforms: ${(nxt.target_platforms || ["youtube"]).join(", ")}\nPermission verified: ${nxt.permission_verified ? "yes" : "no"}\n\nNote: Instagram Reels ALWAYS publish publicly immediately (no draft/private API).`;
      if (!confirm(msg)) return;
      pubBtn.disabled = true;
      pubBtn.textContent = "Publishing...";
      try {
        const res = await api("/api/publish", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ dry_run: false, item_id: nxt.id }) });
        showLog("Publish Output (exit " + res.returncode + ")", res.output);
        await refresh();
      } catch (err) {
        showLog("Publish Error", err.message);
      } finally {
        pubBtn.disabled = false;
        pubBtn.textContent = "Publish Next";
      }
    });

    refresh();
  </script>
</body>
</html>
"""


MAX_JSON_BODY_BYTES = 1024 * 1024  # 1 MiB cap for local dashboard API requests


def _read_json_limit(rfile, headers) -> dict:
    raw_len = headers.get("Content-Length", "0") or "0"
    try:
        length = int(raw_len)
    except ValueError as exc:
        raise ValueError("Invalid Content-Length header.") from exc
    if length < 0:
        raise ValueError("Negative Content-Length header.")
    if length > MAX_JSON_BODY_BYTES:
        raise ValueError(f"Request body too large (max {MAX_JSON_BODY_BYTES} bytes).")
    raw = rfile.read(length) if length > 0 else b"{}"
    parsed = json.loads(raw.decode("utf-8"))
    if not isinstance(parsed, dict):
        raise ValueError("JSON request body must be an object.")
    return parsed


class DashboardHandler(BaseHTTPRequestHandler):
    server_version = "ClipForgeDashboard/1.1"

    def log_message(self, format: str, *args) -> None:
        pass

    def _send_security_headers(self, *, is_html: bool = False) -> None:
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        if is_html:
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
                "img-src 'self' data:; media-src 'self'; connect-src 'self'; "
                "frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
            )
        else:
            self.send_header("Content-Security-Policy", "frame-ancestors 'none'")

    def _send_json(self, code: int, payload: dict) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self._send_security_headers()
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> dict:
        return _read_json_limit(self.rfile, self.headers)

    def _serve_file(self, path: Path, content_type: str) -> None:
        size = path.stat().st_size
        range_hdr = self.headers.get("Range")
        if range_hdr and range_hdr.startswith("bytes="):
            m = re.match(r"bytes=(\d+)-(\d*)", range_hdr)
            if m:
                start = int(m.group(1))
                end = int(m.group(2)) if m.group(2) else size - 1
                end = min(end, size - 1)
                if start <= end < size:
                    chunk_len = end - start + 1
                    self.send_response(HTTPStatus.PARTIAL_CONTENT)
                    self.send_header("Content-Type", content_type)
                    self.send_header("Accept-Ranges", "bytes")
                    self.send_header("Cache-Control", "no-store")
                    self._send_security_headers()
                    self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                    self.send_header("Content-Length", str(chunk_len))
                    self.end_headers()
                    with path.open("rb") as fh:
                        fh.seek(start)
                        remaining = chunk_len
                        while remaining > 0:
                            buf = fh.read(min(65536, remaining))
                            if not buf:
                                break
                            self.wfile.write(buf)
                            remaining -= len(buf)
                    return

        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Cache-Control", "no-store")
        self._send_security_headers()
        self.send_header("Content-Length", str(size))
        self.end_headers()
        with path.open("rb") as fh:
            shutil.copyfileobj(fh, self.wfile)

    def _allowed_origins(self) -> tuple[set[str], set[str]]:
        port = self.server.server_address[1]
        hosts = {f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}"}
        origins = {f"http://{h}" for h in hosts}
        return hosts, origins

    def _require_trusted_host(self) -> bool:
        """Reject non-localhost Host headers (and spoofed loopback Hosts from remote peers) to block DNS rebinding."""
        allowed_hosts, _ = self._allowed_origins()
        host_hdr = (self.headers.get("Host") or "").strip().lower()
        if host_hdr not in allowed_hosts:
            self._send_json(HTTPStatus.FORBIDDEN, {"error": f"Blocked untrusted Host header: {host_hdr}"})
            return False
        bind_host = str((self.server.server_address or ("127.0.0.1", 0))[0] or "")
        peer_ip = str((self.client_address or ("", 0))[0] or "")
        req_hostname = (urlparse(f"http://{host_hdr}").hostname or "").lower()
        if not _is_loopback_host(bind_host) and _is_loopback_host(req_hostname) and not _is_loopback_host(peer_ip):
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "Untrusted Host header for remote peer"})
            return False
        return True

    def _require_same_origin(self) -> bool:
        """Enforce localhost Host + same-origin Origin/Referer/Sec-Fetch-Site."""
        if not self._require_trusted_host():
            return False
        _, allowed_origins = self._allowed_origins()

        origin = (self.headers.get("Origin") or "").strip().lower()
        if origin and origin not in allowed_origins:
            self._send_json(HTTPStatus.FORBIDDEN, {"error": f"Blocked cross-origin request: {origin}"})
            return False

        referer = (self.headers.get("Referer") or "").strip()
        if not origin and referer:
            rp = urlparse(referer)
            if f"{rp.scheme}://{rp.netloc}".lower() not in allowed_origins:
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "Blocked cross-site Referer"})
                return False

        fetch_site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if fetch_site and fetch_site not in {"same-origin", "none"}:
            self._send_json(HTTPStatus.FORBIDDEN, {"error": f"Blocked cross-site Sec-Fetch-Site: {fetch_site}"})
            return False
        return True

    def _require_dashboard_auth(self, *, allow_query_bootstrap: bool = False) -> bool:
        """If CLIPFORGE_DASHBOARD_TOKEN is set, require constant-time header/cookie token (query token only for one-time GET / bootstrap)."""
        auth_tok = os.getenv("CLIPFORGE_DASHBOARD_TOKEN", "").strip()
        if not auth_tok:
            return True
        provided = (
            self.headers.get("X-ClipForge-Auth")
            or (self.headers.get("Authorization") or "").removeprefix("Bearer ").strip()
            or ""
        )
        if not provided and allow_query_bootstrap:
            qp = parse_qs(urlparse(self.path).query)
            provided = (qp.get("token") or [""])[0]
        if not provided:
            ck = self.headers.get("Cookie") or ""
            csrf = getattr(getattr(self, "server", None), "csrf_token", "") or ""
            import hashlib
            expected_ck = hashlib.sha256(f"{auth_tok}:{csrf}".encode("utf-8")).hexdigest() if csrf else ""
            for part in ck.split(";"):
                if part.strip().startswith("cf_auth="):
                    ck_val = part.strip().split("=", 1)[1]
                    if expected_ck and hmac.compare_digest(expected_ck, ck_val):
                        return True
                    break
        if provided and hmac.compare_digest(auth_tok, provided):
            return True
        self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "Dashboard authentication required (set X-ClipForge-Auth header or cf_auth cookie)"})
        return False

    def _require_trusted_request(self) -> bool:
        """Enforce localhost Host, optional dashboard token, same-origin checks, and per-run X-ClipForge-Token."""
        if not self._require_same_origin():
            return False
        if not self._require_dashboard_auth():
            return False
        expected = getattr(self.server, "csrf_token", "") or ""
        provided = self.headers.get("X-ClipForge-Token") or ""
        if not expected or not hmac.compare_digest(expected, provided):
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "Missing or invalid X-ClipForge-Token"})
            return False
        return True

    def _redact_env_secrets(self, text: str) -> str:
        base_dir = self.server.base_dir  # type: ignore[attr-defined]
        out = re.sub(r"(access_token|fb_exchange_token|input_token)=[^&\s'\"]+", r"\1=[REDACTED]", str(text))
        secret_key_re = re.compile(r"(TOKEN|SECRET|API_KEY|KEY|PASSWORD|CLIENT_ID)$", re.I)
        env_path = base_dir / ".env"
        if env_path.exists():
            for line in env_path.read_text(encoding="utf-8", errors="ignore").splitlines():
                if "=" in line and not line.lstrip().startswith("#"):
                    k, v = line.split("=", 1)
                    val = v.strip().strip('"').strip("'")
                    if val and len(val) >= 6 and secret_key_re.search(k.strip()):
                        out = out.replace(val, "[REDACTED]")
        return out

    def do_GET(self) -> None:
        if not self._require_trusted_host():
            return
        base_dir = self.server.base_dir  # type: ignore[attr-defined]
        parsed = urlparse(self.path)
        req_path = unquote(parsed.path)
        if "\x00" in req_path or "\x00" in self.path:
            self.send_error(HTTPStatus.BAD_REQUEST, "Invalid path")
            return

        if req_path == "/":
            if not self._require_dashboard_auth(allow_query_bootstrap=True):
                return
            token = getattr(self.server, "csrf_token", "") or ""
            auth_tok = os.getenv("CLIPFORGE_DASHBOARD_TOKEN", "").strip()
            if auth_tok and "token" in parse_qs(parsed.query):
                import hashlib
                ck_digest = hashlib.sha256(f"{auth_tok}:{token}".encode("utf-8")).hexdigest()
                sec_attr = "; Secure" if os.getenv("CLIPFORGE_DASHBOARD_HTTPS", "").strip().lower() in ("1", "true", "yes") else ""
                self.send_response(HTTPStatus.SEE_OTHER)
                self.send_header("Set-Cookie", f"cf_auth={ck_digest}; HttpOnly; SameSite=Strict; Path=/; Max-Age=43200{sec_attr}")
                self.send_header("Location", "/")
                self.send_header("Cache-Control", "no-store")
                self._send_security_headers(is_html=True)
                self.end_headers()
                return
            body = HTML_PAGE.replace("__CF_CSRF_TOKEN__", token).encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            if auth_tok:
                import hashlib
                ck_digest = hashlib.sha256(f"{auth_tok}:{token}".encode("utf-8")).hexdigest()
                sec_attr = "; Secure" if os.getenv("CLIPFORGE_DASHBOARD_HTTPS", "").strip().lower() in ("1", "true", "yes") else ""
                self.send_header("Set-Cookie", f"cf_auth={ck_digest}; HttpOnly; SameSite=Strict; Path=/; Max-Age=43200{sec_attr}")
            self._send_security_headers(is_html=True)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if req_path == "/api/state":
            if not self._require_trusted_request():
                return
            self._send_json(HTTPStatus.OK, _collect_state(base_dir))
            return

        if req_path.startswith("/media/"):
            if not self._require_same_origin() or not self._require_dashboard_auth():
                return
            target = _safe_child(base_dir / "clips", req_path[len("/media/"):])
            if target:
                self._serve_file(target, "video/mp4")
                return
            self.send_error(HTTPStatus.NOT_FOUND)
            return

        if req_path.startswith("/verify/"):
            if not self._require_same_origin() or not self._require_dashboard_auth():
                return
            target = _safe_child(base_dir / "clips" / "_verify", req_path[len("/verify/"):])
            if target:
                self._serve_file(target, "image/jpeg")
                return
            self.send_error(HTTPStatus.NOT_FOUND)
            return

        self.send_error(HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:
        if not self._require_trusted_request():
            return
        base_dir = self.server.base_dir  # type: ignore[attr-defined]
        parsed = urlparse(self.path)

        if parsed.path == "/api/queue":
            try:
                data = self._read_json()
                clip_id = str(data.get("id") or "").strip()
                video_str = str(data.get("video_path") or "").strip()
                plats = [p.strip().lower() for p in str(data.get("target_platforms") or "youtube,instagram").split(",") if p.strip()]
                sched = str(data.get("scheduled_date") or "").strip()
                yt_title = str(data.get("youtube_title") or "").strip()
                yt_desc = str(data.get("youtube_description") or "").strip()
                ig_cap = str(data.get("instagram_caption") or "").strip()

                if not clip_id:
                    raise ValueError("Clip ID is required.")
                if not plats or any(p not in VALID_PLATFORMS for p in plats):
                    raise ValueError("Platforms must be youtube and/or instagram.")
                if sched:
                    datetime.strptime(sched, "%Y-%m-%d")
                if "youtube" in plats and (not yt_title or not yt_desc):
                    raise ValueError("YouTube title and description are required.")
                if "instagram" in plats and not ig_cap:
                    raise ValueError("Instagram caption is required.")

                clips_root = (base_dir / "clips").resolve()
                vp = Path(video_str).resolve()
                if not vp.is_file() or not vp.is_relative_to(clips_root) or vp.suffix.lower() not in {".mp4", ".mov", ".mkv"}:
                    raise ValueError("Video path must be a valid .mp4/.mov/.mkv file inside clips/.")

                qpath = base_dir / "queue.json"
                import autopost as _ap
                with _ap.acquire_publish_lock(base_dir / ".publish.lock"):
                    items = json.loads(qpath.read_text(encoding="utf-8")) if qpath.exists() else []
                    if any(it.get("id") == clip_id for it in items):
                        raise ValueError(f"Queue item '{clip_id}' already exists.")

                    entry = {
                        "id": clip_id,
                        "status": "pending",
                        "scheduled_date": sched,
                        "video_path": str(vp.resolve()),
                        "target_platforms": plats,
                        "youtube_title": yt_title,
                        "youtube_description": yt_desc,
                        "instagram_caption": ig_cap,
                        "creator": str(data.get("creator") or "").strip(),
                        "topic": str(data.get("topic") or "").strip(),
                        "hook1": str(data.get("hook1") or "").strip(),
                    }
                    if data.get("source_video_id"):
                        entry["source_video_id"] = str(data["source_video_id"]).strip()
                    if data.get("source_channel_url"):
                        entry["source_channel_url"] = str(data["source_channel_url"]).strip()
                    if data.get("start_sec") is not None and str(data.get("start_sec")).strip() != "":
                        entry["start_sec"] = float(data["start_sec"])
                    if data.get("end_sec") is not None and str(data.get("end_sec")).strip() != "":
                        entry["end_sec"] = float(data["end_sec"])
                    if data.get("duration_sec"):
                        entry["duration_sec"] = float(data["duration_sec"])
                    if data.get("render_mode"):
                        entry["render_mode"] = str(data["render_mode"]).strip()
                    if data.get("permission_verified") is True:
                        entry["permission_verified"] = True
                        entry["sourcing_type"] = "creator_approved"
                    ev_in = {}
                    for ek in ("granted_by", "reference_url", "expires_at"):
                        ev_val = str(data.get(ek) or "").strip()
                        if ev_val:
                            ev_in[ek] = ev_val
                    if ev_in:
                        entry["permission_evidence"] = ev_in
                        entry.setdefault("sourcing_type", "creator_approved")
                    _ap.check_duplicate_segment(entry)
                    items.append(entry)
                    _ap._atomic_write_json(qpath, items)
                self._send_json(HTTPStatus.OK, {"ok": True, "id": clip_id})
            except RuntimeError as exc:
                self._send_json(HTTPStatus.CONFLICT, {"error": str(exc)})
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return

        if parsed.path == "/api/feedback":
            try:
                data = self._read_json()
                stem = str(data.get("stem") or "").strip()
                verdict = str(data.get("verdict") or "").strip().lower()
                if not stem or verdict not in ("approved", "rejected"):
                    raise ValueError("stem and verdict (approved|rejected) are required")
                import autopost as _ap
                fb_path = base_dir / "clip_feedback.json"
                rows = json.loads(fb_path.read_text(encoding="utf-8")) if fb_path.exists() else []
                rows = [r for r in rows if r.get("stem") != stem]
                rows.append({
                    "stem": stem,
                    "filename": str(data.get("filename") or ""),
                    "verdict": verdict,
                    "reason": str(data.get("reason") or "").strip(),
                    "creator": str(data.get("creator") or "").strip(),
                    "timestamp": datetime.now().isoformat(),
                })
                _ap._atomic_write_json(fb_path, rows)
                self._send_json(HTTPStatus.OK, {"ok": True, "stem": stem, "verdict": verdict})
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return

        if parsed.path == "/api/creator/approve":
            try:
                import discovery
                data = self._read_json()
                cname = str(data.get("creator") or "").strip()
                status = str(data.get("status") or "creator_approved").strip()
                if not cname:
                    raise ValueError("creator is required")
                evidence = data.get("evidence") if isinstance(data.get("evidence"), dict) else None
                if status in ("creator_approved", "campaign_eligible"):
                    has_ev = bool(
                        evidence
                        and any(str(evidence.get(k) or "").strip() for k in ("granted_by", "reference_url", "scope", "notes", "platforms"))
                    )
                    if not has_ev:
                        raise ValueError(
                            "Reuse approval requires permission evidence (granted_by, reference_url, scope, platforms, or notes). "
                            "Use status='official_feed' to mark discovery verified without reuse rights."
                        )
                ok = discovery.approve_creator(base_dir, cname, status=status, evidence=evidence)
                if not ok:
                    raise ValueError(f"Creator '{cname}' not found in creators_db.json")
                self._send_json(HTTPStatus.OK, {"ok": True, "creator": cname, "status": status})
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return

        if parsed.path == "/api/stats/refresh":
            try:
                sub_env = os.environ.copy()
                sub_env["CLIPFORGE_BASE_DIR"] = str(base_dir)
                proc = subprocess.run(
                    [sys.executable, str(PKG_DIR / "autopost.py"), "--stats"],
                    cwd=base_dir,
                    env=sub_env,
                    capture_output=True,
                    text=True,
                    timeout=45,
                )
                if proc.returncode != 0:
                    raise RuntimeError(self._redact_env_secrets(proc.stderr or proc.stdout or "Failed to fetch stats"))
                payload = json.loads(proc.stdout)
                cache_path = base_dir / "build" / "stats_cache.json"
                cache_path.parent.mkdir(parents=True, exist_ok=True)
                cache_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
                self._send_json(HTTPStatus.OK, payload)
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": self._redact_env_secrets(str(exc))})
            return

        if parsed.path == "/api/publish":
            try:
                data = self._read_json()
                cmd = [sys.executable, str(PKG_DIR / "autopost.py")]
                if data.get("dry_run"):
                    cmd.append("--dry-run")
                if data.get("item_id"):
                    cmd.extend(["--item-id", str(data["item_id"]).strip()])
                sub_env = os.environ.copy()
                sub_env["CLIPFORGE_BASE_DIR"] = str(base_dir)
                proc = subprocess.Popen(cmd, cwd=base_dir, env=sub_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                try:
                    stdout, stderr = proc.communicate(timeout=360)
                except subprocess.TimeoutExpired:
                    # Send SIGTERM first so autopost.py can execute its finally Netlify cleanup handler.
                    proc.terminate()
                    try:
                        stdout, stderr = proc.communicate(timeout=20)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        stdout, stderr = proc.communicate(timeout=5)
                self._send_json(
                    HTTPStatus.OK,
                    {"returncode": proc.returncode, "output": self._redact_env_secrets((stdout + "\n" + stderr).strip())},
                )
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": self._redact_env_secrets(str(exc))})
            return

        self.send_error(HTTPStatus.NOT_FOUND)

    def do_DELETE(self) -> None:
        if not self._require_trusted_request():
            return
        base_dir = self.server.base_dir  # type: ignore[attr-defined]
        parsed = urlparse(self.path)
        if parsed.path.startswith("/api/queue/"):
            target_id = unquote(parsed.path[len("/api/queue/"):])
            qpath = base_dir / "queue.json"
            if not qpath.exists():
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "queue.json not found"})
                return
            try:
                import autopost as _ap
                with _ap.acquire_publish_lock(base_dir / ".publish.lock"):
                    items = json.loads(qpath.read_text(encoding="utf-8"))
                    new_items = [it for it in items if not (it.get("id") == target_id and it.get("status", "pending") == "pending")]
                    _ap._atomic_write_json(qpath, new_items)
                self._send_json(HTTPStatus.OK, {"ok": True, "removed": len(items) - len(new_items)})
            except RuntimeError as exc:
                self._send_json(HTTPStatus.CONFLICT, {"error": str(exc)})
            return
        self.send_error(HTTPStatus.NOT_FOUND)


def _is_loopback_host(host: str) -> bool:
    h = (host or "").strip().lower().strip("[]")
    if h == "localhost":
        return True
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


def serve_dashboard(host: str = "127.0.0.1", port: int = 8765, open_browser: bool = True) -> int:
    base_dir = _base_dir()
    load_dotenv(base_dir / ".env", override=False)
    if not _is_loopback_host(host):
        allow_remote = os.getenv("CLIPFORGE_ALLOW_REMOTE_DASHBOARD", "").strip().lower() in ("1", "true", "yes")
        auth_tok = os.getenv("CLIPFORGE_DASHBOARD_TOKEN", "").strip()
        if not allow_remote or not auth_tok:
            print(
                f"Refusing to bind unauthenticated dashboard to non-loopback host '{host}'. "
                "Use 127.0.0.1/localhost (recommended), or set BOTH CLIPFORGE_ALLOW_REMOTE_DASHBOARD=1 and CLIPFORGE_DASHBOARD_TOKEN behind TLS/VPN.",
                file=sys.stderr,
            )
            return 1
    server = ThreadingHTTPServer((host, port), DashboardHandler)
    server.base_dir = base_dir  # type: ignore[attr-defined]
    server.csrf_token = secrets.token_urlsafe(32)  # type: ignore[attr-defined]
    url = f"http://{host}:{port}"
    print(f"ClipForge Dashboard running at {url} (workspace={base_dir})")
    print("Press Ctrl+C to stop.")
    if open_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nDashboard stopped.")
    finally:
        server.server_close()
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="ClipForge Local Web Dashboard")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--no-browser", action="store_true")
    args = ap.parse_args()
    return serve_dashboard(host=args.host, port=args.port, open_browser=not args.no_browser)


if __name__ == "__main__":
    sys.exit(main())
