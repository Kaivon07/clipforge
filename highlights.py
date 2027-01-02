#!/usr/bin/env python3
"""
Multi-Signal Highlight Detection Fusion & Analytics Breakdown Helpers.

Combines up to 4 independent retention signals without running heavy local ML:
  1. YouTube "Most Replayed" heatmap spikes (crowd replay curve)
  2. Live-chat replay burst velocity + hype emote density (.live_chat.json)
  3. Transcript setup->payoff retention scoring (.en.json3)
  4. Local FFmpeg audio RMS reaction spikes (optional local media)
"""

from __future__ import annotations

import json
import re
import statistics
from collections import defaultdict
from pathlib import Path
from typing import Callable

_URL_RE = re.compile(r"(?i)(?:https?://\S+|www\.\S+)")
CHAT_REACTION_RE = re.compile(
    r"(?i:\b(?:kekw|omegalul|lulw|pog|poggers|pogchamp|clip|clipped|insane|clutch|no way|omg|wtf|holy|cooked|crazy|gg|w{2,}|l{2,})\b)"
    r"|(?-i:\bW\b)"
)
_REACTION_TAG_RE = re.compile(r"^\[(laughter|applause|cheering|crowd cheering|gasp|screaming)\]$", re.I)
CHAT_LAG_SEC = 8
CHAT_NOISE_RE = re.compile(
    r"\b(giveaway|raffle|enter to win|type !|use code|drop your|discord\.gg|subscribe)\b",
    re.I,
)


def parse_json3_words(subs_raw: str) -> list[tuple[float, str]]:
    """Parse yt-dlp json3 subtitles into word tokens with proportional timing across each cue span."""
    data = json.loads(subs_raw or "{}")
    events = data.get("events", [])
    raw_cues: list[tuple[float, float, list[str]]] = []
    for ev_idx, ev in enumerate(events):
        t0, segs = ev.get("tStartMs"), ev.get("segs")
        if t0 is None or not segs:
            continue
        ev_dur = float(ev.get("dDurationMs") or 0.0)
        next_ev_t0 = None
        for nxt in events[ev_idx + 1 :]:
            if nxt.get("tStartMs") is not None:
                next_ev_t0 = float(nxt["tStartMs"])
                break
        ev_end = (t0 + ev_dur) if ev_dur > 0 else (next_ev_t0 if next_ev_t0 and next_ev_t0 > t0 else t0 + 3000.0)
        for s_idx, seg in enumerate(segs):
            txt = seg.get("utf8", "").replace("\n", " ").strip()
            if not txt:
                continue
            if txt.startswith("[") and txt.endswith("]"):
                if not _REACTION_TAG_RE.match(txt):
                    continue
                txt = txt.lower()
            seg_s = float(t0 + (seg.get("tOffsetMs") or 0))
            nxt_off = None
            for ns in segs[s_idx + 1 :]:
                if ns.get("tOffsetMs") is not None:
                    nxt_off = float(t0 + ns["tOffsetMs"])
                    break
            seg_e = nxt_off if (nxt_off is not None and nxt_off > seg_s) else ev_end
            parts = [p for p in txt.split() if p]
            if parts:
                raw_cues.append((seg_s / 1000.0, max(seg_s + 200.0, seg_e) / 1000.0, parts))

    words: list[tuple[float, str]] = []
    for seg_s_sec, seg_e_sec, parts in raw_cues:
        span = min(max(0.2 * len(parts), seg_e_sec - seg_s_sec), 0.42 * len(parts))
        step = span / len(parts)
        for idx, part in enumerate(parts):
            words.append((round(seg_s_sec + idx * step, 3), part))
    return words


def _overlaps_used(start_s: float, end_s: float, used_segments: list[list[float]] | None) -> bool:
    for seg in used_segments or []:
        if len(seg) >= 2 and max(start_s, float(seg[0])) < min(end_s, float(seg[1])):
            return True
    return False


def extract_heatmap_peaks(
    heatmap: list[dict] | None,
    used_segments: list[list[float]] | None = None,
    window_sec: float = 20.0,
    video_duration_sec: float | None = None,
) -> list[dict]:
    """Rank YouTube 'Most Replayed' heatmap segments into target clip windows, filtering t=0 intro spikes on long videos."""
    if not heatmap:
        return []
    win = max(10.0, float(window_sec))
    max_end = max(
        [float(e.get("end_time") or e.get("start_time") or 0.0) for e in heatmap] or [0.0]
    )
    total_dur = max(float(video_duration_sec or 0.0), max_end)
    skip_intro_sec = 10.0 if total_dur > 60.0 else 0.0
    scored: list[dict] = []
    for entry in heatmap:
        val = float(entry.get("value") or 0.0)
        if val < 0.25:
            continue
        seg_s = float(entry.get("start_time") or 0.0)
        seg_e = float(entry.get("end_time") or (seg_s + 5.0))
        if skip_intro_sec > 0.0 and seg_s < skip_intro_sec:
            # Skip opening/intro replay bumps that artificially peak at t=0 on long videos
            continue
        mid = (seg_s + seg_e) / 2.0
        # Center clip window slightly earlier so viewer gets setup before peak
        clip_s = max(0.0, round(mid - win * 0.6, 2))
        clip_e = round(clip_s + win, 2)
        if total_dur > 0.0:
            clip_e = min(round(total_dur, 2), clip_e)
        if (clip_e - clip_s) < 8.0:
            continue
        if _overlaps_used(clip_s, clip_e, used_segments):
            continue
        scored.append({
            "start_sec": clip_s,
            "end_sec": clip_e,
            "duration_sec": round(clip_e - clip_s, 1),
            "replay_value": round(val, 3),
            "score": round(min(100.0, val * 100.0), 1),
        })

    scored.sort(key=lambda x: x["score"], reverse=True)
    top: list[dict] = []
    for cand in scored:
        if all(abs(cand["start_sec"] - p["start_sec"]) >= 20 for p in top):
            top.append(cand)
        if len(top) >= 8:
            break
    return top


def score_live_chat_bursts(
    raw_chat_text: str,
    used_segments: list[list[float]] | None = None,
    window_sec: float = 20.0,
) -> list[dict]:
    """Detect audience chat velocity bursts + reaction emotes in .live_chat.json NDJSON."""
    if not raw_chat_text or not raw_chat_text.strip():
        return []

    bins: dict[int, int] = defaultdict(int)
    emote_bins: dict[int, int] = defaultdict(int)
    noise_bins: dict[int, int] = defaultdict(int)
    author_msg_counts: dict[tuple[int, str], int] = defaultdict(int)
    author_emote_counts: dict[tuple[int, str], int] = defaultdict(int)
    anon_emote_sec: dict[int, int] = defaultdict(int)
    max_sec = 0

    for line in raw_chat_text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        action = obj.get("replayChatItemAction") or {}
        offset_ms = action.get("videoOffsetTimeMsec")
        if offset_ms is None:
            continue
        try:
            sec = max(0, int(int(offset_ms) // 1000))
        except Exception:
            continue
        max_sec = max(max_sec, sec)

        msg_text = ""
        author_id = ""
        for sub in action.get("actions") or []:
            renderer = ((sub.get("addChatItemAction") or {}).get("item") or {}).get("liveChatTextMessageRenderer") or {}
            if not author_id:
                author_id = str(
                    renderer.get("authorExternalChannelId")
                    or ((renderer.get("authorName") or {}).get("simpleText"))
                    or ""
                ).strip()
            runs = (renderer.get("message") or {}).get("runs") or []
            if runs:
                parts_msg = []
                for r in runs:
                    shortcuts = (r.get("emoji") or {}).get("shortcuts") or []
                    em = str(shortcuts[0]) if shortcuts else ""
                    parts_msg.append(str(r.get("text") or em))
                msg_text = " ".join(parts_msg)
                break
        # Cap per-author message velocity inside a 10s bucket so one spammer can't manufacture a 100 velocity peak.
        if author_id:
            mk = (sec // 10, author_id)
            if author_msg_counts[mk] >= 2:
                continue
            author_msg_counts[mk] += 1
        bins[sec] += 1
        if msg_text:
            clean_msg = _URL_RE.sub(" ", msg_text)
            if CHAT_NOISE_RE.search(clean_msg):
                noise_bins[sec] += 1
            elif CHAT_REACTION_RE.search(clean_msg):
                hits = min(2, len(CHAT_REACTION_RE.findall(clean_msg)))
                if author_id:
                    ak = (sec // 10, author_id)
                    rem = max(0, 3 - author_emote_counts[ak])
                    take = min(hits, rem)
                    author_emote_counts[ak] += take
                    emote_bins[sec] += take
                else:
                    rem = max(0, 2 - anon_emote_sec[sec])
                    take = min(hits, rem)
                    anon_emote_sec[sec] += take
                    emote_bins[sec] += take

    if max_sec < 10 or not bins:
        return []

    # Baseline uses all seconds blended softly with floor 0.25 msg/s so quiet chats still catch real 5x bursts.
    total_msgs = sum(bins.values())
    all_sec_rate = float(total_msgs) / float(max(1, max_sec))
    non_zero = [c for c in bins.values() if c > 0]
    nz_med = statistics.median(non_zero) if non_zero else 1.0
    med_rate = max(0.25, min(float(nz_med), all_sec_rate * 2.0 + 0.25)) if total_msgs else 0.5

    w_len = max(8, int(round(window_sec)))
    scored: list[dict] = []
    for s in range(0, max(1, max_sec - w_len + 1), 5):
        # Shift window earlier first (chat lags live events by ~8s) THEN check used_segments!
        clip_s = max(0, s - CHAT_LAG_SEC)
        if _overlaps_used(float(clip_s), float(clip_s + w_len), used_segments):
            continue
        msg_count = sum(bins.get(t, 0) for t in range(s, s + w_len))
        if msg_count < 5:
            continue
        noise_hits = sum(noise_bins.get(t, 0) for t in range(s, s + w_len))
        if noise_hits >= max(3, int(msg_count * 0.25)):
            continue
        react_hits = sum(emote_bins.get(t, 0) for t in range(s, s + w_len))
        rate = msg_count / float(w_len)
        vel_ratio = round(rate / med_rate, 2)
        if vel_ratio < 1.6 and react_hits < 3:
            continue
        score = round(min(100.0, vel_ratio * 20.0 + react_hits * 4.5 + min(18.0, msg_count * 0.4)), 1)
        scored.append({
            "start_sec": clip_s,
            "end_sec": clip_s + w_len,
            "duration_sec": float(w_len),
            "msg_count": msg_count,
            "reaction_hits": react_hits,
            "velocity_ratio": vel_ratio,
            "score": score,
        })

    scored.sort(key=lambda x: x["score"], reverse=True)
    top: list[dict] = []
    for cand in scored:
        if all(abs(cand["start_sec"] - p["start_sec"]) >= 20 for p in top):
            top.append(cand)
        if len(top) >= 8:
            break
    return top


def _calibrate_signal_scores(items: list[dict]) -> list[tuple[dict, float, float]]:
    """Return (item, raw_score, norm_score) with tie-aware percentile blending when 2+ peaks exist."""
    if not items:
        return []
    raws = [float(it.get("score") or 0.0) for it in items]
    if len(items) == 1:
        return [(items[0], raws[0], raws[0])]
    # Average ranks for ties and lighter percentile weight (0.15) so 100 vs 99 isn't crushed to 100 vs 64.4.
    order = sorted(range(len(items)), key=lambda i: raws[i])
    ranks = [0.0] * len(items)
    denom = float(len(items) - 1)
    pos = 0
    while pos < len(order):
        end = pos
        while end + 1 < len(order) and raws[order[end + 1]] == raws[order[pos]]:
            end += 1
        avg_pos = (pos + end) / 2.0
        for k in range(pos, end + 1):
            ranks[order[k]] = (avg_pos / denom) * 100.0
        pos = end + 1
    out: list[tuple[dict, float, float]] = []
    for idx, it in enumerate(items):
        raw = raws[idx]
        norm = round(0.85 * raw + 0.15 * ranks[idx], 1)
        out.append((it, raw, norm))
    return out


def fuse_highlight_signals(
    heatmap_peaks: list[dict] | None = None,
    chat_peaks: list[dict] | None = None,
    transcript_peaks: list[dict] | None = None,
    audio_peaks: list[dict] | None = None,
    window_sec: float = 20.0,
) -> list[dict]:
    """Cluster nearby signal peaks using percentile-calibrated scores and boost 2+ signal agreement."""
    pool: list[tuple[str, dict, float, float]] = []
    for sig_name, arr in (
        ("heatmap", heatmap_peaks),
        ("live_chat", chat_peaks),
        ("transcript", transcript_peaks),
        ("audio", audio_peaks),
    ):
        for item, raw_s, norm_s in _calibrate_signal_scores(arr or []):
            pool.append((sig_name, item, raw_s, norm_s))

    if not pool:
        return []

    # Sort best normalized individual candidates first, then cluster by real temporal overlap (not loose +-12s start gap)
    pool.sort(key=lambda tup: (tup[3], tup[2]), reverse=True)
    clusters: list[dict] = []

    for sig_name, cand, raw_score, norm_score in pool:
        cs = round(max(0.0, float(cand.get("start_sec") or 0.0)), 2)
        ce = round(max(cs + 1.0, float(cand.get("end_sec") or (cs + float(window_sec)))), 2)
        placed = False
        for cl in clusters:
            ov = max(0.0, min(ce, cl["end_sec"]) - max(cs, cl["start_sec"]))
            min_dur = max(1.0, min(ce - cs, cl["end_sec"] - cl["start_sec"]))
            if (ov >= min(0.35 * min_dur, 8.0)) or abs(cs - cl["start_sec"]) <= 6.0:
                is_new_sig = sig_name not in cl["signals_matched"]
                if is_new_sig:
                    cl["signals_matched"].append(sig_name)
                    cl["raw_scores"][sig_name] = round(raw_score, 1)
                    cl["normalized_scores"][sig_name] = round(norm_score, 1)
                if sig_name == "transcript" and cand.get("snippet"):
                    # Never let a weaker duplicate transcript window overwrite a stronger one.
                    prev_tr_raw = cl.get("_best_tr_raw", -1.0)
                    if is_new_sig or raw_score > prev_tr_raw:
                        cl["_best_tr_raw"] = raw_score
                        cl["snippet"] = cand["snippet"]
                        if cand.get("context_snippet"):
                            cl["context_snippet"] = cand["context_snippet"]
                        for _tk in ("opening_hook_score", "payoff_score", "boundary_clean"):
                            if cand.get(_tk) is not None:
                                cl[_tk] = cand[_tk]
                        # Never slide off a stronger crowd-replay heatmap window onto a weaker transcript window.
                        if "heatmap" not in cl["signals_matched"] or raw_score >= float(cl.get("_best_hm_raw") or -1.0):
                            cl["start_sec"] = cs
                            cl["end_sec"] = ce
                            cl["duration_sec"] = round(float(ce - cs), 1)
                elif sig_name == "heatmap":
                    prev_hm_raw = float(cl.get("_best_hm_raw") or -1.0)
                    if is_new_sig or raw_score > prev_hm_raw:
                        cl["_best_hm_raw"] = raw_score
                        if "transcript" not in cl["signals_matched"] or raw_score > float(cl.get("_best_tr_raw") or -1.0):
                            cl["start_sec"] = cs
                            cl["end_sec"] = ce
                            cl["duration_sec"] = round(float(ce - cs), 1)
                placed = True
                break
        if not placed:
            item_cl = {
                "start_sec": cs,
                "end_sec": ce,
                "duration_sec": round(float(ce - cs), 1),
                "signals_matched": [sig_name],
                "raw_scores": {sig_name: round(raw_score, 1)},
                "normalized_scores": {sig_name: round(norm_score, 1)},
                "snippet": cand.get("snippet", ""),
            }
            if cand.get("context_snippet"):
                item_cl["context_snippet"] = cand["context_snippet"]
            if sig_name == "transcript":
                item_cl["_best_tr_raw"] = raw_score
                for _tk in ("opening_hook_score", "payoff_score", "boundary_clean"):
                    if cand.get(_tk) is not None:
                        item_cl[_tk] = cand[_tk]
            elif sig_name == "heatmap":
                item_cl["_best_hm_raw"] = raw_score
            clusters.append(item_cl)

    for cl in clusters:
        cl.pop("_best_tr_raw", None)
        cl.pop("_best_hm_raw", None)
        vals = sorted(cl["normalized_scores"].values(), reverse=True)
        strongest = vals[0]
        # Monotonic fusion: corroborating signals only add confidence bonus and never lower `strongest`.
        if len(vals) > 1:
            support_avg = sum(vals[1:]) / len(vals[1:])
            agreement_bonus = min(18.0, (len(vals) - 1) * 9.0 * (0.4 + 0.6 * (max(0.0, min(100.0, support_avg)) / 100.0)))
        else:
            agreement_bonus = 0.0
        cl["signal_agreement_count"] = len(cl["signals_matched"])
        cl["score"] = round(min(100.0, strongest + agreement_bonus), 1)

    clusters.sort(key=lambda x: (x["score"], x["signal_agreement_count"], max(x["normalized_scores"].values())), reverse=True)
    return clusters[:12]


def classify_hook_style(hook1: str, fallback_title: str = "") -> str:
    """Classify a clip's opening hook into the analytics hook-style bucket."""
    h1 = (hook1 or "").strip()
    if not h1:
        return "no_hook_text"
    if "?" in h1:
        return "question_hook"
    if re.search(r"\d", h1):
        return "number_or_stat_hook"
    if "!" in h1 or any(len(tok) >= 3 and tok.isupper() and tok.isalpha() for tok in h1.split()):
        return "exclamation_or_caps_hook"
    return "statement_hook"


def compute_extra_analytics(matched_clips: list[dict], topic_field: str = "topic") -> dict:
    """Compare hook styles, games/topics, and YouTube vs Instagram split lift."""
    hook_groups: dict[str, list[dict]] = {
        "question_hook": [],
        "number_or_stat_hook": [],
        "exclamation_or_caps_hook": [],
        "statement_hook": [],
        "no_hook_text": [],
    }
    topic_split: dict[str, list[dict]] = defaultdict(list)

    yt_wins = 0
    ig_wins = 0
    both_measured = 0

    for m in matched_clips:
        h1 = (m.get("hook1") or "").strip()
        yt_t = (m.get("yt_title") or "").strip()
        hook_groups[classify_hook_style(h1, yt_t)].append(m)

        t_name = (m.get(topic_field) or "General").strip() or "General"
        topic_split[t_name].append(m)

        yv_raw = m.get("yt_views")
        iv = m.get("ig_views")
        if yv_raw is not None and iv is not None:
            yv = yv_raw
            both_measured += 1
            if iv > yv:
                ig_wins += 1
            elif yv > iv:
                yt_wins += 1

    def _agg_rows(rows: list[dict]) -> dict:
        if not rows:
            return {"clips": 0, "avg_yt_views": None, "avg_ig_views": None, "avg_yt_retention_pct": None, "avg_composite_score": None}
        rets = [r["yt_avg_view_pct"] for r in rows if r.get("yt_avg_view_pct") is not None]
        igs = [r["ig_views"] for r in rows if r.get("ig_views") is not None]
        yts = [r["yt_views"] for r in rows if r.get("yt_views") is not None]
        return {
            "clips": len(rows),
            "avg_yt_views": round(sum(yts) / len(yts), 1) if yts else None,
            "avg_ig_views": round(sum(igs) / len(igs), 1) if igs else None,
            "avg_yt_retention_pct": round(sum(rets) / len(rets), 1) if rets else None,
            "avg_composite_score": round(sum(r["composite_score"] for r in rows) / len(rows), 1),
        }

    hook_style_performance = {k: _agg_rows(v) for k, v in hook_groups.items()}

    game_comparison = []
    for t_name, rows in topic_split.items():
        stats = _agg_rows(rows)
        game_comparison.append({
            topic_field: t_name,
            **stats,
            "total_saves_plus_shares": sum(r.get("total_saves_plus_shares") or 0 for r in rows),
            "winning_platform": "not_comparable_cross_platform",
        })
    game_comparison.sort(key=lambda x: (x["avg_composite_score"] or 0.0, x["total_saves_plus_shares"]), reverse=True)

    platform_split = {
        "both_platforms_measured_clips": both_measured,
        "comparison_basis": "separate_platform_metrics_not_raw_views",
        "youtube_led_clips": yt_wins,
        "instagram_led_clips": ig_wins,
    }
    return {
        "hook_style_performance": hook_style_performance,
        "platform_split_performance": platform_split,
        "game_or_topic_comparison": game_comparison,
    }


def load_human_feedback(base_dir: Path) -> dict:
    """Summarize human/agent approvals and rejections saved in clip_feedback.json."""
    fb_path = base_dir / "clip_feedback.json"
    if not fb_path.exists():
        return {"total": 0, "approved_count": 0, "rejected_count": 0, "recent_rejection_reasons": []}
    try:
        rows = json.loads(fb_path.read_text(encoding="utf-8"))
    except Exception:
        return {"total": 0, "approved_count": 0, "rejected_count": 0, "recent_rejection_reasons": []}
    approved = [r for r in rows if r.get("verdict") == "approved"]
    rejected = [r for r in rows if r.get("verdict") == "rejected"]
    reasons = [
        f"{r.get('creator') or r.get('stem')}: {r.get('reason')}"
        for r in rejected[-5:]
        if r.get("reason")
    ]
    return {
        "total": len(rows),
        "approved_count": len(approved),
        "rejected_count": len(rejected),
        "recent_rejection_reasons": reasons,
    }
