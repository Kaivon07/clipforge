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
import ipaddress
import json
import os
import re
import shutil
import socket
import statistics
import subprocess
import sys
import tempfile
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

import requests
from dotenv import load_dotenv

import discovery
import highlights
try:
    import reranker
except Exception:
    reranker = None

def _resolve_base_dir() -> Path:
    env_dir = os.getenv("CLIPFORGE_BASE_DIR", "").strip()
    if env_dir:
        return Path(env_dir).resolve()
    cur = Path.cwd().resolve()
    if (cur / ".env").exists() or (cur / "creators.json").exists():
        return cur
    pkg_dir = Path(__file__).resolve().parent
    return pkg_dir if (pkg_dir / "presets").exists() else cur


BASE_DIR = _resolve_base_dir()
HIST_PATH = BASE_DIR / "post_history.json"
QUEUE_PATH = BASE_DIR / "queue.json"


def _check_public_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address, host: str) -> None:
    mapped = getattr(ip_obj, "ipv4_mapped", None)
    check_ips = [ip_obj] + ([mapped] if mapped is not None else [])
    for ip in check_ips:
        if not ip.is_global:
            raise ValueError(f"Private/local IP media host blocked: {host!r}")


_ALLOWED_MEDIA_HOSTS = {
    "youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be",
    "twitch.tv", "www.twitch.tv", "m.twitch.tv", "clips.twitch.tv",
    "instagram.com", "www.instagram.com",
}


def validate_media_url(url: str) -> str:
    """Restrict media/feed URLs passed to yt-dlp to public https/http official hosts and reject SSRF/redirect/option tricks."""
    s = str(url or "").strip()
    if not s or s.startswith("-") or "\\" in s or any(ord(ch) < 32 for ch in s):
        raise ValueError(f"Invalid media URL: {s!r}")
    p = urlparse(s)
    if p.username is not None or p.password is not None or "@" in (p.netloc or ""):
        raise ValueError(f"URL userinfo/authority confusion blocked: {s!r}")
    host = (p.hostname or "").strip().rstrip(".").lower()
    if p.scheme.lower() not in ("http", "https") or not host:
        raise ValueError(f"Only http/https media URLs are allowed (got {s!r})")
    if (
        host in ("localhost", "localhost.localdomain")
        or host.endswith((".localhost", ".local", ".internal", ".arpa"))
        or "." not in host
    ):
        raise ValueError(f"Private or non-public media host blocked: {host!r}")
    ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address | None = None
    try:
        ip_obj = ipaddress.ip_address(host)
    except ValueError:
        # Catch non-canonical IPv4 literals (127.1, 0x7f.0.0.1, 0177.0.0.1, decimal ints)
        try:
            ip_obj = ipaddress.IPv4Address(socket.inet_aton(host))
        except OSError:
            ip_obj = None
    if ip_obj is not None:
        _check_public_ip(ip_obj, host)
        if os.getenv("CLIPFORGE_ALLOW_ANY_MEDIA_HOST", "").strip().lower() not in ("1", "true", "yes"):
            raise ValueError(f"Raw IP media host blocked (set CLIPFORGE_ALLOW_ANY_MEDIA_HOST=1 to override): {host!r}")
        return s
    allow_any = os.getenv("CLIPFORGE_ALLOW_ANY_MEDIA_HOST", "").strip().lower() in ("1", "true", "yes")
    if not allow_any and host not in _ALLOWED_MEDIA_HOSTS:
        raise ValueError(
            f"Media host {host!r} is not in the official allowlist "
            f"(YouTube/Twitch/Instagram; set CLIPFORGE_ALLOW_ANY_MEDIA_HOST=1 to override)"
        )
    try:
        infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise ValueError(f"Could not resolve media host: {host!r} ({exc})") from exc
    if not infos:
        raise ValueError(f"Media host resolved to no addresses: {host!r}")
    checked = 0
    for info in infos:
        addr = info[4][0] if info and len(info) > 4 and info[4] else ""
        if not addr:
            continue
        checked += 1
        try:
            _check_public_ip(ipaddress.ip_address(addr.split("%", 1)[0]), host)
        except ValueError as exc:
            if "Private/local IP" in str(exc):
                raise
    if checked == 0:
        raise ValueError(f"Media host resolved to no valid addresses: {host!r}")
    return s


def resolve_and_verify_media_redirects(url: str, max_hops: int = 4) -> str:
    """Follow HTTP redirects manually and validate every hop with validate_media_url before passing to yt-dlp."""
    from urllib.parse import urljoin

    cur = validate_media_url(url)
    for _ in range(max_hops):
        try:
            resp = requests.head(cur, allow_redirects=False, timeout=8)
        except requests.RequestException as exc:
            raise ValueError(f"Could not verify media redirects for {cur!r}: {exc}") from exc
        if resp.status_code not in (301, 302, 303, 307, 308):
            return cur
        loc = (resp.headers.get("Location") or "").strip()
        if not loc:
            return cur
        nxt = urljoin(cur, loc)
        cur = validate_media_url(nxt)
    raise ValueError(f"Too many redirects while validating media URL: {url!r}")


def load_preset(preset_arg: str = "") -> dict:
    load_dotenv(BASE_DIR / ".env", override=True)
    if preset_arg:
        p = Path(preset_arg)
        if not p.exists():
            p = BASE_DIR / "presets" / f"{preset_arg}.json"
        if not p.exists():
            raise FileNotFoundError(f"Preset not found: {preset_arg}")
        return json.loads(p.read_text(encoding="utf-8"))

    custom_file = BASE_DIR / "creators.json"
    if custom_file.exists():
        return json.loads(custom_file.read_text(encoding="utf-8"))

    env_preset = os.getenv("CLIPFORGE_PRESET", "gaming").strip() or "gaming"
    p = Path(env_preset)
    if not p.exists():
        p = BASE_DIR / "presets" / f"{env_preset}.json"
    if p.exists():
        return json.loads(p.read_text(encoding="utf-8"))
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
    hist = json.loads(HIST_PATH.read_text(encoding="utf-8"))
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
    s = str(target or "").strip()
    if re.fullmatch(r"ytsearch([1-9]\d?):[^\x00-\x1f]+", s):
        target = s
    else:
        target = validate_media_url(s)
    mode, container = resolve_worker_mode()
    if mode == "docker":
        cmd = [
            "docker", "exec", container,
            "sh", "-c",
            'case ":$PATH:" in *:/root/.deno/bin:*) ;; *) export PATH="/root/.deno/bin:$PATH" ;; esac; '
            'if [ -d /tmp/ytpkg/yt_dlp ]; then PYTHONPATH=/tmp/ytpkg exec python3 -m yt_dlp "$@"; '
            'elif command -v yt-dlp >/dev/null 2>&1; then exec yt-dlp "$@"; '
            'elif [ -x .venv/bin/yt-dlp ]; then exec .venv/bin/yt-dlp "$@"; '
            'else exec python3 -m yt_dlp "$@"; fi',
            "_",
            "--flat-playlist",
            "--playlist-items", f"1:{limit}",
            "--dump-single-json",
            "--",
            target,
        ]
    else:
        ytdlp_bin = shutil.which("yt-dlp")
        base_cmd = [ytdlp_bin] if ytdlp_bin else [sys.executable, "-m", "yt_dlp"]
        cmd = [*base_cmd, "--flat-playlist", "--playlist-items", f"1:{limit}", "--dump-single-json", "--", target]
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
            ch_id = (data.get("channel_id") or "").strip()
            if not ch_id or ch_id != entry["channel_id"]:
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


def _recency_weight(ts_str: str | None, half_life_days: float = 14.0) -> float:
    """Exponential recency weight in [0.25, 1.0] so recent posts carry stronger signal."""
    if not ts_str:
        return 0.5
    try:
        dt = datetime.fromisoformat(str(ts_str).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        age_days = max(0.0, (datetime.now(timezone.utc) - dt).total_seconds() / 86400.0)
        return round(max(0.25, min(1.0, 0.5 ** (age_days / half_life_days))), 3)
    except Exception:
        return 0.5


def _parse_iso_duration_sec(raw: str) -> int | None:
    """Parse ISO-8601 YouTube duration strings like 'PT45S', 'PT2M15S', 'PT1H3M' into seconds."""
    if not raw:
        return None
    m = re.fullmatch(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", str(raw).strip().upper())
    if not m:
        return None
    h, mn, sec = (int(g) if g else 0 for g in m.groups())
    return h * 3600 + mn * 60 + sec


def _confidence_label(n: int) -> str:
    if n >= 15:
        return "high"
    if n >= 6:
        return "medium"
    return "low"


_CONT_START_WORDS = {
    "and", "but", "because", "so", "or", "then", "which", "that", "except",
    "however", "otherwise", "instead", "until", "unless", "meaning", "specifically",
}
_TRAILING_INCOMPLETE_RE = re.compile(
    r"(?:\b(?:um|uh|er|like|and|but|so|because|or|that|which|to|of|for)\s*$"
    r"|\b(?:a couple of things|two things|three things|the reason is|here'?s why|for example)(?:\s+(?:um|uh|er))?\s*$)",
    re.I,
)


def _end_looks_incomplete(prev_txt: str, next_txt: str, gap: float) -> bool:
    """Return True when a boundary looks like a setup/cliffhanger/mid-list cut rather than a completed thought."""
    p = (prev_txt or "").strip()
    n_word = re.sub(r"[^a-zA-Z']", "", (next_txt or "")).lower()
    if p.endswith(("?", ":", "...", "…", ",", "-", "—")):
        return True
    # Auto-subs often lack punctuation: treat following continuation words as incomplete unless after a real period + long pause.
    if n_word in _CONT_START_WORDS and not (p.endswith((".", "!")) and gap >= 1.8):
        return True
    return False


def _tail_end_time(prev_t: float, cur_t: float, gap: float) -> float:
    """Keep natural voice/breath decay on real pauses without bleeding the next word."""
    if gap >= 0.35:
        return min(cur_t - 0.04, prev_t + min(0.55, gap * 0.65))
    return cur_t - 0.05


def _snap_window_to_pauses(words: list[tuple[float, str]], win_start: float, win_end: float) -> tuple[float, float, bool]:
    """Snap window boundaries cleanly so conversations finish: skip incomplete setups/continuations when a cleaner end follows."""
    target_dur = win_end - win_start
    start_clean, start_weak, start_pause = [], [], []
    end_clean, end_cont, end_pause = [], [], []
    for i in range(1, len(words)):
        prev_t, prev_txt = words[i - 1]
        cur_t, cur_txt = words[i]
        gap = cur_t - prev_t
        is_sent = prev_txt.endswith((".", "?", "!"))
        is_pause = gap >= 0.45
        cur_low = re.sub(r"[^a-zA-Z']", "", cur_txt).lower()
        if (win_start - 5.0) <= cur_t <= (win_start + 3.5):
            if is_sent:
                if cur_low in _CONT_START_WORDS and gap < 0.70:
                    start_weak.append((abs(cur_t - win_start), cur_t))
                else:
                    start_clean.append((abs(cur_t - win_start), cur_t))
            elif is_pause:
                start_pause.append((abs(cur_t - win_start), cur_t))
        if (win_end - 4.0) <= cur_t <= (win_end + 25.0):
            t_end = _tail_end_time(prev_t, cur_t, gap)
            is_inc = _end_looks_incomplete(prev_txt, cur_txt, gap)
            if is_sent:
                if is_inc:
                    end_cont.append((abs(t_end - win_end), t_end))
                else:
                    end_clean.append((abs(t_end - win_end), t_end))
            elif is_pause:
                if is_inc:
                    end_cont.append((abs(t_end - win_end), t_end))
                else:
                    end_pause.append((abs(t_end - win_end), t_end))

    start_candidates = start_clean or start_weak or start_pause
    # Prefer a complete ending (skipping setup questions/continuations) before falling back
    end_candidates = end_clean or end_pause or end_cont
    snapped_s = min(start_candidates, key=lambda x: x[0])[1] if start_candidates else win_start
    snapped_e = min(end_candidates, key=lambda x: x[0])[1] if end_candidates else win_end
    max_allowed = min(58.0, max(target_dur * 1.9, target_dur + 25.0))
    if not (max(8.0, target_dur * 0.65) <= (snapped_e - snapped_s) <= max_allowed):
        return win_start, win_end, False
    ended_cleanly = bool(end_clean or end_pause)
    return int(max(0.0, snapped_s) * 100.0 + 1e-6) / 100.0, round(snapped_e, 1), bool(start_candidates and ended_cleanly)


def score_transcript_windows(
    words: list[tuple[float, str]],
    used_segments: list[list[float]],
    preset: dict,
    window_sec: float = 24.0,
) -> list[dict]:
    """
    Score candidate transcript windows across multiple retention signals:
      1. First-3.5s opening hook density (curiosity/contrast words, numbers, ?, !)
      2. Payoff escalation in the closing 40% vs opening setup
      3. Speaking pace sweet spot (135-205 WPM) rather than raw word count
      4. Micro-pause / sentence boundary alignment
    """
    if not words:
        return []
    base_kw = list(preset.get("hook_keywords") or ["why", "never", "always", "wait", "insane", "truth", "actually"])
    by_lang = preset.get("hook_keywords_by_lang") or {}
    lang_prefs = [t.strip().lower().split("-")[0] for t in (os.getenv("CLIPFORGE_SUB_LANGS", "en") or "en").split(",") if t.strip()]
    kw_merged: list[str] = list(base_kw)
    for lp in lang_prefs:
        for extra in (by_lang.get(lp) or []):
            if extra and extra not in kw_merged:
                kw_merged.append(extra)
    # Also include Hindi/Hinglish keywords automatically if Devanagari or common Hinglish markers appear
    sample_words = words[:300]
    _hinglish_re = re.compile(r"^(?:bhai|ruko|kya|arrey|sach|galti|kyun|kabhi|nahi|yaar)$", re.I)
    if by_lang.get("hi") and (
        any("\u0900" <= ch <= "\u097f" for _, w in sample_words for ch in w)
        or sum(1 for _, w in sample_words if _hinglish_re.match(w)) >= 2
    ):
        for extra in by_lang["hi"]:
            if extra and extra not in kw_merged:
                kw_merged.append(extra)
    kw_set = {k.lower() for k in kw_merged}
    ascii_kw = [k for k in kw_merged if k.isascii()]
    unicode_kw = [k for k in kw_merged if not k.isascii()]
    hook_parts = []
    if ascii_kw:
        hook_parts.append(r"\b(?:" + "|".join(re.escape(k) for k in ascii_kw) + r")\b")
    if unicode_kw:
        hook_parts.append(r"(?:" + "|".join(re.escape(k) for k in unicode_kw) + r")")
    hook_re = re.compile("|".join(hook_parts), re.I) if hook_parts else re.compile(r"(?!x)x")
    contrast_words = [w for w in ("but", "however", "until", "except", "nobody", "secret", "mistake", "finally") if w not in kw_set]
    contrast_re = re.compile(r"\b(" + "|".join(contrast_words) + r")\b", re.I) if contrast_words else re.compile(r"(?!x)x")
    num_re = re.compile(r"(\$?\d+[\d,]*(?:\.\d+)?[%kKmMbBxX]?|\b\d{2,}\b)")

    min_words = max(12, int(preset.get("transcript_min_words") or int(window_sec * 1.1)))
    max_t = words[-1][0]
    step = 6.0 if window_sec <= 24.0 else 10.0
    t = 10.0 if max_t > 180.0 else 0.0
    scored = []

    while t < max_t - 8.0:
        snapped_s, snapped_e, boundary_clean = _snap_window_to_pauses(words, t, t + window_sec)
        if any(max(snapped_s, s0) < min(snapped_e, e0) for s0, e0 in used_segments):
            t += step
            continue
        chunk = [w for w in words if snapped_s <= w[0] < snapped_e]
        if chunk:
            if chunk[0][0] > snapped_s + 0.5:
                snapped_s = round(max(snapped_s, chunk[0][0] - 0.15), 1)
            if chunk[-1][0] < snapped_e - 0.8:
                snapped_e = round(min(snapped_e, chunk[-1][0] + 0.45), 1)
        dur = max(1.0, snapped_e - snapped_s)
        if len(chunk) >= min_words:
            text = " ".join(w[1] for w in chunk)
            early_words = [w[1] for w in chunk if w[0] < snapped_s + 3.5]
            late_words = [w[1] for w in chunk if w[0] >= snapped_s + 0.6 * dur]
            early_text = " ".join(early_words)
            late_text = " ".join(late_words)

            early_hooks = len({m.lower() for m in hook_re.findall(early_text)}) + len({m.lower() for m in contrast_re.findall(early_text)})
            early_nums = len(num_re.findall(early_text))
            early_punct = early_text.count("?") + early_text.count("!")
            opening_hook_score = min(40.0, early_hooks * 10.0 + early_nums * 7.0 + early_punct * 6.0)

            late_hooks = len({m.lower() for m in hook_re.findall(late_text)}) + len({m.lower() for m in contrast_re.findall(late_text)})
            late_punct = late_text.count("?") + late_text.count("!")
            wpm_early = len([w for w in chunk if w[0] < snapped_s + 0.6 * dur]) / max(0.05, (0.6 * dur) / 60.0)
            wpm_late = len(late_words) / max(0.05, (0.4 * dur) / 60.0)
            pace_lift = 6.0 if (wpm_late >= wpm_early * 0.92 and wpm_late >= 120.0) else 0.0
            payoff_score = min(32.0, late_hooks * 8.0 + late_punct * 6.0 + pace_lift)

            wpm = round(len(chunk) / (dur / 60.0), 1)
            if 135.0 <= wpm <= 205.0:
                pacing_score = 25.0
            elif wpm < 135.0:
                pacing_score = max(0.0, round(25.0 * (wpm - 85.0) / 50.0, 1))
            else:
                pacing_score = max(0.0, round(25.0 * (270.0 - wpm) / 65.0, 1))

            total_hooks = len({m.lower() for m in hook_re.findall(text)})
            reaction_hits = len(re.findall(r"\[(?:laughter|applause|cheering|gasp|screaming)\]", text, re.I))
            reaction_bonus = min(12.0, reaction_hits * 4.0)
            tail_incomplete = bool(_TRAILING_INCOMPLETE_RE.search(text[-80:]))
            if tail_incomplete:
                boundary_clean = False
            incomplete_penalty = (15.0 if payoff_score == 0.0 else 0.0) + (15.0 if tail_incomplete else 0.0)
            composite = round(
                max(
                    0.0,
                    min(
                        100.0,
                        opening_hook_score
                        + payoff_score
                        + pacing_score
                        + min(15.0, total_hooks * 3.0)
                        + reaction_bonus
                        + (8.0 if boundary_clean else 0.0)
                        - incomplete_penalty,
                    ),
                ),
                1,
            )
            ctx_words = [w[1] for w in words if max(0.0, snapped_s - 10.0) <= w[0] <= (snapped_e + 10.0)]
            context_snippet = " ".join(ctx_words)[:1200]
            scored.append({
                "start_sec": round(float(snapped_s), 2),
                "end_sec": round(float(snapped_e), 2),
                "duration_sec": round(dur, 1),
                "score": composite,
                "opening_hook_score": round(opening_hook_score, 1),
                "payoff_score": round(payoff_score, 1),
                "pacing_score": pacing_score,
                "wpm": wpm,
                "boundary_clean": boundary_clean,
                "word_count": len(chunk),
                "hook_hits": total_hooks,
                "reaction_tag_hits": reaction_hits,
                "snippet": text[:900],
                "context_snippet": context_snippet,
            })
        t += step

    scored.sort(key=lambda x: (x["score"], x["opening_hook_score"], x["payoff_score"]), reverse=True)
    top = []
    for cand in scored:
        if all(abs(cand["start_sec"] - p["start_sec"]) >= 25 for p in top):
            top.append(cand)
        if len(top) >= 8:
            break
    return top


def find_audio_peaks(
    media_path: str,
    preset: dict,
    window_sec: float | None = None,
    used_segments: list[list[float]] | None = None,
) -> dict:
    """Measure per-second audio RMS loudness spikes via FFmpeg astats (catches non-verbal hype/laughter climaxes)."""
    src = Path(media_path)
    win_sec = float(window_sec or preset.get("transcript_peak_window_sec") or 20.0)
    mode, container = resolve_worker_mode()
    copied_peak_path = ""
    if mode == "docker":
        # Preserve raw POSIX container path on Windows (str(Path('/tmp/...')) flips '/' to '\\').
        raw_media = str(media_path or "").strip()
        is_container_path = raw_media.startswith(("/app/", "/tmp/clipforge_assets/", "/tmp/cf_probe_"))
        c_path = raw_media if is_container_path else f"/app/assets/_peak_{os.getpid()}_{src.name}"
        if not is_container_path:
            subprocess.run(["docker", "exec", container, "mkdir", "-p", "/app/assets"], check=True)
            subprocess.run(["docker", "cp", str(src), f"{container}:{c_path}"], check=True)
            copied_peak_path = c_path
        cmd = [
            "docker", "exec", container, "ffmpeg", "-hide_banner", "-nostats",
            "-i", c_path, "-af", "aresample=8000,asetnsamples=n=8000:p=0,astats=metadata=1:reset=1,ametadata=print:file=-", "-f", "null", "-",
        ]
    else:
        ffmpeg_bin = shutil.which("ffmpeg")
        if not ffmpeg_bin:
            return {"media_path": media_path, "error": "ffmpeg not found locally and Docker worker not running"}
        cmd = [
            ffmpeg_bin, "-hide_banner", "-nostats",
            "-i", str(src), "-af", "aresample=8000,asetnsamples=n=8000:p=0,astats=metadata=1:reset=1,ametadata=print:file=-", "-f", "null", "-",
        ]

    try:
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=90)
    finally:
        if copied_peak_path:
            subprocess.run(["docker", "exec", container, "rm", "-f", copied_peak_path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    per_sec: list[float] = []
    for line in proc.stdout.splitlines():
        if "lavfi.astats.Overall.RMS_level=" in line:
            val_s = line.split("=", 1)[1].strip()
            try:
                val = float(val_s)
                per_sec.append(val if val > -90.0 else -90.0)
            except ValueError:
                per_sec.append(-90.0)

    if len(per_sec) < 5:
        return {"media_path": media_path, "top_audio_peaks": [], "note": "Insufficient audio frames"}
    if len(per_sec) > 6:
        per_sec = per_sec[:-1]  # drop trailing partial-second FFT buffer artifact

    med_db = statistics.median(per_sec)
    w_len = max(5, int(round(win_sec)))
    scored = []
    for s in range(0, max(1, len(per_sec) - w_len + 1), 3):
        if any(len(seg) >= 2 and max(float(s), float(seg[0])) < min(float(s + w_len), float(seg[1])) for seg in (used_segments or [])):
            continue
        seg = per_sec[s : s + w_len]
        peak_db = max(seg)
        avg_db = sum(seg) / len(seg)
        lift_db = round(avg_db - med_db, 2)
        spike_db = round(peak_db - med_db, 2)
        dyn_range = round(peak_db - min(seg), 2)
        score = round(min(100.0, max(0.0, lift_db * 4.0 + spike_db * 3.0 + min(25.0, dyn_range) * 1.2)), 1)
        # Skip flat/quiet windows so silence/noise never enters fusion and earns agreement bonus.
        if score < 25.0 or spike_db < 2.0:
            continue
        scored.append({
            "start_sec": s,
            "end_sec": s + w_len,
            "score": score,
            "avg_lift_vs_median_db": lift_db,
            "peak_spike_vs_median_db": spike_db,
            "dynamic_range_db": dyn_range,
        })

    scored.sort(key=lambda x: x["score"], reverse=True)
    top = []
    for cand in scored:
        if all(abs(cand["start_sec"] - p["start_sec"]) >= 20 for p in top):
            top.append(cand)
        if len(top) >= 8:
            break
    return {"media_path": media_path, "median_rms_db": round(med_db, 2), "top_audio_peaks": top}


def find_transcript_peaks(
    video_url: str,
    used_segments: dict[str, list[list[float]]],
    preset: dict,
    window_sec: float | None = None,
) -> dict:
    """Fetch json3 auto-subs (local or Docker worker) and run multi-signal retention scoring."""
    if len(video_url) == 11 and "/" not in video_url and not video_url.startswith("-"):
        video_url = f"https://www.youtube.com/watch?v={video_url}"
    video_url = validate_media_url(video_url)
    vid_match = re.search(r"(?:v=|youtu\.be/|shorts/)([A-Za-z0-9_-]{11})", video_url)
    vid_id = vid_match.group(1) if vid_match else ""
    blocked = used_segments.get(vid_id, [])

    win_sec = float(window_sec or preset.get("transcript_peak_window_sec") or 24.0)
    lang_arg = (os.getenv("CLIPFORGE_SUB_LANGS", "en") or "en").strip() or "en"

    mode, container = resolve_worker_mode()
    lang_attempts = _expand_sub_lang_attempts(lang_arg)
    if mode == "docker":
        worker_py = (
            "import json, os, shutil, subprocess, sys, tempfile\n"
            "from pathlib import Path\n"
            "url, attempts = sys.argv[1], json.loads(sys.argv[2])\n"
            "env = dict(os.environ)\n"
            "if '/root/.deno/bin' not in (env.get('PATH') or '').split(':'):\n"
            "    env['PATH'] = '/root/.deno/bin:' + (env.get('PATH') or '/usr/local/bin:/usr/bin:/bin')\n"
            "if os.path.isdir('/tmp/ytpkg/yt_dlp'):\n"
            "    env['PYTHONPATH'] = '/tmp/ytpkg' + (':' + env['PYTHONPATH'] if env.get('PYTHONPATH') else '')\n"
            "    yt_cmd = [sys.executable, '-m', 'yt_dlp']\n"
            "elif shutil.which('yt-dlp'):\n"
            "    yt_cmd = ['yt-dlp']\n"
            "else:\n"
            "    yt_cmd = [sys.executable, '-m', 'yt_dlp']\n"
            "raw = '{}'\n"
            "with tempfile.TemporaryDirectory(prefix='cfpeak_') as td:\n"
            "    for trk in attempts:\n"
            "        subprocess.run([*yt_cmd,'--no-playlist','--skip-download','--write-auto-subs','--write-subs','--sub-format','json3','--sub-langs',trk,'-o',f'{td}/sub','--',url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env)\n"
            "        sfiles = sorted(Path(td).glob('sub.*.json3'))\n"
            "        if sfiles:\n"
            "            txt = sfiles[0].read_text(encoding='utf-8', errors='ignore')\n"
            "            if txt.strip() not in ('', '{}'):\n"
            "                raw = txt\n"
            "                break\n"
            "print(raw)\n"
        )
        raw = subprocess.check_output(
            ["docker", "exec", container, "python3", "-c", worker_py, video_url, json.dumps(lang_attempts)],
            text=True,
            timeout=90,
        )
    else:
        ytdlp_bin = shutil.which("yt-dlp")
        base_cmd = [ytdlp_bin] if ytdlp_bin else [sys.executable, "-m", "yt_dlp"]
        raw = "{}"
        with tempfile.TemporaryDirectory(prefix="cfpeak_") as td:
            tmp_base = Path(td) / "sub"
            for trk in lang_attempts:
                subprocess.run(
                    [*base_cmd, "--no-playlist", "--skip-download", "--write-auto-subs", "--write-subs", "--sub-format", "json3", "--sub-langs", trk, "-o", str(tmp_base), "--", video_url],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=60,
                )
                sub_files = sorted(Path(td).glob("sub.*.json3"))
                sub_file = _select_preferred_sub_file(sub_files, trk)
                if sub_file is not None:
                    txt = sub_file.read_text(encoding="utf-8", errors="ignore")
                    if txt.strip() not in ("", "{}"):
                        raw = txt
                        break

    words = highlights.parse_json3_words(raw or "{}")
    if not words:
        return {"video_url": video_url, "top_peaks": [], "note": "No json3 auto-subs found"}

    top = score_transcript_windows(words, blocked, preset, window_sec=win_sec)
    return {"video_url": video_url, "used_segments": blocked, "scoring_model": "multi_signal_v2", "top_peaks": top}


def _expand_sub_lang_attempts(lang_arg: str) -> list[str]:
    """Expand language list into one-track-at-a-time attempts (preferring 'en-orig' before 'en' to avoid 429)."""
    raw = [tok.strip().lower() for tok in (lang_arg or "").split(",") if tok.strip() and tok.strip().lower() != "live_chat"]
    out: list[str] = []
    for tok in raw or ["en"]:
        items = ["en-orig", "en"] if tok == "en" else [tok]
        for code in items:
            if code not in out:
                out.append(code)
    return out or ["en-orig", "en"]


def _select_preferred_sub_file(sub_files: list[Path], lang_arg: str) -> Path | None:
    """Pick the subtitle file matching language priority order, preferring exact match over hyphenated variants."""
    if not sub_files:
        return None
    prefs = [tok.strip().lower() for tok in (lang_arg or "").split(",") if tok.strip() and tok.strip().lower() != "live_chat"]
    for pref in prefs:
        exact = None
        prefix_hit = None
        for sf in sub_files:
            parts = sf.name.lower().split(".")
            if len(parts) < 3:
                continue
            code = parts[-2]
            if code == pref and exact is None:
                exact = sf
            elif code.startswith(pref + "-") and prefix_hit is None:
                prefix_hit = sf
        if exact is not None:
            return exact
        if prefix_hit is not None:
            return prefix_hit
    return sub_files[0]


def _coerce_stderr_tail(stderr: object, max_chars: int = 400) -> str:
    if isinstance(stderr, bytes):
        text = stderr.decode("utf-8", errors="ignore")
    else:
        text = str(stderr or "")
    return text.strip()[-max_chars:]


def _record_metadata_fetch_error(label: str, meta: dict, rc: object, stderr: object, fetch_errors: list[str]) -> None:
    err_tail = _coerce_stderr_tail(stderr)
    if rc not in (0, None) or (not meta and err_tail):
        fetch_errors.append(f"{label} rc={rc}: {err_tail or 'empty output'}")
    elif not meta:
        fetch_errors.append(f"{label} rc={rc}: empty/non-JSON metadata")


def _format_fetch_exception(label: str, exc: Exception) -> str:
    err_tail = _coerce_stderr_tail(getattr(exc, "stderr", ""))
    return f"{label}: {exc} | {err_tail}" if err_tail else f"{label}: {exc}"


def _sub_cache_path(video_id: str, lang_arg: str) -> Path | None:
    vid = re.sub(r"[^A-Za-z0-9_-]", "", str(video_id or "").strip())
    if not vid or len(vid) < 6:
        return None
    safe_lang = re.sub(r"[^a-zA-Z0-9_-]+", "_", (lang_arg or "en").strip().lower()) or "en"
    return BASE_DIR / "assets" / ".sub_cache" / f"{vid}.{safe_lang}.json3"


def _save_sub_cache(video_id: str, lang_arg: str, subs_raw: str) -> str:
    """Persist fetched json3 subtitle payload so pipeline.py never re-fetches timedtext twice."""
    if not subs_raw or subs_raw.strip() in ("", "{}"):
        return ""
    cp = _sub_cache_path(video_id, lang_arg)
    if cp is None:
        return ""
    try:
        cp.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=f".{cp.name}.", suffix=".tmp", dir=str(cp.parent))
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(subs_raw)
        os.replace(tmp_name, cp)
        return str(cp)
    except OSError:
        return ""


def find_multi_signal_highlights(
    video_url: str,
    used_segments: dict[str, list[list[float]]],
    preset: dict,
    media_path: str = "",
    window_sec: float | None = None,
    sub_lang: str = "",
    rerank: bool = False,
) -> dict:
    """
    Fuse YouTube 'Most Replayed' heatmap + live-chat bursts + transcript retention
    + optional FFmpeg RMS audio spikes into multi-signal highlight candidates.
    """
    if len(video_url) == 11 and "/" not in video_url and not video_url.startswith("-"):
        video_url = f"https://www.youtube.com/watch?v={video_url}"
    video_url = validate_media_url(video_url)
    vid_match = re.search(r"(?:v=|youtu\.be/|shorts/)([A-Za-z0-9_-]{11})", video_url)
    vid_id = vid_match.group(1) if vid_match else ""
    blocked = used_segments.get(vid_id, [])
    win_sec = float(window_sec or preset.get("transcript_peak_window_sec") or 20.0)
    lang_arg = (sub_lang or os.getenv("CLIPFORGE_SUB_LANGS", "en")).strip() or "en"
    lang_attempts = _expand_sub_lang_attempts(lang_arg)

    mode, container = resolve_worker_mode()
    meta: dict = {}
    subs_raw = "{}"
    chat_raw = ""
    fetch_errors: list[str] = []
    if mode == "docker":
        worker_py = (
            "import json, os, shutil, subprocess, sys, tempfile\n"
            "from pathlib import Path\n"
            "url, attempts = sys.argv[1], json.loads(sys.argv[2])\n"
            "env = dict(os.environ)\n"
            "if '/root/.deno/bin' not in (env.get('PATH') or '').split(':'):\n"
            "    env['PATH'] = '/root/.deno/bin:' + (env.get('PATH') or '/usr/local/bin:/usr/bin:/bin')\n"
            "if os.path.isdir('/tmp/ytpkg/yt_dlp'):\n"
            "    env['PYTHONPATH'] = '/tmp/ytpkg' + (':' + env['PYTHONPATH'] if env.get('PYTHONPATH') else '')\n"
            "    yt_cmd = [sys.executable, '-m', 'yt_dlp']\n"
            "elif shutil.which('yt-dlp'):\n"
            "    yt_cmd = ['yt-dlp']\n"
            "else:\n"
            "    yt_cmd = [sys.executable, '-m', 'yt_dlp']\n"
            "meta_obj, subs_txt, chat_txt, last_rc, last_err = {}, '{}', '', 0, ''\n"
            "with tempfile.TemporaryDirectory(prefix='cfms_') as td:\n"
            "    for i, trk in enumerate(attempts):\n"
            "        langs_arg = f'{trk},live_chat' if i == 0 else trk\n"
            "        p = subprocess.run([*yt_cmd,'-J','--no-simulate','--no-playlist','--skip-download','--write-auto-subs','--write-subs','--sub-format','json3','--sub-langs',langs_arg,'-o',f'{td}/ms','--',url], capture_output=True, text=True, env=env)\n"
            "        last_rc, last_err = p.returncode, (p.stderr or '')[-400:]\n"
            "        try:\n"
            "            cand_meta = json.loads(p.stdout or '{}')\n"
            "            if isinstance(cand_meta, dict) and cand_meta:\n"
            "                meta_obj = cand_meta\n"
            "        except Exception:\n"
            "            pass\n"
            "        cf = Path(td) / 'ms.live_chat.json'\n"
            "        if cf.exists() and not chat_txt:\n"
            "            chat_txt = cf.read_text(encoding='utf-8', errors='ignore')\n"
            "        sfiles = sorted(Path(td).glob('ms.*.json3'))\n"
            "        sf = next((f for f in sfiles if len(f.name.split('.')) >= 3 and f.name.lower().split('.')[-2] == trk), None)\n"
            "        if sf is None and sfiles:\n"
            "            sf = sfiles[0]\n"
            "        if sf is not None:\n"
            "            txt = sf.read_text(encoding='utf-8', errors='ignore')\n"
            "            if txt.strip() not in ('', '{}'):\n"
            "                subs_txt = txt\n"
            "                if meta_obj:\n"
            "                    last_rc, last_err = 0, ''\n"
            "                    break\n"
            "    print(json.dumps({'meta': meta_obj, 'rc': last_rc, 'stderr': last_err, 'subs': subs_txt, 'chat': chat_txt}))\n"
        )
        try:
            raw_bundle = subprocess.check_output(
                ["docker", "exec", container, "python3", "-c", worker_py, video_url, json.dumps(lang_attempts)],
                stderr=subprocess.PIPE,
                text=True,
                timeout=180,
            )
            bundle = json.loads(raw_bundle or "{}")
            if not isinstance(bundle, dict):
                bundle = {}
            raw_meta = bundle.get("meta")
            meta = raw_meta if isinstance(raw_meta, dict) else {}
            subs_raw = bundle.get("subs") or "{}"
            chat_raw = bundle.get("chat") or ""
            rc = bundle.get("rc")
            _record_metadata_fetch_error("docker yt-dlp", meta, rc, bundle.get("stderr"), fetch_errors)
        except Exception as exc:
            fetch_errors.append(_format_fetch_exception("docker exec failed", exc))
    else:
        ytdlp_bin = shutil.which("yt-dlp")
        base_cmd = [ytdlp_bin] if ytdlp_bin else [sys.executable, "-m", "yt_dlp"]
        with tempfile.TemporaryDirectory(prefix="cfms_") as td:
            tmp_base = Path(td) / "ms"
            last_rc: object = 0
            last_stderr = ""
            for i, trk in enumerate(lang_attempts):
                langs_arg = f"{trk},live_chat" if i == 0 else trk
                try:
                    proc = subprocess.run(
                        [*base_cmd, "-J", "--no-simulate", "--no-playlist", "--skip-download", "--write-auto-subs", "--write-subs", "--sub-format", "json3", "--sub-langs", langs_arg, "-o", str(tmp_base), "--", video_url],
                        capture_output=True,
                        text=True,
                        timeout=180,
                    )
                    last_rc = getattr(proc, "returncode", 0)
                    last_stderr = getattr(proc, "stderr", "")
                    try:
                        parsed_meta = json.loads(proc.stdout or "{}")
                        if isinstance(parsed_meta, dict) and parsed_meta:
                            meta = parsed_meta
                    except Exception:
                        pass
                    chat_file = Path(td) / "ms.live_chat.json"
                    if chat_file.exists() and not chat_raw:
                        chat_raw = chat_file.read_text(encoding="utf-8", errors="ignore")
                    sub_files = sorted(Path(td).glob("ms.*.json3"))
                    sub_file = _select_preferred_sub_file(sub_files, trk)
                    if sub_file is not None:
                        txt = sub_file.read_text(encoding="utf-8", errors="ignore")
                        if txt.strip() not in ("", "{}"):
                            subs_raw = txt
                            if meta:
                                last_rc = 0
                                last_stderr = ""
                                break
                except Exception as exc:
                    fetch_errors.append(_format_fetch_exception("yt-dlp failed", exc))
                    break
            if not (meta and subs_raw.strip() not in ("", "{}")) and not fetch_errors:
                _record_metadata_fetch_error("yt-dlp", meta, last_rc, last_stderr, fetch_errors)
            elif not meta and last_stderr:
                _record_metadata_fetch_error("yt-dlp", meta, last_rc, last_stderr, fetch_errors)

    cached_sub_path = _save_sub_cache(vid_id, lang_arg, subs_raw)
    heatmap_peaks = highlights.extract_heatmap_peaks(
        meta.get("heatmap"),
        used_segments=blocked,
        window_sec=win_sec,
        video_duration_sec=meta.get("duration"),
    )
    chat_peaks = highlights.score_live_chat_bursts(chat_raw, used_segments=blocked, window_sec=win_sec)

    words = highlights.parse_json3_words(subs_raw)
    transcript_peaks = score_transcript_windows(words, blocked, preset, window_sec=win_sec) if words else []

    audio_peaks: list[dict] = []
    if media_path and Path(media_path).exists():
        audio_res = find_audio_peaks(media_path, preset=preset, window_sec=win_sec, used_segments=blocked)
        audio_peaks = audio_res.get("top_audio_peaks", [])

    fused = highlights.fuse_highlight_signals(
        heatmap_peaks=heatmap_peaks,
        chat_peaks=chat_peaks,
        transcript_peaks=transcript_peaks,
        audio_peaks=audio_peaks,
        window_sec=win_sec,
    )
    if audio_peaks:
        for cand in fused:
            cs = int(cand.get("start_sec") or 0)
            nearest = min(audio_peaks, key=lambda p: abs(int(p.get("start_sec") or 0) - cs))
            if abs(int(nearest.get("start_sec") or 0) - cs) <= 12:
                cand["audio_lift_db"] = nearest.get("avg_lift_vs_median_db")
                cand["audio_spike_db"] = nearest.get("peak_spike_vs_median_db")
    do_rerank = bool(rerank)
    rerank_info: dict | None = None
    rejected_candidates: list[dict] = []
    if do_rerank and fused:
        if reranker is None:
            rerank_info = {"reranked": False, "reason": "reranker module unavailable"}
        else:
            fb = highlights.load_human_feedback(BASE_DIR)
            rr_kwargs: dict = {
                "video_title": meta.get("title", ""),
                "creator": meta.get("channel") or meta.get("uploader") or "",
                "niche": str(preset.get("niche") or "gaming"),
                "rejected_notes": fb.get("recent_rejection_reasons", []),
            }
            if media_path and Path(media_path).exists():
                rr_kwargs["media_path"] = media_path
                rr_kwargs["frames_out_dir"] = BASE_DIR / "build" / "rerank_frames" / (vid_id or "local")
            rr = reranker.rerank_highlights(fused, **rr_kwargs)
            if rr.get("reranked"):
                verdict = str(rr.get("verdict") or "").strip().lower()
                is_filler = rr.get("is_filler_or_giveaway") is True
                if verdict == "reject_all":
                    rejected_candidates = list(fused)
                    fused = []
                    rerank_info = {
                        "reranked": True,
                        "provider": (rr.get("meta") or {}).get("provider", ""),
                        "model": (rr.get("meta") or {}).get("model", ""),
                        "verdict": "reject_all",
                        "rejected_all": True,
                        "is_filler_or_giveaway": is_filler,
                        "reason": rr.get("reason", "all candidates rejected"),
                    }
                elif verdict == "approve":
                    raw_idx = rr.get("selected_idx")
                    try:
                        sel_idx = int(raw_idx) if raw_idx is not None else 0
                    except (TypeError, ValueError):
                        sel_idx = 0
                    if sel_idx < 0 or sel_idx >= len(fused):
                        sel_idx = 0
                    chosen = dict(rr.get("selected") or fused[sel_idx])
                    fused = [chosen] + [c for i, c in enumerate(fused) if i != sel_idx]
                    rerank_info = {
                        "reranked": True,
                        "provider": (rr.get("meta") or {}).get("provider", ""),
                        "model": (rr.get("meta") or {}).get("model", ""),
                        "verdict": "approve",
                        "rejected_all": False,
                        "is_filler_or_giveaway": is_filler,
                        "appeal_score": rr.get("appeal_score"),
                        "retention_score": rr.get("retention_score"),
                        "sharing_score": rr.get("sharing_score"),
                        "multimodal_frames_attached": rr.get("multimodal_frames_attached", 0),
                        "candidate_frame_paths": rr.get("candidate_frame_paths", {}),
                        "reason": rr.get("reason", ""),
                        "suggested_hook1": rr.get("suggested_hook1", ""),
                        "suggested_title": rr.get("suggested_title", ""),
                        "selected_idx": sel_idx,
                    }
                else:
                    rerank_info = {"reranked": False, "reason": f"invalid LLM verdict: {rr.get('verdict')!r}"}
            elif rr.get("needs_agent_rerank"):
                rerank_info = {
                    "reranked": False,
                    "needs_agent_rerank": True,
                    "status": rr.get("status", "awaiting_agent_rerank"),
                    "reason": rr.get("reason", "no local/API model active; evaluate candidates with host AI agent"),
                    "agent_prompt": rr.get("agent_prompt", ""),
                    "multimodal_frames_attached": rr.get("multimodal_frames_attached", 0),
                    "candidate_frame_paths": rr.get("candidate_frame_paths", {}),
                }
            else:
                rerank_info = {"reranked": False, "reason": rr.get("reason", "no active LLM")}

    out = {
        "video_url": video_url,
        "title": meta.get("title", ""),
        "channel": meta.get("channel") or meta.get("uploader") or "",
        "channel_id": meta.get("channel_id") or "",
        "duration": meta.get("duration") or 0,
        "used_segments": blocked,
        "scoring_model": "multi_signal_v3",
        "signals_available": [
            name for name, arr in (("heatmap", heatmap_peaks), ("live_chat", chat_peaks), ("transcript", transcript_peaks), ("audio", audio_peaks)) if arr
        ],
        "fused_highlights": fused,
        "heatmap_peaks": heatmap_peaks,
        "live_chat_bursts": chat_peaks,
        "transcript_peaks": transcript_peaks,
        "audio_peaks": audio_peaks,
    }
    if cached_sub_path:
        out["cached_sub_path"] = cached_sub_path
    if meta and fetch_errors:
        joined_errs = " | ".join(fetch_errors)
        low_errs = joined_errs.lower()
        if "unable to download video subtitles" in low_errs or ("429" in low_errs and "subtitle" in low_errs) or "timedtext" in low_errs:
            out["subtitle_warning"] = joined_errs
            out["subtitle_fallback_needed"] = True
    if not meta and fetch_errors:
        out["error"] = "Failed to fetch video metadata: " + " | ".join(fetch_errors)
    if rerank_info is not None:
        out["rerank"] = rerank_info
    if rejected_candidates:
        out["rejected_candidates"] = rejected_candidates
    return out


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
        n_low = needle.lower().strip()
        if not n_low:
            continue
        if re.search(rf"(?<![a-z0-9]){re.escape(n_low)}(?![a-z0-9])", low):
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
            for qi in json.loads(QUEUE_PATH.read_text(encoding="utf-8")):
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
            "appeal_score": h.get("appeal_score") if h.get("appeal_score") is not None else qi.get("appeal_score"),
            "retention_score": h.get("retention_score") if h.get("retention_score") is not None else qi.get("retention_score"),
            "sharing_score": h.get("sharing_score") if h.get("sharing_score") is not None else qi.get("sharing_score"),
            "semantic_score": h.get("semantic_score") if h.get("semantic_score") is not None else qi.get("semantic_score"),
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

            tok_json = json.loads(tok_file.read_text(encoding="utf-8"))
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
                            metrics="views,engagedViews,estimatedMinutesWatched,averageViewDuration,averageViewPercentage,subscribersGained,shares",
                            maxResults=200,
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
            max_yt_vids = max(50, min(1000, int(os.getenv("CLIPFORGE_MAX_YT_STATS_VIDEOS", "500") or "500")))
            vids: list[str] = []
            page_token: str | None = None
            while len(vids) < max_yt_vids:
                pl_resp = yt.playlistItems().list(
                    part="contentDetails",
                    playlistId=uploads_pl,
                    maxResults=min(50, max_yt_vids - len(vids)),
                    pageToken=page_token,
                ).execute()
                for item_pl in pl_resp.get("items", []):
                    vid_id = (item_pl.get("contentDetails") or {}).get("videoId")
                    if vid_id:
                        vids.append(vid_id)
                page_token = pl_resp.get("nextPageToken")
                if not page_token:
                    break
            for chunk_start in range(0, len(vids[:max_yt_vids]), 50):
                chunk = vids[chunk_start:chunk_start + 50]
                for v in yt.videos().list(part="snippet,statistics,contentDetails", id=",".join(chunk)).execute().get("items", []):
                    vid = v["id"]
                    st = v.get("statistics", {})
                    views = int(st.get("viewCount", 0) or 0)
                    likes = int(st.get("likeCount", 0) or 0)
                    comments = int(st.get("commentCount", 0) or 0)
                    meta = meta_by_yt.get(vid, {})
                    title = v["snippet"]["title"]
                    ana = analytics_by_vid.get(vid, {})
                    views_30d = int(ana.get("views", 0) or 0) if ana else None
                    iso_dur = (v.get("contentDetails") or {}).get("duration", "")
                    yt_dur_sec = _parse_iso_duration_sec(iso_dur)
                    pub_date_s = str(v["snippet"].get("publishedAt") or "")[:10]
                    # Oct 15, 2024 Shorts rule: <=180s on/after that date, <=60s prior; require vertical metadata when known.
                    max_short_dur = 180 if (not pub_date_s or pub_date_s >= "2024-10-15") else 60
                    render_m = str(meta.get("render_mode") or "").strip().lower()
                    is_vertical_hint = (render_m in {"split_cam", "blur_card", "face_crop_full"}) if render_m else True
                    is_short = ((yt_dur_sec <= max_short_dur) if yt_dur_sec is not None else True) and is_vertical_hint
                    yt_rows.append({
                        "video_id": vid,
                        "title": title,
                        "published_at": v["snippet"]["publishedAt"],
                        "creator": meta.get("creator") or _infer_creator(title, channels),
                        "topic": meta.get("topic") or _infer_topic(title, topic_keywords),
                        "duration_sec": meta.get("duration_sec") or yt_dur_sec,
                        "video_duration_sec": yt_dur_sec,
                        "is_short": is_short,
                        "render_mode": meta.get("render_mode") or "",
                        "hook1": meta.get("hook1") or "",
                        "views": views,
                        "lifetime_views": views,
                        "views_30d": views_30d,
                        "engaged_views": int(ana.get("engagedViews", 0) or 0) if (ana and "engagedViews" in ana) else None,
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
        ig_headers = {"Authorization": f"Bearer {ig_tok}"}
        try:
            max_ig_media = max(15, min(200, int(os.getenv("CLIPFORGE_MAX_IG_STATS_MEDIA", "50") or "50")))
            ig_media_items: list[dict] = []
            next_url: str | None = f"https://graph.facebook.com/{ig_ver}/{ig_uid}/media"
            next_params: dict | None = {"fields": "id,caption,timestamp,like_count,comments_count,permalink", "limit": min(25, max_ig_media)}
            while next_url and len(ig_media_items) < max_ig_media:
                r = requests.get(
                    next_url,
                    params=next_params,
                    headers=ig_headers,
                    timeout=15,
                )
                r.raise_for_status()
                body = r.json()
                ig_media_items.extend(body.get("data", []))
                raw_next = ((body.get("paging") or {}).get("next") or "").strip()
                # Only follow Meta Graph pagination URLs on graph.facebook.com over HTTPS.
                if raw_next.startswith("https://graph.facebook.com/"):
                    next_url = raw_next
                    next_params = None
                else:
                    next_url = None
            for m in ig_media_items[:max_ig_media]:
                mid = m["id"]
                meta = meta_by_ig.get(mid, {})
                cap = (m.get("caption") or "").replace("\n", " ")
                insights: dict[str, int] = {}
                ins_err = None
                ir = requests.get(
                    f"https://graph.facebook.com/{ig_ver}/{mid}/insights",
                    params={"metric": "views,reach,shares,saved,total_interactions"},
                    headers=ig_headers,
                    timeout=15,
                )
                if ir.ok:
                    ig_insights_enabled = True
                    for d in ir.json().get("data", []):
                        vals = d.get("values") or []
                        if vals:
                            insights[d["name"]] = int(vals[0].get("value", 0) or 0)
                else:
                    ins_err = (ir.json().get("error", {}).get("message") or "insights unavailable").replace(ig_tok, "[REDACTED]")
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

    by_creator = defaultdict(lambda: {"clips": 0, "yt_clips": 0, "ig_clips": 0, "ig_measured_clips": 0, "yt_views": 0, "ig_views": 0, "ig_reach": 0, "saves_shares": 0, "likes_comments": 0, "ret_pcts": []})
    by_topic = defaultdict(lambda: {"clips": 0, "yt_clips": 0, "ig_clips": 0, "ig_measured_clips": 0, "yt_views": 0, "ig_views": 0, "saves_shares": 0, "ret_pcts": []})

    for r in yt_rows:
        for bucket, key in ((by_creator, r["creator"]), (by_topic, r["topic"])):
            if not key:
                continue
            bucket[key]["clips"] += 1
            bucket[key]["yt_clips"] += 1
            bucket[key]["yt_views"] += r["views"]
            if r.get("avg_view_pct") is not None:
                bucket[key]["ret_pcts"].append(r["avg_view_pct"])
        if r["creator"]:
            by_creator[r["creator"]]["likes_comments"] += r["likes"] + r["comments"]
            by_creator[r["creator"]]["saves_shares"] += (r.get("shares") or 0)

    yt_ids_seen = {r["video_id"] for r in yt_rows}
    ig_to_yt_id = {
        h["instagram"].get("media_id"): h["youtube"].get("video_id")
        for h in enriched_hist
        if h.get("instagram", {}).get("media_id")
    }
    for r in ig_rows:
        ig_v_opt = r.get("views")
        ig_v = ig_v_opt or 0
        ig_r = r.get("reach") or 0
        ss = (r.get("saved") or 0) + (r.get("shares") or 0)
        paired_yt = ig_to_yt_id.get(r["media_id"])
        is_ig_only = not (paired_yt and paired_yt in yt_ids_seen)
        for bucket, key in ((by_creator, r["creator"]), (by_topic, r["topic"])):
            if not key:
                continue
            if is_ig_only:
                bucket[key]["clips"] += 1
            bucket[key]["ig_clips"] += 1
            if ig_v_opt is not None:
                bucket[key]["ig_measured_clips"] += 1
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
                "yt_clips": v["yt_clips"],
                "ig_clips": v["ig_clips"],
                "yt_views": v["yt_views"],
                "ig_views": v["ig_views"],
                "ig_reach": v["ig_reach"],
                "saves_plus_shares": v["saves_shares"],
                "likes_comments": v["likes_comments"],
                "avg_yt_views": round(v["yt_views"] / v["yt_clips"], 1) if v["yt_clips"] > 0 else None,
                "avg_ig_views": round(v["ig_views"] / v["ig_measured_clips"], 1) if v["ig_measured_clips"] > 0 else None,
                "avg_saves_plus_shares": round(v["saves_shares"] / max(1, v["clips"]), 2),
                "avg_yt_retention_pct": round(sum(v["ret_pcts"]) / len(v["ret_pcts"]), 1) if v["ret_pcts"] else None,
            }
            for k, v in by_creator.items()
        ],
        key=lambda x: (
            x["avg_saves_plus_shares"],
            (x["avg_yt_views"] or 0.0) + (x["avg_ig_views"] or 0.0),
            x["avg_yt_retention_pct"] or 0.0,
            x["saves_plus_shares"],
        ),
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
                "avg_saves_plus_shares": round(v["saves_shares"] / max(1, v["clips"]), 2),
                "avg_yt_views": round(v["yt_views"] / v["yt_clips"], 1) if v["yt_clips"] > 0 else None,
                "avg_ig_views": round(v["ig_views"] / v["ig_measured_clips"], 1) if v["ig_measured_clips"] > 0 else None,
                "avg_yt_retention_pct": round(sum(v["ret_pcts"]) / len(v["ret_pcts"]), 1) if v["ret_pcts"] else None,
            }
            for k, v in by_topic.items()
        ],
        key=lambda x: (x["avg_saves_plus_shares"], (x["avg_yt_views"] or 0.0) + (x["avg_ig_views"] or 0.0)),
        reverse=True,
    )

    # Filter YouTube baselines to Shorts-comparable uploads (<=180s) when available.
    yt_baseline_rows = [r for r in yt_rows if r.get("is_short", True)] or yt_rows
    ig_with_views = [r for r in ig_rows if r.get("views") is not None]
    avg_ig_views = round(sum(r["views"] for r in ig_with_views) / len(ig_with_views)) if ig_with_views else None
    avg_yt_views = round(sum(r["views"] for r in yt_baseline_rows) / len(yt_baseline_rows), 1) if yt_baseline_rows else 0.0
    sorted_yt_views = sorted(r["views"] for r in yt_baseline_rows)
    median_yt_views = round(statistics.median(sorted_yt_views), 1) if sorted_yt_views else 0.0
    sorted_yt_30d = sorted(r["views_30d"] for r in yt_baseline_rows if r.get("views_30d") is not None)
    median_yt_views_30d = round(statistics.median(sorted_yt_30d), 1) if sorted_yt_30d else None
    p25_yt_views = round(sorted_yt_views[max(0, (len(sorted_yt_views) - 1) // 4)], 1) if sorted_yt_views else 0.0
    engaged_vals = [r["engaged_views"] for r in yt_baseline_rows if r.get("engaged_views") is not None]
    median_yt_engaged = round(statistics.median(engaged_vals), 1) if engaged_vals else None
    ret_vals = [r["avg_view_pct"] for r in yt_baseline_rows if r.get("avg_view_pct") is not None]
    avg_yt_ret = round(sum(ret_vals) / len(ret_vals), 1) if ret_vals else None
    median_yt_ret = round(statistics.median(ret_vals), 1) if ret_vals else None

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
    dur_agg = defaultdict(lambda: {"clips": 0, "yt_measured": 0, "ig_measured": 0, "w_sum": 0.0, "w_score": 0.0, "yt_views": 0, "ig_views": 0, "saves_shares": 0, "ret_pcts": [], "lifts": []})
    mode_agg = defaultdict(lambda: {"clips": 0, "yt_measured": 0, "ig_measured": 0, "w_sum": 0.0, "w_score": 0.0, "yt_views": 0, "ig_views": 0, "saves_shares": 0, "ret_pcts": [], "lifts": []})
    short_title_rows: list[dict] = []
    long_title_rows: list[dict] = []
    hooked_rows: list[dict] = []
    unhooked_rows: list[dict] = []

    for h in enriched_hist:
        y = yt_by_id.get(h["youtube"].get("video_id") or "", {})
        g = ig_by_id.get(h["instagram"].get("media_id") or "", {})
        dur = h.get("duration_sec")
        bucket_name = _duration_bucket(dur)
        mode_name = h.get("render_mode") or "untracked"
        w = _recency_weight(h.get("timestamp"))

        yt_v = y.get("views", 0)
        yt_eng = y.get("engaged_views")
        yt_ret = y.get("avg_view_pct")
        yt_sh = y.get("shares") or 0
        ig_v = g.get("views")
        ig_r = g.get("reach")
        ig_saved = g.get("saved") or 0
        ig_sh = g.get("shares") or 0
        ig_likes = g.get("likes") or 0
        ig_comm = g.get("comments") or 0
        total_ss = ig_saved + ig_sh + yt_sh
        save_rate = round((ig_saved / ig_r) * 100.0, 2) if (ig_r and ig_r > 0) else 0.0
        ig_eng_rate = round(((ig_saved + ig_sh + ig_likes + ig_comm) / ig_r) * 100.0, 2) if (ig_r and ig_r > 0) else 0.0

        ret_lift = round(yt_ret - median_yt_ret, 1) if (yt_ret is not None and median_yt_ret is not None) else None
        yt_v30 = y.get("views_30d")
        if yt_v30 is not None and median_yt_views_30d and median_yt_views_30d > 0:
            view_ratio = round(yt_v30 / max(1.0, median_yt_views_30d), 2)
        else:
            view_ratio = round(yt_v / max(1.0, median_yt_views), 2) if median_yt_views > 0 else 1.0
        engaged_ratio = (
            round(yt_eng / max(1.0, median_yt_engaged), 2)
            if (yt_eng is not None and median_yt_engaged and median_yt_engaged > 0)
            else None
        )
        eff_view_ratio = (
            0.80 * min(3.0, engaged_ratio) + 0.20 * min(3.0, view_ratio)
            if engaged_ratio is not None
            else min(3.0, view_ratio)
        )
        engaged_rate_pct = (
            round((yt_eng / yt_v) * 100.0, 1)
            if (yt_eng is not None and yt_v > 0)
            else None
        )
        ig_share_rate = round((ig_sh / ig_r) * 100.0, 2) if (ig_r and ig_r > 0) else 0.0
        yt_share_denom = yt_eng if (yt_eng and yt_eng > 0) else (yt_v30 if (yt_v30 and yt_v30 > 0) else yt_v)
        yt_share_rate = round((yt_sh / yt_share_denom) * 100.0, 2) if yt_share_denom > 0 else 0.0
        ret_component = yt_ret if yt_ret is not None else (median_yt_ret if median_yt_ret is not None else 50.0)
        comp_score = round(
            min(
                100.0,
                ret_component * 0.45
                + eff_view_ratio * 20.0
                + min(25.0, save_rate * 5.0 + ig_share_rate * 5.0 + yt_share_rate * 4.0 + ig_eng_rate * 1.5),
            ),
            1,
        )

        yt_title = y.get("title") or h.get("youtube_title", "")
        clip_rec = {
            "id": h.get("id"),
            "timestamp": h.get("timestamp"),
            "recency_weight": w,
            "creator": h.get("creator") or y.get("creator") or g.get("creator") or _infer_creator(yt_title, channels),
            topic_field: h.get("topic") or y.get("topic") or g.get("topic") or _infer_topic(yt_title, topic_keywords),
            "duration_sec": dur,
            "duration_bucket": bucket_name,
            "render_mode": mode_name,
            "hook1": h.get("hook1", ""),
            "yt_title": yt_title,
            "yt_views": yt_v,
            "yt_engaged_views": yt_eng,
            "yt_engaged_rate_pct": engaged_rate_pct,
            "yt_engaged_vs_median": engaged_ratio,
            "yt_views_vs_median": view_ratio,
            "yt_avg_view_pct": yt_ret,
            "yt_retention_lift_pct": ret_lift,
            "yt_avg_view_sec": y.get("avg_view_sec"),
            "ig_views": ig_v,
            "ig_reach": ig_r,
            "ig_saved": ig_saved,
            "ig_shares": ig_sh,
            "ig_likes": ig_likes,
            "ig_comments": ig_comm,
            "ig_save_rate_pct": save_rate,
            "ig_engagement_rate_pct": ig_eng_rate,
            "total_saves_plus_shares": total_ss,
            "composite_score": comp_score,
            "pred_appeal_score": h.get("appeal_score"),
            "pred_retention_score": h.get("retention_score"),
            "pred_sharing_score": h.get("sharing_score"),
        }
        matched_clips.append(clip_rec)

        if yt_title:
            (short_title_rows if len(yt_title) <= 45 else long_title_rows).append(clip_rec)
        (hooked_rows if h.get("hook1") else unhooked_rows).append(clip_rec)

        for agg, key in ((dur_agg, bucket_name), (mode_agg, mode_name)):
            agg[key]["clips"] += 1
            if y:
                agg[key]["yt_measured"] += 1
                agg[key]["yt_views"] += yt_v
            if ig_v is not None:
                agg[key]["ig_measured"] += 1
                agg[key]["ig_views"] += ig_v
            # Only fold measured clips into weighted score averages so missing platform fetches don't skew them.
            if y or ig_v is not None:
                agg[key]["w_sum"] += w
                agg[key]["w_score"] += comp_score * w
            agg[key]["saves_shares"] += total_ss
            if yt_ret is not None:
                agg[key]["ret_pcts"].append(yt_ret)
            if ret_lift is not None:
                agg[key]["lifts"].append(ret_lift)

    def _summarize_bucket(agg: dict, label_key: str) -> list[dict]:
        rows = [
            {
                label_key: k,
                "clips": v["clips"],
                "yt_measured_clips": v["yt_measured"],
                "ig_measured_clips": v["ig_measured"],
                "yt_confidence": _confidence_label(v["yt_measured"]),
                "ig_confidence": _confidence_label(v["ig_measured"]),
                "confidence": _confidence_label(max(v["yt_measured"], v["ig_measured"])),
                "weighted_composite_score": round(v["w_score"] / v["w_sum"], 1) if v["w_sum"] > 0 else None,
                "avg_yt_views": round(v["yt_views"] / v["yt_measured"], 1) if v["yt_measured"] > 0 else None,
                "avg_ig_views": round(v["ig_views"] / v["ig_measured"], 1) if v["ig_measured"] > 0 else None,
                "avg_saves_plus_shares": round(v["saves_shares"] / max(1, v["clips"]), 2),
                "total_saves_plus_shares": v["saves_shares"],
                "avg_yt_retention_pct": round(sum(v["ret_pcts"]) / len(v["ret_pcts"]), 1) if v["ret_pcts"] else None,
                "avg_retention_lift_pct": round(sum(v["lifts"]) / len(v["lifts"]), 1) if v["lifts"] else None,
            }
            for k, v in agg.items()
            if k not in ("unknown", "untracked")
        ]
        rows.sort(
            key=lambda x: (
                1 if x["clips"] >= 2 else 0,
                x["weighted_composite_score"] if x["weighted_composite_score"] is not None else -1.0,
                x["avg_saves_plus_shares"],
                x["avg_yt_retention_pct"] or 0.0,
            ),
            reverse=True,
        )
        return rows

    duration_perf = _summarize_bucket(dur_agg, "duration_bucket")
    mode_perf = _summarize_bucket(mode_agg, "render_mode")

    def _group_stats(grp: list[dict]) -> dict:
        rets = [x["yt_avg_view_pct"] for x in grp if x.get("yt_avg_view_pct") is not None]
        return {
            "clips": len(grp),
            "confidence": _confidence_label(len(grp)),
            "avg_yt_views": round(sum(x["yt_views"] for x in grp) / len(grp), 1) if grp else None,
            "avg_yt_retention_pct": round(sum(rets) / len(rets), 1) if rets else None,
            "avg_composite_score": round(sum(x["composite_score"] for x in grp) / len(grp), 1) if grp else None,
        }

    pattern_correlations = {
        "title_length": {"short_<=45": _group_stats(short_title_rows), "long_>45": _group_stats(long_title_rows)},
        "opening_hook": {"with_hook1": _group_stats(hooked_rows), "without_hook1": _group_stats(unhooked_rows)},
    }

    recent_creators_set = {h.get("creator", "") for h in enriched_hist[-3:] if h.get("creator")}
    eligible_creators = [c["creator"] for c in channels if c["creator"] not in recent_creators_set]

    trends_detected: list[str] = []
    adaptations: list[str] = []
    target_duration = preset.get("default_target_duration", "16-24s")
    bucket_meta = {b["name"]: b for b in dur_buckets}
    if duration_perf:
        best_dur = duration_perf[0]
        binfo = bucket_meta.get(best_dur["duration_bucket"], {})
        dur_measured = max(best_dur.get("yt_measured_clips") or 0, best_dur.get("ig_measured_clips") or 0)
        if dur_measured >= 10:
            target_duration = binfo.get("target_range", target_duration)
        lift_note = f", lift={best_dur['avg_retention_lift_pct']:+.1f}% vs median" if best_dur.get("avg_retention_lift_pct") is not None else ""
        trends_detected.append(
            f"Duration '{best_dur['duration_bucket']}' leads composite score ({best_dur['weighted_composite_score']}; "
            f"n={best_dur['clips']}, measured={dur_measured}, confidence={best_dur['confidence']}{lift_note})."
        )
        if dur_measured >= 10 and binfo.get("rule"):
            adaptations.append(binfo["rule"])

    if mode_perf:
        best_mode = mode_perf[0]
        mode_measured = max(best_mode.get("yt_measured_clips") or 0, best_mode.get("ig_measured_clips") or 0)
        trends_detected.append(
            f"Framing '{best_mode['render_mode']}' (n={best_mode['clips']}, measured={mode_measured}, confidence={best_mode['confidence']}) "
            f"leads composite score ({best_mode['weighted_composite_score']}, avg YT={best_mode['avg_yt_views']}, avg IG={best_mode['avg_ig_views']})."
        )
        if mode_measured >= 10:
            adaptations.append(f"Favor --mode {best_mode['render_mode']} when source framing supports it cleanly.")

    matched_with_ret = [m for m in matched_clips if m.get("yt_avg_view_pct") is not None]
    if matched_with_ret and median_yt_ret is not None:
        lagging = [m for m in matched_with_ret if (m.get("yt_retention_lift_pct") or 0.0) <= -10.0]
        if lagging:
            worst = min(lagging, key=lambda x: x["yt_avg_view_pct"])
            trends_detected.append(
                f"{len(lagging)}/{len(matched_with_ret)} measured Shorts trailed channel median retention ({median_yt_ret}%) by >=10 pts "
                f"(lowest: {worst['id']} @ {worst['yt_avg_view_pct']}%)."
            )
            adaptations.append("Tighten the 0.0-3.5s curiosity hook and trim any slow setup before speech/action starts.")

    st_s, lt_s = pattern_correlations["title_length"]["short_<=45"], pattern_correlations["title_length"]["long_>45"]
    if st_s["clips"] >= 3 and lt_s["clips"] >= 3 and st_s["avg_yt_views"] is not None and lt_s["avg_yt_views"] is not None:
        winner = "<=45 char" if st_s["avg_yt_views"] >= lt_s["avg_yt_views"] else ">45 char"
        trends_detected.append(
            f"Title length split: <=45 chars avg {st_s['avg_yt_views']} YT views (n={st_s['clips']}) vs >45 chars avg {lt_s['avg_yt_views']} (n={lt_s['clips']})."
        )
        adaptations.append(f"Lean toward {winner} YT titles matching your higher-performing group.")

    zero_yt_recent = sum(1 for r in yt_rows[:10] if int(r.get("views") or 0) == 0)
    if zero_yt_recent >= 3:
        trends_detected.append(
            f"WARNING: {zero_yt_recent}/{min(10, len(yt_rows))} recent YouTube Shorts have 0 views — check YT Studio 'Shown in feed' "
            "and Oct 2026 originality/reused-content eligibility before uploading more unmodified clips."
        )
        adaptations.append("Add distinct commentary/context and full-bleed framing (zero blur bars); verify 'Shown in feed' in Studio.")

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

    extra_analytics = highlights.compute_extra_analytics(matched_clips, topic_field=topic_field)
    human_feedback = highlights.load_human_feedback(BASE_DIR)
    if human_feedback["recent_rejection_reasons"]:
        adaptations.append("Avoid rejected clip patterns: " + "; ".join(human_feedback["recent_rejection_reasons"][-3:]))

    adaptation_playbook = {
        "target_duration_sec": target_duration,
        "channel_baselines": {
            "median_yt_views": median_yt_views,
            "p25_yt_views": p25_yt_views,
            "median_yt_engaged_views": median_yt_engaged,
            "median_yt_retention_pct": median_yt_ret,
            "avg_ig_views": avg_ig_views,
        },
        "pattern_correlations": pattern_correlations,
        "hook_style_performance": extra_analytics["hook_style_performance"],
        "platform_split_performance": extra_analytics["platform_split_performance"],
        "human_feedback_summary": human_feedback,
        "eligible_creators_not_in_last_3": eligible_creators,
        "recommended_creators_priority": [
            c["creator"] for c in creator_rank if c["creator"] in eligible_creators
        ] + [c for c in eligible_creators if c not in {x["creator"] for x in creator_rank}],
        "trends_detected": trends_detected,
        "adaptation_rules_for_next_clip": adaptations,
    }

    cal_rows = [m for m in matched_clips if m.get("pred_retention_score") is not None and m.get("yt_avg_view_pct") is not None]
    mean_abs_diff = round(sum(abs(float(m["pred_retention_score"]) - float(m["yt_avg_view_pct"])) for m in cal_rows) / len(cal_rows), 1) if cal_rows else None
    reranker_calibration = {
        "measured_clips": len(cal_rows),
        "avg_predicted_retention": round(sum(float(m["pred_retention_score"]) for m in cal_rows) / len(cal_rows), 1) if cal_rows else None,
        "avg_actual_retention_pct": round(sum(float(m["yt_avg_view_pct"]) for m in cal_rows) / len(cal_rows), 1) if cal_rows else None,
        "mean_abs_error_pts": mean_abs_diff,
        "mean_abs_diff_pts": mean_abs_diff,
        "metric_note": "Directional comparison only: LLM 0-100 retention_score is subjective, not calibrated to YouTube averageViewPercentage.",
    }
    result = {
        "niche": preset.get("niche", "custom"),
        "analytics_lag_note": "YouTube Analytics v2 typically lags 48-72h; very recent uploads may show incomplete retention/engagedViews.",
        "reranker_calibration": reranker_calibration,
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
        "game_performance": extra_analytics["game_or_topic_comparison"],
        "hook_style_performance": extra_analytics["hook_style_performance"],
        "platform_split_performance": extra_analytics["platform_split_performance"],
        "duration_bucket_performance": duration_perf,
        "render_mode_performance": mode_perf,
        "matched_clip_performance": sorted(
            matched_clips,
            key=lambda x: (x["composite_score"], x["total_saves_plus_shares"], (x["yt_avg_view_pct"] or 0.0)),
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
    try:
        db = discovery.load_creator_db(BASE_DIR, seed_channels=channels)
        discovery.sync_creator_performance(db, result, hist)
        discovery.save_creator_db(BASE_DIR, db)
    except Exception:
        pass
    return result


def _format_scout_json(payload: dict, *, summary: bool = False, top_n: int = 0, compact: bool = False, mode: str = "scout") -> str:
    """Apply token-saving --summary / --top / --compact transforms without mutating in-memory objects."""
    out = dict(payload)
    if mode == "multi_signal" and (summary or top_n > 0):
        cap = top_n if top_n > 0 else 5
        fused = out.get("fused_highlights") or []
        trimmed_fused = []
        for c in fused[:cap]:
            cc = dict(c)
            if summary and cc.get("snippet"):
                cc["snippet"] = str(cc["snippet"])[:320]
            trimmed_fused.append(cc)
        out["fused_highlights"] = trimmed_fused
        if summary:
            for k in ("heatmap_peaks", "chat_peaks", "transcript_peaks", "audio_peaks"):
                if out.get("fused_highlights") and k in out:
                    out[k] = f"omitted in --summary ({len(out[k] or [])} items)"
            rr = out.get("rerank")
            if isinstance(rr, dict) and rr.get("reranked"):
                rr2 = dict(rr)
                rr2.pop("agent_prompt", None)
                out["rerank"] = rr2
    elif mode == "scout" and (summary or top_n > 0):
        cap = top_n if top_n > 0 else 3
        if summary and isinstance(out.get("own_performance_feedback"), dict):
            pf = dict(out["own_performance_feedback"])
            for heavy in ("matched_clip_performance", "recent_youtube_shorts", "recent_ig_reels", "top_creators_ranked", "top_topics_ranked"):
                pf.pop(heavy, None)
            out["own_performance_feedback"] = pf
        feeds = []
        for f in (out.get("official_creator_feeds") or []):
            ff = dict(f)
            feed_key = "uploads" if "uploads" in ff else "entries"
            ents = []
            for e in (ff.get(feed_key) or [])[:cap]:
                ee = dict(e)
                if summary and not ee.get("used_segments"):
                    ee.pop("used_segments", None)
                ents.append(ee)
            ff[feed_key] = ents
            feeds.append(ff)
        out["official_creator_feeds"] = feeds
        sig_out = {}
        for q, obj in (out.get("trend_signals_discovery_only") or {}).items():
            if isinstance(obj, dict) and "results" in obj:
                o2 = dict(obj)
                o2["results"] = (obj.get("results") or [])[:cap]
                sig_out[q] = o2
            else:
                sig_out[q] = obj
        out["trend_signals_discovery_only"] = sig_out
    elif mode == "feed" and top_n > 0:
        out["entries"] = (out.get("entries") or [])[:top_n]
    elif mode == "stats" and summary:
        for heavy in ("matched_clip_performance", "recent_youtube_shorts", "recent_ig_reels"):
            out.pop(heavy, None)

    if compact:
        return json.dumps(out, separators=(",", ":"), ensure_ascii=False)
    return json.dumps(out, indent=2)


def main() -> int:
    parser = argparse.ArgumentParser(description="ClipForge Daily Trend Scout & Performance Adaptation Engine")
    parser.add_argument("--preset", default="", help="Preset name ('gaming', 'podcast') or path to custom preset JSON")
    parser.add_argument("--feed-url", help="Inspect a specific official creator YouTube /videos|/streams or Twitch /videos URL")
    parser.add_argument("--transcript-peaks", help="Score multi-signal retention windows in an official YouTube video")
    parser.add_argument("--multi-signal", help="Fuse YouTube heatmap, live-chat bursts, transcript & optional --media audio peaks")
    parser.add_argument("--rerank", action="store_true", help="Rerank --multi-signal candidates via local Ollama / configured LLM")
    parser.add_argument("--media", default="", help="Optional local media file path for audio RMS fusion with --multi-signal")
    parser.add_argument("--sub-lang", default="", help="Subtitle language(s) for highlight & caption extraction (default: en; e.g. hi,en)")
    parser.add_argument("--discover", action="store_true", help="Discover rising Twitch/YouTube creators & clips and update creators_db.json")
    parser.add_argument("--audio-peaks", help="Score FFmpeg RMS loudness/reaction peaks in a local video/audio file")
    parser.add_argument("--verify-channels", action="store_true", help="Verify preset official_channels return matching YouTube channel IDs")
    parser.add_argument("--performance-stats", action="store_true", help="Fetch live YouTube Data+Analytics & IG Insights stats")
    parser.add_argument("--min-duration", type=int, default=-1, help="Override minimum source length in seconds")
    parser.add_argument("--limit", type=int, default=4, help="Entries per feed/query")
    parser.add_argument("--summary", action="store_true", help="Trim verbose/raw arrays for token-efficient agent runs")
    parser.add_argument("--top", type=int, default=0, help="Keep only top N candidates/entries per feed or query")
    parser.add_argument("--compact", action="store_true", help="Emit minified single-line JSON output (saves LLM context tokens)")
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
        print(_format_scout_json(fetch_own_performance_feedback(hist, preset=preset), summary=args.summary, top_n=args.top, compact=args.compact, mode="stats"))
        return 0

    if args.discover:
        perf = fetch_own_performance_feedback(hist, preset=preset)
        q_strs = [q[1] for q in preset.get("discovery_queries", []) if len(q) >= 2]
        res = discovery.run_discovery_cycle(
            BASE_DIR,
            seed_channels=channels,
            queries=q_strs,
            perf_feedback=perf,
            hist=hist,
            niche=preset.get("niche", "gaming"),
            min_duration=max(60, min_dur),
        )
        print(json.dumps(res, indent=2))
        return 0

    if args.multi_signal:
        auto_rr = args.rerank or os.getenv("CLIPFORGE_AUTO_RERANK", "").strip().lower() in ("1", "true", "yes")
        res = find_multi_signal_highlights(args.multi_signal, used_segments, preset=preset, media_path=args.media, sub_lang=args.sub_lang, rerank=auto_rr)
        print(_format_scout_json(res, summary=args.summary, top_n=args.top, compact=args.compact, mode="multi_signal"))
        return 1 if res.get("error") else 0

    if args.transcript_peaks:
        print(json.dumps(find_transcript_peaks(args.transcript_peaks, used_segments, preset=preset), indent=2))
        return 0

    if args.audio_peaks:
        print(json.dumps(find_audio_peaks(args.audio_peaks, preset=preset), indent=2))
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
        print(_format_scout_json({
            "feed_url": args.feed_url,
            "channel": data.get("channel") or data.get("uploader") or data.get("title"),
            "channel_id": data.get("channel_id"),
            "entries": entries,
        }, summary=args.summary, top_n=args.top, compact=args.compact, mode="feed"))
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

    print(_format_scout_json({
        "date": datetime.now().strftime("%Y-%m-%d"),
        "niche": preset.get("niche", "custom"),
        "sourcing_rule": "ALWAYS download raw footage ONLY from the creator's, streamer's, or podcast's official original channel/VOD — NEVER from third-party clip/reaction/compilation channels.",
        "recent_posts_count": len(hist),
        "avoid_back_to_back_creators": recent_creators,
        f"avoid_back_to_back_{topic_key}s": recent_topics,
        "own_performance_feedback": perf_feedback,
        "official_creator_feeds": official_sources,
        "trend_signals_discovery_only": trend_signals,
    }, summary=args.summary, top_n=args.top, compact=args.compact, mode="scout"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
