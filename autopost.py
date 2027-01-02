#!/usr/bin/env python3
"""
$0/month YouTube Shorts + Instagram Reels auto-publisher.
Includes:
  - Per-platform idempotency in queue.json (never double-uploads YT if IG fails, or vice versa)
  - Duplicate video/timestamp-range protection via post_history.json
  - Automatic Meta 60-day token exchange if META_APP_ID + META_APP_SECRET are set
  - 0-credit Netlify draft deploy-preview staging + automatic cleanup in finally:
  - Live credential checks (--check / --live-check) and Analytics/Insights (--stats)
"""

import argparse
import contextlib
import hashlib
import io
import ipaddress
import json
import os
import re
import signal
import sys
import tempfile
import time
import urllib.parse
import zipfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

try:
    import fcntl
except ImportError:
    fcntl = None  # type: ignore[assignment]
try:
    import msvcrt
except ImportError:
    msvcrt = None  # type: ignore[assignment]

import requests
from dotenv import load_dotenv
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaFileUpload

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
YT_SCOPES = [
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube.readonly",
    "https://www.googleapis.com/auth/yt-analytics.readonly",
]


def load_preset_defaults() -> dict:
    preset_val = os.getenv("CLIPFORGE_PRESET", "gaming").strip()
    custom_file = BASE_DIR / "creators.json"
    if custom_file.exists():
        try:
            return json.loads(custom_file.read_text(encoding="utf-8"))
        except Exception:
            pass
    p = Path(preset_val)
    if not p.exists():
        p = BASE_DIR / "presets" / f"{preset_val}.json"
    if p.exists():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"youtube_category_id": "22", "default_youtube_tags": ["shorts"], "topic_label": "topic"}


def _atomic_write_text(path: Path, payload: str, mode: int | None = None) -> None:
    """Write UTF-8 text atomically via same-directory temp file + fsync + optional mode + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        if mode is not None:
            os.chmod(tmp_name, mode)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _atomic_write_json(path: Path, data: object, mode: int | None = None) -> None:
    """Write JSON atomically via same-directory temp file + fsync + os.replace."""
    _atomic_write_text(path, json.dumps(data, indent=2) + "\n", mode=mode)


def _parse_bool_flag(val: object, default: bool = False) -> bool:
    if isinstance(val, bool):
        return val
    if val is None:
        return default
    if isinstance(val, str):
        low = val.strip().lower()
        if not low:
            return default
        if low in ("true", "1", "yes"):
            return True
        if low in ("false", "0", "no"):
            return False
    raise ValueError(f"Invalid boolean flag value: {val!r} (expected true/false)")


def load_config() -> dict:
    load_dotenv(BASE_DIR / ".env", override=True)
    ig_ver = os.getenv("IG_GRAPH_VERSION", "v27.0").strip()
    if not re.fullmatch(r"v\d+\.\d+", ig_ver):
        raise ValueError(f"Invalid IG_GRAPH_VERSION {ig_ver!r} (expected format like 'v27.0')")
    yt_privacy = os.getenv("YOUTUBE_PRIVACY", "private").strip().lower()
    if yt_privacy not in {"private", "unlisted", "public"}:
        raise ValueError(f"Invalid YOUTUBE_PRIVACY {yt_privacy!r} (expected 'private', 'unlisted', or 'public')")
    return {
        "yt_privacy": yt_privacy,
        "yt_made_for_kids": _parse_bool_flag(os.getenv("YOUTUBE_MADE_FOR_KIDS", "false"), default=False),
        "yt_secret": BASE_DIR / os.getenv("YOUTUBE_CLIENT_SECRET", "secrets/client_secret.json"),
        "yt_token": BASE_DIR / os.getenv("YOUTUBE_TOKEN_FILE", "secrets/youtube_token.json"),
        "ig_ver": ig_ver,
        "ig_user_id": os.getenv("IG_USER_ID", "").strip(),
        "ig_token": os.getenv("IG_ACCESS_TOKEN", "").strip(),
        "meta_app_id": os.getenv("META_APP_ID", "").strip(),
        "meta_app_secret": os.getenv("META_APP_SECRET", "").strip(),
        "netlify_token": os.getenv("NETLIFY_AUTH_TOKEN", "").strip(),
        "netlify_site_id": os.getenv("NETLIFY_SITE_ID", "").strip(),
        "netlify_base_url": os.getenv("NETLIFY_PUBLIC_BASE_URL", "").strip().rstrip("/"),
    }


def _redact(cfg: dict, text: object) -> str:
    """Scrub secret tokens and query-param tokens before logging or returning errors."""
    out = re.sub(r"(access_token|fb_exchange_token|input_token|refresh_token|client_secret)=[^&\s'\"]+", r"\1=[REDACTED]", str(text))
    out = re.sub(r'("(?:client_secret|refresh_token|access_token|api_key)"\s*:\s*")[^"]+"', r'\1[REDACTED]"', out, flags=re.I)
    out = re.sub(r"\bBearer\s+\S+", "Bearer [REDACTED]", out, flags=re.I)
    out = re.sub(r"\bya29\.[A-Za-z0-9._-]+", "[REDACTED_YT_TOKEN]", out)
    secret_vals = [cfg.get(k, "") for k in ("ig_token", "meta_app_secret", "netlify_token")]
    for env_k in ("TWITCH_CLIENT_SECRET", "CLIPFORGE_LLM_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY"):
        ev = os.getenv(env_k, "").strip()
        if len(ev) >= 6:
            secret_vals.append(ev)
    for val in secret_vals:
        if val and len(val) >= 6:
            out = out.replace(val, "[REDACTED]")
    return out


def _update_env_key(key: str, value: str) -> None:
    if "\n" in value or "\r" in value:
        raise ValueError(f"Refusing newline in .env value for {key}")
    env_path = BASE_DIR / ".env"
    if not env_path.exists():
        return
    text = env_path.read_text(encoding="utf-8")
    pattern = re.compile(rf"^{re.escape(key)}=.*$", re.MULTILINE)
    line = f"{key}={value}"
    if pattern.search(text):
        text = pattern.sub(lambda _m: line, text, count=1)
    else:
        text = text.rstrip() + f"\n{line}\n"
    _atomic_write_text(env_path, text, mode=0o600)


def maybe_exchange_meta_long_lived_token(cfg: dict) -> str:
    """Refresh Meta User tokens if short-lived (<10 days left) and app secret is present."""
    tok = cfg["ig_token"]
    app_id = cfg["meta_app_id"]
    app_secret = cfg["meta_app_secret"]
    ver = cfg["ig_ver"]
    if not (tok and app_id and app_secret):
        return tok

    app_tok = f"{app_id}|{app_secret}"
    dbg = requests.get(
        f"https://graph.facebook.com/{ver}/debug_token",
        params={"input_token": tok},
        headers={"Authorization": f"Bearer {app_tok}"},
        timeout=20,
    )
    if not dbg.ok:
        return tok
    info = dbg.json().get("data", {})
    exp_ts = info.get("expires_at", 0) or 0
    if exp_ts == 0:
        return tok

    days_left = (exp_ts - time.time()) / 86400.0
    if days_left > 10:
        return tok

    ex = requests.post(
        f"https://graph.facebook.com/{ver}/oauth/access_token",
        data={
            "grant_type": "fb_exchange_token",
            "client_id": app_id,
            "client_secret": app_secret,
            "fb_exchange_token": tok,
        },
        timeout=20,
    )
    if ex.ok and ex.json().get("access_token"):
        new_tok = ex.json()["access_token"]
        cfg["ig_token"] = new_tok
        _update_env_key("IG_ACCESS_TOKEN", new_tok)
        print("[Instagram] Refreshed & persisted 60-day long-lived token in .env.")
    return cfg["ig_token"]


def check_meta_token_expiry(cfg: dict) -> str:
    ver = cfg["ig_ver"]
    if cfg["meta_app_id"] and cfg["meta_app_secret"]:
        app_tok = f"{cfg['meta_app_id']}|{cfg['meta_app_secret']}"
        dbg = requests.get(
            f"https://graph.facebook.com/{ver}/debug_token",
            params={"input_token": cfg["ig_token"]},
            headers={"Authorization": f"Bearer {app_tok}"},
            timeout=20,
        )
        if dbg.ok:
            info = dbg.json().get("data", {})
            if info.get("is_valid") is False:
                return "INVALID (token revoked or expired — regenerate a least-privilege expiring token)"
            scopes_s = ",".join(str(s) for s in (info.get("scopes") or [])[:8])
            scope_note = f" scopes=[{scopes_s}]" if scopes_s else ""
            exp_ts = info.get("expires_at", 0) or 0
            if exp_ts == 0:
                return f"type={info.get('type', 'UNKNOWN')} expires=NEVER{scope_note}"
            dt = datetime.fromtimestamp(exp_ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
            days = (exp_ts - time.time()) / 86400.0
            return f"type={info.get('type', 'UNKNOWN')} expires={dt} ({days:.1f} days left){scope_note}"
    return "expires=unknown (set META_APP_ID+META_APP_SECRET to inspect expiry & scopes)"


def check_status(cfg: dict, live: bool = False) -> int:
    yt_ready = cfg["yt_secret"].exists() and cfg["yt_token"].exists()
    ig_ready = bool(cfg["ig_user_id"] and cfg["ig_token"])
    stage_ready = bool(cfg["netlify_token"] and cfg["netlify_site_id"] and cfg["netlify_base_url"])

    print(f"YouTube client_secret.json : {'OK' if cfg['yt_secret'].exists() else 'MISSING'} ({cfg['yt_secret']})")
    print(f"YouTube oauth token       : {'OK' if cfg['yt_token'].exists() else 'MISSING'} ({cfg['yt_token']})")
    print(f"YouTube upload privacy    : {cfg['yt_privacy']}")
    print(f"Instagram Graph creds     : {'OK' if ig_ready else 'MISSING'} (IG_USER_ID + IG_ACCESS_TOKEN)")
    print(f"Instagram Graph version   : {cfg['ig_ver']}")
    m_ver = re.match(r"v(\d+)", cfg["ig_ver"])
    if m_ver and int(m_ver.group(1)) < 22:
        print(f"WARN IG_GRAPH_VERSION     : '{cfg['ig_ver']}' is scheduled for removal Jan 21, 2027 — set IG_GRAPH_VERSION=v27.0 in .env")
    print(f"Meta auto-refresh creds   : {'OK' if (cfg['meta_app_id'] and cfg['meta_app_secret']) else 'OPTIONAL/NOT SET'}")
    print(f"Netlify HTTPS media stage : {'OK' if stage_ready else 'MISSING'} (NETLIFY_AUTH_TOKEN + SITE_ID + PUBLIC_BASE_URL)")

    ok = True
    if live and yt_ready:
        try:
            tok_scopes = json.loads(cfg["yt_token"].read_text(encoding="utf-8")).get("scopes") or YT_SCOPES
            creds = Credentials.from_authorized_user_file(str(cfg["yt_token"]), tok_scopes)
            if creds.expired and creds.refresh_token:
                creds.refresh(Request())
                _atomic_write_text(cfg["yt_token"], creds.to_json(), mode=0o600)
            yt = build("youtube", "v3", credentials=creds)
            ch = yt.channels().list(part="snippet", mine=True).execute()["items"][0]
            has_yta = "https://www.googleapis.com/auth/yt-analytics.readonly" in tok_scopes
            print(f"Live YouTube check        : OK -> {ch['snippet']['title']} ({ch['id']}) [yt-analytics={'YES' if has_yta else 'NO - run auth_youtube.py --reauth'}]")
        except Exception as exc:
            ok = False
            print(f"Live YouTube check        : FAILED -> {_redact(cfg, exc)}")

    if live and ig_ready:
        try:
            maybe_exchange_meta_long_lived_token(cfg)
            r = requests.get(
                f"https://graph.facebook.com/{cfg['ig_ver']}/{cfg['ig_user_id']}",
                params={"fields": "id,username"},
                headers={"Authorization": f"Bearer {cfg['ig_token']}"},
                timeout=20,
            )
            if not r.ok:
                ok = False
                print(f"Live Instagram check      : FAILED ({r.status_code}) -> {_redact(cfg, r.text)}")
            else:
                exp_note = check_meta_token_expiry(cfg)
                print(f"Live Instagram check      : OK -> @{r.json().get('username')} (id={r.json().get('id')}) [{exp_note}]")
        except Exception as exc:
            ok = False
            print(f"Live Instagram check      : FAILED -> {_redact(cfg, exc)}")

    return 0 if ((yt_ready or ig_ready) and ok) else 1


def upload_youtube(
    cfg: dict,
    video_path: Path,
    title: str,
    description: str,
    tags: list[str],
    category_id: str = "22",
    made_for_kids: bool | None = None,
    paid_product_placement: bool | None = None,
    thumbnail_path: Path | None = None,
    on_uploaded=None,
) -> dict:
    if not cfg["yt_token"].exists():
        raise RuntimeError(f"Missing YouTube token at {cfg['yt_token']}. Run auth_youtube.py first.")

    # Fail closed on corrupt pending ledger and block ambiguous retries BEFORE starting a new upload.
    pending_path = BASE_DIR / "build" / "yt_pending_uploads.json"
    pending_records: dict = {}
    if pending_path.exists():
        try:
            loaded = json.loads(pending_path.read_text(encoding="utf-8"))
        except Exception as exc:
            raise RuntimeError(f"Malformed {pending_path.name} prevents safe YouTube retry (fail-closed): {exc}") from exc
        if not isinstance(loaded, dict):
            raise RuntimeError(f"Malformed {pending_path.name}: expected JSON object (fail-closed)")
        pending_records = loaded

    h = hashlib.sha256()
    if video_path.is_file():
        with video_path.open("rb") as vf:
            for chunk in iter(lambda: vf.read(1024 * 1024), b""):
                h.update(chunk)
    else:
        h.update(f"{video_path}|{title}".encode("utf-8"))
    upload_key = h.hexdigest()[:24]
    allow_ambig = os.getenv("CLIPFORGE_ALLOW_AMBIGUOUS_RETRY", "").strip().lower() in ("1", "true", "yes")
    if not allow_ambig:
        prev = pending_records.get(upload_key)
        if prev is not None:
            if not isinstance(prev, dict):
                raise RuntimeError(f"Malformed entry {upload_key!r} in {pending_path.name} (fail-closed)")
            if prev.get("status") in ("uploading", "ambiguous"):
                raise RuntimeError(
                    f"Blocking YouTube retry: prior upload {upload_key} has status '{prev.get('status')}' "
                    f"in {pending_path.name}. Verify in YouTube Studio whether the Short went live, remove that "
                    "entry if it did not, or set CLIPFORGE_ALLOW_AMBIGUOUS_RETRY=1 to force."
                )

    tok_scopes = json.loads(cfg["yt_token"].read_text(encoding="utf-8")).get("scopes") or YT_SCOPES
    creds = Credentials.from_authorized_user_file(str(cfg["yt_token"]), tok_scopes)
    if creds.expired and creds.refresh_token:
        creds.refresh(Request())
        _atomic_write_text(cfg["yt_token"], creds.to_json(), mode=0o600)

    mfk = bool(cfg.get("yt_made_for_kids", False)) if made_for_kids is None else bool(made_for_kids)
    env_ppp = _parse_bool_flag(os.getenv("YOUTUBE_PAID_PRODUCT_PLACEMENT", "false"), default=False)
    has_ppp = env_ppp if paid_product_placement is None else bool(paid_product_placement)
    yt = build("youtube", "v3", credentials=creds)
    body = {
        "snippet": {
            "title": title[:100],
            "description": description,
            "tags": tags,
            "categoryId": category_id,
        },
        "status": {
            "privacyStatus": cfg["yt_privacy"],
            "selfDeclaredMadeForKids": mfk,
        },
        "paidProductPlacementDetails": {
            "hasPaidProductPlacement": has_ppp,
        },
    }
    video_mime = {".mp4": "video/mp4", ".mov": "video/quicktime", ".mkv": "video/x-matroska"}.get(video_path.suffix.lower(), "video/mp4")
    media = MediaFileUpload(str(video_path), mimetype=video_mime, chunksize=4 * 1024 * 1024, resumable=True)
    req = yt.videos().insert(part="snippet,status,paidProductPlacementDetails", body=body, media_body=media)

    pending_records[upload_key] = {
        "title_prefix": str(title or "")[:80],
        "video_name": video_path.name,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "status": "uploading",
    }
    _atomic_write_json(pending_path, pending_records)

    response = None
    retries = 0
    try:
        while response is None:
            try:
                status, response = req.next_chunk()
                if status:
                    print(f"[YouTube] Upload progress: {int(status.progress() * 100)}%")
            except HttpError as err:
                if err.resp.status in (500, 502, 503, 504) and retries < 4:
                    retries += 1
                    time.sleep(2 ** retries)
                    continue
                if 400 <= int(err.resp.status) < 500:
                    pending_records.pop(upload_key, None)
                    _atomic_write_json(pending_path, pending_records)
                raise
    except Exception as exc:
        if upload_key in pending_records:
            pending_records[upload_key]["status"] = "ambiguous"
            pending_records[upload_key]["error"] = _redact(cfg, str(exc))[:240]
            _atomic_write_json(pending_path, pending_records)
        raise

    vid = response["id"]
    actual_privacy = response.get("status", {}).get("privacyStatus", cfg["yt_privacy"])
    out = {"video_id": vid, "privacy": actual_privacy, "url": f"https://www.youtube.com/shorts/{vid}"}
    if actual_privacy != cfg["yt_privacy"]:
        out["privacy_mismatch"] = f"requested={cfg['yt_privacy']} actual={actual_privacy}"
        print(f"[YouTube] WARNING: {out['privacy_mismatch']}")
    if on_uploaded is not None:
        on_uploaded(out)
    pending_records.pop(upload_key, None)
    try:
        _atomic_write_json(pending_path, pending_records)
    except Exception:
        pass
    if thumbnail_path is not None and thumbnail_path.is_file() and _parse_bool_flag(os.getenv("CLIPFORGE_UPLOAD_THUMBNAIL", "true"), default=True):
        mime = "image/png" if thumbnail_path.suffix.lower() == ".png" else "image/jpeg"
        try:
            yt.thumbnails().set(videoId=vid, media_body=MediaFileUpload(str(thumbnail_path), mimetype=mime)).execute()
            out["thumbnail_uploaded"] = True
        except Exception as exc:
            out["thumbnail_warning"] = _redact(cfg, exc)[:180]
    return out


def _deploy_netlify_zip(cfg: dict, video_path: Path | None = None, draft: bool = True) -> tuple[str, str]:
    """Deploy privacy_site/ + optional media/<file>.mp4 to Netlify (draft=True uses 0 deploy credits)."""
    if not (cfg["netlify_token"] and cfg["netlify_site_id"] and cfg["netlify_base_url"]):
        raise RuntimeError("Missing NETLIFY_AUTH_TOKEN, NETLIFY_SITE_ID, or NETLIFY_PUBLIC_BASE_URL in .env")

    built_site = BASE_DIR / "build" / "privacy_site"
    site_dir = built_site if built_site.exists() else (BASE_DIR / "privacy_site")
    headers = {
        "Authorization": f"Bearer {cfg['netlify_token']}",
        "Content-Type": "application/zip",
    }
    params = {"draft": "true"} if draft else {}
    allowed_site_exts = {".html", ".css", ".js", ".png", ".jpg", ".jpeg", ".webp", ".svg", ".ico", ".txt", ".xml"}
    with tempfile.NamedTemporaryFile(prefix="cf_netlify_", suffix=".zip", delete=False) as tf:
        tmp_zip = Path(tf.name)
    try:
        with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            if site_dir.exists():
                for f in site_dir.iterdir():
                    if f.is_file() and not f.is_symlink() and f.suffix.lower() in allowed_site_exts:
                        zf.write(f, arcname=f.name)
            if video_path is not None:
                zf.write(video_path, arcname=f"media/{video_path.name}", compress_type=zipfile.ZIP_STORED)
        with tmp_zip.open("rb") as zfh:
            resp = requests.post(
                f"https://api.netlify.com/api/v1/sites/{cfg['netlify_site_id']}/deploys",
                params=params,
                headers=headers,
                data=zfh,
                timeout=120,
            )
    finally:
        tmp_zip.unlink(missing_ok=True)
    resp.raise_for_status()
    deploy_id = resp.json()["id"]
    try:
        if draft:
            _record_failed_cleanup(deploy_id)
        for _ in range(30):
            st = requests.get(
                f"https://api.netlify.com/api/v1/deploys/{deploy_id}",
                headers={"Authorization": f"Bearer {cfg['netlify_token']}"},
                timeout=20,
            )
            st.raise_for_status()
            info = st.json()
            state = info.get("state")
            if state == "ready":
                base_url = (info.get("deploy_ssl_url") or cfg["netlify_base_url"]).rstrip("/")
                return deploy_id, base_url
            if state == "error":
                raise RuntimeError(f"Netlify deploy failed: {info.get('error_message')}")
            time.sleep(2)
        raise TimeoutError(f"Netlify deploy {deploy_id} timed out")
    except Exception:
        if draft:
            cleanup_netlify_media(cfg, deploy_id)
        raise


def stage_public_mp4_netlify(cfg: dict, video_path: Path) -> tuple[str, str]:
    """
    Deploy privacy_site/ + media/<filename>.mp4 as a Netlify draft deploy-preview (0 deploy credits)
    so Meta IG Graph API gets a public HTTPS URL without spending production deploy credits.
    """
    deploy_id, deploy_base_url = _deploy_netlify_zip(cfg, video_path, draft=True)
    public_url = f"{deploy_base_url}/media/{urllib.parse.quote(video_path.name, safe='')}"
    try:
        head = requests.head(public_url, timeout=20, allow_redirects=True)
        if head.status_code != 200:
            raise RuntimeError(f"Staged URL returned HTTP {head.status_code}: {public_url}")
    except Exception:
        cleanup_netlify_media(cfg, deploy_id)
        raise
    print(f"[Netlify] Staged 0-credit draft preview HTTPS video: {public_url}")
    return deploy_id, public_url


def _record_failed_cleanup(deploy_id: str) -> None:
    p = BASE_DIR / "failed_netlify_cleanups.json"
    if p.exists():
        try:
            items = json.loads(p.read_text(encoding="utf-8"))
            if not isinstance(items, list):
                raise ValueError("expected JSON list")
        except Exception as exc:
            backup = p.with_name(f"{p.name}.corrupt.{int(time.time())}")
            try:
                p.replace(backup)
            except OSError:
                pass
            _atomic_write_json(p, [deploy_id])
            raise RuntimeError(f"Malformed {p.name} quarantined to {backup.name}; recorded {deploy_id} safely: {exc}") from exc
    else:
        items = []
    if deploy_id not in items:
        items.append(deploy_id)
        _atomic_write_json(p, items)


def _clear_failed_cleanup(deploy_id: str) -> None:
    p = BASE_DIR / "failed_netlify_cleanups.json"
    if not p.exists():
        return
    try:
        items = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return
    if not isinstance(items, list) or deploy_id not in items:
        return
    remaining = [d for d in items if d != deploy_id]
    if remaining:
        _atomic_write_json(p, remaining)
    else:
        p.unlink(missing_ok=True)


def cleanup_netlify_media(cfg: dict, deploy_id: str | None = None) -> bool:
    """Delete temporary draft preview deploy via API (0 credits used, records any failed deletion for retry)."""
    if not deploy_id:
        return True
    try:
        r = requests.delete(
            f"https://api.netlify.com/api/v1/deploys/{deploy_id}",
            headers={"Authorization": f"Bearer {cfg['netlify_token']}"},
            timeout=20,
        )
        if r.ok or r.status_code in (204, 404):
            _clear_failed_cleanup(deploy_id)
            print(f"[Netlify] Deleted temporary draft preview deploy {deploy_id} (0 credits used).")
            return True
        print(f"[Netlify] Warning: draft deploy cleanup returned HTTP {r.status_code}")
    except Exception as exc:
        print(f"[Netlify] Warning: cleanup failed (queued for retry): {_redact(cfg, exc)}")
    _record_failed_cleanup(deploy_id)
    return False


def retry_failed_netlify_cleanups(cfg: dict) -> None:
    p = BASE_DIR / "failed_netlify_cleanups.json"
    if not p.exists() or not cfg.get("netlify_token"):
        return
    try:
        pending = json.loads(p.read_text(encoding="utf-8"))
    except Exception as exc:
        print(f"[Netlify] Warning: could not parse failed_netlify_cleanups.json ({exc}); skipped retry.")
        return
    if not isinstance(pending, list):
        print("[Netlify] Warning: failed_netlify_cleanups.json is not a JSON list; skipped retry.")
        return
    remaining = [did for did in pending if not cleanup_netlify_media(cfg, did)]
    if remaining:
        _atomic_write_json(p, remaining)
    else:
        p.unlink(missing_ok=True)


class PublishLockError(RuntimeError):
    """Raised when .publish.lock is already held by another process."""


@contextlib.contextmanager
def acquire_publish_lock(lock_path: Path | None = None):
    """Non-blocking exclusive publish lock to prevent concurrent duplicate YouTube/IG uploads."""
    lp = lock_path or (BASE_DIR / ".publish.lock")
    lp.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lp), os.O_CREAT | os.O_RDWR, 0o600)
    locked = False
    try:
        if fcntl is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
            except BlockingIOError as exc:
                raise PublishLockError("Another publish run is already in progress (.publish.lock active).") from exc
        elif msvcrt is not None:
            try:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                locked = True
            except OSError as exc:
                raise PublishLockError("Another publish run is already in progress (.publish.lock active).") from exc
        os.ftruncate(fd, 0)
        os.lseek(fd, 0, os.SEEK_SET)
        os.write(fd, f"{os.getpid()}\n".encode("ascii"))
        yield
    finally:
        try:
            if locked:
                if fcntl is not None:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                elif msvcrt is not None:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        finally:
            os.close(fd)


def _platform_upload_succeeded(results: object, platform: str) -> bool:
    """Single strict upload-completion check requiring the platform's real remote ID."""
    if not isinstance(results, dict):
        return False
    val = results.get(platform)
    if not isinstance(val, dict):
        return False
    req_key = "video_id" if platform == "youtube" else "media_id"
    return bool(str(val.get(req_key) or "").strip())


def _validate_public_video_url(url: str) -> str:
    raw = str(url or "").strip()
    if not raw or "\\" in raw:
        raise ValueError("Invalid --public-video-url")
    p = urllib.parse.urlparse(raw)
    if p.scheme.lower() != "https" or not p.hostname or p.username or p.password:
        raise ValueError("--public-video-url must be a plain https:// URL with no credentials")
    host = p.hostname.lower().strip("[]")
    if host == "localhost" or host.endswith(".localhost"):
        raise ValueError("--public-video-url must not point to localhost")
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_unspecified or ip.is_reserved:
            raise ValueError(f"--public-video-url must not target private/local IP {ip}")
    except ValueError as exc:
        if "private/local IP" in str(exc):
            raise
        # Hostname: resolve DNS and reject any non-public address.
        import socket
        try:
            infos = socket.getaddrinfo(host, p.port or 443, type=socket.SOCK_STREAM)
        except socket.gaierror as gexc:
            raise ValueError(f"--public-video-url host '{host}' failed DNS resolution: {gexc}") from gexc
        for info in infos:
            rip = ipaddress.ip_address(info[4][0])
            if rip.is_private or rip.is_loopback or rip.is_link_local or rip.is_unspecified or rip.is_reserved:
                raise ValueError(f"--public-video-url host '{host}' resolved to private/local IP {rip}")
    return raw


def upload_instagram_reel(cfg: dict, public_video_url: str, caption: str, first_comment: str | None = None, on_published=None) -> dict:
    maybe_exchange_meta_long_lived_token(cfg)
    if not (cfg["ig_user_id"] and cfg["ig_token"]):
        raise RuntimeError("Missing IG_USER_ID or IG_ACCESS_TOKEN in .env")

    # Fail closed on corrupt pending ledger and block ambiguous retries BEFORE creating a new IG container.
    pending_path = BASE_DIR / "build" / "ig_pending_publishes.json"
    pending_records: dict = {}
    if pending_path.exists():
        try:
            loaded = json.loads(pending_path.read_text(encoding="utf-8"))
        except Exception as exc:
            raise RuntimeError(f"Malformed {pending_path.name} prevents safe Instagram retry (fail-closed): {exc}") from exc
        if not isinstance(loaded, dict):
            raise RuntimeError(f"Malformed {pending_path.name}: expected JSON object (fail-closed)")
        pending_records = loaded
    cap_prefix = str(caption or "")[:80]
    url_hint = str(public_video_url)[:120]
    allow_ambig = os.getenv("CLIPFORGE_ALLOW_AMBIGUOUS_RETRY", "").strip().lower() in ("1", "true", "yes")
    if not allow_ambig:
        for cid_prev, rec_prev in pending_records.items():
            if not isinstance(rec_prev, dict):
                raise RuntimeError(f"Malformed entry {cid_prev!r} in {pending_path.name} (fail-closed)")
            if rec_prev.get("status") in ("ambiguous", "publishing") and (
                (cap_prefix and rec_prev.get("caption_prefix") == cap_prefix)
                or (url_hint and rec_prev.get("video_url_hint") == url_hint)
            ):
                raise RuntimeError(
                    f"Blocking Instagram retry: prior publish container {cid_prev} has status "
                    f"'{rec_prev.get('status')}' in {pending_path.name}. Verify on Instagram whether the Reel "
                    "went live, remove that entry if it did not, or set CLIPFORGE_ALLOW_AMBIGUOUS_RETRY=1 to force."
                )

    base = f"https://graph.facebook.com/{cfg['ig_ver']}"
    ig_headers = {"Authorization": f"Bearer {cfg['ig_token']}"}
    create_resp = requests.post(
        f"{base}/{cfg['ig_user_id']}/media",
        data={
            "media_type": "REELS",
            "video_url": public_video_url,
            "caption": caption,
            "share_to_feed": "true",
        },
        headers=ig_headers,
        timeout=30,
    )
    if not create_resp.ok:
        raise RuntimeError(_redact(cfg, f"Instagram /media error ({create_resp.status_code}): {create_resp.text}"))
    container_id = create_resp.json()["id"]
    print(f"[Instagram] Created REELS container: {container_id}")

    for _ in range(36):
        status_resp = requests.get(
            f"{base}/{container_id}",
            params={"fields": "status_code,status"},
            headers=ig_headers,
            timeout=20,
        )
        status_resp.raise_for_status()
        data = status_resp.json()
        code = data.get("status_code")
        if code == "FINISHED":
            break
        if code in ("ERROR", "EXPIRED"):
            raise RuntimeError(_redact(cfg, f"Instagram container failed: {data}"))
        time.sleep(5)
    else:
        raise TimeoutError(f"Instagram container {container_id} did not finish processing within 180s")

    pending_records[str(container_id)] = {
        "container_id": str(container_id),
        "video_url_hint": url_hint,
        "caption_prefix": cap_prefix,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "status": "publishing",
    }
    _atomic_write_json(pending_path, pending_records)

    try:
        pub_resp = requests.post(
            f"{base}/{cfg['ig_user_id']}/media_publish",
            data={"creation_id": container_id},
            headers=ig_headers,
            timeout=30,
        )
        pub_resp.raise_for_status()
        media_id = pub_resp.json()["id"]
    except requests.RequestException as exc:
        pending_records[str(container_id)]["status"] = "ambiguous"
        pending_records[str(container_id)]["error"] = _redact(cfg, str(exc))[:240]
        _atomic_write_json(pending_path, pending_records)
        raise RuntimeError(
            _redact(
                cfg,
                f"Instagram media_publish outcome ambiguous for container {container_id}: {exc}. "
                f"Check your Instagram account before retrying to avoid duplicate Reels (saved in {pending_path.name}).",
            )
        ) from exc

    if on_published is not None:
        on_published({"media_id": media_id, "permalink": None, "comment_id": None})
    pending_records.pop(str(container_id), None)
    try:
        _atomic_write_json(pending_path, pending_records)
    except Exception:
        pass

    # Reel is already live once media_publish returns media_id: never fail the publish on optional follow-up calls.
    permalink = None
    try:
        permalink_resp = requests.get(
            f"{base}/{media_id}",
            params={"fields": "permalink"},
            headers=ig_headers,
            timeout=20,
        )
        permalink = permalink_resp.json().get("permalink") if permalink_resp.ok else None
    except Exception as exc:
        print(_redact(cfg, f"[Instagram] Warning: permalink lookup failed after publish ({media_id}): {exc}"))

    comment_id = None
    if first_comment:
        try:
            cm_resp = requests.post(
                f"{base}/{media_id}/comments",
                data={"message": first_comment},
                headers=ig_headers,
                timeout=20,
            )
            if cm_resp.ok:
                comment_id = cm_resp.json().get("id")
            else:
                print(_redact(cfg, f"[Instagram] Warning: first comment failed: {cm_resp.text}"))
        except Exception as exc:
            print(_redact(cfg, f"[Instagram] Warning: first comment request failed after publish ({media_id}): {exc}"))

    return {"media_id": media_id, "permalink": permalink, "comment_id": comment_id}


def validate_queue_item(item: dict, platforms: set[str]) -> Path:
    missing = [k for k in ("id", "video_path") if not item.get(k)]
    if "youtube" in platforms:
        for k in ("youtube_title", "youtube_description"):
            if not item.get(k):
                missing.append(k)
    if "instagram" in platforms and not item.get("instagram_caption"):
        missing.append("instagram_caption")
    if missing:
        raise ValueError(f"Queue item [{item.get('id', '?')}] missing required fields: {', '.join(missing)}")
    clips_root = (BASE_DIR / "clips").resolve()
    raw_vp = Path(item["video_path"])
    video_path = (BASE_DIR / raw_vp).resolve() if not raw_vp.is_absolute() else raw_vp.resolve()
    if not video_path.is_file() or not video_path.is_relative_to(clips_root) or video_path.suffix.lower() not in {".mp4", ".mov", ".mkv"}:
        raise ValueError(f"Queued video must be an existing .mp4/.mov/.mkv file inside clips/: {video_path}")
    if "youtube" in platforms:
        if len(str(item.get("youtube_title") or "")) > 100:
            raise ValueError(f"Queue item [{item.get('id', '?')}] youtube_title exceeds 100 chars")
        if len(str(item.get("youtube_description") or "")) > 5000:
            raise ValueError(f"Queue item [{item.get('id', '?')}] youtube_description exceeds 5000 chars")
    if "instagram" in platforms:
        if len(str(item.get("instagram_caption") or "")) > 2200:
            raise ValueError(f"Queue item [{item.get('id', '?')}] instagram_caption exceeds 2200 chars")
    return video_path


def check_creator_and_campaign_guardrails(item: dict, platforms: set[str]) -> None:
    """Enforce blocked-creator list (fail closed), campaign rules, and separated reuse permission checks."""
    raw_req = os.getenv("REQUIRE_PERMISSION_FLAG", "").strip().lower()
    # Safe by default: strict permission checks stay ON unless explicitly disabled.
    strict = raw_req not in ("0", "false", "no", "off")
    creator = str(item.get("creator") or "").strip().lower()
    if strict and not creator:
        raise PermissionError(
            f"REQUIRE_PERMISSION_FLAG enabled: item '{item.get('id')}' is missing creator identity"
        )
    db_path = BASE_DIR / "creators_db.json"
    rec: dict = {}
    if db_path.exists():
        try:
            raw_db = json.loads(db_path.read_text(encoding="utf-8"))
        except Exception as exc:
            raise RuntimeError(f"Malformed creators_db.json prevents permission verification: {exc}") from exc
        creators_map = {str(k).strip().lower(): v for k, v in (raw_db.get("creators") or {}).items()}
        if creator:
            rec = creators_map.get(creator) or {}
            perm = str(rec.get("permission_status") or "").strip().lower()
            if perm == "blocked":
                raise PermissionError(f"Creator '{item.get('creator')}' is marked blocked in creators_db.json")
            if perm == "unverified_discovery" and not item.get("permission_verified"):
                raise PermissionError(
                    f"Creator '{item.get('creator')}' is 'unverified_discovery'; approve creator or set permission_verified=true"
                )
    elif strict:
        raise PermissionError("REQUIRE_PERMISSION_FLAG enabled and creators_db.json does not exist")

    if strict:
        explicit_reuse_src = {"creator_approved", "campaign_asset"}
        src_type = str(item.get("sourcing_type") or "").strip().lower()
        db_perm = str(rec.get("permission_status") or "").strip().lower()
        def _check_evidence(ev_obj: dict, label: str) -> tuple[bool, bool]:
            """Validate expiry and platform scope on one evidence record; returns (has_fields, expired)."""
            has_fields = any(
                str(ev_obj.get(k) or "").strip() for k in ("granted_by", "reference_url", "scope", "notes", "platforms")
            )
            exp_raw = str(ev_obj.get("expires_at") or "").strip()
            expired = False
            if exp_raw:
                try:
                    exp_dt = datetime.fromisoformat(exp_raw.replace("Z", "+00:00"))
                    if exp_dt.tzinfo is None:
                        exp_dt = exp_dt.replace(tzinfo=timezone.utc)
                    expired = exp_dt < datetime.now(timezone.utc)
                except ValueError:
                    expired = True
            if expired:
                raise PermissionError(
                    f"REQUIRE_PERMISSION_FLAG enabled: {label} permission for '{item.get('creator')}' expired or has invalid date ({exp_raw})"
                )
            ev_plats_raw = ev_obj.get("platforms")
            if ev_plats_raw:
                if isinstance(ev_plats_raw, str):
                    ev_plats = {p.strip().lower() for p in ev_plats_raw.split(",") if p.strip()}
                elif isinstance(ev_plats_raw, (list, tuple, set)):
                    ev_plats = {str(p).strip().lower() for p in ev_plats_raw if str(p).strip()}
                else:
                    ev_plats = set()
                if ev_plats and not (ev_plats & {"all", "any", "*"}) and not platforms.issubset(ev_plats):
                    raise PermissionError(
                        f"REQUIRE_PERMISSION_FLAG enabled: {label} permission for '{item.get('creator')}' "
                        f"covers {sorted(ev_plats)}, not target platforms {sorted(platforms)}"
                    )
            return has_fields, expired

        ev = rec.get("permission_evidence") if isinstance(rec.get("permission_evidence"), dict) else {}
        item_ev = item.get("permission_evidence") if isinstance(item.get("permission_evidence"), dict) else {}
        has_ev_record, ev_expired = _check_evidence(ev, "stored") if ev else (False, False)
        has_item_ev, item_ev_expired = _check_evidence(item_ev, "item-level") if item_ev else (False, False)
        db_approved = db_perm in {"creator_approved", "campaign_eligible"}
        has_any_valid_ev = (has_item_ev and not item_ev_expired) or (db_approved and has_ev_record and not ev_expired)
        has_reuse_perm = bool(
            src_type == "self_owned"
            or (src_type in {"creator_approved", "campaign_asset"} and has_any_valid_ev)
            or (item.get("permission_verified") is True and has_any_valid_ev)
            or (creator and db_approved and has_ev_record and not ev_expired)
        )
        if not has_reuse_perm:
            raise PermissionError(
                f"REQUIRE_PERMISSION_FLAG enabled: item '{item.get('id')}' requires explicit reuse evidence "
                "(sourcing_type=self_owned, or non-expired/platform-scoped permission_evidence on the item or approved creator DB record — bare booleans are rejected)"
            )

    rules = item.get("campaign_rules")
    if isinstance(rules, dict):
        if rules.get("approved") is False:
            raise PermissionError(f"Campaign item '{item.get('id')}' is not marked campaign approved")
        max_dur = rules.get("max_duration_sec")
        dur = item.get("duration_sec")
        if max_dur and dur and float(dur) > float(max_dur):
            raise ValueError(f"Campaign max_duration_sec={max_dur}s exceeded by clip duration={dur}s")
        req_plats = {str(p).lower() for p in (rules.get("required_platforms") or [])}
        if req_plats and not req_plats.issubset(platforms):
            raise ValueError(f"Campaign requires platforms {sorted(req_plats)}, got {sorted(platforms)}")


def _parse_targets(raw: object) -> set[str]:
    if raw is None:
        return {"youtube"}
    if isinstance(raw, str):
        vals = [p.strip().lower() for p in raw.split(",") if p.strip()]
    elif isinstance(raw, (list, tuple, set)):
        vals = [str(p).strip().lower() for p in raw if str(p).strip()]
    else:
        vals = []
    return set(vals)


def _max_queue_attempts() -> int:
    try:
        return max(1, int(os.getenv("CLIPFORGE_QUEUE_MAX_ATTEMPTS", "3") or "3"))
    except ValueError:
        return 3


def _retry_due(next_retry_raw: object, now: datetime) -> bool:
    if not next_retry_raw:
        return True
    try:
        dt = datetime.fromisoformat(str(next_retry_raw))
        if dt.tzinfo is not None and now.tzinfo is None:
            dt = dt.astimezone().replace(tzinfo=None)
        elif dt.tzinfo is None and now.tzinfo is not None:
            dt = dt.replace(tzinfo=now.tzinfo)
        return now >= dt
    except Exception:
        return True


def find_first_runnable_queue_item(queue_path: Path, platforms: set[str], dry_run: bool = False) -> tuple[list[dict], int | None]:
    if not queue_path.exists():
        return [], None
    items = json.loads(queue_path.read_text(encoding="utf-8"))
    today = date.today().isoformat()
    now = datetime.now()
    max_attempts = _max_queue_attempts()
    for idx, item in enumerate(items):
        if item.get("status", "pending") != "pending":
            continue
        attempts = int(item.get("attempts") or 0)
        if attempts >= max_attempts:
            if not dry_run:
                item["status"] = "failed"
                item.pop("next_retry_at", None)
            continue
        if not _retry_due(item.get("next_retry_at"), now):
            continue
        sched = item.get("scheduled_date")
        if sched and sched > today:
            continue
        item_targets = _parse_targets(item.get("target_platforms"))
        run_plats = platforms & item_targets
        if not run_plats:
            continue
        try:
            validate_queue_item(item, run_plats)
            check_duplicate_segment(item, run_platforms=run_plats)
            check_creator_and_campaign_guardrails(item, run_plats)
            return items, idx
        except Exception as exc:
            print(f"[Queue] Skipping invalid/duplicate item #{idx} ({item.get('id', '?')}): {exc}")
            if not dry_run:
                item["last_error"] = str(exc)
    return items, None


def check_duplicate_segment(item: dict, run_platforms: set[str] | None = None) -> None:
    """Prevent re-posting the same clip ID/file or overlapping source video timestamp range.

    When `run_platforms` is provided, a `partial_failure` history entry only blocks
    platforms that already succeeded in that record, allowing missing platforms to retry.
    """
    hist_path = BASE_DIR / "post_history.json"
    if not hist_path.exists():
        return
    hist = json.loads(hist_path.read_text(encoding="utf-8"))
    item_id = str(item.get("id") or "").strip()
    vid_name = Path(str(item.get("video_path") or "")).name.strip() if item.get("video_path") else ""
    vid = str(item.get("source_video_id") or "").strip()
    s_new = item.get("start_sec")
    e_new = item.get("end_sec")
    for h in hist:
        if run_platforms and h.get("partial_failure"):
            done_plats = {p for p in ("youtube", "instagram") if h.get(p)}
            if done_plats and not (run_platforms & done_plats):
                continue
        if item_id and str(h.get("id") or "").strip() == item_id:
            raise RuntimeError(f"Duplicate queue clip id={item_id} already logged in post_history.json")
        if vid_name and h.get("video") and Path(str(h.get("video"))).name.strip() == vid_name:
            raise RuntimeError(f"Duplicate rendered file={vid_name} already logged in post_history.json")
        if not vid or str(h.get("source_video_id") or "").strip() != vid:
            continue
        s_old, e_old = h.get("start_sec"), h.get("end_sec")
        if s_new is None or e_new is None or s_old is None or e_old is None:
            raise RuntimeError(f"Duplicate source_video_id={vid} already logged in post_history.json")
        if max(float(s_new), float(s_old)) < min(float(e_new), float(e_old)):
            raise RuntimeError(
                f"Overlapping segment for {vid}: [{s_new}, {e_new}] overlaps logged [{s_old}, {e_old}]"
            )


def append_history(entry: dict) -> None:
    hist_path = BASE_DIR / "post_history.json"
    hist = json.loads(hist_path.read_text(encoding="utf-8")) if hist_path.exists() else []
    eid = str(entry.get("id") or "").strip()
    if eid and any(isinstance(h, dict) and str(h.get("id") or "").strip() == eid and not h.get("partial_failure") for h in hist):
        return
    hist.append(entry)
    _atomic_write_json(hist_path, hist)


def cleanup_posted_media(item: dict, video_path: Path) -> list[str]:
    """Delete local clip/thumbnail/verify artifacts inside clips/ after post_history.json records the upload."""
    if not _parse_bool_flag(os.getenv("CLIPFORGE_CLEANUP_POSTED_MEDIA", "false"), default=False):
        return []
    import shutil
    removed: list[str] = []
    clips_root = (BASE_DIR / "clips").resolve()
    vdir = clips_root / "_verify"

    def _rm_if_in_clips(p: Path) -> None:
        try:
            rp = p.resolve()
            if not rp.is_relative_to(clips_root) or rp == clips_root or rp == vdir:
                return
            if rp.is_file():
                rp.unlink()
                removed.append(rp.name)
            elif rp.is_dir():
                shutil.rmtree(rp)
                removed.append(rp.name + "/")
        except Exception:
            pass

    _rm_if_in_clips(video_path)
    thumb_raw = str(item.get("thumbnail_path") or "").strip()
    if thumb_raw:
        tp = Path(thumb_raw)
        _rm_if_in_clips((BASE_DIR / tp) if not tp.is_absolute() else tp)
    stem = video_path.stem.strip()
    if stem and vdir.is_dir():
        for cand in vdir.glob(f"{stem}_*"):
            _rm_if_in_clips(cand)
    return removed


def cleanup_unused_media(queue_path: Path, *, include_worker: bool = True, dry_run: bool = False) -> dict:
    """Safely remove unused/rejected media inside clips/ (and optional worker temp assets).

    Fail-closed if queue.json does not exist or cannot be parsed. Never deletes files referenced
    by a pending queue item, and never touches anything outside clips/ or the known worker dir.
    """
    import shutil
    import subprocess
    keep_names: set[str] = set()
    keep_stems: set[str] = set()
    if not queue_path.exists():
        raise RuntimeError(f"Queue file not found ({queue_path}); refusing --cleanup-unused so pending clips cannot be wiped.")
    items = json.loads(queue_path.read_text(encoding="utf-8"))
    if not isinstance(items, list):
        raise RuntimeError(f"Malformed {queue_path.name}: expected JSON list (refusing cleanup)")
    for it in items:
        if not isinstance(it, dict) or it.get("status", "pending") != "pending":
            continue
        for key in ("video_path", "thumbnail_path"):
            raw = str(it.get(key) or "").strip()
            if raw:
                p = Path(raw)
                keep_names.add(p.name)
                if key == "video_path" and p.stem:
                    keep_stems.add(p.stem)

    removed: list[str] = []
    clips_root = (BASE_DIR / "clips").resolve()
    vdir = clips_root / "_verify"
    media_exts = {".mp4", ".mov", ".mkv", ".jpg", ".jpeg", ".png", ".json3"}
    if clips_root.is_dir():
        for entry in list(clips_root.iterdir()):
            if entry == vdir or not entry.resolve().is_relative_to(clips_root):
                continue
            if entry.is_file() and entry.suffix.lower() in media_exts and entry.name not in keep_names:
                if not any(entry.stem == st or entry.stem == f"{st}_thumb" for st in keep_stems):
                    if not dry_run:
                        entry.unlink()
                    removed.append(entry.name)
    if vdir.is_dir():
        for entry in list(vdir.iterdir()):
            if not entry.resolve().is_relative_to(vdir):
                continue
            if any(entry.name == st or entry.name.startswith(f"{st}_") for st in keep_stems):
                continue
            if entry.is_file():
                if not dry_run:
                    entry.unlink()
                removed.append(f"_verify/{entry.name}")
            elif entry.is_dir():
                if not dry_run:
                    shutil.rmtree(entry)
                removed.append(f"_verify/{entry.name}/")

    worker_removed = 0
    if not dry_run and include_worker and shutil.which("docker"):
        container = (
            os.getenv("CLIPFORGE_DOCKER_CONTAINER", "").strip()
            or os.getenv("CLIPFORGE_WORKER_CONTAINER", "").strip()
            or "clipforge-worker"
        )
        asset_dir = os.getenv("CLIPFORGE_WORKER_ASSETS_DIR", "/tmp/clipforge_assets").strip()
        if asset_dir == "/tmp/clipforge_assets" or asset_dir.startswith("/app/uploads/"):
            clean_py = (
                "import pathlib, sys; d=pathlib.Path(sys.argv[1]); n=0\n"
                "if d.is_dir():\n"
                "  for p in d.iterdir():\n"
                "    if p.is_file() and p.suffix.lower() in ('.mp4','.jpg','.jpeg','.json3'): p.unlink(); n+=1\n"
                "print(n)"
            )
            try:
                proc = subprocess.run(
                    ["docker", "exec", container, "python3", "-c", clean_py, asset_dir],
                    capture_output=True, text=True, timeout=30,
                )
                if proc.returncode == 0 and proc.stdout.strip().isdigit():
                    worker_removed = int(proc.stdout.strip())
            except Exception:
                pass
    return {"removed_local": removed, "removed_worker_files": worker_removed}


def check_min_hours_since_last_post(min_hours: float, run_platforms: set[str] | None = None) -> tuple[bool, str]:
    """Return (blocked, reason) if a completed post (or partial platform upload) happened within the last `min_hours`."""
    if min_hours <= 0:
        return False, ""
    now = datetime.now()

    def _age_if_recent(ts_raw: str) -> float | None:
        if not ts_raw:
            return None
        try:
            ts = datetime.fromisoformat(ts_raw.replace("Z", "+00:00"))
            if ts.tzinfo is not None:
                ts = ts.astimezone().replace(tzinfo=None)
        except ValueError:
            return None
        age_hr = (now - ts).total_seconds() / 3600.0
        return age_hr if (0 <= age_hr < min_hours) else None

    hist_path = BASE_DIR / "post_history.json"
    if hist_path.exists():
        try:
            hist = json.loads(hist_path.read_text(encoding="utf-8"))
        except Exception:
            hist = []
        for h in reversed(hist):
            if run_platforms and h.get("partial_failure"):
                done_plats = {p for p in ("youtube", "instagram") if h.get(p)}
                if done_plats and not (run_platforms & done_plats):
                    continue
            age_hr = _age_if_recent(str(h.get("timestamp") or h.get("posted_at") or "").strip())
            if age_hr is not None:
                return True, f"Cooldown active: last post [{h.get('id', '?')}] was {age_hr:.1f}h ago (< {min_hours:g}h); skipping."

    # Also block re-uploads within `min_hours` when an earlier queue item partially succeeded (e.g. YT live, IG failed).
    queue_path = BASE_DIR / "queue.json"
    if queue_path.exists():
        try:
            q_items = json.loads(queue_path.read_text(encoding="utf-8"))
        except Exception:
            q_items = []
        for q in (q_items if isinstance(q_items, list) else []):
            if not isinstance(q, dict):
                continue
            pr = q.get("results") if isinstance(q.get("results"), dict) else (q.get("partial_results") or {})
            if not isinstance(pr, dict):
                continue
            done_plats = {p for p in ("youtube", "instagram") if _platform_upload_succeeded(pr, p)}
            if not done_plats or (run_platforms and not (run_platforms & done_plats)):
                continue
            age_hr = _age_if_recent(str(q.get("posted_at") or q.get("last_attempt_at") or pr.get("timestamp") or "").strip())
            if age_hr is not None:
                return True, f"Cooldown active: partial upload [{q.get('id', '?')}] succeeded on {sorted(done_plats)} {age_hr:.1f}h ago (< {min_hours:g}h); skipping."
    return False, ""


def main() -> int:
    ap = argparse.ArgumentParser(description="ClipForge Auto-Poster (YouTube Shorts & Instagram Reels).")
    ap.add_argument("--check", action="store_true", help="Check configured local credentials")
    ap.add_argument("--live-check", action="store_true", help="Verify tokens against YouTube & Meta APIs")
    ap.add_argument("--stats", action="store_true", help="Fetch live YouTube Data+Analytics & IG Insights stats")
    ap.add_argument("--dry-run", action="store_true", help="Simulate next upload without calling upload APIs")
    ap.add_argument("--cleanup-deploy-id", default="", help="Delete a specific Netlify draft preview deploy ID")
    ap.add_argument("--retry-cleanups", action="store_true", help="Retry failed Netlify draft deploy deletions standalone without publishing")
    ap.add_argument("--cleanup-unused", action="store_true", help="Safely remove unused/rejected media in clips/ (keeps pending queue items)")
    ap.add_argument("--item-id", default="", help="Publish only the specified queue item ID (fail if not pending/runnable)")
    ap.add_argument("--queue", default="queue.json", help="Queue JSON path relative to project")
    ap.add_argument("--platforms", default="youtube", help="Comma-separated: youtube,instagram (Instagram always publishes publicly)")
    ap.add_argument("--min-hours-since-last", type=float, default=float(os.getenv("CLIPFORGE_MIN_HOURS_BETWEEN_POSTS", "0") or "0"), help="Skip posting if a completed post occurred within this many hours (0 = disabled)")
    ap.add_argument("--mark-posted", action="store_true", help="Mark item posted even if only a subset of target_platforms ran")
    ap.add_argument("--allow-privacy-mismatch", action="store_true", help="Allow finalizing an item even if YouTube forced a different privacy status")
    ap.add_argument("--public-video-url", default="", help="Optional existing public HTTPS .mp4 URL for IG")
    ap.add_argument("--keep-staged-media", action="store_true", help="Do not clean Netlify draft deploy after IG publish")
    args = ap.parse_args()

    def _handle_sigterm(signum, frame):
        raise SystemExit(143)

    signal.signal(signal.SIGTERM, _handle_sigterm)

    cfg = load_config()
    preset = load_preset_defaults()

    if args.cleanup_deploy_id:
        cleanup_netlify_media(cfg, args.cleanup_deploy_id)
        return 0
    if args.retry_cleanups:
        retry_failed_netlify_cleanups(cfg)
        return 0
    if args.stats:
        from scout_trends import fetch_own_performance_feedback, load_used_segments_and_history
        _, hist = load_used_segments_and_history()
        print(json.dumps(fetch_own_performance_feedback(hist, preset=preset), indent=2))
        return 0
    if args.check or args.live_check:
        return check_status(cfg, live=args.live_check)

    platforms = {p.strip().lower() for p in args.platforms.split(",") if p.strip()}
    queue_path = BASE_DIR / args.queue

    lock_ctx = contextlib.nullcontext() if args.dry_run else acquire_publish_lock()

    try:
        with lock_ctx:
            if not args.dry_run:
                retry_failed_netlify_cleanups(cfg)
            if args.cleanup_unused:
                res_cl = cleanup_unused_media(queue_path, dry_run=args.dry_run)
                if args.dry_run:
                    print(json.dumps({"dry_run": True, "would_remove_local": res_cl["removed_local"]}, indent=2))
                else:
                    print(f"[Cleanup] Standalone unused cleanup removed {len(res_cl['removed_local'])} local, {res_cl['removed_worker_files']} worker artifacts.")
                return 0
            items, idx = find_first_runnable_queue_item(queue_path, platforms, dry_run=args.dry_run)
            if args.item_id:
                req_id = str(args.item_id).strip()
                items = json.loads(queue_path.read_text(encoding="utf-8")) if queue_path.exists() else []
                idx = next(
                    (i for i, it in enumerate(items) if isinstance(it, dict) and str(it.get("id") or "") == req_id and it.get("status", "pending") == "pending"),
                    None,
                )
                if idx is None:
                    print(f"Requested --item-id '{req_id}' is not a pending item in {queue_path.name}.")
                    return 1
            if not args.dry_run and queue_path.exists():
                _atomic_write_json(queue_path, items)
            if idx is None:
                print("No due valid pending items in queue.json.")
                return 0

            item = items[idx]
            target_platforms = _parse_targets(item.get("target_platforms"))
            run_platforms = platforms & target_platforms
            in_progress = any(p in (item.get("results") or {}) for p in ("youtube", "instagram"))
            if not in_progress and args.min_hours_since_last > 0:
                blocked, reason = check_min_hours_since_last_post(args.min_hours_since_last, run_platforms=run_platforms)
                if blocked:
                    print(reason)
                    return 0
            video_path = validate_queue_item(item, run_platforms)
            print(f"Selected queue item [{item['id']}]: {video_path.name} -> {sorted(run_platforms)}")

            if args.dry_run:
                print(json.dumps({"dry_run": True, "item": item, "platforms": sorted(run_platforms), "yt_privacy": cfg["yt_privacy"], "yt_made_for_kids": cfg["yt_made_for_kids"]}, indent=2))
                return 0

            results = item.setdefault("results", {
                "id": item["id"],
                "source_video_id": item.get("source_video_id", ""),
                "source_channel_url": item.get("source_channel_url", ""),
                "start_sec": item.get("start_sec"),
                "end_sec": item.get("end_sec"),
                "duration_sec": item.get("duration_sec"),
                "topic": item.get("topic") or item.get("game", ""),
                "game": item.get("game", ""),
                "creator": item.get("creator", ""),
                "render_mode": item.get("render_mode", ""),
                "hook1": item.get("hook1", ""),
                "hook_style": item.get("hook_style", ""),
                "signals_matched": item.get("signals_matched", []),
                "appeal_score": item.get("appeal_score"),
                "retention_score": item.get("retention_score"),
                "sharing_score": item.get("sharing_score"),
                "semantic_score": item.get("semantic_score"),
                "youtube_title": item.get("youtube_title", ""),
                "video": str(video_path),
            })

            errors = []

            if "youtube" in run_platforms and not _platform_upload_succeeded(results, "youtube"):
                try:
                    item_mfk = (
                        _parse_bool_flag(item.get("made_for_kids"), default=bool(cfg.get("yt_made_for_kids", False)))
                        if "made_for_kids" in item and item.get("made_for_kids") is not None
                        else None
                    )
                    item_ppp = (
                        _parse_bool_flag(item.get("paid_product_placement"), default=False)
                        if "paid_product_placement" in item and item.get("paid_product_placement") is not None
                        else None
                    )
                    thumb_cand: Path | None = None
                    if item.get("thumbnail_path"):
                        tp = Path(str(item["thumbnail_path"]))
                        tp_res = (BASE_DIR / tp).resolve() if not tp.is_absolute() else tp.resolve()
                        clips_root = (BASE_DIR / "clips").resolve()
                        if (
                            tp_res.is_file()
                            and tp_res.suffix.lower() in {".jpg", ".jpeg", ".png"}
                            and tp_res.is_relative_to(clips_root)
                        ):
                            thumb_cand = tp_res
                    def _persist_yt(yt_partial: dict) -> None:
                        results["youtube"] = yt_partial
                        item["last_attempt_at"] = datetime.now().isoformat()
                        _atomic_write_json(queue_path, items)

                    yt_res = upload_youtube(
                        cfg,
                        video_path,
                        item["youtube_title"],
                        item["youtube_description"],
                        item.get("youtube_tags", preset.get("default_youtube_tags", ["shorts"])),
                        category_id=str(item.get("youtube_category_id", preset.get("youtube_category_id", "22"))),
                        made_for_kids=item_mfk,
                        paid_product_placement=item_ppp,
                        thumbnail_path=thumb_cand,
                        on_uploaded=_persist_yt,
                    )
                    results["youtube"] = yt_res
                    print(f"[YouTube] Done: {results['youtube']}")
                    _atomic_write_json(queue_path, items)
                except Exception as exc:
                    msg = _redact(cfg, exc)
                    errors.append(f"youtube: {msg}")
                    print(f"[YouTube] ERROR: {msg}")

            yt_mismatch = (results.get("youtube") or {}).get("privacy_mismatch")
            if yt_mismatch and not args.allow_privacy_mismatch:
                yt_vid_m = (results.get("youtube") or {}).get("video_id")
                if yt_vid_m and cfg.get("yt_privacy") == "private" and cfg.get("yt_token") and Path(cfg["yt_token"]).exists():
                    try:
                        tok_scopes = json.loads(Path(cfg["yt_token"]).read_text(encoding="utf-8")).get("scopes") or YT_SCOPES
                        creds_m = Credentials.from_authorized_user_file(str(cfg["yt_token"]), tok_scopes)
                        if creds_m.expired and creds_m.refresh_token:
                            creds_m.refresh(Request())
                        yt_m = build("youtube", "v3", credentials=creds_m)
                        yt_m.videos().update(part="status", body={"id": yt_vid_m, "status": {"privacyStatus": "private"}}).execute()
                        print(f"[YouTube] Attempted remediation: set {yt_vid_m} back to private.")
                    except Exception as rem_exc:
                        print(f"[YouTube] Warning: could not re-privatize {yt_vid_m}: {_redact(cfg, rem_exc)}")
                errors.append(f"youtube privacy mismatch ({yt_mismatch})")

            if errors and "instagram" in run_platforms and not _platform_upload_succeeded(results, "instagram"):
                print("[Instagram] Skipped because YouTube failed or had a privacy mismatch.")
            elif "instagram" in run_platforms and not _platform_upload_succeeded(results, "instagram"):
                staged_deploy_id = None
                try:
                    pub_url = _validate_public_video_url(args.public_video_url) if args.public_video_url else ""
                    if not pub_url:
                        staged_deploy_id, pub_url = stage_public_mp4_netlify(cfg, video_path)

                    def _persist_ig(ig_partial: dict) -> None:
                        results["instagram"] = ig_partial
                        item["last_attempt_at"] = datetime.now().isoformat()
                        _atomic_write_json(queue_path, items)

                    results["instagram"] = upload_instagram_reel(
                        cfg,
                        pub_url,
                        item["instagram_caption"],
                        item.get("instagram_first_comment"),
                        on_published=_persist_ig,
                    )
                    print(f"[Instagram] Done: {results['instagram']}")
                    _atomic_write_json(queue_path, items)
                except Exception as exc:
                    msg = _redact(cfg, exc)
                    errors.append(f"instagram: {msg}")
                    print(f"[Instagram] ERROR: {msg}")
                finally:
                    if staged_deploy_id and not args.keep_staged_media:
                        cleanup_netlify_media(cfg, staged_deploy_id)

            results["timestamp"] = datetime.now().isoformat()
            required_done = run_platforms if args.mark_posted else target_platforms
            if not errors and all(_platform_upload_succeeded(results, p) for p in required_done):
                append_history(results)
                item.pop("last_error", None)
                item.pop("next_retry_at", None)
                item["status"] = "posted"
                item["posted_at"] = results["timestamp"]
                _atomic_write_json(queue_path, items)
                removed = cleanup_posted_media(item, video_path)
                if removed:
                    print(f"[Cleanup] Removed posted local artifacts: {', '.join(removed)}")
                return 0

            if errors:
                attempts = int(item.get("attempts") or 0) + 1
                max_attempts = _max_queue_attempts()
                item["attempts"] = attempts
                item["last_attempt_at"] = results["timestamp"]
                item["last_error"] = "; ".join(errors)[:400]
                if attempts >= max_attempts:
                    item["status"] = "failed"
                    item.pop("next_retry_at", None)
                    if any(p in results for p in ("youtube", "instagram")):
                        partial_rec = dict(results)
                        partial_rec["partial_failure"] = True
                        append_history(partial_rec)
                    print(f"[Queue] Item [{item['id']}] failed {attempts}/{max_attempts} times; marked 'failed' so later items are not blocked.")
                else:
                    backoff_min = 15 * (2 ** min(attempts - 1, 4))
                    item["next_retry_at"] = (datetime.now() + timedelta(minutes=backoff_min)).isoformat()
            _atomic_write_json(queue_path, items)
            if errors:
                print(f"Incomplete ({'; '.join(errors)}). Completed uploads saved so retry won't duplicate.")
                return 1
            pending_left = sorted(required_done - set(results.keys()))
            print(f"Saved {sorted(run_platforms)}; item remains pending until {pending_left} also complete (or pass --mark-posted).")
            return 0
    except PublishLockError as exc:
        print(f"Publish aborted: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
