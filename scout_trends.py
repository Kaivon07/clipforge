#!/usr/bin/env python3
"""
Preset-driven Trend Scout & Stats-First Adaptation Engine for ClipForge.

Separates:
1. Trend discovery ("what creators, podcasts, or games are buzzing today")
2. Footage sourcing ("ALWAYS pull raw footage exclusively from the creator's,
   podcast's, or streamer's official original channel — never third-party clip/reaction channels").

Supports both local yt-dlp and Docker worker containers (`CLIPFORGE_WORKER_MODE=auto|local|docker`),
and adapts duration/hooks/titles using YouTube Analytics v2 + Instagram Insights.
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path

import requests
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
HIST_PATH = BASE_DIR / "post_history.json"
QUEUE_PATH = BASE_DIR / "queue.json"


def load_preset(preset_arg: str = "") -> dict:
    load_dotenv(BASE_DIR / ".env")
    if preset_arg:
        p = Path(preset_arg)
        if not p.exists():
            p = BASE_DIR / "presets" / f"{preset_arg}.json"
        if not p.exists():
            raise FileNotFoundError(f"Preset not found: {preset_arg}")
        return json.loads(p.read_text())

    custom_file = BASE_DIR / "creators.json"
    if custom_file.exists():
        return json.loads(custom_file.read_text())

    env_preset = os.getenv("CLIPFORGE_PRESET", "gaming").strip() or "gaming"
    p = Path(env_preset)
    if not p.exists():
        p = BASE_DIR / "presets" / f"{env_preset}.json"
    if p.exists():
        return json.loads(p.read_text())
    raise FileNotFoundError("No creators.json or presets/<name>.json found.")


def _docker_container_running(container: str) -> bool:
    if not shutil.which("docker"):
        return False
    try:
        out = subprocess.check_output(
            ["docker", "inspect", "-f", "{{.State.Running}}", container],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=5,
        ).strip()
        return out == "true"
    except Exception:
        return False


def resolve_worker_mode() -> tuple[str, str]:
    mode = os.getenv("CLIPFORGE_WORKER_MODE", "auto").strip().lower()
    container = os.getenv("CLIPFORGE_DOCKER_CONTAINER", "clipforge-worker").strip() or "clipforge-worker"
    if mode == "docker":
        return "docker", container
    if mode == "local":
        return "local", container
    return ("docker", container) if _docker_container_running(container) else ("local", container)


def load_used_segments_and_history() -> tuple[dict[str, list[list[float]]], list[dict]]:
    if not HIST_PATH.exists():
        return {}, []
    hist = json.loads(HIST_PATH.read_text())
    used: dict[str, list[list[float]]] = {}
    for h in hist:
        vid = str(h.get("source_video_id") or "")
        if not vid:
            continue
        start = float(h.get("start_sec") or 0)
        end = float(h.get("end_sec") or 0)
        used.setdefault(vid, []).append([start, end])
    return used, hist


def run_ytdlp_flat(target: str, limit: int = 5) -> dict:
    mode, container = resolve_worker_mode()
    if mode == "docker":
        cmd = [
            "docker", "exec", container,
            "yt-dlp",
            "--flat-playlist",
            "--playlist-items", f"1:{limit}",
            "--dump-single-json",
            target,
        ]
    else:
        ytdlp_bin = shutil.which("yt-dlp")
        base_cmd = [ytdlp_bin] if ytdlp_bin else [sys.executable, "-m", "yt_dlp"]
        cmd = [*base_cmd, "--flat-playlist", "--playlist-items", f"1:{limit}", "--dump-single-json", target]
    out = subprocess.check_output(cmd, stderr=subprocess.DEVNULL, text=True, timeout=45)
    return json.loads(out)


def fetch_official_feed(
    entry: dict,
    used_segments: dict[str, list[list[float]]],
    min_duration: int = 0,
    limit: int = 5,
) -> dict:
    items = []
    for feed_url in entry.get("feeds", []):
        try:
            data = run_ytdlp_flat(feed_url, limit=limit)
            ch_id = data.get("channel_id") or entry["channel_id"]
            if ch_id != entry["channel_id"]:
                continue
            for e in data.get("entries", []) or []:
                vid = e.get("id")
                dur = e.get("duration") or 0
                if not vid or (min_duration > 0 and dur < min_duration):
                    continue
                items.append({
                    "id": vid,
                    "title": e.get("title"),
                    "channel": data.get("channel") or entry["creator"],
                    "channel_id": ch_id,
                    "source_channel_url": f"https://www.youtube.com/channel/{ch_id}",
                    "is_official_source": True,
                    "duration": dur,
                    "view_count": e.get("view_count") or 0,
                    "url": f"https://www.youtube.com/watch?v={vid}",
                    "used_segments": used_segments.get(vid, []),
                })
        except Exception as err:
            items.append({"feed_url": feed_url, "error": str(err)})
    return {
        "creator": entry["creator"],
        "bucket": entry.get("bucket", ""),
        "official_channel_id": entry["channel_id"],
        "twitch": entry.get("twitch", ""),
        "uploads": items,
    }


def fetch_discovery_signals(
    query: str,
    used_segments: dict[str, list[list[float]]],
    official_ids: dict[str, str],
    min_duration: int = 0,
    limit: int = 4,
) -> list[dict]:
    data = run_ytdlp_flat(f"ytsearch{limit}:{query}", limit=limit)
    out = []
    for e in data.get("entries", []) or []:
        vid = e.get("id")
        dur = e.get("duration") or 0
        if not vid or (min_duration > 0 and dur < min_duration):
            continue
        ch_id = e.get("channel_id") or ""
        official_name = official_ids.get(ch_id)
        out.append({
            "id": vid,
            "title": e.get("title"),
            "uploader": e.get("uploader") or e.get("channel"),
            "channel_id": ch_id,
            "source_channel_url": f"https://www.youtube.com/channel/{ch_id}" if ch_id else "",
            "is_official_source": bool(official_name),
            "official_creator": official_name,
            "duration": dur,
            "view_count": e.get("view_count") or 0,
            "url": f"https://www.youtube.com/watch?v={vid}",
            "used_segments": used_segments.get(vid, []),
            "note": "SAFE_OFFICIAL_SOURCE" if official_name else "TOPIC_SIGNAL_ONLY_DO_NOT_DOWNLOAD_CLIP_CHANNEL",
        })
    return out


def find_transcript_peaks(
    video_url: str,
    used_segments: dict[str, list[list[float]]],
    preset: dict,
    window_sec: float | None = None,
) -> dict:
    """Fetch English json3 auto-subs (local or Docker worker) and score high-retention hook windows."""
    if len(video_url) == 11 and "/" not in video_url:
        video_url = f"https://www.youtube.com/watch?v={video_url}"
    vid_match = re.search(r"(?:v=|youtu\.be/|shorts/)([A-Za-z0-9_-]{11})", video_url)
    vid_id = vid_match.group(1) if vid_match else ""
    blocked = used_segments.get(vid_id, [])

    win_sec = float(window_sec or preset.get("transcript_peak_window_sec") or 24.0)
    min_words = int(preset.get("transcript_min_words") or 20)

    mode, container = resolve_worker_mode()
    if mode == "docker":
        worker_py = (
            "import subprocess, sys; "
            "url = sys.argv[1]; "
            "subprocess.run(['yt-dlp','--skip-download','--write-auto-subs','--sub-format','json3','--sub-langs','en','-o','/tmp/cfpeak',url], "
            "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); "
            "from pathlib import Path; "
            "p = Path('/tmp/cfpeak.en.json3'); "
            "print(p.read_text(encoding='utf-8', errors='ignore') if p.exists() else '{}'); "
            "p.unlink(missing_ok=True)"
        )
        raw = subprocess.check_output(
            ["docker", "exec", container, "python3", "-c", worker_py, video_url],
            text=True,
            timeout=60,
        )
    else:
        ytdlp_bin = shutil.which("yt-dlp")
        base_cmd = [ytdlp_bin] if ytdlp_bin else [sys.executable, "-m", "yt_dlp"]
        tmp_base = Path(tempfile.gettempdir()) / "cfpeak_local"
        subprocess.run(
            [*base_cmd, "--skip-download", "--write-auto-subs", "--sub-format", "json3", "--sub-langs", "en", "-o", str(tmp_base), video_url],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=60,
        )
        sub_file = Path(f"{tmp_base}.en.json3")
        raw = sub_file.read_text(encoding="utf-8", errors="ignore") if sub_file.exists() else "{}"
        sub_file.unlink(missing_ok=True)

    data = json.loads(raw or "{}")
    kw = preset.get("hook_keywords") or ["why", "never", "always", "wait", "insane", "truth", "actually"]
    hook_re = re.compile(r"\b(" + "|".join(re.escape(k) for k in kw) + r")\b", re.I)

    words = []
    for ev in data.get("events", []):
        t0 = ev.get("tStartMs")
        segs = ev.get("segs")
        if t0 is None or not segs:
            continue
        for seg in segs:
            txt = seg.get("utf8", "").replace("\n", " ").strip()
            if not txt or (txt.startswith("[") and txt.endswith("]")):
                continue
            ts = (t0 + (seg.get("tOffsetMs") or 0)) / 1000.0
            words.append((ts, txt))
    if not words:
        return {"video_url": video_url, "top_peaks": [], "note": "No English json3 auto-subs found"}

    max_t = words[-1][0]
    scored = []
    step = 10.0 if win_sec <= 24.0 else 15.0
    t = 45.0 if max_t > 180.0 else 0.0
    while t < max_t - 8.0:
        end_t = t + win_sec
        if any(max(t, s0) < min(end_t, e0) for s0, e0 in blocked):
            t += step
            continue
        chunk = [w for w in words if t <= w[0] < end_t]
        if len(chunk) >= min_words:
            text = " ".join(w[1] for w in chunk)
            hook_hits = len(hook_re.findall(text))
            score = len(chunk) + hook_hits * 12
            scored.append({
                "start_sec": int(t),
                "end_sec": int(end_t),
                "score": score,
                "word_count": len(chunk),
                "hook_hits": hook_hits,
                "snippet": text[:240],
            })
        t += step

    scored.sort(key=lambda x: x["score"], reverse=True)
    top = []
    for cand in scored:
        if all(abs(cand["start_sec"] - p["start_sec"]) >= 30 for p in top):
            top.append(cand)
        if len(top) >= 5:
            break
    return {"video_url": video_url, "used_segments": blocked, "top_peaks": top}


def _infer_creator(text: str, channels: list[dict]) -> str:
    low = text.lower()
    for c in channels:
        name = c.get("creator", "")
        if name and name.lower() in low:
            return name
    return ""


def _infer_topic(text: str, topic_keywords: list[list[str]]) -> str:
    low = text.lower()
    for needle, label in topic_keywords:
        if needle.lower() in low:
            return label
    return ""


def fetch_own_performance_feedback(hist: list[dict], preset: dict | None = None) -> dict:
    """
    Pull live YouTube Data + YouTube Analytics v2 and Instagram Media + Insights across posted clips,
    correlate creative choices (duration bucket, render_mode, hook, title, creator, topic), and emit
    a data-driven adaptation playbook.
    """
    load_dotenv(BASE_DIR / ".env", override=True)
    preset = preset or load_preset()
    channels = preset.get("official_channels", [])
    topic_keywords = preset.get("topic_keywords", [])
    topic_field = preset.get("topic_label", "topic")

    meta_by_yt: dict[str, dict] = {}
    meta_by_ig: dict[str, dict] = {}
    q_by_id: dict[str, dict] = {}
    if QUEUE_PATH.exists():
        try:
            for qi in json.loads(QUEUE_PATH.read_text()):
                q_by_id[qi.get("id", "")] = qi
        except Exception:
            pass

    enriched_hist: list[dict] = []
    for h in hist:
        qi = q_by_id.get(h.get("id", ""), {})
        s0 = h.get("start_sec") if h.get("start_sec") is not None else qi.get("start_sec")
        e0 = h.get("end_sec") if h.get("end_sec") is not None else qi.get("end_sec")
        dur = h.get("duration_sec") if h.get("duration_sec") is not None else qi.get("duration_sec")
        if dur is None and s0 is not None and e0 is not None:
            dur = round(float(e0) - float(s0), 1)
        topic_val = h.get(topic_field) or h.get("topic") or h.get("game") or qi.get(topic_field) or qi.get("topic") or qi.get("game") or ""
        info = {
            "id": h.get("id", ""),
            "timestamp": h.get("timestamp"),
            "creator": h.get("creator") or qi.get("creator") or "",
            "topic": topic_val,
            "render_mode": h.get("render_mode") or qi.get("render_mode") or "",
            "duration_sec": dur,
            "hook1": h.get("hook1") or qi.get("hook1") or "",
            "youtube_title": h.get("youtube_title") or qi.get("youtube_title") or "",
            "youtube": h.get("youtube") or {},
            "instagram": h.get("instagram") or {},
        }
        enriched_hist.append(info)
        if info["youtube"].get("video_id"):
            meta_by_yt[info["youtube"]["video_id"]] = info
        if info["instagram"].get("media_id"):
            meta_by_ig[info["instagram"]["media_id"]] = info

    yt_rows: list[dict] = []
    yt_error = None
    yt_analytics_error = None
    yt_analytics_enabled = False
    tok_file = BASE_DIR / os.getenv("YOUTUBE_TOKEN_FILE", "secrets/youtube_token.json")
    if tok_file.exists():
        try:
            from google.auth.transport.requests import Request
            from google.oauth2.credentials import Credentials
            from googleapiclient.discovery import build

            tok_json = json.loads(tok_file.read_text())
            granted_scopes = tok_json.get("scopes") or [
                "https://www.googleapis.com/auth/youtube.upload",
                "https://www.googleapis.com/auth/youtube.readonly",
            ]
            creds = Credentials.from_authorized_user_file(str(tok_file), granted_scopes)
            if creds.expired and creds.refresh_token:
                creds.refresh(Request())

            analytics_by_vid: dict[str, dict] = {}
            if "https://www.googleapis.com/auth/yt-analytics.readonly" in granted_scopes:
                try:
                    yta = build("youtubeAnalytics", "v2", credentials=creds)
                    today = datetime.now().date()
                    rep = (
                        yta.reports()
                        .query(
                            ids="channel==MINE",
                            startDate=(today - timedelta(days=30)).isoformat(),
                            endDate=today.isoformat(),
                            dimensions="video",
                            metrics="views,estimatedMinutesWatched,averageViewDuration,averageViewPercentage,subscribersGained,shares",
                            maxResults=50,
                            sort="-views",
                        )
                        .execute()
                    )
                    col_names = [c["name"] for c in rep.get("columnHeaders", [])]
                    for row in rep.get("rows", []) or []:
                        rec = dict(zip(col_names, row))
                        if rec.get("video"):
                            analytics_by_vid[str(rec["video"])] = rec
                    yt_analytics_enabled = True
                except Exception as exc:
                    yt_analytics_error = str(exc)
            else:
                yt_analytics_error = "yt-analytics.readonly scope not granted yet (run auth_youtube.py --reauth)"

            yt = build("youtube", "v3", credentials=creds)
            ch = yt.channels().list(part="statistics,contentDetails", mine=True).execute()["items"][0]
            uploads_pl = ch["contentDetails"]["relatedPlaylists"]["uploads"]
            pl = yt.playlistItems().list(part="contentDetails", playlistId=uploads_pl, maxResults=20).execute().get("items", [])
            vids = [i["contentDetails"]["videoId"] for i in pl]
            if vids:
                for v in yt.videos().list(part="snippet,statistics", id=",".join(vids)).execute().get("items", []):
                    vid = v["id"]
                    st = v.get("statistics", {})
                    views = int(st.get("viewCount", 0) or 0)
                    likes = int(st.get("likeCount", 0) or 0)
                    comments = int(st.get("commentCount", 0) or 0)
                    meta = meta_by_yt.get(vid, {})
                    title = v["snippet"]["title"]
                    ana = analytics_by_vid.get(vid, {})
                    eff_views = max(views, int(ana.get("views", 0) or 0))
                    yt_rows.append({
                        "video_id": vid,
                        "title": title,
                        "published_at": v["snippet"]["publishedAt"],
                        "creator": meta.get("creator") or _infer_creator(title, channels),
                        "topic": meta.get("topic") or _infer_topic(title, topic_keywords),
                        "duration_sec": meta.get("duration_sec"),
                        "render_mode": meta.get("render_mode") or "",
                        "hook1": meta.get("hook1") or "",
                        "views": eff_views,
                        "likes": likes,
                        "comments": comments,
                        "avg_view_pct": round(float(ana.get("averageViewPercentage", 0.0) or 0.0), 1) if ana else None,
                        "avg_view_sec": round(float(ana.get("averageViewDuration", 0.0) or 0.0), 1) if ana else None,
                        "watch_minutes": round(float(ana.get("estimatedMinutesWatched", 0.0) or 0.0), 2) if ana else None,
                        "subs_gained": int(ana.get("subscribersGained", 0) or 0) if ana else None,
                        "shares": int(ana.get("shares", 0) or 0) if ana else None,
                    })
        except Exception as exc:
            yt_error = str(exc)

    ig_rows: list[dict] = []
    ig_error = None
    ig_insights_enabled = False
    ig_tok = os.getenv("IG_ACCESS_TOKEN", "").strip()
    ig_uid = os.getenv("IG_USER_ID", "").strip()
    ig_ver = os.getenv("IG_GRAPH_VERSION", "v27.0").strip()
    if ig_tok and ig_uid:
        try:
            r = requests.get(
                f"https://graph.facebook.com/{ig_ver}/{ig_uid}/media",
                params={"fields": "id,caption,timestamp,like_count,comments_count,permalink", "limit": 15, "access_token": ig_tok},
                timeout=15,
            )
            r.raise_for_status()
            for m in r.json().get("data", []):
                mid = m["id"]
                meta = meta_by_ig.get(mid, {})
                cap = (m.get("caption") or "").replace("\n", " ")
                insights: dict[str, int] = {}
                ins_err = None
                ir = requests.get(
                    f"https://graph.facebook.com/{ig_ver}/{mid}/insights",
                    params={"metric": "views,reach,shares,saved,total_interactions", "access_token": ig_tok},
                    timeout=15,
                )
                if ir.ok:
                    ig_insights_enabled = True
                    for d in ir.json().get("data", []):
                        vals = d.get("values") or []
                        if vals:
                            insights[d["name"]] = int(vals[0].get("value", 0) or 0)
                else:
                    ins_err = ir.json().get("error", {}).get("message") or "insights unavailable"
                row = {
                    "media_id": mid,
                    "permalink": m.get("permalink"),
                    "timestamp": m.get("timestamp"),
                    "creator": meta.get("creator") or _infer_creator(cap, channels),
                    "topic": meta.get("topic") or _infer_topic(cap, topic_keywords),
                    "duration_sec": meta.get("duration_sec"),
                    "render_mode": meta.get("render_mode") or "",
                    "hook1": meta.get("hook1") or "",
                    "likes": int(m.get("like_count", 0) or 0),
                    "comments": int(m.get("comments_count", 0) or 0),
                    "views": insights.get("views"),
                    "reach": insights.get("reach"),
                    "shares": insights.get("shares"),
                    "saved": insights.get("saved"),
                    "total_interactions": insights.get("total_interactions"),
                    "caption_preview": cap[:80],
                }
                if ins_err:
                    row["insights_error"] = ins_err
                ig_rows.append(row)
        except Exception as exc:
            ig_error = re.sub(r"access_token=[^&\s'\"]+", "access_token=[REDACTED]", str(exc))

    by_creator = defaultdict(lambda: {"clips": 0, "yt_views": 0, "ig_views": 0, "ig_reach": 0, "saves_shares": 0, "likes_comments": 0, "ret_pcts": []})
    by_topic = defaultdict(lambda: {"clips": 0, "yt_views": 0, "ig_views": 0, "saves_shares": 0, "ret_pcts": []})

    for r in yt_rows:
        for bucket, key in ((by_creator, r["creator"]), (by_topic, r["topic"])):
            if not key:
                continue
            bucket[key]["clips"] += 1
            bucket[key]["yt_views"] += r["views"]
            if r.get("avg_view_pct") is not None:
                bucket[key]["ret_pcts"].append(r["avg_view_pct"])
        if r["creator"]:
            by_creator[r["creator"]]["likes_comments"] += r["likes"] + r["comments"]
            by_creator[r["creator"]]["saves_shares"] += (r.get("shares") or 0)

    for r in ig_rows:
        ig_v = r.get("views") or 0
        ig_r = r.get("reach") or 0
        ss = (r.get("saved") or 0) + (r.get("shares") or 0)
        for bucket, key in ((by_creator, r["creator"]), (by_topic, r["topic"])):
            if not key:
                continue
            if bucket[key]["clips"] == 0:
                bucket[key]["clips"] = 1
            bucket[key]["ig_views"] += ig_v
            bucket[key]["saves_shares"] += ss
        if r["creator"]:
            by_creator[r["creator"]]["ig_reach"] += ig_r
            by_creator[r["creator"]]["likes_comments"] += r["likes"] + r["comments"]

    creator_rank = sorted(
        [
            {
                "creator": k,
                "clips": v["clips"],
                "yt_views": v["yt_views"],
                "ig_views": v["ig_views"],
                "ig_reach": v["ig_reach"],
                "saves_plus_shares": v["saves_shares"],
                "likes_comments": v["likes_comments"],
                "avg_yt_retention_pct": round(sum(v["ret_pcts"]) / len(v["ret_pcts"]), 1) if v["ret_pcts"] else None,
            }
            for k, v in by_creator.items()
        ],
        key=lambda x: (x["saves_plus_shares"], x["ig_views"] + x["yt_views"], x["likes_comments"]),
        reverse=True,
    )
    topic_rank = sorted(
        [
            {
                topic_field: k,
                "clips": v["clips"],
                "yt_views": v["yt_views"],
                "ig_views": v["ig_views"],
                "saves_plus_shares": v["saves_shares"],
                "avg_yt_retention_pct": round(sum(v["ret_pcts"]) / len(v["ret_pcts"]), 1) if v["ret_pcts"] else None,
            }
            for k, v in by_topic.items()
        ],
        key=lambda x: (x["saves_plus_shares"], x["ig_views"] + x["yt_views"]),
        reverse=True,
    )

    ig_with_views = [r for r in ig_rows if r.get("views") is not None]
    avg_ig_views = round(sum(r["views"] for r in ig_with_views) / len(ig_with_views)) if ig_with_views else None
    avg_yt_views = round(sum(r["views"] for r in yt_rows) / len(yt_rows), 1) if yt_rows else 0.0
    ret_vals = [r["avg_view_pct"] for r in yt_rows if r.get("avg_view_pct") is not None]
    avg_yt_ret = round(sum(ret_vals) / len(ret_vals), 1) if ret_vals else None

    yt_by_id = {r["video_id"]: r for r in yt_rows}
    ig_by_id = {r["media_id"]: r for r in ig_rows}
    dur_buckets = preset.get("duration_buckets") or [
        {"max_sec": 20, "name": "tight_<=20s", "target_range": "14-20s", "rule": "Cut tight ending on punchline."},
        {"max_sec": 30, "name": "sweet_21_30s", "target_range": "20-28s", "rule": "Keep setup->payoff crisp inside 20-28s."},
        {"max_sec": None, "name": "long_31s+", "target_range": "28-38s", "rule": "Sustain tension every 3-4 seconds."},
    ]

    def _duration_bucket(dur: float | None) -> str:
        if dur is None:
            return "unknown"
        for b in dur_buckets:
            if b.get("max_sec") is None or dur <= float(b["max_sec"]):
                return b["name"]
        return dur_buckets[-1]["name"]

    matched_clips: list[dict] = []
    dur_agg = defaultdict(lambda: {"clips": 0, "yt_views": 0, "ig_views": 0, "saves_shares": 0, "ret_pcts": []})
    mode_agg = defaultdict(lambda: {"clips": 0, "yt_views": 0, "ig_views": 0, "saves_shares": 0, "ret_pcts": []})

    for h in enriched_hist:
        y = yt_by_id.get(h["youtube"].get("video_id") or "", {})
        g = ig_by_id.get(h["instagram"].get("media_id") or "", {})
        dur = h.get("duration_sec")
        bucket_name = _duration_bucket(dur)
        mode_name = h.get("render_mode") or "untracked"

        yt_v = y.get("views", 0)
        yt_ret = y.get("avg_view_pct")
        yt_sh = y.get("shares") or 0
        ig_v = g.get("views")
        ig_r = g.get("reach")
        ig_saved = g.get("saved") or 0
        ig_sh = g.get("shares") or 0
        total_ss = ig_saved + ig_sh + yt_sh
        save_rate = round((ig_saved / ig_r) * 100.0, 2) if (ig_r and ig_r > 0) else 0.0

        matched_clips.append({
            "id": h.get("id"),
            "timestamp": h.get("timestamp"),
            "creator": h.get("creator") or y.get("creator") or g.get("creator") or _infer_creator(y.get("title") or h.get("youtube_title") or "", channels),
            topic_field: h.get("topic") or y.get("topic") or g.get("topic") or _infer_topic(y.get("title") or h.get("youtube_title") or "", topic_keywords),
            "duration_sec": dur,
            "duration_bucket": bucket_name,
            "render_mode": mode_name,
            "hook1": h.get("hook1", ""),
            "yt_title": y.get("title") or h.get("youtube_title", ""),
            "yt_views": yt_v,
            "yt_avg_view_pct": yt_ret,
            "yt_avg_view_sec": y.get("avg_view_sec"),
            "ig_views": ig_v,
            "ig_reach": ig_r,
            "ig_saved": ig_saved,
            "ig_shares": ig_sh,
            "ig_likes": g.get("likes") or 0,
            "ig_comments": g.get("comments") or 0,
            "ig_save_rate_pct": save_rate,
            "total_saves_plus_shares": total_ss,
        })

        for agg, key in ((dur_agg, bucket_name), (mode_agg, mode_name)):
            agg[key]["clips"] += 1
            agg[key]["yt_views"] += yt_v
            agg[key]["ig_views"] += ig_v or 0
            agg[key]["saves_shares"] += total_ss
            if yt_ret is not None:
                agg[key]["ret_pcts"].append(yt_ret)

    def _summarize_bucket(agg: dict, label_key: str) -> list[dict]:
        rows = [
            {
                label_key: k,
                "clips": v["clips"],
                "avg_yt_views": round(v["yt_views"] / max(1, v["clips"]), 1),
                "avg_ig_views": round(v["ig_views"] / max(1, v["clips"]), 1),
                "total_saves_plus_shares": v["saves_shares"],
                "avg_yt_retention_pct": round(sum(v["ret_pcts"]) / len(v["ret_pcts"]), 1) if v["ret_pcts"] else None,
            }
            for k, v in agg.items()
            if k not in ("unknown", "untracked")
        ]
        rows.sort(
            key=lambda x: (x["total_saves_plus_shares"], x["avg_yt_retention_pct"] or 0.0, x["avg_ig_views"] + x["avg_yt_views"]),
            reverse=True,
        )
        return rows

    duration_perf = _summarize_bucket(dur_agg, "duration_bucket")
    mode_perf = _summarize_bucket(mode_agg, "render_mode")

    recent_creators_set = {h.get("creator", "") for h in enriched_hist[-3:] if h.get("creator")}
    eligible_creators = [c["creator"] for c in channels if c["creator"] not in recent_creators_set]

    trends_detected: list[str] = []
    adaptations: list[str] = []
    target_duration = preset.get("default_target_duration", "16-24s")
    bucket_meta = {b["name"]: b for b in dur_buckets}
    if duration_perf:
        best_dur = duration_perf[0]
        binfo = bucket_meta.get(best_dur["duration_bucket"], {})
        target_duration = binfo.get("target_range", target_duration)
        trends_detected.append(
            f"Duration bucket '{best_dur['duration_bucket']}' leads performance "
            f"(avg YT={best_dur['avg_yt_views']}, avg IG={best_dur['avg_ig_views']}, retention={best_dur['avg_yt_retention_pct']}%)."
        )
        if binfo.get("rule"):
            adaptations.append(binfo["rule"])

    if mode_perf:
        best_mode = mode_perf[0]
        trends_detected.append(
            f"Framing mode '{best_mode['render_mode']}' leads tracked performance "
            f"(avg YT={best_mode['avg_yt_views']}, avg IG={best_mode['avg_ig_views']}, saves+shares={best_mode['total_saves_plus_shares']})."
        )
        adaptations.append(f"Favor --mode {best_mode['render_mode']} when source framing supports it cleanly.")

    matched_with_ret = [m for m in matched_clips if m.get("yt_avg_view_pct") is not None]
    if matched_with_ret:
        low_ret = [m for m in matched_with_ret if m["yt_avg_view_pct"] < 55.0]
        if low_ret:
            worst = min(low_ret, key=lambda x: x["yt_avg_view_pct"])
            trends_detected.append(
                f"{len(low_ret)}/{len(matched_with_ret)} measured Shorts had <55% YT retention "
                f"(lowest: {worst['id']} @ {worst['yt_avg_view_pct']}%)."
            )
            adaptations.append("Strengthen the 0.0-3.0s open-loop hook (--hook1) and remove any slow dead air before action/speech.")

    high_save_clips = [m for m in matched_clips if m["total_saves_plus_shares"] > 0]
    if high_save_clips:
        top_ss = max(high_save_clips, key=lambda x: x["total_saves_plus_shares"])
        trends_detected.append(
            f"IG saves/shares led by '{top_ss.get(topic_field, '')}' ({top_ss['creator']}: "
            f"{top_ss['ig_saved']} saves, {top_ss['ig_shares']} shares, {top_ss['ig_save_rate_pct']}% save rate)."
        )
    elif ig_with_views:
        trends_detected.append(f"IG Reels average {avg_ig_views} views across {len(ig_with_views)} clips; aim to lift DM shares & saves.")
        adaptations.append("Write IG captions specifically for DM shares/saves paired with stronger opening frame contrast.")

    adaptation_playbook = {
        "target_duration_sec": target_duration,
        "eligible_creators_not_in_last_3": eligible_creators,
        "recommended_creators_priority": [
            c["creator"] for c in creator_rank if c["creator"] in eligible_creators
        ] + [c for c in eligible_creators if c not in {x["creator"] for x in creator_rank}],
        "trends_detected": trends_detected,
        "adaptation_rules_for_next_clip": adaptations,
    }

    return {
        "niche": preset.get("niche", "custom"),
        "yt_analytics_enabled": yt_analytics_enabled,
        "yt_analytics_error": yt_analytics_error,
        "ig_insights_enabled": ig_insights_enabled,
        "yt_error": yt_error,
        "ig_error": ig_error,
        "yt_avg_views_recent": avg_yt_views,
        "yt_avg_retention_pct": avg_yt_ret,
        "ig_avg_views_recent": avg_ig_views,
        "top_creators_ranked": creator_rank,
        "top_topics_ranked": topic_rank,
        "duration_bucket_performance": duration_perf,
        "render_mode_performance": mode_perf,
        "matched_clip_performance": sorted(
            matched_clips,
            key=lambda x: (x["total_saves_plus_shares"], (x["yt_avg_view_pct"] or 0.0), (x["ig_views"] or 0) + x["yt_views"]),
            reverse=True,
        ),
        "trends_detected": trends_detected,
        "adaptation_playbook": adaptation_playbook,
        "recent_youtube_shorts": yt_rows[:10],
        "recent_ig_reels": ig_rows[:10],
        "selection_guidance": (
            f"Baselines: IG avg={avg_ig_views} views, YT avg={avg_yt_views} views"
            + (f" ({avg_yt_ret}% avg retention)" if avg_yt_ret is not None else "")
            + f". Target duration={target_duration}. "
            + (" ".join(adaptations[:2]) if adaptations else "Bias toward high-save/high-share/high-retention clips while rotating creators daily.")
        ),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="ClipForge Daily Trend Scout & Performance Adaptation Engine")
    parser.add_argument("--preset", default="", help="Preset name ('gaming', 'podcast') or path to custom preset JSON")
    parser.add_argument("--feed-url", help="Inspect a specific official creator YouTube /videos|/streams or Twitch /videos URL")
    parser.add_argument("--transcript-peaks", help="Find highest-energy spoken hook windows in an official YouTube video")
    parser.add_argument("--verify-channels", action="store_true", help="Verify preset official_channels return matching YouTube channel IDs")
    parser.add_argument("--performance-stats", action="store_true", help="Fetch live YouTube Data+Analytics & IG Insights stats")
    parser.add_argument("--min-duration", type=int, default=-1, help="Override minimum source length in seconds")
    parser.add_argument("--limit", type=int, default=4, help="Entries per feed/query")
    args = parser.parse_args()

    preset = load_preset(args.preset)
    min_dur = args.min_duration if args.min_duration >= 0 else int(preset.get("min_source_duration_sec", 0))
    channels = preset.get("official_channels", [])
    official_ids = {c["channel_id"]: c["creator"] for c in channels}
    used_segments, hist = load_used_segments_and_history()

    if args.verify_channels:
        results = []
        for c in channels:
            url = (c.get("feeds") or [""])[0]
            try:
                data = run_ytdlp_flat(url, limit=1)
                actual = data.get("channel_id") or ""
                results.append({
                    "creator": c.get("creator"),
                    "expected_id": c.get("channel_id"),
                    "actual_id": actual,
                    "ok": bool(actual and actual == c.get("channel_id")),
                })
            except Exception as exc:
                results.append({"creator": c.get("creator"), "expected_id": c.get("channel_id"), "ok": False, "error": str(exc)})
        print(json.dumps(results, indent=2))
        return 0 if all(r.get("ok") for r in results) else 1

    if args.performance_stats:
        print(json.dumps(fetch_own_performance_feedback(hist, preset=preset), indent=2))
        return 0

    if args.transcript_peaks:
        print(json.dumps(find_transcript_peaks(args.transcript_peaks, used_segments, preset=preset), indent=2))
        return 0

    if args.feed_url:
        data = run_ytdlp_flat(args.feed_url, limit=args.limit)
        entries = [
            {
                "id": e.get("id"),
                "title": e.get("title"),
                "duration": e.get("duration") or 0,
                "view_count": e.get("view_count") or 0,
                "url": e.get("url") or f"https://www.youtube.com/watch?v={e.get('id')}",
                "used_segments": used_segments.get(e.get("id") or "", []),
            }
            for e in (data.get("entries", []) or [])
            if (min_dur == 0 or (e.get("duration") or 0) >= min_dur)
        ]
        print(json.dumps({
            "feed_url": args.feed_url,
            "channel": data.get("channel") or data.get("uploader") or data.get("title"),
            "channel_id": data.get("channel_id"),
            "entries": entries,
        }, indent=2))
        return 0

    day_idx = datetime.now().timetuple().tm_yday
    rotated = channels[day_idx % len(channels):] + channels[:day_idx % len(channels)] if channels else []
    queries = preset.get("discovery_queries", [])
    rotated_queries = queries[day_idx % len(queries):] + queries[:day_idx % len(queries)] if queries else []

    perf_feedback = fetch_own_performance_feedback(hist, preset=preset)
    recent_creators = [h.get("creator", "") for h in hist[-3:] if h.get("creator")]
    topic_key = preset.get("topic_label", "topic")
    recent_topics = [h.get(topic_key) or h.get("topic") or h.get("game", "") for h in hist[-3:] if (h.get(topic_key) or h.get("topic") or h.get("game"))]
    last_creator = recent_creators[-1] if recent_creators else ""

    prio = (perf_feedback.get("adaptation_playbook") or {}).get("recommended_creators_priority", [])
    by_name = {c["creator"]: c for c in channels}
    selected = []
    for name in prio:
        if name in by_name and name != last_creator and by_name[name] not in selected:
            selected.append(by_name[name])
        if len(selected) >= 2:
            break
    for c in rotated:
        if c not in selected and c["creator"] != last_creator:
            selected.append(c)
        if len(selected) >= 6:
            break

    official_sources = [fetch_official_feed(c, used_segments, min_duration=min_dur, limit=args.limit) for c in selected]
    trend_signals = {}
    for bucket, query in rotated_queries[:4]:
        try:
            hits = fetch_discovery_signals(query, used_segments, official_ids, min_duration=min_dur, limit=args.limit)
            hits.sort(key=lambda x: (x["is_official_source"], x["view_count"]), reverse=True)
            trend_signals[query] = {"bucket": bucket, "results": hits}
        except Exception as err:
            trend_signals[query] = {"bucket": bucket, "error": str(err)}

    print(json.dumps({
        "date": datetime.now().strftime("%Y-%m-%d"),
        "niche": preset.get("niche", "custom"),
        "sourcing_rule": "ALWAYS download raw footage ONLY from the creator's, streamer's, or podcast's official original channel/VOD — NEVER from third-party clip/reaction/compilation channels.",
        "recent_posts_count": len(hist),
        "avoid_back_to_back_creators": recent_creators,
        f"avoid_back_to_back_{topic_key}s": recent_topics,
        "own_performance_feedback": perf_feedback,
        "official_creator_feeds": official_sources,
        "trend_signals_discovery_only": trend_signals,
    }, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
