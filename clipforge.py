#!/usr/bin/env python3
"""
ClipForge Unified CLI — Open-source short-form clipping, rendering & $0/mo auto-publishing.

Commands:
  python clipforge.py init [--preset gaming|podcast]
  python clipforge.py doctor
  python clipforge.py auth [--reauth]
  python clipforge.py scout [flags...]
  python clipforge.py render [flags...]
  python clipforge.py queue-add [flags...]
  python clipforge.py queue-list
  python clipforge.py stats
  python clipforge.py publish [flags...]
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import sysconfig
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv

def _find_data_dir() -> Path:
    for cand in (PKG_DIR, Path(sysconfig.get_path("data")) / "share" / "clipforge", Path(sys.prefix) / "share" / "clipforge"):
        if (cand / "presets").exists():
            return cand
    return PKG_DIR


def _find_workspace_root() -> Path:
    env_dir = os.getenv("CLIPFORGE_BASE_DIR", "").strip()
    if env_dir:
        return Path(env_dir).resolve()
    cur = Path.cwd().resolve()
    if (cur / ".env").exists() or (cur / "creators.json").exists():
        return cur
    if not (PKG_DIR / "presets").exists():
        return cur
    return PKG_DIR


PKG_DIR = Path(__file__).resolve().parent
DATA_DIR = _find_data_dir()
BASE_DIR = _find_workspace_root()
VALID_PLATFORMS = {"youtube", "instagram"}


def _run_module(script_name: str, extra_args: list[str]) -> int:
    env = os.environ.copy()
    env.setdefault("CLIPFORGE_BASE_DIR", str(BASE_DIR))
    proc = subprocess.run([sys.executable, str(PKG_DIR / script_name), *extra_args], env=env, cwd=BASE_DIR)
    return proc.returncode


def _docker_container_running(container: str) -> bool:
    if not shutil.which("docker"):
        return False
    try:
        out = subprocess.check_output(
            ["docker", "inspect", "-f", "{{.State.Running}}", container],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=4,
        ).strip()
        return out == "true"
    except Exception:
        return False


def _check_ffmpeg_version(ffmpeg_out: str) -> tuple[bool, str]:
    m = re.search(r"ffmpeg version\s+(?:n)?(\d+)\.(\d+)", ffmpeg_out)
    if not m:
        return True, ffmpeg_out.strip()
    major, minor = int(m.group(1)), int(m.group(2))
    ok = (major, minor) >= (5, 1)
    return ok, f"{major}.{minor}" + (" (OK, >= 5.1)" if ok else " (TOO OLD: -fps_mode requires FFmpeg >= 5.1)")


def _host_ffmpeg_ok() -> tuple[bool, str]:
    host_ffmpeg = shutil.which("ffmpeg")
    host_ffprobe = shutil.which("ffprobe")
    if not (host_ffmpeg and host_ffprobe):
        return False, "MISSING"
    try:
        ver_line = subprocess.check_output([host_ffmpeg, "-version"], text=True, timeout=4).splitlines()[0]
        return _check_ffmpeg_version(ver_line)
    except Exception:
        return False, "ERROR inspecting ffmpeg version"


def _resolve_worker() -> tuple[str, str]:
    load_dotenv(BASE_DIR / ".env", override=True)
    mode = os.getenv("CLIPFORGE_WORKER_MODE", "auto").strip().lower()
    container = os.getenv("CLIPFORGE_DOCKER_CONTAINER", "clipforge-worker").strip() or "clipforge-worker"
    running = _docker_container_running(container)
    if mode == "docker":
        return ("docker" if running else "docker_stopped"), container
    if mode == "local":
        return "local", container
    host_ok, _ = _host_ffmpeg_ok()
    if host_ok:
        return "local", container
    if running:
        return "docker", container
    return "local", container


def cmd_init(args: argparse.Namespace) -> int:
    print(f"[init] Workspace: {BASE_DIR}")
    preset_name = args.preset
    if not args.non_interactive and not args.preset_explicit:
        ans = input("Choose niche preset [gaming/podcast] (default: gaming): ").strip().lower()
        if ans in ("gaming", "podcast"):
            preset_name = ans

    yt_privacy = (getattr(args, "youtube_privacy", "") or "").strip().lower()
    if not args.non_interactive and not yt_privacy:
        ans_priv = input("YouTube upload visibility [public/private] (default: public; choose 'private' for hidden test uploads): ").strip().lower()
        if ans_priv in ("public", "private"):
            yt_privacy = ans_priv
    yt_privacy = yt_privacy if yt_privacy in ("public", "private") else "public"

    brand = args.brand
    email = args.email
    if not args.non_interactive:
        if not brand:
            brand = input("Channel / App brand name (default: MyClipChannel): ").strip() or "MyClipChannel"
        if not email:
            email = input("Contact email for privacy policy (default: contact@example.com): ").strip() or "contact@example.com"
    else:
        brand = brand or "MyClipChannel"
        email = email or "contact@example.com"

    preset_path = (BASE_DIR / "presets" / f"{preset_name}.json") if (BASE_DIR / "presets" / f"{preset_name}.json").exists() else (DATA_DIR / "presets" / f"{preset_name}.json")
    if not preset_path.exists():
        print(f"ERROR: Preset not found: {preset_path}")
        return 1

    for folder in ("assets", "clips"):
        (BASE_DIR / folder).mkdir(parents=True, exist_ok=True)

    creators_path = BASE_DIR / "creators.json"
    if not creators_path.exists() or args.force:
        shutil.copyfile(preset_path, creators_path)
        print(f"[init] Wrote {creators_path.name} from preset '{preset_name}'.")
    else:
        print(f"[init] Kept existing {creators_path.name} (pass --force to overwrite).")

    env_path = BASE_DIR / ".env"
    if not env_path.exists():
        env_example = (BASE_DIR / ".env.example") if (BASE_DIR / ".env.example").exists() else (DATA_DIR / ".env.example")
        env_text = env_example.read_text()
        env_text = env_text.replace("CLIPFORGE_PRESET=gaming", f"CLIPFORGE_PRESET={preset_name}", 1)
        env_text = env_text.replace("YOUTUBE_PRIVACY=public", f"YOUTUBE_PRIVACY={yt_privacy}", 1)
        env_path.write_text(env_text)
        try:
            os.chmod(env_path, 0o600)
        except OSError:
            pass
        print(f"[init] Created .env (0600, YOUTUBE_PRIVACY={yt_privacy}) from .env.example — fill in your YouTube, IG, and Netlify values.")
    else:
        print("[init] Kept existing .env.")

    for fname in ("queue.json", "post_history.json"):
        p = BASE_DIR / fname
        if not p.exists():
            p.write_text("[]\n")
            print(f"[init] Initialized empty {fname}.")

    # Render privacy templates from tracked privacy_site/ into gitignored build/privacy_site/
    # so repeated `init` runs cleanly re-substitute placeholders without dirtying source templates.
    tpl_dir = (BASE_DIR / "privacy_site") if (BASE_DIR / "privacy_site").exists() else (DATA_DIR / "privacy_site")
    out_site_dir = BASE_DIR / "build" / "privacy_site"
    if tpl_dir.exists():
        out_site_dir.mkdir(parents=True, exist_ok=True)
        for html in tpl_dir.glob("*.html"):
            txt = html.read_text(encoding="utf-8")
            txt = txt.replace("{{BRAND_NAME}}", brand).replace("{{CONTACT_EMAIL}}", email)
            (out_site_dir / html.name).write_text(txt, encoding="utf-8")
        print(f"[init] Built privacy site in build/privacy_site/ for '{brand}' ({email}).")

    print("\nNext steps (run `clipforge guide` anytime for click-by-click instructions):")
    print("  1. Connect Google / YouTube -> save OAuth JSON to secrets/client_secret.json")
    print("  2. Connect Meta IG + Netlify -> paste tokens into .env")
    print("  3. Run: clipforge doctor")
    print("  4. Run: clipforge auth --reauth")
    return 0


def cmd_guide() -> int:
    print(
        """=== ClipForge Beginner Setup Walkthrough ===

1) YOUTUBE SHORTS + RETENTION ANALYTICS (Free Google Cloud Project)
   a. Go to https://console.cloud.google.com/ and create a new project.
   b. In APIs & Services -> Library, enable:
      - YouTube Data API v3
      - YouTube Analytics API
   c. Go to Google Auth Platform -> Audience:
      - Choose External, then click "Publish app" (keeps tokens from expiring every 7 days).
   d. Go to Google Auth Platform -> Data Access -> Add or remove scopes:
      - https://www.googleapis.com/auth/youtube.upload
      - https://www.googleapis.com/auth/youtube.readonly
      - https://www.googleapis.com/auth/yt-analytics.readonly
   e. Create an OAuth Client ID (Desktop app), download the JSON, and save it to:
      secrets/client_secret.json
   f. In YouTube Studio -> Settings -> Upload defaults -> Visibility, set "Public".
   g. Run: clipforge auth --reauth

2) INSTAGRAM REELS + INSIGHTS (Free Meta Business System User)
   a. Make sure your Instagram is Professional (Creator/Business) and linked to a Facebook Page.
   b. Go to https://business.facebook.com/settings/system-users -> create a System User.
   c. Assign your Facebook Page + Meta App with Full access:
      - Option A (Recommended isolation): assign strictly this 1 Page + 1 App.
      - Option B (Shared portfolio): assign multiple Pages/Apps if managing multiple channels.
   d. Click "Generate new token" (Expiration = Never) and check ALL 7 permissions:
      instagram_content_publish, instagram_basic, instagram_manage_insights,
      pages_show_list, instagram_manage_comments, business_management, pages_read_engagement
   e. Put IG_USER_ID and IG_ACCESS_TOKEN in your .env file (keep IG_GRAPH_VERSION=v27.0).

3) FREE PUBLIC VIDEO STAGING ON NETLIFY ($0/mo, 0 Deploy Credits)
   a. Deploy the generated build/privacy_site/ folder to Netlify once as a production site
      (so your privacy links work for Google and the site isn't locked private).
   b. Put NETLIFY_AUTH_TOKEN, NETLIFY_SITE_ID, and NETLIFY_PUBLIC_BASE_URL in .env.
   c. ClipForge stages temporary MP4s via 0-credit draft previews and auto-deletes them after posting.

4) TEST EVERYTHING
   clipforge doctor
   clipforge publish --live-check
   clipforge stats
"""
    )
    return 0


def cmd_doctor(_args: argparse.Namespace) -> int:
    load_dotenv(BASE_DIR / ".env", override=True)
    ok = True
    print("=== ClipForge Doctor ===")
    print(f"Python           : {sys.version.split()[0]} ({sys.executable})")

    container = os.getenv("CLIPFORGE_DOCKER_CONTAINER", "clipforge-worker").strip() or "clipforge-worker"
    docker_running = _docker_container_running(container)

    host_ffmpeg = shutil.which("ffmpeg")
    host_ffprobe = shutil.which("ffprobe")
    host_ytdlp = shutil.which("yt-dlp")
    host_deno = shutil.which("deno")
    host_node = shutil.which("node")
    host_ff_ok, host_ff_msg = _host_ffmpeg_ok()

    print(f"Host ffmpeg      : {host_ffmpeg or 'MISSING'} [{host_ff_msg}]")
    print(f"Host ffprobe     : {host_ffprobe or 'MISSING'}")
    print(f"Host yt-dlp      : {host_ytdlp or 'MISSING'}")
    if host_deno:
        print(f"Host JS runtime  : OK (deno at {host_deno})")
    elif host_node:
        print(f"Host JS runtime  : WARN (only node found at {host_node}; yt-dlp enables Deno by default — install deno)")
    else:
        print("Host JS runtime  : MISSING (install Deno for reliable YouTube extraction)")
    print(f"Docker worker    : {'RUNNING (' + container + ')' if docker_running else 'NOT RUNNING'}")

    container_ready = False
    if docker_running:
        try:
            probe = subprocess.check_output(
                [
                    "docker", "exec", container, "sh", "-c",
                    "ffmpeg -version | head -n 1; which ffprobe yt-dlp deno 2>/dev/null || true",
                ],
                text=True,
                timeout=6,
            )
            lines = probe.splitlines()
            ff_line = lines[0] if lines else ""
            ver_ok, ver_msg = _check_ffmpeg_version(ff_line)
            has_ffprobe = any("ffprobe" in l for l in lines)
            has_ytdlp = any("yt-dlp" in l for l in lines)
            has_deno = any("deno" in l for l in lines)
            print(f"Worker ffmpeg    : {ver_msg}")
            print(f"Worker ffprobe   : {'OK' if has_ffprobe else 'MISSING'}")
            print(f"Worker yt-dlp    : {'OK' if has_ytdlp else 'MISSING'}")
            print(f"Worker Deno      : {'OK' if has_deno else 'MISSING (rebuild Dockerfile to install Deno)'}")
            container_ready = ver_ok and has_ffprobe and has_ytdlp and has_deno
        except Exception as exc:
            print(f"Worker check     : ERROR -> {exc}")

    host_ready = bool(host_ff_ok and host_ytdlp and host_deno)
    if not container_ready and not host_ready:
        if host_ff_ok and host_ytdlp and not host_deno:
            print("Media engine     : WARN — host ffmpeg+yt-dlp found, but Deno is missing for YouTube extraction")
        else:
            ok = False
            print("Media engine     : NEEDS ATTENTION — install ffmpeg (>=5.1) + yt-dlp + deno OR run `docker compose up -d`")
    else:
        print(f"Media engine     : OK ({'docker worker' if (docker_running and not host_ff_ok) else 'local/docker'})")

    built_site = BASE_DIR / "build" / "privacy_site"
    if not built_site.exists():
        print("Privacy site     : WARN — not built yet (run `python clipforge.py init --brand <Name> --email <Email>`)")
    else:
        texts = "\n".join(p.read_text(encoding="utf-8") for p in built_site.glob("*.html"))
        if "{{BRAND_NAME}}" in texts or "{{CONTACT_EMAIL}}" in texts:
            print("Privacy site     : WARN — unreplaced placeholders in build/privacy_site/")
        elif "MyClipChannel" in texts or "contact@example.com" in texts:
            print("Privacy site     : WARN — still using default placeholder branding (re-run `clipforge.py init` with your real brand & email)")
        else:
            print("Privacy site     : OK (build/privacy_site/)")

    for mod in ("googleapiclient", "google_auth_oauthlib", "requests", "dotenv"):
        try:
            __import__(mod)
            print(f"pkg {mod:<12} : OK")
        except ImportError:
            ok = False
            print(f"pkg {mod:<12} : MISSING (pip install -r requirements.txt)")

    print("\n--- Publishing Credentials ---")
    rc = _run_module("autopost.py", ["--check"])
    if rc != 0:
        ok = False
    return 0 if ok else 1


def _map_container_path(host_path_str: str, container: str, mkdir_parent: bool = False) -> str:
    """Map ./assets or ./clips paths to /app/... inside clipforge-worker, staging external inputs via docker cp."""
    p = Path(host_path_str)
    abs_p = (BASE_DIR / p).resolve() if not p.is_absolute() else p.resolve()
    assets_dir = (BASE_DIR / "assets").resolve()
    clips_dir = (BASE_DIR / "clips").resolve()

    if abs_p == assets_dir or assets_dir in abs_p.parents:
        return ("/app/assets" / abs_p.relative_to(assets_dir)).as_posix()
    if abs_p == clips_dir or clips_dir in abs_p.parents:
        if mkdir_parent:
            abs_p.parent.mkdir(parents=True, exist_ok=True)
        return ("/app/clips" / abs_p.relative_to(clips_dir)).as_posix()

    if abs_p.exists() and not mkdir_parent:
        staged = f"/app/assets/_staged_{abs_p.name}"
        subprocess.run(["docker", "exec", container, "mkdir", "-p", "/app/assets"], check=True)
        subprocess.run(["docker", "cp", str(abs_p), f"{container}:{staged}"], check=True)
        return staged

    if mkdir_parent:
        (BASE_DIR / "clips").mkdir(parents=True, exist_ok=True)
        return f"/app/clips/{abs_p.name}"
    return host_path_str


def cmd_render(extra_args: list[str]) -> int:
    worker_mode, container = _resolve_worker()
    if worker_mode == "docker_stopped":
        print(f"ERROR: CLIPFORGE_WORKER_MODE=docker but container '{container}' is not running. Run `docker compose up -d`.")
        return 1
    if worker_mode != "docker":
        return _run_module("render_clip.py", extra_args)

    mapped: list[str] = []
    i = 0
    out_requested: Path | None = None
    thumb_requested: Path | None = None
    has_verify_dir = False
    while i < len(extra_args):
        tok = extra_args[i]
        val = extra_args[i + 1] if i + 1 < len(extra_args) else None
        if tok in ("--src", "--subs-json") and val is not None:
            mapped.extend([tok, _map_container_path(val, container, mkdir_parent=False)])
            i += 2
        elif tok == "--out" and val is not None:
            out_requested = Path(val)
            mapped.extend([tok, _map_container_path(val, container, mkdir_parent=True)])
            i += 2
        elif tok == "--thumb-out" and val is not None:
            thumb_requested = Path(val)
            mapped.extend([tok, _map_container_path(val, container, mkdir_parent=True)])
            i += 2
        elif tok == "--verify-dir" and val is not None:
            has_verify_dir = True
            mapped.extend([tok, _map_container_path(val, container, mkdir_parent=True)])
            i += 2
        else:
            mapped.append(tok)
            i += 1

    if not has_verify_dir:
        (BASE_DIR / "clips" / "_verify").mkdir(parents=True, exist_ok=True)
        mapped.extend(["--verify-dir", "/app/clips/_verify"])

    proc = subprocess.run(["docker", "exec", container, "python3", "/app/render_clip.py", *mapped])
    clips_dir = (BASE_DIR / "clips").resolve()
    if proc.returncode == 0:
        for req_path in (out_requested, thumb_requested):
            if req_path is None:
                continue
            abs_out = (BASE_DIR / req_path).resolve() if not req_path.is_absolute() else req_path.resolve()
            if clips_dir not in abs_out.parents:
                abs_out.parent.mkdir(parents=True, exist_ok=True)
                subprocess.run(["docker", "cp", f"{container}:/app/clips/{abs_out.name}", str(abs_out)], check=True)
    return proc.returncode


def cmd_queue_add(args: argparse.Namespace) -> int:
    target_platforms = [p.strip().lower() for p in args.target_platforms.split(",") if p.strip()]
    if not target_platforms:
        print("ERROR: --target-platforms cannot be empty (allowed: youtube, instagram).")
        return 1
    unknown_plats = [p for p in target_platforms if p not in VALID_PLATFORMS]
    if unknown_plats:
        print(f"ERROR: Unsupported platform(s) {unknown_plats}. Allowed: {sorted(VALID_PLATFORMS)}")
        return 1

    if args.scheduled_date:
        try:
            datetime.strptime(args.scheduled_date, "%Y-%m-%d")
        except ValueError:
            print(f"ERROR: Invalid --scheduled-date '{args.scheduled_date}'. Use strict YYYY-MM-DD format (e.g. 2026-12-25).")
            return 1

    if "youtube" in target_platforms:
        if not args.youtube_title.strip() or not args.youtube_description.strip():
            print("ERROR: --youtube-title and --youtube-description are required when 'youtube' is in --target-platforms.")
            return 1
    if "instagram" in target_platforms and not args.instagram_caption.strip():
        print("ERROR: --instagram-caption is required when 'instagram' is in --target-platforms.")
        return 1

    clips_root = (BASE_DIR / "clips").resolve()
    video_path = Path(args.video)
    abs_video = (BASE_DIR / video_path).resolve() if not video_path.is_absolute() else video_path.resolve()
    if not abs_video.is_file() or not abs_video.is_relative_to(clips_root) or abs_video.suffix.lower() not in {".mp4", ".mov", ".mkv"}:
        print(f"ERROR: Queued video must be an existing .mp4/.mov/.mkv file inside clips/: {abs_video}")
        return 1

    queue_path = BASE_DIR / "queue.json"
    items = json.loads(queue_path.read_text()) if queue_path.exists() else []
    if any(it.get("id") == args.id for it in items):
        print(f"ERROR: Queue item with id '{args.id}' already exists in queue.json.")
        return 1

    entry: dict = {
        "id": args.id,
        "status": "pending",
        "scheduled_date": args.scheduled_date,
        "video_path": str(abs_video),
        "target_platforms": target_platforms,
        "youtube_title": args.youtube_title.strip(),
        "youtube_description": args.youtube_description.strip(),
        "youtube_tags": [t.strip() for t in args.youtube_tags.split(",") if t.strip()],
        "instagram_caption": args.instagram_caption.strip(),
        "instagram_first_comment": args.instagram_first_comment.strip(),
    }
    if args.source_video_id:
        entry["source_video_id"] = args.source_video_id
    if args.source_channel_url:
        entry["source_channel_url"] = args.source_channel_url
    if args.start_sec is not None:
        entry["start_sec"] = args.start_sec
    if args.end_sec is not None:
        entry["end_sec"] = args.end_sec
    if args.duration_sec is not None:
        entry["duration_sec"] = args.duration_sec
    elif args.start_sec is not None and args.end_sec is not None:
        entry["duration_sec"] = round(args.end_sec - args.start_sec, 1)
    if args.creator:
        entry["creator"] = args.creator
    if args.topic:
        entry["topic"] = args.topic
    if args.game:
        entry["game"] = args.game
    if args.render_mode:
        entry["render_mode"] = args.render_mode
    if args.hook1:
        entry["hook1"] = args.hook1

    items.append(entry)
    queue_path.write_text(json.dumps(items, indent=2) + "\n")
    print(f"[queue-add] Added '{args.id}' to {queue_path.name} (platforms={target_platforms}, scheduled={args.scheduled_date or 'immediate'}).")
    return 0


def cmd_queue_list() -> int:
    queue_path = BASE_DIR / "queue.json"
    if not queue_path.exists():
        print("queue.json does not exist yet (run `python clipforge.py init`).")
        return 0
    items = json.loads(queue_path.read_text())
    if not items:
        print("queue.json is empty.")
        return 0
    for idx, it in enumerate(items):
        print(
            f"[{idx}] id={it.get('id')} status={it.get('status', 'pending')} "
            f"sched={it.get('scheduled_date') or 'now'} err={it.get('last_error') or '-'}"
        )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="ClipForge CLI — run without args for guided setup.")
    sub = parser.add_subparsers(dest="command", required=False)

    p_init = sub.add_parser("init", aliases=["setup"], help="Initialize .env, creators.json preset, queue/history, and build/privacy_site/")
    p_init.add_argument("--preset", choices=["gaming", "podcast"], default="gaming")
    p_init.add_argument("--youtube-privacy", choices=["public", "private"], default="", help="Default YOUTUBE_PRIVACY in .env (public or private)")
    p_init.add_argument("--brand", default="")
    p_init.add_argument("--email", default="")
    p_init.add_argument("--non-interactive", action="store_true")
    p_init.add_argument("--force", action="store_true")

    sub.add_parser("guide", help="Print beginner-friendly click-by-click API & hosting setup instructions")
    sub.add_parser("doctor", help="Check local/Docker tools, FFmpeg version, Deno, IG version, and credentials")
    sub.add_parser("auth", add_help=False, help="Run YouTube Data + Analytics OAuth flow")
    sub.add_parser("scout", add_help=False, help="Run official-source trend scout + stats adaptation")
    sub.add_parser("discover", add_help=False, help="Discover rising Twitch/YouTube creators & update creators_db.json")
    p_app = sub.add_parser("approve-creator", help="Promote or block a discovered creator in creators_db.json")
    p_app.add_argument("creator", help="Creator name as listed in creators_db.json")
    p_app.add_argument("--status", choices=["creator_approved", "official_feed", "campaign_eligible", "blocked"], default="creator_approved")
    sub.add_parser("pipeline", add_help=False, help="End-to-end scout -> multi-signal highlight -> render -> queue pipeline")
    sub.add_parser("render", add_help=False, help="Render 1080x1920 60fps vertical Short/Reel (local or Docker worker)")

    p_qa = sub.add_parser("queue-add", help="Validate and add a clip entry to queue.json")
    p_qa.add_argument("--id", required=True)
    p_qa.add_argument("--video", required=True, help="Path to rendered MP4 file")
    p_qa.add_argument("--youtube-title", default="")
    p_qa.add_argument("--youtube-description", default="")
    p_qa.add_argument("--youtube-tags", default="")
    p_qa.add_argument("--instagram-caption", default="")
    p_qa.add_argument("--instagram-first-comment", default="")
    p_qa.add_argument("--target-platforms", default="youtube,instagram")
    p_qa.add_argument("--scheduled-date", default="", help="Optional YYYY-MM-DD schedule date")
    p_qa.add_argument("--source-video-id", default="")
    p_qa.add_argument("--source-channel-url", default="")
    p_qa.add_argument("--start-sec", type=float, default=None)
    p_qa.add_argument("--end-sec", type=float, default=None)
    p_qa.add_argument("--duration-sec", type=float, default=None)
    p_qa.add_argument("--creator", default="")
    p_qa.add_argument("--topic", default="")
    p_qa.add_argument("--game", default="")
    p_qa.add_argument("--render-mode", default="")
    p_qa.add_argument("--hook1", default="")

    sub.add_parser("queue-list", help="Show items and status in queue.json")
    sub.add_parser("dashboard", aliases=["ui"], add_help=False, help="Open local web dashboard to view clips, QA frames, queue & stats")
    sub.add_parser("stats", help="Print live YouTube Analytics + Instagram Insights performance JSON")
    sub.add_parser("publish", add_help=False, help="Publish next pending queue.json item to YouTube Shorts & Instagram Reels")

    args, unknown = parser.parse_known_args()
    if not args.command:
        if not (BASE_DIR / ".env").exists():
            print("Welcome to ClipForge! This workspace is not configured yet.\n")
            print("Quick setup:")
            print("  1. Run: clipforge init     (interactive preset & branding setup)")
            print("  2. Run: clipforge guide    (click-by-click YouTube, Instagram & Netlify setup)")
            print("  3. Run: clipforge doctor   (verify tools & credentials)")
            print("  4. Run: clipforge dashboard (open local UI to review clips, queue & stats)\n")
        parser.print_help()
        return 0

    if args.command in ("scout", "stats", "publish") and not (BASE_DIR / ".env").exists() and sys.stdin.isatty():
        ans = input("ClipForge is not set up in this folder yet. Launch interactive setup now? [Y/n]: ").strip().lower()
        if ans in ("", "y", "yes"):
            wiz = argparse.Namespace(preset="gaming", preset_explicit=False, youtube_privacy="", brand="", email="", non_interactive=False, force=False)
            cmd_init(wiz)
            cmd_guide()
            return 0

    if args.command in ("init", "setup"):
        args.preset_explicit = "--preset" in sys.argv
        return cmd_init(args)
    if args.command == "guide":
        return cmd_guide()
    if args.command == "doctor":
        return cmd_doctor(args)
    if args.command == "auth":
        return _run_module("auth_youtube.py", unknown)
    if args.command == "scout":
        return _run_module("scout_trends.py", unknown)
    if args.command == "discover":
        return _run_module("scout_trends.py", ["--discover", *unknown])
    if args.command == "approve-creator":
        import discovery
        ok = discovery.approve_creator(BASE_DIR, args.creator, status=args.status)
        print(f"Creator '{args.creator}' -> {args.status}" if ok else f"Creator '{args.creator}' not found in creators_db.json")
        return 0 if ok else 1
    if args.command == "pipeline":
        return _run_module("pipeline.py", unknown)
    if args.command == "render":
        return cmd_render(unknown)
    if args.command == "queue-add":
        return cmd_queue_add(args)
    if args.command == "queue-list":
        return cmd_queue_list()
    if args.command in ("dashboard", "ui"):
        return _run_module("dashboard.py", unknown)
    if args.command == "stats":
        return _run_module("autopost.py", ["--stats", *unknown])
    if args.command == "publish":
        return _run_module("autopost.py", unknown)
    return 1


if __name__ == "__main__":
    sys.exit(main())
