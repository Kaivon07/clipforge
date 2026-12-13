#!/usr/bin/env python3
"""
ClipForge Local Web Dashboard — Zero-dependency UI for reviewing rendered clips,
3-frame QA previews, queue management, live YT Analytics + IG Insights, and setup checks.

Runs strictly on 127.0.0.1 by default:
  python clipforge.py dashboard [--port 8765] [--no-browser]
"""

import argparse
import hmac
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
from urllib.parse import unquote, urlparse

from dotenv import load_dotenv

PKG_DIR = Path(__file__).resolve().parent
VALID_PLATFORMS = {"youtube", "instagram"}


def _base_dir() -> Path:
    cwd = Path.cwd()
    if not (PKG_DIR / "presets").exists() or (cwd / ".env").exists() or (cwd / "creators.json").exists():
        return cwd
    return PKG_DIR


def _safe_child(root: Path, name: str) -> Path | None:
    if not name or "/" in name or "\\" in name or ".." in name:
        return None
    root_res = root.resolve()
    cand = (root_res / name).resolve()
    if cand.parent != root_res or not cand.is_file():
        return None
    return cand


def _collect_state(base_dir: Path) -> dict:
    load_dotenv(base_dir / ".env", override=True)
    clips_dir = base_dir / "clips"
    verify_dir = clips_dir / "_verify"
    queue_path = base_dir / "queue.json"
    hist_path = base_dir / "post_history.json"
    stats_cache_path = base_dir / "build" / "stats_cache.json"

    queue_items = json.loads(queue_path.read_text()) if queue_path.exists() else []
    hist_items = json.loads(hist_path.read_text()) if hist_path.exists() else []

    by_video: dict[str, dict] = {}
    for q in queue_items:
        vp = Path(q.get("video_path") or "").name
        if vp:
            by_video[vp] = {"status": q.get("status", "pending"), "id": q.get("id"), "scheduled_date": q.get("scheduled_date", "")}

    clips = []
    if clips_dir.exists():
        for p in sorted(clips_dir.glob("*.mp4"), key=lambda x: x.stat().st_mtime, reverse=True):
            st = p.stat()
            stem = p.stem
            frames = []
            for idx in (1, 2, 3):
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
            stats_cached = json.loads(stats_cache_path.read_text())
        except Exception:
            stats_cached = None

    yt_secret = base_dir / os.getenv("YOUTUBE_CLIENT_SECRET", "secrets/client_secret.json")
    yt_token = base_dir / os.getenv("YOUTUBE_TOKEN_FILE", "secrets/youtube_token.json")
    ig_ver = os.getenv("IG_GRAPH_VERSION", "v27.0").strip()
    m_ver = re.match(r"v(\d+)", ig_ver)
    ig_ver_ok = not (m_ver and int(m_ver.group(1)) < 22)

    checks = {
        "env_exists": (base_dir / ".env").exists(),
        "preset": os.getenv("CLIPFORGE_PRESET", "gaming").strip(),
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
    }


HTML_PAGE = r"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width,initial-scale=1" />
  <meta name="cf-token" content="__CF_CSRF_TOKEN__" />
  <title>ClipForge Dashboard</title>
  <style>
    :root {
      --bg: #0b0d12; --panel: #131722; --card: #1a2030; --border: #2a3247;
      --text: #f1f5f9; --muted: #94a3b8; --accent: #38bdf8; --ok: #22c55e;
      --warn: #f59e0b; --err: #ef4444;
    }
    * { box-sizing: border-box; }
    body { margin: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; background: var(--bg); color: var(--text); }
    header { position: sticky; top: 0; z-index: 20; background: rgba(11,13,18,.94); backdrop-filter: blur(8px); border-bottom: 1px solid var(--border); padding: .9rem 1.5rem; display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 1rem; }
    .brand { display: flex; align-items: center; gap: .75rem; font-weight: 700; font-size: 1.15rem; }
    .pill { font-size: .75rem; padding: .2rem .6rem; border-radius: 999px; border: 1px solid var(--border); background: var(--card); color: var(--muted); }
    .pill.ok { color: #86efac; border-color: rgba(34,197,94,.4); background: rgba(34,197,94,.12); }
    .pill.warn { color: #fcd34d; border-color: rgba(245,158,11,.4); background: rgba(245,158,11,.12); }
    .tabs { display: flex; gap: .5rem; padding: 1rem 1.5rem 0; border-bottom: 1px solid var(--border); background: var(--panel); }
    .tab { border: 0; background: transparent; color: var(--muted); font-size: .92rem; font-weight: 600; padding: .7rem 1rem; cursor: pointer; border-bottom: 2px solid transparent; }
    .tab.active { color: var(--accent); border-bottom-color: var(--accent); }
    main { max-width: 1280px; margin: 0 auto; padding: 1.5rem; }
    .grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(320px, 1fr)); gap: 1.15rem; }
    .card { background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 1rem; display: flex; flex-direction: column; gap: .75rem; }
    video { width: 100%; max-height: 440px; border-radius: 8px; background: #000; }
    .frames { display: grid; grid-template-columns: repeat(3, 1fr); gap: .4rem; }
    .frames img { width: 100%; border-radius: 6px; border: 1px solid var(--border); cursor: pointer; }
    .row { display: flex; align-items: center; justify-content: space-between; gap: .5rem; flex-wrap: wrap; }
    .muted { color: var(--muted); font-size: .86rem; }
    button, .btn { background: var(--accent); color: #082f49; border: 0; border-radius: 8px; padding: .5rem .85rem; font-weight: 600; font-size: .86rem; cursor: pointer; }
    button.sec { background: #263047; color: var(--text); }
    button.danger { background: rgba(239,68,68,.2); color: #fca5a5; border: 1px solid rgba(239,68,68,.4); }
    button:disabled { opacity: .5; cursor: not-allowed; }
    input, textarea { width: 100%; background: #0e131f; border: 1px solid var(--border); color: var(--text); border-radius: 8px; padding: .55rem .7rem; font: inherit; font-size: .9rem; }
    label { display: block; font-size: .8rem; color: var(--muted); margin-bottom: .25rem; }
    .modal-bg { position: fixed; inset: 0; background: rgba(0,0,0,.7); display: none; align-items: center; justify-content: center; padding: 1rem; z-index: 50; }
    .modal-bg.open { display: flex; }
    .modal { background: var(--panel); border: 1px solid var(--border); border-radius: 14px; max-width: 560px; width: 100%; padding: 1.25rem; display: flex; flex-direction: column; gap: .8rem; max-height: 92vh; overflow-y: auto; }
    pre { background: #090c12; border: 1px solid var(--border); border-radius: 8px; padding: .8rem; font-size: .82rem; overflow-x: auto; white-space: pre-wrap; margin: 0; }
    .kpis { display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: .9rem; margin-bottom: 1.2rem; }
    .kpi { background: var(--card); border: 1px solid var(--border); border-radius: 10px; padding: .9rem 1rem; }
    .kpi .val { font-size: 1.5rem; font-weight: 700; margin-top: .25rem; }
    .hidden { display: none; }
    a { color: var(--accent); }
  </style>
</head>
<body>
  <header>
    <div class="brand">
      <span>ClipForge Dashboard</span>
      <span id="preset-pill" class="pill">preset</span>
    </div>
    <div class="row" id="header-pills"></div>
    <div class="row">
      <button class="sec" id="btn-refresh">Refresh</button>
      <button class="sec" id="btn-dry-run">Dry Run Next</button>
      <button id="btn-publish-next">Publish Next</button>
    </div>
  </header>

  <nav class="tabs">
    <button class="tab active" data-tab="clips">Clips Gallery</button>
    <button class="tab" data-tab="queue">Queue &amp; History</button>
    <button class="tab" data-tab="stats">Stats &amp; Playbook</button>
    <button class="tab" data-tab="setup">Setup Checklist</button>
  </nav>

  <main>
    <section id="tab-clips"></section>
    <section id="tab-queue" class="hidden"></section>
    <section id="tab-stats" class="hidden"></section>
    <section id="tab-setup" class="hidden"></section>
  </main>

  <div id="queue-modal" class="modal-bg">
    <form id="queue-form" class="modal">
      <div class="row">
        <strong style="font-size:1.05rem;">Add Clip to Queue</strong>
        <button type="button" class="sec" id="btn-close-modal">Close</button>
      </div>
      <input type="hidden" id="f-video-path" />
      <div><label>Clip ID</label><input id="f-id" required /></div>
      <div><label>Target Platforms (comma-separated: youtube,instagram)</label><input id="f-platforms" value="youtube,instagram" required /></div>
      <div><label>Scheduled Date (optional YYYY-MM-DD)</label><input id="f-date" placeholder="Leave blank for immediate" /></div>
      <div><label>YouTube Title (&lt; 55 chars recommended)</label><input id="f-yt-title" /></div>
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
      <div id="form-error" class="muted" style="color:#fca5a5;"></div>
      <button type="submit">Add to Queue</button>
    </form>
  </div>

  <div id="log-modal" class="modal-bg">
    <div class="modal">
      <div class="row">
        <strong id="log-title">Command Output</strong>
        <button type="button" class="sec" id="btn-close-log">Close</button>
      </div>
      <pre id="log-body"></pre>
    </div>
  </div>

  <script>
    let STATE = null;
    let ACTIVE_TAB = "clips";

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

    function showTab(name) {
      ACTIVE_TAB = name;
      document.querySelectorAll(".tab").forEach(t => t.classList.toggle("active", t.dataset.tab === name));
      ["clips", "queue", "stats", "setup"].forEach(n => {
        document.getElementById("tab-" + n).classList.toggle("hidden", n !== name);
      });
    }

    document.querySelectorAll(".tab").forEach(btn => {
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

    function renderHeader() {
      const c = STATE.checks;
      document.getElementById("preset-pill").textContent = "preset: " + c.preset;
      const pills = document.getElementById("header-pills");
      pills.textContent = "";
      const entries = [
        ["YouTube OAuth", c.youtube_secret && c.youtube_token],
        ["Instagram (" + c.ig_graph_version + ")", c.instagram_ready && c.ig_graph_version_ok],
        ["Netlify", c.netlify_ready],
      ];
      for (const [label, ok] of entries) {
        pills.appendChild(el("span", { class: "pill " + (ok ? "ok" : "warn"), text: label + (ok ? " OK" : " Needs Setup") }));
      }
    }

    function renderClips() {
      const host = document.getElementById("tab-clips");
      host.textContent = "";
      if (!STATE.clips.length) {
        host.appendChild(el("div", { class: "card" }, [
          el("strong", { text: "No rendered clips found in clips/ yet." }),
          el("div", { class: "muted", text: "Render a clip via `clipforge render --src ... --out clips/my_clip.mp4` or ask your AI assistant to scout and render one for you." }),
        ]));
        return;
      }
      const grid = el("div", { class: "grid" });
      for (const clip of STATE.clips) {
        const frames = el("div", { class: "frames" });
        for (const src of clip.verify_frames) {
          const img = el("img", { src, alt: "QA frame" });
          img.addEventListener("click", () => window.open(src, "_blank"));
          frames.appendChild(img);
        }
        const badgeCls = clip.queue_status === "posted" ? "ok" : (clip.queue_status === "pending" ? "warn" : "");
        const qBtn = el("button", { text: clip.queue_status === "unqueued" ? "Queue Clip" : "Queued (" + clip.queue_status + ")" });
        if (clip.queue_status !== "unqueued") qBtn.disabled = true;
        qBtn.addEventListener("click", () => {
          document.getElementById("f-video-path").value = clip.video_path;
          document.getElementById("f-id").value = clip.stem;
          document.getElementById("form-error").textContent = "";
          document.getElementById("queue-modal").classList.add("open");
        });
        grid.appendChild(el("div", { class: "card" }, [
          el("div", { class: "row" }, [
            el("strong", { text: clip.filename }),
            el("span", { class: "pill " + badgeCls, text: clip.queue_status }),
          ]),
          el("video", { controls: "", preload: "metadata", playsinline: "", src: clip.media_url }),
          clip.verify_frames.length ? frames : el("div", { class: "muted", text: "No QA frames found in clips/_verify/." }),
          el("div", { class: "row muted" }, [
            el("span", { text: clip.size_mb + " MB · " + clip.modified_at }),
            qBtn,
          ]),
        ]));
      }
      host.appendChild(grid);
    }

    function renderQueue() {
      const host = document.getElementById("tab-queue");
      host.textContent = "";
      host.appendChild(el("h3", { text: "Queue (" + STATE.queue.length + ")" }));
      if (!STATE.queue.length) {
        host.appendChild(el("div", { class: "card muted", text: "queue.json is empty." }));
      } else {
        const list = el("div", { class: "grid" });
        STATE.queue.forEach((item, idx) => {
          const st = item.status || "pending";
          const card = el("div", { class: "card" }, [
            el("div", { class: "row" }, [
              el("strong", { text: item.id || "(no id)" }),
              el("span", { class: "pill " + (st === "posted" ? "ok" : "warn"), text: st }),
            ]),
            el("div", { class: "muted", text: "YT: " + (item.youtube_title || "-") }),
            el("div", { class: "muted", text: "Schedule: " + (item.scheduled_date || "immediate") + " · Platforms: " + (item.target_platforms || ["youtube","instagram"]).join(", ") }),
          ]);
          if (item.last_error) {
            card.appendChild(el("div", { class: "muted", text: "Error: " + item.last_error, style: "color:#fca5a5;" }));
          }
          const ytUrl = item.results && item.results.youtube && item.results.youtube.url;
          const igUrl = item.results && item.results.instagram && item.results.instagram.permalink;
          if (ytUrl || igUrl) {
            const links = el("div", { class: "row" });
            if (ytUrl) links.appendChild(el("a", { href: ytUrl, target: "_blank", text: "YouTube Short" }));
            if (igUrl) links.appendChild(el("a", { href: igUrl, target: "_blank", text: "Instagram Reel" }));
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
        });
        host.appendChild(list);
      }

      host.appendChild(el("h3", { text: "Post History (" + STATE.history.length + ")", style: "margin-top:1.75rem;" }));
      if (!STATE.history.length) {
        host.appendChild(el("div", { class: "card muted", text: "No completed posts logged yet." }));
      } else {
        const hGrid = el("div", { class: "grid" });
        for (const h of [...STATE.history].reverse().slice(0, 12)) {
          const card = el("div", { class: "card" }, [
            el("strong", { text: h.id || "-" }),
            el("div", { class: "muted", text: (h.creator || "Unknown") + " · " + (h.topic || h.game || "") + (h.duration_sec ? " · " + h.duration_sec + "s" : "") }),
            el("div", { class: "muted", text: h.timestamp || "" }),
          ]);
          hGrid.appendChild(card);
        }
        host.appendChild(hGrid);
      }
    }

    function renderStats() {
      const host = document.getElementById("tab-stats");
      host.textContent = "";
      const topRow = el("div", { class: "row", style: "margin-bottom:1rem;" }, [
        el("strong", { text: "YouTube Analytics v2 + Instagram Insights" }),
      ]);
      const fetchBtn = el("button", { text: "Fetch Live Stats Now" });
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
          fetchBtn.textContent = "Fetch Live Stats Now";
        }
      });
      topRow.appendChild(fetchBtn);
      host.appendChild(topRow);

      const s = STATE.stats_cache;
      if (!s) {
        host.appendChild(el("div", { class: "card muted", text: "Click 'Fetch Live Stats Now' to pull live YouTube Analytics retention & Instagram Insights." }));
        return;
      }

      const pb = s.adaptation_playbook || {};
      const base = pb.channel_baselines || {};
      const kpis = el("div", { class: "kpis" }, [
        el("div", { class: "kpi" }, [el("div", { class: "muted", text: "YT Avg Views" }), el("div", { class: "val", text: String(s.yt_avg_views_recent ?? "-") })]),
        el("div", { class: "kpi" }, [el("div", { class: "muted", text: "YT Avg Retention" }), el("div", { class: "val", text: s.yt_avg_retention_pct != null ? s.yt_avg_retention_pct + "%" : "-" })]),
        el("div", { class: "kpi" }, [el("div", { class: "muted", text: "IG Avg Views" }), el("div", { class: "val", text: String(s.ig_avg_views_recent ?? "-") })]),
        el("div", { class: "kpi" }, [el("div", { class: "muted", text: "Target Duration" }), el("div", { class: "val", text: pb.target_duration_sec || "-" })]),
      ]);
      host.appendChild(kpis);

      const card = el("div", { class: "card" }, [
        el("strong", { text: "Detected Trends & Next-Clip Adaptation" }),
        el("div", { class: "muted", text: "YT Analytics: " + s.yt_analytics_enabled + " · IG Insights: " + s.ig_insights_enabled + " · Median YT retention: " + (base.median_yt_retention_pct ?? "-") + "%" }),
      ]);
      for (const tr of (s.trends_detected || [])) {
        card.appendChild(el("div", { text: "• " + tr }));
      }
      for (const ad of (pb.adaptation_rules_for_next_clip || [])) {
        card.appendChild(el("div", { class: "muted", text: "→ " + ad }));
      }
      host.appendChild(card);

      if ((s.matched_clip_performance || []).length) {
        const mGrid = el("div", { class: "grid", style: "margin-top:1rem;" });
        for (const m of s.matched_clip_performance.slice(0, 6)) {
          mGrid.appendChild(el("div", { class: "card" }, [
            el("div", { class: "row" }, [
              el("strong", { text: m.id || "-" }),
              el("span", { class: "pill ok", text: "score " + (m.composite_score ?? "-") }),
            ]),
            el("div", { class: "muted", text: (m.creator || "-") + " · " + (m.duration_bucket || "-") }),
            el("div", { class: "muted", text: "YT views: " + m.yt_views + " (" + (m.yt_avg_view_pct ?? "-") + "% ret) · IG views: " + (m.ig_views ?? "-") + " · Saves+Shares: " + m.total_saves_plus_shares }),
          ]));
        }
        host.appendChild(mGrid);
      }
    }

    function renderSetup() {
      const host = document.getElementById("tab-setup");
      host.textContent = "";
      const c = STATE.checks;
      const rows = [
        [".env created", c.env_exists, "Run `clipforge init` to generate .env"],
        ["Privacy site built (build/privacy_site/)", c.privacy_site_built, "Run `clipforge init --brand ... --email ...`"],
        ["YouTube OAuth JSON & Token", c.youtube_secret && c.youtube_token, "Save secrets/client_secret.json and run `clipforge auth --reauth`"],
        ["Instagram Graph API (" + c.ig_graph_version + ")", c.instagram_ready && c.ig_graph_version_ok, "Set IG_USER_ID, IG_ACCESS_TOKEN, and IG_GRAPH_VERSION=v27.0"],
        ["Netlify Staging Env", c.netlify_ready, "Set NETLIFY_AUTH_TOKEN, NETLIFY_SITE_ID, NETLIFY_PUBLIC_BASE_URL"],
        ["Host FFmpeg / Deno", c.host_ffmpeg && c.host_deno, "Install ffmpeg>=5.1 + deno OR run `docker compose up -d`"],
      ];
      const card = el("div", { class: "card" }, [
        el("strong", { text: "Workspace: " + STATE.workspace }),
      ]);
      for (const [title, ok, hint] of rows) {
        card.appendChild(el("div", { class: "row" }, [
          el("span", { text: title }),
          el("span", { class: "pill " + (ok ? "ok" : "warn"), text: ok ? "OK" : hint }),
        ]));
      }
      host.appendChild(card);
    }

    async function refresh() {
      STATE = await api("/api/state");
      renderHeader();
      renderClips();
      renderQueue();
      renderStats();
      renderSetup();
    }

    document.getElementById("btn-refresh").addEventListener("click", refresh);
    document.getElementById("btn-close-modal").addEventListener("click", () => document.getElementById("queue-modal").classList.remove("open"));
    document.getElementById("btn-close-log").addEventListener("click", () => document.getElementById("log-modal").classList.remove("open"));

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
          }),
        });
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

    document.getElementById("btn-publish-next").addEventListener("click", async () => {
      if (!confirm("Publish the next valid pending item in queue.json to YouTube/Instagram now?")) return;
      const res = await api("/api/publish", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ dry_run: false }) });
      showLog("Publish Output (exit " + res.returncode + ")", res.output);
      await refresh();
    });

    refresh();
  </script>
</body>
</html>
"""


class DashboardHandler(BaseHTTPRequestHandler):
    server_version = "ClipForgeDashboard/1.0"

    def log_message(self, format: str, *args) -> None:
        pass

    def _send_json(self, code: int, payload: dict) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length", "0") or "0")
        raw = self.rfile.read(length) if length > 0 else b"{}"
        return json.loads(raw.decode("utf-8"))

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
        self.send_header("Content-Length", str(size))
        self.end_headers()
        with path.open("rb") as fh:
            shutil.copyfileobj(fh, self.wfile)

    def _require_trusted_request(self) -> bool:
        """Enforce localhost Host header, same-origin Origin/Referer, and per-run X-ClipForge-Token."""
        port = self.server.server_address[1]
        allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        host_hdr = (self.headers.get("Host") or "").strip().lower()
        if host_hdr not in allowed_hosts:
            self._send_json(HTTPStatus.FORBIDDEN, {"error": f"Blocked untrusted Host header: {host_hdr}"})
            return False

        origin = (self.headers.get("Origin") or "").strip().lower()
        if origin and origin not in {f"http://127.0.0.1:{port}", f"http://localhost:{port}"}:
            self._send_json(HTTPStatus.FORBIDDEN, {"error": f"Blocked cross-origin request: {origin}"})
            return False

        referer = (self.headers.get("Referer") or "").strip()
        if not origin and referer:
            rp = urlparse(referer)
            if f"{rp.scheme}://{rp.netloc}".lower() not in {f"http://127.0.0.1:{port}", f"http://localhost:{port}"}:
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "Blocked cross-site Referer"})
                return False

        expected = getattr(self.server, "csrf_token", "") or ""
        provided = self.headers.get("X-ClipForge-Token") or ""
        if not expected or not hmac.compare_digest(expected, provided):
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "Missing or invalid X-ClipForge-Token"})
            return False
        return True

    def _redact_env_secrets(self, text: str) -> str:
        base_dir = self.server.base_dir  # type: ignore[attr-defined]
        out = re.sub(r"(access_token|fb_exchange_token)=[^&\s'\"]+", r"\1=[REDACTED]", str(text))
        env_path = base_dir / ".env"
        if env_path.exists():
            for line in env_path.read_text().splitlines():
                if "=" in line and not line.lstrip().startswith("#"):
                    k, v = line.split("=", 1)
                    if k.strip() in ("IG_ACCESS_TOKEN", "META_APP_SECRET", "NETLIFY_AUTH_TOKEN") and v.strip():
                        out = out.replace(v.strip(), "[REDACTED]")
        return out

    def do_GET(self) -> None:
        base_dir = self.server.base_dir  # type: ignore[attr-defined]
        parsed = urlparse(self.path)
        req_path = unquote(parsed.path)

        if req_path == "/":
            token = getattr(self.server, "csrf_token", "") or ""
            body = HTML_PAGE.replace("__CF_CSRF_TOKEN__", token).encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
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
            target = _safe_child(base_dir / "clips", req_path[len("/media/"):])
            if target:
                self._serve_file(target, "video/mp4")
                return
            self.send_error(HTTPStatus.NOT_FOUND)
            return

        if req_path.startswith("/verify/"):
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

                vp = Path(video_str)
                if not vp.is_file():
                    raise ValueError("Video file does not exist.")

                qpath = base_dir / "queue.json"
                items = json.loads(qpath.read_text()) if qpath.exists() else []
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
                if data.get("duration_sec"):
                    entry["duration_sec"] = float(data["duration_sec"])
                items.append(entry)
                qpath.write_text(json.dumps(items, indent=2) + "\n")
                self._send_json(HTTPStatus.OK, {"ok": True, "id": clip_id})
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return

        if parsed.path == "/api/stats/refresh":
            try:
                proc = subprocess.run(
                    [sys.executable, str(PKG_DIR / "autopost.py"), "--stats"],
                    cwd=base_dir,
                    capture_output=True,
                    text=True,
                    timeout=45,
                )
                if proc.returncode != 0:
                    raise RuntimeError(self._redact_env_secrets(proc.stderr or proc.stdout or "Failed to fetch stats"))
                payload = json.loads(proc.stdout)
                cache_path = base_dir / "build" / "stats_cache.json"
                cache_path.parent.mkdir(parents=True, exist_ok=True)
                cache_path.write_text(json.dumps(payload, indent=2) + "\n")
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
                proc = subprocess.run(cmd, cwd=base_dir, capture_output=True, text=True, timeout=180)
                self._send_json(
                    HTTPStatus.OK,
                    {"returncode": proc.returncode, "output": self._redact_env_secrets((proc.stdout + "\n" + proc.stderr).strip())},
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
            items = json.loads(qpath.read_text())
            new_items = [it for it in items if not (it.get("id") == target_id and it.get("status", "pending") == "pending")]
            qpath.write_text(json.dumps(new_items, indent=2) + "\n")
            self._send_json(HTTPStatus.OK, {"ok": True, "removed": len(items) - len(new_items)})
            return
        self.send_error(HTTPStatus.NOT_FOUND)


def serve_dashboard(host: str = "127.0.0.1", port: int = 8765, open_browser: bool = True) -> int:
    base_dir = _base_dir()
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
