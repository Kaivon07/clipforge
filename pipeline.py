#!/usr/bin/env python3
"""
ClipForge End-to-End Pipeline Orchestrator (Works in both ClipForge & social_autoposter).

Connects:
  1. Performance-first playbook + dynamic Twitch/YouTube discovery (creators_db.json)
  2. Multi-signal highlight detection (Heatmap + Live Chat + Transcript fusion)
  3. Lightweight trimmed download (--download-sections) & auto crop-profile selection
  4. Vertical 1080x1920 render (--trim-dead-air + cover thumbnail + 3 QA frames)
  5. Optional queue-add into queue.json with sourcing/permission metadata
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent


def _pick_source_candidate(disc_res: dict, perf_feedback: dict, scout_mod, preset: dict | None) -> dict | None:
    """Pick top eligible official/rising VOD respecting back-to-back rotation and blocked creators."""
    playbook = perf_feedback.get("adaptation_playbook") or {}
    eligible = {c.lower() for c in playbook.get("eligible_creators_not_in_last_3", [])}

    # Check YouTube discovery candidates first (fastest direct VOD + heatmap/transcript inspectable)
    yt_cands = (disc_res.get("youtube") or {}).get("candidates") or []
    for c in yt_cands:
        if not c.get("is_likely_original_creator"):
            continue
        cr = (c.get("channel") or "").strip()
        if eligible and cr and cr.lower() not in eligible:
            # Prefer rotation when watchlist overlap exists, allow rising newly-discovered creators
            in_watchlist = cr.lower() in {x.get("creator", "").lower() for x in (disc_res.get("top_creators_in_db") or []) if x.get("tier") == "watchlist"}
            if in_watchlist:
                continue
        return {
            "platform": "youtube",
            "creator": cr or "DiscoveredCreator",
            "title": c.get("title", ""),
            "url": c.get("url", ""),
            "video_id": c.get("video_id", ""),
            "channel_id": c.get("channel_id", ""),
            "view_count": c.get("view_count", 0),
        }

    # Fallback: query official channels directly via scout_mod
    channels = (preset or {}).get("official_channels") if preset else getattr(scout_mod, "OFFICIAL_YOUTUBE_CHANNELS", [])
    used_raw, _ = (
        scout_mod.load_used_segments_and_history()
        if hasattr(scout_mod, "load_used_segments_and_history")
        else scout_mod.load_posted_ids_and_history()
    )
    for ch in channels or []:
        cname = ch.get("creator", "")
        if eligible and cname.lower() not in eligible:
            continue
        feed = (ch.get("feeds") or [""])[0]
        if not feed:
            continue
        data = scout_mod.run_ytdlp_flat(feed, limit=3)
        for e in data.get("entries") or []:
            vid = e.get("id")
            if not vid:
                continue
            if isinstance(used_raw, set) and vid in used_raw:
                continue
            return {
                "platform": "youtube",
                "creator": cname,
                "title": e.get("title", ""),
                "url": e.get("url") or f"https://www.youtube.com/watch?v={vid}",
                "video_id": vid,
                "channel_id": ch.get("channel_id", ""),
                "view_count": e.get("view_count", 0),
            }
    return None


def _suggest_hook1(snippet: str, title: str) -> str:
    src = (snippet or title or "WATCH THIS MOMENT").strip()
    words = re.findall(r"[A-Za-z0-9'?!-]+", src)
    hook = " ".join(words[:6]).upper()
    return hook[:42] or "WAIT FOR THE END"


def run_pipeline(
    *,
    video_url: str = "",
    creator: str = "",
    topic: str = "",
    target_dur: float = 20.0,
    execute_render: bool = False,
    auto_queue: bool = False,
    trim_dead_air: bool = True,
    platform_preset: str = "universal",
) -> dict:
    import discovery
    import scout_trends

    has_preset = hasattr(scout_trends, "load_preset")
    preset = scout_trends.load_preset("") if has_preset else None
    if hasattr(scout_trends, "load_used_segments_and_history"):
        used_segments, hist = scout_trends.load_used_segments_and_history()
        perf = scout_trends.fetch_own_performance_feedback(hist, preset=preset)
        channels = preset.get("official_channels", [])
        queries = [q[1] for q in preset.get("discovery_queries", []) if len(q) >= 2]
    else:
        _, hist = scout_trends.load_posted_ids_and_history()
        used_segments = {}
        perf = scout_trends.fetch_own_performance_feedback(hist)
        channels = getattr(scout_trends, "OFFICIAL_YOUTUBE_CHANNELS", [])
        queries = [q[1] for q in getattr(scout_trends, "DISCOVERY_QUERIES", []) if len(q) >= 2]

    playbook = perf.get("adaptation_playbook") or {}
    rec_dur_str = str(playbook.get("target_duration_sec") or "20")
    nums = [int(n) for n in re.findall(r"\d+", rec_dur_str)]
    chosen_dur = round(sum(nums) / len(nums), 1) if nums else float(target_dur)
    if target_dur > 0:
        chosen_dur = float(target_dur)

    disc_res = discovery.run_discovery_cycle(
        BASE_DIR,
        seed_channels=channels,
        queries=queries[:2],
        perf_feedback=perf,
        hist=hist,
        niche=(preset.get("niche") if preset else "gaming"),
        min_duration=max(60, int((preset or {}).get("min_source_duration_sec") or 60)),
    )

    if not video_url:
        cand = _pick_source_candidate(disc_res, perf, scout_trends, preset)
        if not cand:
            return {"ok": False, "error": "No eligible source video discovered."}
        video_url = cand["url"]
        creator = creator or cand["creator"]
        title_hint = cand["title"]
    else:
        title_hint = ""

    if has_preset:
        ms = scout_trends.find_multi_signal_highlights(video_url, used_segments, preset=preset, window_sec=chosen_dur)
    else:
        ms = scout_trends.find_multi_signal_highlights(video_url, window_sec=chosen_dur)

    creator = creator or ms.get("channel") or "Creator"
    title_hint = ms.get("title") or title_hint
    top_hls = ms.get("fused_highlights") or []
    best = top_hls[0] if top_hls else {"start_sec": 30, "end_sec": 30 + int(chosen_dur), "duration_sec": chosen_dur, "signals_matched": ["fallback"], "snippet": ""}

    clip_start = max(0, int(best["start_sec"]))
    clip_dur = max(10.0, min(40.0, float(best.get("duration_sec") or chosen_dur)))
    hook1 = _suggest_hook1(best.get("snippet", ""), title_hint)

    render_script = "render_clip.py" if (BASE_DIR / "render_clip.py").exists() else "daily_render_template.py"
    slug = re.sub(r"[^a-z0-9]+", "_", creator.lower()).strip("_") or "clip"
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_mp4 = BASE_DIR / "clips" / f"{slug}_{stamp}.mp4"
    thumb_jpg = BASE_DIR / "clips" / f"{slug}_{stamp}_thumb.jpg"
    verify_dir = BASE_DIR / "clips" / "_verify" / f"{slug}_{stamp}_frames"

    plan = {
        "ok": True,
        "mode": "execute" if execute_render else "plan_only",
        "creator": creator,
        "topic": topic or (preset.get("niche") if preset else "gaming"),
        "source_url": video_url,
        "source_title": title_hint,
        "signals_available": ms.get("signals_available", []),
        "selected_highlight": best,
        "recommended_hook1": hook1,
        "render_script": render_script,
        "crop_profile": creator,
        "target_duration_sec": clip_dur,
        "trim_dead_air": trim_dead_air,
        "platform_preset": platform_preset,
        "planned_output_mp4": str(out_mp4),
    }

    if not execute_render:
        return plan

    assets_dir = BASE_DIR / "assets"
    assets_dir.mkdir(parents=True, exist_ok=True)
    raw_base = assets_dir / f"src_{slug}_{stamp}"
    sec_s = max(0, clip_start - 5)
    sec_e = clip_start + int(round(clip_dur)) + 6

    ytdlp_bin = shutil.which("yt-dlp")
    base_cmd = [ytdlp_bin] if ytdlp_bin else [sys.executable, "-m", "yt_dlp"]
    subprocess.run(
        [
            *base_cmd,
            "--download-sections", f"*{sec_s}-{sec_e}",
            "--force-keyframes-at-cuts",
            "-f", "bv*[height<=1080][ext=mp4]+ba[ext=m4a]/b[height<=1080][ext=mp4]/b",
            "--merge-output-format", "mp4",
            "--write-auto-subs", "--sub-format", "json3", "--sub-langs", "en",
            "-o", f"{raw_base}.%(ext)s",
            video_url,
        ],
        check=True,
        timeout=240,
    )

    raw_mp4 = Path(f"{raw_base}.mp4")
    if not raw_mp4.exists():
        matches = sorted(assets_dir.glob(f"src_{slug}_{stamp}*.mp4"))
        if not matches:
            raise FileNotFoundError("Downloaded source MP4 missing after yt-dlp --download-sections")
        raw_mp4 = matches[0]
    subs_json = Path(f"{raw_base}.en.json3")

    rel_start = float(clip_start - sec_s)
    render_cmd = [
        sys.executable, str(BASE_DIR / render_script),
        "--src", str(raw_mp4),
        "--start", str(rel_start),
        "--dur", str(clip_dur),
        "--crop-profile", creator,
        "--platform-preset", platform_preset,
        "--hook1", hook1,
        "--out", str(out_mp4),
        "--thumb-out", str(thumb_jpg),
        "--verify-dir", str(verify_dir),
    ]
    if trim_dead_air:
        render_cmd.append("--trim-dead-air")
    if subs_json.exists():
        render_cmd.extend(["--subs-json", str(subs_json), "--subs-offset", str(sec_s)])

    proc = subprocess.run(render_cmd, capture_output=True, text=True, check=True, timeout=300)
    plan["render_result"] = json.loads(proc.stdout or "{}")

    if auto_queue:
        qpath = BASE_DIR / "queue.json"
        items = json.loads(qpath.read_text()) if qpath.exists() else []
        vid_match = re.search(r"(?:v=|youtu\.be/|shorts/)([A-Za-z0-9_-]{11})", video_url)
        vid_id = vid_match.group(1) if vid_match else ""
        entry = {
            "id": f"{slug}_{stamp}",
            "status": "pending",
            "scheduled_date": "",
            "video_path": str(out_mp4.resolve()),
            "target_platforms": ["youtube", "instagram"],
            "youtube_title": f"{hook1.title()} ({creator}) #shorts",
            "youtube_description": f"Clip sourced from {creator}'s official channel.\n{video_url}\n#gaming #shorts",
            "instagram_caption": f"{hook1.title()} via {creator}! Save & share with your duo. #gaming #reels",
            "creator": creator,
            "topic": plan["topic"],
            "sourcing_type": "official_feed",
            "source_video_id": vid_id,
            "start_sec": clip_start,
            "end_sec": clip_start + int(round(clip_dur)),
            "duration_sec": plan["render_result"].get("final_duration_sec", clip_dur),
            "hook1": hook1,
            "thumbnail_path": str(thumb_jpg) if thumb_jpg.exists() else "",
        }
        items.append(entry)
        qpath.write_text(json.dumps(items, indent=2) + "\n")
        plan["queued_id"] = entry["id"]

    return plan


def main() -> int:
    ap = argparse.ArgumentParser(description="ClipForge End-to-End Scout -> Highlight -> Render -> Queue Pipeline")
    ap.add_argument("--url", default="", help="Optional specific official creator VOD/video URL")
    ap.add_argument("--creator", default="", help="Creator name / crop profile key")
    ap.add_argument("--topic", default="", help="Game or topic label")
    ap.add_argument("--dur", type=float, default=0.0, help="Target clip length override (sec)")
    ap.add_argument("--render", action="store_true", help="Download trimmed window + render 1080x1920 MP4 & thumbnail")
    ap.add_argument("--queue", action="store_true", help="Also append rendered clip to queue.json (implies --render)")
    ap.add_argument("--no-trim-dead-air", action="store_true", help="Disable FFmpeg dead-air jump cuts")
    ap.add_argument("--platform-preset", choices=["universal", "youtube", "instagram"], default="universal")
    args = ap.parse_args()

    execute = bool(args.render or args.queue)
    res = run_pipeline(
        video_url=args.url,
        creator=args.creator,
        topic=args.topic,
        target_dur=args.dur,
        execute_render=execute,
        auto_queue=args.queue,
        trim_dead_air=not args.no_trim_dead_air,
        platform_preset=args.platform_preset,
    )
    print(json.dumps(res, indent=2))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
