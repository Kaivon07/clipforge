#!/usr/bin/env python3
"""
ClipForge End-to-End Pipeline Orchestrator (Works in both ClipForge & social_autoposter).

Connects:
  1. Performance-first playbook + dynamic Twitch/YouTube discovery (creators_db.json)
  2. Multi-signal highlight detection (Heatmap + Live Chat + Transcript fusion)
  3. Lightweight trimmed download (--download-sections) & auto crop-profile selection
  4. Vertical 1080x1920 render (--trim-dead-air + cover thumbnail + 9-frame contact sheet & media QA)
  5. Optional queue-add into queue.json with sourcing/permission metadata
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path

PKG_DIR = Path(__file__).resolve().parent


def _resolve_base_dir() -> Path:
    env_dir = os.getenv("CLIPFORGE_BASE_DIR", "").strip()
    if env_dir:
        return Path(env_dir).resolve()
    cur = Path.cwd().resolve()
    if (cur / ".env").exists() or (cur / "creators.json").exists():
        return cur
    return PKG_DIR if (PKG_DIR / "presets").exists() else cur


BASE_DIR = _resolve_base_dir()


def _host_has_media_tools() -> bool:
    has_ytdlp = bool(shutil.which("yt-dlp")) or (importlib.util.find_spec("yt_dlp") is not None)
    return bool(shutil.which("ffmpeg") and shutil.which("ffprobe") and has_ytdlp)


def _should_use_worker(scout_mod) -> tuple[bool, str]:
    """Return (use_docker_worker, container_name) respecting CLIPFORGE_WORKER_MODE."""
    if hasattr(scout_mod, "resolve_worker_mode"):
        mode, container = scout_mod.resolve_worker_mode()
        if mode == "docker" and container:
            return True, container
        return False, ""
    raw_mode = os.getenv("CLIPFORGE_WORKER_MODE", "auto").strip().lower()
    container = (
        os.getenv("CLIPFORGE_DOCKER_CONTAINER", "").strip()
        or os.getenv("CLIPFORGE_WORKER_CONTAINER", "").strip()
        or "clipforge-worker"
    )
    if raw_mode == "local":
        return False, ""
    if raw_mode == "docker":
        return True, container
    return (not _host_has_media_tools() and bool(shutil.which("docker"))), container


def _pick_source_candidate(
    disc_res: dict,
    perf_feedback: dict,
    scout_mod,
    preset: dict | None,
    *,
    allow_unverified: bool = False,
    preferred_creator: str = "",
) -> dict | None:
    """Pick top eligible verified official VOD respecting priority order, core-creator filter, and rotation."""
    playbook = perf_feedback.get("adaptation_playbook") or {}
    eligible = {c.lower() for c in playbook.get("eligible_creators_not_in_last_3", [])}
    priority_list = [c.lower() for c in playbook.get("recommended_creators_priority", [])]
    priority_rank = {name: i for i, name in enumerate(priority_list)}
    core_set = {c.strip().lower() for c in os.getenv("CLIPFORGE_CORE_CREATORS", "").split(",") if c.strip()}
    pref = preferred_creator.strip().lower()
    blocked_creators = {
        str(k).strip().lower()
        for k, v in (((disc_res.get("creator_db") or {}).get("creators")) or {}).items()
        if isinstance(v, dict) and str(v.get("permission_status") or "").strip().lower() == "blocked"
    }
    if not blocked_creators:
        try:
            _db_p = BASE_DIR / "creators_db.json"
            if _db_p.is_file():
                _raw_db = json.loads(_db_p.read_text(encoding="utf-8"))
                blocked_creators = {
                    str(k).strip().lower()
                    for k, v in (_raw_db.get("creators") or {}).items()
                    if isinstance(v, dict) and str(v.get("permission_status") or "").strip().lower() == "blocked"
                }
        except Exception:
            pass

    # Check Twitch Helix viewer-created clips ONLY when allow_unverified=True (never mark third-party clips as official VODs)
    tw_clips = (disc_res.get("twitch") or {}).get("trending_clips") or []
    if allow_unverified and tw_clips and (not preset or preset.get("niche") != "podcast"):
        valid_tw = []
        for cl in tw_clips:
            cr = (cl.get("creator") or "").strip()
            cr_low = cr.lower()
            tw_login = str(cl.get("broadcaster_login") or "").strip().lower()
            tw_bid = str(cl.get("broadcaster_id") or "").strip().lower()
            cl_url = str(cl.get("url") or "").strip()
            if not cl_url:
                continue
            if {cr_low, tw_login, tw_bid} & blocked_creators:
                continue
            if pref and pref not in cr_low:
                continue
            if not pref and core_set and cr_low not in core_set:
                continue
            if not pref and eligible and cr and cr_low not in eligible:
                continue
            valid_tw.append((float(cl.get("views_per_hour") or 0.0), int(cl.get("view_count") or 0), cl))
        if valid_tw:
            valid_tw.sort(key=lambda t: (t[0], t[1]), reverse=True)
            cl = valid_tw[0][2]
            return {
                "platform": "twitch",
                "source_kind": "twitch_clip_third_party",
                "creator": (cl.get("creator") or "").strip() or "TwitchCreator",
                "title": cl.get("title", ""),
                "url": cl.get("url", ""),
                "video_id": cl.get("clip_id") or cl.get("video_id", ""),
                "duration": float(cl.get("duration") or 0.0),
                "twitch_vod_offset": cl.get("vod_offset"),
                "view_count": int(cl.get("view_count") or 0),
                "views_per_hour": float(cl.get("views_per_hour") or 0.0),
                "channel_id": "",
                "is_verified_official": False,
            }

    # Check YouTube discovery candidates first: require verified official channel unless allow_unverified=True
    yt_cands = (disc_res.get("youtube") or {}).get("candidates") or []
    valid_yt = []
    for c in yt_cands:
        if not c.get("is_verified_official") and not (allow_unverified and c.get("is_likely_original_creator")):
            continue
        cr = (c.get("channel") or "").strip()
        cr_low = cr.lower()
        if pref and pref not in cr_low:
            continue
        if not pref and core_set and cr_low not in core_set:
            continue
        if not pref and eligible and cr and cr_low not in eligible:
            continue
        if cr_low in blocked_creators:
            continue
        valid_yt.append((priority_rank.get(cr_low, 999), -float(c.get("view_velocity_per_hr") or 0.0), c))
    if valid_yt:
        valid_yt.sort(key=lambda t: (t[0], t[1]))
        c = valid_yt[0][2]
        cr = (c.get("channel") or "").strip()
        return {
            "platform": "youtube",
            "creator": cr or "DiscoveredCreator",
            "title": c.get("title", ""),
            "url": c.get("url", ""),
            "video_id": c.get("video_id", ""),
            "channel_id": c.get("channel_id", ""),
            "view_count": c.get("view_count", 0),
            "is_verified_official": bool(c.get("is_verified_official")),
        }

    # Fallback: query official channels directly via scout_mod, sorted by recommended_creators_priority
    channels = list((preset or {}).get("official_channels") if preset else getattr(scout_mod, "OFFICIAL_YOUTUBE_CHANNELS", []))
    channels.sort(key=lambda ch: priority_rank.get((ch.get("creator") or "").lower(), 999))
    used_raw, _ = (
        scout_mod.load_used_segments_and_history()
        if hasattr(scout_mod, "load_used_segments_and_history")
        else scout_mod.load_posted_ids_and_history()
    )
    used_vids = set(used_raw.keys()) if isinstance(used_raw, dict) else (used_raw if isinstance(used_raw, set) else set())
    fallback_pick: dict | None = None
    for ch in channels:
        cname = ch.get("creator", "")
        cname_low = cname.lower()
        if pref and pref not in cname_low:
            continue
        if not pref and core_set and cname_low not in core_set:
            continue
        if not pref and eligible and cname_low not in eligible:
            continue
        if cname_low in blocked_creators:
            continue
        feed = (ch.get("feeds") or [""])[0]
        if not feed:
            continue
        data = scout_mod.run_ytdlp_flat(feed, limit=3)
        for e in data.get("entries") or []:
            vid = e.get("id")
            if not vid:
                continue
            cand_row = {
                "platform": "youtube",
                "creator": cname,
                "title": e.get("title", ""),
                "url": e.get("url") or f"https://www.youtube.com/watch?v={vid}",
                "video_id": vid,
                "channel_id": ch.get("channel_id", ""),
                "view_count": e.get("view_count", 0),
                "is_verified_official": bool(ch.get("channel_id") and e.get("channel_id") == ch.get("channel_id")),
            }
            if vid in used_vids:
                if fallback_pick is None:
                    fallback_pick = cand_row
                continue
            return cand_row
    return fallback_pick


_SPONSOR_RE = re.compile(
    r"\b(sponsor(?:ed)?|brought to you by|use code|promo code|discount code|percent off|ag1|athletic greens|betterhelp|squarespace|shopify|nordvpn|expressvpn|mint mobile|hellofresh|function health)\b",
    re.I,
)


def _log_candidate_history(
    *,
    video_id: str,
    creator: str,
    candidates: list[dict],
    rerank_res: dict,
    had_keyframes: bool = False,
) -> None:
    """Append all shortlisted candidates (selected and rejected) to build/candidate_history.jsonl for calibration."""
    if not candidates or not rerank_res.get("reranked"):
        return
    try:
        out_path = BASE_DIR / "build" / "candidate_history.jsonl"
        out_path.parent.mkdir(parents=True, exist_ok=True)
        cs_map = {
            int(c["idx"]): c
            for c in (rerank_res.get("candidate_scores") or [])
            if isinstance(c, dict) and c.get("idx") is not None
        }
        sel_idx = rerank_res.get("selected_idx")
        verdict = rerank_res.get("verdict")
        now_iso = datetime.now().isoformat()
        with out_path.open("a", encoding="utf-8") as f:
            for idx, cand in enumerate(candidates[:5]):
                cs = cs_map.get(idx) or {}
                row = {
                    "timestamp": now_iso,
                    "source_video_id": video_id,
                    "creator": creator,
                    "idx": idx,
                    "start_sec": cand.get("start_sec"),
                    "end_sec": cand.get("end_sec"),
                    "duration_sec": cand.get("duration_sec"),
                    "signals_matched": cand.get("signals_matched") or [],
                    "raw_scores": cand.get("raw_scores") or {},
                    "normalized_scores": cand.get("normalized_scores") or {},
                    "heuristic_score": cand.get("score"),
                    "appeal_score": cs.get("appeal_score", rerank_res.get("appeal_score") if idx == sel_idx else None),
                    "retention_score": cs.get("retention_score", rerank_res.get("retention_score") if idx == sel_idx else None),
                    "sharing_score": cs.get("sharing_score", rerank_res.get("sharing_score") if idx == sel_idx else None),
                    "selected": bool(verdict == "approve" and idx == sel_idx),
                    "verdict": verdict,
                    "had_keyframes": bool(had_keyframes or rerank_res.get("has_visual_evidence")),
                }
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
    except Exception:
        pass


def _looks_like_sponsor(text: str) -> bool:
    return bool(_SPONSOR_RE.search(text or ""))


def _whisper_segments_to_json3(segments: list[dict]) -> dict:
    """Convert Whisper word-timestamped segments into YouTube json3 event format."""
    events: list[dict] = []
    for seg in segments or []:
        words = seg.get("words") or []
        seg_start = float(seg.get("start") or 0.0)
        seg_end = float(seg.get("end") or seg_start)
        if words:
            t0_ms = max(0, int(round(float(words[0].get("start") or seg_start) * 1000)))
            t1_ms = max(t0_ms + 100, int(round(float(words[-1].get("end") or seg_end) * 1000)))
            segs_out = []
            for wi, w in enumerate(words):
                txt = str(w.get("word") or "")
                if not txt:
                    continue
                if wi > 0 and not txt.startswith(" "):
                    txt = " " + txt
                ws_ms = max(t0_ms, int(round(float(w.get("start") or seg_start) * 1000)))
                segs_out.append({"utf8": txt, "tOffsetMs": ws_ms - t0_ms})
            if segs_out:
                events.append({"tStartMs": t0_ms, "dDurationMs": max(100, t1_ms - t0_ms), "segs": segs_out})
        else:
            txt = str(seg.get("text") or "").strip()
            if txt:
                t0_ms = max(0, int(round(seg_start * 1000)))
                t1_ms = max(t0_ms + 100, int(round(seg_end * 1000)))
                events.append({"tStartMs": t0_ms, "dDurationMs": t1_ms - t0_ms, "segs": [{"utf8": txt}]})
    return {"events": events}


def _transcribe_whisper_to_json3(
    media_path: str | Path,
    out_json3: Path,
    *,
    use_worker: bool = False,
    worker_container: str = "",
    model_name: str = "",
    lang_arg: str = "en",
) -> tuple[bool, str]:
    """Optional local openai-whisper fallback (word_timestamps=True, fp16=False) -> json3."""
    if os.getenv("CLIPFORGE_WHISPER_FALLBACK", "auto").strip().lower() in ("0", "false", "no", "off"):
        return False, "disabled"
    model = (model_name or os.getenv("CLIPFORGE_WHISPER_MODEL", "base.en")).strip() or "base.en"
    primary_lang = (lang_arg or "en").split(",")[0].strip().split("-")[0].lower() or "en"
    lang_kw = f"language={primary_lang!r}, " if (not model.endswith(".en") and primary_lang not in ("", "auto")) else ""
    if model.endswith(".en") and primary_lang not in ("", "en", "auto"):
        print(f"[Whisper] Warning: English-only model '{model}' used with language '{primary_lang}'; set CLIPFORGE_WHISPER_MODEL=small or base.", file=sys.stderr)
    try:
        if use_worker and worker_container:
            w_py = (
                "import json, sys\n"
                "try:\n"
                "    import whisper\n"
                "except Exception as e:\n"
                "    print(json.dumps({'ok': False, 'error': str(e)})); sys.exit(0)\n"
                "m = whisper.load_model(sys.argv[2])\n"
                f"r = m.transcribe(sys.argv[1], {lang_kw}word_timestamps=True, fp16=False)\n"
                "print(json.dumps({'ok': True, 'segments': r.get('segments') or []}))\n"
            )
            w_sh = 'if [ -x .venv/bin/python ]; then exec .venv/bin/python -c "$1" "$2" "$3"; else exec python3 -c "$1" "$2" "$3"; fi'
            proc = subprocess.run(
                ["docker", "exec", worker_container, "sh", "-c", w_sh, "_", w_py, str(media_path), model],
                capture_output=True, text=True, timeout=max(120, min(1800, int(os.getenv("CLIPFORGE_WHISPER_TIMEOUT", "600") or "600"))),
            )
            if proc.returncode != 0 or not (proc.stdout or "").strip():
                return False, f"worker whisper failed: {(proc.stderr or '')[-200:]}"
            payload = json.loads(proc.stdout.splitlines()[-1])
            if not payload.get("ok"):
                return False, f"whisper unavailable in worker: {payload.get('error', '')}"
            j3 = _whisper_segments_to_json3(payload.get("segments") or [])
            if not j3.get("events"):
                return False, "empty whisper transcript"
            write_py = "import pathlib, sys; pathlib.Path(sys.argv[1]).write_text(sys.stdin.read(), encoding='utf-8')"
            subprocess.run(
                ["docker", "exec", "-i", worker_container, "python3", "-c", write_py, str(out_json3)],
                input=json.dumps(j3), text=True, check=True, timeout=30,
            )
            return True, f"docker_whisper:{model}"
        import whisper  # type: ignore[import-not-found]
        wm = whisper.load_model(model)
        tr_kw: dict = {"word_timestamps": True, "fp16": False}
        if not model.endswith(".en") and primary_lang not in ("", "auto"):
            tr_kw["language"] = primary_lang
        res = wm.transcribe(str(media_path), **tr_kw)
        j3 = _whisper_segments_to_json3(res.get("segments") or [])
        if not j3.get("events"):
            return False, "empty whisper transcript"
        out_json3.parent.mkdir(parents=True, exist_ok=True)
        out_json3.write_text(json.dumps(j3), encoding="utf-8")
        return True, f"host_whisper:{model}"
    except Exception as exc:
        return False, str(exc)[:200]


_HOOK_FILLER_WORDS = {
    "so", "yeah", "yes", "and", "then", "like", "um", "uh", "well", "okay", "ok",
    "basically", "actually", "literally", "right", "now", "hey", "yo", "oh",
}


def _suggest_hook1(snippet: str, title: str) -> str:
    src = (snippet or title or "WATCH THIS MOMENT").strip()
    tokens = [tok.strip(".,;:()[]{}\"'`—–-") for tok in src.split()]
    tokens = [t for t in tokens if t and not (t.startswith("[") and t.endswith("]"))]
    while len(tokens) > 3 and tokens[0].lower().strip("?!'") in _HOOK_FILLER_WORDS:
        tokens.pop(0)
    if not tokens:
        return "WATCH THIS MOMENT"
    picked = " ".join(tokens[:6])
    hook = picked.upper() if picked.isascii() else picked
    return hook[:42].strip() or "WATCH THIS MOMENT"


def run_pipeline(
    *,
    video_url: str = "",
    creator: str = "",
    topic: str = "",
    target_dur: float = 0.0,
    start_sec_override: float = -1.0,
    execute_render: bool = False,
    auto_queue: bool = False,
    trim_dead_air: bool = False,
    platform_preset: str = "universal",
    sub_lang: str = "",
    allow_unverified: bool = False,
    allow_fallback: bool = False,
    skip_rerank: bool = False,
    rerank_decision: str | dict | None = None,
    probe_multimodal: bool | None = None,
    context_card: str = "",
    voiceover_text: str = "",
    voiceover_audio: str = "",
    voice: str = "",
) -> dict:
    import discovery
    import highlights
    import reranker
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
    chosen_dur = round(sum(nums) / len(nums), 1) if nums else (float(target_dur) if target_dur > 0 else 20.0)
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

    picked_verified = False
    picked_cand: dict | None = None
    if not video_url:
        cand = _pick_source_candidate(
            disc_res, perf, scout_trends, preset,
            allow_unverified=allow_unverified,
            preferred_creator=creator,
        )
        if not cand:
            msg = (
                f"No eligible verified creator VOD found for '{creator}'."
                if creator
                else "No eligible verified creator VOD discovered (pass --allow-unverified to include new channels)."
            )
            return {"ok": False, "error": msg}
        picked_cand = cand
        video_url = cand["url"]
        creator = creator or cand["creator"]
        title_hint = cand["title"]
        picked_verified = bool(cand.get("is_verified_official", False))
    else:
        title_hint = ""

    lang_arg = (sub_lang or os.getenv("CLIPFORGE_SUB_LANGS", "en")).strip() or "en"
    if picked_cand and picked_cand.get("platform") == "twitch":
        tw_dur = max(10.0, min(48.0, float(picked_cand.get("duration") or chosen_dur)))
        tw_vph = float(picked_cand.get("views_per_hour") or 0.0)
        ms = {
            "channel": creator,
            "channel_id": "",
            "title": title_hint,
            "video_id": picked_cand.get("video_id", ""),
            "signals_available": ["twitch_vph"],
            "fused_highlights": [{
                "start_sec": 0.0,
                "end_sec": round(tw_dur, 1),
                "duration_sec": round(tw_dur, 1),
                "signals_matched": ["twitch_vph"],
                "raw_scores": {"twitch_vph": round(tw_vph, 1)},
                "normalized_scores": {"twitch_vph": round(min(100.0, 55.0 + tw_vph / 20.0), 1)},
                "score": round(min(99.0, 55.0 + tw_vph / 20.0), 1),
                "snippet": title_hint,
            }],
        }
    elif has_preset:
        ms = scout_trends.find_multi_signal_highlights(video_url, used_segments, preset=preset, window_sec=chosen_dur, sub_lang=lang_arg)
    else:
        ms = scout_trends.find_multi_signal_highlights(video_url, window_sec=chosen_dur, sub_lang=lang_arg)
    if ms.get("error"):
        return {
            "ok": False,
            "error": ms["error"],
            "video_url": video_url,
            "creator": creator or ms.get("channel") or "",
        }

    if not picked_verified:
        ms_cid = str(ms.get("channel_id") or "").strip()
        db_now = discovery.load_creator_db(BASE_DIR, seed_channels=channels)
        if ms_cid and ms_cid in discovery._verified_official_ids(db_now):
            picked_verified = True
        elif not allow_unverified:
            return {
                "ok": False,
                "error": f"Manual URL channel '{ms.get('channel') or ms_cid or 'unknown'}' is not in verified allowlist (pass --allow-unverified to override).",
                "video_url": video_url,
            }

    creator = creator or ms.get("channel") or "Creator"
    title_hint = ms.get("title") or title_hint
    top_hls = ms.get("fused_highlights") or []
    if not top_hls:
        if not allow_fallback:
            return {
                "ok": False,
                "error": "No reliable highlight signal detected across heatmap, chat, transcript, or audio.",
                "video_url": video_url,
                "creator": creator,
            }
        top_hls = [{"start_sec": 30, "end_sec": 30 + int(chosen_dur), "duration_sec": chosen_dur, "signals_matched": ["explicit_fallback"], "score": 0.0, "snippet": ""}]

    rejected_notes: list[str] = []
    fb_path = BASE_DIR / "clip_feedback.json"
    if fb_path.exists():
        try:
            fb_rows = json.loads(fb_path.read_text(encoding="utf-8"))
            rejected_notes = [f"{r.get('creator','')}: {r.get('reason','')}" for r in fb_rows if r.get("verdict") == "rejected" and r.get("reason")][-6:]
        except Exception:
            rejected_notes = []

    niche_label = preset.get("niche") if preset else "gaming"
    use_worker, worker_container = _should_use_worker(scout_trends)
    skip_probe_env = os.getenv("CLIPFORGE_SKIP_MULTIMODAL_PROBE", "").strip().lower() in ("1", "true", "yes")
    do_probe = (execute_render if probe_multimodal is None else bool(probe_multimodal)) and not skip_probe_env
    probe_ctx = None
    probe_frames: dict[int, list[str]] = {}
    probe_attempted = False
    c_probe_dir = ""
    if do_probe and not skip_rerank and not rerank_decision and top_hls:
        probe_attempted = True
        try:
            probe_ctx = tempfile.TemporaryDirectory(prefix="cf_probe_")
            probe_root = Path(probe_ctx.name)
            safe_url = scout_trends.validate_media_url(video_url)
            if use_worker and worker_container:
                c_probe_dir = f"/tmp/cf_probe_{os.getpid()}_{int(datetime.now().timestamp())}"
                subprocess.run(["docker", "exec", worker_container, "mkdir", "-p", c_probe_dir], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True, timeout=20)
                for idx, cand in enumerate(top_hls[:3]):
                    cs = max(0, int(float(cand.get("start_sec") or 0)))
                    ce = max(cs + 8, int(round(float(cand.get("end_sec") or (cs + chosen_dur)))))
                    c_out_tpl = f"{c_probe_dir}/cand_{idx}.%(ext)s"
                    try:
                        subprocess.run(
                            [
                                "docker", "exec", worker_container,
                                "env", "PATH=/root/.deno/bin:/usr/local/bin:/usr/bin:/bin", "PYTHONPATH=/tmp/ytpkg",
                                "sh", "-c",
                                'if command -v yt-dlp >/dev/null 2>&1; then exec yt-dlp "$@"; '
                                'elif [ -x .venv/bin/yt-dlp ]; then exec .venv/bin/yt-dlp "$@"; '
                                'else exec python3 -m yt_dlp "$@"; fi',
                                "--",
                                "--no-playlist",
                                "--download-sections", f"*{cs}-{ce}",
                                "-f", "b[height<=360][ext=mp4]/worst[ext=mp4]/b",
                                "--merge-output-format", "mp4",
                                "-o", c_out_tpl,
                                "--",
                                safe_url,
                            ],
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            check=True,
                            timeout=60,
                        )
                        c_mp4 = f"{c_probe_dir}/cand_{idx}.mp4"
                        span = max(5.0, float(ce - cs))
                        fdir = probe_root / f"frames_{idx}"
                        fdir.mkdir(parents=True, exist_ok=True)
                        got_imgs: list[str] = []
                        for fi, ts_raw in enumerate((min(0.4, span * 0.05), round(span * 0.65, 2)), 1):
                            ts_sec = round(ts_raw, 2)
                            c_jpg = f"{c_probe_dir}/cand_{idx}_f{fi}.jpg"
                            h_jpg = fdir / f"cand_{idx}_f{fi}.jpg"
                            subprocess.run(
                                [
                                    "docker", "exec", worker_container,
                                    "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                                    "-ss", str(ts_sec), "-i", c_mp4,
                                    "-frames:v", "1", "-q:v", "5", c_jpg,
                                ],
                                stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL,
                                check=False,
                                timeout=25,
                            )
                            cp = subprocess.run(
                                ["docker", "cp", f"{worker_container}:{c_jpg}", str(h_jpg)],
                                stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL,
                                check=False,
                                timeout=20,
                            )
                            if cp.returncode == 0 and h_jpg.is_file() and h_jpg.stat().st_size > 0:
                                got_imgs.append(str(h_jpg))
                        if got_imgs:
                            probe_frames[idx] = got_imgs
                        if hasattr(scout_trends, "find_audio_peaks"):
                            ap_info = (
                                scout_trends.find_audio_peaks(c_mp4, preset=preset, window_sec=chosen_dur)
                                if has_preset
                                else scout_trends.find_audio_peaks(c_mp4, window_sec=chosen_dur)
                            )
                            top_p = (ap_info.get("top_audio_peaks") or [])
                            if top_p:
                                cand["audio_lift_db"] = top_p[0].get("avg_lift_vs_median_db")
                                cand["audio_spike_db"] = top_p[0].get("peak_spike_vs_median_db")
                    except (subprocess.SubprocessError, OSError, ValueError):
                        continue
            else:
                ytdlp_bin = shutil.which("yt-dlp")
                base_cmd = [ytdlp_bin] if ytdlp_bin else [sys.executable, "-m", "yt_dlp"]
                for idx, cand in enumerate(top_hls[:3]):
                    cs = max(0, int(float(cand.get("start_sec") or 0)))
                    ce = max(cs + 8, int(round(float(cand.get("end_sec") or (cs + chosen_dur)))))
                    out_tpl = probe_root / f"cand_{idx}.%(ext)s"
                    try:
                        subprocess.run(
                            [
                                *base_cmd,
                                "--no-playlist",
                                "--download-sections", f"*{cs}-{ce}",
                                "-f", "b[height<=360][ext=mp4]/worst[ext=mp4]/b",
                                "--merge-output-format", "mp4",
                                "-o", str(out_tpl),
                                "--",
                                safe_url,
                            ],
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            check=True,
                            timeout=60,
                        )
                        cand_mp4s = sorted(probe_root.glob(f"cand_{idx}*.mp4"))
                        if not cand_mp4s:
                            continue
                        c_mp4 = cand_mp4s[0]
                        rel_cand = [{**cand, "start_sec": 0.0, "end_sec": max(5.0, float(ce - cs))}]
                        sampled = reranker.sample_candidate_keyframes(
                            c_mp4,
                            rel_cand,
                            max_candidates=1,
                            frames_per_candidate=2,
                            out_dir=probe_root / f"frames_{idx}",
                        )
                        if sampled.get(0):
                            probe_frames[idx] = sampled[0]
                        if hasattr(scout_trends, "find_audio_peaks"):
                            ap_info = (
                                scout_trends.find_audio_peaks(str(c_mp4), preset=preset, window_sec=chosen_dur)
                                if has_preset
                                else scout_trends.find_audio_peaks(str(c_mp4), window_sec=chosen_dur)
                            )
                            top_p = (ap_info.get("top_audio_peaks") or [])
                            if top_p:
                                cand["audio_lift_db"] = top_p[0].get("avg_lift_vs_median_db")
                                cand["audio_spike_db"] = top_p[0].get("peak_spike_vs_median_db")
                    except (subprocess.SubprocessError, OSError, ValueError):
                        continue
        except (subprocess.SubprocessError, OSError, ValueError):
            pass
        finally:
            if c_probe_dir and worker_container:
                try:
                    subprocess.run(["docker", "exec", worker_container, "rm", "-rf", c_probe_dir], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False, timeout=20)
                except Exception:
                    pass

    try:
        if skip_rerank:
            rerank_res = {"reranked": False, "reason": "skipped by --no-rerank", "selected": top_hls[0]}
        elif rerank_decision:
            dec_payload = rerank_decision
            if isinstance(dec_payload, str) and not dec_payload.lstrip().startswith("{"):
                try:
                    dec_path = Path(dec_payload)
                    if dec_path.is_file():
                        dec_payload = dec_path.read_text(encoding="utf-8")
                except OSError:
                    pass
            rerank_res = reranker.apply_external_rerank_decision(dec_payload, top_hls, source="host_agent")
            if not rerank_res.get("reranked") and not allow_fallback:
                return {
                    "ok": False,
                    "error": f"Invalid --rerank-decision: {rerank_res.get('reason')}",
                    "video_url": video_url,
                    "candidates": top_hls,
                }
        else:
            recent_hooks = [str(h.get("hook1") or "").strip() for h in hist[-5:] if h.get("hook1")]
            recent_titles = [str(h.get("youtube_title") or "").strip() for h in hist[-5:] if h.get("youtube_title")]
            rr_kw: dict = {
                "video_title": title_hint,
                "creator": creator,
                "niche": niche_label,
                "rejected_notes": rejected_notes,
                "recent_hooks": recent_hooks,
                "recent_titles": recent_titles,
            }
            if probe_frames:
                rr_kw["candidate_frames"] = probe_frames
            rerank_res = reranker.rerank_highlights(top_hls, **rr_kw)
        saved_probe_paths: dict[int, list[str]] = {}
        if rerank_res.get("needs_agent_rerank") and not allow_fallback and probe_frames:
            pf_dir = BASE_DIR / "clips" / "_verify" / "probe_frames"
            shutil.rmtree(pf_dir, ignore_errors=True)
            pf_dir.mkdir(parents=True, exist_ok=True)
            for pidx, plist in probe_frames.items():
                kept: list[str] = []
                for src_p in plist:
                    sp = Path(src_p)
                    if sp.is_file():
                        dp = pf_dir / sp.name
                        shutil.copy2(sp, dp)
                        kept.append(str(dp))
                if kept:
                    saved_probe_paths[pidx] = kept
    finally:
        if probe_ctx is not None:
            probe_ctx.cleanup()
    if rerank_res.get("needs_agent_rerank") and not allow_fallback:
        out_handoff = {
            "ok": False,
            "needs_agent_rerank": True,
            "status": rerank_res.get("status", "awaiting_agent_rerank"),
            "error": (
                f"{rerank_res.get('reason')} "
                "Evaluate `candidates` using `agent_prompt` with your active AI model (Antigravity/Claude Code/Gemini/Cursor), "
                "then re-run with `--rerank-decision '<json>'` (or `--no-rerank` / `--allow-fallback` to bypass)."
            ),
            "video_url": video_url,
            "creator": creator,
            "agent_prompt": rerank_res.get("agent_prompt", ""),
            "candidates": top_hls,
        }
        if saved_probe_paths:
            out_handoff["candidate_frame_paths"] = saved_probe_paths
        return out_handoff
    _cand_vid_m = re.search(r"(?:v=|youtu\.be/)([A-Za-z0-9_-]{11})", video_url or "")
    _log_candidate_history(
        video_id=str(ms.get("video_id") or (_cand_vid_m.group(1) if _cand_vid_m else "")),
        creator=creator,
        candidates=top_hls,
        rerank_res=rerank_res,
        had_keyframes=bool(probe_frames),
    )
    if rerank_res.get("reranked") and rerank_res.get("verdict") == "reject_all" and not allow_fallback:
        return {
            "ok": False,
            "error": f"Semantic reranker rejected all candidates: {rerank_res.get('reason')}",
            "video_url": video_url,
            "candidates": top_hls,
        }

    best = rerank_res.get("selected") or top_hls[0]
    if start_sec_override >= 0:
        best = {
            **best,
            "start_sec": round(float(start_sec_override), 2),
            "end_sec": round(float(start_sec_override) + float(chosen_dur), 2),
            "duration_sec": float(chosen_dur),
            "signals_matched": list(best.get("signals_matched") or []) + (
                [] if "host_agent_pinned" in (best.get("signals_matched") or []) else ["host_agent_pinned"]
            ),
        }
    clip_start = round(max(0.0, float(best["start_sec"])), 2)
    clip_dur = max(10.0, min(60.0 if start_sec_override >= 0 or "host_agent_pinned" in (best.get("signals_matched") or []) else 50.0, float(best.get("duration_sec") or chosen_dur)))
    hook1 = rerank_res.get("suggested_hook1") or _suggest_hook1(best.get("snippet", ""), title_hint)
    yt_suggested = rerank_res.get("suggested_title") or f"{hook1.title()} ({creator}) #shorts"

    render_script = "render_clip.py" if (PKG_DIR / "render_clip.py").exists() else "daily_render_template.py"
    slug = re.sub(r"[^a-z0-9]+", "_", creator.lower()).strip("_") or "clip"
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_mp4 = BASE_DIR / "clips" / f"{slug}_{stamp}.mp4"
    thumb_jpg = BASE_DIR / "clips" / f"{slug}_{stamp}_thumb.jpg"
    verify_dir = BASE_DIR / "clips" / "_verify" / f"{slug}_{stamp}_frames"

    rerank_summary = {k: v for k, v in rerank_res.items() if k not in ("candidates", "selected")}
    if probe_attempted:
        rerank_summary["multimodal_probe_attempted"] = True
        rerank_summary["multimodal_probe_candidates"] = len(probe_frames)

    plan = {
        "ok": True,
        "mode": "execute" if execute_render else "plan_only",
        "creator": creator,
        "verified_official_source": picked_verified,
        "topic": topic or niche_label,
        "source_url": video_url,
        "source_title": title_hint,
        "sub_lang": lang_arg,
        "signals_available": ms.get("signals_available", []),
        "selected_highlight": best,
        "rerank": rerank_summary,
        "recommended_hook1": hook1,
        "recommended_yt_title": yt_suggested,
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
    sec_s = max(0, int(clip_start) - 10)
    sec_e = int(clip_start) + int(round(clip_dur)) + 10

    video_url = scout_trends.validate_media_url(video_url)
    from urllib.parse import urlparse as _up
    _parsed_vu = _up(video_url)
    _is_yt_watch = (_parsed_vu.hostname or "").lower() in {"youtube.com", "www.youtube.com", "m.youtube.com"} and _parsed_vu.path == "/watch"
    if not _is_yt_watch and hasattr(scout_trends, "resolve_and_verify_media_redirects"):
        video_url = scout_trends.resolve_and_verify_media_redirects(video_url)
    cached_sub_raw = str(ms.get("cached_sub_path") or "").strip()
    cached_sub = Path(cached_sub_raw) if cached_sub_raw else None
    if (cached_sub is None or not cached_sub.is_file()) and hasattr(scout_trends, "_sub_cache_path"):
        vm = re.search(r"(?:v=|youtu\.be/|shorts/)([A-Za-z0-9_-]{11})", video_url)
        if vm:
            cand_cache = scout_trends._sub_cache_path(vm.group(1), lang_arg)
            if cand_cache is not None and cand_cache.is_file():
                cached_sub = cand_cache
    has_cached_sub = bool(cached_sub is not None and cached_sub.is_file() and cached_sub.stat().st_size > 2)
    worker_assets_dir = "/tmp/clipforge_assets"
    worker_subs_json = ""
    subs_offset_val = float(sec_s)
    lang_attempts = (
        scout_trends._expand_sub_lang_attempts(lang_arg)
        if hasattr(scout_trends, "_expand_sub_lang_attempts")
        else (["en-orig", "en"] if lang_arg.strip().lower() == "en" else [lang_arg])
    )
    if use_worker:
        c_raw_base = f"{worker_assets_dir}/src_{slug}_{stamp}"
        try:
            subprocess.run(["docker", "exec", worker_container, "mkdir", "-p", worker_assets_dir], check=True, timeout=30)
            worker_yt_sh = (
                'case ":$PATH:" in *:/root/.deno/bin:*) ;; *) export PATH="/root/.deno/bin:$PATH" ;; esac; '
                'if [ -d /tmp/ytpkg/yt_dlp ]; then PYTHONPATH=/tmp/ytpkg exec python3 -m yt_dlp "$@"; '
                'elif command -v yt-dlp >/dev/null 2>&1; then exec yt-dlp "$@"; '
                'elif [ -x .venv/bin/yt-dlp ]; then exec .venv/bin/yt-dlp "$@"; '
                'else exec python3 -m yt_dlp "$@"; fi'
            )
            subprocess.run(
                [
                    "docker", "exec", worker_container,
                    "sh", "-c", worker_yt_sh, "_",
                    "--no-playlist",
                    "--download-sections", f"*{sec_s}-{sec_e}",
                    "--force-keyframes-at-cuts",
                    "-f", "bv*[height<=1080][ext=mp4]+ba[ext=m4a]/b[height<=1080][ext=mp4]/b",
                    "--merge-output-format", "mp4",
                    "-o", f"{c_raw_base}.%(ext)s",
                    "--",
                    video_url,
                ],
                check=True,
                timeout=240,
            )
            if not has_cached_sub and not ms.get("subtitle_fallback_needed"):
                # Fetch subtitles one track at a time (prefer en-orig before en) so a 429 on 'en' never aborts download.
                for trk in lang_attempts:
                    subprocess.run(
                        [
                            "docker", "exec", worker_container,
                            "sh", "-c", worker_yt_sh, "_",
                            "--no-playlist", "--skip-download",
                            "--write-auto-subs", "--write-subs", "--sub-format", "json3", "--sub-langs", trk,
                            "-o", c_raw_base, "--", video_url,
                        ],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=60,
                    )
                    chk = subprocess.run(
                        ["docker", "exec", worker_container, "python3", "-c", "import glob,json,sys; print(json.dumps(sorted(glob.glob(sys.argv[1]+'.*.json3'))))", c_raw_base],
                        capture_output=True, text=True, timeout=20,
                    )
                    try:
                        found_subs = json.loads(chk.stdout or "[]")
                    except Exception:
                        found_subs = []
                    if found_subs:
                        break
            ls_py = (
                "import glob, json, sys; "
                "base = sys.argv[1]; "
                "print(json.dumps({'mp4s': sorted(glob.glob(base + '*.mp4')), 'subs': sorted(glob.glob(base + '.*.json3'))}))"
            )
            ls_proc = subprocess.run(
                ["docker", "exec", worker_container, "python3", "-c", ls_py, c_raw_base],
                capture_output=True, text=True, check=True, timeout=30,
            )
            found = json.loads(ls_proc.stdout or "{}")
            mp4s = found.get("mp4s") or []
            if not mp4s:
                raise FileNotFoundError(f"Downloaded source MP4 missing inside {worker_container} after yt-dlp --download-sections")
            raw_mp4 = Path(mp4s[0])
            if has_cached_sub and cached_sub is not None:
                c_cached_sub = f"{worker_assets_dir}/{cached_sub.name}"
                subprocess.run(["docker", "cp", str(cached_sub), f"{worker_container}:{c_cached_sub}"], check=True, timeout=30)
                worker_subs_json = c_cached_sub
                subs_json = cached_sub
            else:
                sub_cands = [Path(s) for s in (found.get("subs") or [])]
                if sub_cands and hasattr(scout_trends, "_select_preferred_sub_file"):
                    chosen_sub = scout_trends._select_preferred_sub_file(sub_cands, lang_arg)
                    worker_subs_json = str(chosen_sub) if chosen_sub else str(sub_cands[0])
                elif sub_cands:
                    worker_subs_json = str(sub_cands[0])
                subs_json = Path(worker_subs_json) if worker_subs_json else Path(f"{raw_base}.en.json3")
        except (subprocess.SubprocessError, OSError, FileNotFoundError) as exc:
            return {"ok": False, "error": f"Docker worker yt-dlp download failed: {exc}", "video_url": video_url, "creator": creator}
    else:
        ytdlp_bin = shutil.which("yt-dlp")
        base_cmd = [ytdlp_bin] if ytdlp_bin else [sys.executable, "-m", "yt_dlp"]
        try:
            subprocess.run(
                [
                    *base_cmd,
                    "--no-playlist",
                    "--download-sections", f"*{sec_s}-{sec_e}",
                    "--force-keyframes-at-cuts",
                    "-f", "bv*[height<=1080][ext=mp4]+ba[ext=m4a]/b[height<=1080][ext=mp4]/b",
                    "--merge-output-format", "mp4",
                    "-o", f"{raw_base}.%(ext)s",
                    "--",
                    video_url,
                ],
                check=True,
                timeout=240,
            )
        except (subprocess.SubprocessError, OSError) as exc:
            return {"ok": False, "error": f"yt-dlp download failed: {exc}", "video_url": video_url, "creator": creator}

        if not has_cached_sub and not ms.get("subtitle_fallback_needed"):
            for trk in lang_attempts:
                subprocess.run(
                    [
                        *base_cmd,
                        "--no-playlist", "--skip-download",
                        "--write-auto-subs", "--write-subs", "--sub-format", "json3", "--sub-langs", trk,
                        "-o", str(raw_base), "--", video_url,
                    ],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=60,
                )
                if list(assets_dir.glob(f"src_{slug}_{stamp}.*.json3")):
                    break

        raw_mp4 = Path(f"{raw_base}.mp4")
        if not raw_mp4.exists():
            matches = sorted(assets_dir.glob(f"src_{slug}_{stamp}*.mp4"))
            if not matches:
                raise FileNotFoundError("Downloaded source MP4 missing after yt-dlp --download-sections")
            raw_mp4 = matches[0]
        if has_cached_sub and cached_sub is not None:
            subs_json = cached_sub
        else:
            sub_files = sorted(assets_dir.glob(f"src_{slug}_{stamp}.*.json3"))
            if hasattr(scout_trends, "_select_preferred_sub_file"):
                subs_json = scout_trends._select_preferred_sub_file(sub_files, lang_arg) or Path(f"{raw_base}.en.json3")
            else:
                subs_json = sub_files[0] if sub_files else Path(f"{raw_base}.en.json3")

    # Measure audio RMS peaks inside the padded download; refine start ONLY when a strong peak lies nearby
    if use_worker and not worker_subs_json:
        c_whisper_out = f"{worker_assets_dir}/src_{slug}_{stamp}.whisper.json3"
        w_ok, w_info = _transcribe_whisper_to_json3(
            raw_mp4, Path(c_whisper_out), use_worker=True, worker_container=worker_container, lang_arg=lang_arg
        )
        plan["whisper_fallback"] = w_info
        if w_ok:
            worker_subs_json = c_whisper_out
            subs_json = Path(c_whisper_out)
            subs_offset_val = 0.0  # Whisper transcribes the trimmed MP4 starting at 0.0s, not sec_s
    elif not use_worker and not subs_json.exists():
        w_path = Path(f"{raw_base}.whisper.json3")
        w_ok, w_info = _transcribe_whisper_to_json3(raw_mp4, w_path, use_worker=False, lang_arg=lang_arg)
        plan["whisper_fallback"] = w_info
        if w_ok:
            subs_json = w_path
            subs_offset_val = 0.0  # Whisper transcribes the trimmed MP4 starting at 0.0s, not sec_s

    rel_start = float(clip_start - sec_s)
    try:
        audio_info = scout_trends.find_audio_peaks(str(raw_mp4), preset=preset, window_sec=clip_dur) if has_preset else scout_trends.find_audio_peaks(str(raw_mp4), window_sec=clip_dur)
        top_aud = (audio_info.get("top_audio_peaks") or [])
        if top_aud:
            aud0 = top_aud[0]
            plan["audio_peak_refinement"] = aud0
            cand_rel = float(aud0["start_sec"])
            if (
                os.getenv("CLIPFORGE_AUDIO_SHIFT_START", "").strip().lower() in ("1", "true", "yes")
                and float(aud0.get("score") or 0.0) >= 35.0
                and float(aud0.get("peak_spike_vs_median_db") or 0.0) >= 4.0
                and abs(cand_rel - rel_start) <= 8.0
                and "audio" not in best.get("signals_matched", [])
                and "host_agent_pinned" not in best.get("signals_matched", [])
            ):
                best.setdefault("signals_matched", []).append("audio")
                rel_start = cand_rel
                clip_start = round(sec_s + rel_start, 2)
    except Exception:
        pass
    rel_start = float(clip_start - sec_s)
    if use_worker:
        ff_threads = str(max(1, min(8, int(os.getenv("CLIPFORGE_FFMPEG_THREADS", "1") or "1"))))
        c_render_script = f"/tmp/{render_script}"
        c_crop_profiles = "/tmp/crop_profiles.json"
        c_out_mp4 = f"{worker_assets_dir}/{out_mp4.name}"
        c_thumb_jpg = f"{worker_assets_dir}/{thumb_jpg.name}"
        c_verify_dir = f"/tmp/clipforge_verify/{verify_dir.name}"
        subprocess.run(["docker", "cp", str(PKG_DIR / render_script), f"{worker_container}:{c_render_script}"], check=True, timeout=30)
        if (PKG_DIR / "smart_reframe.py").is_file():
            subprocess.run(["docker", "cp", str(PKG_DIR / "smart_reframe.py"), f"{worker_container}:/tmp/smart_reframe.py"], check=True, timeout=30)
        prof_src = (BASE_DIR / "crop_profiles.json") if (BASE_DIR / "crop_profiles.json").is_file() else (PKG_DIR / "crop_profiles.json")
        has_profiles = prof_src.is_file()
        if has_profiles:
            subprocess.run(["docker", "cp", str(prof_src), f"{worker_container}:{c_crop_profiles}"], check=True, timeout=30)
        subprocess.run(["docker", "exec", worker_container, "mkdir", "-p", worker_assets_dir, c_verify_dir], check=True, timeout=30)
        docker_env_args = ["-e", f"CLIPFORGE_FFMPEG_THREADS={ff_threads}"]
        for _ek in ("CLIPFORGE_FULL_BLEED", "CLIPFORGE_SMART_REFRAME", "CLIPFORGE_X264_PRESET", "CLIPFORGE_MEDIA_QA", "CLIPFORGE_REFRAME_TIMEOUT", "CLIPFORGE_FONTS_DIR", "CLIPFORGE_YUNET_MODEL"):
            _ev = os.getenv(_ek, "").strip()
            if _ev:
                docker_env_args.extend(["-e", f"{_ek}={_ev}"])
        render_cmd = [
            "docker", "exec",
            *docker_env_args,
            worker_container,
            "python3", c_render_script,
            "--src", str(raw_mp4),
            "--start", str(rel_start),
            "--dur", str(clip_dur),
            "--crop-profile", creator,
            "--platform-preset", platform_preset,
            "--hook1", hook1,
            "--out", c_out_mp4,
            "--thumb-out", c_thumb_jpg,
            "--verify-dir", c_verify_dir,
        ]
        if has_profiles:
            render_cmd.extend(["--crop-profiles-file", c_crop_profiles])
        if trim_dead_air:
            render_cmd.append("--trim-dead-air")
        if worker_subs_json:
            render_cmd.extend(["--subs-json", worker_subs_json, "--subs-offset", str(subs_offset_val)])
        if context_card.strip():
            render_cmd.extend(["--context-card", context_card.strip()])
        host_vo_tmp: Path | None = None
        host_src_tmp: Path | None = None
        try:
            # Host-side facecam detection when container worker lacks OpenCV (e.g. supoclip-worker)
            if has_profiles:
                try:
                    import importlib.util as _ilu
                    if _ilu.find_spec("cv2") is not None:
                        import render_clip as _rc
                        prof_cfg = _rc.load_crop_profile(creator, str(prof_src))
                        if prof_cfg.get("mode") == "split_cam":
                            import smart_reframe as _sr
                            host_src_tmp = BASE_DIR / "assets" / f"fcprobe_{slug}_{stamp}.mp4"
                            host_src_tmp.parent.mkdir(parents=True, exist_ok=True)
                            subprocess.run(["docker", "cp", f"{worker_container}:{raw_mp4}", str(host_src_tmp)], check=True, timeout=60)
                            fc = _sr.detect_facecam_box(
                                host_src_tmp, rel_start, clip_dur,
                                cam_w_out=1080, cam_h_out=int(prof_cfg.get("cam_height") or 760),
                            )
                            plan["facecam_detection"] = fc
                            if fc.get("found") and fc.get("cam_crop"):
                                render_cmd.extend(["--mode", "split_cam", "--cam-crop", str(fc["cam_crop"])])
                                if fc.get("cam_height"):
                                    render_cmd.extend(["--cam-height", str(fc["cam_height"])])
                                if fc.get("gameplay_crop"):
                                    render_cmd.extend(["--crop", str(fc["gameplay_crop"])])
                            else:
                                render_cmd.extend(["--mode", "blur_card"])
                except Exception as _fc_exc:
                    plan["facecam_detection"] = {"found": False, "reason": f"host_probe_error:{type(_fc_exc).__name__}"}
            src_vo = Path(voiceover_audio.strip()) if voiceover_audio.strip() else None
            if src_vo is None and voiceover_text.strip():
                import tts as _tts
                host_vo_tmp = (BASE_DIR / "assets" / f"vo_{slug}_{stamp}.wav")
                host_vo_tmp.parent.mkdir(parents=True, exist_ok=True)
                src_vo = _tts.synthesize_voiceover(voiceover_text, host_vo_tmp, voice=voice.strip())
            if src_vo is not None and not src_vo.is_file():
                raise FileNotFoundError(f"--voiceover-audio not found: {src_vo}")
            if src_vo is not None:
                c_vo = f"{worker_assets_dir}/vo_{slug}_{stamp}{src_vo.suffix.lower() or '.wav'}"
                subprocess.run(["docker", "cp", str(src_vo), f"{worker_container}:{c_vo}"], check=True, timeout=30)
                render_cmd.extend(["--voiceover-audio", c_vo])
        finally:
            if host_vo_tmp is not None:
                host_vo_tmp.unlink(missing_ok=True)
            if host_src_tmp is not None:
                host_src_tmp.unlink(missing_ok=True)
        proc = subprocess.run(render_cmd, capture_output=True, text=True, check=True, timeout=max(120, min(1800, int(os.getenv("CLIPFORGE_RENDER_TIMEOUT", "600") or "600"))))
        plan["render_result"] = json.loads(proc.stdout or "{}")
        out_mp4.parent.mkdir(parents=True, exist_ok=True)
        verify_dir.mkdir(parents=True, exist_ok=True)
        subprocess.run(["docker", "cp", f"{worker_container}:{c_out_mp4}", str(out_mp4)], check=True, timeout=60)
        if plan["render_result"].get("thumbnail"):
            subprocess.run(["docker", "cp", f"{worker_container}:{c_thumb_jpg}", str(thumb_jpg)], check=True, timeout=30)
            plan["render_result"]["thumbnail"] = str(thumb_jpg)
        subprocess.run(["docker", "cp", f"{worker_container}:{c_verify_dir}/.", str(verify_dir)], check=True, timeout=30)
        plan["render_result"]["out"] = str(out_mp4)
        plan["render_result"]["verify_frames"] = [
            str(verify_dir / Path(f).name) for f in (plan["render_result"].get("verify_frames") or [])
        ]
        if plan["render_result"].get("contact_sheet"):
            plan["render_result"]["contact_sheet"] = str(verify_dir / Path(plan["render_result"]["contact_sheet"]).name)
    else:
        render_entry = (
            [sys.executable, str(PKG_DIR / "clipforge.py"), "render"]
            if (PKG_DIR / "clipforge.py").exists()
            else [sys.executable, str(PKG_DIR / render_script)]
        )
        render_cmd = [
            *render_entry,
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
            render_cmd.extend(["--subs-json", str(subs_json), "--subs-offset", str(subs_offset_val)])
        if context_card.strip():
            render_cmd.extend(["--context-card", context_card.strip()])
        if voiceover_audio.strip():
            render_cmd.extend(["--voiceover-audio", voiceover_audio.strip()])
        elif voiceover_text.strip():
            render_cmd.extend(["--voiceover-text", voiceover_text.strip()])
            if voice.strip():
                render_cmd.extend(["--voice", voice.strip()])

        proc = subprocess.run(render_cmd, capture_output=True, text=True, check=True, timeout=max(120, min(1800, int(os.getenv("CLIPFORGE_RENDER_TIMEOUT", "600") or "600"))))
        plan["render_result"] = json.loads(proc.stdout or "{}")
    v_frames = plan["render_result"].get("verify_frames") or []
    v_frames = [
        str(verify_dir / Path(f).name)
        if (not Path(f).is_file() and (verify_dir / Path(f).name).is_file())
        else f
        for f in v_frames
    ]
    plan["render_result"]["verify_frames"] = v_frames
    sheet_path = str(plan["render_result"].get("contact_sheet") or "")
    if sheet_path and not Path(sheet_path).is_file() and (verify_dir / Path(sheet_path).name).is_file():
        sheet_path = str(verify_dir / Path(sheet_path).name)
        plan["render_result"]["contact_sheet"] = sheet_path
    qa_inputs = v_frames if len(v_frames) >= 3 else ([sheet_path] if (sheet_path and Path(sheet_path).is_file()) else v_frames)
    if qa_inputs or os.getenv("CLIPFORGE_VISION_MODEL", "").strip():
        plan["vision_qa"] = reranker.check_rendered_keyframes_vision(qa_inputs)

    vqa = plan.get("vision_qa") or {}
    if vqa.get("checked") and vqa.get("qa_pass") is not True:
        fk = str(vqa.get("failure_kind") or "visual_qa_failed")
        plan["ok"] = False
        plan["queue_blocked_by_vision_qa"] = True
        plan["vision_qa_failure_kind"] = fk
        plan["error"] = f"Rendered frames failed Vision QA [{fk}]: {vqa.get('issue', 'visual check failed')}"
        return plan

    mqa = (plan.get("render_result") or {}).get("media_qa")
    if (
        isinstance(mqa, dict)
        and mqa.get("ok") is False
        and os.getenv("CLIPFORGE_SKIP_MEDIA_QA_GATE", "").strip().lower() not in ("1", "true", "yes")
    ):
        plan["ok"] = False
        plan["media_qa_failed"] = True
        if auto_queue:
            plan["queue_blocked_by_media_qa"] = True
        plan["error"] = f"Rendered clip failed automated Media QA: {', '.join(mqa.get('issues') or ['unknown'])}"
        return plan

    if auto_queue:
        import autopost as _ap
        qpath = BASE_DIR / "queue.json"
        vid_match = re.search(r"(?:v=|youtu\.be/|shorts/)([A-Za-z0-9_-]{11})", video_url)
        vid_id = vid_match.group(1) if vid_match else ""
        # Generate post copy BEFORE acquiring the publish lock so slow local LLMs never stall publishing.
        copy_pkg = reranker.generate_post_copy(
            creator=creator,
            niche=niche_label,
            hook1=hook1,
            youtube_title=yt_suggested,
            snippet=str(best.get("snippet") or ""),
            source_url=video_url,
            topic=str(plan.get("topic") or ""),
            channel_verified=bool(plan.get("verified_official_source")),
        )
        plan["copy_provider"] = copy_pkg.get("provider", "deterministic_fallback")
        with _ap.acquire_publish_lock(qpath.parent / ".publish.lock"):
            items = json.loads(qpath.read_text(encoding="utf-8")) if qpath.exists() else []
            clip_end = round(float(clip_start) + float(clip_dur), 2)
            # Guard against duplicate pending queue entries covering the same source segment.
            dup_pending = next(
                (
                    q for q in items
                    if isinstance(q, dict)
                    and q.get("status", "pending") == "pending"
                    and vid_id
                    and str(q.get("source_video_id") or "") == vid_id
                    and max(float(clip_start), float(q.get("start_sec") or 0.0)) < min(clip_end, float(q.get("end_sec") or 0.0))
                ),
                None,
            )
            if dup_pending is not None:
                plan["queued_id"] = dup_pending.get("id")
                plan["duplicate_pending_skipped"] = True
                return plan
            entry = {
                "id": f"{slug}_{stamp}",
                "status": "pending",
                "scheduled_date": "",
                "video_path": str(out_mp4.resolve()),
                "target_platforms": ["youtube"],
                "youtube_title": yt_suggested,
                "youtube_description": copy_pkg["youtube_description"],
                "youtube_tags": copy_pkg["youtube_tags"],
                "instagram_caption": copy_pkg["instagram_caption"],
                "instagram_first_comment": copy_pkg["instagram_first_comment"],
                "ig_caption_style": copy_pkg.get("ig_caption_style", ""),
                "originality_tip": copy_pkg.get("originality_tip", ""),
                "creator": creator,
                "topic": plan["topic"],
                "sourcing_type": "official_feed" if picked_verified else "discovered",
                "channel_verified": picked_verified,
                "permission_verified": False,  # Requires explicit creator approval or campaign_asset sourcing for strict publishing
                "source_video_id": vid_id,
                "start_sec": clip_start,
                "end_sec": round(clip_start + clip_dur, 2),
                "duration_sec": plan["render_result"].get("final_duration_sec", clip_dur),
                "render_mode": plan["render_result"].get("mode", ""),
                "hook1": hook1,
                "hook_style": highlights.classify_hook_style(hook1) if hasattr(highlights, "classify_hook_style") else "",
                "has_voiceover": bool(voiceover_audio.strip() or voiceover_text.strip()),
                "has_context_card": bool(context_card.strip()),
                "signals_matched": list(best.get("signals_matched") or []),
                "appeal_score": rerank_res.get("appeal_score"),
                "retention_score": rerank_res.get("retention_score"),
                "sharing_score": rerank_res.get("sharing_score"),
                "semantic_score": best.get("semantic_score"),
                "paid_product_placement": _looks_like_sponsor(
                    f"{title_hint} {best.get('snippet', '')} {copy_pkg.get('youtube_description', '')}"
                ),
                "thumbnail_path": str(thumb_jpg) if thumb_jpg.exists() else "",
            }
            items.append(entry)
            _ap._atomic_write_json(qpath, items)
            plan["queued_id"] = entry["id"]

    return plan


def _format_pipeline_output(res: dict, *, summary: bool = False, compact: bool = False) -> str:
    """Return a tiny high-signal payload in --summary mode (preserving handoff/error fields)."""
    out = res
    if summary:
        rr = res.get("rerank") or {}
        rd = res.get("render_result") or {}
        vqa = res.get("vision_qa") or {}
        out = {
            "ok": bool(res.get("ok")),
            "mode": res.get("mode", ""),
            "creator": res.get("creator", ""),
            "source_url": res.get("source_url") or res.get("video_url", ""),
            "dur": res.get("target_duration_sec"),
            "hook1": res.get("recommended_hook1", ""),
            "title": res.get("recommended_yt_title", ""),
            "scores": {
                "appeal": rr.get("appeal_score"),
                "retention": rr.get("retention_score"),
                "sharing": rr.get("sharing_score"),
            },
            "copy_provider": res.get("copy_provider", ""),
            "queued_id": res.get("queued_id", ""),
            "contact_sheet": rd.get("contact_sheet", ""),
            "qa_pass": vqa.get("qa_pass") if vqa.get("checked") else None,
            "qa_failure_kind": vqa.get("failure_kind", "") if vqa.get("checked") else "",
        }
        if res.get("needs_agent_rerank"):
            out["needs_agent_rerank"] = True
            out["agent_prompt"] = res.get("agent_prompt", "")
            out["candidates"] = res.get("candidates", [])
        if res.get("error"):
            out["error"] = res["error"]
    if compact:
        return json.dumps(out, separators=(",", ":"), ensure_ascii=False)
    return json.dumps(out, indent=2)


def main() -> int:
    try:
        from dotenv import load_dotenv
        load_dotenv(BASE_DIR / ".env", override=False)
    except Exception:
        pass
    ap = argparse.ArgumentParser(description="ClipForge End-to-End Scout -> Highlight -> Render -> Queue Pipeline")
    ap.add_argument("--url", default="", help="Optional specific official creator VOD/video URL")
    ap.add_argument("--creator", default="", help="Creator name / crop profile key")
    ap.add_argument("--topic", default="", help="Game or topic label")
    ap.add_argument("--dur", type=float, default=0.0, help="Target clip length override (sec)")
    ap.add_argument("--start", type=float, default=-1.0, help="Explicit start_sec override (pin exact segment timestamp)")
    ap.add_argument("--render", action="store_true", help="Download trimmed window + render 1080x1920 MP4 & thumbnail")
    ap.add_argument("--queue", action="store_true", help="Also append rendered clip to queue.json (implies --render)")
    ap.add_argument("--trim-dead-air", action="store_true", help="Opt-in gentle trimming of >=1.4s dead-air silence pockets")
    ap.add_argument("--no-trim-dead-air", action="store_true", help="No-op (dead-air jump cuts are now disabled by default)")
    ap.add_argument("--platform-preset", choices=["universal", "youtube", "instagram"], default="universal")
    ap.add_argument("--sub-lang", default="", help="Subtitle language(s), e.g. en or hi,en")
    ap.add_argument("--allow-unverified", action="store_true", help="Allow newly discovered channels not yet in verified allowlist")
    ap.add_argument("--allow-fallback", action="store_true", help="Allow fallback if no highlight signal meets threshold")
    ap.add_argument("--no-rerank", action="store_true", help="Skip semantic highlight reranking")
    ap.add_argument("--rerank-decision", default="", help="JSON string or path to host AI agent rerank decision")
    ap.add_argument("--probe-multimodal", action="store_true", help="Force sampling preview candidate frames/audio even in plan-only mode")
    ap.add_argument("--context-card", default="", help="Optional 1-line context/commentary badge shown during opening ~4.2s")
    ap.add_argument("--voiceover-text", default="", help="Optional short commentary synthesized locally via Kokoro-82M FP32")
    ap.add_argument("--voiceover-audio", default="", help="Optional local WAV/MP3 voiceover mixed at 0s (ducks source audio)")
    ap.add_argument("--voice", default="", help="Optional Kokoro voice ID (default: af_heart)")
    ap.add_argument("--summary", action="store_true", help="Print concise high-signal summary (preserves errors & agent handoff)")
    ap.add_argument("--compact", action="store_true", help="Emit minified single-line JSON output")
    args = ap.parse_args()

    execute = bool(args.render or args.queue)
    res = run_pipeline(
        video_url=args.url,
        creator=args.creator,
        topic=args.topic,
        target_dur=args.dur,
        start_sec_override=args.start,
        execute_render=execute,
        auto_queue=args.queue,
        trim_dead_air=bool(args.trim_dead_air and not args.no_trim_dead_air),
        platform_preset=args.platform_preset,
        sub_lang=args.sub_lang,
        allow_unverified=args.allow_unverified,
        allow_fallback=args.allow_fallback,
        skip_rerank=args.no_rerank,
        rerank_decision=args.rerank_decision or None,
        probe_multimodal=True if args.probe_multimodal else None,
        context_card=args.context_card,
        voiceover_text=args.voiceover_text,
        voiceover_audio=args.voiceover_audio,
        voice=args.voice,
    )
    print(_format_pipeline_output(res, summary=args.summary, compact=args.compact))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
