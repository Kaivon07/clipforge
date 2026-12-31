#!/usr/bin/env python3
"""
ClipForge Dynamic Creator & Game Discovery + Creator Database Engine.

Features:
  - Persistent creators_db.json tracking watchlist + newly discovered creators,
    games, permission/campaign eligibility status, and rolling YT/IG performance.
  - Optional Twitch Helix API discovery (/helix/games/top, /helix/streams,
    /helix/clips) using client-credentials OAuth (zero polling daemon needed).
  - YouTube creator discovery (uses yt-dlp metadata search; no YouTube Data API calls here).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
from dotenv import load_dotenv

CLIP_REPOST_PENALTY_RE = re.compile(
    r"\b(clips|highlights|moments|vods|fanpage|archive|reupload|daily dose|compilation|best of|stream moments)\b",
    re.I,
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def load_creator_db(base_dir: Path, seed_channels: list[dict] | None = None) -> dict:
    """Load creators_db.json and seed any missing watchlist/official channels. Fails closed on corrupt JSON."""
    db_path = base_dir / "creators_db.json"
    if db_path.exists():
        try:
            db = json.loads(db_path.read_text(encoding="utf-8"))
            if not isinstance(db, dict):
                raise ValueError("creators_db.json root must be a JSON object")
        except Exception as exc:
            raise RuntimeError(
                f"Malformed creators_db.json at {db_path} ({exc}). "
                "Refusing to overwrite blocked/approved creator records — restore or fix the file manually."
            ) from exc
    else:
        db = {"version": 1, "creators": {}, "games": {}}

    db.setdefault("version", 1)
    db.setdefault("creators", {})
    db.setdefault("games", {})

    if not seed_channels and (base_dir / "creators.json").exists():
        try:
            seed_channels = json.loads((base_dir / "creators.json").read_text(encoding="utf-8")).get("official_channels", [])
        except Exception:
            seed_channels = []

    for ch in seed_channels or []:
        name = (ch.get("creator") or "").strip()
        if not name:
            continue
        key = name.lower()
        existing = db["creators"].get(key)
        twitch_url = ch.get("twitch") or ""
        t_match = re.search(r"twitch\.tv/([A-Za-z0-9_]+)", twitch_url)
        twitch_login = t_match.group(1).lower() if t_match else ""
        if not existing:
            db["creators"][key] = {
                "creator": name,
                "bucket": ch.get("bucket", "streamers"),
                "tier": "publisher" if ch.get("bucket") == "publishers" else "watchlist",
                "channel_id": ch.get("channel_id", ""),
                "twitch_login": twitch_login,
                "feeds": ch.get("feeds", []),
                "permission_status": "official_feed",
                "campaign_tags": [],
                "games": [],
                "clips_posted": 0,
                "avg_yt_views": 0.0,
                "avg_ig_views": 0.0,
                "avg_retention_pct": None,
                "discovery_score": 60.0,
                "last_scouted_at": None,
                "last_posted_at": None,
            }
        else:
            if not existing.get("channel_id") and ch.get("channel_id"):
                existing["channel_id"] = ch["channel_id"]
            if not existing.get("twitch_login") and twitch_login:
                existing["twitch_login"] = twitch_login
            if ch.get("feeds") and not existing.get("feeds"):
                existing["feeds"] = ch["feeds"]
    return db


def save_creator_db(base_dir: Path, db: dict) -> Path:
    db_path = base_dir / "creators_db.json"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    db["updated_at"] = _now_iso()
    payload = json.dumps(db, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".creators_db_", suffix=".tmp", dir=str(db_path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, db_path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return db_path


def upsert_discovered_creator(
    db: dict,
    *,
    name: str,
    platform: str,
    channel_id: str = "",
    twitch_login: str = "",
    feeds: list[str] | None = None,
    game: str = "",
    tier: str = "rising",
    discovery_score: float = 50.0,
    viewer_count: int = 0,
    permission_status: str = "unverified_discovery",
) -> dict:
    key = name.strip().lower()
    if not key:
        return {}
    existing = db["creators"].get(key)
    if (
        isinstance(existing, dict)
        and channel_id
        and existing.get("channel_id")
        and str(existing["channel_id"]).strip() != str(channel_id).strip()
    ):
        # Never merge a different channel_id (e.g., impersonator with same display name) into an existing creator.
        key = f"{key}:{channel_id.strip().lower()}"
    rec = db["creators"].setdefault(
        key,
        {
            "creator": name.strip(),
            "bucket": "discovered",
            "tier": tier,
            "channel_id": channel_id,
            "twitch_login": twitch_login.lower(),
            "feeds": feeds or [],
            "permission_status": permission_status,
            "campaign_tags": [],
            "games": [],
            "clips_posted": 0,
            "avg_yt_views": 0.0,
            "avg_ig_views": 0.0,
            "avg_retention_pct": None,
            "discovery_score": round(discovery_score, 1),
            "last_scouted_at": _now_iso(),
            "last_posted_at": None,
        },
    )
    if channel_id and not rec.get("channel_id"):
        rec["channel_id"] = channel_id
    if twitch_login and not rec.get("twitch_login"):
        rec["twitch_login"] = twitch_login.lower()
    for f in feeds or []:
        if f not in rec.get("feeds", []):
            rec.setdefault("feeds", []).append(f)
    if game and game not in rec.get("games", []):
        rec.setdefault("games", []).append(game)
    rec["discovery_score"] = round(max(float(rec.get("discovery_score") or 0.0), discovery_score), 1)
    if viewer_count:
        rec["last_viewer_count"] = viewer_count
    rec["platform_hint"] = platform
    rec["last_scouted_at"] = _now_iso()
    return rec


def approve_creator(
    base_dir: Path,
    creator_name: str,
    status: str = "creator_approved",
    evidence: dict | None = None,
) -> bool:
    """Explicitly promote/block a creator's permission_status in creators_db.json.

    Optional `evidence` records reuse-rights metadata separately from discovery state
    (granted_by, scope, platforms, expires_at, reference_url, notes).
    """
    if status not in ("official_feed", "creator_approved", "campaign_eligible", "blocked", "unverified_discovery"):
        raise ValueError(f"Unsupported permission status: {status}")
    db = load_creator_db(base_dir)
    key = creator_name.strip().lower()
    if key not in db["creators"]:
        return False
    rec = db["creators"][key]
    rec["permission_status"] = status
    if evidence:
        clean_ev = {
            k: str(evidence[k]).strip()
            for k in ("granted_by", "scope", "platforms", "expires_at", "reference_url", "notes")
            if evidence.get(k) not in (None, "")
        }
        if clean_ev:
            clean_ev["recorded_at"] = _now_iso()
            rec["permission_evidence"] = clean_ev
    elif status in ("official_feed", "unverified_discovery", "blocked"):
        # Downgrading/revoking clears stale reuse evidence so pending items cannot keep using it.
        rec.pop("permission_evidence", None)
    save_creator_db(base_dir, db)
    return True


def _verified_official_ids(db: dict) -> set[str]:
    """Only treat seed official watchlist/publisher feeds and explicitly approved creators as verified (ignore legacy auto-labeled scraped entries)."""
    explicit = {"creator_approved", "campaign_eligible"}
    seed_tiers = {"watchlist", "publisher"}
    return {
        str(rec.get("channel_id") or "")
        for rec in db.get("creators", {}).values()
        if rec.get("channel_id")
        and (
            rec.get("permission_status") in explicit
            or (rec.get("permission_status") == "official_feed" and rec.get("tier") in seed_tiers)
        )
    }


def sync_creator_performance(db: dict, perf_feedback: dict, hist: list[dict]) -> dict:
    """Fold observed YT/IG analytics into creators_db.json for creators & games."""
    last_post_by_creator: dict[str, str] = {}
    for h in hist:
        cr = (h.get("creator") or "").strip().lower()
        ts = h.get("timestamp") or h.get("date")
        if cr and ts:
            last_post_by_creator[cr] = ts

    for row in perf_feedback.get("top_creators_ranked", []):
        cr_name = (row.get("creator") or "").strip()
        key = cr_name.lower()
        if not key:
            continue
        rec = db["creators"].setdefault(
            key,
            {
                "creator": cr_name,
                "bucket": "streamers",
                "tier": "watchlist",
                "channel_id": "",
                "twitch_login": "",
                "feeds": [],
                "permission_status": "unverified_discovery",
                "campaign_tags": [],
                "games": [],
                "clips_posted": 0,
                "avg_yt_views": 0.0,
                "avg_ig_views": 0.0,
                "avg_retention_pct": None,
                "discovery_score": 60.0,
                "last_scouted_at": _now_iso(),
                "last_posted_at": None,
            },
        )
        rec["clips_posted"] = int(row.get("clips") or row.get("clips_count") or rec.get("clips_posted", 0))
        rec["avg_yt_views"] = row.get("avg_yt_views", 0.0)
        rec["avg_ig_views"] = row.get("avg_ig_views", 0.0)
        if row.get("avg_yt_retention_pct") is not None:
            rec["avg_retention_pct"] = row["avg_yt_retention_pct"]
        if key in last_post_by_creator:
            rec["last_posted_at"] = last_post_by_creator[key]

    for g in perf_feedback.get("game_performance") or perf_feedback.get("top_topics_ranked") or []:
        gname = (g.get("game") or g.get("topic") or "").strip()
        if not gname:
            continue
        db["games"][gname.lower()] = {
            "game": gname,
            "clips_count": int(g.get("clips") or g.get("clips_count") or 0),
            "avg_yt_views": g.get("avg_yt_views", 0.0),
            "avg_ig_views": g.get("avg_ig_views", 0.0),
            "avg_yt_retention_pct": g.get("avg_yt_retention_pct"),
            "composite_score": g.get("avg_score", 0.0),
            "updated_at": _now_iso(),
        }
    return db


def _get_twitch_token(base_dir: Path) -> tuple[str | None, str | None, str | None]:
    load_dotenv(base_dir / ".env", override=True)
    cid = os.getenv("TWITCH_CLIENT_ID", "").strip()
    csec = os.getenv("TWITCH_CLIENT_SECRET", "").strip()
    tok = os.getenv("TWITCH_APP_TOKEN", "").strip()
    if cid and tok:
        return cid, tok, None
    if not (cid and csec):
        return None, None, "TWITCH_CLIENT_ID / TWITCH_CLIENT_SECRET not configured in .env (optional)"
    try:
        r = requests.post(
            "https://id.twitch.tv/oauth2/token",
            data={"client_id": cid, "client_secret": csec, "grant_type": "client_credentials"},
            timeout=15,
        )
        r.raise_for_status()
        access = r.json().get("access_token")
        return cid, access, (None if access else "Empty Twitch OAuth response")
    except Exception as exc:
        return cid, None, f"Twitch OAuth error: {exc}"


def discover_twitch_rising_and_clips(base_dir: Path, db: dict, limit_games: int = 5) -> dict:
    """
    Lightweight Twitch Helix discovery (no continuous recording needed):
      1. Top trending gaming categories
      2. Rising mid-tier live streams (400..30,000 viewers)
      3. High-velocity viewer-created Twitch Clips (exact offsets & view counts)
    """
    cid, tok, err = _get_twitch_token(base_dir)
    if not (cid and tok):
        return {"enabled": False, "note": err or "Twitch discovery disabled", "top_games": [], "rising_streams": [], "trending_clips": []}

    hdrs = {"Client-Id": cid, "Authorization": f"Bearer {tok}"}
    out: dict = {"enabled": True, "discovery_basis": "mid_tier_concurrent_viewers_not_growth", "top_games": [], "rising_streams": [], "trending_clips": []}
    try:
        g_resp = requests.get("https://api.twitch.tv/helix/games/top", headers=hdrs, params={"first": limit_games + 3}, timeout=15)
        g_resp.raise_for_status()
        games = [g for g in g_resp.json().get("data", []) if g.get("name", "").lower() not in {"just chatting", "music", "art", "asmr"}]
        games = games[:limit_games]
        out["top_games"] = [{"id": g["id"], "name": g["name"]} for g in games]

        started_after = (datetime.now(timezone.utc) - timedelta(hours=48)).strftime("%Y-%m-%dT%H:%M:%SZ")
        seen_logins: set[str] = set()

        for g in games:
            gid, gname = g["id"], g["name"]
            s_resp = requests.get(
                "https://api.twitch.tv/helix/streams",
                headers=hdrs,
                params={"game_id": gid, "language": "en", "first": 15},
                timeout=15,
            )
            if s_resp.ok:
                for st in s_resp.json().get("data", []):
                    viewers = int(st.get("viewer_count") or 0)
                    login = (st.get("user_login") or "").lower()
                    uname = st.get("user_name") or login
                    if not login or login in seen_logins or viewers < 400 or viewers > 35000:
                        continue
                    seen_logins.add(login)
                    # Sweet-spot bell curve in log-viewer space peaking around ~4.5k viewers (1.5k-12k band).
                    import math
                    log_dist = abs(math.log10(max(1, viewers)) - math.log10(4500.0))
                    score = round(max(35.0, min(95.0, 95.0 - log_dist * 35.0)), 1)
                    stream_url = f"https://www.twitch.tv/{login}/videos"
                    upsert_discovered_creator(
                        db,
                        name=uname,
                        platform="twitch",
                        twitch_login=login,
                        feeds=[stream_url],
                        game=gname,
                        tier="rising",
                        discovery_score=score,
                        viewer_count=viewers,
                    )
                    out["rising_streams"].append({
                        "creator": uname,
                        "twitch_login": login,
                        "game": gname,
                        "viewer_count": viewers,
                        "title": st.get("title", ""),
                        "vods_url": stream_url,
                        "discovery_score": score,
                    })

            c_resp = requests.get(
                "https://api.twitch.tv/helix/clips",
                headers=hdrs,
                params={"game_id": gid, "started_at": started_after, "first": 8},
                timeout=15,
            )
            if c_resp.ok:
                for cl in c_resp.json().get("data", []):
                    dur = float(cl.get("duration") or 0.0)
                    if dur < 10.0 or dur > 48.0:
                        continue
                    views = int(cl.get("view_count") or 0)
                    bname = cl.get("broadcaster_name") or ""
                    created_at_s = str(cl.get("created_at") or "").strip()
                    age_hours = 24.0
                    if created_at_s:
                        try:
                            ct = datetime.fromisoformat(created_at_s.replace("Z", "+00:00"))
                            age_hours = max(0.5, (datetime.now(timezone.utc) - ct).total_seconds() / 3600.0)
                        except ValueError:
                            age_hours = 24.0
                    views_per_hour = round(views / age_hours, 2)
                    out["trending_clips"].append({
                        "clip_id": cl.get("id"),
                        "broadcaster_id": str(cl.get("broadcaster_id") or "").strip(),
                        "broadcaster_login": "",
                        "creator": bname,
                        "game": gname,
                        "title": cl.get("title", ""),
                        "url": cl.get("url", ""),
                        "video_id": cl.get("video_id", ""),
                        "vod_offset": cl.get("vod_offset"),
                        "duration": dur,
                        "view_count": views,
                        "views_per_hour": views_per_hour,
                        "created_at": created_at_s,
                        "language": cl.get("language", ""),
                    })

        # Resolve broadcaster_login via batched /helix/users lookups so callers get official channel logins.
        bids = sorted({str(c.get("broadcaster_id") or "").strip() for c in out["trending_clips"] if c.get("broadcaster_id")})
        id_to_login: dict[str, str] = {}
        for i in range(0, len(bids), 100):
            try:
                u_resp = requests.get(
                    "https://api.twitch.tv/helix/users",
                    headers=hdrs,
                    params=[("id", bid) for bid in bids[i : i + 100]],
                    timeout=15,
                )
                if u_resp.ok:
                    for u in u_resp.json().get("data", []):
                        uid = str(u.get("id") or "").strip()
                        ulogin = str(u.get("login") or "").strip().lower()
                        if uid and ulogin:
                            id_to_login[uid] = ulogin
            except Exception:
                pass
        for c in out["trending_clips"]:
            bid = str(c.get("broadcaster_id") or "").strip()
            if bid in id_to_login:
                c["broadcaster_login"] = id_to_login[bid]

        out["rising_streams"].sort(key=lambda x: x["discovery_score"], reverse=True)
        out["trending_clips"].sort(key=lambda x: (x.get("views_per_hour", 0.0), x["view_count"]), reverse=True)
        out["rising_streams"] = out["rising_streams"][:12]
        out["trending_clips"] = out["trending_clips"][:12]
    except Exception as exc:
        out["error"] = str(exc)
    return out


def discover_youtube_creators(
    base_dir: Path,
    db: dict,
    queries: list[str] | None = None,
    official_ids: set[str] | None = None,
    min_duration: int = 60,
    limit: int = 4,
) -> dict:
    """Discover high-velocity recent creator uploads/VODs in the active niche via yt-dlp."""
    ytdlp_bin = shutil.which("yt-dlp")
    base_cmd = [ytdlp_bin] if ytdlp_bin else [sys.executable, "-m", "yt_dlp"]
    search_terms = queries or [
        "trending gaming stream highlight today",
        "Marvel Rivals Valorant CS2 live clutch",
        "indie horror streamer funny reaction",
    ]
    candidates: list[dict] = []
    seen_ids: set[str] = set()
    now_ts = time.time()

    for q in search_terms[:3]:
        try:
            raw = subprocess.check_output(
                [*base_cmd, "--dump-single-json", "--flat-playlist", "--no-warnings", f"ytsearch{limit}:{q}"],
                text=True,
                stderr=subprocess.DEVNULL,
                timeout=35,
            )
            data = json.loads(raw or "{}")
            for e in data.get("entries", []) or []:
                vid = e.get("id")
                if not vid or vid in seen_ids:
                    continue
                seen_ids.add(vid)
                title = e.get("title") or ""
                channel = e.get("channel") or e.get("uploader") or ""
                cid = e.get("channel_id") or ""
                views = int(e.get("view_count") or 0)
                dur = float(e.get("duration") or 0.0)
                if dur and dur < max(60, int(min_duration)):
                    continue
                is_official = cid in (official_ids or set())
                name_clean = bool(channel and not CLIP_REPOST_PENALTY_RE.search(channel))
                if e.get("timestamp"):
                    age_hours = max(1.0, (now_ts - float(e["timestamp"])) / 3600.0)
                    velocity = round(views / age_hours, 1)
                else:
                    age_hours = 0.0
                    velocity = 0.0
                if name_clean and channel and cid:
                    upsert_discovered_creator(
                        db,
                        name=channel,
                        platform="youtube",
                        channel_id=cid,
                        feeds=[f"https://www.youtube.com/channel/{cid}/videos"],
                        tier="watchlist" if is_official else "discovered",
                        discovery_score=min(98.0, 40.0 + (velocity ** 0.32)),
                        permission_status="official_feed" if is_official else "unverified_discovery",
                    )
                candidates.append({
                    "video_id": vid,
                    "title": title,
                    "channel": channel,
                    "channel_id": cid,
                    "view_count": views,
                    "duration": dur,
                    "view_velocity_per_hr": velocity,
                    "is_verified_official": is_official,
                    "is_likely_original_creator": is_official or name_clean,
                    "url": e.get("url") or f"https://www.youtube.com/watch?v={vid}",
                    "query": q,
                })
        except Exception:
            continue

    candidates.sort(key=lambda x: (x["is_verified_official"], x["is_likely_original_creator"], x["view_velocity_per_hr"], x["view_count"]), reverse=True)
    return {"candidates": candidates[:12]}


discover_youtube_gaming = discover_youtube_creators


def run_discovery_cycle(
    base_dir: Path,
    seed_channels: list[dict] | None = None,
    queries: list[str] | None = None,
    perf_feedback: dict | None = None,
    hist: list[dict] | None = None,
    niche: str = "gaming",
    min_duration: int = 60,
) -> dict:
    db = load_creator_db(base_dir, seed_channels=seed_channels)
    if perf_feedback is not None:
        sync_creator_performance(db, perf_feedback, hist or [])
    official_ids = _verified_official_ids(db)
    twitch = (
        discover_twitch_rising_and_clips(base_dir, db)
        if niche == "gaming"
        else {"enabled": False, "note": f"Twitch discovery skipped for niche='{niche}'", "top_games": [], "rising_streams": [], "trending_clips": []}
    )
    youtube = discover_youtube_creators(base_dir, db, queries=queries, official_ids=official_ids, min_duration=min_duration)
    save_creator_db(base_dir, db)

    ranked_creators = sorted(
        (c for c in db["creators"].values() if c.get("permission_status") != "blocked"),
        key=lambda c: (
            c.get("tier") == "rising",
            float(c.get("avg_yt_views") or 0.0) + float(c.get("avg_ig_views") or 0.0),
            float(c.get("discovery_score") or 0.0),
        ),
        reverse=True,
    )
    return {
        "niche": niche,
        "min_duration": min_duration,
        "creator_db_count": len(db["creators"]),
        "games_tracked": len(db["games"]),
        "twitch": twitch,
        "youtube": youtube,
        "top_creators_in_db": ranked_creators[:15],
    }
